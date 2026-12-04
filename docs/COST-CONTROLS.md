# Cost controls (#137)

Three parts. Only the first has a switch, and it is **off**.

| Part | State | Code |
| --- | --- | --- |
| Spend caps per Stack profile | Off (`tables/spend-caps.json`: `enabled: false`, no profiles) | `cortados_router/cost_controls.py`, `provider/spend.py`, `child_tasks._spend_gate` |
| Partial result of a task that did not succeed | Always on | `child_tasks.collect_partial` |
| Daily cost report | Run by hand | `scripts/cost_report.py` |

The orchestrator's model choice (issue point 4) is not changed here.

## Spend caps

`[ESCALATE]` Owner decision pending: Stack decision D-17 says no spend caps, issue #137 proposes them. Nothing under
`proposed` in the table is read by code.

**While off:** no task is refused, slowed or stopped. The start reads the switch and nothing else; the provider is not
asked, and the runner starts no monitor. A missing or unparseable table counts as off and is logged as a
`spend_caps_unreadable` event.

**To switch on:** copy confirmed entries from `proposed` to `profiles`, confirmed old names to `aliases`, set `enabled`
to true and raise `version`. Deploy the provider first: an older one has no `/v1/cortados/spend`, so capped starts would
be refused.

**While on**, for a task started with a Stack profile that has an entry:

- Spend is $-eq of the tokens recorded in the provider's `router.db`, never the CLI's own estimate. Item = the task plus
  its workers. Day = the profile's tasks on this execution host since local midnight.
- Start: refused, with the amount and the cap, when the day is spent, the ledger cannot be read, the table is invalid, or
  the task is `chrome: true` (not recorded, so not cappable).
- Running: read every 30 s. At the cap the runner waits for a safe point (no tool call open), at most 10 minutes, then
  stops the child. The task ends `failed` with `stop_reason` (`spend_cap_item`, `spend_cap_day` or `spend_unreadable`)
  and an `error` giving the spend, the cap and how it was stopped. Logs, partial result and workspace are kept.
- Unreadable spend while running: tolerated for 15 minutes, then stopped as `spend_unreadable`.
- Setting `enabled` back to false releases running tasks too: their spend is no longer read, not even at their end, and
  their `spend` record reads `state: off` with the last reading.

Limits: a cap can be passed by one reading interval plus the turn in flight. A background process the child started is
not an open tool call and is stopped with it. Stopping a sub-orchestrator cancels its workers, as any failure does.

## Partial results

A task that ends any way but `succeeded` (provider outage, crash, timeout, cancel, cap) keeps the text of its own newest
answers in `result.json`. `task_status` returns it as `partial_result`: `text`, `messages`, `omitted`, `truncated`,
`complete: false`.

- Bounded at 20,000 characters, newest messages first to be kept.
- Redacted as prose, like a normal result: the launch credentials and known secret shapes, before it is cut.
- Withheld whenever the task's logs are withheld.
- Subagents' text and the CLI's own error messages are left out. A turn still being written at the end is lost.

To go on from one, put its text in a new task's prompt. There is no automatic resume (an open owner question, below).

## Daily report

On the provider's machine:

```sh
python3 -B scripts/cost_report.py [--date YYYY-MM-DD] [--json]
```

Read-only and metadata only. It reads `router.db`, `usage.db` and `child-tasks.jsonl`, and totals by profile, task, model
and lane. Missing data prints `unknown`, never 0; a partial sum is marked `lower bound`. It is not scheduled and not yet
part of the evening report.

## Open owner questions

- `[ESCALATE]` Should spend caps exist at all, and with which amounts? See "Spend caps" above.
- `[ESCALATE]` Partial result only, no automatic resume: issue #137 left that choice to the owner. This is what is built
  now, not a decision.
