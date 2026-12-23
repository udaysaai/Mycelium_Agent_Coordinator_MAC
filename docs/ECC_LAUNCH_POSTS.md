# ECC Launch Drafts (Zero-Hype, Raw Human Tone)

---

## 1. Hacker News Submission

Title: Effect Contract Calculus (ECC v0.1): spec and real-transport benchmark for agent side effects

Top-level comment:

I built a small deterministic interpreter called Effect Contract Calculus (ECC) while working on tool-calling agents, mostly because I kept seeing wrappers treat HTTP 200 or "Success" text as proof that an action committed.

The main thing I wanted to share upfront is the null finding from our second benchmark (N=200 trials over a local 127.0.0.1 ThreadingHTTPServer with SQLite WAL and disk receipts). Against a naive wrapper, ECC cut false confirmations from 67 to 0, duplicate irreversible commits from 90 to 0, and wrong-account effects from 31 to 0. Against a strong ad-hoc baseline that manually implements idempotency, version checks, read-back, and account matching, ECC tied on safety (0 / 0 / 0 / 63 / 22 / 21 on both).

The only difference between ECC and careful ad-hoc code in that test was putting the rules in one declarative contract interpreter instead of repeating them per tool (23 LOC vs 30 LOC in our benchmark harness).

Everything is single-machine synthetic HTTP and SQLite right now, and it does not solve CAPTCHAs or roll back irreversible actions. Full spec is in `docs/ECC_SPEC_v0.1.md`, technical report draft is in `docs/ECC_PAPER_DRAFT.md`, and the raw JSON outputs are in `evidence/ecc_falsification.json` and `evidence/ecc_v2_real_transport.json`.

Happy to get poked holes in the threat model or benchmark design.

---

## 2. Reddit Post (`r/AI_Agents`, `r/LocalLLaMA`, `r/programming`)

Title: i benchmarked a tiny contract layer for agent side effects against a strong ad-hoc baseline and they tied on safety

been working on an agent runner and kept running into the same annoying bug: timeouts after commit, fake 200 pages saying "success" with nothing written, wrong account receipts, and partial failures where step 1 committed and step 2 died.

so i wrote a small python state machine (`mac/ecc.py`) that enforces preconditions, evidence strength (`E0` to `E3`), account/object matching, no blind retry on irreversible timeouts, and append-only sqlite logging.

then i tried to falsify it with two experiments:
- exp 1 (`evidence/ecc_falsification.json`, commit `9b4d729`, in-memory mock, 700 trials per executor): naive wrapper had 300 false confirmations and 200 duplicates; a partial baseline missed version and account checks (200 false confirmations, 100 wrong account); ecc had 0/0/0.
- exp 2 (`evidence/ecc_v2_real_transport.json`, commit `38af18e`, real 127.0.0.1 http server dropping tcp sockets mid-response + sqlite wal + disk receipts, 200 compound trials): naive wrapper had 67 false confirmations, 90 duplicate irreversible commits, and 31 wrong account effects. once i gave a strong ad-hoc baseline all the right checks too, it tied ecc on every safety metric (both 0 false confirmations, 0 duplicates, 0 wrong account, 63 uncertainty reports, 22 partial chain accuracy, 21 challenge stops).

what actually changed was glue code: 23 lines for the declarative contract setup vs 30 lines of repeated ad-hoc checks, plus 4/4 single-invariant mutants caught in the test probe (`drop_e2_check`, `drop_account_check`, `allow_blind_retry_on_timeout`, `skip_version_freshness`).

not claiming to invent sagas or optimistic locking. it's just a minimal open spec (`docs/ECC_SPEC_v0.1.md`) and runnable python test harness if anyone else is tired of llm self-reports claiming "done".

---

## 3. X / Twitter Thread (4 Tweets)

Tweet 1/4:
kept seeing ai agent wrappers report "done" on fake http 200s, tcp drops after commit, and wrong-account receipts. so i built a small deterministic interpreter called ECC (`mac/ecc.py`) and tried to falsify it against a strong ad-hoc baseline instead of a strawman.

Tweet 2/4:
real-transport benchmark (127.0.0.1 HTTP + SQLite WAL + disk receipts, N=200 compound trials, commit 38af18e):

```
Executor               FalseConf DupIrrev WrongAcct UncertOK RecovAcc ChalStop GlueLOC
WrapperBaseline               67       90        31        0        0       21      17
StrongAdHocBaseline            0        0         0       63       22       21      30
ECCInterpreter                 0        0         0       63       22       21      23
```

Tweet 3/4:
honest takeaway: if you manually remember idempotency, version checks, read-back, and account matching on every tool, ad-hoc code ties ECC on safety (both 0 failures). the win here is keeping those rules in one declarative contract layer (23 vs 30 LOC) so you don't forget one check later.

Tweet 4/4:
all 4 single-invariant mutants killed (`drop_e2_check`, `drop_account_check`, `allow_blind_retry_on_timeout`, `skip_version_freshness`). doesn't defeat captchas or undo irreversible writes, and it's local synthetic transport for now. spec + raw json + draft report are in `docs/ECC_*.md`.
