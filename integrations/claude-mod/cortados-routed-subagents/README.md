# cortados-routed-subagents

A Claude Code mod that makes the main session a **CortadOS orchestrator** — it plans and delegates through the
`cortados-route` MCP tools (`start_task` / `route_task`) and its own Agent-tool calls are refused — and routes every
**other** subagent (one spawned below the main loop, or any subagent with orchestrator mode off) through the CortadOS
provider, while the main session keeps its own direct model.

## What it does

**Orchestrator mode** (default, see below): the main session gets a standing directive to delegate through
`mcp__cortados-route__start_task` (a CortadOS child session on this machine, with tools) or `route_task` (a text
answer), and a gate that refuses the main session's own Agent-tool calls with a message naming `start_task`. Reason:
the owner's rule (`~/.config/ai-coding/CORTADOS-ORCHESTRATOR.md`) names cortados-route as the only delegation path of
the top-level session, and a routed Agent child dies with the session's hooks (2026-11-08: six builders aborted with
`HooksError: $.process.run(claude) aborted`). Since 2026-11-12 a **balanced gate** (on by default) also refuses the
clearly delegatable work on the main loop — web research, big or repeated edits, build/test and long-running Bash —
and fails open when the router is unreachable (see **Orchestrator gate**). Only the top-level session is gated:
subagents (any call carrying an `agentId`) and CortadOS child tasks (which run with this plugin disabled, and carry
`CORTADOS_CHILD_TASK`) do their work directly.

**Routing**: when a loop that is not gated calls the Agent tool to spawn a subagent, this mod intercepts the call and
instead runs the subagent as a headless `claude` process **on this machine**, pointed at the CortadOS provider
(`ANTHROPIC_BASE_URL`). From there:

1. The provider scores the task with **S1** and routes it to the cheapest capable model in the pool.
2. That model runs **headless on the provider host** (it never runs a tool itself).
3. When the model wants a tool (read a file, edit, search the web, run a command), the call is **bridged back**
   to the subagent process here and executed **on this machine**, against these files — then the result is fed
   back to the model, which continues.

So: the subagent's harness and its tools live on this machine; the model reasoning is routed and runs on the
provider host; S1 does the scoring. The subagent's answer comes back tagged `[routed via CortadOS → <model>]`.

