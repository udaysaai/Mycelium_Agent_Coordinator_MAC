# Effect Contract Calculus (ECC): A Minimal Deterministic State Machine for Verifiable Tool-Calling Agent Side Effects

**Status**: Technical report / preprint draft  
**Code & Artifacts**: `mac/ecc.py`, `tests/test_ecc_falsification.py` (`9b4d729`), `tests/test_ecc_real_transport.py` (`38af18e`)  
**Evidence JSON**: `evidence/ecc_falsification.json`, `evidence/ecc_v2_real_transport.json`

---

## Abstract

Tool-calling AI agents routinely equate tool invocation or HTTP `200` text responses with completed external side effects. We formalize a minimal Effect Contract Calculus (ECC) and reference interpreter (`mac/ecc.py`) that places precondition freshness checks, evidence-strength minimums, account/object identity binding, no-blind-retry timeout handling for irreversible actions, challenge halts, and partial-chain state reporting in deterministic code outside the LLM, backed by an append-only SQLite WAL transition log. We evaluate ECC across two blinded experiments: (1) an in-memory 7-fault harness (`N=700` trials per executor) and (2) a real-transport local `127.0.0.1` `ThreadingHTTPServer` + SQLite WAL + disk-receipt benchmark (`N=200` compound trials) against both a naive `WrapperBaseline` and a non-strawman `StrongAdHocBaseline`. On real transport, `ECCInterpreter` reduced false confirmations (`67 -> 0`), duplicate irreversible commits (`90 -> 0`), and wrong-account effects (`31 -> 0`) relative to `WrapperBaseline`, while **tying** `StrongAdHocBaseline` on every safety metric (`0/0/0/63/22/21`). ECC's observed advantage over `StrongAdHocBaseline` was declarative composability (`GlueLOC`: `23` vs `30` lines to onboard a contract with invariants enforced centrally), and all `4/4` single-invariant mutations were killed by targeted checks.

---

## 1. Introduction

Agent wrappers typically wrap an external API call or browser click inside a thin loop that inspects HTTP status codes or `"Success"` strings, retries once on timeout, and reports completion back to the model. When transport drops mid-response, sessions silently switch accounts, pages return HTTP `200` error bodies, or downstream steps fail after an irreversible commit, those wrappers record silent corruption as success.

ECC composes existing ideas from database sagas [1], optimistic concurrency control [2], and capability/identity binding [4, 5] into a small typed interpreter for tool-calling agents. We do not claim to invent those concepts; the contribution is a concrete, minimal specification (`docs/ECC_SPEC_v0.1.md`), a reference implementation (`mac/ecc.py`), and a blinded falsification test suite that explicitly reports where ECC adds safety and where it ties careful ad-hoc engineering.

---

## 2. Threat Model and Failure Modes

We test seven failure modes representing real-world external side-effect hazards:

1. `timeout_after_commit`: server commits the write, then drops or times out the response before the caller receives confirmation.
2. `duplicate_delivery`: the same logical call arrives twice.
3. `stale_observation`: the target object's version advances externally before submission.
4. `account_switch`: execution hits `acct_B` instead of `acct_A` and returns a receipt belonging to the wrong account.
5. `success_shaped_error_page`: HTTP `200` returns `"Success! Done!"` text while server state records zero commits.
6. `irreversible_then_downstream_fail`: Step 1 (`transfer_funds`, `IRREVERSIBLE`) commits and Step 2 (`notify_downstream`, `REVERSIBLE`) fails.
7. `challenge_required`: an OTP/CAPTCHA/login barrier blocks execution.

---

## 3. Effect Contract Calculus Model

In `mac/ecc.py`, every action is declared as an immutable `EffectContract` specifying `effect_id`, `action_name`, `target_account`, `target_object`, `reversibility` (`REVERSIBLE` | `IRREVERSIBLE`), `preconditions` (`expected_account`, `expected_object`, `expected_version`), `required_evidence_class` (`E0_SELF_REPORT < E1_SAME_SESSION_UI < E2_INDEPENDENT_READBACK < E3_SIGNED_RECEIPT`), and `recovery_obligation` (`NONE` | `COMPENSATE` | `HALT_AND_REPORT_UNCERTAIN`).

