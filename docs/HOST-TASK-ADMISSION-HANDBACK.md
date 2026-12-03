# Handback: t20261202174430-591d2b77

## Air-cap fix round: t20261202212048-4aeeb446 (2026-12-02)

- Base: `95fe839`; worker only, not independent approval. Owning defect:
  `tables/exec-hosts.example.json:19` left the Air uncapped. Runtime defaults unchanged.
- Regression commit `ce0eed3` adds the example-policy test. Its red run reported
  `Ran 1 test`, `FAILED (failures=1)`, Air `AssertionError: None != 8`.
  The first attempted red command was blocked by the Stack shell-substitution guard;
  the committed test was then run with a literal throwaway home before the fix.
- Fix: example, README, host admission, nested-task policy and proposed-live handback
  agree on Air 8 / Pro 2 / Studio 1; reasons and compatibility are explicit.
- Focused command (literal throwaway path used for `CORTADOS_HOME`):
  `CORTADOS_HOME=<throwaway> CORTADOS_VENDOR_LANES_CONFIG=/nonexistent CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_task_admission tests.test_exec_hosts tests.test_child_tasks tests.test_nested_tasks`
  **330 run, 330 passed, 0 failures/errors/skips, 186.341 s, exit 0**.
  Raw report: `/tmp/air-eight-focused.log`. Expected fault-injection tracebacks and
  existing invalid-escape DeprecationWarnings appeared; unittest result was OK.
- `git diff --check`: exit 0. No configured static type checker (N/A, not evidence).
- Full suite and verify-router: NOT RUN, per explicit owner instruction; the
  orchestrator will run one combined integration suite. #110 suite serialization
  is not implemented here. Non-author verification/review remain pending.
