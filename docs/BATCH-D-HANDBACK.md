# Handback: batch D integration

Branch `integrate-20261204-batch-d`, worker task `t20261204062838-cac4f146`, 2026-12-04. Builder report, not an approval:
the full suite and the independent review are separate tasks.

## Included

Base: release `5444413`.

| Source | Head | What |
| --- | --- | --- |
| `fix-187-188-polls-tempdirs` | `ac7abdc` | Shared poll inputs, router.db and local-node backoff, slower pulse polls, one temp root per test suite |
| `wip-150-route-command` | `76be2d4` | Read-only `/route` command in the routed-subagents mod |
| `wip-137-cost-controls` | `76cacd8` | Spend caps (**off**), partial results, cost report run by hand |
| This branch | `25394ac`, `bdb8d95` | A cancel during an unreaped spend-cap stop keeps the unreaped note |
| `fix-release-20261204a-r2` | `05904a8` | S1 retries stay inside the caller's deadline; Codex cool-downs apply per account; a broken Claude accounts section no longer fails Codex requests |
| This branch | the commit that adds this file | Pulse `live.fixture.ts` regenerated |

## Conflicts in the `05904a8` merge (`d810e07`)

One: `decisions.tsv`. Both sides added rows at the end; every row of both is kept. `core.py` and `provider/server.py`
merged without a conflict and were read afterwards.

## Effects between the branches

Read: the merged diff against `5444413` for the router package, and the docs and mod code that go with it.

- **Fixed:** #187 added `read_backoff` to the live view, but the pulse fixture was not regenerated, so
  `tests.test_pulse_fixture` failed. Regenerated with `write_live_fixture()`; the one new field is the only change.
- **Spend caps and the router.db backoff (only if caps are switched on):** the spend reading uses the same reader as the
  views. After any locked read, readings are refused for 2 to 30 s. A capped start in that time is refused; a running
  task tolerates 15 minutes.
- **`/route` and the node backoff:** no effect. `/route` asks for band R3, which does not query the local nodes.
- **S1 deadline and the router.db write retries:** a locked write now gets three attempts instead of two, each waiting up to
  10 s. A re-route with a deadline runs on its own thread and is dropped when late, so the client's wait is not extended.

For the reviewer, from #187 alone: `standard_usage.inputs` caches what it reads for up to 5 minutes. If that read falls in a
backoff, the controller plans on the quota readings alone until the next 5-minute tick. A locked read already did this;
the backoff makes it more likely. Not changed here.

## Review fixes

Worker task `t20261204080101-f0bca117`, 2026-12-04, on top of `b0c25c2`. The four findings of the independent review:

| Finding | Fix | Test |
| --- | --- | --- |
| Every reader's setup PRAGMA cleared the router.db backoff, so the hold never grew past about 2 s | `router_db.reader` counts statements only after the PRAGMA | `test_route_log_errors`: `test_successive_readers_of_a_locked_db_lengthen_the_hold` |
| Spend caps switched off while a capped task runs: spend was still read, and the end of the task waited for it | The monitor checks the switch before each reading and at the end. The task's `spend` record then reads `state: off`. Caps still ship off | `test_cost_controls`: `SwitchedOffMonitorTests` (3) |
| Pulse mod changed but still 0.6.3 | Version 0.6.4 | `test_mod_manifest` and `test_pulse_fixture` pass; neither checks the version number |
| `test_a_local_read_error_mixed_with_a_host_answer_is_still_a_stall` depended on wall-clock time | It drives the watch's injected clock from its sleep callback. Production code unchanged | The test itself |

`test_route_log_errors`, `test_task_watch`, `test_child_tasks`, `test_cost_controls`, `test_cost_controls_tasks`,
`test_pulse_fixture` and `test_mod_manifest` together, same environment as below: 347 run, OK. The full suite is a separate task.

## Tests

Before the review fixes.

With a throwaway `CORTADOS_HOME`, `CORTADOS_VENDOR_LANES_CONFIG=/nonexistent` and `CORTADOS_SCARCITY_REFRESH=off`:

| Run | Result |
| --- | --- |
| 37 focused modules at `d810e07` (list below) | 1821 run, **2 failures**, 5 skipped |
| `test_pulse_fixture`, `test_orchestrator_tree`, `test_live` after the fixture fix | 150 run, OK |
| `test_task_watch`, run again alone | 31 run, OK |
| `core.py table` | `table v 26 ok` |
| `scripts/tracker_check.py` | clean |

The two failures:

1. `test_pulse_fixture…test_live_mod_fixture_matches_live_collect`: the stale fixture above. Fixed.
2. `test_task_watch…test_a_local_read_error_mixed_with_a_host_answer_is_still_a_stall`: fixed since (Review fixes). It failed once in the long
   run, then passed 12 of 12 alone. It depends on a 0.6 s wall-clock window, and neither the test nor the watch loop
   differs from `5444413`.

Modules: `test_s1_retry`, `test_s1_breaker`, `test_codex_accounts`, `test_codex_burst_limit`, `test_quota_move_admission`,
`test_provider_routing`, `test_review_avoid`, `test_side_query_cache`, `test_route_log_errors`, `test_local_switch`,
`test_orchestrator_tree`, `test_suite_isolation`, `test_work_split`, `test_cost_controls`, `test_cost_controls_tasks`,
`test_child_tasks`, `test_nested_tasks`, `test_steer_task`, `test_task_export`, `test_task_watch`, `test_task_admission`,
`test_stack`, `test_live`, `test_live_heartbeat`, `test_office`, `test_office_tree`, `test_usage`, `test_tasks`,
`test_route_options`, `test_session_route`, `test_route_pick`, `test_mod_manifest`, `test_mod_directive`,
`test_pulse_fixture`, `test_standard_usage`, `test_router`, `test_provider`.

Not run: the full suite, `verify-router` (it follows the full suite), and the mods' own TypeScript tests, which need the
`claude` CLI. The regenerated fixture is used by the pulse mod's tests.

## Deploy notes

- **No required configuration, no new environment variables, no database change.**
- **New file `tables/spend-caps.json`:** `enabled: false`, no profiles. Checked: the switch reads false and no profile has a
  cap. Leave it off; whether caps exist at all is an open owner decision (`docs/COST-CONTROLS.md`).
- **Provider host:** update the checkout and restart the provider. This brings the S1, Codex, polling and backoff changes.
- **Execution hosts:** update the checkout. Partial results start with the next task; running tasks keep the old code.
- **Routed-subagents mod 0.4.3:** update the plugin and restart Claude Code on each machine to get `/route`. It has not been
  tried in a live desktop session.
- **Pulse mod 0.6.4:** update the plugin on each machine to get the slower polls (30 s and 60 s). The provider-side fixes
  work without it.

## Rollback

- **All of batch D, keeping the release fixes:** deploy `05904a8` and restart the provider.
- **Everything:** deploy `5444413` and restart the provider. This also brings back the S1 and Codex faults `05904a8` fixes.
- Nothing has to be migrated back. Also return the execution hosts' checkouts to the same commit. An updated mod can stay:
  `/route` only reads an endpoint that `5444413` already has.
