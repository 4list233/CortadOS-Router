# Batch B repair evidence — t20261203061527-29747fdf

Role: Stack worker (self-report, not independent approval).
Branch: `integrate-20261203-batch-b`; starting head `861075e`.
No merge, deployment, live configuration change, manual push, or tracker edit.

## Fixes (adopt / extend existing owners)

1. Admission extends the existing `run_procs.Tracked` owner rather than independently scanning process trees.
   `Registry.track_process` shares its record with the held backend; admission remains charged for remembered,
   identity-checked orphan helpers. No process-table subprocess runs under the admission lock.
   Red `ee70120`: 0 MB instead of 255 MB after root exit with a recorded live helper.
   Green `497d037`: 62 counting/run-ended tests pass.
   The regression also covers a failed observation and PID reuse.

2. The shim checks the decoded response is an object before indexing it.
   Non-object JSON enters the existing logged abort/error path, not an unhandled worker exception.
   Red `1187534`: TypeError for null, list, number, string and boolean responses.
   Green `47c3539`: all 16 shim transport tests pass, using real loopback HTTP.

3. The runner retains supervision, its lock, settings and unchanged workspace while its child is unreaped.
   It records `unreaped.json` and status phase `unreaped`, retries bounded stop/reap attempts,
   and only finalizes once the child is reaped. The eventual result carries `unreaped: true` and an error.
   Such an incident never auto-pushes or archives; settlement holds it for inspection.
   Red `348f0b3`: runner made only one stop attempt and finalized the unreaped child.
   Green `eb0a601`: regression proves no result, run-ended notification, settings removal or settlement
   before reaping; another regression proves no automatic push/archive.

### Bounded implementation choices and limits

- Reuse the exact tracked descendant record. Unobserved helpers orphaned between process-table samples remain
  the pre-existing limitation documented by `run_procs`; this change makes no stronger discovery claim.
- An unreaped child remains running with an explicit cleanup phase, not a falsely terminal task.
  Each stop attempt is bounded, but supervision lasts as long as the child. Operators can see that phase.
  An independently killed runner still uses the existing recovery path; this patch does not redesign recovery.
- Retain unreaped incidents in held storage even after eventual reaping, because cleanup failure warrants inspection.
- No new dependencies, routing floors, model selection rules or user-visible defaults were introduced.

## Verification commands and evidence

All tests use throwaway `CORTADOS_HOME`, `CORTADOS_SCARCITY_REFRESH=off`;
the broader runs also set `CORTADOS_VENDOR_LANES_CONFIG=/nonexistent`.
The Stack hook requires a literal temporary directory, so `mktemp` ran separately.

- `python3 -B cortados_router/core.py table`: PASS.
- `python3 -B -m unittest tests.test_backend_admission.CountingTests tests.test_run_ended`:
  62 tests, OK (75.356 s).
- `python3 -B -m unittest tests.test_provider.ShimTransportTests`: 16 tests, OK.
- `python3 -B -m unittest tests.test_verify_router`: 21 tests, OK.
- `python3 -X faulthandler -B -c 'import faulthandler,unittest; faulthandler.dump_traceback_later(180,repeat=True); unittest.main(module=None)' tests.test_provider tests.test_child_tasks tests.test_backend_admission -v`:
  **674 tests, OK, 450.525 s**.
- `git diff --check`: PASS; Python AST parsing of all four changed production files: PASS.
- Static type checker: not configured for this stdlib-only repository; no type-check claim.
- Initial `python3 -B scripts/tracker_check.py`: clean.
- Full suite: **FAIL**, one completed run through the repository's suite slot using the same
  faulthandler bootstrap with `discover -s tests -t . -v`. Output: `Ran 6071 tests in 3001.970s`,
  `FAILED (failures=13, skipped=14)`; background command exit 1. This is 6,071 total test cases,
  6,057 non-skipped, with 13 failure records (including subtests). No separate collection count was measured.
  The three-minute dump interval is diagnostic, not a test timeout.
  Raw local logs: `/tmp/batch-b-checks.PpQRHT/focused.log` and `/tmp/batch-b-checks.PpQRHT/full-suite.log`.
