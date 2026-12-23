# Effect Contract Calculus (ECC) Specification v0.1

Status: Draft specification matching reference interpreter `mac/ecc.py`  
Repository: Mycelium Agent Coordinator (MAC)  
Reference implementation: `mac/ecc.py` (commit `9b4d729`, benchmarked in commit `38af18e`)

---

## 1. Overview, Scope, and Non-Goals

Effect Contract Calculus (ECC) is a minimal, testable formalization and deterministic reference interpreter for side-effect execution in tool-calling AI agents. It does not claim to invent side-effect modeling, database sagas, optimistic concurrency control, or capability security from scratch; it composes those established ideas into a typed contract layer executed outside the LLM.

### Scope
- Define explicit effect contracts for mutating and externally observable agent actions.
- Enforce deterministic finite-state transitions using typed evidence records rather than LLM self-reports or HTTP status text alone.
- Record every state transition and evidence payload in an append-only SQLite WAL log.

### Explicit Non-Goals
- ECC does not defeat or bypass CAPTCHAs, OTP prompts, login walls, or anti-bot challenges; on `challenge_required` it halts in `STOPPED_CHALLENGE`.
- ECC cannot roll back already-committed external irreversible side effects (for example, sent emails, bank transfers, or published posts).
- ECC relies on the honesty and correctness of external evidence adapters (`observe_version`, `readback_effect`). If an adapter fabricates `E2_INDEPENDENT_READBACK`, ECC cannot detect the lie without a higher-class adapter such as `E3_SIGNED_RECEIPT`.
- ECC does not replace host-level sandboxing, OS isolation, or human-on-the-loop approval gates.

---

## 2. Canonical `EffectContract` Schema

From `mac/ecc.py`:

```python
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
```

### Enums

| Enum | Values |
|---|---|
| `Reversibility` | `REVERSIBLE`, `IRREVERSIBLE` |
| `EvidenceClass` (`IntEnum`) | `E0_SELF_REPORT = 0`, `E1_SAME_SESSION_UI = 1`, `E2_INDEPENDENT_READBACK = 2`, `E3_SIGNED_RECEIPT = 3` |
| `RecoveryObligation` | `NONE`, `COMPENSATE`, `HALT_AND_REPORT_UNCERTAIN` |
| `EffectState` | `PLANNED`, `SUBMITTED`, `CONFIRMED`, `FAILED`, `UNCERTAIN`, `STOPPED_CHALLENGE`, `REJECTED_STALE` |

Terminal states (`TERMINAL_STATES`): `CONFIRMED`, `FAILED`, `UNCERTAIN`, `STOPPED_CHALLENGE`, `REJECTED_STALE`.

---

## 3. Evidence Strength Lattice

ECC orders evidence strictly as a total chain (`IntEnum` in `mac/ecc.py`):

```text
E0_SELF_REPORT (0)
  < E1_SAME_SESSION_UI (1)
  < E2_INDEPENDENT_READBACK (2)
  < E3_SIGNED_RECEIPT (3)
```

- `E0_SELF_REPORT`: caller assertion or LLM claim with no external observation.
- `E1_SAME_SESSION_UI`: same-session HTTP response message or UI text returned by the call that submitted the effect.
- `E2_INDEPENDENT_READBACK`: separate read-back query (`readback_effect`) scoped by `idempotency_key` verifying committed state.
- `E3_SIGNED_RECEIPT`: cryptographically signed receipt emitted by the target system (reserved in schema; not exercised in the local SQLite benchmarks).

Each `EvidenceRecord` carries:
- `evidence_class: EvidenceClass`
- `account_id: str`
- `object_id: str`
- `committed: bool`
- `receipt_id: str = ""`
- `raw_status: str = ""`
- `version: Optional[int] = None`

---

## 4. Finite-State Machine and Transition Invariants