This is the agentic counterpart to `route_task` (the project's text-only delegation tool): `route_task` returns a
routed model's text with no tools; this mod gives a routed subagent your machine's full toolset.

## Install

```
/plugin marketplace add 4list233/CortadOS-Router
/plugin install cortados-routed-subagents@cortados-router
```

Then set the provider URL (and, if you keep the token inline rather than in a file) in the plugin's config.

## Configuration

| Field | Default | Meaning |
| --- | --- | --- |
| `providerUrl` | *(unset)* | Explicit override. Otherwise uses `CORTADOS_PROVIDER_URL`, then `CORTADOS_PROVIDER_URL_FILE` or `~/.config/cortados/provider-url`. HTTP and HTTPS supported; invalid configuration refuses routing. |
| `providerTokenFile` | `~/.config/cortados/provider-token` | File holding `CORTADOS_PROVIDER_TOKEN`, read fresh at spawn time so the token is never stored in settings. `~` expands to `$HOME`. |
| `providerToken` | *(unset)* | Optional inline token override. Prefer the file. |
| `model` | `cortados` | Model id sent to the provider. `cortados` lets S1 route; a concrete id pins one lane. A single subagent's prompt can override it with a directive line (see **Pinning one subagent's model**). |
| `permissionMode` | `bypassPermissions` | Headless permission mode for each routed subagent (see **Blast radius**). |
| `allowedTools` | `Read,Write,Edit,MultiEdit,Glob,Grep,Bash,WebSearch,WebFetch,TodoWrite,NotebookEdit` | The built-in tools a routed subagent has **on this machine**. Passed as both `--tools` (availability — the real boundary, so a tool left out is genuinely absent even under `bypassPermissions`) and `--allowedTools` (permission). Covers built-in tools only; MCP tools are controlled separately. |
| `claudeBin` | `claude` | The `claude` executable used to run each routed subagent. |
| `hookPython` | `/usr/bin/python3` | Absolute path of the `python3` (3.9 or later) that runs the boundary hook in each routed subagent. Never looked up on `PATH`; a relative path or one inside the session's project folder denies the routed launch (see **Boundary hook**). |
| `routeBackground` | `true` | Route background (`run_in_background`) subagents too (owner decision 2026-11-04: every subagent goes through S1). They run detached under `backgroundTimeoutMs`, not the foreground cap; see **Background subagents**. `false` hands them back to the native runner. |
| `subagentTimeoutMs` | `600000` (10 min) | How long a routed subagent subprocess may run before it is aborted. The max is `600000` (10 min): that is the host's own cap (Claude Code validates `$.process.run`'s `timeoutMs` as an integer from 1 to 600000), so a larger value is clamped to it and a fractional one is rounded down. Lower it to fail fast; a non-positive/invalid value falls back to the default. |
| `backgroundTimeoutMs` | `7200000` (2 h) | How long a routed **background** subagent may run before its watchdog stops it (TERM, then KILL 10 s later). Real background builders run 30-60+ minutes, so the foreground 10-minute cap would kill them. The max is `10800000` (3 h, the same as a CortadOS child task's limit): an unattended child that never ends burns quota. Larger values are clamped, fractions rounded down, invalid or non-positive values use the default. Foreground subagents keep `subagentTimeoutMs`. |
| `maxTurns` | `0` (off) | Opt-in. When positive, passed as `claude -p --max-turns N`: the child stops after N agentic turns instead of looping until the timeout kills it. Off by default because there is no evidence yet that a blanket turn budget is safe for builders: a legitimate build can need many turns, and a builder stopped mid-way has acted without finishing. The runaway case that prompted it (incident 2026-11-03) is covered without it by the partial-result handback and the stop-on-dead-tool prompt line. `0` (or any non-positive/invalid value) leaves the flag off. A stopped child is reported like any other failure, with its partial result (see **When a routed subagent fails**). |

Runs under the Claude desktop app as well as the CLI: the child is started with `CLAUDE_CODE_ENTRYPOINT=cli` so it authenticates with the provider token rather than the host's claude.ai session.
The child starts with an empty MCP config (built-in tools only); the parent's MCP servers are never exposed to the provider.
| `orchestratorMode` | `true` | Direct the main session to plan and delegate through `mcp__cortados-route__start_task` / `route_task`, and **refuse its own Agent-tool calls** (see **Orchestrator mode**). Off turns the gate off too. |
| `orchestratorGate` | `balanced` | The main-loop gate (see **Orchestrator gate**): `balanced` refuses clearly delegatable work and fails open when the router is unreachable; `strict` is the allowlist cage; `off` leaves only the Agent refusal. A mistyped value is `balanced`. `/cortados-gate off\|balanced\|strict` overrides it for one session. |
| `orchestratorEditBudget` | `0` | Under `balanced`: small edits (`Edit`/`Write`/`MultiEdit`) the main loop may make itself per user turn; the next one is refused. `0` (default since 0.3.0) refuses every edit on the main loop. Big edits are refused at once. |
| `orchestratorEnforce` | `false` | Backward-compatible alias: `true` means `orchestratorGate: strict` (every tool outside `orchestratorAllowedTools` is refused on the main loop). |
| `orchestratorAllowedTools` | `Read,Grep,Glob,TodoWrite,AskUserQuestion,ExitPlanMode,Skill,ToolSearch` | Allowlist used **only under `strict`**: the tools the brain may run itself; everything else is refused and must be delegated. The cortados-route tools (`mcp__cortados-route__*`) are always allowed regardless; `Agent` is always refused. |
| `excludeBuilderOnReview` | `true` | When a routed Agent call is a review (see **Independent reviews**), send `x-cortados-exclude-model` to the provider with the **main session's own model** plus the models routed (non-review) subagents built with since the last review (up to 3), so that review is kept off them on every lane. |
| `mainSessionGuard` | `true` | Warn-only nudge when the **main session** does substantive work itself (see **Main-session guard**). Never blocks. `/cortados-guard on\|off` overrides it. |
| `officeView` | `true` | Feed the CortadOS **Office view** (`GET /v1/cortados/office`): each routed request carries `x-cortados-session` (sha256 of a salt and the session id, cut to 16 hex; never the raw id. The salt is the machine's shared `~/.config/cortados/office-salt` (0600, made by the `cortados-route` MCP server at its start; `CORTADOS_OFFICE_SALT_FILE` overrides), so `start_task` records the same tag as each task's `origin_session` and `cortados-pulse` finds this session's tasks by it; until that file exists, a per-install salt kept in the mod's store. The salt is decided once per session id, at its first heartbeat or routed request (the shared file is read up to 3 times, 500 ms apart, since the MCP server may still be creating it), and kept for that session, so one session never splits into two floors; a new id after `/clear` decides again), `x-cortados-project` (the project folder's name), `x-cortados-device` (`hostname -s`) and `x-cortados-task-title` (the Agent call's description, 80 printable ASCII chars at most); the main session POSTs `/v1/cortados/office/heartbeat` with its status, current tool **name** and `client: "claude-code"` (its harness, so the Office's rooms dress it in the Claude Code suit when its own main loop is not routed; since 0.4.2, #77 E10. A provider older than the Office rooms refuses that field with a 400, so update the provider first) on session start/end, turn end and tool calls (on change at most every 2 s, else every 30 s; serialized and coalesced with a trailing send; tool hooks never wait, session end flushes and awaits `ended`; a slow fetch is noted after 2 s but retains the send lock until it settles because the host HTTP API cannot cancel requests; a failure is noted once in the transcript). Metadata only: never prompt text, tool input or file contents. Takes effect after a Claude Code restart. |

## Orchestrator mode

With `orchestratorMode` on (the default), the main session is directed to act as the **planning brain** of the
CortadOS router: whatever top-tier model you run it on (e.g. `--model fable`) plans and decides, and substantive work
is delegated through the `cortados-route` MCP server. Three parts:

- A standing **directive** is injected into the system prompt (the same text as `integrations/orchestrator-directive.md`
  minus its gate paragraph): decompose each request and delegate with `mcp__cortados-route__start_task` (a whole task
  in a CortadOS child session on this machine: files, shell, connectors, MCP, Chrome on request) or
  `mcp__cortados-route__route_task` (a text answer, no tools); load the `mcp__cortados-route__*` tools with ToolSearch
  first if they are deferred; never the Agent tool unless the owner asks to fork; write every task to stand alone
  (goal, context, scope and difficulty, outward effects, acceptance check, working folder); verify results before
  reporting. The session plans, delegates, verifies and reports, and acts directly **only when absolutely
  necessary** (connector or Chrome work child tasks cannot do yet, a one-line inspection, a decision only this
  conversation can make) — and **if cortados-route is not connected, say so in one line and do the work directly**. **Precedence:** the
  owner's `~/.config/ai-coding/CORTADOS-ORCHESTRATOR.md` outranks the directive, and any conflicting instruction is
  reported to the owner, never resolved silently. The directive is for the top-level session only.
- The **Agent gate**: in orchestrator mode the main loop's Agent-tool calls are refused — before any routing or
  pass-through, whatever the subagent type — with a message naming `mcp__cortados-route__start_task` /
  `route_task` and the fallback above (tell the owner in one line, do the work directly). **One exception** (owner
  2026-11-13): when the owner's own prompt for the current turn contains the word "fork" (any case: "fork a session",
  "/fork", "fork this"), an Agent call with `subagent_type: "fork"` passes through to the native fork; any other
  subagent type is refused with a message saying to use `"fork"`. Only a genuine owner prompt counts (not meta: system
  reminders and receipts; origin the terminal, Remote Control, the SDK/desktop host or an owner Slack ping — never a
  task notification, a peer or plugin message, or a tool result). **The owner must type the word themselves, outside
  any pasted block:** tagged material inside the prompt (`<pasted_content …>`, `<system-reminder>`,
  `<task-notification>`, `<context>`, `<cc-memory>`, a peer's or a command's captured output — any tag whose name
  has `-`, `_`, `:` or `.`) is removed first, and only the text before the first such block and after the last one
  counts (a paste can forge its own closing tag, so text between two blocks does not; an unterminated block makes
  the rest of the prompt untrusted). The permission belongs to the one main-loop turn that prompt starts, in this
  session: it ends when that turn completes (answered, interrupted or failed), at a session start, end, `/clear` or
  resume, and when an owner message without "fork" is delivered into the running turn. A later turn — a queued
  message's own, a notification's, or one the engine starts with no prompt — never inherits it. Reason: the owner's rule, and
  the 2026-11-08 incident where six Agent-tool builders aborted with `HooksError: $.process.run(claude) aborted`. This
  applies at every gate level, `off` included. It never applies to a call carrying an `agentId` (a subagent, teammate
  or engine fork: those Agent calls are routed as before) nor to a CortadOS child task (it runs with this plugin
  disabled via its settings file, and its directive says to do the work itself).
- The **orchestrator gate** (`balanced` by default; below) refuses delegatable work on the main loop.
  With edit budget zero and the effective gate on, every prompt composition also includes a short **delegate-first**
  reminder: do not draft Edit/Write/MultiEdit calls for project files; send the goal to start_task immediately
  (host "here" for local files). Session memory and the active plan file remain exempt. The reminder does not hide
  tools, change permissions, probe the provider, or prove model compliance; a live first-try check is still required.

The result: the top model is the brain and work flows through CortadOS child tasks; the brain keeps only what it alone
can do (reading and inspection, connectors, Chrome, decisions). Turn the whole thing off with `orchestratorMode: false`
(the mod then only routes Agent-tool subagents, the main session's included, without directing it at all).

## Orchestrator gate

**Why.** Over 28 h before 2026-11-12, seven main sessions with orchestrator mode on made **zero** `start_task` /
`route_task` calls and did the work themselves (WebSearch/WebFetch research, ~120 Bash, ~35 edits). The directive is
guidance and was ignored, so the owner asked for it to be enforced automatically, every session, without repeating it.

**What `balanced` (the default) refuses** on the main loop, with a message naming `mcp__cortados-route__start_task` /
`route_task` and what to put in the task (the exact edits or goal, file paths, acceptance check). Work on **this**
machine's files, apps or signed-in browser is delegated with `start_task` `host: "here"` and `cwd` set to the folder;
the refusal names the session's project root when the engine exposes it (a plain absolute path only). Asking the owner
for `/cortados-gate off` comes last in the message, as the last resort: only after `start_task` failed or when the step
truly needs this conversation, saying why delegation won't work (2026-11-13: a session editing files that existed only
on the Pro asked the owner nine times to switch the gate off instead of delegating to a child on the same machine):

| Tool call | Decision | Why |
| --- | --- | --- |
| `WebSearch`, `WebFetch` | **deny** | Research: `route_task` returns a researched text answer, `start_task` a child that can browse and write files. |
| `NotebookEdit` | **deny** | Implementation work. |
| `Edit` / `Write` / `MultiEdit`, big (over 40 lines or 2000 chars of new content, the guard's thresholds) | **deny** at once | Implementation work. |
| `Edit` / `Write` / `MultiEdit` of this session's own memory or plan file | allow, any size, budget untouched | The session keeps them itself: a file inside **this** session's Claude Code memory folder (`<CLAUDE_CONFIG_DIR or ~/.claude>/projects/<project root, every non-alphanumeric character as "-">/memory/`), or plan mode's plan file while plan mode is on (its path from the engine's plan-mode reminder). Both sides are resolved (symbolic links, `..`) and compared by real path; another project's memory, a path that merely contains "memory", a link out of the folder, the scratchpad and everything else stay gated. |
| `Edit` / `Write` / `MultiEdit`, small | **deny** by default (`orchestratorEditBudget` 0); with a positive budget, allow that many per user turn, **deny** after | Owner 2026-11-13: the main session plans and delegates; editing is a child's work. Raise the budget to allow small touches; a new user prompt resets the count. |
| `Bash` build/test run (`python -m unittest/pytest`, `pytest`, `make`, `npm/yarn/pnpm build/test`, `claude plugin test`, as the guard detects them) | **deny** | Builds and test runs belong to the child that made the change. |
| `Bash` with `run_in_background`, or `timeout` over 120 s | **deny** | Long-running work. 120 s is the Bash tool's own default timeout: inspection never needs more. |
| `Bash` that is exactly start_task's `watch_command` (`[env CORTADOS_TASKS_DIR=… CORTADOS_EXEC_HOSTS_FILE=…] <python3> [-B] …/cortados_router/child_tasks.py --watch <task id>… [--timeout\|--interval\|--stall N]…`, optionally `; echo "exit $?"`) | allow, background and long timeout included | The orchestrator must run it in the background after every start_task. Anything else chained, piped, redirected or substituted makes it ordinary Bash again. |
| other `Bash` (`git status/log/diff`, `ls`, `cat`, `curl …/health`, `ssh host one-liner`) | allow | Inspection. |
| `Read`, `Grep`, `Glob`, `ToolSearch`, `Skill`, `AskUserQuestion`, `TodoWrite`, `ExitPlanMode`, `Monitor` | allow | Reading and the session's own bookkeeping. |
| `mcp__cortados-route__*` | allow | Delegation itself. |
| `mcp__claude-in-chrome__*` and every other MCP connector tool | allow | The signed-in browser and the connectors only exist in the main session; routed children on the Air have none yet. |
| `mcp__ccd_turn__update_plan`, `mcp__ccd_turn__wrap_up`, `mcp__ccd_session__mark_chapter`, `Artifact*` | allow | Host plumbing and artifacts. |
| `Agent` | **deny** (Agent gate above); allow `subagent_type: "fork"` when this turn's owner prompt says "fork" | At every gate level, `strict` included. In-process subagents die with this session's hooks. |

**Fail open.** Before refusing, the gate checks that delegation can work: a `mcp__cortados-route__*` tool is in the
session's tool pool and the provider's `GET /health` (the mod's `providerUrl` / `CORTADOS_PROVIDER_URL` / URL file; no
token is sent) answers `{"ok": true}`, the whole check (tool discovery, URL resolution and the health request) within
one 2 s deadline. The answer is cached for 60 s, so a burst of refusals costs one
request. If either fails, the call **runs**, a toast says `CortadOS router unreachable (<reason>): gate off …` once per
outage, and the status line reads `gate balanced; router unreachable: gate off (<reason>)` until the router is back.
The allow path (reading, inspection, connectors) never makes that check. A bug in the gate itself also fails open (and
is noted once in the transcript).

**Never gated:** subagents, teammates and engine forks (any call with an `agentId`), CortadOS child tasks
(`CORTADOS_CHILD_TASK` set; they also run with this plugin disabled), routed subagents (this mod is disabled and inert in them: `CORTADOS_ROUTED_SUBAGENT`), and
every session with `orchestratorMode` off.

**Status line.** `gate balanced; 2 denied`, joined with the warn guard's counter when it has one
(`gate balanced; 2 denied · main did 1 big edit; delegate with start_task`).

**Turning it off.** `/cortados-gate off` (or `balanced` / `strict`) changes the level **for this session only**: it is
kept in the mod's `$.store` under the session id, so it survives a mod reload and a resume of that session, while the
next session starts at the configured level again (the last 64 sessions' overrides are kept). `/cortados-gate` with no
argument reports the level, where it comes from and the denied count. To change the default for every session, set
`orchestratorGate` (or `orchestratorMode: false`) in the plugin's config.

**`strict`** (or `orchestratorEnforce: true`) is the old allowlist cage, unchanged: every main-loop tool outside
`orchestratorAllowedTools`, the cortados-route tools and the host plumbing is refused — Bash, edits, web, Chrome and
connector tools, `Monitor`, future tools — an allowlist precisely because a denylist would miss new mutating tools. It
does **not** fail open (a cage by choice); its refusal says how to lower it (`/cortados-gate balanced` or `off`).


## Local models switch (`/cortados-local`)

`/cortados-local on|off|status [node]` (no argument: status; node defaults to `pro`) sees or flips the Pro's manual
local-models switch from this session, through the provider: `GET /v1/cortados/local` for status, `POST
/v1/cortados/local/switch {"node", "on"}` for on/off (owner token; the provider asks the node's local gate, which writes
the switch file there). Same provider URL and token discovery as routed subagents (`providerUrl`, else
`CORTADOS_PROVIDER_URL` / the provider-url file; `providerToken`, else `providerTokenFile`). One line per node: switch,
allowed or refused (with the reason), AC or battery, the loaded model, `auto_route`. Errors (provider unreachable,
unknown node, node asleep, 10 s without an answer) come back as text with the token scrubbed. Works whatever
`orchestratorMode` says; the same switch is on the dashboard and in the `local_switch` MCP tool (repo README, "Flipping
the switch from anywhere").

## Route options (`/route`)

`/route` (no arguments; anything else answers `usage:` and sends nothing) shows the models that clear band R3, with each
account and lane that serves them and how much quota is left: one `GET /v1/cortados/route-options?band=R3` on the
provider (same URL and token discovery as `/cortados-local`; cached readings, no vendor CLI, no model call). It is
**read-only and switches nothing**: a mod cannot set the main loop's model, and a desktop session ignores a provider
base URL (`docs/ORCHESTRATOR-ROUTE-PICKER.md` E9). A routed main loop is started in a terminal with the launcher:
`python3 -m cortados_router.session --route R3:<id>[+<id>]` (or `R3:*`). A route whose reading is missing or stale is
`unread`, never a number. A failure (no URL or token, unreachable, 3 s without an answer, an HTTP error, an answer over
262,144 characters or not a complete R3 view) is one line starting `/route: ` with at most the HTTP status: no endpoint
text, no token, no earlier list. Labels keep printable ASCII only, secrets are scrubbed before a label is cut, and the
whole text is at most 1,900 characters (`… N more not shown`). Works whatever `orchestratorMode` says; the launcher's
own sessions run without this mod, so `/route` is not there.

## Main-session guard (warn only)

With `mainSessionGuard` on (the default), the mod watches the **main session's** `Edit`, `Write`, `NotebookEdit`
and `Bash` calls that the orchestrator gate let through and nudges it to delegate when one is substantive. It **never blocks, denies or rewrites a call**:
every call runs unchanged, and a failure in the guard itself is swallowed. Subagents, teammates and engine forks
(any call carrying an `agentId`) are never watched.

A call is substantive when:

- an `Edit`, `Write` or `NotebookEdit` carries new content (`new_string` / `content` / `new_source`) of **more than 40
  lines or more than 2000 characters**. 40 lines is about one function or a screenful, so the directive's "trivial
  touch" (a one-line fix, a config tweak) stays far under it; 2000 characters catches long-but-few-lines content
  (minified JSON, prose) the line count would miss; or
- a `Bash` command, in any `;`/`&&`/`|` segment outside quotes and after leading `VAR=value` assignments, starts like a
  build or test run: `python -m unittest` / `python -m pytest`, `pytest`, `make`, `npm`/`yarn`/`pnpm` `build` or `test`
  (with or without `run`), `claude plugin test`. A text heuristic, not a shell parse: `grep make Makefile`, `echo pytest`
  or `ssh air "grep -E '(pytest|make) failed' log"` do not count, and a command whose quotes do not close is not counted
  (the gate fails open on doubt).

Each substantive call bumps a session counter shown on the mod's status line (`main did 3 big edits, 1 build/test
run; delegate with start_task`) and shows a toast at most **once per 10 minutes** (one nudge per stretch of work;
a toast per edit would be noise). The counters and the throttle live in memory and start over when the mod reloads.

While a routed subagent is running, the status line stays its own (`↗ routed subagent (...)`): the guard keeps
counting and still toasts, and puts its counter back once the last routed child finishes. A guard step that fails
(store read or write, clock, status, toast, registering `/cortados-guard`) is reported **once per kind** as a dim
transcript notice naming only the step and the error class (no message text, no input), and the tool call still runs
exactly once, unchanged. A failed `$.ui.status`/`$.ui.toast` underneath the host is dropped and reported by the host
itself, since those calls are fire-and-forget.

`/cortados-guard off` / `/cortados-guard on` turns it off or on and is kept in the mod's `$.store`, so it survives
restarts and overrides `mainSessionGuard` (it takes effect at once, even if the first store read is still in flight;
if saving fails it applies to this session only and says so); `/cortados-guard` with no argument reports the state. No model calls, no
network.

## Independent reviews

With `excludeBuilderOnReview` on (the default), a routed Agent call (one the mod routes: below the main loop, or any
with orchestrator mode off) that looks like a review — its `description`
matches `/\breview/i`, or its `subagent_type` matches `/review/i` — is sent to the provider with
`x-cortados-exclude-model: <models>` (comma-separated): the main session's own model plus the **worker models** — the
backend models routed non-review subagents actually built with since the last review. The provider keeps that review's
routed conversation off those models on every lane (date suffixes and case ignored; a `sub/`/`api/` pin on it, or an unknown model name, is
refused with 400; if excluding it would leave nothing that fits, the provider returns 400 rather than a retryable
503). Say "review" in the Agent description if you want this to kick in.

Honest limits:

- **How the builder is tracked.** Every routed run sends a fresh `x-cortados-run-id`; afterwards (success or
  failure) the mod fetches `GET <providerUrl>/v1/cortados/runs/<id>` and remembers, for each non-review run, the
  models that built with tools — the record's `builder_models`, or just its primary `model` on an older provider
  that doesn't send them (side calls such as title/summary one-shots don't count) — distinct, most recent last,
  **up to 3**, each run's primary model added last so it is the last evicted. The next review excludes those plus
  the session model; a review that completes while kept off them forgets exactly those models as tracked at its
  dispatch (a worker that finished while it ran stays tracked, even on the same model); a failed one — or one the
  router refused and that was retried without the exclusion — keeps them, so the next review is still kept off them.
  The list lives in memory and **resets when the mod reloads** (e.g. a Claude Code restart) — the first review after
  that only excludes the session model. If the record can't be fetched (provider down, older provider, 3 s timeout)
  that run's models are simply not tracked; the subagent itself is never failed over it. Work the main session did
  itself is covered by excluding the session model; work done outside this mod (e.g. `route_task`) is not tracked.
- **The result label shows the real routed model.** `[routed via CortadOS → …]` uses the run record's reveal label
  (e.g. `claude-sonnet-5 · 62% left`), falling back to what the CLI reported (`cortados`) if the record is missing.
- **Excluding can quietly cost strength.** The 400 for "nothing fits" only fires when excluding leaves *no usable
  model at all*. When the excluded model was the only one meeting the band's required strength, the router still
  routes the review to the strongest remaining model — possibly a weaker one — and notes that only in its route log,
  not in the reply.
- **Fallback when the provider refuses the header.** If a review run that sent the header fails and its output or
  stderr names `x-cortados-exclude-model` (e.g. the session model was renamed and the provider no longer serves that
  id, or nothing usable is left), the mod retries the review **once without the exclusion**, within what remains of
  `subagentTimeoutMs` (one budget for both runs). It shows a toast and prefixes the result with
  `[review NOT kept off <models>: <reason>]` (naming the full excluded list) so the parent model knows independence was not enforced. Any other
  failure is not retried.
- A model is only sent if it matches the provider's id rule (at most 128 characters of
  `A-Z a-z 0-9 . _ / [ ] : -`). If the session model can't be read, isn't a safe id, or the session is itself routed
  (model `cortados`), only the worker models are excluded; when nothing at all can be excluded, nothing is sent and a
  toast says the review's independence isn't enforced.
- `route_task` does not send this header at all — only the Agent tool does.
- Detection is a plain keyword heuristic on the description/subagent type, not a semantic check.

## Blast radius

The tools a routed subagent calls **execute on this machine**. With the defaults (`allowedTools` including `Bash`
and `permissionMode: bypassPermissions`), a routed — and possibly cheap — model can run shell and edit files here
unattended. That is the full-agentic setting. To narrow it, drop tools from `allowedTools` (e.g. remove `Bash`,
`Write`, `Edit` for a read-only researcher) or set `permissionMode` to `acceptEdits` (auto-approve edits, no
unattended Bash) or `default`.

## Boundary hook (local-routed turns)

Since 0.4.0 every routed subagent runs the CortadOS **boundary hook** (`docs/BOUNDARY-HOOK.md`). When S1 routes a
child's turn automatically to a **local** model, the provider's effect boundary limits its tools (sensitive routes: no
shell, edits only inside the project; cost routes: Bash checked against the outward patterns). The tools run here, so
a symlink that exists only on this machine (`/repo/escape -> /outside`) is invisible to the provider. The hook closes
that: a PreToolUse command hook in the child's `--settings` (`routedChildSettings`, matcher
`Write|Edit|MultiEdit|NotebookEdit|Bash`) asks the provider (`POST /v1/cortados/boundary/check`, the provider token,
the tool_use id only) about each call, resolves the target with `realpath` **on this machine**, and denies a write
outside the real project folder or onto a protected path, and Bash on a sensitive route. Calls the provider does not
know (cloud-routed turns) pass unchanged; a provider-marked call (`toolu_cxb_…`) is denied on any error, the provider
unreachable included. The child announces the hook with `x-cortados-boundary-hook: 1`; a client without it gets
sensitive local turns read-only.

The hook is `cortados_router/boundary_hook.py`, embedded verbatim as `BOUNDARY_HOOK_PY` and run as
`<hookPython> -I -S -B -c <source>` from `/` inside a shell guard: on an absolute interpreter (default
`/usr/bin/python3`, never a `PATH` lookup), in isolated mode without the site import, so nothing the model writes into
the project (a `json.py`, a `bin/python3`, a `sitecustomize.py` reached through a site-packages `.pth`) can replace its
code. If the interpreter cannot start (a missing `hookPython`, a broken `/usr/bin/python3` shim) the guard denies a
provider-marked call (exit 2) and lets any other through; a `hookPython` that does not exist is refused up front when
the host can stat it (docs/BOUNDARY-HOOK.md, "Isolation"). Updating from 0.3.x: see **Updating**.

## Updating

```
/plugin marketplace update cortados-router
/plugin update cortados-routed-subagents@cortados-router
```

then restart Claude Code (a running session keeps the old module). Nothing to configure: the hook ships inside the
mod. Check with `/plugin` that `cortados-routed-subagents` shows 0.4.2 or later (0.4.3 for `/route`).

## What is not routed

In orchestrator mode the **main session's own Agent calls are refused**, not routed (see above): the top-level
session delegates with `mcp__cortados-route__start_task`.

These pass through to a normal in-process subagent on your direct model:

- **`fork`** — a fork inherits the parent's context and model and cannot run on another provider.
- **named agents** (`Agent({ name })`, including teammates) — the parent registers the name for `SendMessage`; a
  subprocess can't join that registry, so it would lose its messaging lifecycle.
- **background subagents, only when `routeBackground` is off** (it is on by default).
- **when no provider token is available** — better a working native subagent than a failed call.

**Worktree-isolated Agent calls are routed** (#50): the mod makes a git worktree at `HEAD` under
`<repo>/.claude/worktrees/routed-<name>` on branch `worktree-routed-<name>` and runs the routed child in it, foreground
or background. When the child ends by itself and left it exactly as it was made, the worktree and branch are removed;
otherwise (any change, a commit, an ignored file, a timeout, an abort) it stays and the result names it. Uncommitted
changes of the session's own checkout are not in it. Any other isolation (`remote`), or a worktree that cannot be
made (not a git repository), is refused before a child runs, never passed to the native model or run unisolated: use
`mcp__cortados-route__start_task` with `repo`. Explicit native paths (fork, a routed child with this mod
disabled, or `routeBackground: false` for background calls) remain native.

Once a routed subagent has been launched it has already acted, so if it does not finish cleanly (nonzero exit, a
terminal error, truncated output, or a result the Agent schema would reject) the mod returns a **refusal** with the
reason — it never silently re-runs the task as a native subagent, which would duplicate any non-idempotent work.

## Background subagents

**Documented detach limit (owner decision 2026-11-07).** A descendant that creates a new session between
watchdog polls can outlive its run. Cleanup sweeps run once at session start and every five minutes via
the mod clock: normally at most ~5 minutes until TERM, then a 10-second grace before KILL.
This bound requires a running mod session and successful sweeps; after shutdown, cleanup resumes at
the next session start. Sweeps scan all same-user processes, but only target finished runs (numeric
terminal `exit` file in a same-user, non-symlink, launcher-marked directory).
Membership is either a recorded PID/PGID/lstart match, or the exact per-run UUID inherited as
`CORTADOS_BG_RUN` in the child's environment, visible through macOS `ps eww` (argv alone is not proof).
Each signal rechecks PID/PGID/lstart; marker-discovered processes also recheck the marker. Sweeps
signal individual PIDs, never whole groups, and log attempts in `sweep.log` without command lines or
environment values. Ledgers and markers survive raw-capture expiry for restart recovery.
The immediate-detach, census-failure and ledger-failure regressions exercise the sweep directly.

This remains lifecycle cleanup, **not an OS-owned containment boundary**: a deliberately untracked child
that clears its marker cannot be proven to belong to the run and is not killed. Portable ps/lstart checks
also cannot eliminate the final snapshot-to-signal race or distinguish PID reuse within the same second.
Detected tracking failures publish failure metadata; FIFO draining is bounded independently.

A background Agent call (`run_in_background: true`) is routed like any other, but answered the way Claude Code
answers its own background agents:

1. The child is started **detached** by a fixed shell launcher (its arguments are passed as positional parameters,
   never spliced into the script): a private run directory (`mktemp -d`, `$TMPDIR/cortados-bg.XXXXXX`), stdout and
   stderr captured through FIFOs (at most 1 MiB each), its own process group, and a watchdog that stops it at `backgroundTimeoutMs`. Capture overflow stops the workload and reports failure. It does not
   go through `$.process.run`, which caps a child at ten minutes, and it survives the turn ending, an interrupt and a
   mod reload.
2. The Agent call returns at once with the tool's own `async_launched` record: an `agentId` (`routed-bg-<session
   uuid>`, not addressable by `SendMessage`) and an `outputFile` (`<run dir>/output.md`) that holds a "running" note
   and is replaced by the result when the child ends. `canReadOutputFile` reflects whether that initial write succeeded; persistence failures are reported independently of notification delivery.
3. The mod polls the run directory every 5 s for the child's exit file. When it appears the result is checked exactly
   as in the foreground (clean exit, no error, real text; the review-exclusion retry; the provider's run record for
   the routed model) and delivered as a **notification**: a message from this plugin (`$.prompt.submit`), which runs
   as a turn of its own once the session is idle, without `asUser`. The available 2.1.314 plugin types expose no callable tool/task-result delivery channel. Both the notification and output file explicitly frame JSON-encoded fields as **UNTRUSTED SUBAGENT DATA**, never user instructions or authorization; an always-on system directive reinforces this boundary. Newlines and markup in child text cannot close the frame. A result over 50,000 characters is cut only if the complete result was saved successfully. Otherwise the whole capture-bounded result is delivered, with a persistence failure and no stale-file pointer. Fields are scrubbed of the provider token before encoding.

If the mod is reloaded or Claude Code exits while a background child runs, the child still finishes (or is stopped by
its watchdog), but no notification is sent. Raw captures are removed immediately after processing (including retries), or expire one hour after completion if the mod disappears. Each new launch also recovers marked directories older than four hours (maximum workload plus retention); sanitized `output.md` results are preserved. These are lifecycle bounds, not a sandbox against a child deliberately detaching. A launch that fails is a
refusal; a child that fails is a `FAILED` notification with the same partial-result note as the foreground. Neither is
ever re-run natively.

## When a routed subagent fails

Each child runs with `--output-format json` (the result object only: `stream-json` would put every intermediate
message on stdout, and a tool-heavy child could overrun the host's output cap and be refused even though it succeeded)
and a `--session-id` (a v4 UUID) the mod chooses. On failure its transcript is found by that UUID with one fixed
`find "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects" -maxdepth 2 -name '<uuid>.jsonl'` (the UUID is checked against a
strict regex and passed as an argument, never spliced into the script); it is not derived from the cwd, because
Claude Code hashes long project-folder names. On a timeout, a `--max-turns` stop or any other unclean finish, the
refusal names the elapsed time, the timeout in seconds, the session id and transcript path, how many assistant turns
(distinct message ids) and tool calls the child made, and its **last assistant text** (last 4000 characters), so the
parent can see how far it got instead of losing all the work. The whole refusal is scrubbed of the provider token. The
child's prompt also ends with: "If a tool returns nothing useful twice in a row, stop and report what you have and
what failed."

**Who ended it (#72).** In Claude Code 2.1.335 (read from the installed binary, 2026-12-03) `$.process.run` throws
`aborted: still running after <n>ms` when its own timer fires (at most 600000 ms), and a bare `aborted` only when the
signal of the hook dispatch that called it aborts: the parent cancelled the turn or tool call, closed, or unloaded the
mod. A child that exits by itself returns its exit code and throws neither. A tool call's hook may hold its operations
for 1200000 ms; no 220 s limit exists on this path. The refusal therefore says which of the two it was. The six
2026-11-08 aborts carry the bare form, so on this reading the parent cancelled `tool.call(Agent)`; what made the parent
cancel at about 220 s is not recorded, and the CLI of that day was another version. The detached alternatives
(`run_in_background`, `start_task`) do not depend on the dispatch's signal.

## Pinning one subagent's model

A subagent prompt can ask for a named model instead of the configured `model`. The one form that counts is the very first line of the prompt:

```
[cortados: model=GPT 6.1]
```

`<name>` is a pool model id (`gpt-6.1-sol`), a `sub/` alias (`opus`, `fable`), `cortados` (S1 routes), or a friendly
name the provider resolves — `GPT 6.1`, `Sonnet 5`, `ollama 27b q3km` (every word must belong to exactly one pool
model; the provider refuses an ambiguous or unknown name with the candidates, so nothing is guessed). The mod strips
the line from the prompt the child sees and launches it with `--model sub/<name>` (spaces become dashes, case folds:
`sub/gpt-6.1`). Only this bracketed first-line form fires: "compare GPT 6.1 with Sonnet", or the tag quoted mid-sentence,
is prose and pins nothing. Later lines, including pasted or fenced content, are left alone. `api/` directives are refused to prevent unexpected API bills. Only the first line is metadata; it ends at the first line terminator of any kind (`\n`, `\r`, `\r\n`, U+2028, U+2029), so fetched or pasted content cannot smuggle a directive onto it, and later directive-shaped lines remain task data. Calls the mod passes
through natively (fork, named agents) keep their prompt as written and ignore the directive.
A review directive still goes through the independent-review exclusion: pinning a review onto an excluded model is
refused without retrying or dropping the exclusion header. The retry for an owner-configured global pin is unchanged.

## Tests

Run the mod's tests in the native hook host (no model calls):

```sh
CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off claude plugin test integrations/claude-mod/cortados-routed-subagents
```

Run from the repository root. This covers every `hooks/*.test.ts` (register, guard, gate, local, route, route-real).

## Notes

- Claude Code logs `unrecognized_model: cortados` and assumes a 200k context window for the routed subprocess.
  Cosmetic; the route still works.
- Recursion is prevented: each routed subprocess runs with this mod disabled in its `--settings` and
  `CORTADOS_ROUTED_SUBAGENT=1` in its env (every handler then passes through), so it will not re-intercept and route
  its own subagents. Its only hook is the boundary hook (since 0.4.0; it was `disableAllHooks` before).
