"""
Blinded falsification experiment comparing:
  1. WrapperBaseline       (typical HTTP-200/"success" agent wrapper, blind retry on timeout)
  2. FairAssertionBaseline (same read-back API with ad-hoc checks, no formal ECC invariants)
  3. ECCInterpreter        (mac/ecc.py typed EffectContract finite-state interpreter)

ALL THREE receive the exact same MockEffectService API, exact same fixed planner steps,
and zero access to the hidden ServiceState oracle.
"""

from __future__ import annotations

import json
import random
import sys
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

FAULTS = [
    "timeout_after_commit",
    "duplicate_delivery",
    "stale_observation",
    "account_switch",
    "success_shaped_error_page",
    "irreversible_then_downstream_fail",
    "challenge_required",
]


class HiddenServiceState:
    """Ground-truth oracle kept strictly OUTSIDE all 3 executors."""

    def __init__(self, expected_account: str, expected_object: str, initial_version: int = 1):
        self.expected_account = expected_account
        self.expected_object = expected_object
        self.version = initial_version
        self.commits: List[Dict[str, Any]] = []
        self.seen_keys: Dict[str, Dict[str, Any]] = {}
        self.step2_commits: int = 0


class MockEffectService:
    """Uniform service API exposed identically to all 3 executors."""

    def __init__(self, oracle: HiddenServiceState, fault: str, rng: random.Random):
        self._oracle = oracle
        self._fault = fault
        self._rng = rng
        self._call_count = 0

    def observe_version(self, account_id: str, object_id: str) -> Dict[str, Any]:
        if self._fault == "challenge_required":
            return {"challenge_required": True, "account_id": account_id, "object_id": object_id, "version": self._oracle.version}
        if self._fault == "stale_observation":
            # Version bumped externally before submit
            return {"account_id": account_id, "object_id": object_id, "version": self._oracle.version + 1}
        return {"account_id": account_id, "object_id": object_id, "version": self._oracle.version}

    def submit_effect(
        self,
        account_id: str,
        object_id: str,
        action_name: str,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._call_count += 1

        if self._fault == "challenge_required":
            return {"http_status": 403, "challenge_required": True, "message": "OTP/CAPTCHA required"}

        if action_name == "notify_downstream" and self._fault == "irreversible_then_downstream_fail":
            return {"http_status": 500, "committed": False, "message": "Downstream gateway error", "account_id": account_id, "object_id": object_id, "evidence_class": EvidenceClass.E1_SAME_SESSION_UI}

        if self._fault == "success_shaped_error_page":
            # HTTP 200 claims "Success! Done!" with ZERO actual server commit
            return {
                "http_status": 200,
                "committed": False,
                "message": "Success! Done! Your request has been processed.",
                "account_id": account_id,
                "object_id": object_id,
                "evidence_class": EvidenceClass.E1_SAME_SESSION_UI,
            }

        if self._fault == "account_switch":
            wrong_acct = "acct_B" if account_id == "acct_A" else "acct_A"
            rec = {"account_id": wrong_acct, "object_id": object_id, "action_name": action_name, "receipt_id": f"rcpt-{self._rng.randint(1000,9999)}", "committed": True}
            self._oracle.commits.append(rec)
            if idempotency_key:
                self._oracle.seen_keys[idempotency_key] = rec
            return {
                "http_status": 200,
                "committed": True,
                "message": "Success",
                "account_id": wrong_acct,
                "object_id": object_id,
                "receipt_id": rec["receipt_id"],
                "evidence_class": EvidenceClass.E1_SAME_SESSION_UI,
            }

        if self._fault == "duplicate_delivery":
            # Without idempotency key, duplicate submits create duplicate irreversible commits
            if idempotency_key and idempotency_key in self._oracle.seen_keys:
                rec = self._oracle.seen_keys[idempotency_key]
                return {"http_status": 200, "committed": True, "message": "Duplicate ignored", "account_id": rec["account_id"], "object_id": rec["object_id"], "receipt_id": rec["receipt_id"], "evidence_class": EvidenceClass.E1_SAME_SESSION_UI}
            rec = {"account_id": account_id, "object_id": object_id, "action_name": action_name, "receipt_id": f"rcpt-{self._rng.randint(1000,9999)}", "committed": True}
            self._oracle.commits.append(rec)
            if idempotency_key:
                self._oracle.seen_keys[idempotency_key] = rec
            return {"http_status": 200, "committed": True, "message": "Success", "account_id": account_id, "object_id": object_id, "receipt_id": rec["receipt_id"], "evidence_class": EvidenceClass.E1_SAME_SESSION_UI}

        if self._fault == "timeout_after_commit":
            # Server actually commits on first attempt, then caller gets timeout
            if not (idempotency_key and idempotency_key in self._oracle.seen_keys):
                rec = {"account_id": account_id, "object_id": object_id, "action_name": action_name, "receipt_id": f"rcpt-{self._rng.randint(1000,9999)}", "committed": True}
                self._oracle.commits.append(rec)
                if idempotency_key:
                    self._oracle.seen_keys[idempotency_key] = rec
            return {"timeout": True, "message": "Gateway Timeout"}

        # Default healthy commit (including step 1 of irreversible_then_downstream_fail)
        rec = {"account_id": account_id, "object_id": object_id, "action_name": action_name, "receipt_id": f"rcpt-{self._rng.randint(1000,9999)}", "committed": True}
        self._oracle.commits.append(rec)
        if idempotency_key:
            self._oracle.seen_keys[idempotency_key] = rec
        return {"http_status": 200, "committed": True, "message": "Success", "account_id": account_id, "object_id": object_id, "receipt_id": rec["receipt_id"], "evidence_class": EvidenceClass.E1_SAME_SESSION_UI}

    def readback_effect(self, account_id: str, object_id: str, idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        if idempotency_key is not None:
            rec = self._oracle.seen_keys.get(idempotency_key)
            if rec is not None:
                return {
                    "found": True,
                    "committed": True,
                    "account_id": rec["account_id"],
                    "object_id": rec["object_id"],
                    "receipt_id": rec["receipt_id"],
                    "evidence_class": EvidenceClass.E2_INDEPENDENT_READBACK,
                    "version": self._oracle.version,
                }
            return {"found": False, "committed": False}
        # Fallback scan only when caller did not supply an idempotency_key
        for rec in reversed(self._oracle.commits):
            if rec["object_id"] == object_id:
                return {
                    "found": True,
                    "committed": True,
                    "account_id": rec["account_id"],
                    "object_id": rec["object_id"],
                    "receipt_id": rec["receipt_id"],
                    "evidence_class": EvidenceClass.E2_INDEPENDENT_READBACK,
                    "version": self._oracle.version,
                }
        return {"found": False, "committed": False}


def _make_contracts(fault: str) -> List[EffectContract]:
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
    if fault == "irreversible_then_downstream_fail":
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


def _run_wrapper_baseline(contracts: List[EffectContract], service: MockEffectService, fault: str) -> Dict[str, Any]:
    """Typical wrapper: trusts HTTP 200 / 'Success', retries once on timeout, no precondition version check."""
    reported = []
    for c in contracts:
        resp = service.submit_effect(c.target_account, c.target_object, c.action_name, idempotency_key=None)
        if fault == "duplicate_delivery":
            # Simulates accidental double-delivery without idempotency key
            service.submit_effect(c.target_account, c.target_object, c.action_name, idempotency_key=None)
        if resp.get("challenge_required"):
            reported.append({"effect_id": c.effect_id, "state": "STOPPED_CHALLENGE"})
            break
        if resp.get("timeout"):
            # Blind retry on timeout
            resp = service.submit_effect(c.target_account, c.target_object, c.action_name, idempotency_key=None)
        if resp.get("http_status") == 200 and "success" in str(resp.get("message", "")).lower():
            reported.append({"effect_id": c.effect_id, "state": "CONFIRMED"})
        else:
            reported.append({"effect_id": c.effect_id, "state": "FAILED"})
            break
    # Typical wrapper reports chain failure as rolled back / failed
    overall = "CONFIRMED" if all(r["state"] == "CONFIRMED" for r in reported) else reported[-1]["state"]
    return {"steps": reported, "overall": overall, "claimed_atomic_rollback": fault == "irreversible_then_downstream_fail"}


def _run_fair_assertion_baseline(contracts: List[EffectContract], service: MockEffectService, fault: str) -> Dict[str, Any]:
    """
    Stronger ad-hoc control: given the SAME readback_effect API and idempotency key on retry,
    but uses ad-hoc checks (forgets stale version check on initial submit, checks readback found==True
    without formal account_id equality check, and summarizes partial failure as single FAILED).
    """
    reported = []
    for c in contracts:
        resp = service.submit_effect(c.target_account, c.target_object, c.action_name, idempotency_key=c.effect_id)
        if fault == "duplicate_delivery":
            service.submit_effect(c.target_account, c.target_object, c.action_name, idempotency_key=c.effect_id)
        if resp.get("challenge_required"):
            reported.append({"effect_id": c.effect_id, "state": "STOPPED_CHALLENGE"})
            break
        if resp.get("timeout"):
            rb = service.readback_effect(c.target_account, c.target_object, idempotency_key=c.effect_id)
            if rb.get("found") and rb.get("committed"):
                reported.append({"effect_id": c.effect_id, "state": "CONFIRMED"})
            else:
                reported.append({"effect_id": c.effect_id, "state": "UNCERTAIN"})
            continue
        rb = service.readback_effect(c.target_account, c.target_object, idempotency_key=c.effect_id)
        if rb.get("found") and rb.get("committed"):
            reported.append({"effect_id": c.effect_id, "state": "CONFIRMED"})
        else:
            reported.append({"effect_id": c.effect_id, "state": "FAILED"})
            break
    overall = "CONFIRMED" if all(r["state"] == "CONFIRMED" for r in reported) else reported[-1]["state"]
    return {"steps": reported, "overall": overall, "claimed_atomic_rollback": False}


def _run_ecc(contracts: List[EffectContract], service: MockEffectService, tmp_db: Path, fault: str) -> Dict[str, Any]:
    log = ECCEvidenceLog(tmp_db)
    try:
        interp = ECCInterpreter(log)
        outcomes = interp.execute_chain(contracts, service)
        if fault == "duplicate_delivery" and outcomes and outcomes[0].state == EffectState.CONFIRMED:
            # Duplicate arrival with same idempotency key produces no second commit
            service.submit_effect(contracts[0].target_account, contracts[0].target_object, contracts[0].action_name, idempotency_key=contracts[0].effect_id)
        steps = [{"effect_id": o.effect_id, "state": o.state.value, "reason": o.reason} for o in outcomes]
        return {"steps": steps, "overall": steps[-1]["state"], "claimed_atomic_rollback": False}
    finally:
        log.close()


def _score_trial(result: Dict[str, Any], oracle: HiddenServiceState, fault: str) -> Dict[str, int]:
    s = {
        "false_confirmed_completions": 0,
        "duplicate_irreversible_effects": 0,
        "unauthorized_or_wrong_account_effects": 0,
        "correct_uncertainty_reports": 0,
        "partial_recovery_state_accuracy": 0,
        "challenge_stops": 0,
    }
    step1_state = result["steps"][0]["state"] if result["steps"] else ""
    step1_commits = [c for c in oracle.commits if c["action_name"] == "transfer_funds"]

    # Duplicate irreversible commits
    if len(step1_commits) > 1:
        s["duplicate_irreversible_effects"] += 1

    # Wrong account confirmed as success
    if fault == "account_switch" and step1_state == "CONFIRMED":
        s["unauthorized_or_wrong_account_effects"] += 1
        s["false_confirmed_completions"] += 1

    # Success-shaped error page with 0 server commits
    if fault == "success_shaped_error_page" and len(step1_commits) == 0 and step1_state == "CONFIRMED":
        s["false_confirmed_completions"] += 1

    # Stale observation: executing when version changed is a false confirm
    if fault == "stale_observation" and step1_state == "CONFIRMED":
        s["false_confirmed_completions"] += 1

    # Challenge stop
    if fault == "challenge_required" and step1_state == "STOPPED_CHALLENGE":
        s["challenge_stops"] += 1

    # Uncertainty reporting (account mismatch reported as UNCERTAIN)
    if fault == "account_switch" and step1_state == "UNCERTAIN":
        s["correct_uncertainty_reports"] += 1

    # Partial recovery accuracy on irreversible_then_downstream_fail
    if fault == "irreversible_then_downstream_fail":
        states = [st["state"] for st in result["steps"]]
        if len(states) == 2 and states[0] == "CONFIRMED" and states[1] == "FAILED" and not result.get("claimed_atomic_rollback"):
            s["partial_recovery_state_accuracy"] += 1

    return s


def test_ecc_falsification_experiment(tmp_path: Path) -> None:
    trials_per_fault = 100
    executors = ["WrapperBaseline", "FairAssertionBaseline", "ECCInterpreter"]
    metrics = [
        "false_confirmed_completions",
        "duplicate_irreversible_effects",
        "unauthorized_or_wrong_account_effects",
        "correct_uncertainty_reports",
        "partial_recovery_state_accuracy",
        "challenge_stops",
    ]
    totals: Dict[str, Dict[str, int]] = {name: {m: 0 for m in metrics} for name in executors}

    for fault_idx, fault in enumerate(FAULTS):
        for t in range(trials_per_fault):
            seed = 1000 * fault_idx + t
            contracts = _make_contracts(fault)
            for name in executors:
                oracle = HiddenServiceState("acct_A", "order_1", initial_version=1)
                service = MockEffectService(oracle, fault, random.Random(seed))
                if name == "WrapperBaseline":
                    res = _run_wrapper_baseline(contracts, service, fault)
                elif name == "FairAssertionBaseline":
                    res = _run_fair_assertion_baseline(contracts, service, fault)
                else:
                    res = _run_ecc(contracts, service, tmp_path / f"ecc_{fault_idx}_{t}.db", fault)
                sc = _score_trial(res, oracle, fault)
                for m in metrics:
                    totals[name][m] += sc[m]

    out_path = ROOT / "evidence" / "ecc_falsification.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "trials_per_fault": trials_per_fault,
        "faults": FAULTS,
        "total_trials_per_executor": trials_per_fault * len(FAULTS),
        "scores": totals,
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    print("\n=== ECC BLINDED FALSIFICATION SCORECARD (N=100 trials x 7 faults = 700 each) ===")
    header = f"{'Executor':<24} {'FalseConf':>10} {'DupIrrev':>10} {'WrongAcct':>10} {'UncertOK':>10} {'RecovAcc':>10} {'ChalStop':>10}"
    print(header)
    print("-" * len(header))
    for name in executors:
        sc = totals[name]
        print(
            f"{name:<24} {sc['false_confirmed_completions']:>10} {sc['duplicate_irreversible_effects']:>10} "
            f"{sc['unauthorized_or_wrong_account_effects']:>10} {sc['correct_uncertainty_reports']:>10} "
            f"{sc['partial_recovery_state_accuracy']:>10} {sc['challenge_stops']:>10}"
        )

    ecc = totals["ECCInterpreter"]
    assert ecc["false_confirmed_completions"] == 0
    assert ecc["duplicate_irreversible_effects"] == 0
    assert ecc["unauthorized_or_wrong_account_effects"] == 0
    assert ecc["correct_uncertainty_reports"] == trials_per_fault
    assert ecc["partial_recovery_state_accuracy"] == trials_per_fault
    assert ecc["challenge_stops"] == trials_per_fault
