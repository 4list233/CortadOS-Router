# Partial handback: flaky tests #157 / #104 / #105

- Author task: t20261201154415-729b908a; role worker; routed model.
- Branch: fix-157-104-105-flaky-tests; base eef2ca7.
- Code candidate: a566540 (plus the preceding four commits below).
- Stack 0.2.0, built-to-last, bug-fix; digest
  sha256:105621741f548d5871ebdb494f6624e16cd802bfca3689c7a77b5249c5da8ea9.
- **Incomplete / blocked, not self-certified.** No push, merge, issue edit, service restart,
  real vendor CLI, or real model child was performed. All launched test batches finished.

## Changes and ownership

### #157 — partially repaired

1. Fake snapshot writers published an empty destination before serialization completed.
   Readers in `_wait_file` / `_wait_for` treated existence as readiness.
   New owning primitive: `tests/fixtures/fake_output.py:12`, `atomic_output`.
   Same-directory temporary file, close, then os.replace; cleanup on failure.
   Applied to the embedded child, nested and steer fakes, standalone Claude/Codex
   snapshots, and vendor-process PID snapshots. Empty marker files and append-only
   JSONL streams are not snapshots and were not changed.
   Existing existence waits now see complete snapshots from these writers.
2. `tests/test_child_tasks.py:863`: the Chrome queue test formerly used the same
   fake-argv.json for its first, queued, and unrelated child. The unrelated child could
   satisfy the queued child's readiness check while its queue marker remained.
   Each child now has its own work directory. No assertion or timeout was weakened.
3. `tests/test_provider.py:528`: the shim test scaled the production budgets by 1000
   but charged real interpreter startup and scheduling against the scaled margin.
   Now the fake transport advances logical time by the actual requested production
   timeout values. Crossing the production CLI budget emits SYNTHETIC; real
   _forward/_abort/_terminate_owner still kill the real fake-CLI parent process.
   The outer 20-second watchdog is unchanged. No production code changed.

Commits:
- 15c689f: failing premature-publication regression.
- 29240a7: failing planted startup-delay reproduction.
- 2b457ed: virtual transport budget fix.
- 6e278d4: atomic snapshots and distinct Chrome readiness paths.

**Still unresolved:** `tests/test_child_tasks.py:346` retains its 10-second
startup wait; `tests/test_steer_task.py:73` retains its 60-second wait. In the
self-steer case, ready is created after a separate subprocess with its own
60-second timeout, so the outer wait also charges runner/interpreter startup.
Atomic publication does not remove that startup-budget race. Neither timeout was
widened, retried, or suppressed. The current 20/20 results do not prove it fixed.
An explicit process-readiness/lifetime protocol needs further implementation.

Audit scope: snapshot writers in tests/fixtures, embedded FAKE / STEER_FAKE /
NESTED_FAKE, and their file-wait consumers. This is not a claim that every
wall-clock wait throughout the full repository has been made deterministic.

### #104 — test deadline separated from concurrency

`tests/test_usage.py:315-344`: freeze a module-local view clock only while executing
the five scans. Keep the 300,000 rows, writer thread, writer deadlines, and every
assertion unchanged. No global time.monotonic patch. The adjacent
test_ledger_query_time_capped remains unchanged.

Owner/contract: `provider/usage.py:222-229` deliberately interrupts overdue queries.
collect's guard catches this and publishes a usage.db source error
(`usage.py:889-899,928`); it is not an uncaught view-contract defect.
Commit a566540. No production contract or owner decision changed.

### #105 — already fixed on main

Fix: 0a1d698263edc7b2aee64b99ba2111e2358a5cc4, #117 review round 5.
`provider/server.py:3498-3522` supplies commit; it appends the fingerprint at 3507.
`provider/local_lane.py:1302-1305` commits before the non-streaming response;
1313-1315 commits before the final streaming chunks. Failed delivery is undone.
Follow-up 59c120a handles failed non-streaming delivery rollback.
No change needed or made for #105; existing test passed 20/20.

## Reproduction evidence

- `/tmp/red-157-publication.log`: permanent regression
  tests.test_fake_publication.FakePublicationTests.test_child_argv_is_not_visible_during_serialization
  observes the destination during json.dump.
  Parent: `AssertionError: True is not false : fake readiness published before serialization completed`.
  `Ran 1 test in 0.004s`, `FAILED (failures=1)`.
- `/tmp/green-157-publication.log`: same regression plus Chrome queue test:
  `Ran 2 tests in 2.809s`, `OK`.
- `/tmp/red-157-shim.log`: planted startup sleep of twice the old scaled CLI budget:
  `AssertionError: 0 != -9`; `Ran 1 test in 13.002s`, `FAILED (failures=1)`.
