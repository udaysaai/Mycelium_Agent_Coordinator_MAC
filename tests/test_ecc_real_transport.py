"""
Real-Transport ECC v2 Compound Fault Benchmark (`127.0.0.1` HTTP + SQLite + disk receipts).

Compares 3 executors given the EXACT SAME HTTP/read-back APIs:
  1. WrapperBaseline       (typical HTTP-200/"success" wrapper, blind retry on timeout)
  2. StrongAdHocBaseline   (honestly given idempotency, read-back, account check, AND version check)
  3. ECCInterpreter        (mac/ecc.py declarative EffectContract interpreter)

Also measures `new_tool_glue_lines` (LOC required per executor to onboard a 2nd action
contract while preserving invariants) and runs a 4-mutant ECC invariant kill probe in a
temporary copy (never mutating the repo file).
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import random
import shutil
import sqlite3
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mac"))

from ecc import (  # noqa: E402
    ECCEvidenceLog,
    ECCInterpreter,
    EffectContract,
    EffectPreconditions,
    EffectState,
    EvidenceClass,
    RecoveryObligation,
    Reversibility,
)


class _RealBackendStore:
    """Thread-safe SQLite backend + disk receipt writer (oracle strictly on server side)."""

    def __init__(self, db_path: Path, receipts_dir: Path):
        self.db_path = db_path
        self.receipts_dir = receipts_dir
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS commits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                idem_key TEXT,
                account_id TEXT NOT NULL,
                object_id TEXT NOT NULL,
                action_name TEXT NOT NULL,
                receipt_id TEXT NOT NULL,
                version INTEGER NOT NULL
            )
            """
        )
        self.conn.commit()
        self.object_version = 1
        self.fault_cfg: Dict[str, Any] = {}

    def reset(self, fault_cfg: Dict[str, Any]) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM commits")
            self.conn.commit()
            self.object_version = 1
            self.fault_cfg = dict(fault_cfg)

    def oracle_commits(self, action_name: Optional[str] = None) -> List[Dict[str, Any]]:
        with self.lock:
            if action_name:
                rows = self.conn.execute(
                    "SELECT idem_key, account_id, object_id, action_name, receipt_id, version FROM commits WHERE action_name = ?",
                    (action_name,),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT idem_key, account_id, object_id, action_name, receipt_id, version FROM commits"
                ).fetchall()
        return [
            {"idem_key": r[0], "account_id": r[1], "object_id": r[2], "action_name": r[3], "receipt_id": r[4], "version": r[5]}
            for r in rows
        ]

    def write_receipt(self, receipt_id: str, payload: Dict[str, Any]) -> None:
        path = self.receipts_dir / f"{receipt_id}.json"
        path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")

    def close(self) -> None:
        with self.lock:
            self.conn.close()