```text
                       (challenge_at_precheck)
                +----------------------------------> STOPPED_CHALLENGE
                |
                |      (account/object/version mismatch)
                +----------------------------------> REJECTED_STALE
                |
PLANNED --------+----> SUBMITTED --(challenge_on_submit)--> STOPPED_CHALLENGE
                           |
                           +--(timeout, IRREVERSIBLE)--> UNCERTAIN
                           |                                |
                           |            (E2 readback valid) +--> CONFIRMED
                           |            (unreconciled)      +--> UNCERTAIN
                           |
                           +--(valid evidence >= required)--> CONFIRMED
                           +--(account/object mismatch)-----> UNCERTAIN
                           +--(not committed / missing)-----> FAILED
```

### Deterministic Transition Invariants (no LLM involved)

1. **Precondition Freshness**: Before submitting, `observe_version(target_account, target_object)` is checked against `preconditions`. Any mismatch on `account_id`, `object_id`, or `version` transitions `PLANNED -> REJECTED_STALE` without invoking `submit_effect`.
2. **Challenge Halt**: `challenge_required` at precheck or on submit transitions immediately to `STOPPED_CHALLENGE` with no retry and no bypass.
3. **Minimum Evidence Class**: `CONFIRMED` is disallowed if `evidence.evidence_class < contract.required_evidence_class` or if `evidence.committed` is `False`. When the submit response is weaker than `required_evidence_class` (for example `E1_SAME_SESSION_UI` when `E2_INDEPENDENT_READBACK` is required), `ECCInterpreter` invokes `readback_effect` before deciding.
4. **Identity Binding**: `CONFIRMED` is disallowed if `evidence.account_id != contract.target_account` or `evidence.object_id != contract.target_object`. Identity mismatches transition to `UNCERTAIN` rather than `CONFIRMED`.
5. **No Blind Retry on Irreversible Timeout**: On `timeout` after `submit_effect` for an `IRREVERSIBLE` contract, ECC transitions `SUBMITTED -> UNCERTAIN`, forbids blind retry, and attempts independent `E2` read-back reconciliation scoped to `idempotency_key`. Only valid read-back transitions `UNCERTAIN -> CONFIRMED`; otherwise the state stays `UNCERTAIN`.
6. **Success-Shaped Error Rejection**: An HTTP `200` response whose message contains `"success"` with `committed=False` or no commit in read-back transitions to `FAILED`, not `CONFIRMED`.

---

## 5. Partial-Chain Composition Semantics

In `ECCInterpreter.execute_chain(contracts, service)`:
- Contracts execute sequentially in order.
- Execution stops on the first contract whose terminal state is not `EffectState.CONFIRMED`.
- Every executed step keeps its own terminal state in the returned `List[EffectOutcome]` and in the append-only SQLite log.
- For an irreversible Step 1 that succeeds followed by a failing Step 2, the chain records `[CONFIRMED, FAILED]`. ECC does not claim atomic rollback across heterogeneous external services.

---

## 6. Append-Only SQLite Evidence Log Schema

From `ECCEvidenceLog` in `mac/ecc.py` (WAL journal mode enabled via `PRAGMA journal_mode=WAL`):

```sql
CREATE TABLE IF NOT EXISTS ecc_transitions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    effect_id TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    reason TEXT NOT NULL,
    evidence_json TEXT
);
```

Transitions are appended with `INSERT` only; no `UPDATE` or `DELETE` methods exist on `ECCEvidenceLog`.

---

## 7. Proposed Interop Extension (MCP Tool Manifest)

An MCP server manifest (such as a hash-pinned manifest in Mycelium) can advertise ECC metadata alongside its SHA-256 `content_hash`:

```json
{
  "tool_name": "transfer_funds",
  "origin": "imported_untrusted",
  "tier": "T2",
  "content_hash": "<sha256-of-canonical-tool-definition>",
  "ecc": {
    "reversibility": "IRREVERSIBLE",
    "required_evidence_class": "E2_INDEPENDENT_READBACK",
    "recovery_obligation": "HALT_AND_REPORT_UNCERTAIN",
    "supports_idempotency_key": true,
    "readback_tool": "readback_effect"
  }
}
```

The manifest declaration is advisory metadata from untrusted origins and does not auto-promote a tool above `T2`. Runtime enforcement still checks `content_hash` pinning and evaluates evidence returned by the declared `readback_tool`.