- Intermediate shim attempt retained that sleep but exceeded the unchanged outer
  watchdog: `/tmp/green-157-shim.log`, `Ran 1 test in 20.008s`,
  `FAILED (errors=1)`, subprocess.TimeoutExpired. This was not counted as green.
  Final test removes the real sleep with the competing real timer:
  `/tmp/green-157-shim-final.log`, `Ran 1 test in 0.082s`, `OK`.
- #104 planted stall: loaded eef2ca7:tests/test_usage.py into an isolated module;
  patched only usage.time with a wraps=time mock whose monotonic advances 100
  seconds per call. Invoked CollectTest.test_ledger_scan_does_not_block_concurrent_record.
  `/tmp/red-104-clock.log`: `sqlite3.OperationalError: interrupted`,
  `Ran 1 test in 0.420s`, `FAILED (errors=1)`.
  Same injected clock around the current test:
  `/tmp/green-104-clock.log`, `Ran 1 test in 2.016s`, `OK`.
  Concurrency plus unchanged deadline test:
  `/tmp/green-104.log`, `Ran 2 tests in 2.069s`, `OK`.

Deviation: #104's red evidence was a planted clock fault on the original committed
test, not a separate committed failing-test revision. #157 has both red commits.

## Local checks (not independent acceptance)

Each command used:
```sh
env -u CORTADOS_CHILD_TASK -u CORTADOS_WHOLE_SESSION -u CORTADOS_DELEGATE_BUDGET \
  CORTADOS_HOME=/tmp/flaky-157-home.VVqF4H \
  CORTADOS_TASKS_DIR=/tmp/flaky-157-tasks.IOAJMk \
  CORTADOS_SCARCITY_REFRESH=off \
  CORTADOS_VENDOR_LANES_CONFIG=/tmp/flaky-157-config.awJVZJ/absent.json python3 -B ...
```
Directories were allocated using mktemp before invocation. The hook refused the
original combined command with command substitutions and log writes; literal
temporary paths were used as instructed by the hook.

1. `-m unittest tests.test_usage tests.test_provider_local tests.test_steer_task tests.test_task_watch tests.test_provider tests.test_fake_publication`
   — /tmp/modules-157-safe.log:
   ```
   Ran 532 tests in 385.726s

   OK
   ```
2. `-m unittest tests.test_child_tasks.ChildTaskTests tests.test_child_tasks.ApiErrorResultTests tests.test_child_tasks.TestTasksDirGuard tests.test_child_tasks.StartTaskErrorTextTests`
   — /tmp/child-157-fake-only.log:
   ```
   Ran 220 tests in 190.357s

   OK
   ```
3. `-m unittest tests.test_provider_codex tests.test_nested_tasks tests.test_vendor_sandbox`
   — /tmp/extra-157-modules.log:
   ```
   Ran 211 tests in 153.761s

   OK
   ```
4. 20 iterations of a unittest suite containing all seven named regressions
   (shim, Chrome queue, launchd Chrome cancellation, self-steer refusal, watch timeout,
   ledger concurrency, oversized local continuation), fresh TestCase instances each
   iteration, verbosity=2 — /tmp/repeat-157-20.log:
   ```
   Ran 140 tests in 226.422s

   OK
   ```
   **Each named test: 20/20.** Ran concurrently with module batches, **not the
   full suite**; this does not satisfy the requested full-suite-load gate.
5. core.py table: `table v 24 ok`; git diff --check: exit 0.
6. Initial tracker_check: exit 1, known #125 merged branch pro-vision-guard finding.
   Stop hook attempt 1/3 subsequently failed lint with that finding plus an untracked
   unmerged shared-clone branch, sv2-equal-pace-design. Table check remained OK.
   Neither branch is owned by this task; no tracker/branch repair attempted.
   The hook feedback supplies no full-suite result and no authorization to run vendor CLIs.
7. Static type checker: not configured for this stdlib project; not type-check evidence.

## Blockers / remaining work

- Required exact focused acceptance and full suite **NOT RUN**:
  tests.test_child_tasks.InstalledClaudeTests.test_permission_modes_are_claude_choices
  runs the installed real `claude --help` at lines 358-377. The brief forbids any
  vendor CLI and forbids skipping checks. Requested explicit help-only authorization;
  none received. The fake-only batches above are honestly partial, not a green
  substitute for acceptance.
- No full-suite result exists to quote. No tests were newly skipped or relabeled.
- verify-router was read but not run: its prerequisite is a passing full suite.
- Startup readiness fixes for the watch/self-steer timeout reports remain unfinished.
- Separate verifier/reviewer required; worker provides no approval.
- Global standard at ~/.config/ai-coding/GLOBAL-AGENTS.md was absent on this host.
  Engineering standard and QA gates were read from CortadOS/repos/Ai-Coding-std-workflow.
  Lifecycle/template were available under cortados-stack/pack, not cstack.
- [BOUNDED] Reused real process termination, logical transport budgets, and a
  module-local query clock rather than changing production deadlines or contracts.
