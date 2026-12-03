# Handback: t20261202173859-d598d601

| Field | Value |
|---|---|
| Role | Stack worker; routed cortados session |
| Pack | cstack 0.2.0; feature / built-to-last; digest 105621741f548d5871ebdb494f6624e16cd802bfca3689c7a77b5249c5da8ea9 |
| Source candidate | task/t20261202173859-d598d601 @ **01c70af** (base 5603669) |
| Author task | t20261202173859-d598d601 |
| Status | **BLOCKED on full regression and independent review. Do not merge/deploy yet.** |
| Stop gate | attempt 1: full_suite timed out after 3600s; NOT PASS |
| Review | Separate task required; builder does not approve |

## What changed and why

New canonical policy/observation owner `cortados_router/manual_resets.py`;
live `tables/manual-resets.json` keys existing lane:pool identities.
Effective remaining capacity scales static pacing, v2 and cost/burn, while
raw vendor usage remains intact. Scarcity's existing locked cache publication
persists observed consumption exactly once.

The later owner amendment **is implemented**: while a reset remains, run to
**100%, not 95%**. Cover static/held spent checks, v2 cap including weak-size
penalty, 5-hour gate/scarcity, provider floors/reservations and S1 outcome
projected-quota/last-hour stops. Identity, freshness and independent pool checks
remain. At expiry or after last consumption, existing stop policies resume.

New `provider/quota_move.py` recognizes bounded vendor-error diagnostics,
marks actual exhaustion without fabricating a sample, and reroutes/retries once
under the request deadline. A replacement keeps history, policy and child
metadata and holds its lock through reply/history publication. Messages and
Responses JSON/SSE tests prove the move and next continuation; no permitted
subscription fallback gives a retryable unavailable answer, not a tombstone.
Usage/live/dashboard and route notes expose “reset available: owner action”.

## QA evidence

### Red → green
* Original scope: `ebcfc09` (six expected import errors) → `22c10df`
  (initial 95%-stop implementation; superseded by owner amendment).
* Amendment: `d2c47a9` (four demonstrated failing full-meter tests) and
  `dc81378` (three demonstrated missing migration errors) → **01c70af**.
* Earlier failed provider regression (35 failures, 8 errors) was traced to a new
  test mutating the shared SESSION_FACTORIES map. Fixed by cloning the map per
  test; clean-process rerun passed. No existing test or production guard was
  weakened to hide that fixture contamination.

### Focused regression
* **754 tests, OK, 252.020s**, final cross-component production behavior:
  `/tmp/manual-reset-candidate-focused.log`.
* After adding a further durable-refusal/consumption test:
  **28 reset-specific tests, OK, 2.138s**.
* Other supporting runs: 227 provider/wire/tombstone/rebuild tests OK (144.912s,
  `/tmp/manual-reset-provider-focused-final.log`); 296 downstream-door tests OK
  (77.570s, `/tmp/manual-reset-doors-focused.log`).
* Final focused command (isolated home; refresh off; vendor-lanes config absent):
  `python3 -B -m unittest tests.test_manual_resets tests.test_manual_reset_full tests.test_manual_reset_quota tests.test_scarcity_poll tests.test_reading_state tests.test_resources tests.test_pace_tiebreak tests.test_standard_usage tests.test_scarcity_v2 tests.test_usage tests.test_live tests.test_scarcity_accounts tests.test_router_accounts tests.test_s1_outcome tests.test_provider_routing tests.test_provider_codex tests.test_provider_responses tests.test_provider.FailedSessionTombstoneTests tests.test_provider.RebuildTests`.
* Supplemental real CLI on synthetic state: `core.py standard` returned raw
  Codex 90% with two resets as **effective 30.0%, K=33.00** (3 × vendor K=11).
  Assertion passed. Smoke wrapper: `/tmp/manual-reset-cli-check.py`; no real
  state/vendor probes used.

### Full regression — BLOCKED
* **5761 collected**, independently counted by unittest discovery.
* **No completed full-suite executed/result count.** Do not confuse collected
  inventory or focused counts with full regression.
