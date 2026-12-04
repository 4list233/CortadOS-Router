# #170 accounting correction specification (2026-12-02)

Owner: api_credits accounting; worker task t20261202111205-72dc8628.
No live writes, pushes or issue edits. Independent verification/review remains the parent's gate.

Acceptance: isolated `python3 -B -m unittest tests.test_api_credits tests.test_api_credit_lane`
and `python3 -B cortados_router/core.py table`; then full discovery and verify-router.

- Keep reservation upper bounds, 95% stop, expiry margin and fail-closed admission.
- Settle completed usage at published rates, split 5m/1h writes from cache_creation;
  absent breakdown uses request TTL (default 5m). Usage speed/geography override request fallback.
- Pricing source: claude-api shared/models.md and its live Pricing reference,
  https://platform.claude.com/docs/en/about-claude/pricing (read 2026-12-02).
  No supported model has a >200k premium; Haiku 5.5 alone changes at >100k.
  Cache reads are model-specific: 0.025x Fable/Mythos 5.1/5.2, 0.05x
  Opus/Sonnet 5.5, otherwise 0.1x. These verified exceptions supersede
  the brief's generic 0.1x assumption.
- Reconcile defaults to read-only JSON; explicit dry-run previews mutations.
  Writes use the existing flock + atomic ledger writer. Audit every release/baseline.
  Reservation timestamps are optional for legacy ledgers: a day-only reservation's
  earliest provable age is measured from the end of its UTC day; never guess an
  intra-day age. New reservations persist exact timestamps.
- A Console baseline is bound to the exact set of counting grants (identity,
  amount and dates). It applies only while that set matches and its timestamp
  is newer than every config baseline. Keep whole-day conservative counting.
  Refuse future times, amounts above counting grants, and backwards ledger baselines.
  Monthly spend is not rewritten.
- Prove API relay tokens reach actual SQLite columns with nonzero cache tokens.
  Do not infer historical costs from missing token columns.
- 2026-12-03: a send the API provably never received whole (the write failed part-way, or its fatal
  bad-record-MAC alert) settles at $0; it used to keep its upper bound as spend. Any other unknown ending still
  keeps it, and is now logged.
- `reconcile --console-remaining R --as-of T` may add `--console-month-spent M` (Console month to date at T; replaces
  the month's recorded days), `--day-spent D` (what this ledger held for T's UTC day at T, so it is not counted twice;
  round down when unsure) and `--source "..."` (audit trail). Spend recorded after T is added on top.
- Prepare corrections on copies only. Organization balance is not this grant's
  balance: no invented grant amount or assumed per-grant allocation.
