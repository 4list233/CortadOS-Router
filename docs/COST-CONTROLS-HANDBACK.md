# Handback: cost controls (#137)

Worker task `t20261203171958-0bf970c0`, branch `wip-137-cost-controls`. Builder report, not an approval: independent
verification and review are still to do. Design and limits: [COST-CONTROLS.md](COST-CONTROLS.md).

## Done

- Merged `origin/main` (`7bf5361`) with a merge commit. The one conflict was the import line of `child_tasks.py`; main's
  host caps and admission are unchanged.
- Applied the saved `.git-edit-137.py` edits by hand and deleted the script.
- A task over its cap stops at a safe point with the reason in `error` and `stop_reason` (only when caps are on).
- A task that does not succeed keeps a bounded, redacted `partial_result`.
- `scripts/cost_report.py` works. Its text output crashed before (`escape_controls` was called without its cap).
- Caps stay off: `tables/spend-caps.json` is unchanged, `enabled: false`, `profiles` empty.

## Changed from the saved work

- The start gate checked the whole caps table before the switch, so a disabled table with another fault would have refused
  Stack tasks. It now reads the switch first. New tests: `DisabledTests`.
- Partial results were read from the redacted log, which withholds text starting with `[`, such as `[P1] ...` findings.

## Decisions

- `[BOUNDED]` A missing or unparseable caps table counts as off, and is logged as `spend_caps_unreadable`. Reason: fail
  closed only when caps are enabled. Cost: a typo that breaks the JSON of an enabled table lifts the caps for new tasks.
- `[BOUNDED]` Setting `enabled` to false also releases tasks already running under a cap.
- `[BOUNDED]` The partial result is collected before the log's structural redaction and redacted as prose, the rule the
  normal result text already follows. **Security review should look at this one.**

## Open questions (owner)

1. `[ESCALATE]` Should caps exist at all? Stack D-17 says no; #137 proposes them.
2. If yes: the amounts, and which old profiles map to which current ones (`proposed` in the table).
3. Should the daily report be scheduled or added to the evening report? It is run by hand now.

## Commands run

All with `CORTADOS_HOME` on a throwaway folder and `CORTADOS_SCARCITY_REFRESH=off`.

| Command | Result |
| --- | --- |
| `python3 -B -m unittest tests.test_cost_controls tests.test_cost_controls_tasks` | 54 run, OK |
| Focused set: the two above plus `test_child_tasks`, `test_task_export`, `test_task_watch`, `test_task_admission`, `test_nested_tasks`, `test_steer_task`, `test_stack`, `test_stack_push`, `test_usage`, `test_usage_ledger`, `test_standard_usage`, `test_router_usage_capture`, `test_orchestrator_usage`, `test_api_spend_by`, `test_api_credits`, `test_api_credit_lane`, `test_boundary_hook`, `test_safe_text` | 911 run, OK, 5 skipped |
| `test_provider`, `test_live`, `test_live_heartbeat`, `test_office`, `test_office_tree` | 525 run, OK |
| `python3 -B cortados_router/core.py table` | `table v 25 ok` |
| `python3 -B scripts/tracker_check.py` | clean, exit 0 |
| `git diff --check` | clean |

Red first: `3577253` (saved) and `ac3892d`. At `ac3892d`, `tests.test_cost_controls` gave 26 run, 2 failures, 2 errors.
`tests.test_cost_controls_tasks` was not run at that commit.

## Not done

- Full suite: not run by the worker; the Stop gate runs it.
- `verify-router`: not run. A Stack hook blocked the command that included it, and it was not retried.
- The report was tested on fixture ledgers only, never on the live `~/.cortados`.