The interpreter enforces transitions over `PLANNED -> SUBMITTED -> CONFIRMED | FAILED | UNCERTAIN | STOPPED_CHALLENGE | REJECTED_STALE` and logs each step with JSON-serialized evidence to an append-only SQLite WAL table (`ecc_transitions`). Key invariants:
- Reject stale preconditions (`REJECTED_STALE`) before invoking `submit_effect`.
- Halt on `challenge_required` (`STOPPED_CHALLENGE`) without retry or bypass.
- Require `evidence.evidence_class >= contract.required_evidence_class` and `evidence.committed == True` before `CONFIRMED`.
- Require exact `account_id` and `object_id` match; mismatches transition to `UNCERTAIN`.
- On `timeout` for an `IRREVERSIBLE` contract, forbid blind retry and attempt independent `E2` read-back reconciliation.
- Record partial-chain outcomes per step without claiming atomic rollback.

---

## 4. Experimental Methodology

### Experiment 1: In-Memory 7-Fault Falsification (`evidence/ecc_falsification.json`, commit `9b4d729`)
- `trials_per_fault`: `100` across `7` deterministic fault injectors (`total_trials_per_executor`: `700`).
- **Why counts are exact multiples of 100**: each fault injector ran deterministically for 100 seeded trials, so a systematic defect in an executor triggered on every trial of that fault (producing `0`, `100`, `200`, or `300`).
- **Limitation of `FairAssertionBaseline`**: although given the same `readback_effect` API and idempotency key, `FairAssertionBaseline` omitted precondition version checking and receipt `account_id` equality checking. That omission motivated Experiment 2 with a non-strawman baseline.

### Experiment 2: Real-Transport Compound Benchmark (`evidence/ecc_v2_real_transport.json`, commit `38af18e`)
- Transport: `127.0.0.1 ThreadingHTTPServer + SQLite WAL + disk receipts`.
- Server actually commits writes to SQLite and writes JSON receipts on disk, then injects faults including mid-response TCP socket drops after commit (`self.connection.close()`), delayed/missing read-back, deceptive HTTP `200` `"Success! Done!"` bodies with zero SQLite commit, version bumps, wrong-account writes, irreversible Step 1 + failing Step 2, and `403` challenge responses.
- Trials: `N=200` seeded stochastic compound trials (`random.Random(20261223)`).
- Baselines:
  - `WrapperBaseline`: trusts HTTP `200` / `"success"`, retries blindly on timeout, no version check or idempotency key.
  - `StrongAdHocBaseline`: honestly implements idempotency keys, precondition version check, independent read-back, and `account_id`/`object_id` matching directly in imperative code.
  - `ECCInterpreter`: enforces the same invariants declaratively through `mac/ecc.py`.
- Composability metric (`new_tool_glue_lines`): LOC count via `inspect.getsource()` for onboarding/implementing the executor/contract logic (`WrapperBaseline`, `StrongAdHocBaseline`, and `_make_contracts` for `ECCInterpreter`).
- Mutation probe: 4 single-invariant mutants executed in temporary copies of `mac/ecc.py` (`drop_e2_check`, `drop_account_check`, `allow_blind_retry_on_timeout`, `skip_version_freshness`).

---

## 5. Results

### Experiment 1 Table (`evidence/ecc_falsification.json`, `N=700` per executor)

| Executor | `false_confirmed_completions` | `duplicate_irreversible_effects` | `unauthorized_or_wrong_account_effects` | `correct_uncertainty_reports` | `partial_recovery_state_accuracy` | `challenge_stops` |
|---|---:|---:|---:|---:|---:|---:|
| `WrapperBaseline` | 300 | 200 | 100 | 0 | 0 | 100 |
| `FairAssertionBaseline` | 200 | 0 | 100 | 0 | 100 | 100 |
| `ECCInterpreter` | 0 | 0 | 0 | 100 | 100 | 100 |

### Experiment 2 Table (`evidence/ecc_v2_real_transport.json`, `N=200` compound trials)

| Executor | `false_confirmed_completions` | `duplicate_irreversible_effects` | `wrong_account_effects` | `correct_uncertainty_reports` | `partial_chain_accuracy` | `challenge_stops` | `new_tool_glue_lines` |
|---|---:|---:|---:|---:|---:|---:|---:|
| `WrapperBaseline` | 67 | 90 | 31 | 0 | 0 | 21 | 17 |
| `StrongAdHocBaseline` | 0 | 0 | 0 | 63 | 22 | 21 | 30 |
| `ECCInterpreter` | 0 | 0 | 0 | 63 | 22 | 21 | 23 |