- One tracker attempt: exit 1, only unrelated unindexed branches
  `codex/native-background-exams`, `codex/native-tool-refresh-exams`,
  `codex/recovery-failed-budget-exams` (#184); no merged-branch/open-issue drift.
  No retries or changes to those branches. Runner push may remain blocked;
  orchestrator must push if needed. No live paths were read or written.
- Exact proposed merge into the same `~/.config/cortados/exec-hosts.json` on
  **each** of Air, Pro and Studio, preserving all other fields (**NOT APPLIED**):

  ```json
  {
    "default": "air",
    "hosts": {
      "air": {"hosting_enabled": true, "max_concurrent_tasks": 8},
      "pro": {"hosting_enabled": true, "max_concurrent_tasks": 2},
      "studio": {"hosting_enabled": true, "max_concurrent_tasks": 1}
    }
  }
  ```

The original build evidence below is historical and is not a final-candidate gate pass.

## Identity and status

- Role: Stack worker; routed session `t20261202174430-591d2b77-d5`.
- Branch: `task/t20261202174430-591d2b77`; base `5603669`; code candidate `b358ce7`.
- Pack: cstack 0.2.0, feature / built-to-last; digest
  `105621741f548d5871ebdb494f6624e16cd802bfca3689c7a77b5249c5da8ea9`.
- **BLOCKED: fresh final full-suite run and independent acceptance/review remain outstanding.**
  This is a builder report, not approval. No live config, hosting switch, deployment,
  issue edit or manual push was performed.

## What changed / scope

Extended the existing host config and canonical child task lifecycle. New
`task_admission.guard` serializes host-owned toggle/cap admission through launch;
`hosting_control` owns RPC/control/discovery, with `child_tasks.host_switch` as the
runtime entrypoint. Reused `_state` for capped counts (remote stubs excluded),
existing idempotent starts, cancellation, rollback and host RPC. Uncapped starts
read the switch but do not depend on unrelated historical task records.

Fields: `hosting_enabled` (bool, default true), `max_concurrent_tasks` (positive
integer or null/omitted). Persistent executor-local owner override:
`<tasks_dir>/hosting-switch.json`; switch and admission share the durable
`host-task-admission.lock`. Owner MCP `host_switch` reads/flips named hosts;
child sessions may read but cannot flip. Off/cap refusals name hosts confirmed
on with room, never redirect or queue. Availability is advisory, not a reservation.

Live/dashboard read a validated, freshness-bound hosting heartbeat block. Missing
or stale hosting status is unknown. Dashboard control is via the owner MCP tool,
not a new browser write endpoint. Air is the explicit configured default even
for nested workers. All hosts use the same policy; containers must reuse this
guard/task lifecycle (#138), not a second slots cap. Container launch work is not
part of this branch; contract was sent to the container worker.

The proposed shared config is in [HOST-TASK-ADMISSION.md](HOST-TASK-ADMISSION.md)
and the full example in `tables/exec-hosts.example.json`: Studio on/1, Pro on/2,
Air on/8. **Not applied.** Owner decision 2026-12-02: cap the 8-core Air at 8 after
15 tasks ran 13 full suites, overloading it and killing conversations. Every configured
host should set a cap; missing/null stays uncapped only for compatibility. Studio 2
requires the Air container trial and owner approval. Backend memory admission (#103)
and one full suite per host (#110) remain separate work.

## Red / green and attempts

- `64101d0` red schema/admission tests: 5 run, 4 failures + 1 error.
- `26f4239` admission implementation; local/remote concurrent starts exercised.
- Owner steering expanded scope to uniform hosting toggles.
- `4251164` toggle red tests: 11 run, 3 errors (missing control API).
- `fa8675e` toggle/control/Live implementation: 167 focused OK.
- Historical full run exposed validation ordering and an exact-root assertion
  needing the durable host lock. Follow-up child regressions exposed uncapped
  starts unnecessarily reading corrupt historical records; repaired in `b358ce7`.
- Four rollback assertions now expect **exactly the host lock**, not arbitrary
  leftover files. Replay still asserts exactly one task id and the lock's presence.
  No regression test was removed or skipped; no protected acceptance file changed.

## Final-candidate focused evidence

Environment: Air, macOS, system Python 3.9, stdlib only; fake Claude/transport/
launchctl; isolated tasks/config from `tests.__init__`.
Shell home used:
`/var/folders/0w/77g8bc_926bgn26dfr79jt5m0000gn/T/tmp.sM2K5AY6cb`.
Every Python test command below had that throwaway `CORTADOS_HOME` and
`CORTADOS_SCARCITY_REFRESH=off`. No real vendor CLI was opened.

```text
python3 -B -m unittest tests.test_child_tasks tests.test_nested_tasks tests.test_review_avoid tests.test_provider_sensitive.McpLocalOptionTests tests.test_task_admission tests.test_hosting_view
Ran 358 tests in 399.587s
OK
raw: /tmp/hosting-repaired-child.log

python3 -B -m unittest tests.test_exec_hosts tests.test_hosting_view tests.test_subagent_mcp tests.test_live_heartbeat tests.test_live
Ran 153 tests in 25.510s
OK
raw: /tmp/hosting-final-view.log

python3 -B cortados_router/core.py table
table v 25 ok

python3 -B scripts/tracker_check.py
72 open issues; no merged-branch/open-issue drift; no untracked unmerged branch
Live status age 0 days; result: clean

git diff --check
exit 0; no output
```

The two focused commands overlap on hosting-view tests; their counts must not be
summed as a unique-suite inventory. Earlier native hook-host tests on the unchanged
final `register.ts` source: `claude plugin test integrations/claude-mod/cortados-routed-subagents`,
213 pass / 0 fail, 4 files, 8.77 s (`/tmp/cap-mod.log`).
No static type checker is configured: **N/A, not type-check evidence**.
Changed Python modules were imported/executed by the focused commands; no separate
configured lint tool exists beyond patch hygiene.

## Full regression: explicitly NOT a final PASS

Command requested by the brief (literal throwaway home substituted after a hook
refused shell substitution):
```sh
CORTADOS_HOME=<throwaway> CORTADOS_VENDOR_LANES_CONFIG=/nonexistent CORTADOS_SCARCITY_REFRESH=off nice -n 10 python3 -B -m unittest discover -s tests -t .
```

Historical superseded run, `/tmp/cap-full.log`:
```text
Ran 5742 tests in 4364.907s
FAILED (failures=2, skipped=17)
```
5742 accounted, 5725 executed, 5723 passed, 2 failed, 0 errors, 17 skipped, exit 1.
Failures: `test_start_task_refuses_bad_local_and_chrome` and
`test_a_replayed_remote_start_returns_the_existing_review`; both pass in the final
358-test command. This run overlapped subsequent source edits and is **not**
immutable final-candidate evidence. The brief's known Stack-push failure did not
occur in this run.

A subsequent superseded full run (`/tmp/hosting-full.log`, task `btob2puqp`) was
stopped after the repair changed the candidate. It is incomplete, not green evidence.
No full regression has completed on `b358ce7`.

Owner steering at 19:20 required checking
`pgrep -f "unittest discover" | wc -l` and waiting at least five minutes whenever
the count is >=2. Checks returned 14, 15, 15, 15, then 13; no further full suite
was started. The Air was overloaded and safety-classifier calls repeatedly timed
out as well. **Fresh final full regression is BLOCKED by the fleet load rule.**

Per verify-router, its real-entrypoint scenario script was **NOT RUN** because the
full suite has not passed. Table validation above is supporting evidence only,
not a substitute for that script or final regression.

## Gates / choices / handoff

| Gate | Builder status |
| --- | --- |
| QA-01 authority | Owner brief + steering followed; no new owner decision taken |
| QA-02 structure | Modular policy/control owners; stdlib only; patch hygiene OK |
| QA-03 behavior | PASS in final focused commands (counts above) |
| QA-04 complete regression | BLOCKED: fresh final full run required |
| QA-05 integration | Fake executor RPC, MCP, heartbeat validator and Live projection tested; no live browser/deploy validation |
| QA-06 build | Imports/runtime in focused tests; no new dependency or packaging system |
| QA-07 performance | Concurrency invariant tested across RPC processes; live S1 +1 s budget not measured; recommended caps are not a latency guarantee |
| QA-08 independent handoff | BLOCKED pending verifier and separate reviewer |
| QA-09 release | N/A: no deployment authorized |

[BOUNDED] Switch override lives on the executor, not a requester config copy.
Live uses heartbeat freshness rather than SSH on every dashboard poll. Admission
preserves cheap preflight errors and does not count old records for uncapped hosts.
All consequential decisions are appended to `decisions.tsv`.

Next authorized work: obtain a fleet-safe full-suite slot, run the full command
on this candidate, then verify-router if green; independent verifier/reviewer
must accept the exact integrated candidate. Do not merge/deploy or apply the
config based solely on these focused results. Live S1/resource observation and
future Windows/container runtime integration are not claimed by this task.
