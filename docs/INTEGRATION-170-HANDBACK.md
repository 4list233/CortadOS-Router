# #170 integration handback — t20261202134530-5f1aaa5f

## Identity and status
Stack WORKER (integrator), built-to-last / bug-fix, cstack 0.2.0.
**BLOCKED: full-suite timeout and tracker drift; not ready for automatic push/deploy.**
Independent verification/review still required. No deploy, main merge, manual push,
or live ledger reconciliation performed.

Candidate: aecce1e3abda3290e8381cb4476f8aea9688ac6e.
Tested tree: 12fd08af76b6b0f0e30117b7e4724c4cd874a042 (identical to 7994123).
This handback is a subsequent documentation-only commit.

## Integration
Merged without conflicts:
- origin/fix-170-local-to-cloud at c99b23336305602dcc14c295745e6d37afc6b9e7
- origin/fix-170-api-credit-settle at dcd530dd9abb9c1be1ca41e650244749992d1470
- origin/main at ea3a52669d0182cce63325aa690623ed2f8322dc
- Per steering, origin/fix-170-backend-env-test at 77608c2.

The final merge adds ancestry only: its launcher changes were already present.
Per steering to keep one copy, retained the real subprocess test
SpawnSiteTests.test_child_model_defaults_do_not_reach_account_backends, not
the overlapping builder-only environment test. Both synthetic account directories
are checked for absence of all four alias defaults, small-fast and subagent variables.
No real account directory or vendor executable is used.
Canonical isolation remains bridge.claude_env -> child_env.backend_env; no production
integration edits were needed. Decisions are in decisions.tsv.

## Commands and evidence
Python 3.9.6 on macOS. All test runs used freshly created temporary CORTADOS_HOME,
CORTADOS_SCARCITY_REFRESH=off, CORTADOS_VENDOR_LANES_CONFIG=/nonexistent.
The hook requires mktemp and the command using its literal result in separate calls.

Focused:
```sh
nice -n 5 python3 -B -m unittest tests.test_child_env tests.test_nested_tasks tests.test_provider tests.test_provider_routing tests.test_session tests.test_subagent_mcp tests.test_api_credit_lane tests.test_api_credits tests.test_local_lane tests.test_provider_effect_boundary tests.test_provider_local_index tests.test_provider_sensitive
```
```text
Ran 1257 tests in 702.069s
OK
```
1257 executed, no skips. Log: /tmp/170-integration-focused.log
SHA256: 65bb579ad1fa585c1d7d44f2d0767c16e0c4d911baccddcab6390fb3d5733d67

Controlled fault: unittest.mock.patch.object widened child_env.BASE_ENV with
ANTHROPIC_DEFAULT_SONNET_MODEL, then ran the new test. Both account subcases failed
on the leaked variable as intended; no errors. The fault exists only in that process.
Log: /tmp/170-isolation-mutation.log
SHA256: 6bd3924815ba72719b1e634276470864005e325da85bb933e720fd1c0ccfe928

Full suite attempted once:
```sh
CORTADOS_HOME=<fresh-temp-home> CORTADOS_VENDOR_LANES_CONFIG=/nonexistent CORTADOS_SCARCITY_REFRESH=off nice -n 5 python3 -B -m unittest discover -s tests -t .
```
**BLOCKED**: the background command's 3600-second limit included waiting for the
focused run. It killed the full run before unittest's final summary.
No reliable executed/skipped counts or pass verdict exist for this partial run.
This is a harness-budget failure, not evidence of a product regression or #182.
No origin/main comparison or #182 rerun was applicable without a terminal failure.
Log: /tmp/170-integration-full.log
SHA256: 344e8efe45565042486f0bb4f315d5ffd773c0150aef3652217ef02b4c08e8d6
Next verifier must allow at least 7200 seconds for the suite alone, without a
preceding wait consuming that budget. Do not treat the partial run as a pass.

## Router verification evidence (supplementary, does not waive full-suite blocker)
```text
core.py table: table v 24 ok
git diff --check: clean
Static types: NOT APPLICABLE: no static type checker is configured for this stdlib-only project; this is not type-check evidence.
verify-router/verify.py: S1 up (health 200), all scenarios PASS on second run; overall PASS.
Live home: no new provider:verify rows; five verification-written paths unchanged.
No child wrote outside throwaway CORTADOS_HOME: 0 of 19 homes gained .cortados.
No vendor CLI probe opened: 19 homes checked.
Child pin demotion: PASS {"band": "R2", "degraded": false, "error": null, "model": "gpt-5.6-luna", "pin_demoted": "claude-sonnet-5", "provider": "codex-cli"}
tracker_check.py: exit 1, unmentioned local branch fix-170-backend-env-test; no open merged issues; Live status 1 day old.
```
First router verification failed only its live scarcity.json comparison (the live
file changed during verification); an immediate unchanged-code rerun passed.
This is a transient external-state comparison failure; writer attribution was not
established. Both runs passed the no-probe/no-child-home-write checks.
The supplemental pin test initially returned BLOCKED/degraded because its default
S1 configuration differed; rerunning with verify.py's s1_config(os.environ) settings
passed (no token values printed). Neither earlier result is concealed as a pass.

Tracker drift is unrelated branch bookkeeping, but is **not the only blocker**:
full regression remains incomplete. No gate files or tracker issues were edited.

## Reconciliation commands — instructions only, NOT executed
Read-only report:
```sh
python3 -B -m cortados_router.api_credits reconcile
```
Preview stale reservation release, then explicitly apply after owner review:
```sh
python3 -B -m cortados_router.api_credits reconcile --release-stale --dry-run
python3 -B -m cortados_router.api_credits reconcile --release-stale
```
If correcting a verified grant-specific Console baseline, substitute actual values:
```sh
python3 -B -m cortados_router.api_credits reconcile --console-remaining <USD> --as-of <ISO8601-with-offset> --dry-run
python3 -B -m cortados_router.api_credits reconcile --console-remaining <USD> --as-of <ISO8601-with-offset>
```
Use --path <ledger-copy> --config <config-copy> to rehearse on copies.
Live defaults use the operator's normal configured home; do not retain a test
CORTADOS_HOME when intentionally applying an approved live correction.
Organization balance is not a grant balance. Stale release is an audited accounting
decision, not proof that upstream billing was zero. Historical spend is not repriced.

## Remaining work
Full suite to completion, independent verifier/reviewer, tracker bookkeeping by
the top-level orchestrator, then authorized integration/deployment. No claim of
live deployment or complete acceptance.
