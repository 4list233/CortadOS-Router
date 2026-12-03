# Run ended: releasing a finished child's backends

When a child task's run ends (finished, failed, timed out, cancelled, runner crashed) on any host, that host tells the
provider, and the provider closes every backend of that run within 60 s. Before this, a run that ended on another host
kept its backends until the idle and tool-wait limits (up to 3 h).

## Contract

`POST /v1/cortados/runs/ended`, body `{"run_id": "<[A-Za-z0-9_-]{8,64}>"}` and nothing else, at most 1 KiB.

| answer | when |
|---|---|
| 200 `{"ok": true, "repeat": bool, "closed": n, "processes": n, "recoverable": n}` | always for a valid body; an unknown or repeated id closes nothing more. Counts only. |
| 400 / 411 / 408 / 413 | malformed or extra field / no content-length / slow body / over 1 KiB |
| 401 / 403 | no or unknown token / a client token without `run:ended` |

Auth: the owner token or a client token with the scope **`run:ended`**, which opens this one method and path. It can be
added to a host's existing `live:heartbeat` client or be a client of its own (no host binding of its own).

## What the provider does

- **Remembers the run as ended** in memory: at most 4096 runs (about 600 KB) for `CHILD_RUN_MAX_S` (6 h by default, the
  longest a run can last, so the longest an abandoned client of it could keep asking). A provider restart needs no memory:
  it ends every backend anyway.
- **Closes everything of that run**: idle, tool-waiting and in-turn conversations, openings in flight, one-shots, side
  queries, search and vendor processes, local and API bindings, and the `ReapedConversation` records (never rebuilt).
  Each backend's whole process tree (Codex app-server, MCP shim, helpers) gets SIGTERM, then SIGKILL after 2 s. The
  provider remembers the descendants it saw under each backend (pid and start time; every 0.5 s while it is young, then
  every 5 s), so helpers of a CLI that crashed earlier end too; a remembered pid is signalled only while it is still that
  process. A helper started and orphaned between two looks is not found. The work
  runs on daemon threads, outside the registry lock and the HTTP handler; each session has its own closing thread, so a
  hung close holds up nothing else. A close that fails is retried on every reaper tick (20 s) and logged until it is gone.
  A turn being relayed to a local node or the API has no process here: its binding goes, the relay ends at its timeout.
- **Refuses later requests** of that run before routing or spend: HTTP 400 `invalid_request_error`,
  `x-should-retry: false`. A refusal, not a one-shot: the run's client is confirmed dead, so a reply would be spent quota
  nobody reads. No failure tombstone is installed for the run's conversations.
- **Converges without the signal for local runs**: every reaper tick treats a run that `child-tasks.jsonl` says finished
  or was cancelled as ended, even when its conversation awaits a tool result. For a remote run whose signal never
  arrives, `TOOL_WAIT_S` and `CHILD_RUN_MAX_S` stay the backstop.

**Whose sessions.** A child's run id is its task id, carried on every conversation from its construction and through
rebuild, recovery, branch and local rebind. Workers of a sub-orchestrator have their own ids, so a parent's end leaves
them alone. The run id is part of the conversation identity, so one conversation cannot belong to two run ids.

**A run id is never reused after its end.** The #166 re-queue resumes inside the same runner, before the run is over; the
signal goes after the runner's final attempt. A new attempt after that is a new task with a new id.

## Sender (`cortados_router/run_ended.py`, called by `child_tasks.py`)

- Sent only when the child's recorded process group is confirmed gone; otherwise `still_running` is kept and retried.
- Durable: `run-ended.json` in the task dir, written atomically and fsynced as `owed` before the first post, by the runner
  or by `_recover`. If that write fails, `run_ended: owed` in `result.json` still makes it owed; a result from before this
  feature has no such field and is never signalled. Posts have a 3 s timeout, follow no redirect and use no proxy.
- Retried by the runner after it published the result (2, 5, 10 s apart, then every 15 s, up to 60 s in all), by the
  host's 60 s heartbeat job, and by `status`, `wait`, `list` and the daily pass. The runner's own retry is the simplest
  path that meets 60 s. The heartbeat job covers a dead runner: it runs the ordinary recovery (`_recover`) of any
  task whose lock is free, which first stops a surviving child group, and then signals. Given up after 6 h (`expired`).
- Token: the host's `heartbeat.json` `token_file`, posted only to that config's `provider_url`. Read by the sender when it
  posts; never in the child's env, argv, logs or records. **There is no owner-token fallback.**
- Reported as `run_ended` in `result.json` (the first attempt) and in `task_status` (the latest), one of: `sent`, `owed`,
  `still_running`, `unsupported` (404), `refused` (401/403), `rejected` (other 3xx/4xx), `no_token` (no heartbeat config
  or token), `not_routed` (login mode), `not_started` (no child ever ran), `expired`. Only `owed` and `still_running`
  are retried.

## Threat model

A stolen `run:ended` token can end a run whose id it knows (a denial of service), or fill the ended memory so late
requests of other ended runs are no longer refused. It cannot read, route, spend, list runs or post heartbeats for
another host. The task directory is writable by the child, so nothing in it names the URL or the token; a child can at
most delay its own cleanup, which the backstop bounds.

## Rollout (owner; nothing here is done by the code)

1. Deploy the provider (Air), then the hosts. In the other order each task reports `unsupported` or `refused`, harmlessly.
2. Add `"run:ended"` to each host's entry in the Air's `clients.json` (`scopes`), next to `live:heartbeat`. Re-read without
   a restart. An older provider refuses the WHOLE file for an unknown scope, so do this only after step 1.
3. Check a task's `task_status` shows `run_ended: sent`. A host without `heartbeat.json` shows `no_token`.
