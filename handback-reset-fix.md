# Handback: t20261202204812-1c1fe0a7

- Role: Stack worker / routed cortados (underlying model not exposed in this relay).
- cstack 0.2.0, bug-fix / built-to-last, bundle digest 105621741f548d5871ebdb494f6624e16cd802bfca3689c7a77b5249c5da8ea9.
- Branch: wip-170-reset-pacing; base 90fd4d1; production candidate 49e06fa.
- Status: **BLOCKED on serialized full suite and independent verifier/re-review.**
- No push, merge, deploy, issue edit, vendor CLI, live-config edit, or real-state test.

## Change and root cause

Extend the existing owners, not a parallel quota implementation:
- provider/floor.py checked owner-action before unknown/stale figures. Missing figures now reach the original no-figure refusal; stale pool figures retain the original client's floor rather than using a reset credit to lower that floor.
- manual_resets.project also emitted owner-action from carried-forward full meters, missing timestamps and old samples. It now requires a non-stale window and the canonical scarcity.reading_freshness result. Existing spending blocks and raw percentages remain intact.

Scan: branch delta from 5603669, manual_resets, scarcity/reading_state, standard_usage/scarcity_v2, floor, outcome quota, quota_move and publication paths. V2 excludes missing/stale inputs separately; outcome quota validates incomplete readings before the credit bypass and its _windows path excludes stale readings. Migration requires a real vendor refusal rather than inferring fullness from missing data.

## Red then green

Commits cd8f548 and c21e2e4 contain regression tests **before** their fixes d61d38d and 49e06fa.
- First reproduction: unittest tests.test_manual_reset_full: 8 tests, 3 failures. Wrong owner-action status for invalid headroom, stale Fable pool, and stale projected meter.
- Second reproduction: test_projection_missing_or_old_sample_never_requests_owner_reset: 1 test, 2 failing subtests (None and six-hour-old timestamps).
- Final focused commands below: 32 + 119 + 168 = **319 tests, all OK**.

All tests used CORTADOS_HOME=/tmp/reset-fix.h4QvvU (created with mktemp), CORTADOS_VENDOR_LANES_CONFIG=/nonexistent, CORTADOS_SCARCITY_REFRESH=off:
```sh
python3 -B -m unittest discover -s tests -t . -p 'test_*reset*'
python3 -B -m unittest tests.test_provider_routing
python3 -B -m unittest discover -s tests -t . -p 'test_scarcity*'
```
Durations: 2.045s, 0.536s, 41.482s respectively.

## Full regression: BLOCKED

- Independently collected using unittest.defaultTestLoader.discover('tests', top_level_dir='.'): **5765**.
- **Executed by a full-suite run in this task: 0. No full-suite pass/fail counts exist.**
- Waited from approximately 21:00 through 23:04 EST, checking every five minutes. Other real full-suite processes: 24756, 55723, 87306, then 61849 (cwd another worktree).
- Initial broad pgrep waiting loop also matched shell command text; stopped it and replaced it with an executable-anchored actual-Python pattern. No suite started from either waiting job; /tmp/reset-fix-full.log was never created.
- Another worker confirmed its batch would leave the next slot free, but PID 61849 had already started concurrently with 87306. No other task's process was stopped.
- Cancelled this task's waiting job btzt8hcqv before it launched: the remaining three-hour child budget could no longer accommodate waiting for 61849 then a ~43-minute suite.
- A new serialized run is still required on this candidate:
```sh
CORTADOS_HOME=$(mktemp -d) CORTADOS_VENDOR_LANES_CONFIG=/nonexistent CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest discover -s tests -t .
```
- Known baseline test reproduced separately, unchanged:
  tests.test_stack_push.PushOnPassTests.test_unsafe_clone_config_is_refused: **1 test, 3 subtest errors**, 1.633s. include.path: git rev-parse HEAD exit 128; subsequent remote.origin.pushurl/core.fsmonitor setup: bad config line 1 in /tmp/x. This is not a completed full-suite result.

## Other gates / evidence block

- Table: **table v 25 ok**, isolated home and refresh off.
- git diff --check: clean.
- Tracker: exit 1, drift on unrelated branches codex/native-background-exams, codex/native-tool-refresh-exams, codex/recovery-failed-budget-exams; no open merged issues; Live status dated 2026-12-02. No tracker edits.
- Static types: N/A, no static type checker configured for this stdlib-only project; not type-check evidence.
- verify-router: **BLOCKED / NOT RUN**, because full-suite prerequisite is unmet. Protected verifier files untouched.
- Separate verifier/re-review remains required; builder does not approve.

## Choices / deviations

[BOUNDED] Reuse the canonical routing freshness policy for projection prompts, rather than creating a new age threshold. The provider floor retains its own existing stricter one-hour policy.
[BOUNDED] Stale high figures retain existing behavior; stale low or missing figures hold without asking the owner to spend a reset.
Deviation: full suite could not run within serialized shared-host and remaining runtime constraints. No gate was waived.
Consequential decisions are recorded in decisions.tsv. No outstanding test jobs from this task.