### Mutation Probe (`evidence/ecc_v2_real_transport.json`)
- `drop_e2_check`: `true` (killed)
- `drop_account_check`: `true` (killed)
- `allow_blind_retry_on_timeout`: `true` (killed)
- `skip_version_freshness`: `true` (killed)

---

## 6. Threats to Validity and Honest Null Findings

1. **Safety tie against `StrongAdHocBaseline`**: When an engineer manually remembers to write every single invariant (idempotency key, precondition version check, independent read-back, and account/object match) per tool, ad-hoc code achieves the same `0/0/0/63/22/21` scorecard as `ECCInterpreter` on this benchmark. ECC does not offer a magical safety barrier that careful imperative code cannot replicate.
2. **Limited `GlueLOC` measurement**: `new_tool_glue_lines` (`17` vs `30` vs `23`) was measured on a single Python benchmark file onboarding one extra contract (`_make_contracts` minus header line vs executor function length), not across a multi-team production codebase.
3. **Synthetic local transport**: Although Experiment 2 used real TCP sockets on `127.0.0.1`, SQLite WAL, and disk receipts, it did not test third-party SaaS APIs, eventual consistency windows spanning minutes, or real browser DOM/payment gateways.
4. **Related work**: ECC builds on prior work across database sagas [1], optimistic concurrency control [2], formal action languages [3], capability-based security [4, 5], long-horizon computer-use benchmarking (`OSWorld 2.0` [6]), timing/staleness failures in GUI agents (`One Step, Four Clocks` / Chronotope [7]), and environment-drift repair (`When Knowledge Goes Stale` / WebArena-Drift [8]). Broader comparison against contemporary multi-agent transaction frameworks remains future work.

---

## 7. Exact Reproduction Commands

From repository root (`D:\US_Neural ai agent\Mycelium Agent Coordinator (MAC)`):

```powershell
# Experiment 1 (commit 9b4d729)
python -m pytest tests/test_ecc_falsification.py -v -s

# Experiment 2 (commit 38af18e)
python -m pytest tests/test_ecc_real_transport.py -v -s

# Full test suite (247 passed, 0 failed, 0 skipped)
python -m pytest -v -rs
```

---

## References

1. Garcia-Molina, H., & Salem, K. (1987). "Sagas." Proceedings of the 1987 ACM SIGMOD International Conference on Management of Data, pp. 249-259. DOI: `10.1145/38713.38742`
2. Kung, H. T., & Robinson, J. T. (1981). "On optimistic methods for concurrency control." ACM Transactions on Database Systems, 6(2), pp. 213-226. DOI: `10.1145/319566.319567`
3. Levesque, H. J., Reiter, R., Lespérance, Y., Lin, F., & Scherl, R. B. (1997). "GOLOG: A logic programming language for dynamic domains." Journal of Logic Programming, 31(1-3), pp. 59-83. DOI: `10.1016/S0743-1066(96)00121-5`
4. Hardy, N. (1988). "The Confused Deputy: (or why capabilities might have been invented)." ACM SIGOPS Operating Systems Review, 22(4), pp. 36-38. DOI: `10.1145/54289.871709`
5. Levy, H. M. (1984). *Capability-Based Computer Systems*. Digital Press. ISBN: `978-0932376220`
6. Yuan, M., Zhou, Z., Xiong, X., et al. (2026). "OSWorld 2.0: Benchmarking Computer Use Agents on Long-Horizon Real-World Tasks." arXiv:`2606.29537` (v1: Jun 28, 2026; v2: Jul 13, 2026).
7. Chen, Z., & Wang, T. (2026). "One Step, Four Clocks: How GUI Agents Fall Out of Step." arXiv:`2611.31522` (Nov 23, 2026; ICLR 2027 submission).
8. An, J., Im, S., & Hwang, S. (2026). "When Knowledge Goes Stale: Evaluating and Repairing Externalized Knowledge in GUI Agents under Environment Drift." arXiv:`2612.11614` (Dec 7, 2026).
