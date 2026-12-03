# Handback: t20261202183101-e54bb081

- Role: Stack worker; feature / built-to-last; base 5603669.
- Status: **BLOCKED — full suite has one failure; independent verification/review required**, not approved.
- Candidate: optional per-grant spend_by parsing and metadata; canonical API accounting
  module supplies the pacing reset to all scarcity consumers. Legacy preference reads
  the same target. Real counting, reservation cutoff, grant identity and budget arithmetic
  remain unchanged. No runtime dependencies.
- Draft only: docs/API-SPEND-BY-DRAFT.json. Not applied; no live config/state writes,
  API calls, deployment or push.

## Evidence
- Tracker check: clean, Live status 2026-12-02, 72 open issues, no drift.
- git diff --check: exit 0.
- Red specification commit: 4c8aaba. **Red execution NOT RUN**: shell hook rejected
  dynamic mktemp assignment, then subsequent literal isolated-home test calls were
  blocked by “cortados is temporarily unavailable (timed out), so auto mode cannot
  determine the safety of Bash right now.” Do not count this as red/green evidence.
- Focused command initially blocked, subsequently ran successfully: **142 tests, OK** (86.441 s).
  Added real accounting-window → core.api_pace integration test; focused spend-by module **7 tests, OK** (0.070 s).
  Command:
  CORTADOS_HOME=/tmp/cortados-spend-by-t20261202183101 CORTADOS_SCARCITY_REFRESH=off
  python3 -B -m unittest tests.test_api_spend_by tests.test_api_credits
  tests.test_api_pacing tests.test_api_credit_lane
- Stop gate's initial full_suite attempt timed out at 3600 s during host overload.
  Explicit full suite subsequently started after pgrep count was 1; isolated home,
  vendor-lanes config /nonexistent, scarcity refresh off, nice 10. Log:
  /tmp/cortados-spend-by-full-t20261202183101.log.
  **5739 run, 17 skipped, 1 failure**, 3531.048 s, exit 1 (5722 executed,
  5721 passed). Failure: tests.test_provider_local_index.IndexEndToEndTests.
  test_think_variant_turn_reaches_the_node_with_thinking_enabled, line 561:
  local_lane._inflight was {'pro': 1}, expected {}. Immediate isolated rerun:
  **1 test, OK**, 1.015 s. This does not erase the full-suite failure.
  The brief's known unsafe_clone_config failure did not occur.
  Suite production code matches c0a9f6d; subsequently added integration test in
  4ced5ae was verified separately (7 tests OK), while suite discovery had already
  occurred. No production code changed during the run.
- verify-router NOT RUN (requires passing full suite); new entrypoint scenario is
  also a dependency: worker brief forbids writes to .claude paths, so the protected
  verify.py was not edited. Accounting → core.api_pace is covered by the added fake test.
- Static type checking N/A: no configured checker. No fabricated type/lint evidence.
- Separate verifier and reviewer required.

## Choices / remaining risks
- [BOUNDED] A missed target retains a rolling one-hour urgent pacing window capped
  by the real counting cutoff: finite pressure, not a new expiry or permission.
- Explicit spend_by is constrained after granted and at/before the last counting
  hour. Missing preserves the old pacing cutoff and old preference expiry.
- Earliest target among counting grants is used, matching existing earliest-expiry
  behavior. It is deliberately excluded from reconciliation grant identity.
- Normal cached usage refresh must occur before routing observes a new target.
- Forecasts cannot infer mean settled turn cost from counts alone. Recommendation
  uses $143 / roughly 14 days = $10.21/day, $0.426/h. At 900 turns/h, API share needed
  is 47.3%, 23.7%, 9.5% for $0.001, $0.002, $0.005 average API turn cost, respectively.
  These are conditional budget-demand shares, not promised routed shares.
- Owner's monthly limit remains $200: December target is $190 monthly spend, not
  complete consumption of the grant. Recommended spend_by Dec 16 20:16 EST.
- Required standards path ~/code/Ai-Coding-std-workflow did not exist. Read bundled
  docs/standards/00-ENGINEERING-STANDARD.md and 01-QA-GATES.md plus cstack/LIFECYCLE.md
  instead.
