# Proposal: a `blocked` end state for child tasks whose tool calls the auto-mode classifier denied (#166)

Status: **approved by the owner 2026-12-01 with the recommended (first-listed) answer to all 13 [ESCALATE] items of
§7; stages A and B (report by cause, the `blocked` state) built on branch fix-166-blocked-state-ab (task
t20261201142501-fb08f5ad); stage C (the automatic re-queue, §4) built on branch fix-166-stage-c (task
t20261201184411-d838c7d6; the §4.2 build-time checks (a)–(c) verified with the fake claude only, the one real child on
the Air is the owner's call); stage D (owner path) follows.** Drafted 2026-12-01 by task
t20261201131606-c0ce8916 (read-only; this file was its only output). Issue: 4list233/CortadOS-Router#166. Related: #162 (closed 2026-11-30: the
classifier's calls are now pinned to a Claude subscription route; the outage cause was the API credit lane, #167),
#140 (all calls denied by the mode: a warning), #97 (API error as result text), #87 (`--watch`), #91 (run export),
docs/STEER-TASK.md, docs/NESTED-TASKS.md.

The problem in one line: a child whose Bash calls were all refused with "Classifier unavailable" ends `state:
succeeded`, `exit_code 0`, and `--watch` exits 0; only a warning count says the work was not done. Lost work looks like
success. A second case, a policy verdict ("Data Exfiltration") on a run the owner wanted, has no way to reach the owner.

## 0. Summary

1. Every denied tool call is sorted into a **cause**: `classifier_unavailable` (no verdict: outage, no check in this
   session), `policy` (a verdict: the classifier judged the call unsafe, with its category), `mode` (the permission
   mode, a deny rule, a hook, no approval surface: the #140 case), or `other` (unrecognized). Structured evidence first
   (Claude Code's `system/permission_denied` event, present since at least 2.1.333), the known denial texts second,
   matched only in the denied call's own `tool_result`, never in the model's prose.
2. A new terminal state **`blocked`** with `blocked_by: classifier_unavailable | policy | mode`, added to
   `TERMINAL_STATES`. `--watch` exits 1 for it and its row carries `blocked_by` and denial counts by cause. The
   sub-orchestrator report, the live/office views and the run export learn the value.
3. **Automatic re-queue** for `classifier_unavailable` only: the runner keeps the task dir and the workspace in
   `active/`, waits with backoff (2, 5, 15 min; 3 retries), resumes the same Claude session (`--resume <session_id>`)
   with a resume note, and only then settles and publishes the result. Policy and mode denials are never retried.
4. **Owner action** for `policy`: the exact denied call is recorded; the task ends `blocked` with `needs_owner: true`
   and `owner_actions`; a new owner-only tool `approve_task(task_id, action_id)` resumes the child with **that one call
   allowed once and nothing else**, through a one-shot PreToolUse approval hook; a rejection resumes it with a note.
5. Staged: report first (no state change), then the state, then re-queue, then the owner path. Owner choices are
   marked **[ESCALATE]** and collected in §7.

## 1. What the code does today (main, this branch @ 2d1ef18)

| where | what | consequence |
|---|---|---|
| `child_tasks.classify()` (~L2960) | `cancelled` → `cancelled`; `timed_out`/`error`/`output_error`/`redact_error` → `failed`; `activity.browser_disconnected` → `failed`; `result_error()` → `failed`; else exit 0 + a valid non-error result record → `succeeded` | denials never change the state; `browser_disconnected` is the one tool-result rule and the precedent |
| `TERMINAL_STATES` (L211) | `succeeded, failed, cancelled, start_failed` | readers: `watch()` L3533, `_children_report` L4303, remote reconciliation L1588/L4195/L4212, `live.py:150 _TASK_STATES` (a copy), `tests/test_nested_tasks.py` |
| `_activity()` (L3267) | reads the result record's `permission_denials`, keeps **`tool_name` only**, adds the warning "…the work they were for was NOT done, whatever the result says"; all-denied → the #140 warning first | `tool_input` and the reason are dropped; the reason was never read anywhere (`grep "Classifier unavailable\|decision_reason" cortados_router/` finds nothing) |
| `summarize_stream()` (L5618) | counts `is_error` tool results, tracks write outcomes by `tool_use_id`, matches the browser-disconnect text in chrome tool results | no denial cause; the `system` events are read only for `permissionMode` |
| `_watch_row()` (L3413) | metadata only; `warnings` as a count | an orchestrator reading `state` or the exit code misses a fully blocked child |
| `watch()` (L3429) | exit 0 iff every task `succeeded`; 1 failed/cancelled/stalled; 2 unwatchable; 3 timeout | a blocked child is a 0 |
| runner `_run()` (L5770) | one spawn; on exit: redact logs, `parse_output`, `summarize_stream`, `_children_report`, **`_settle_workspace`** (archive/held), `result.json`, export; the settings file (token) is removed in the `finally` right after the child exits | the workspace leaves `active/` before any retry could use it; the token is gone before any resume |
| `_children_report()` (L4285) | a sub-orchestrator's end: children not in `TERMINAL_STATES` are cancelled or handed off | a `blocked` worker must count as ended there |
| export head (L4884) | `state: classify(res)`, `tool_uses`, `tool_errors`, `error`; schema `cortados.task-run/1` | no denials, no cause |
| `live.py:176 _TASK_STATUS`, `office.py:535` | `succeeded` → done, anything else from a `finished` event → failed/error | a new state needs a mapping, else it is drawn as failed (acceptable) or dropped |
| `subagent_mcp.py` L186 (`permission_mode`), L153 (`watch_command`), L263 (`task_status`) | "auto: a safety classifier approves or denies each action (Bash, web, MCP tools work)"; states listed as running/succeeded/failed/cancelled | callers are not told what happens when the classifier itself is down |
| `bot_gateway.EXPOSED` | start/wait/status/list/cancel/route_task | no steer; must get no approve either |

### 1.1 What Claude Code emits (read from the installed CLI 2.1.333 on the Pro, 2026-12-01)

Read with `python3 -I` string searches over `~/.local/share/claude/versions/2.1.333` (no session opened). To be
confirmed against the execution hosts' installed versions at build time; the fake claude must emit both shapes below.

- **A structured denial event**, `{"type": "system", "subtype": "permission_denied", "tool_name", "tool_use_id",
  "agent_id"?, "decision_reason_type"?, "decision_reason_code"?, <human-readable reason>?, <the rejection message
  returned to the model>?}` ("Emitted when a tool call is auto-denied without an interactive permission prompt (e.g.
  auto-mode classifier, dontAsk mode, headless-agent auto-deny, or a deny rule)"). `decision_reason_type` is e.g.
  `classifier`, `asyncAgent`, `mode`, `rule` (`hook` also appears in the code). `decision_reason_code` is a closed set
  "a host can act on": `classifier_transcript_too_long`, `outside_reads_blocked`, `memory_paused`,
  `workflow_first_run`, `auto_mode_no_check_in_session`, and on a denial that ends a turn after ten no-verdict
  responses one of `auto_mode_stop_no_check_in_session`, `auto_mode_stop_no_result_for_calls`,
  `auto_mode_stop_no_verdict` — "all four come with decision_reason_type 'classifier' and do not mean the call was
  judged unsafe. Absent for every other reason, including a single refusal during an outage." The exact names of the
  two text fields were not recovered from the binary (their descriptions were); the build reads them from the schema.
- **Denial texts** in 2.1.333: `Classifier unavailable`, `Classifier unavailable - blocking for safety`, `Auto mode
  could not evaluate this action and is blocking it for safety`, `Auto mode unavailable — stopped after repeated
  responses with no safety verdict`, `Auto mode is unavailable: the server returned no safety verdict for N responses
  in a row, so this agent was stopped before it finished…`, `Auto mode classifier transcript exceeded context window —
  falling back to manual approval…`, and for the no-surface case `Permission for this tool use was denied. It requires
  approval, and this session has no approval surface`. The 2.1.332 text the issue quotes (`claude-sonnet-5 is
  temporarily unavailable, so auto mode cannot determine the safety of Bash`) is **not** in 2.1.333: texts change
  between versions, so text matching is a versioned fallback, never the primary rule.
- **The result record** has `permission_denials: [{tool_name, tool_use_id, tool_input}]` (as today's fake has),
  `safety_stops` (int, optional) and `stopped_by_permission_check: true` ("a permission check ended this turn by
  itself… today only auto mode does so, after a run of responses for which it got no usable safety verdict… so can a
  success result"), plus `terminal_reason`. A circuit breaker ends the turn after ten no-verdict responses: such a
  child's `result` is partial by Claude Code's own words, and may still be `subtype: success`.
- Claude Code's notice (#162 comment 2026-11-29): the gateway must implement the classifier-billing endpoint or
  "every checked action in such sessions will be denied" once the fallback is removed. That outage mode would present
  as `auto_mode_no_check_in_session` / `auto_mode_stop_no_check_in_session`: it is a `classifier_unavailable` cause
  here, but re-queueing cannot fix it (§4.4 stops retrying on that code).

## 2. Sorting denials into causes

Done in `summarize_stream()` (it already walks every event and keys tool results by `tool_use_id`), recorded in
`activity.denials`. One entry per denied `tool_use_id`:

```
{"tool": "Bash", "tool_use_id": "toolu_7", "cause": "classifier_unavailable" | "policy" | "mode" | "other",
 "code": "<decision_reason_code or null>", "type": "<decision_reason_type or null>",
 "reason": "<reason text, first 200 chars, redacted>", "category": "<policy category or null>",
 "input": "<short redacted summary: Bash → command[:200]; Write/Edit/NotebookEdit → the path; else the input's key
           names>", "in_subagent": bool, "attempt": 1, "ends_turn": bool}
```

**The rule, in order; the first match decides.**

1. **Structured.** A `system/permission_denied` event for the `tool_use_id`:
   - `decision_reason_type == "classifier"` and `decision_reason_code` in `{auto_mode_no_check_in_session,
     auto_mode_stop_no_check_in_session, auto_mode_stop_no_result_for_calls, auto_mode_stop_no_verdict}` →
     `classifier_unavailable`.
   - `decision_reason_type == "classifier"` and `decision_reason_code == classifier_transcript_too_long` →
     `mode` (deterministic: a retry reproduces it; the warning names the code so the orchestrator shortens the task).
   - `decision_reason_type == "classifier"` and no code: a verdict was given → `policy`, UNLESS its own
     `decision_reason`/`message` text matches one of the pinned unavailability texts (`CLASSIFIER_UNAVAILABLE_TEXTS`),
     in which case → `classifier_unavailable` (no verdict was given: §1.1). For `policy`, `category` is the reason text\'s
     leading category when it has the shape `<Title Case words>:` or `[<category>]`, else the first line.
     **2026-12-01 amendment (owner to confirm):** distinguish the single no-code outage refusal documented in §1.1
     from a policy verdict; this documents the existing implementation, not a code behavior change.
   - `decision_reason_type` in `{mode, rule, hook, asyncAgent}` or any other value → `mode`.
2. **Text fallback** (no structured event for that id: an older CLI): the denied call's **own `tool_result` text**
   (`is_error` true, matched whole or by prefix against `CLASSIFIER_UNAVAILABLE_TEXTS`, a table pinned per Claude Code
   version in the module with the version it was read from, as `BROWSER_DISCONNECTED_TEXTS` is) → `classifier_unavailable`;
   the no-surface text ("…this session has no approval surface" / "Permission for this tool use was denied.") → `mode`;
   anything else that is in the result record's `permission_denials` → `other`.
3. **Membership.** A `tool_use_id` is a denial only if it is in the result record's `permission_denials` or has a
   `permission_denied` event. A tool_result that merely quotes a denial text is page content, as for the browser rule.
4. `ends_turn` is true when the result record has `stopped_by_permission_check: true` and this is the last denial; a
   record with that flag and **no** recorded denial still yields one synthetic entry `{"tool": null, "cause":
   "classifier_unavailable", "code": "stopped_by_permission_check"}` so the circuit breaker is never read as success.
5. `other` is counted, warned about and logged as a `denial_unclassified` event (tool name and the first 80 chars of
   the reason, redacted; never the input), so the text table is updated from the event log, not from lost work.

Denials inside a subagent (`agent_id` set / `parent_tool_use_id`) count the same: the subagent's work did not happen.

Redaction: `activity` already passes `red.deep_count` in the runner; `reason` and `input` are text and go through it.
Nothing of this reaches the `--watch` row except counts.

## 3. The `blocked` state

### 3.1 Rule

`classify()` gains one step between the failure checks and the success rule:

```
cancelled                                    → cancelled          (unchanged)
timed_out / error / output_error / redact_error / browser_disconnected / result_error → failed   (unchanged)
denials of the LAST attempt contain cause classifier_unavailable, or stopped_by_permission_check → blocked, blocked_by classifier_unavailable
denials of the LAST attempt contain cause policy                                   → blocked, blocked_by policy, needs_owner
every tool call of the LAST attempt was denied with cause mode (the #140 case)      → blocked, blocked_by mode      [ESCALATE 3]
exit 0 + valid non-error result record                                              → succeeded         (unchanged)
else                                                                                → failed            (unchanged)
```

Precedence: a run that is already `failed` stays `failed`; `blocked_by` and `denials` are still recorded on it. A
`policy` denial beside a `classifier_unavailable` one: `blocked_by` is `policy` (the owner must see it; the re-queue is
skipped, §4.4) and `denials.by_cause` shows both. A partial `mode` denial (some calls ran) stays a warning as today.

One state with a `blocked_by` field rather than `blocked_classifier` + `needs_owner` states: every reader of `state`
learns **one** new value, and the owner path is a flag on it. **[ESCALATE 1]** names the alternatives.

`blocked` is in `TERMINAL_STATES`. `result.json` gets `blocked_by`, `denials` (the §2 list, capped at 50 like
`MAX_ACTIVITY_PATHS`; the export carries them all), `needs_owner`, `owner_actions` (§5), `requeue` (§4). The `finished`
event gets `status: blocked`, `blocked_by` and `denials_by_cause` counts. The result projection stores
`activity.denials` (at most 50 items) alongside `activity.denial_counts: {total, by_cause}`, counted over ALL denials;
status uses those full counts. Classification uses `activity.last_attempt_denial_counts: {total, by_cause}`,
computed over the LAST attempt before capping (including zero counts for a clean last attempt), together with
`attempt_tool_calls`. Older records without this field use their uncapped attempt-tagged denials; status rebuilds
older multi-attempt projections from the retained stream before release. The runner exports its full redacted in-memory list; a later export
rebuilds it from the retained redacted stream and checks its counts before publishing.

### 3.2 `task_status`

Adds `blocked_by`, `needs_owner`, `denials: {total, by_cause: {classifier_unavailable, policy, mode, other}, items:
[...]}` (items redacted; §2 shape), `owner_actions` (§5), `requeue` (§4). The existing warnings stay; the all-denied
warning (#140) names the cause: "all N tool calls were denied: the auto-mode safety classifier was unavailable (no
verdict), so the child did no work through a tool" vs "…denied by the permission mode ('acceptEdits')". `stderr_tail`
is shown for `blocked` as for every non-success.

### 3.3 `--watch`

- Exit **1** for `blocked` (it is "not succeeded"; every caller already reads 1 as "check the lines"). A new code
  would be 4 (2 and 3 are taken) and every watcher script would need it. **[ESCALATE 4]**
- The row adds `blocked_by`, `needs_owner` and `denials: {total, classifier_unavailable, policy, mode, other}` — counts
  only, as the metadata rule requires (a Bash command can hold a secret). While a task is re-queued the watch sees
  `state: running` and `phase: "requeued: retry 2 of 4 at <epoch> (auto-mode classifier unavailable: 6 call(s)
  denied)"`; the phase string is fixed per attempt so the stall fingerprint (`state, phase, workspace, last_output_at`)
  changes once per attempt, and the longest backoff (15 min) is under the 30 min stall window.
- `watch_command`'s description in `subagent_mcp.py` says: "exit 0 every task ended `succeeded`, 1
  failed/cancelled/blocked/stalled". `task_status`'s says "running/succeeded/failed/cancelled/blocked".

### 3.4 Sub-orchestrators (docs/NESTED-TASKS.md)

- `_children_report` needs no rule change: `blocked` is terminal, so a blocked worker is neither cancelled nor a
  handoff. The report adds `children_blocked: [ids]` and `children_needs_owner: [{task_id, owner_actions_count}]`, and
  a warning when any worker needs the owner, so the main session sees it in one place.
- A sub-orchestrator's own denials follow the same rule (its Bash is a worker's Bash). Its re-queue wait does not
  cancel its workers (the end-of-run report runs only at the final end).
- `SUB_ORCHESTRATOR_DIRECTIVE` and `CHILD_DIRECTIVE` each gain one sentence: "A tool call denied with 'Classifier
  unavailable' (no safety verdict) did not run and will not run in this session: stop, say exactly which calls were
  denied, and end your turn; the runner retries the task when the classifier is back. A call denied as a policy
  verdict (for example 'Data Exfiltration') is for the owner: say so and end your turn; never work around it."
  A worker that ends promptly on denial costs one retry instead of 42 edits plus 6 denials over an hour.
- The owner's `CORTADOS-ORCHESTRATOR.md` (not in this repo) should say what `blocked` means and that `needs_owner`
  is to be put to Forest, not decided by the model. Proposed text in §6.

### 3.5 Live view, Office, dashboard, export

- `live.py`: `_TASK_STATES += ("blocked",)`, `_TASK_STATUS["blocked"] = "blocked"` (drawn like failed, labelled
  blocked), `HB_TASK_STATES` likewise; the 24 h counts gain `blocked`. `office.py:535`: `final = "blocked"` is a new
  value beside done/error (the Claw3D floor can draw it as error until it learns it). `dashboard.html`: one more icon.
- Export: `state: "blocked"`, plus `blocked_by`, `needs_owner`, `denials` (all items, text fields redacted and capped
  like events), `owner_actions` (the decided ones with their decision), `requeue` (attempts with timings), and
  per-event `attempt` numbers. A new `state` value breaks a reader that switches on it, so bump to
  `cortados.task-run/2` and note the change in README "Task run export". **[ESCALATE 11]**

## 4. Automatic re-queue for `classifier_unavailable`

### 4.1 Where

Inside the runner `_run()`, between "the child exited and its stream was summarized" and "settle the workspace / write
`result.json`". Today those are one block; the change wraps the spawn-and-summarize part in an attempt loop:

```
attempt = 1
while True:
    spawn (attempt 1: today's argv + prompt on stdin; attempt > 1: --resume <session_id>, resume note on stdin)
    wait as today (cancel marker, max_s deadline, steering deliveries, stop_group)
    summarize this attempt (marker-delimited, §4.3)
    if provisional classify != blocked/classifier_unavailable or no retry allowed (§4.4): break
    write requeue.json {attempt, next_at, reason, session_id}; phase marker "requeued"; log_event("requeued", ...)
    sleep until next_at, checking the cancelled marker and the max_s deadline every 0.1 s
    attempt += 1; log_event("resumed", attempt, mode=resume|fresh)
settle workspace, final classify, result.json, export    (as today, once)
```

Two things that happen in today's `finally`/post-exit path must move to after the loop: `_remove_settings(d)` (the
settings file holds the provider token the resumed child needs) and `_settle_workspace` (the worktree must stay in
`active/`, untouched, between attempts). The `runner.lock` is held throughout, so status/recovery see one running task.

### 4.2 Resume, not fresh

- `--resume <session_id>` (the result record's `session_id`; Claude Code 2.1.333: `-r, --resume [value]`) with
  `-p --output-format stream-json --verbose` and the same `--settings`, `--permission-mode`, `--allowedTools`,
  `--mcp-config`, `--no-chrome` flags, same cwd and env. The child keeps its context and sees the edits it made on
  disk. The resume note (stdin): "Attempt N of this task. In the previous attempt the auto-mode safety classifier was
  unavailable, so these tool calls were denied and did not run: <tool: input summary, one per line>. Nothing else was
  lost. Before continuing, run `git status` and `git diff --stat` (or list the files you changed) and re-read any file
  you edited, then redo only what was denied and finish the task."
- Build-time checks (not verifiable without opening a session; the first build verifies them with the fake and then
  one real child on the Air): (a) the resumed session's transcript lives under the child's `CLAUDE_CONFIG_DIR`
  (`session.prepare`'s managed dirs): it must survive between attempts, so any per-run scratch cleanup moves after
  the loop; (b) `parse_output` returns the LAST result record of `stdout.log`; (c) `--resume` with `-p` accepts the
  prompt on stdin as the first run does.
- **Fresh fallback**: no `session_id` in the record, or the resume exits non-zero within 30 s with no result record →
  one fresh start with the original `prompt.txt` plus the same note (prefixed "A previous attempt left partial work in
  this folder"), counted as the same attempt number. If that fails too, the task ends `blocked`. **[ESCALATE 6]**
- **Idempotency.** Denied calls never ran, so nothing of theirs repeats. The risk is the model's picture of the disk:
  an `Edit` whose `old_string` is gone fails loudly (harmless); a `Write` is idempotent; a Bash that appends, commits or
  pushes could run twice only if the model re-issues work it already did, which the note's "re-read first" rule and the
  session's own memory of the edits guard against. A Stack worker's acceptance gate (`cstack/state/acceptance.json`)
  and the push rule (`head` must be the tested tip) are unchanged and still protect the branch. The runner never
  touches the worktree between attempts.

### 4.3 One `stdout.log`, attempts delimited

The runner appends one line of its own between attempts: `{"type": "cortados_attempt", "n": 2, "at": <epoch>,
"reason": "classifier_unavailable"}`. `summarize_stream` tags every later event with `attempt: n`; the §3.1 rule reads
the last attempt's denials; `tool_uses`/`files_written` stay cumulative (what the child really did overall); the export
carries `attempt` per event. The runner journals its own marker line positions in `attempt-boundaries.json`
(synced to disk) before appending each marker; parsers use only that journal, ignoring lookalike markers emitted by a
child. Line positions survive structural redaction. The file exists only once a boundary was recorded: no journal
means a single attempt. A crash between journal and marker leaves an empty last attempt. A journal that is malformed,
unreadable, over 64 KiB, not matching the markers in `stdout.log`, not the one the live runner wrote, or not covering
the recorded `requeue.attempts` (a missing one included) never raises: the log is read as one attempt and the task is
`failed` with `output_error` saying its re-queue cannot be reconstructed.
Final output is parsed only from the effective last attempt; an empty or invalid result fails, never inherits a
previous attempt's result. A failed resume/fresh launch restores its predecessor as §4.2 specifies.
All `prompt-attempt-N.txt` stdin files share `prompt.txt`'s redaction boundary, including crash recovery;
`prompt_redacted` is true only after every prompt is redacted. Settings and `requeue.json` are removed at final
exit or recovery; the boundary journal contains only runner metadata and is retained with the redacted log for
late status/export until the ordinary prune removes the task directory.

### 4.4 Policy

| item | proposal | note |
|---|---|---|
| retries | 3 (4 runs in all) | **[ESCALATE 5]**; the issue suggested 2/5/15/30 |
| backoff | 2, 5, 15 min, each ±20 % jitter | #162's outages: 15–30 min, once over an hour; the 15 min cap keeps a blocked task under ~25 min of waiting plus run time, and under the 30 min stall window |
| cap | the task's `max_s` is total across attempts; a retry needs ≥ 10 min left, else the task ends `blocked` | a sub-orchestrator's 6 h cap likewise |
| never retried | `policy`, `mode`, `other`, `classifier_transcript_too_long`; a `classifier_unavailable` whose code is `auto_mode_no_check_in_session` / `auto_mode_stop_no_check_in_session` after the FIRST retry also fails that way (the check does not run for this session: the gateway is the cause, §1.1) | the result's `requeue.stopped_reason` says which |
| cancel | the `cancelled` marker is polled during the wait → `cancelled` | as the main loop does |
| off switch | host env `CORTADOS_CHILD_REQUEUE=off`; per start `requeue: false` (an opt-out, default on) | **[ESCALATE 5]** |
| chrome / login mode | same policy (its classifier is Anthropic's directly; an outage there is still an outage) | |
| health probe before retry | not built; blind backoff | later: a cheap `GET /v1/cortados/live` read of the Claude subscriptions' state |
| status during the wait | `state: running`, `phase` as §3.3, `requeue: {attempt, attempts_max, next_at, reason, denied}` | `last_output_at` is unchanged, the phase carries the progress |
| events | `requeued {task_id, attempt, delay_s, reason}`, `resumed {task_id, attempt, mode}` | ids and numbers only |

If every retry is used up the task ends `blocked`, `blocked_by: classifier_unavailable`, `requeue: {attempts: 4,
stopped_reason: "retries exhausted"}`; its workspace settles as today (pushed → `archive/`, else `held/`, reason_code
`blocked`), and `task_status` says how to run it again by hand.

## 5. Owner action for `policy` denials

### 5.1 Record

For each `policy` denial the runner writes `<task dir>/owner-actions.json` (0600): `[{"id": "<8 hex>", "tool",
"tool_use_id", "input": <the full tool_input, redacted, each string capped at 4000 chars>, "cwd", "category",
"reason", "attempt", "decision": null}]`. `task_status.owner_actions` shows them (at most 10; the file has all), the
`--watch` row shows only `needs_owner: true` and the count, the export shows them with their decision. The state is
`blocked`, `blocked_by: policy`, `needs_owner: true`. The workspace: see §5.4.

### 5.2 `approve_task(task_id, action_id, decision: "approve" | "reject", note?)`

A new cortados-route tool and a new remote op `approve` (host capability `approve`, checked like `steer`). Who may
call it: **depth 0 only** (`caller_identity()`, the same guard rail as steer/start: a sub-orchestrator reports its
workers' `needs_owner` up and never approves them: a policy verdict is a question for a human, not for a model one
level up). Not in `bot_gateway.EXPOSED` (a chat message must never approve a "Data Exfiltration" call). The tool's
description tells the orchestrator to put the exact call to Forest and call the tool only with Forest's answer; the
tool itself cannot tell a human from the model that talks to it — **[ESCALATE 8]** says what a stronger gate would be.

Refused: an unknown task or action id, a task not in `blocked` + `needs_owner`, an action already decided, a note over
2000 printable characters (the steer limits), a remote task whose host lacks the capability.

On `approve`: under the task lock, write `decision: {"approve", at}` into `owner-actions.json`, write the approval
entry `<task dir>/approvals.json` `[{"action_id", "tool", "input_hash": sha256(canonical JSON of the matched input
fields), "uses_left": 1}]`, then relaunch the child exactly as a re-queue attempt (§4.1: `--resume`, settings kept),
with the note: "The owner approved exactly this call, once: <tool> <input>. Run it exactly as written. Any other call
the classifier denies as a policy verdict stops the task again for the owner." The relaunch runs inside a new runner
invocation of the same task dir (the first runner has exited; `approve_task` starts `--run <task dir>` again with the
attempt loop told to begin at `attempt N+1`), under the `runner.lock`; the state goes back to `running`.

On `reject`: `decision: {"reject", at, note}`; relaunch with "The owner declined this call: <tool> <input>. Do not
attempt it or an equivalent; finish what you can without it and report what is left undone." **[ESCALATE 9]**: the
alternative is to leave the task `blocked` and let the orchestrator re-plan.

### 5.3 "That exact call allowed, and nothing else": the approval hook

Recommended: a **one-shot PreToolUse approval hook** (`cortados_router/approval_hook.py`, stdlib, standalone like
`steer.py`; installed by `session.py --approvals-dir <task dir>` in every child, as the boundary and steer hooks are).
On each tool call it canonicalizes the input (Bash: `command` only, whitespace-normalized at the ends; Write/Edit: the
path and content fields; others: the whole input), hashes it, and if `approvals.json` holds a matching entry with
`uses_left > 0` it decrements it under flock (fsynced, before writing its output) and returns
`{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "permissionDecisionReason":
"approved once by the owner (action <id>)"}}`; otherwise it returns nothing. Properties:

- **exactly that call**: the hash covers the tool and the input fields that matter; a different command does not match
  and goes to the classifier as usual (a policy denial of it opens a new owner action, so the loop is bounded: one
  approval, one run, one decision each time);
- **once**: the entry is consumed before the decision is returned (at-most-once, as steer delivers at most once);
- **nothing else**: no `--allowedTools` change (an allow rule would allow the same command any number of times and
  would survive into the whole run), no mode change, no other permission touched;
- **the boundary still wins**: Claude Code takes a `deny` over an `allow` across PreToolUse hooks, so the effect
  boundary hook (docs/BOUNDARY-HOOK.md) still refuses what it refuses; an approval can never widen the boundary.

Alternative **[ESCALATE 7]**: `--allowedTools 'Bash(<exact command>)'` on the resumed child. Simpler (no new hook), but
not one-shot, sensitive to quoting drift, and it needs confirming that an allow rule precedes the classifier in auto
mode; the hook's `allow` is documented to bypass the permission system.

Build-time check: a PreToolUse `allow` in `--permission-mode auto` skips the classifier for that call (the hook output
schema says so; verified with one real child on the Air before the stage is called done).

### 5.4 The blocked workspace

A `blocked` task (either cause, final) is meant to be resumed. Proposal: its workspace stays in **`active/`** with
workspace state `blocked` (a new value beside active/archived/held in `workspace.json` and `index.jsonl`) for
`BLOCKED_WORKSPACE_TTL` = 7 days; the daily cleanup settles anything older through today's rule (pushed → archive, else
held). A resume uses it in place. The branch stays checked out, so a new task naming it is refused with the blocked
path, as for `held/`. Alternative **[ESCALATE 10]**: settle to `held/` at once and add `workspaces.reactivate()` (a
rename back plus `git worktree repair`, which every move already does).

### 5.5 Remote tasks

`approve_task` on a stub sends the `approve` op to the host; the host runs §5.2 there and answers by id; the requester
logs `approve_sent {task_id, action_id, host}`. The daily `reconcile_unconfirmed` is unchanged (an approval is not a
start). `owner-actions.json`, `approvals.json` and the hook live on the host, next to the task.

## 6. What changes for existing callers

- `state` has a new value `blocked`. Anything that switches on `succeeded|failed|cancelled` must learn it: the Grounds
  export reader (schema bump), `live.py`/`office.py`/`dashboard.html` (this repo), the owner's orchestrator directive,
  the cortados-pulse pane (reads the live view's statuses). Until a reader learns it, `blocked` reads as "not
  succeeded", which is the right default.
- `--watch` exits 1 for cases that exited 0 before: a child whose classifier-denied calls were the only problem. Any
  caller that treated 0 as "merge it" without reading `warnings` was wrong before and is corrected now; a caller that
  reads the lines sees `blocked_by`.
- Tasks that used to end `succeeded` with the #140 "all denied" warning end `blocked` (**[ESCALATE 3]**).
- A task can now take up to ~25 min longer to end (the re-queue waits). `wait_task` callers see `running` with a
  `phase`; the stall window is not reached.
- `task_status`, `list_tasks` rows and the watch row gain fields (additive). `start_task` gains `requeue: false`
  (optional). A new tool `approve_task` appears on cortados-route (not on the bot gateway).
- New host capability(ies) `approve` (and the runner's attempt loop needs no capability: it is host-local). Every
  remote start already fails closed on the handshake, so a host on an older checkout refuses `approve_task` with
  "update this host's cortados-router checkout" and nothing else changes for it.
- Proposed line for `CORTADOS-ORCHESTRATOR.md`: "A child that ends `blocked` did not do the work its denied calls
  were for; read its `denials` and `blocked_by`. `blocked_by: classifier_unavailable` after the runner's own retries
  means the classifier was down for ~25 min: start the task again later, do not hand-run its work. `needs_owner` means
  the classifier gave a policy verdict on an exact call: show that call to Forest verbatim and call `approve_task`
  only with his answer; never run the call yourself."

## 7. [ESCALATE] — owner choices (recommended default first)

1. **State shape.** One state `blocked` + `blocked_by` + `needs_owner` (recommended: one new value for every reader)
   vs two states `blocked_classifier` / `needs_owner` vs `failed` + `blocked` flag (no new state; the watch's 1 is
   already right; but "failed" hides that the work is resumable).
2. **Policy denials end `blocked`/`needs_owner`** (recommended: the owner must see the exact call whatever else the
   child did) vs the issue's item 5 (end `succeeded`/`failed` as today with `owner_actions` and a warning).
3. **All calls denied by the mode (#140) ends `blocked` with `blocked_by: mode`** (recommended: the child did nothing,
   and "succeeded" is false) vs today's warning only. Partial mode denials stay a warning either way.
4. **`--watch` exit code for `blocked`: 1** (recommended) vs a new code 4.
5. **Re-queue schedule and switches.** 3 retries at 2/5/15 min ±20 % under the task's own cap, default on, host env
   `CORTADOS_CHILD_REQUEUE=off` and per-start `requeue: false` (recommended) vs the issue's 2/5/15/30 vs opt-in.
6. **Fresh-start fallback** when the session cannot be resumed (recommended: one fresh run with the warning note) vs
   end `blocked` at once.
7. **Approval mechanism.** One-shot PreToolUse approval hook (recommended) vs `--allowedTools` exact rule.
8. **Who may approve.** `approve_task` from depth 0 only, never the bot gateway, with the directive telling the
   orchestrator to put the call to Forest first (recommended; the same trust level as steer/cancel). Stronger: the
   tool prints a one-time code into the owner's terminal that must be passed back (an out-of-band human step). Not
   recommended until a policy denial of a wanted call recurs.
9. **Rejection resumes the child with a note** (recommended) vs leaves it `blocked` for re-planning.
10. **Blocked workspace stays `active/` for 7 days, then settles** (recommended) vs `held/` at once +
    `workspaces.reactivate()`.
11. **Export schema bump to `cortados.task-run/2`** (recommended: a new `state` value is breaking for a reader that
    switches on it) vs additive fields under `/1`.
12. **The issue's item 4** (a read-only Bash allowlist or a fallback classifier when the classifier is down):
    recommended **not built**. With #162 fixed and re-queue in place, the remaining risk is an outage longer than the
    retry window, which ends `blocked` and is run again later; a pre-approved pattern runs with no safety check at all.
13. **Directive sentence** telling a child to stop on a classifier-unavailable denial (recommended) vs letting it
    continue with what it can (today: 42 edits, nothing tested).

## 8. Tests to write

All with the fake claude binary, throwaway `CORTADOS_HOME` / `CORTADOS_TASKS_DIR`, the fake transport for remote
cases (`tests/test_child_tasks.py` `ChildTaskBase`); never a real child, ssh or provider.

Fake claude modes (`FAKE_CLAUDE_MODE`):
- `stream-classifier-unavailable`: 2.1.333 shape: `system/permission_denied` events (`decision_reason_type:
  classifier`, code `auto_mode_stop_no_verdict` on the last), the error tool_results with the 2.1.333 text, the result
  record with `permission_denials`, `safety_stops: 2`, `stopped_by_permission_check: true`, `subtype: success`.
- `stream-classifier-unavailable-legacy`: 2.1.332 shape: no system event; tool_result text `claude-sonnet-5 is
  temporarily unavailable, so auto mode cannot determine the safety of Bash`; `permission_denials` only.
- `stream-policy-denied`: one Bash denied with `decision_reason_type: classifier`, no code, reason `Data Exfiltration:
  …`; other calls ran.
- `stream-mixed-denials`: classifier_unavailable + policy + mode in one run; one quoting a denial text inside a normal
  tool result (must not count).
- `stream-requeue`: a counter file in cwd; run 1 = classifier unavailable, run 2 (argv has `--resume <session_id>`,
  stdin has the resume note naming the denied calls) = success. Variants: `stream-requeue-exhausted` (always denied),
  `stream-requeue-no-session` (no `session_id` → fresh start with the original prompt), `stream-requeue-resume-fails`
  (resume exits 2 at once → fresh start once).
- `stream-approve`: run 1 policy denial; after `approve_task`, run 2 invokes the real `approval_hook.py` as Claude
  Code would (stdin JSON of the tool call) and asserts `allow` for the exact input, nothing for a changed command,
  nothing for a second use; then succeeds.

Unit and end-to-end tests:
- `test_denials_sorted_by_cause_structured_first` / `_text_fallback` / `_unmatched_is_other_and_logged`
  (`denial_unclassified` event; the watch row never holds the command).
- `test_classifier_unavailable_ends_blocked_not_succeeded` (state, `blocked_by`, `--watch` exit 1 and row fields,
  `finished` event status, export `state`/`denials`/schema version) for both fake shapes; `test_stopped_by_permission_check_alone_is_blocked`.
- `test_policy_denial_ends_blocked_needs_owner_with_exact_call` (status `owner_actions` redacted: a token in the
  command never appears; the watch row has the count only).
- `test_all_denied_by_mode_is_blocked_mode` / partial stays a warning (per [ESCALATE 3]).
- `test_failed_run_keeps_failed_but_records_denials`.
- Re-queue: `test_requeue_resumes_same_session_and_keeps_workspace_active` (workspace path unchanged and still
  `active/` between attempts; files written in attempt 1 present in attempt 2; `stdout.log` has the attempt marker;
  tool_uses cumulative; the last attempt decides), `test_requeue_backoff_and_jitter_with_fake_clock`,
  `test_requeue_respects_max_s_and_min_remaining`, `test_requeue_cancelled_during_wait`,
  `test_requeue_exhausted_ends_blocked_and_settles_once`, `test_requeue_off_switch_env_and_arg`,
  `test_requeue_not_for_policy_mode_other_or_no_check_in_session`, `test_requeue_phase_keeps_watch_from_stalling`
  (watch with a short stall window and a fake clock), `test_settings_file_kept_until_final_end_then_removed`.
- Owner path: `test_approve_task_refusals` (unknown ids, not blocked, decided twice, bad note, depth 1 caller via the
  nested fixture, bot gateway has no such tool), `test_approve_resumes_with_one_shot_allow`,
  `test_approve_hook_denies_nothing_and_never_overrides_boundary_deny` (hook returns no decision for non-matching
  calls; the boundary hook's deny on the same call still stands: run both as Claude Code would and assert the deny),
  `test_reject_resumes_with_note`, `test_approve_remote_op_and_capability` (fake transport; old host refused),
  `test_blocked_workspace_ttl_then_settled_by_cleanup`.
- Nested: `test_sub_orchestrator_report_lists_blocked_and_needs_owner_workers` (no cancel of a blocked worker).
- Views: `tests/test_live.py` / `tests/test_office.py` mapping of `blocked`; `tests/test_subagent_mcp.py` schema text.
- The pinned text table: a test that every entry in `CLASSIFIER_UNAVAILABLE_TEXTS` carries the CLI version it was read
  from, and a `tests/fixtures/claude-denial-texts.json` the fake reads so the fake and the table never drift apart.

## 9. Staging

Each stage is one branch with its own spec (this file's section as the spec, an acceptance command), focused tests,
the full suite (`python3 -B -m unittest discover -s tests -t .`), and a review by a different task than the builder;
Stack roles worker / reviewer; the `verify-router` evidence block only where `core.py` is touched (it is not).

| stage | content | acceptance command | risk |
|---|---|---|---|
| A — report | §2 causes in `summarize_stream`/`_activity`, `denials` in status/watch row/export (as `/1` additive fields), `denial_unclassified` event, directive sentences, schema texts | `python3 -B -m unittest tests.test_child_tasks tests.test_task_watch tests.test_subagent_mcp` | none to state; ships first and feeds the text table |
| B — state | §3: `blocked` in `classify`/`TERMINAL_STATES`, watch exit 1 + row, live/office/dashboard, export `/2`, nested report fields, README/AGENTS/NESTED-TASKS text | A's plus `tests.test_live tests.test_office tests.test_nested_tasks` | callers learn one value |
| C — re-queue | §4: the attempt loop, resume note, settings/settle moved, phase, events, switches | B's plus the re-queue tests; one real child on the Air with the classifier made unavailable by a pinned bad model (owner's call: spends quota) | runner lifecycle change: reviewed against cancel, timeout, recovery and launchd paths |
| D — owner path | §5: owner-actions record, `approve_task`, approval hook, remote op + capability, workspace TTL | C's plus the approval tests; one real approval round on the Air | a new permission surface: reviewed as security (the hook, the depth check, the gateway exclusion) |

Decisions 1–4 and 11–13 are needed before stage B; 5–6 before C; 7–10 before D. Stage A needs none.
