# The Desk on the Mac Studio: design (investigation only)

Status: DESIGN, 2026-12-01. Nothing here is built, scheduled or configured. Written by CortadOS child task
`t20261201142254-a0158839` (Opus 5.5) from a read of this repository at `6da66bc` and read-only checks on the Studio.
Owner decisions are marked **[ESCALATE]**. Anything not verified is marked **(unverified)**.

**Goal.** The owner's investing Desk (repository 4list233/Portfolios, canonical copy `/Users/velox/code/Portfolios` on the
Studio) runs entirely on the Mac Studio. A scheduler there fires at each scheduled time and starts the run. One CortadOS
worker task per role runs with a pinned model. The results are verified, published to git, and one short notification
reaches the owner's phone. This replaces the current draft, in which the scheduled sessions run in the Claude Code
desktop app on the laptop, which sleeps.

## 0. Summary

- **Trigger.** A **launchd LaunchAgent on the Studio** runs a small Python runner at each scheduled time
  (`StartCalendarInterval`; the Studio's time zone is America/Toronto and it never sleeps). The runner calls
  `child_tasks.start()` **in-process**: there is no start CLI today, but a process with no child-task runner among its
  ancestors is depth 0 and may start tasks. No laptop and no MCP client are needed. The Air does not trigger runs. It
  runs an **independent missed-run watchdog**.
- **Orchestrator.** Recommended **[ESCALATE]**: the orchestrator is **deterministic code**. It is the same runner, at
  depth 0, and it starts each role as a plain CortadOS child (depth 1) with the role's pinned model, `dontAsk` and
  `allowed_tools`. The alternative, a model orchestrator started as a **sub-orchestrator** (`delegate: true`) that starts
  the role workers, works within the depth rules. It costs a model session per run (nine a day for the hourly check).
  Its control flow, which is fully scripted in `desk/schedules/*.md` already, would then rest on a model following
  instructions. §5 has both templates.
- **Notification.** The phone push is sent **by code, not by a model**. The run decides one linted text and writes it to
  an outbox file, and `desk/bin/notify.py` sends it. Recommended channel: a **Discord webhook to a private channel**
  (minutes to set up, reliable mobile push, no bot process to keep alive). Alternatives, ranked in §3: self-hosted
  **ntfy** (most private) and **Pushover** (most reliable). Claude Code's `PushNotification` cannot work on the Studio.
- **Failures.** The runner watches its tasks with `child_tasks.watch` (exit 0/1/2/3, 30-minute stall detection). It
  cancels and reports past a per-schedule deadline and pushes a FAIL notice at most once a day. The Air's watchdog
  pushes when an expected run left no heartbeat line or the Studio is unreachable.
- **Cost.** Roughly US$5–13 a day of list-price-equivalent quota for the hourly checks and US$6–18 for a morning
  meeting. Pinned turns skip S1 but still draw on subscription quota, and they are refused (not down-routed) when every
  account is spent. The hourly cadence is the bulk of the calls, so its model is the main lever **[ESCALATE]**.

## 1. Can a process on the Studio start a CortadOS task without the laptop or an MCP client?

**Yes, from Python, today. There is no command-line start.**

- `child_tasks.py`'s CLI offers only `--run`, `--remote`, `--cleanup-archive` and `--watch`
  (`cortados_router/child_tasks.py:6134-6147`). There is no `--start`.
- `start()` is an ordinary function (`child_tasks.py:1744`; arguments at `_start`, `child_tasks.py:1975-1980`). The MCP
  server is only a thin caller of it (`subagent_mcp.call_child_tool`, `cortados_router/subagent_mcp.py:467-493`), and so
  is the bot gateway (`cortados_router/bot_gateway.py`, docs/GROKBOT-BRIDGE.md §0). A scheduler can call
  `subagent_mcp.call_child_tool("start_task", args, cfg)`, which keeps the same token redaction and error shaping, or
  `child_tasks.start(...)` directly.
- **Depth.** The caller's depth comes from its process ancestry: the nearest `child_tasks.py --run` runner above it
  (`caller_identity`, `child_tasks.py:1807`; `check_depth`, `:1839`; docs/NESTED-TASKS.md "How depth is enforced").
  The ancestry of a launchd job is `launchd → runner script`, so it is **depth 0**. It may start tasks, and
  `delegate: true` too. It must not set `CORTADOS_CHILD_TASK` / `CORTADOS_TASK_ID`: a claim with no runner above it is
  refused.
- **Detachment.** Each task's runner is spawned with `start_new_session=True` (`child_tasks.py:2410-2413`), so it is in
  its own process group. launchd's clean-up of a finished job's process group does not kill it.
- **Host and provider on the Studio (probe, read-only, 2026-12-01).** From `/Users/velox/cortados-router` on the
  Studio, `exec_hosts.load()` gives local entry `studio` and **default `air`**; `resolve("here")` is `studio`; the
  `studio` entry carries `provider_url`, and `GET <provider_url>/health` answered **200**. The Studio has **no**
  `~/.config/cortados/provider-url` file. So the scheduler must:
  1. pass `host: "here"` (or `"studio"`, which is local there by hostname: `exec_hosts.py:126`, `:236`). Unset, the task
     would go to the Air (`exec_hosts.py:148-160`);
  2. set `CORTADOS_PROVIDER_URL` from the local entry's `provider_url`, as `serve_remote` does
     (`child_tasks.py:5973-5974`); `subagent_mcp.resolve_provider_url` (`subagent_mcp.py:873`) otherwise fails;
  3. leave `token_file` to the default `~/.config/cortados/provider-token`, which is present on the Studio.
- **A Studio-local MCP client.** This is possible but pointless. A `claude -p` with cortados-route on the Studio is
  exactly a child task, and a child cannot start tasks unless it is a sub-orchestrator. Something has to start it, which
  brings us back to `start()`.
- **The Air as trigger.** A scheduled job on the Air can call `start(host="studio", ...)`. That path is supported
  (every remote start checks the host's `capabilities` first; docs/NESTED-TASKS.md, fix round 4).

**Most reliable trigger: the Studio.** The Studio does the work, holds the repo, `.venv` and OpenD, and a Studio-side
trigger needs no ssh hop. Every run depends on the Air either way, because the provider is there
(`provider_url = https://air…:8444`). An Air trigger would only add the ssh link as a further failure point. The Air
watches instead (§4).

Studio facts (read-only, 2026-12-01):
- `pmset`: `sleep 0`, `autorestart 1`, `womp 1`, and a gui domain present for uid 501;
- time zone `/var/db/timezone/zoneinfo/America/Toronto`, so launchd calendar times follow DST;
- `/usr/bin/python3` is 3.9.6;
- router checkout at `2d1ef18`.

**(unverified)** Whether the Studio logs in automatically after a power-loss restart. LaunchAgents in `gui/501` load only
in a login session (Hermes's plist has `LimitLoadToSessionType Aqua/Background`). Without auto-login, no run fires
after a reboot until someone logs in. A LaunchDaemon with `UserName velox` would avoid that but needs `sudo`. The Air
watchdog (§4) catches either case.

## 2. Can the Desk orchestrator be a sub-orchestrator?

**Yes, with these properties (all from code):**

| Question | Answer | Evidence |
|---|---|---|
| Who may start one | Only depth 0, so a launchd runner may | `check_depth`, `child_tasks.py:1839`; NESTED-TASKS.md table |
| Its workers | Depth 2, never start tasks; `delegate` and `chrome` refused for them; `parent_task_id` set for it; host defaults to its own (`here`) | NESTED-TASKS.md "Rules"; `SUB_ORCHESTRATOR_DIRECTIVE`, `child_tasks.py:411-434` |
| Worker pins, `permission_mode`, `allowed_tools` | Passed through like any start_task (`call_child_tool` forwards `orchestrator`, `permission_mode`, `allowed_tools`); `dontAsk` needs a non-empty `allowed_tools` (≤ 64 entries) | `subagent_mcp.py:483-493`; `child_tasks.py:93-127`, `:152`, `:884-904` |
| Its own model pinned | Yes: `orchestrator` is the session's main model (`--orchestrator <pin> --orchestrator-band any`); its *subagents* are still S1-routed | `child_tasks.py:2631`; start_task schema text |
| Pins honoured | A `sub/` pin skips S1 and the band ("a pin that the band would refuse still runs"); refused only when no account has quota left, the request does not fit, or the model is unknown | `provider/routing.py:1011-1018` and `quota_blocked` / `fit_blocked` returns after it |
| Waiting | Foreground `wait_command` (`watch … --timeout 540`), rerun on exit 3, Bash timeout 600000 ms; read each worker's `task_status` after exit 1 (a stall is not an end) | `SUB_WAIT_TIMEOUT_S = 540`, `child_tasks.py:401`; directive `:423-429` |
| Reading results | `task_status.result` (final text), `files_written`, `tool_uses`, `models`, `router_run.model`; the workers' files are in the shared `cwd` | the task_status records read for §5 |
| Run-time caps | Sub-orchestrator 6 h; each worker and every other child 3 h | `child_tasks.py:162-166` |
| End rules | Workers still running at its end are cancelled and its outcome is `incomplete` (state `failed`) unless named on a `HANDOFF:` line; its failure or cancel cancels them | NESTED-TASKS.md "End of a sub-orchestrator" |

Measured on today's task records:
- an Opus-pinned task reports `router_run.model: claude-opus-5-5` (t20261201132047-b31d5e94);
- a Sonnet-pinned one reports `claude-sonnet-5` (t20261201140330-5c22bb5c);
- routed workers use WebSearch and WebFetch (15 of each in the latter);
- the task states the Desk's `verify_run.py` expects are literal: `succeeded | failed | cancelled` (`TERMINAL_STATES`,
  `child_tasks.py:211`). This settles the builder's open point that "succeeded" was unverified.

**Caveats for a model orchestrator:**
1. **The laptop's orchestrator gate does not exist in a child.** Children are launched with `--no-gate`
   (`child_tasks.py:2648`). "THE GATE FORBIDS YOU FROM EDITING FILES" would be prose only. Enforce it with
   `permission_mode: "dontAsk"` and an `allowed_tools` list without Write or Edit.
2. **(unverified)** That `dontAsk` with `allowed_tools` entries naming `mcp__cortados-route__start_task` (and the
   others) lets a sub-orchestrator use its own MCP tools. Claude Code's allow-rule syntax supports MCP tool names, but no
   sub-orchestrator has run in `dontAsk` yet. Test it once before relying on it.
3. **Issue #166.** A child whose tool call was denied can still end `succeeded`. The Desk already covers this:
   `verify_run.py` rejects a report that is missing or has the wrong header. Keep that check as the gate. Never trust the
   state alone.

## 3. Notifying the phone from a headless Studio run

**What exists in this stack:**

| Channel | Present? | Usable from a headless Studio run? |
|---|---|---|
| Claude Code `PushNotification` | the laptop's tool | **No.** It reaches the phone only through Remote Control on a claude.ai-logged-in session. The Studio's claude is not logged in, and children are routed through the provider. |
| Router notifier | none (no ntfy, Pushover, Telegram or APNs code in `cortados_router/`) | — |
| Office / Live / Pulse views | dashboard and laptop pane (docs/PULSE-PER-SESSION.md) | Pull only, no push to the phone |
| Grok Bot gateway | inbound MCP on the Air (docs/GROKBOT-BRIDGE.md) | No: the bot calls CortadOS, never the reverse |
| Hermes gateway on the Studio | `ai.hermes.gateway-866ce901`; config has a Discord platform and a home channel | **Not running:** not in `launchctl list`, and the last log line (2026-11-22 22:21) is a signal shutdown. Reusing its bot token would also tie the Desk to Hermes's secrets. |
| macOS notification on the Studio | possible (`osascript`) | Reaches the Studio's screen, not the phone |
| iMessage via Messages.app | possible in principle | Needs the Studio's Messages signed in and an Automation (TCC) grant for a launchd process; DESK.md hard rule 2 names iMessage among banned channels; fragile headless. **Not recommended.** |
| Email or email-to-SMS | — | **Forbidden** (owner rule) |

**Ranked options** (none is installed; each needs the owner):

| # | Channel | Reliability | Privacy | Owner effort |
|---|---|---|---|---|
| 1 | **Discord webhook** into a private channel of a server only the owner is in | High: Discord mobile push; one HTTPS POST, no process to keep alive | Medium: Discord stores the text (not end-to-end encrypted) | ~3 min |
| 2 | **ntfy, self-hosted on the Air** (tailnet-only, access token; iOS app with `upstream-base-url: https://ntfy.sh`, so only a poll request carrying the message id, not the text, goes to ntfy.sh for APNs) | High once set up; the phone fetches the text over Tailscale, so the phone must be on the tailnet | **Best**: the text stays on the owner's machines | ~45 min |
| 3 | **Pushover** (one-time licence per platform) | Highest: purpose-built, priorities, delivery receipts | Medium: Pushover's servers see the text | ~10 min |
| 4 | Telegram bot | High | Medium: Telegram stores the text | ~10 min |
| 5 | ntfy.sh public topic (long random topic name) | High | **Low**: anyone with the topic name reads it; text on a public server | ~5 min |

**Recommendation:** Discord webhook now (option 1), with ntfy-self-hosted as the privacy upgrade. **[ESCALATE]**: the
owner picks the channel. Whatever the channel, the code path is the same: one `notify.py send <file>` with a pluggable
backend.

**[ESCALATE] What the push may contain.** Today the push is the desk head's TL;DR as linted by `brief_lint.py`. On a
third-party channel that text leaves the owner's machines. Suggested rule: tickers and direction are allowed; account
numbers, balances and position sizes are never sent (`brief_lint` could enforce this).

**Owner setup (Discord):**
1. In Discord, create a server (or use a private one), make a channel `#desk`, and keep the server to yourself.
2. Open Channel settings → Integrations → Webhooks → New Webhook → Copy URL.
3. On the Studio: `umask 077; pbpaste > ~/.config/desk/notify-webhook` (paste the URL; nothing else in the file), then
   `chmod 600` it. Never commit it: the Desk's secret scan and `.gitignore` must cover `~/.config/desk`, which is
   outside the repo anyway.
4. Same file on the Air for the watchdog (§4).
5. On the phone: Discord app → that server → Notification settings → All messages.
6. Test once: `.venv/bin/python desk/bin/notify.py test`, which sends "Desk notify test" and prints only the HTTP
   status.

## 4. Failure, hang and missed-run handling

**Signals that exist:**
- **`child_tasks.watch`** (CLI `--watch`, `child_tasks.py:3429-3445`, `:3572`).
  - Exit 0: every task `succeeded` (still read `warnings` and the result). Exit 1: any failed, cancelled or **stalled**
    (no change in state, phase, workspace or output for 30 min, `WATCH_STALL_S`, `child_tasks.py:204`). Exit 2: could
    not watch. Exit 3: `--timeout` passed.
  - A stall is reported, not cancelled.
- **Run-time caps** of 3 h for a worker and 6 h for a sub-orchestrator end hung children (`child_tasks.py:162-166`).
- **Live heartbeat**: the Studio already sends one (`com.cortados.live-heartbeat`; `~/.config/cortados/heartbeat.json`
  lists launchd labels and reports each job's state and last exit, `live_heartbeat.py:5`, `:196-222`). The Desk's labels
  can be added there, so the dashboard's Live tab shows the last exit code of each schedule. This is a config change,
  not code. It is a pull view, not an alarm.
- **The Desk's own** `desk/state/heartbeat.log` (one line per run), `run_guard.sh` lock (stale after 90 min) and
  `notified-today`.

**Design:**
1. **The runner's own deadline per schedule.**
   - Hourly: 45 min, so it ends before the next hourly fire. launchd does **not** start a job again while its previous
     instance is still running: an overrun would silently swallow the next hour.
   - Morning: 2 h 30 min.
   - Sunday: 4 h.
   - Past the deadline, the runner calls `cancel` on every task of the run, writes heartbeat
     `FAIL reason=deadline`, releases the lock, and queues a FAIL notice. FAIL notices are limited to one a day through
     `notified-today fail`, as today.
2. **Exit 1 after a stall.** Read `task_status`. If the task is still `running`, keep waiting until the deadline. If it
   `failed` or was `cancelled`, re-run it once (the schedules' rule) and then FAIL.
3. **A crash of the runner itself.** launchd records the non-zero exit, which shows in the Live tab once the label is in
   `heartbeat.json`. The next run's `run_guard.sh acquire` finds the stale lock after 90 min, and the Air watchdog
   reports the missing heartbeat line.
4. **Missed run (the Studio is off, logged out or hung, or launchd did not fire): the Air watchdog.**
   - It is a LaunchAgent on the always-on Air, every 15 min.
   - It knows the schedule table:
     - hourly 09:07–17:07 Mon–Fri, grace 50 min;
     - morning 08:15 Mon–Fri, grace 2 h 45 min;
     - Sunday 08:40, grace 4 h 15 min.
   - It reads `ssh -o BatchMode=yes -o ConnectTimeout=10 studio 'tail -n 200 <W>/desk/state/heartbeat.log
     <W>/desk/state/heartbeat.pending'`.
   - For each expected run id `YYYYMMDD-HHMM-<mode>` past its grace with no line (SKIP and SKIP-BUSY lines count as
     present), it pushes "Desk missed run <run_id>", once per run id, with a state file on the Air.
   - If ssh fails twice in a row, it pushes "Desk: Studio unreachable since HH:MM", once a day.
   - Market holidays need no calendar on the Air: the runner still fires and writes a SKIP line.
5. **Surfacing.**
   - Every FAIL or missed run is one push (rate-limited) plus a heartbeat line.
   - The morning brief's "System status" section lists any FAIL or SKIP-BUSY lines since the last brief. The desk head
     already reads the journals, so this is a ROLE.md note.

## 5. Cost and scarcity

**Data points** (`total_cost_usd`: Claude Code's list-price equivalent; actual spend is subscription quota on the
`claude-cli` lane):

| Task | Pin | Length | Turns | Cost |
|---|---|---|---|---|
| t20261201140330-5c22bb5c, web research (15 WebSearch, 15 WebFetch) | Sonnet | 6 min 45 s | 31 | **US$0.98** |
| t20261201132047-b31d5e94, a 13-finding build on the Desk | Opus | 43 min | 95 | **US$19.98** |

Labels at the time: Sonnet "83% left", Opus "87% left".

**Estimate per run** (role reports are bounded writing, closer to the research task than to the build):

| Run | Roles (pin) | Estimate |
|---|---|---|
| Hourly, QUIET | news (Sonnet) | US$0.5–1.5 |
| Hourly, ALERT | + risk (Sonnet) | + US$0.5–1.5 |
| Morning | macro (Opus) 3–8, news 0.5–1.5, risk 0.5–1.5, desk head (Opus) 2–6, risk-final 0.3–0.8 | **US$6–18** |
| Sunday | macro, thesis, performance (Opus) 9–24, risk 0.5–1.5, desk head (Fable) 3–10 **(unverified: no Fable data point)**, risk-final 0.3–0.8 | **US$13–36** |
| Model orchestrator (only with the alternative of §5 Option A) | Sonnet hourly, Opus meetings | + US$0.5–1.5 hourly, + US$2–6 a meeting |

**Weekly totals:**
- Deterministic orchestrator: about US$25–70 for the hourly checks, US$30–90 for the mornings and US$13–36 for Sunday.
  That is **≈ US$70–200 a week** list-equivalent.
- Model orchestrator: add ≈ US$30–80.

**Scarcity:**
- Pinned turns skip S1 and the band, but the router still ranks accounts and **refuses** the request when no account
  has quota (`routing.py:1012-1018`, `quota_blocked`). A pinned Desk run on a spent pool fails, and the Desk's FAIL path
  reports it.
- The workers' Claude Code subagents and side calls stay S1-routed.
- **(unverified)** Whether ≈ US$100–200/week of Claude list-equivalent fits the pool's weekly limits next to the
  owner's other work. Scarcity v2 (equal-pace rule, #170, being built today) will spread usage but will not refuse
  pinned work earlier.
- **[ESCALATE]** The hourly news check is 45 of the ≈ 51 weekly runs. Options:
  - keep the Sonnet pin;
  - let S1 route it (`orchestrator: "cortados"`, typically cheaper);
  - cut it to every 2 hours.
  - Recommendation: keep the Sonnet pin for one week, then read the actual per-run `total_cost_usd` from the heartbeat
    (below) and decide.
- The runner records each task's `total_cost_usd` and `router_run.model` in the heartbeat line (`cost=`, `model=`).
  The owner then sees real numbers rather than these estimates.

## 6. Recommended architecture

```
                              ┌──────────────────────── Air (always on) ─────────────────────────┐
                              │ provider :8444 (routes every model call)                         │
                              │ desk-watchdog LaunchAgent (every 15 min) ── ssh studio tail log ─┼──┐
                              └──────────────────────────────▲───────────────────────────────────┘  │
                                                             │ HTTPS (tailnet)                      │
┌────────────────────────────── Studio ──────────────────────┼─────────────────────────────────┐    │
│ launchd: com.forest.desk.{hourly,morning,sunday}           │                                 │    │
│   └─ desk/bin/desk_runner.py <mode> <HHMM>   (depth 0, deterministic orchestrator)           │    │
│        1 run id, lock, preflight, cut-over, calendar   (desk/bin scripts, local)             │    │
│        2 start_task(host here, cwd W, pin, dontAsk, allowed_tools) per role ─┐               │    │
│             └─ runner → claude -p (routed) ── worker writes R/<role>.md      │ (depth 1)     │    │
│        3 child_tasks.watch(ids, deadline) ◄──────────────────────────────────┘               │    │
│        4 verify_run.py, brief_lint.py, compliance-final worker                               │    │
│        5 heartbeat + publish_run.sh (git push origin)  6 release lock                        │    │
│        7 notify.py send outbox/<RUN_ID>.txt ────────────────────────────────────────────┐    │    │
└─────────────────────────────────────────────────────────────────────────────────────────┼────┘    │
                                                                                         ▼         ▼
                                                                      Discord webhook / ntfy / Pushover → phone
```

### 6.1 Trigger: LaunchAgent sketch (one per schedule)

```xml
<!-- ~/Library/LaunchAgents/com.forest.desk.hourly.plist on the Studio (sketch; not installed) -->
<plist version="1.0"><dict>
  <key>Label</key><string>com.forest.desk.hourly</string>
  <key>ProgramArguments</key><array>
    <string>/Users/velox/desk-runner/Portfolios/.venv/bin/python</string>
    <string>-B</string>
    <string>/Users/velox/desk-runner/Portfolios/desk/bin/desk_runner.py</string>
    <string>hourly</string>            <!-- HHMM is taken from the calendar slot that fired, not the wall clock -->
  </array>
  <key>StartCalendarInterval</key><array>
    <!-- Weekday 1-5 × Hour 9..17 at Minute 7: 45 dicts, generated by an install script -->
    <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>7</integer></dict>
    <!-- … -->
  </array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/Users/velox/.local/bin:/opt/homebrew/bin:/usr/bin:/bin</string>
    <key>CORTADOS_ROUTER</key><string>/Users/velox/cortados-router</string>
    <!-- no token here: the provider token stays in ~/.config/cortados/provider-token -->
  </dict>
  <key>StandardOutPath</key><string>/Users/velox/Library/Logs/desk/hourly.log</string>
  <key>StandardErrorPath</key><string>/Users/velox/Library/Logs/desk/hourly.log</string>
  <key>ProcessType</key><string>Background</string>
</dict></plist>
```

- morning: `Weekday 1-5, Hour 8, Minute 15`;
- Sunday: `Weekday 0, Hour 8, Minute 40`.

Separate labels, so a long morning meeting never blocks the launchd slot of the hourly job. Overlap is handled by
`run_guard.sh` (a busy hourly run writes SKIP-BUSY). launchd fires a calendar slot missed during sleep once on wake;
the Studio does not sleep, and a power-off is caught by the watchdog.

**The runner computes its HHMM.** It takes the latest scheduled slot at or before now. If the start is more than
20 min late (hourly) or 60 min late (meetings), it writes `SKIP reason=late_start` instead of running a stale check.
**[ESCALATE]**: whether a late morning meeting should still run.

**A separate clone for scheduled runs: `W = /Users/velox/desk-runner/Portfolios`, not `/Users/velox/code/Portfolios`.**
Today, owner-started build tasks run with `cwd /Users/velox/code/Portfolios` (one was running there during this
investigation, t20261201141141-a628438b). A build editing that tree makes `run_guard.sh` preflight fail with "dirty
tree", or worse, has a scheduled worker read half-edited files. The runner clone:
- pulls `--ff-only` from `origin` at each run (as `run_guard.sh` already does) and pushes through `publish_run.sh`;
- needs its own `.venv` (**(unverified)** that `opend_snapshot.py` only needs the moomoo package and OpenD's local port,
  so a second venv works).

### 6.2 Orchestrator, Option B (recommended): `desk/bin/desk_runner.py`, deterministic

It implements `desk/schedules/<mode>.md` step for step in Python. Every step there is already mechanical: "read, never
guess", fixed texts, fixed decisions. It starts each role through the router. Sketch of the one call (Python 3.9, run
from the Studio):

```python
sys.path.insert(0, os.environ["CORTADOS_ROUTER"])
from cortados_router import exec_hosts, subagent_mcp
me = exec_hosts.load().local_entry()                       # 'studio'
os.environ.setdefault("CORTADOS_PROVIDER_URL", me.provider_url)
cfg = {"url": subagent_mcp.resolve_provider_url(), "token": "", "token_file": None, "client": None}
res = subagent_mcp.call_child_tool("start_task", {
    "host": "here", "cwd": W, "orchestrator": model,      # e.g. "claude-sonnet-5-5", read from ROLE.md
    "permission_mode": "dontAsk", "allowed_tools": ALLOWED_TOOLS[role],   # the tables in desk/schedules/*.md
    "title": f"desk {role} {mode} {run_id}", "task": role_prompt(role, mode, run_id),
}, cfg)
# res["content"][0]["text"] is JSON with task_id (or isError with a reason). Then:
# child_tasks.watch([ids], timeout_s=remaining_deadline, out=log)  -> 0/1/2/3, then child_tasks.status(id, ...)
```

- Parallel roles (macro and news; macro, thesis and performance) are started together and watched in one `watch` call.
- Re-run once on a non-`succeeded` end.
- `verify_run.py report … --task-state <state>`, then `brief_lint.py`, then compliance-final, then
  `publish_run.sh`, then `notify.py`.
- With no model in the control flow, the push text cannot be invented. It is exactly `LINT.push_text` or one of the
  fixed notices.

### 6.3 Orchestrator, Option A (alternative): sub-orchestrator template

The runner starts one task and only watches it. It still owns the deadline, the FAIL fallback and the send.

```json
{
  "host": "here",
  "cwd": "/Users/velox/desk-runner/Portfolios",
  "delegate": true,
  "orchestrator": "claude-sonnet-5-5",            // hourly; "claude-opus-5-5" morning; Sunday per desk/ROLE.md [ESCALATE]
  "permission_mode": "dontAsk",
  "allowed_tools": [
    "Read", "Glob", "Grep",
    "Bash(/usr/bin/python3 desk/bin/verify_run.py:*)", "Bash(/usr/bin/python3 desk/bin/market_day.py:*)",
    "Bash(/usr/bin/python3 desk/bin/brief_lint.py:*)", "Bash(bash desk/bin/run_guard.sh:*)",
    "Bash(bash desk/bin/publish_run.sh:*)", "Bash(sed -n:*)", "Bash(grep -m1:*)", "Bash(ls:*)",
    "Bash(git status --porcelain:*)",
    "Bash(/usr/bin/python3 -B /Users/velox/cortados-router/cortados_router/child_tasks.py --watch:*)",
    "mcp__cortados-route__start_task", "mcp__cortados-route__task_status",
    "mcp__cortados-route__wait_task", "mcp__cortados-route__cancel_task"
  ],
  "title": "desk orchestrator <mode> <RUN_ID>",
  "task": "<desk/schedules/<mode>.md as amended in §8, with RUN_ID and HHMM filled in by the runner>"
}
```

Workers it starts default to the Studio (host `here`) and carry its `parent_task_id`. Its push decision is written by
`brief_lint.py … --outbox RUN_ID` (§8), never by the model's own text. The runner sends it after the task ends.
Before adopting it, verify caveat 2 of §2 once.

### 6.4 Notification path

`desk/bin/notify.py send <outbox file>`:
- POSTs the file's text (≤ 1,800 characters, already linted) to the configured backend;
- logs only the HTTP status and the outbox file's sha256;
- marks the file `.sent` so a retry never double-sends;
- retries 3 times with back-off, then writes heartbeat `FAIL reason=notify`.

The runner calls it at the very end, also after a FAIL. The model never calls it in either option.

## 7. Router changes needed (small issues to file)

None is required to start. Option B works on today's code through `subagent_mcp.call_child_tool`. These make it clean:

1. **`child_tasks.py --start <request.json>`**: a supported depth-0 CLI for schedulers. It runs the same validation as
   `start_task`, takes `CORTADOS_PROVIDER_URL` from the local host entry's `provider_url` when unset, prints the result
   JSON, and exits 0 (started), 1 (refused) or 2 (ambiguous: may have started). It saves every scheduler from importing
   `subagent_mcp` internals.
2. **A named origin for scheduled starts.** `ORIGIN_SESSION_RE` (`child_tasks.py:1213`) accepts session tags and named
   origins (`grokbot`). Add a `scheduler:<name>` form, so the Office and Pulse show "Desk scheduler" rather than
   "started on this machine without a session tag".
3. **`scripts/install_exec_host.sh --root`**, already a follow-up in docs/runbooks/STUDIO-ENROLLMENT.md. Without it the
   Studio has no archive-cleanup LaunchAgent. The Desk adds about 10–15 task records a weekday.
4. **#166 (open)**: a denied tool call can still end `succeeded`. The Desk relies on `verify_run.py` meanwhile. Surfacing
   `permission_denials` in `task_status` would let the runner name the cause.
5. **A test of a `dontAsk` sub-orchestrator using its `mcp__cortados-route__*` tools** (§2 caveat 2). Only needed for
   Option A.
6. **Config, not code:** add `com.forest.desk.hourly`, `com.forest.desk.morning` and `com.forest.desk.sunday` to the
   Studio's `~/.config/cortados/heartbeat.json` `jobs`, so the Live tab shows each schedule's last exit.

## 8. What must change in `desk/schedules/*.md` and `desk/DESK.md`

- **Headers.** "Laptop Claude Code scheduled task" becomes "Studio LaunchAgent `com.forest.desk.<mode>` running
  `desk/bin/desk_runner.py <mode>`". With Option B the file becomes the runner's specification (and its tests), no
  longer a prompt.
- **HOST AND COMMANDS.** Delete the laptop fallback (H = "here" on the laptop, `/Users/5425855/code/Portfolios`,
  `/usr/bin/python3` for PY) and the ssh `X(cmd)` wrapper:
  - commands run locally in `W = /Users/velox/desk-runner/Portfolios`;
  - `PY = .venv/bin/python` always;
  - drop "omit the opend_snapshot.py entry when H is here".
- **Step 5** (ToolSearch for cortados-route and PushNotification): delete. A failed `start_task` is a FAIL with
  `reason=start_<refused|ambiguous>`.
- **start_task calls.** `host "here"` (from the Studio). Waiting is `child_tasks.watch` in the runner (Option B), or the
  foreground `wait_command` (Option A), instead of `wait_task` loops. Add the per-schedule deadline (§4.1).
- **Notify steps** (hourly 10, morning 11, Sunday equivalent) and FAIL-NOTICE: replace "PushNotification" with "write
  the decided text to `desk/state/outbox/<RUN_ID>.txt` (git-ignored) via `brief_lint.py … --outbox <RUN_ID>`". The
  runner sends it with `notify.py` after release. `brief_lint.py text` stays the check for fixed notices.
- **Hard rule 2 in the schedules and in DESK.md.** "The one exception is yours alone: PushNotification" becomes "The
  only outward message is the runner's one notification per run through `desk/bin/notify.py`; no role and no model
  sends anything."
- **Step 9 / 10 tail.** Delete "With H = studio and PUB.published true: cd /Users/5425855/code/Portfolios && git pull
  --ff-only". The laptop clone and the dev clone pull from `origin` themselves.
- **Run id.** HHMM comes from the runner's calendar slot (it passes it in). Add the late-start SKIP rule (§6.1).
- **Heartbeat line.** Add `cost=<sum of total_cost_usd>` and `models=<router_run.model per role>`.
- **DESK.md "How runs execute" §1 and §4**: rewrite as above. Add the `desk-runner` clone to "Where things live" and the
  outbox to the `state/` row.
- **New files:**
  - `desk/bin/desk_runner.py`, `desk/bin/notify.py`, `desk/bin/install_launchd.sh` (generates the three plists, with
    `--dry-run`);
  - `tests/test_desk_runner.py`, with a fake `call_child_tool` and `watch`; never start a real task in a test;
  - the Air watchdog script (`desk/bin/watchdog.py`) and its plist;
  - `selfcheck.sh` checks that no schedule mentions PushNotification and that `notify.py` reads its secret only from
    `~/.config/desk/`.

## 9. Assumptions not verified

- Auto-login of the Studio after a power-loss restart. LaunchAgents need a login session.
- `dontAsk` + `mcp__cortados-route__*` allow rules for a sub-orchestrator (Option A only).
- A second `.venv` clone can run `opend_snapshot.py` (OpenD accepts it; port shared).
- The cost of a Fable-pinned desk head, and whether ≈ US$100–200/week list-equivalent fits the pool's weekly limits.
- The owner has Discord (or ntfy/Pushover) on the phone with notifications on.
- The Air can `ssh studio` from a LaunchAgent. Interactive Air → studio ssh works per the enrollment runbook; a
  LaunchAgent's ssh-agent / key access was not tested.
- That Claude Code `PushNotification` cannot reach the phone from an unlogged headless session. This rests on its own
  description (Remote Control needs a claude.ai login), not on a test.