* Early foreground attempt auto-backgrounded after the tool's 600s foreground
  cap, with only ten more minutes allowed; deliberately stopped and restarted
  with a two-hour allowance. Another preliminary run was stopped when freezing
  source, and the final old-scope run was stopped on the owner amendment.
  Logs: `/tmp/manual-resets-full-suite.log`,
  `/tmp/manual-resets-full-suite-2h.log`,
  `/tmp/manual-resets-final-suite.log`. None is a pass.
* The stop hook independently ran full_suite and **timed out after 3600s**.
* Shared host then reported **13, 17, 14, 19, 18, 18, 18** matching full-suite
  processes on successive checks. The orchestrator directed no new full suite
  when `pgrep -f "unittest discover" | wc -l` is >=2; wait five minutes/check.
  I ran focused tests instead and did not add another manual full suite.
* Required serialized command still outstanding:
  `CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off CORTADOS_VENDOR_LANES_CONFIG=/nonexistent nice -n 10 python3 -B -m unittest discover -s tests -t .`
  with >=2h allowance after the shared host is available.
* Brief's known `test_stack_push...test_unsafe_clone_config_is_refused` failure
  was not reached/reported by a completed run here; it is not waived.

### Other gates
* `core.py table`: **table v 25 ok**.
* `git diff --check`: clean.
* AST syntax: seven initial changed Python files parsed; subsequent focused
  imports/tests cover all additional changed Python modules.
* Type checking: **NOT APPLICABLE: no static type checker is configured for this
  stdlib-only project; this is not type-check evidence.**
* Latest tracker: clean, 72 open issues; Live status dated 2026-12-02.
* verify-router: **BLOCKED / not run** because its full-suite prerequisite has
  not passed. Protected `.claude` verifier scenarios and task files untouched.
  Real synthetic standard-entrypoint smoke above is supplemental, not a
  substitute for the required verify-router evidence block.

## Choices, deviations, remaining risks

* [BOUNDED] Canonical separate per-pool live file; count is the initial grant,
  remaining count is initial minus persisted observed consumption.
* [BOUNDED] Near zero <=10%, after observed 100% or a real vendor rejection,
  same reset epoch/window/pool/login and increasing successful sample.
* [FIXED] Remaining capacity is vendor size × (1 + unconsumed resets), not a
  cumulative lifetime metric; raw unit costs and meter percentages stay intact.
* [FIXED] Owner's 100%-while-held amendment supersedes earlier 95% decision rows.
* [BOUNDED] No assumed independent Fable grant. The general weekly gate still
  binds its models; authorize sub-pool credits explicitly if the owner wants them.
* [BOUNDED] Quota migration retries a bridge-backed subscription once. It does
  not implement Local/API/vendor replacements or widen restrictive pins.
  Exhaustion classifier deliberately recognizes known vendor error forms only;
  real new CLI variants require a fixture, not broader assistant-text matching.
* [BOUNDARY] Missing history cannot prove prior consumption. Do not delete
  manual_reset_state during an active grant; missed full/near-zero readings do
  not automatically spend a reset credit.
* Air draft: `docs/MANUAL-RESETS.md` contains the exact **unapplied** config:
  Claude A 1 until 2026-12-07T19:00Z; B 1 until 2026-12-09T12:00Z;
  Codex 2 until **2026-12-09T04:47Z**, not approximate December 8 in the brief.
  Epochs were read-only from execution-host scarcity.json; revalidate on the Air.
* No deploy, push, issue edit, vendor CLI, live-config write or real-state test.
  Commits are local. Runner publication requires its own passing gate.
* Tool safety-classifier outages initially blocked tests/commits; it recovered
  after the gate timeout. First BLOCKED handoff was superseded by this repair.
* Global ~/.config/ai-coding path absent; standards read from local
  Ai-Coding-std-workflow checkout; lifecycle/template from cortados-stack/pack.
* **Next:** serialize full suite on 01c70af's source; required verify-router
  evidence; independent verifier/reviewer; then human-authorized integration and
  deployment/config application. Do not treat this builder handback as approval.

## decisions.tsv

Consequential choices, updated owner requirement and infrastructure blockers
are appended to the repository decision log. No #60 edits by this worker.
