# Host task admission (owner decision 2026-12-02)

## Contract and acceptance

The Air is the default and sole session powerhouse; the Studio is protected for S1
(scoring and continuous training) and local models. Explicit Studio child sessions
are for heavy local-model work only, not general build/test parallelism.

`exec-hosts.json` accepts optional `max_concurrent_tasks` on each host:
a positive integer, or omitted/null for no cap from this feature (backward compatibility).
Every configured host should explicitly set a cap; omission/null is not the recommended policy. Each host also has
`hosting_enabled` (boolean, default true), the initial hosting toggle. The same modular
policy applies to Air, Pro, Studio and future hosts (including the home PC); there
are no hard-coded host-name admission rules. Zero, booleans,
negative numbers and strings refuse configuration loading. The default remains
configurable (`default`, then `CORTADOS_EXEC_HOST`, then an explicit `host`).
Nested workers now use that same default, not an implicit `here` override.
Explicit `here`/local aliases remain supported.

Acceptance (fakes only; throwaway state):
```sh
CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_exec_hosts tests.test_task_admission tests.test_child_tasks tests.test_nested_tasks
```

## Recommended policy

| Host | Now | Reason |
| --- | --- | --- |
| Studio | 1 | Protect S1's +1 s latency budget (#116). On 2026-12-01, 26 explicit Studio child starts competed with S1/models. Too high recreates that contention; too low prevents the occasional model-specific task. Raise to 2 only **after** the Air container trial and owner approval, per [the hybrid harness PRD](PRD-HYBRID-HARNESS-CONTAINERS.md). |
| Air | 8 | Owner choice on 2026-12-02 for the 8-core session powerhouse after 15 tasks ran 13 full suites, overloading the Air and killing conversations. Too high repeats that contention; too low restricts useful parallel child work. This is a child-count limit, not a memory guarantee: provider backend processes for tasks elsewhere are not counted. Provider/backend memory admission remains #103; one full suite per host is separate work under #110. |
| Pro | 2 | Modest owner-suggested allowance for browser/local-file tasks while preserving the interactive laptop. Lower constrains local-only work; higher increases contention with the owner. |

These are recommendations applied in the example, not hard-coded host-name rules,
and not measured proof that S1 stays within budget. Live latency/resource validation
belongs to the later approved deployment. Existing tasks are never killed by lowering
a cap: new tasks refuse until the count falls below it.

## State, locking and failures

`task_admission.guard` is the single admission primitive, invoked by `child_tasks._start`
for all starts (routed, login-mode, connector and nested; local and remote host handlers).
Only the executing host counts its own task records using the existing `_state`
liveness/recovery reader. Remote requester stubs are not local work. A queued Chrome
runner is still a running child and consumes a slot. Completed/recovered dead runners
do not consume slots. No second counter/slot ledger needs reconciliation.

An exclusive flock on `<tasks_dir>/host-task-admission.lock` spans the final count,
publication and launch. Input/Stack/workspace validation precedes admission and cannot
launch a task; malformed requests retain their original validation errors. All starts and owner switch writes on that host and its aliases share it;
separate RPC processes cannot both observe the last free slot. A crash releases
the lock; task state recovery handles an interrupted start. Completed task pruning
can race the scan, so a vanished completed record is ignored. Other read/lock errors
refuse rather than admit. The existing private tasks root protects this file.
All serving processes must share that tasks root and the same configuration.

When hosting is off or at capacity, start_task refuses with host, switch/limit and
running count. It names hosts confirmed on with room (or says none confirmed/unknown),
with the Air identified as the main host. This is an advisory snapshot, not a reservation.
Status probes use at most four parallel host RPCs with a 3 s bound per host, never vendor
CLIs. It never queues or redirects. A remote refusal is acknowledged as
`start_failed`, not an ambiguous launch. Replay of an existing requester-chosen task
id bypasses the capacity test and reaches the existing idempotency/depth checks;
it never starts an extra child. A failed pre-launch attempt rolls back its ordinary
task record, so it leaks no slot.

A capped remote target must advertise `host-task-admission` before the requester
sends a start. Upgrade all requesters and execution hosts before applying caps;
an older host is refused, not trusted to enforce an unknown field.

## Proposed live change — NOT APPLIED

The same file is installed on Pro, Air and Studio. Merge these fields into the
existing file on **all three machines**, preserving every other host field:

```json
{
  "default": "air",
  "hosts": {
    "pro": {"hosting_enabled": true, "max_concurrent_tasks": 2},
    "air": {"hosting_enabled": true, "max_concurrent_tasks": 8},
    "studio": {"hosting_enabled": true, "max_concurrent_tasks": 1}
  }
}
```

This is a **merge snippet, not a replacement hosts file**. The full non-live example
is [tables/exec-hosts.example.json](../tables/exec-hosts.example.json).
Nothing in this task changes live configuration or deploys code.

## Owner hosting switch and Live

Use MCP `host_switch` with `state: "status"` to read all hosts, or name `host` for one.
The owner's main session can set `state: "on"` or `"off"` for a named host; child
sessions are read-only. This uses a host-owned `host_switch` RPC, analogous to the
local-model switch, not a requester-side estimate. The executor persists an override
in `<tasks_dir>/hosting-switch.json` (`{"on": true|false}`), atomically with file and
directory fsync under the admission lock. This override wins `hosting_enabled`.
Malformed/unreadable override state refuses admission. Switching off stops new starts,
not existing tasks; replays remain idempotent even while off.

The host heartbeat carries the validated `hosting` block (`switch`,
`max_concurrent_tasks`, `running`, `available`). `GET /v1/cortados/live` publishes it
at `hosts.items[].hosting`, and the dashboard host card shows it. No fresh hosting
heartbeat means **unknown**, never inferred on or room available. The dashboard is
read-only for this control; the owner flips it through MCP. The same guard and task
record lifecycle must govern future container slots (#138), not an independent cap.
No containers are implemented by this change.

To change a cap, edit the same host field in each machine's
`~/.config/cortados/exec-hosts.json` (or `CORTADOS_EXEC_HOSTS_FILE`) after an approved
rollout; starts load it each time, so no admission daemon restart is required.
Keep `default: "air"` and explicit caps on every configured host. Removing/nulling a cap
remains supported for compatibility but disables count admission on that host.
To raise Studio to 2, first complete the Air container trial and obtain the owner
decision; observe S1 p50/p90 versus its baseline during deployment.