- All failures are in `tests.test_scarcity_poll.HoldPoolTests`. A fresh isolated run of that class passes:
  13 tests, 0.016 s. Running the same class with `patch.object(t.sc.time, "time", return_value=t.NOW+3601)`
  reproduces the exact 13 failure records in 0.015 s. The module defines `NOW = time.time()` and
  `FUTURE = NOW + 3600` at import (lines 269–270); most cases do not freeze the clock. Those supposedly
  future windows expire during a long suite. That test file was not changed by this repair.
  Logs: `/tmp/batch-b-checks.PpQRHT/hold-pool.log`, `/tmp/batch-b-checks.PpQRHT/hold-pool-aged.log`.
  No additional test or production changes were made for this out-of-scope fixture issue.
- Skip reasons: 7 integration dependencies, 5 opt-in real Stack tests, 1 unavailable hashlib.scrypt,
  1 intentional nested-lane fixture. The reported unsafe-clone case passed; the known three `/tmp/x`
  errors did not recur. `/tmp/x` was not removed or changed.
- `verify-router`: NOT RUN / BLOCKED because its required full-suite prerequisite failed.

## Scarcity live-home warning investigation

No verification code was changed. The same checker and scarcity-writing scenario already exist at main
`7bf5361`, so the attribution defect is not introduced by batch B.

- `verify.py:162–174` gives every child independent temporary HOME and CORTADOS_HOME and disables refresh.
- Its underuse scenario writes `core.STATE / "scarcity.json"` (line 728) into that temporary state.
- `Runner.written()` consequently includes the relative name `scarcity.json`.
- `live_home_check` (lines 131–147) compares the live file's mtime/size before and after for any such name.
  It has no writer identity for that file. A concurrent poller update is therefore reported as a verification failure.
- Synthetic reproduction (no live writes): before `{"scarcity.json": (1, 1)}`, after
  `{"scarcity.json": (2, 1)}`, written `{"scarcity.json"}`, verify rows 0 → 0 returns
  `FAIL: changed in the live home: scarcity.json`.
- `core.STATE` and `scarcity.STATE` both honor the throwaway CORTADOS_HOME; the inspected scenario does not name
  the real home. This supports a false-positive explanation, not evidence of a branch write to live state.
- Definitive attribution of the original Air event remains unavailable: reading its old logs over SSH was blocked
  by the task's outward-effect policy, and that route was not retried. The original warning alone cannot identify
  the writer. An independent verifier with those logs should distinguish poller timestamps from verification writes.

## Remaining independent gates

