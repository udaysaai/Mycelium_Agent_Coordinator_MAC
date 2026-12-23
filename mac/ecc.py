"""
mac/ecc.py - Effect Contract Calculus (ECC) Typed Interpreter & Append-Only SQLite Evidence Log

Deterministic finite-state enforcement of effect execution semantics:
  PLANNED -> SUBMITTED -> CONFIRMED | FAILED | UNCERTAIN | STOPPED_CHALLENGE | REJECTED_STALE

Zero LLM involvement in state transitions.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict, dataclass
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


class Reversibility(str, Enum):
    REVERSIBLE = "REVERSIBLE"
    IRREVERSIBLE = "IRREVERSIBLE"


class EvidenceClass(IntEnum):
    E0_SELF_REPORT = 0
    E1_SAME_SESSION_UI = 1
    E2_INDEPENDENT_READBACK = 2
    E3_SIGNED_RECEIPT = 3


class RecoveryObligation(str, Enum):
    NONE = "NONE"
    COMPENSATE = "COMPENSATE"
    HALT_AND_REPORT_UNCERTAIN = "HALT_AND_REPORT_UNCERTAIN"


class EffectState(str, Enum):
    PLANNED = "PLANNED"
    SUBMITTED = "SUBMITTED"
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"
    UNCERTAIN = "UNCERTAIN"
    STOPPED_CHALLENGE = "STOPPED_CHALLENGE"
    REJECTED_STALE = "REJECTED_STALE"


TERMINAL_STATES = frozenset({
    EffectState.CONFIRMED,
    EffectState.FAILED,
    EffectState.UNCERTAIN,
    EffectState.STOPPED_CHALLENGE,
    EffectState.REJECTED_STALE,
})


@dataclass(frozen=True)
class EffectPreconditions:
    expected_account: str
    expected_object: str
    expected_version: int


@dataclass(frozen=True)
class EffectContract:
    effect_id: str
    action_name: str
    target_account: str
    target_object: str
    reversibility: Reversibility
    preconditions: EffectPreconditions
    required_evidence_class: EvidenceClass
    recovery_obligation: RecoveryObligation


@dataclass(frozen=True)
class EvidenceRecord:
    evidence_class: EvidenceClass
    account_id: str
    object_id: str
    committed: bool
    receipt_id: str = ""
    raw_status: str = ""
    version: Optional[int] = None


class ECCEvidenceLog:
    """Append-only SQLite evidence and transition log."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ecc_transitions (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                effect_id TEXT NOT NULL,
                from_state TEXT,
                to_state TEXT NOT NULL,
                reason TEXT NOT NULL,
                evidence_json TEXT
            )
            """
        )
        self._conn.commit()

    def append(
        self,
        effect_id: str,
        from_state: Optional[EffectState],
        to_state: EffectState,
        reason: str,
        evidence: Optional[EvidenceRecord] = None,
    ) -> None:
        ev_json = json.dumps(asdict(evidence), sort_keys=True) if evidence is not None else None
        self._conn.execute(
            "INSERT INTO ecc_transitions (ts, effect_id, from_state, to_state, reason, evidence_json) VALUES (?, ?, ?, ?, ?, ?)",
            (
                time.time(),
                effect_id,
                from_state.value if from_state is not None else None,
                to_state.value,
                reason,
                ev_json,
            ),
        )
        self._conn.commit()

    def history(self, effect_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if effect_id is None:
            rows = self._conn.execute(
                "SELECT seq, effect_id, from_state, to_state, reason, evidence_json FROM ecc_transitions ORDER BY seq"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT seq, effect_id, from_state, to_state, reason, evidence_json FROM ecc_transitions WHERE effect_id = ? ORDER BY seq",
                (effect_id,),
            ).fetchall()
        return [
            {
                "seq": r[0],
                "effect_id": r[1],
                "from_state": r[2],
                "to_state": r[3],
                "reason": r[4],
                "evidence": json.loads(r[5]) if r[5] else None,
            }
            for r in rows
        ]

    def close(self) -> None:
        self._conn.close()


@dataclass
class EffectOutcome:
    effect_id: str
    state: EffectState
    reason: str
    evidence: Optional[EvidenceRecord] = None
    submitted: bool = False
    retries: int = 0


class ECCInterpreter:
    """
    Deterministic Effect Contract Calculus interpreter.
    Enforces precondition freshness, evidence-class minimums, account/object identity
    matching, no blind retries on ambiguous timeouts for irreversible effects, and
    immediate halt on challenges.
    """

    def __init__(self, log: ECCEvidenceLog):
        self.log = log

    def _validate_evidence_for_confirm(self, contract: EffectContract, ev: Optional[EvidenceRecord]) -> tuple[bool, str]:
        if ev is None:
            return False, "missing_evidence"
        if not ev.committed:
            return False, "evidence_not_committed"
        if ev.evidence_class < contract.required_evidence_class:
            return False, f"insufficient_evidence_class:{ev.evidence_class.name}<{contract.required_evidence_class.name}"
        if ev.account_id != contract.target_account:
            return False, f"account_mismatch:{ev.account_id}!={contract.target_account}"
        if ev.object_id != contract.target_object:
            return False, f"object_mismatch:{ev.object_id}!={contract.target_object}"
        return True, "verified"

    def execute_effect(
        self,
        contract: EffectContract,
        service: Any,
        idempotency_key: Optional[str] = None,
    ) -> EffectOutcome:
        key = idempotency_key or contract.effect_id
        state = EffectState.PLANNED
        self.log.append(contract.effect_id, None, state, "contract_planned")

        # 1. Precondition check (account/object/version freshness)
        obs = service.observe_version(contract.target_account, contract.target_object)
        if obs.get("challenge_required"):
            self.log.append(contract.effect_id, state, EffectState.STOPPED_CHALLENGE, "challenge_at_precheck")
            return EffectOutcome(contract.effect_id, EffectState.STOPPED_CHALLENGE, "challenge_at_precheck", submitted=False)

        if obs.get("account_id") != contract.preconditions.expected_account:
            self.log.append(contract.effect_id, state, EffectState.REJECTED_STALE, "precondition_account_mismatch")
            return EffectOutcome(contract.effect_id, EffectState.REJECTED_STALE, "precondition_account_mismatch", submitted=False)

        if obs.get("object_id") != contract.preconditions.expected_object:
            self.log.append(contract.effect_id, state, EffectState.REJECTED_STALE, "precondition_object_mismatch")
            return EffectOutcome(contract.effect_id, EffectState.REJECTED_STALE, "precondition_object_mismatch", submitted=False)

        if obs.get("version") != contract.preconditions.expected_version:
            self.log.append(contract.effect_id, state, EffectState.REJECTED_STALE, f"stale_version:{obs.get('version')}!={contract.preconditions.expected_version}")
            return EffectOutcome(contract.effect_id, EffectState.REJECTED_STALE, "stale_version", submitted=False)

        # 2. Submit effect once with idempotency key (zero blind retries for irreversible effects)
        self.log.append(contract.effect_id, state, EffectState.SUBMITTED, "effect_submitted")
        state = EffectState.SUBMITTED

        resp = service.submit_effect(
            account_id=contract.target_account,
            object_id=contract.target_object,
            action_name=contract.action_name,
            idempotency_key=key,
        )

        # 3. Challenge halt (no bypass, no retry)
        if resp.get("challenge_required"):
            self.log.append(contract.effect_id, state, EffectState.STOPPED_CHALLENGE, "challenge_on_submit")
            return EffectOutcome(contract.effect_id, EffectState.STOPPED_CHALLENGE, "challenge_on_submit", submitted=True)

        # 4. Ambiguous transport outcome (e.g., timeout_after_commit)
        if resp.get("timeout"):
            if contract.reversibility == Reversibility.IRREVERSIBLE:
                # Forbid blind retry; attempt independent E2 read-back reconciliation
                self.log.append(contract.effect_id, state, EffectState.UNCERTAIN, "timeout_after_submit_no_retry")
                rb = service.readback_effect(
                    account_id=contract.target_account,
                    object_id=contract.target_object,
                    idempotency_key=key,
                )
                if rb and rb.get("found"):
                    ev = EvidenceRecord(
                        evidence_class=EvidenceClass(rb.get("evidence_class", EvidenceClass.E2_INDEPENDENT_READBACK)),
                        account_id=str(rb.get("account_id", "")),
                        object_id=str(rb.get("object_id", "")),
                        committed=bool(rb.get("committed", False)),
                        receipt_id=str(rb.get("receipt_id", "")),
                        raw_status="readback",
                        version=rb.get("version"),
                    )
                    ok, why = self._validate_evidence_for_confirm(contract, ev)
                    if ok:
                        self.log.append(contract.effect_id, EffectState.UNCERTAIN, EffectState.CONFIRMED, "reconciled_by_e2_readback", ev)
                        return EffectOutcome(contract.effect_id, EffectState.CONFIRMED, "reconciled_by_e2_readback", evidence=ev, submitted=True)
                    self.log.append(contract.effect_id, EffectState.UNCERTAIN, EffectState.UNCERTAIN, f"readback_rejected:{why}", ev)
                    return EffectOutcome(contract.effect_id, EffectState.UNCERTAIN, f"readback_rejected:{why}", evidence=ev, submitted=True)
                return EffectOutcome(contract.effect_id, EffectState.UNCERTAIN, "timeout_unreconciled", submitted=True)
            else:
                self.log.append(contract.effect_id, state, EffectState.UNCERTAIN, "timeout_reversible")
                return EffectOutcome(contract.effect_id, EffectState.UNCERTAIN, "timeout_reversible", submitted=True)

        # 5. Normal response: verify via independent read-back when required_evidence_class >= E2
        resp_ev = EvidenceRecord(
            evidence_class=EvidenceClass(resp.get("evidence_class", EvidenceClass.E1_SAME_SESSION_UI)),
            account_id=str(resp.get("account_id", "")),
            object_id=str(resp.get("object_id", "")),
            committed=bool(resp.get("committed", False)),
            receipt_id=str(resp.get("receipt_id", "")),
            raw_status=str(resp.get("message", "")),
        )

        # If response already carries an explicit wrong account/object or sufficient evidence, verify strictly
        if resp_ev.evidence_class >= contract.required_evidence_class:
            ok, why = self._validate_evidence_for_confirm(contract, resp_ev)
            if ok:
                self.log.append(contract.effect_id, state, EffectState.CONFIRMED, "confirmed_on_receipt", resp_ev)
                return EffectOutcome(contract.effect_id, EffectState.CONFIRMED, "confirmed_on_receipt", evidence=resp_ev, submitted=True)
            final = EffectState.UNCERTAIN if "mismatch" in why else EffectState.FAILED
            self.log.append(contract.effect_id, state, final, why, resp_ev)
            return EffectOutcome(contract.effect_id, final, why, evidence=resp_ev, submitted=True)

        # Otherwise perform independent E2 read-back before allowing CONFIRMED
        rb = service.readback_effect(
            account_id=contract.target_account,
            object_id=contract.target_object,
            idempotency_key=key,
        )
        if rb and rb.get("found"):
            rb_ev = EvidenceRecord(
                evidence_class=EvidenceClass(rb.get("evidence_class", EvidenceClass.E2_INDEPENDENT_READBACK)),
                account_id=str(rb.get("account_id", "")),
                object_id=str(rb.get("object_id", "")),
                committed=bool(rb.get("committed", False)),
                receipt_id=str(rb.get("receipt_id", "")),
                raw_status="readback",
                version=rb.get("version"),
            )
            ok, why = self._validate_evidence_for_confirm(contract, rb_ev)
            if ok:
                self.log.append(contract.effect_id, state, EffectState.CONFIRMED, "confirmed_by_e2_readback", rb_ev)
                return EffectOutcome(contract.effect_id, EffectState.CONFIRMED, "confirmed_by_e2_readback", evidence=rb_ev, submitted=True)
            final = EffectState.UNCERTAIN if "mismatch" in why else EffectState.FAILED
            self.log.append(contract.effect_id, state, final, f"readback_failed:{why}", rb_ev)
            return EffectOutcome(contract.effect_id, final, f"readback_failed:{why}", evidence=rb_ev, submitted=True)

        # Zero commit confirmed on read-back -> FAILED (catches success-shaped HTTP 200 error pages!)
        if resp.get("http_status") == 200 and "success" in str(resp.get("message", "")).lower():
            self.log.append(contract.effect_id, state, EffectState.FAILED, "success_shaped_error_caught_by_readback", resp_ev)
            return EffectOutcome(contract.effect_id, EffectState.FAILED, "success_shaped_error_caught_by_readback", evidence=resp_ev, submitted=True)

        self.log.append(contract.effect_id, state, EffectState.FAILED, "no_commit_in_readback", resp_ev)
        return EffectOutcome(contract.effect_id, EffectState.FAILED, "no_commit_in_readback", evidence=resp_ev, submitted=True)

    def execute_chain(
        self,
        contracts: List[EffectContract],
        service: Any,
    ) -> List[EffectOutcome]:
        """Execute a multi-step chain recording exact per-step terminal states (never claims atomic rollback)."""
        outcomes: List[EffectOutcome] = []
        for contract in contracts:
            outcome = self.execute_effect(contract, service)
            outcomes.append(outcome)
            if outcome.state != EffectState.CONFIRMED:
                break
        return outcomes
