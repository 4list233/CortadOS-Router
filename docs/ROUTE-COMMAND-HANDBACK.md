# Handback: #150 step 7, the read-only `/route` command (t20261203172006-cf4f10c0)

Role: Stack worker, feature / built-to-last. Branch `wip-150-route-command`. Built, not reviewed.

## Done
- Saved head ffe207b confirmed (red `route.test.ts` only); origin/main 7bf5361 merged (c512019, clean, no rebase).
- `runRouteCommand` in `integrations/claude-mod/cortados-routed-subagents/hooks/register.ts`: registered at session start
  (`immediate`), text only, one `GET /v1/cortados/route-options?band=R3`, no argument accepted, nothing switched.
- `hooks/route-real.test.ts`: 9 tests on the server's real shape. `route.test.ts` is unchanged.
- Plugin README, design doc step 7 status, mod version 0.4.3.

## Fixture against the real response
The red fixture is a subset: the real answer (`route_options.collect(core, "R3")`, run with an empty home) also has
`readings`, `cloud.reference/face_floor/below_band/not_served/api_credit`, per model `ids/index/ceiling/short_of/
below_face_floor`, and per route `provider/account/reserve/window/resets_at` (`left_usd` on the API lane). `lane` may be
null, and the account is its own field (`claude` + `A`). No field the fixture has is wrong.

## Decisions ([BOUNDED], also in decisions.tsv)
- One malformed row, another band or version, or any `errors` entry refuses the whole list.
- The mod's own cut-offs: 3 s, 262,144 characters in, 1,900 out. The host HTTP API has no cancel and no streaming limit,
  so the size is checked after the body is in memory.
- Labels are reduced to printable ASCII; the token is scrubbed before and after that, then common key, bearer, URL and
  e-mail shapes, then the cut.
- `guard.test.ts`: two exact assertions on registered commands went from 3 to 4 (list now ends in `route`; the fourth
  registration failure is asserted too). They are still exact; the old values cannot hold with a fourth command.

## Evidence (Air, 2026-12-03)
- Baseline before any change, after the merge: 217 run, 213 pass, 4 fail (the red `/route` tests).
- Red commit (tests without code): 218 run, 211 pass, 7 fail (`route-real.test.ts` did not load).
- Now: `CORTADOS_HOME=<temp> CORTADOS_SCARCITY_REFRESH=off claude plugin test integrations/claude-mod/cortados-routed-subagents`
  → **226 run, 226 pass, 0 fail**, 6 files.
- `python3 -I -B .../hooks/launcher_test.py <mode>`: all 10 modes exit 0.
- `tests.test_child_tasks`: 221 run, OK.
- `tests.test_mod_manifest test_mod_directive test_boundary_hook test_pulse_fixture test_orchestrator_tree
  test_orchestrator_usage test_route_options test_session_route`: 210 run, **2 failures, inherited from main**:
  `test_live_mod_fixture_matches_live_collect` and `test_the_session_fixture_is_current` (fixtures lack main's new
  `hosting` field). The same 2 fail on a clean checkout of 7bf5361 (93 run). Commit a32d578 on
  `origin/integrate-20261203-batch-b` regenerates them; not copied here, as it belongs to that task.
- Not run by this task: `tests.test_provider` on its own and the full suite (the Stop gate runs the suite); verify-router
  (it follows a passing suite, and no Python changed).

## Open
- Main (or batch-b) must land a32d578, else the full suite fails on those two tests, whatever this branch does.
- Review by a task other than the builder.

## Not verified in a live desktop session
- That the desktop app lists and runs `/route`, that no built-in or other plugin command takes the name, and how the
  multi-line text renders.
- The live provider's answer with real accounts (no live call was made).
- The mod reaches a machine only after a plugin update and a Claude Code restart; nothing was installed.