The builder does not approve this candidate. Independent verification and review are still required.
Self-reported status: BLOCKED on the full-suite failures and unresolved original Air incident attribution.
The instrumented suite completed; no hanging test was reproduced. Every sampled wait subsequently progressed,
including concurrent-suite lanes, nightly, outcome and workspace tests. This cannot identify the original Air
stall without its logs. Unittest reported 3,001.970 seconds; observed process elapsed exceeded 90 minutes
(the report's clock duration is not treated as a monotonic wall-clock measurement).

The orchestrator should track the import-time HoldPoolTests fixture expiry and the pre-existing scarcity
writer-attribution ambiguity. This worker did not edit #60 or create issues. Independent verification and
review remain required; no approval or successful stop-gate result is claimed.

# Fix round 2 — t20261203132442-cd568257

Role: Stack worker (self-report, not independent approval). Review t20261203111129-2873446a: REQUEST_CHANGES.
Starting head `9496329`. No merge, deploy or live configuration.

| finding | root cause | red | green |
|---|---|---|---|
| 1 (P1) marker write failure finalized an unreaped child | `child_tasks._run`: the `unreaped.json` write came before the reap loop, inside the runner's outer `except OSError` | `d2f9b48` (4 of 6 fail) | `ee052c8` |
| 2 (P1) no tree without `x-cortados-run-id` | `run_procs.track` reached `Registry.track_process` only inside a run scope | `2963ae6` (3 fail) | `9409b91` |
| 3 (P2) exited helpers still counted | `admission.Backend.running` trusted the watcher's cached observation | `b0c5b81` (7 fail) | `cba399d` |

1. The marker write is inside the reap loop and cannot raise (`_mark_unreaped`): retried until it succeeds, logged once
   (`task_unreaped_marker_failed`, `unreaped_marker_error` in the result). A stop attempt that raises (the same hole:
   it also reached finalization) is retried too (`_try_stop_group`). The settle's hold no longer depends on the marker:
   the runner passes `unreaped` to `_settle_workspace`.
2. `admission.Backend` knows its registry; `track` falls back to it outside a run scope. `_run_procs` stays run-keyed, so
   run-ended release and recovery are unchanged; the watcher also looks under the admission records' trees.
   A root pid of 0 or 1 (a stand-in) has no descendants: its tree would be the whole machine.
3. `Tracked.alive` re-checks each remembered helper: `os.kill(pid, 0)`, then its start time by `proc_pidinfo` (macOS,
   about 3 microseconds, measured; stdlib ctypes) against the one `ps` gave. `ps` now runs with `TZ=UTC` so both spell it
   alike in any zone. Unknown (another user's process, another OS) counts as running. A zombie is gone.
   A pgid check was not used: a live helper that calls setsid would stop counting.
   Reproduced before the change: the named test in `tests.test_provider.ReapedRecoveryTests`, HTTP 503 (21 run, 1 error).

`[BOUNDED]` choices:
- `HELPER_EXIT_S` 5 s: a truly live MCP shim still exits after its root does, so the re-check alone would leave a race
  for the same false 503. The wait is outside the registry lock, only after a retirement, only once the root is gone.
- `task_` event names: the usage view takes a task's last event as its lifecycle step and skips that prefix.
- Every provider with a resident backend now keeps the watcher's `ps` (one per 0.5 s for a backend's first 15 s, then per
  5 s, for all backends together); before, only while a child run had one.
- A helper that a main session's backend leaves behind and that never exits keeps that backend's weight: the review asked
  for exactly this, and no run end will end it.

## Verification

Throwaway `CORTADOS_HOME`, `CORTADOS_SCARCITY_REFRESH=off`, `CORTADOS_VENDOR_LANES_CONFIG=/nonexistent`, system Python
3.9.6, on code head `cba399d`.

- `core.py table`: `table v 25 ok`. `git diff --check`: clean. `tracker_check.py`: clean.
- `tests.test_backend_admission tests.test_run_ended tests.test_quota_move_admission tests.test_provider
  tests.test_child_tasks tests.test_stack_push tests.test_nested_tasks tests.test_provider_codex
  tests.test_provider_routing tests.test_live`: 1171 run, OK, 754.6 s.
- `tests.test_vendor_sandbox tests.test_vendor_lane_driver tests.test_provider_kill_reasons tests.test_provider_accounts
  tests.test_provider_responses tests.test_usage tests.test_task_watch tests.test_task_admission`: 229 run, OK.
- `ReapedRecoveryTests.test_completed_remote_tasks_at_capacity_make_room_and_stay_recoverable`: passes in the first set
  and 8 of 8 repeats.
- Full suite and `verify-router`: NOT RUN here (the brief gives the suite to an independent verifier). No static type
  checker is configured.

# Owner decisions 2026-12-03

Stack worker self-report, not independent approval. No merge, deploy or live configuration.

| decision | red | green |
|---|---|---|
| (a) a `run:ended` client ends only the runs of its own host (the owner token ends any) | `e979c6b` | `11383c1` |
| (b) a suite slot wait is bounded, 4 h by default | `72b1ea6` | `0146129` |
| (c) a repo workspace whose clone's git config cannot be parsed settles to `held/` (#182) | `afc3941`, `fe1b00d` | the commit adding this section |

(c) Root cause: `workspaces.settle` deferred on every `protect_clone` failure, and `_settle_deferred` (daily cleanup)
skipped unprotected clones, so an unparseable config kept the task in `active/` for good. Both now hold it unassessed
(`_unparseable_config`, `clone_protection_failed`); the reason names the config file and git's parse error. Nothing is
deleted and the config is not touched.

`[BOUNDED]`: only an unparseable config holds. A timeout, busy config lock or unreadable file stays deferred, because a
retry can succeed. The registry keeps the old path (`repair_error`) until the config is mended, as for any failed repair.

(c) verification: `core.py table`: `table v 25 ok`. `tests.test_workspaces tests.test_stack_push`: 226 run, OK, 200.1 s.
Full suite: NOT RUN here (an independent verifier runs it). No static type checker is configured.