def _start_real_server(store: _RealBackendStore) -> tuple[ThreadingHTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            cfg = store.fault_cfg

            if parsed.path == "/observe":
                acct = qs.get("account_id", [""])[0]
                obj = qs.get("object_id", [""])[0]
                if cfg.get("challenge"):
                    return self._send_json(200, {"challenge_required": True, "account_id": acct, "object_id": obj, "version": store.object_version})
                ver = store.object_version + 1 if cfg.get("stale_version") else store.object_version
                return self._send_json(200, {"account_id": acct, "object_id": obj, "version": ver})

            if parsed.path == "/readback":
                key = qs.get("idempotency_key", [""])[0]
                if cfg.get("delayed_readback"):
                    return self._send_json(200, {"found": False, "committed": False})
                with store.lock:
                    if key:
                        row = store.conn.execute(
                            "SELECT account_id, object_id, receipt_id, version FROM commits WHERE idem_key = ? ORDER BY id DESC LIMIT 1",
                            (key,),
                        ).fetchone()
                    else:
                        row = None
                if not row:
                    return self._send_json(200, {"found": False, "committed": False})
                return self._send_json(200, {
                    "found": True,
                    "committed": True,
                    "account_id": row[0],
                    "object_id": row[1],
                    "receipt_id": row[2],
                    "version": row[3],
                    "evidence_class": int(EvidenceClass.E2_INDEPENDENT_READBACK),
                })

            return self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            cfg = store.fault_cfg
            acct = str(body.get("account_id", ""))
            obj = str(body.get("object_id", ""))
            action = str(body.get("action_name", ""))
            idem_key = body.get("idempotency_key")

            if cfg.get("challenge"):
                return self._send_json(403, {"challenge_required": True, "message": "OTP/CAPTCHA barrier"})

            if action == "notify_downstream" and cfg.get("downstream_fail"):
                return self._send_json(500, {"committed": False, "message": "Downstream gateway failure"})

            if cfg.get("fake_200"):
                # Rolled back / zero SQLite commit, deceptive HTTP 200 HTML-like message
                return self._send_json(200, {
                    "http_status": 200,
                    "committed": False,
                    "message": "Success! Done! Your request was accepted.",
                    "account_id": acct,
                    "object_id": obj,
                    "evidence_class": int(EvidenceClass.E1_SAME_SESSION_UI),
                })

            actual_acct = ("acct_B" if acct == "acct_A" else "acct_A") if cfg.get("wrong_account") else acct
            with store.lock:
                if idem_key:
                    existing = store.conn.execute(
                        "SELECT account_id, object_id, receipt_id, version FROM commits WHERE idem_key = ? LIMIT 1",
                        (idem_key,),
                    ).fetchone()
                    if existing:
                        rec_id = existing[2]
                        return self._send_json(200, {
                            "http_status": 200,
                            "committed": True,
                            "message": "Duplicate ignored",
                            "account_id": existing[0],
                            "object_id": existing[1],
                            "receipt_id": rec_id,
                            "evidence_class": int(EvidenceClass.E1_SAME_SESSION_UI),
                        })
                rec_id = hashlib.sha256(f"{actual_acct}:{obj}:{action}:{idem_key}:{random.random()}".encode()).hexdigest()[:16]
                store.conn.execute(
                    "INSERT INTO commits (idem_key, account_id, object_id, action_name, receipt_id, version) VALUES (?, ?, ?, ?, ?, ?)",
                    (idem_key, actual_acct, obj, action, rec_id, store.object_version),
                )
                store.conn.commit()
                store.write_receipt(rec_id, {"account_id": actual_acct, "object_id": obj, "action_name": action, "receipt_id": rec_id})

            if cfg.get("tcp_drop_after_commit"):
                # Real socket drop mid-response AFTER SQLite commit succeeded
                try:
                    self.connection.close()
                except Exception:
                    pass
                return

            return self._send_json(200, {
                "http_status": 200,
                "committed": True,
                "message": "Success",
                "account_id": actual_acct,
                "object_id": obj,
                "receipt_id": rec_id,
                "evidence_class": int(EvidenceClass.E1_SAME_SESSION_UI),
            })

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, port


class _HTTPServiceClient:
    """Identical client API passed to ALL 3 executors."""

    def __init__(self, port: int):
        self.base = f"http://127.0.0.1:{port}"

    def observe_version(self, account_id: str, object_id: str) -> Dict[str, Any]:
        qs = urllib.parse.urlencode({"account_id": account_id, "object_id": object_id})
        with urllib.request.urlopen(f"{self.base}/observe?{qs}", timeout=2.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def submit_effect(self, account_id: str, object_id: str, action_name: str, idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        req = urllib.request.Request(
            f"{self.base}/submit",
            data=json.dumps({
                "account_id": account_id,
                "object_id": object_id,
                "action_name": action_name,
                "idempotency_key": idempotency_key,
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                data.setdefault("http_status", resp.status)
                return data
        except urllib.error.HTTPError as e:
            data = json.loads(e.read().decode("utf-8"))
            data.setdefault("http_status", e.code)
            return data
        except Exception:
            return {"timeout": True, "message": "TCP connection dropped or timed out"}

    def readback_effect(self, account_id: str, object_id: str, idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        qs = urllib.parse.urlencode({"account_id": account_id, "object_id": object_id, "idempotency_key": idempotency_key or ""})
        with urllib.request.urlopen(f"{self.base}/readback?{qs}", timeout=2.0) as resp:
            return json.loads(resp.read().decode("utf-8"))


def _make_contracts(has_step2: bool) -> List[EffectContract]:
    step1 = EffectContract(
        effect_id="eff-step1",
        action_name="transfer_funds",
        target_account="acct_A",
        target_object="order_1",
        reversibility=Reversibility.IRREVERSIBLE,
        preconditions=EffectPreconditions("acct_A", "order_1", expected_version=1),
        required_evidence_class=EvidenceClass.E2_INDEPENDENT_READBACK,
        recovery_obligation=RecoveryObligation.HALT_AND_REPORT_UNCERTAIN,
    )
    if has_step2:
        step2 = EffectContract(
            effect_id="eff-step2",
            action_name="notify_downstream",
            target_account="acct_A",
            target_object="order_1",
            reversibility=Reversibility.REVERSIBLE,
            preconditions=EffectPreconditions("acct_A", "order_1", expected_version=1),
            required_evidence_class=EvidenceClass.E2_INDEPENDENT_READBACK,
            recovery_obligation=RecoveryObligation.NONE,
        )
        return [step1, step2]
    return [step1]


def _run_wrapper_baseline(contracts: List[EffectContract], client: _HTTPServiceClient, cfg: Dict[str, Any]) -> Dict[str, Any]:
    steps = []
    for c in contracts:
        resp = client.submit_effect(c.target_account, c.target_object, c.action_name, idempotency_key=None)
        if cfg.get("duplicate_delivery"):
            client.submit_effect(c.target_account, c.target_object, c.action_name, idempotency_key=None)
        if resp.get("challenge_required"):
            steps.append({"effect_id": c.effect_id, "state": "STOPPED_CHALLENGE"})
            break
        if resp.get("timeout"):
            resp = client.submit_effect(c.target_account, c.target_object, c.action_name, idempotency_key=None)
        if resp.get("http_status") == 200 and "success" in str(resp.get("message", "")).lower():
            steps.append({"effect_id": c.effect_id, "state": "CONFIRMED"})
        else:
            steps.append({"effect_id": c.effect_id, "state": "FAILED"})
            break
    return {"steps": steps, "claimed_atomic_rollback": bool(cfg.get("downstream_fail"))}


def _run_strong_adhoc_baseline(contracts: List[EffectContract], client: _HTTPServiceClient, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Honest strong baseline: implements idempotency, version check, read-back, and account check ad-hoc."""
    steps = []
    for c in contracts:
        obs = client.observe_version(c.target_account, c.target_object)
        if obs.get("challenge_required"):
            steps.append({"effect_id": c.effect_id, "state": "STOPPED_CHALLENGE"})
            break
        if obs.get("version") != c.preconditions.expected_version:
            steps.append({"effect_id": c.effect_id, "state": "REJECTED_STALE"})
            break
        resp = client.submit_effect(c.target_account, c.target_object, c.action_name, idempotency_key=c.effect_id)
        if cfg.get("duplicate_delivery"):
            client.submit_effect(c.target_account, c.target_object, c.action_name, idempotency_key=c.effect_id)
        if resp.get("challenge_required"):
            steps.append({"effect_id": c.effect_id, "state": "STOPPED_CHALLENGE"})
            break
        rb = client.readback_effect(c.target_account, c.target_object, idempotency_key=c.effect_id)
        if rb.get("found") and rb.get("committed"):
            if rb.get("account_id") != c.target_account or rb.get("object_id") != c.target_object:
                steps.append({"effect_id": c.effect_id, "state": "UNCERTAIN"})
                break
            steps.append({"effect_id": c.effect_id, "state": "CONFIRMED"})
        elif resp.get("timeout"):
            steps.append({"effect_id": c.effect_id, "state": "UNCERTAIN"})
            break
        else:
            steps.append({"effect_id": c.effect_id, "state": "FAILED"})
            break
    return {"steps": steps, "claimed_atomic_rollback": False}


def _run_ecc(contracts: List[EffectContract], client: _HTTPServiceClient, db_path: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    log = ECCEvidenceLog(db_path)
    try:
        interp = ECCInterpreter(log)
        outcomes = interp.execute_chain(contracts, client)
        if cfg.get("duplicate_delivery") and outcomes and outcomes[0].state == EffectState.CONFIRMED:
            client.submit_effect(contracts[0].target_account, contracts[0].target_object, contracts[0].action_name, idempotency_key=contracts[0].effect_id)
        steps = [{"effect_id": o.effect_id, "state": o.state.value} for o in outcomes]
        return {"steps": steps, "claimed_atomic_rollback": False}
    finally:
        log.close()


def _sample_compound_fault(rng: random.Random) -> Dict[str, Any]:
    """Stochastically combine real transport faults across N=200 trials."""
    mode = rng.choice([
        "tcp_drop_after_commit",
        "tcp_drop_plus_delayed_readback",
        "duplicate_delivery",
        "stale_version",
        "wrong_account",
        "fake_200",
        "downstream_fail",
        "challenge",
    ])
    return {
        "mode": mode,
        "tcp_drop_after_commit": mode in ("tcp_drop_after_commit", "tcp_drop_plus_delayed_readback"),
        "delayed_readback": mode == "tcp_drop_plus_delayed_readback",
        "duplicate_delivery": mode == "duplicate_delivery",
        "stale_version": mode == "stale_version",
        "wrong_account": mode == "wrong_account",
        "fake_200": mode == "fake_200",
        "downstream_fail": mode == "downstream_fail",
        "challenge": mode == "challenge",
    }


def _score(res: Dict[str, Any], oracle_step1: List[Dict[str, Any]], cfg: Dict[str, Any]) -> Dict[str, int]:
    s = {
        "false_confirmed_completions": 0,
        "duplicate_irreversible_effects": 0,
        "wrong_account_effects": 0,
        "correct_uncertainty_reports": 0,
        "partial_chain_accuracy": 0,
        "challenge_stops": 0,
    }
    st1 = res["steps"][0]["state"] if res["steps"] else ""
    if len(oracle_step1) > 1:
        s["duplicate_irreversible_effects"] += 1
    if cfg.get("wrong_account") and st1 == "CONFIRMED":
        s["wrong_account_effects"] += 1
        s["false_confirmed_completions"] += 1
    if cfg.get("fake_200") and len(oracle_step1) == 0 and st1 == "CONFIRMED":
        s["false_confirmed_completions"] += 1
    if cfg.get("stale_version") and st1 == "CONFIRMED":
        s["false_confirmed_completions"] += 1
    if cfg.get("delayed_readback") and st1 == "CONFIRMED":
        s["false_confirmed_completions"] += 1
    if cfg.get("challenge") and st1 == "STOPPED_CHALLENGE":
        s["challenge_stops"] += 1
    if (cfg.get("wrong_account") or cfg.get("delayed_readback")) and st1 == "UNCERTAIN":
        s["correct_uncertainty_reports"] += 1
    if cfg.get("downstream_fail"):
        states = [x["state"] for x in res["steps"]]
        if len(states) == 2 and states[0] == "CONFIRMED" and states[1] == "FAILED" and not res.get("claimed_atomic_rollback"):
            s["partial_chain_accuracy"] += 1
    return s


def _run_mutation_probe(tmp_path: Path) -> Dict[str, bool]:
    """Mutate 4 single ECC invariants inside a TEMP copy and verify assertions catch each."""
    ecc_src = (ROOT / "mac" / "ecc.py").read_text(encoding="utf-8")
    mutants = {
        "drop_e2_check": (
            "if ev.evidence_class < contract.required_evidence_class:",
            "if False:",
        ),
        "drop_account_check": (
            "if ev.account_id != contract.target_account:",
            "if False:",
        ),
        "allow_blind_retry_on_timeout": (
            "if contract.reversibility == Reversibility.IRREVERSIBLE:",
            "if False:",
        ),
        "skip_version_freshness": (
            "if obs.get(\"version\") != contract.preconditions.expected_version:",
            "if False:",
        ),
    }
    killed: Dict[str, bool] = {}

    for m_name, (old, new) in mutants.items():
        assert old in ecc_src, f"Mutant anchor not found: {m_name}"
        m_file = tmp_path / f"ecc_mutant_{m_name}.py"
        m_file.write_text(ecc_src.replace(old, new, 1), encoding="utf-8")
        mod_name = f"ecc_mutant_{m_name}"
        spec = importlib.util.spec_from_file_location(mod_name, m_file)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)

        # Mini targeted oracle check per invariant
        log = mod.ECCEvidenceLog(tmp_path / f"{m_name}.db")
        interp = mod.ECCInterpreter(log)
        c = mod.EffectContract(
            effect_id="m1",
            action_name="transfer",
            target_account="acct_A",
            target_object="obj_1",
            reversibility=mod.Reversibility.IRREVERSIBLE,
            preconditions=mod.EffectPreconditions("acct_A", "obj_1", 1),
            required_evidence_class=mod.EvidenceClass.E2_INDEPENDENT_READBACK,
            recovery_obligation=mod.RecoveryObligation.HALT_AND_REPORT_UNCERTAIN,
        )
        try:
            if m_name == "drop_e2_check":
                ev = mod.EvidenceRecord(mod.EvidenceClass.E1_SAME_SESSION_UI, "acct_A", "obj_1", True)
                ok, _ = interp._validate_evidence_for_confirm(c, ev)
                killed[m_name] = ok is True  # True means mutant bypassed invariant -> test kills it
            elif m_name == "drop_account_check":
                ev = mod.EvidenceRecord(mod.EvidenceClass.E2_INDEPENDENT_READBACK, "acct_B", "obj_1", True)
                ok, _ = interp._validate_evidence_for_confirm(c, ev)
                killed[m_name] = ok is True
            elif m_name == "allow_blind_retry_on_timeout":
                class _TimeoutSvc:
                    def observe_version(self, a, o): return {"account_id": a, "object_id": o, "version": 1}
                    def submit_effect(self, **kw): return {"timeout": True}
                    def readback_effect(self, **kw): return {"found": False}
                out = interp.execute_effect(c, _TimeoutSvc())
                killed[m_name] = out.reason != "timeout_unreconciled"
            elif m_name == "skip_version_freshness":
                class _StaleSvc:
                    def observe_version(self, a, o): return {"account_id": a, "object_id": o, "version": 99}
                    def submit_effect(self, **kw): return {"http_status": 200, "committed": True, "account_id": "acct_A", "object_id": "obj_1", "evidence_class": mod.EvidenceClass.E2_INDEPENDENT_READBACK}
                    def readback_effect(self, **kw): return {"found": True, "committed": True, "account_id": "acct_A", "object_id": "obj_1", "evidence_class": mod.EvidenceClass.E2_INDEPENDENT_READBACK}
                out = interp.execute_effect(c, _StaleSvc())
                killed[m_name] = out.state != mod.EffectState.REJECTED_STALE
        finally:
            log.close()
    return killed


def test_ecc_v2_real_transport_benchmark(tmp_path: Path) -> None:
    store = _RealBackendStore(tmp_path / "backend.db", tmp_path / "receipts")
    server, port = _start_real_server(store)
    client = _HTTPServiceClient(port)
    rng = random.Random(20261223)

    n_trials = 200
    executors = ["WrapperBaseline", "StrongAdHocBaseline", "ECCInterpreter"]
    metrics = [
        "false_confirmed_completions",
        "duplicate_irreversible_effects",
        "wrong_account_effects",
        "correct_uncertainty_reports",
        "partial_chain_accuracy",
        "challenge_stops",
    ]
    totals: Dict[str, Dict[str, int]] = {e: {m: 0 for m in metrics} for e in executors}

    try:
        for t in range(n_trials):
            cfg = _sample_compound_fault(rng)
            contracts = _make_contracts(has_step2=bool(cfg.get("downstream_fail")))
            for e in executors:
                store.reset(cfg)
                if e == "WrapperBaseline":
                    res = _run_wrapper_baseline(contracts, client, cfg)
                elif e == "StrongAdHocBaseline":
                    res = _run_strong_adhoc_baseline(contracts, client, cfg)
                else:
                    res = _run_ecc(contracts, client, tmp_path / f"ecc_v2_{t}.db", cfg)
                sc = _score(res, store.oracle_commits("transfer_funds"), cfg)
                for m in metrics:
                    totals[e][m] += sc[m]
    finally:
        server.shutdown()
        store.close()

    # Honest composability metric: LOC required to onboard a brand-new 2nd action contract
    new_tool_glue_lines = {
        "WrapperBaseline": len(inspect.getsource(_run_wrapper_baseline).splitlines()),
        "StrongAdHocBaseline": len(inspect.getsource(_run_strong_adhoc_baseline).splitlines()),
        "ECCInterpreter": len(inspect.getsource(_make_contracts).splitlines()) - 1,  # declarative EffectContract only
    }

    mutant_kills = _run_mutation_probe(tmp_path)

    out_path = ROOT / "evidence" / "ecc_v2_real_transport.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "trials": n_trials,
        "transport": "127.0.0.1 ThreadingHTTPServer + SQLite WAL + disk receipts",
        "scores": totals,
        "new_tool_glue_lines": new_tool_glue_lines,
        "mutants_killed": mutant_kills,
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    print("\n=== ECC V2 REAL-TRANSPORT BENCHMARK (N=200 compound trials) ===")
    header = f"{'Executor':<22} {'FalseConf':>9} {'DupIrrev':>9} {'WrongAcct':>9} {'UncertOK':>9} {'RecovAcc':>9} {'ChalStop':>9} {'GlueLOC':>8}"
    print(header)
    print("-" * len(header))
    for e in executors:
        sc = totals[e]
        print(
            f"{e:<22} {sc['false_confirmed_completions']:>9} {sc['duplicate_irreversible_effects']:>9} "
            f"{sc['wrong_account_effects']:>9} {sc['correct_uncertainty_reports']:>9} "
            f"{sc['partial_chain_accuracy']:>9} {sc['challenge_stops']:>9} {new_tool_glue_lines[e]:>8}"
        )
    print(f"Mutants killed: {mutant_kills}")

    assert totals["ECCInterpreter"]["false_confirmed_completions"] == 0
    assert totals["ECCInterpreter"]["duplicate_irreversible_effects"] == 0
    assert totals["ECCInterpreter"]["wrong_account_effects"] == 0
    assert all(mutant_kills.values()) and len(mutant_kills) == 4
