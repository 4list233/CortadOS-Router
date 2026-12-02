"""Child tasks: whole tasks handed to a separate headless Claude Code session on THIS machine, run through the CortadOS
provider, with only the result coming back. Backs the `start_task` / `task_status` / `wait_task` / `list_tasks` /
`cancel_task` tools of the `cortados-route` MCP server (subagent_mcp.py).

Why a separate module: route_task in subagent_mcp.py is standalone (stdlib, no package import). A child session needs
the whole-session launcher's env/argv construction (cortados_router.session.prepare: provider env, sub/<model> pin,
routed native subagents, 0600 settings file), so this module imports the package. subagent_mcp imports it lazily,
after putting the repo root on sys.path, so route_task keeps working even if this module cannot load.

Layout per task (all under a verified private 0700 directory, default ~/.config/cortados/tasks/<task_id>/):
  meta.json     what was asked (task text length, cwd, orchestrator, permission mode, runner pid, start time)
  prompt.txt    the task text, fed to `claude -p` on stdin (never argv: argv is world-readable in `ps` and size-capped);
                redacted in place by the runner with the logs once the child has exited
  session-*.json the launcher's 0600 settings (holds the provider token; never printed)
  stdout.log    claude's `--output-format stream-json` events, ending in its result record;  stderr.log  claude's diagnostics
  result.json   written by the runner when the child ends: exit code, end time, cancelled/timed-out flags
  cancelled     marker written by cancel_task before it signals the runner's process group

Run export (#91): when a task ends, the runner appends one finalized, redacted record of the run (prompt, assistant
text, tool calls and results, result, metadata, run-level model info) to the host's append-only export file
($CORTADOS_HOME/exports/task-runs.jsonl, or CORTADOS_TASK_EXPORT) for Grounds to capture; see "task run export" below.

The runner (`python3 -m cortados_router.child_tasks --run <dir>`) is a detached session leader (start_new_session), so
the child survives the MCP server (the desktop app may restart it) and cancel_task can signal exactly that process group.

Execution host (owner decision 2026-11-08, #89/#86): the child runs on the configured host (exec_hosts.py; default the
Air; host "here" is the machine running this server, 2026-11-13), not necessarily on the machine running this server. When that host is another machine, start() forwards the
request over ssh to this same module in --remote mode there, and keeps a stub (<task_id>/remote.json) so status, wait,
list and cancel know where to ask. On the host, a task gets a workspace under <root>/active/<task_id> (workspaces.py:
a git worktree of repos/<name>, or a plain folder) that the runner prepares before the child starts and settles
(archive/ or held/) after it ends. A chrome child on a `gui` host is launched as a per-task LaunchAgent in the
desktop session (gui/<uid>), because an ssh session cannot read the login Keychain that holds Claude's login; chrome
children take a host-wide lock one at a time (Chrome serves one client). A routed child that names `connectors` on a
`gui` host takes the same LaunchAgent path (the connectors' MCP OAuth tokens are in that Keychain too) but stays
routed: no chrome lock, no login mode; its env reaches the runner through 0600 task-dir files, never the plist.

Being told when a child ends (issue #87): `python3 cortados_router/child_tasks.py --watch <task_id> ...` is a blocking
CLI for the orchestrator's machine. It polls the same status path task_status uses (a remote task is asked over ssh;
never a local fallback), prints one JSON line of metadata per task as it ends, and exits with the outcome; run in the
background by a Claude Code session, its exit wakes the session. start_task returns the exact command as `watch_command`.
Stdlib only.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import math
import os
import plistlib
import random
import re
import secrets
import shlex
import shutil
import socket
import stat
import string
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

if __name__ == "__main__" and not __package__:
    # The runner is started by file path (not `-m`), so no PYTHONPATH pointing at this repo leaks into the child's tool
    # environment (it would shadow `tests`, `s1`, `cortados_router` in unrelated repos); put the root on sys.path here.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cortados_router import exec_hosts, paths, redact, session, stack, steer as steer_notes, workspaces  # noqa: E402
from cortados_router.safe_text import escape_controls, quoted  # noqa: E402
from cortados_router.provider import routing as _routing  # noqa: E402  (model names only; session loads it anyway)

REPO_ROOT = Path(__file__).resolve().parent.parent
TASKS_DIR = "~/.config/cortados/tasks"
# Strict: the id becomes a path component (no traversal), and it is the child's x-cortados-run-id, so it must also
# match the provider's run-id pattern [A-Za-z0-9_-]{8,64} (it does: 24 chars of digits, hex and one '-').
TASK_ID_RE = re.compile(r"t\d{14}-[0-9a-f]{8}")     # always used with fullmatch ($ would accept a trailing newline)
EVENT_LOG = "child-tasks.jsonl"     # under the router's state dir (paths.state_dir()): one line per lifecycle event
RUN_FETCH_TIMEOUT_S = 10            # the run record is a small in-memory lookup; do not hold task_status hostage
_urlopen = urllib.request.urlopen   # tests replace this
# Permission modes a child may run in (claude 2.1.316 `--permission-mode`). Nobody is there to answer a prompt, so:
#   auto (default): a safety classifier approves or denies each action, so an unattended child can run Bash/tests
#                   without a blanket bypass;
#   acceptEdits:    file edits in cwd go through, other approval-needing calls are denied;
#   manual:         every approval-needing call is denied (read-mostly; with --permission-prompts none nobody is asked);
#   dontAsk:        anything not pre-approved by permission rules (or `allowed_tools`) is denied without asking;
#   plan:           read-only planning.
# bypassPermissions is NOT offered: an unattended session with unreviewed shell access and the user's full MCP set is
# too much blast radius to enable by a tool argument; widen with `allowed_tools` instead.
PERMISSION_MODES = ("auto", "acceptEdits", "manual", "plan", "dontAsk")   # each is a 2.1.316 --permission-mode choice
DEFAULT_PERMISSION_MODE = "auto"
# Not every model can run in auto mode. Claude Code 2.1.316 checks the session model at startup and, for one it does not
# support, logs "auto mode disabled: model <m> does not support auto mode" and drops the session to `default`; with
# --permission-prompts none every approval-needing call is then denied ("no approval surface"). Verified 2026-11-02 on
# 2.1.316 with --debug-file against a local capture endpoint (modelSupported=false): sub/claude-haiku-4-5-20251001 and
# claude-haiku-4-5-20251001; supported: cortados, sub/claude-haiku-5-5, sonnet-4-6/5/5-5, opus-4-6/5-5, fable-5,
# gpt-5.6-luna, gpt-6.1-sol, qwen-27b. The CLI's rule is "a name containing haiku, except claude-haiku-5-5".
AUTO_MODE_EXCEPTIONS = ("claude-haiku-5-5",)
# How a requested mode appears in the stream's system events (2.1.316, checked 2026-11-02): `manual` is reported as
# `default` (the others as themselves), so a manual child is not warned about a mode it never left.
MODE_REPORTED_AS = {"manual": "default"}
# Explicit modes that, with --permission-prompts none and no `allowed_tools`, leave a child that cannot run WebSearch,
# WebFetch, Bash or MCP tools: every such call is denied (#140: a research child "succeeded" with all 4 calls denied).
# start_task refuses them unless allowed_tools pre-approves something. The value is what such a child can still do.
# `plan` is not here: read-only is what it is asked for. A defaulted NO_AUTO_FALLBACK with no allowed_tools is refused too,
# by resolve_permission_mode (no_auto_refusal), since it is the same dead end the caller did not even choose.
NEEDS_ALLOWED_TOOLS = {"acceptEdits": "edit files", "manual": "read files", "dontAsk": "read files"}
SUGGESTED_TOOLS = '["WebSearch","WebFetch","Bash"]'


def mode_refusal(permission_mode, tools):
    """The refusal text for an explicit mode that cannot work unattended with no allowed_tools, or None."""
    can = NEEDS_ALLOWED_TOOLS.get(permission_mode)
    if can is None or tools:
        return None
    return (f"permission_mode {permission_mode!r} with no allowed_tools is refused: a headless child in this mode can "
            f"only {can}; every other tool call (WebSearch, WebFetch, Bash, MCP tools) is denied because nobody can "
            f"approve it. Use permission_mode \"auto\" (the default: leave it unset) or pass allowed_tools "
            f"(e.g. {SUGGESTED_TOOLS}).")


# The mode a defaulted task gets on a model without auto mode, when allowed_tools are given: file edits in cwd and the
# pre-approved tools still go through unattended. With no allowed_tools the defaulted task is refused (no_auto_refusal).
NO_AUTO_FALLBACK = "acceptEdits"


def no_auto_refusal(model):
    """The refusal text for a task with permission_mode unset on a model without auto mode and no allowed_tools.
    Reason (owner decision 2026-11-23, follow-up to #140): the fallback would be NO_AUTO_FALLBACK with nothing
    pre-approved, the same dead end #140 refuses when chosen explicitly: every WebSearch, WebFetch, Bash or MCP call is
    denied while the task still ends `succeeded`. A caller who left the mode unset expects auto, so refuse, do not warn."""
    return (f"{model} has no auto mode in Claude Code, and with permission_mode unset and no allowed_tools this headless "
            f"child would fall back to {NO_AUTO_FALLBACK} and could only edit files: every other tool call (WebSearch, "
            "WebFetch, Bash, MCP tools) would be denied because nobody can approve it. Refused; do one of: "
            "(a) pin a model with auto mode (e.g. claude-haiku-5-5, or any non-haiku model); "
            "(b) set permission_mode explicitly (\"plan\" for read-only work; acceptEdits, manual and dontAsk still need "
            f"allowed_tools); (c) pass allowed_tools (e.g. {SUGGESTED_TOOLS}).")


# claude.ai connectors are disabled in token-auth sessions (the child authenticates to the provider with a token), so
# the servers behind the user's connectors are loaded directly from this MCP config file when it exists.
CONNECTORS_CONFIG = "~/.config/cortados/connectors.mcp.json"
PRUNE_AGE_S = 14 * 24 * 3600        # finished task dirs (logs, prompts) accumulate; drop them after two weeks
MAX_TASK_CHARS = 200_000            # a prompt beyond this is a document dump, not a task; refuse rather than truncate
MAX_ALLOWED_TOOLS = 64              # an allowlist longer than this is not a reviewed allowlist
# Our bound, not claude's (it documents none): real patterns are short (`Bash(npm test:*)`, `mcp__server__tool`); 200
# leaves room for long MCP names while keeping a pasted blob out of argv and meta.json.
MAX_TOOL_PATTERN = 200
# Orchestrator: 'cortados', an alias, a model id, or a friendly name with its spaces already turned into dashes
# (pin_model). The longest pinnable id is ~30 chars; 81 (1 + 80) is our bound that keeps a pasted blob out of argv,
# and the charset keeps it a plain model id.
ORCHESTRATOR_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,80}")
MIN_TOKEN_LEN = 8                   # same floor as subagent_mcp.route_task: shorter is not a provider token, and a
                                    # shorter one could not be redacted without mangling ordinary words
CHILD_MAX_S_DEFAULT = 3 * 3600      # an unattended child that never ends burns quota (override: CORTADOS_CHILD_MAX_S)
# A sub-orchestrator (delegate: true) waits on 3 h workers and then verifies and merges them: 6 h (owner decision
# 2026-11-27, docs/STEER-TASK.md "A"). Every other child, its workers included, keeps CHILD_MAX_S_DEFAULT.
SUB_ORCHESTRATOR_MAX_S_DEFAULT = 6 * 3600
MAX_S_ENV = "CORTADOS_CHILD_MAX_S"
SUB_MAX_S_ENV = "CORTADOS_SUB_ORCHESTRATOR_MAX_S"
# Recovery runs inside status/list/prune/wait calls, so its TERM->KILL wait is short: a full KILL_GRACE_S per crashed
# task would stall every such call; a child that was going to exit cleanly on TERM does so within seconds.
RECOVERY_GRACE_S = 5
KILL_GRACE_S = 30                   # after SIGTERM to claude's process group, wait this long, then SIGKILL the group
META_GRACE_S = 60                   # a task dir with no meta.json older than this is a failed start, not "running"
RESULT_CHARS = 20_000               # result text returned through MCP; MCP clients choke on huge tool results
REDACT_FAILED_PLACEHOLDER = "(withheld: the runner could not redact this log)"
LOGS_WITHHELD_NOTE = ("logs withheld: the runner died before redaction, and the current credentials do not match the ones "
                      "this task was launched with. The raw stdout/stderr logs in the task dir contain the launch "
                      "credential and must not be read or shared.")
LOG_TAIL_CHARS = 2_000              # stderr tail shown on failure
# The Claude desktop app's Code session times every MCP request out at 60 s (observed 2026-11-03: "Request timed out"
# at ~61 s on wait_task calls). The reply must land before that, end to end: the polling loop AND the status() work
# after it (a crashed child's recovery: RECOVERY_GRACE_S + ps calls; the run-record fetch, which shrinks to what is
# left of the deadline, min 1 s). POST_WAIT_RESERVE_S covers that work plus a margin, so the default wait is 50 s.
# ASSUMPTION: ps returns promptly (well under 1 s on a healthy macOS). Its PS_TIMEOUT_S guard only stops a hung ps
# from blocking forever; under a stuck process table two ps calls can still push one reply past the client timeout.
# Not derived from the deadline because a ps cut short reads as UNKNOWN/False and would skip the recovery.
# Clients with a longer request timeout raise the cap with CORTADOS_WAIT_MAX_S (read via wait_max_s()).
CLIENT_REQUEST_TIMEOUT_S = 60
POST_WAIT_RESERVE_S = 10            # recovery (5 s grace + prompt ps calls) + >= 1 s run fetch + slack for disk and JSON-RPC
WAIT_MAX_S = CLIENT_REQUEST_TIMEOUT_S - POST_WAIT_RESERVE_S
# No MCP client the router serves holds a request open for an hour; a larger value is almost surely a unit slip
# (milliseconds), and taking it would let one wait_task call block its client far past any request timeout.
WAIT_MAX_S_CEILING = 3600
# --watch (issue #87): the orchestrator's background watcher. It polls status() for each named task; a remote task
# costs one ssh round trip per poll, so the cadence is coarse (the session is woken when the command exits; a task is
# never missed, only seen up to one interval late).
WATCH_INTERVAL_S = 30
# A running task is "stalled" when nothing about it has changed for this long: state, phase, workspace state and
# last_output_at (the mtime of the child's stdout/stderr logs: claude -p streams an event per tool call and reply, so a
# child that is working writes). 30 minutes is well above any single tool call seen on a child (a full test suite, a
# clone, a long build run inside one Bash call) and far below the child's own 3 h cap (CHILD_MAX_S_DEFAULT), so a hung
# child surfaces hours earlier. The same window applies to a task whose status was readable and then stopped being
# (the host went away mid-run). Stalled is a REPORT, not a cancel: the task keeps running on its host; the orchestrator
# decides (task_status, cancel_task, or arm the watch again).
WATCH_STALL_S = 30 * 60
# A task with a `phase` (queued for the host's Chrome lock) gets a longer window: WATCH_QUEUED_STALL_S, defined with
# CHROME_QUEUE_MAX_S below.
# A task whose status has NEVER been read (bad host, host down from the start) is given this many consecutive attempts,
# one interval apart, before the watch reports that it cannot watch it (exit 2): a typo or a down host should fail in
# about a minute, not after the stall window.
WATCH_CONNECT_ATTEMPTS = 3
# blocked (#166, docs/proposals/166-BLOCKED-STATE.md §3): the child's denied tool calls mean its work was not done
# (blocked_by: classifier_unavailable | policy | mode); terminal like failed, --watch exits 1 for it.
# start_failed: a remote stub, START_FAILED.
TERMINAL_STATES = ("succeeded", "failed", "cancelled", "blocked", "start_failed")
BLOCKED_CAUSES = ("classifier_unavailable", "policy", "mode")
OWNER_ACTIONS_FILE = "owner-actions.json"   # in the task dir: the §5.1 record of each policy-denied call (0600)
OWNER_ACTIONS_SHOWN = 10                    # task_status shows at most this many; the file and result.json hold all
OWNER_ACTION_INPUT_CHARS = 4000             # each string of a recorded tool input is capped at this
# The Office view (provider/office.py): a child's title and its orchestrator's session tag ride on its requests as
# headers and on its events. A title is the orchestrator's short label (the owner's cap: 80 printable ASCII chars; a
# longer or odd one is refused, not cut, so the caller sees why). The tag is an opaque hash (16-64 hex). Project and
# device are derived (cwd basename, short hostname) and simply left out when they do not fit the view's charset.
TITLE_RE = re.compile(r"[\x20-\x7e]{1,80}")
SESSION_TAG_RE = re.compile(r"[0-9a-f]{16,64}")
_OFFICE_NAME_RE = re.compile(r"[A-Za-z0-9._ -]{1,64}")
_DEVICE_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
PS_TIMEOUT_S = 10                   # guards a hung ps only (see the ASSUMPTION above)
RUN_FETCH_MIN_S = 1                 # a fetch with less than this left is not worth starting short of zero

# --- execution host, workspaces, launchd (2026-11-08) -------------------------------------------------------------
REMOTE_STUB = "remote.json"         # in a local task dir: {"host": <name>} — the task lives on that execution host
# The most of a remote stub that is ever read. A stub is a host name, a time and four origin tags (well under 1 KiB);
# the live view reads the stub of every task id another host's heartbeat names (remote_stubs_by_id), so a corrupt or
# planted remote.json must cost a bounded read, never an unbounded parse (review round 5, P2).
REMOTE_STUB_MAX_BYTES = 16 * 1024
# Under the tasks root: by-origin/<origin_session>/<task id> (empty files), one per remote stub that names its
# orchestrator. Not a task dir (the name never matches TASK_ID_RE). Written by _write_stub, read by remote_stubs_for,
# pruned with its stubs by prune().
ORIGIN_INDEX = "by-origin"
# Under the tasks root: by-machine/<origin_machine>/<task id> (empty files), one per remote stub that carries NO origin
# session but this machine's origin_machine tag: the session view's untagged group finds them without listing every task
# dir (remote_stubs_for_machine). Written by _write_stub, pruned with ORIGIN_INDEX (review round 1 of the pulse branch).
MACHINE_INDEX = "by-machine"
WORKSPACE_FILE = "workspace.json"   # in the task dir on the host: the workspaces.prepare()/settle() record
LAUNCHD_FILE = "launchd.json"       # in the task dir: {"label", "domain", "plist", "booted_out"} for a launchd task
QUEUED_MARKER = "queued"            # in the task dir while the runner waits for the host's Chrome lock
LAUNCHCTL = "/bin/launchctl"        # absolute, like PS: MCP servers start with a thin PATH
LAUNCHD_LABEL_PREFIX = "com.cortados.task."
# launchctl answers at once; a hung one must not hold start_task (the MCP client's 60 s) hostage.
LAUNCHCTL_TIMEOUT_S = 20
# One Chrome per host, one client at a time (Claude in Chrome): chrome children on a host serialize on this lock,
# in the private tasks dir. Polled, not blocking: the wait must notice a cancel (SIGTERM) and the cancelled marker.
CHROME_LOCK = "chrome.lock"
CHROME_QUEUE_POLL_S = 0.5
# A browser task that has waited this long for Chrome is stale (the orchestrator has moved on); it fails instead of
# starting hours later unattended. Separate from CHILD_MAX_S, which counts from the spawn.
CHROME_QUEUE_MAX_S = 6 * 3600
# --watch's window for a task with a `phase` (queued for that lock). A queued task is waiting, not working: no log is
# written while it waits, so the ordinary WATCH_STALL_S would call every queue a stall. The lock's holder is a chrome
# child that CHILD_MAX_S_DEFAULT ends within 3 h, but the queue is not one deep: a third chrome task legitimately waits
# behind two, up to the runner's own queue cap (CHROME_QUEUE_MAX_S, 6 h), after which the runner itself fails the task.
# So a phase unchanged for that cap plus the ordinary window is a runner that died waiting or a lock that nobody
# releases. Same report as a stall (not a cancel).
WATCH_QUEUED_STALL_S = CHROME_QUEUE_MAX_S + WATCH_STALL_S
# A routed launchd runner (connectors on a gui host) gets its env from this 0600 file, not from the plist: the plist
# would otherwise carry whatever the server's env holds. session-*.json, so _remove_settings deletes it with the
# settings file. It omits every key the launcher's 0600 settings file sets (the provider token among them): the runner
# takes those from the settings file, so the token is at rest in one file only.
RUNNER_ENV_FILE = "session-runner-env.json"
# Observed on the Air 2026-11-09: a child spawned from an ssh session got no tools from its connectors and
# CREDENTIAL_STORE_UNAVAILABLE, because Claude Code keeps MCP OAuth tokens in the login Keychain.
CONNECTORS_NO_GUI_WARNING = ("connectors were requested on an execution host without `gui: true`: the child is spawned "
                             "outside the desktop session and may not reach the login Keychain where Claude Code keeps "
                             "MCP OAuth tokens, so OAuth connectors may load no tools (CREDENTIAL_STORE_UNAVAILABLE); "
                             "set `gui: true` on the host if a user is logged in to its desktop")
# A remote wait is shortened by this much so the ssh round trip (connect + reply) still lands inside the local cap.
SSH_OVERHEAD_S = 3
# start_task runs the archive cleanup opportunistically (so it happens even where the daily job is not installed)
# but deletes at most this many entries per call: start_task must answer within the MCP client's timeout.
_REMOTE_SERVING = False             # set in --remote mode: a request that still resolves to another host is a loop


def wait_max_s(env=None) -> float:
    """The wait cap: WAIT_MAX_S, or CORTADOS_WAIT_MAX_S when set. A set value that is not a number of seconds in
    (0, WAIT_MAX_S_CEILING] raises TaskError (like CORTADOS_CHILD_MAX_S): a typo must not silently become 50 s."""
    raw = (os.environ if env is None else env).get("CORTADOS_WAIT_MAX_S")
    if raw is not None and not isinstance(raw, str):   # an injected dict may carry a non-str: refused like junk
        raise TaskError(f"CORTADOS_WAIT_MAX_S={raw!r} is not a number of seconds")
    if raw is None or raw.strip() == "":
        return float(WAIT_MAX_S)
    try:
        v = float(raw)
    except ValueError:
        raise TaskError(f"CORTADOS_WAIT_MAX_S={raw!r} is not a number of seconds") from None
    if v != v or not 0 < v <= WAIT_MAX_S_CEILING:
        raise TaskError(f"CORTADOS_WAIT_MAX_S={raw!r} must be more than 0 and at most {WAIT_MAX_S_CEILING} seconds")
    return v


NESTED_ENV = "CORTADOS_CHILD_TASK"  # set in every child (a claim: depth itself comes from caller_identity, not from this)
# Claude Code refuses to start inside another Claude Code session when it sees this; the child is a fresh session.
STRIP_ENV = ("CLAUDECODE",)
MANAGED_DIRS = session.MANAGED_SETTINGS_DIRS   # tests point this elsewhere
# Children load the same ~/.claude/CLAUDE.md as the user's top-level sessions, whose ORCHESTRATOR directive says to
# delegate via start_task/route_task; this tells the child unambiguously that it is the delegate.
# Native subagents are fine (S1 routes them); starting further child tasks or re-handing the whole task off is not.
# #166 (docs/proposals/166-BLOCKED-STATE.md §3.4, owner decision 13): a child that stops on a denial costs one re-run
# instead of an hour of edits nothing tested. In CHILD_DIRECTIVE and SUB_ORCHESTRATOR_DIRECTIVE.
DENIAL_DIRECTIVE = ("A tool call denied with 'Classifier unavailable' (no safety verdict) did not run and will not run in "
                    "this session: stop, say exactly which calls were denied, and end your turn; the runner retries the "
                    "task with backoff by resuming this session in this same folder (your finished edits are kept), with "
                    "a note naming the denied calls. A call denied as a policy verdict (for example 'Data Exfiltration') is "
                    "for the owner: say so and end your turn; never work around it.")
CHILD_DIRECTIVE = ("You are a CortadOS CHILD TASK started by an orchestrator. Do the task yourself and completely. You may "
                   "use your own subagents for parts of it (they are routed by S1), but do not call start_task or "
                   "route_task (both are refused inside a child task) or hand the whole task off again. Your final message is returned to the orchestrator: end with a concise "
                   "report of what you did, what you verified, and anything left undone. Never end a turn while a "
                   "background job you started will take more than 25 minutes: poll it (check its output every few "
                   "minutes) until it finishes instead, because an idle conversation can be closed. " + DENIAL_DIRECTIVE)


# --- nested child tasks: one more layer (owner decision 2026-11-25, docs/NESTED-TASKS.md) ---------------------------
# Depth: the main session is 0, a child it starts is 1, a child a depth-1 SUB-ORCHESTRATOR starts is 2 (a worker).
# Only a depth-0 caller may start a sub-orchestrator (`delegate: true`); only a sub-orchestrator may start tasks from
# inside a child; workers never start. The caller's depth is NOT read from an env var a child could unset: it is the
# record of the nearest child-task RUNNER among the caller's process ancestors on this host (caller_identity), so the
# MCP server a child launches, any script it runs and any edited copy of either all resolve to that child's record.
MAX_DEPTH = 2
TASK_ID_ENV = "CORTADOS_TASK_ID"            # set in every child: its own task id (a claim, checked; see caller_identity)
TASK_DEPTH_ENV = "CORTADOS_TASK_DEPTH"      # informational only: never read to decide anything
TASK_DELEGATE_ENV = "CORTADOS_TASK_DELEGATE"   # informational only (1 in a sub-orchestrator)
CLAIM_ENVS = (NESTED_ENV, TASK_ID_ENV)      # either one set says "I am inside a child task"
CHILDREN_DIR = "children"                   # in a sub-orchestrator's task dir: one empty file per child it started
CHILDREN_LOCK = "children.lock"             # held while a child is started, and by cancel() while it marks the parent
CHILDREN_LOCK_WAIT_S = 120                  # longer than one remote start's ssh call; a stuck holder is reported, not waited on
CHILDREN_SHOWN = 500                        # children SHOWN per parent in task_status (presentation only): cancel and
                                            # the end-of-run report always enumerate every child (review r1, P2)
LIST_HOSTS_DEADLINE_S = 20                  # all host calls of one list_tasks together (review r6, P2)
LIST_MIN_CALL_S = 1                         # less left than this: the host is not asked (its rows say why)
CHILDREN_LIST_BATCH = 200                   # ids per remote `list` call (the host's list_recent caps one call at 200)
# A sub-orchestrator leaves a worker running past its own end only by naming it on a line of its final message that
# is EXACTLY `HANDOFF: <task id>` (optional trailing whitespace), outside fenced code and not quoted (review r2, P2: a
# loose match once took "No handoff is authorized for <id>", "> HANDOFF: <id>" and code-block lines for handoffs).
# Any other worker still running when it ends normally is cancelled and its task is marked incomplete (owner default
# 2026-11-25, docs/NESTED-TASKS.md "Lifecycle").
HANDOFF_RE = re.compile(r"HANDOFF: (t\d{14}-[0-9a-f]{8})[ \t]*")
FENCE_RE = re.compile(r" {0,3}(`{3,}|~{3,})")    # a Markdown code fence (CommonMark: up to 3 spaces of indent)
OUTCOME_INCOMPLETE = "incomplete"
# What a --remote host answers to `capabilities` (an older checkout answers "unknown remote operation"). EVERY remote
# start (plain and nested; fix round 4: older hosts are not supported, every host deploys from the same main) needs all
# of them on the target host, checked BEFORE anything is sent: an older host would ignore depth/delegate or the
# requested id, or launch after the requester settled the id start_failed (review r4, P1). start_refusal: the host's
# start handler marks a refusal that launched nothing (`failure.refused`), so the requester settles it at once.
# cancel_many (review r6, P2): one request cancels several ids, each answered by id (list_tasks forwards a host's
# pending cancels in one round trip).
# steer (docs/STEER-TASK.md): the `steer` op, a steering note appended to the host's task dir; steer_task requires it
# too, before it sends anything.
REMOTE_CAPABILITIES = ("depth", "delegate", "start_id", "cancel_tombstone", "status_tombstone", "start_refusal",
                       "cancel_many", "steer")
# stack (#133, docs/STACK.md): the host resolves a start's profile/playbook/role with its own stack.json and pinned
# CortadOS Stack checkout. Advertised by every current host but REQUIRED only of a start that names a profile (a host
# without it refuses that start before anything is sent), so hosts without the Stack keep taking every other start.
STACK_CAPABILITY = "stack"
# The Stack request's fields a remote start sends (the host validates them again with stack.request). The task-file
# fields (#161) need the host capability STACK_TASK_CAPABILITY: a host on an older checkout would drop them and start
# a task whose stop gate is BLOCKED on every Stop, so it is refused before anything is sent.
STACK_ARGS = ("profile", "playbook", "role", "overlay") + stack.TASK_FIELDS
STACK_TASK_CAPABILITY = "stack-task-file"
# stack-push (#161 part 2): the host's runner pushes a Stack worker's own branch after a PASS (_stack_push). Required of a
# start whose role is in stack.PUSH_ROLES with a repo: an older host would hold every such worker's branch unpushed.
STACK_PUSH_CAPABILITY = "stack-push"
# review_of (#95): the host takes a start's `review_of` / `exclude_models`, resolves review_of's builder models from its
# own task record and sends them as x-cortados-avoid-model on the child's requests. Required only of a start that names
# either: an older host would ignore both and route the review freely.
REVIEW_CAPABILITY = "review_of"
# requeue (#166 stage C, docs/proposals/166-BLOCKED-STATE.md §4.4): the host honours a start's `requeue: false` (the
# per-start opt-out of the runner's automatic re-queue). Required only of a start that passes it: a plain start needs
# nothing (the attempt loop is host-local), and an older host would silently ignore the opt-out, so it fails closed.
REQUEUE_CAPABILITY = "requeue"

# --- automatic re-queue of a child the auto-mode classifier left without a verdict (#166 stage C, §4) -----------------
# A child whose denied calls got NO safety verdict (cause classifier_unavailable: an outage) did not do that work; the
# runner keeps its task dir, settings file and workspace, waits with backoff and resumes the SAME Claude session
# (`--resume <session_id>`), so finished edits are kept, and only then settles and publishes. Owner 2026-12-01
# (decisions 5 and 6): 3 retries (4 runs) at 2, 5, 15 min ±20 %, under the task's own max_s (a retry needs
# REQUEUE_MIN_REMAINING_S left after the wait), DEFAULT ON, switched off per host by CORTADOS_CHILD_REQUEUE=off or per
# start by `requeue: false`; a session that cannot be resumed gets ONE fresh start with the original prompt plus a note.
# Never retried: policy, mode and other denials, classifier_transcript_too_long; a no-check-in-this-session code is
# retried once. No health probe: blind backoff. The schedule is decided at start and written into cmd.json (`requeue`),
# the runner's one source for it; tests shorten it there.
REQUEUE_ENV = "CORTADOS_CHILD_REQUEUE"
REQUEUE_DELAYS_S = (120, 300, 900)          # before retry 1, 2, 3 (2, 5, 15 min)
REQUEUE_JITTER = 0.2                        # ±20 % of each delay
REQUEUE_MAX_ATTEMPTS = 4                    # runs in all: the first plus 3 retries
REQUEUE_MIN_REMAINING_S = 600               # of max_s that must be left after the wait, else the task ends blocked
REQUEUE_POLL_S = 0.1                        # the wait checks the cancelled marker and the max_s deadline this often
REQUEUE_RESUME_FAIL_S = 30                  # a resume exiting non-zero within this with no result record: fresh fallback
REQUEUE_FILE = "requeue.json"               # in the task dir while the runner waits: {attempt, attempts_max, next_at, ...}
REQUEUE_NO_CHECK_CODES = frozenset({"auto_mode_no_check_in_session", "auto_mode_stop_no_check_in_session"})
REQUEUE_STOPPED_REASONS = ("retries exhausted", "policy denial", "no check in this session", "not enough time left",
                           "switched off", "cannot resume", "cancelled")
ATTEMPT_EVENT = "cortados_attempt"          # the runner's own stdout.log line between attempts: {type, n, at, reason, mode}
ATTEMPT_FAILED_EVENT = "cortados_attempt_failed"   # ... and after a launch that produced no result record (§4.2 fallback)
RESUME_NOTE = ("Attempt {n} of this task. In the previous attempt the auto-mode safety classifier was unavailable, so these "
               "tool calls were denied and did not run:\n{calls}\nNothing else was lost. Before continuing, run `git status` "
               "and `git diff --stat` (or list the files you changed) and re-read any file you edited, then redo only what "
               "was denied and finish the task.")
FRESH_NOTE_PREFIX = "A previous attempt left partial work in this folder. "
# The requester's cache of hosts that confirmed REMOTE_CAPABILITIES, in its tasks root: one handshake per host per
# CAPABILITY_CACHE_S, so a plain start does not pay a second ssh round trip each time. Only a confirmation is cached
# (a refused host is asked again next time: an updated checkout is picked up at once); an entry is keyed by the host's
# name, ssh destination and router path (a reconfigured entry is asked again) and invalidated on any protocol error.
CAPABILITY_CACHE = "host-capabilities.json"
CAPABILITY_CACHE_S = 600
# Its sibling lock file: every read-modify-write of the cache (a recorded confirmation and the markers it clears) runs
# under an exclusive flock on it (review r5, P3). Waited for at most CAPABILITY_LOCK_WAIT_S, by a confirmation only:
# the cache is best effort, a busy lock only costs a handshake. An invalidation never takes it (CAPABILITY_INVALID).
CAPABILITY_LOCK = "host-capabilities.lock"
CAPABILITY_LOCK_WAIT_S = 5
# Per host, beside the cache: `<CAPABILITY_INVALID>.<hash of the host's name>.<uuid4>`, one NEW empty file per
# invalidation (O_EXCL, no lock, no wait), so an invalidation is never skipped (review r6, P2) and never waits (review
# r7, P3). _cached_capabilities treats the host as invalid while ANY of its markers exists; a handshake removes only
# the markers it snapshotted before it was sent (review r7, P2: a newer marker survives; no timestamps, no clock).
CAPABILITY_INVALID = "host-capabilities.invalid"
# In a start_unconfirmed stub's dir: held (flock, exclusive) by the requester from before the stub is published until
# its start RPC has returned and the stub is settled. Reconciliation (status, wait, cancel, the cascade, the daily pass)
# probes it without blocking and leaves an in-flight start alone (review r4, P2: a daily pass once tombstoned a start
# still in flight). A crashed requester's lock is released by the kernel, so reconciliation then proceeds.
START_LOCK = "start.lock"
START_UNCONFIRMED = "start_unconfirmed"     # a remote stub's flag: the start was sent, its reply never arrived
# In a remote stub's dir (confirmed or not): a cancel_task / cascade cancel of this id that its host has not yet
# acknowledged (review r5, P1: a cancel marked while the start was in flight was lost when the requester died after
# the start was confirmed). Written before the cancel is sent, independent of the start's confirmation state, and
# removed ONLY when the host answers the cancel for this id (cancelled, already ended, its tombstone, or no such task).
# status / wait / list and the daily pass forward it to the host by id whenever the host answers; a stub carrying it is
# never pruned by age. A file of its own, not a field of remote.json, so no concurrent rewrite of the stub can drop it.
CANCEL_PENDING = "cancel_pending"
# Its counterpart (review r6): the host's acknowledgement of a cancel for this exact id ({"task_id": ...}), written
# before CANCEL_PENDING is removed. A `cancelled` marker in a remote stub without it is a cancel still owed.
CANCEL_ACKED = "cancel_acked"
# A remote stub's terminal flag (its reason, a string): the host itself answered that it has no task under this id, or
# only the cancelled placeholder (tombstone) of one. Never running, never "failed" on the host; kept for the report.
# The one rule (review r3, P1): an intent is never deleted because its start failed; it stays start_unconfirmed until
# the HOST answers for the id (status / cancel / list, by id), whatever ssh or its stderr said.
START_FAILED = "start_failed"
# A sub-orchestrator blocks in the FOREGROUND on its children: the watcher with this timeout fits under the Bash tool's
# 10-minute limit (600000 ms), and exit 3 means "still running, run it again" (SUB_ORCHESTRATOR_DIRECTIVE).
SUB_WAIT_TIMEOUT_S = 540
# Matches the runner's own command line, as _start (spawn: `--run <d> --lock-fd N`) and _launch_launchd (`--run <d>`)
# write it. Any tasks root: the root in the command line is the runner's own, not an env var of the caller.
RUNNER_CMD_RE = re.compile(r"child_tasks\.py --run (/.*/(t\d{14}-[0-9a-f]{8}))(?: --lock-fd \d+)?$")
# Which runner ancestors count: "any" (production: wherever the runner's tasks root is) or "tasks_dir" (only runners under
# this process's tasks_dir(); tests/__init__.py sets it, so a suite run INSIDE a real child task does not see its own
# runner as the caller of every in-process start). A module attribute, never an env var: an env var would be the very
# forgery this guard exists to stop; code that patches this module in its own process can already run claude directly.
ANCESTRY_SCOPE = "any"

SUB_ORCHESTRATOR_DIRECTIVE = (
    "You are a CortadOS SUB-ORCHESTRATOR: a child task the owner's main session started with delegate: true (depth 1 "
    "of 2). Your job is to plan, delegate, verify and report: break the task into self-contained pieces, start each "
    "with mcp__cortados-route__start_task (route_task for a text-only answer), check every result against its "
    "acceptance check, re-delegate or fix what is wrong, and report. Act directly only for trivial steps (reading files "
    "to plan, a one-line fix, merging your workers' branches). Your children are WORKERS: they cannot start tasks, "
    "chrome: true is refused for them, delegate: true is refused, and parent_task_id is set to your task id for you. "
    "They run on your host unless you name another (host 'here' is your host). Put everything a worker needs in its "
    "task text: it does not see your conversation. "
    "WORKSPACES: give each worker `repo` and either no `branch` (it gets task/<its id>) or a new branch name of its "
    "own; never the branch you hold (refused while you have it checked out). When they are done, fetch and merge "
    "their branches into yours yourself, then run the tests. "
    "WAITING: you run headless, so do not rely on background-command notifications. After starting workers, block in "
    "the FOREGROUND: run the `wait_command` from start_task's result (put every running worker's id in ONE command) "
    "with the Bash tool's timeout set to 600000 ms. Exit 3 means some are still running: run it again. Exit 0, 1 or 2 "
    "means the watch ended for every listed task, NOT that every worker ended: exit 1 also means a worker STALLED (no "
    "progress for 30 minutes) and may still be running, and 2 that one could not be watched. So read each one's "
    "task_status before treating a worker as ended; one still `running` is waited on again (or cancelled). Never end "
    "your turn while a worker you started is still running. When you end, every worker still running is cancelled "
    "and your task is marked incomplete, unless your final message names it on a line of its own as `HANDOFF: <task "
    "id>` (a deliberate handoff to the main session). If you fail, are cancelled or hit your run-time cap (6 h; "
    "each worker has 3 h), your "
    "workers are cancelled. Your final message is returned to the main session: end with what was done and by which worker (task id and "
    "final state of EVERY child you started), what you verified, and anything left undone. " + DENIAL_DIRECTIVE)


# --- chrome: true = LOGIN MODE (Forest's decision, 2026-11-03) ---------------------------------------------------
# Measured with Claude Code 2.1.316: a session pointed at the provider (ANTHROPIC_BASE_URL + ANTHROPIC_AUTH_TOKEN, or
# ANTHROPIC_API_KEY set, even empty) loads 30 tools and NO claude-in-chrome server; a plain claude.ai-login session loads
# claude-in-chrome (22 mcp__claude-in-chrome__* tools). So a chrome child runs directly on the user's login, unrouted by
# S1, spending the main Claude subscription. chrome: false is untouched.
LOGIN_LANE = "login (unrouted, chrome)"
# S1 cannot route a login-mode session, so the routed orchestrator `cortados` maps to this fixed model.
LOGIN_DEFAULT_MODEL = "claude-sonnet-5-5"
# A chrome child's env is built from an ALLOWLIST, not a denylist: the session holds a signed-in browser, so it must
# not inherit the provider credential (CORTADOS_PROVIDER_TOKEN/_FILE), the provider's internal address
# (CORTADOS_PROVIDER_URL), API keys/tokens/base URLs that drop the login auth (which disables Claude in Chrome), model
# overrides (ANTHROPIC_MODEL, ANTHROPIC_SMALL_FAST_MODEL, ANTHROPIC_DEFAULT_*_MODEL, CLAUDE_CODE_SUBAGENT_MODEL) or
# CLAUDE_CONFIG_DIR. A denylist misses whatever is added next; an allowlist cannot. Passed: what a shell session needs,
# plus the bookkeeping paths the runner (same env) reads so its state stays in the caller's (test's) throwaway dirs.
LOGIN_ENV_ALLOW = ("HOME", "PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "TERM", "COLORTERM",
                   "__CF_USER_TEXT_ENCODING",
                   "CORTADOS_HOME", "CORTADOS_HERMES_HOME", "CORTADOS_TASKS_DIR", "CORTADOS_TASK_EXPORT",
                   # Network config: without it a proxied or custom-CA network cannot reach claude.ai. These carry no
                   # credential, EXCEPT a proxy URL with userinfo (http://user:pass@host): login_env drops those.
                   "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
                   "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS")
LOGIN_PROXY_ENV = ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")
LOGIN_ENV_ALLOW_PREFIXES = ("LC_",)   # tests add their fake binary's control vars here
# Never passed even if a future allowlist edit would admit them (asserted by tests).
LOGIN_FORBIDDEN_ENV = ("CORTADOS_PROVIDER_URL", "CORTADOS_PROVIDER_TOKEN", "CORTADOS_PROVIDER_TOKEN_FILE",
                       "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL",
                       "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CONFIG_DIR",
                       # the ssh agent signs as the user (git push, ssh host): a browser task does not need it and an
                       # unattended auto-mode child must not hold it; git over ssh would be an explicit per-task opt-in
                       "SSH_AUTH_SOCK",
                       # Claude Code refuses to start inside another session when it sees this (STRIP_ENV)
                       "CLAUDECODE")
LOGIN_FORBIDDEN_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_", "CORTADOS_PROVIDER_")
# Settings files a login child reads; any of these keys in them would disable Chrome or send the session elsewhere.
# The child always uses ~/.claude: CLAUDE_CONFIG_DIR is not in LOGIN_ENV_ALLOW, so it never reaches the child.
USER_CLAUDE_SETTINGS = "~/.claude/settings.json"   # tests point this elsewhere
LOGIN_BAD_SETTINGS_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
# Browser control other than Claude in Chrome: a routed child without Chrome tools once drove the real Chrome through
# osascript (17 Bash calls) and kept stealing screen focus; Playwright/Puppeteer are unwanted (security). These Bash
# patterns only raise the cost of the osascript path (a shell can always spell it another way); CHROME_DIRECTIVE is the
# real control. mcp__cortados-route is removed because a child must not route or start tasks: this session is unrouted
# on the user's login and holds a signed-in browser, and the server would hand it the provider credential path.
CHROME_DISALLOWED_TOOLS = ("Bash(osascript:*)", "Bash(osascript *)", "Bash(*osascript*)", "Bash(open -a *)",
                           "Bash(*open -a*)", "Bash(npx playwright*)", "Bash(playwright*)", "Bash(*puppeteer*)",
                           "mcp__playwright", "mcp__puppeteer", "mcp__cortados-route")
CHROME_DIRECTIVE = ("BROWSER RULES: for any browser work use only the mcp__claude-in-chrome__* tools, working in your "
                    "own tab group. Never control a browser through AppleScript/osascript, Playwright, Puppeteer, "
                    "Selenium or by opening apps. If the Claude in Chrome tools are unavailable, stop and report that "
                    "instead of improvising.")


class TaskError(Exception):
    """`ambiguous` (start_task on a remote host): the launch request may have reached the host, so a child may be
    running although no task id came back. Callers that hold a concurrency slot keep it (bot_gateway)."""

    def __init__(self, *args, ambiguous: bool = False):
        super().__init__(*args)
        self.ambiguous = ambiguous


LAUNCHED = ("none", "maybe", "yes")     # StartFailed.launched: how far start() got before the unexpected exception
# A StartFailed type from an execution host's reply is shown to the caller: only a bounded identifier passes, anything
# else (long text, a non-string, a newline) becomes REMOTE_ERROR_TYPE.
EXC_TYPE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
REMOTE_ERROR_TYPE = "RemoteError"
# StartFailed types that are not a bug but a launch whose outcome is unknown: the guidance names the cause instead of
# "unexpected X (a cortados-router bug)". Keyed by type so an execution host's reply rebuilds the same words here.
LAUNCH_UNCERTAIN = {
    "LaunchctlTimeout": f"launchctl bootstrap did not answer within {LAUNCHCTL_TIMEOUT_S} s, so launchd may have "
                        "loaded the task's job",
    "LaunchdBootoutFailed": "the task's bookkeeping failed after its launchd job was loaded, and launchctl bootout "
                            "could not confirm the job was stopped",
    "ChildStopUnconfirmed": "the task's bookkeeping failed after its runner was started; the runner was stopped, but "
                            "its claude process group could not be confirmed stopped",
}


class LaunchUncertain(Exception):
    """Raised by _launch_launchd when the bootstrap request may have taken effect (launchd may have loaded the job and
    started the runner) although it did not answer: start() keeps the task record, so the task stays trackable and
    cancellable, and reports it as launched="yes" with its id. `kind` is the StartFailed type."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def start_failure_text(exc_type: str, where: str, launched: str, task_id=None) -> str:
    """The guidance for an unexpected exception inside start(): the exception TYPE (its text is unscrubbed and may
    quote record content, #94), where it happened, and what to do given how far the launch got. Built the same way
    for a local start and for one on an execution host (from the classification its --remote reply carries)."""
    cause = LAUNCH_UNCERTAIN.get(exc_type)
    if cause:
        head = f"start_task failed in {where}: {cause}"
        if launched == "yes" and task_id:
            return (f"{head}. Task {task_id} may be running: check it with task_status {task_id} (cancel_task "
                    f"{task_id} stops it) instead of calling start_task again.")
    else:
        head = (f"start_task failed: unexpected {exc_type} in {where} (a cortados-router bug: please report it with "
                "the time)")
    if launched == "yes" and task_id:
        return (f"{head}, after task {task_id} was launched: it may be running. Check it with task_status "
                f"{task_id} (cancel_task {task_id} stops it) instead of calling start_task again.")
    if launched == "none":
        return f"{head}, before any task was launched: nothing is running, and retrying may work."
    return (f"{head}, while a task was being launched. No task id came back, but a task may have started anyway: run "
            "list_tasks and look for it (by title or start time) before calling start_task again, so it does not run "
            "twice.")


class StartFailed(TaskError):
    """An unexpected (non-TaskError) exception inside start(), classified at the launch boundary: `launched` is
    "none" (nothing was spawned or sent: retrying is safe), "maybe" (it happened during the spawn or the request to
    the execution host) or "yes" (after the launch; `task_id` names the task). Only "maybe"/"yes" are ambiguous. The
    message is complete guidance (start_failure_text); `exc_type` is the original exception's class name."""

    def __init__(self, exc_type: str, where: str, launched: str, task_id=None):
        launched = launched if launched in LAUNCHED else "maybe"
        task_id = task_id if isinstance(task_id, str) and TASK_ID_RE.fullmatch(task_id) else None
        if launched == "yes" and task_id is None:
            launched = "maybe"
        super().__init__(start_failure_text(exc_type, where, launched, task_id), ambiguous=launched != "none")
        self.exc_type, self.where, self.launched, self.task_id = exc_type, where, launched, task_id

    def failure(self) -> dict:
        """The classification for a --remote reply (no text: the caller rebuilds the guidance with its own words)."""
        return {"type": self.exc_type, "launched": self.launched, "task_id": self.task_id}


class RecordError(TaskError):
    """A task record on disk (meta.json, result.json, remote.json, ...) that exists but cannot be read: corrupt JSON
    (a crash mid-write, a stray edit) or an OS error other than "missing". Names the task id, the file and the
    exception TYPE only: a JSONDecodeError's message quotes the content, which may be a path or a prompt (#94).
    A TaskError, so status() of that one task answers with a clear message; prune() and list_recent() skip the
    record instead of failing every later start_task, and --watch treats it as a local read error, not the host's
    answer."""

    def __init__(self, task_id: str, file: str, exc: BaseException):
        self.task_id, self.file, self.kind = task_id, file, type(exc).__name__
        super().__init__(f"task {task_id}: {file} is unreadable ({self.kind}); the record is left in place")


def _note_unreadable(exc: "RecordError") -> str:
    """One lifecycle-log line per unreadable record seen (id, file, type: never content); returns the errors entry."""
    log_event("record_unreadable", task_id=exc.task_id, file=exc.file, error=exc.kind)
    return str(exc)


def login_model(name) -> str:
    """The model a chrome (login-mode) child runs: `cortados` -> LOGIN_DEFAULT_MODEL (S1 cannot route a login session);
    a Claude model or sub/<claude model> -> that model id; anything else is refused (the login only runs Claude)."""
    if name == "cortados":
        return LOGIN_DEFAULT_MODEL
    model = pin_model(name)
    model = model.split("/", 1)[1] if model.startswith("sub/") else model
    if not model.startswith("claude-"):
        raise TaskError(f"chrome tasks run on the user's claude.ai login, which can only run Claude models; {quoted(name)} "
                        f"({model}) is not one. Use cortados (= {LOGIN_DEFAULT_MODEL}) or a claude-* model.")
    return model


def check_login_settings(cwd=None) -> None:
    """Fail closed: refuse a chrome child if a settings file it would load sets an API key/token/base URL in env or an
    apiKeyHelper; each would disable Claude in Chrome or send the session away from the login. Managed policy files
    outrank every file checked here, so they are checked too (env keys via session.check_managed, plus apiKeyHelper).
    cwd None: the project files are not checked yet (the workspace does not exist until the runner prepares it; the
    runner calls this again with the real cwd before it spawns)."""
    try:
        session.check_managed(LOGIN_BAD_SETTINGS_ENV, MANAGED_DIRS)
        managed = [str(f) for f in session.managed_settings_files(MANAGED_DIRS)]
    except session.SessionError as exc:
        raise TaskError(f"chrome task refused: {exc}") from None
    project = [os.path.join(cwd, ".claude", "settings.json"), os.path.join(cwd, ".claude", "settings.local.json")] if cwd else []
    for path in managed + [os.path.expanduser(USER_CLAUDE_SETTINGS)] + project:
        try:
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, ValueError) as exc:
            raise TaskError(f"chrome task refused: cannot read {path} to check it ({type(exc).__name__})") from None
        if not isinstance(cfg, dict):
            continue
        env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
        bad = [k for k in LOGIN_BAD_SETTINGS_ENV if k in env] + (["apiKeyHelper"] if "apiKeyHelper" in cfg else [])
        if bad:
            raise TaskError(f"chrome task refused: {path} sets {', '.join(bad)}, which would disable Claude in Chrome "
                            "or send the session away from the claude.ai login; remove it or run without chrome")


def login_env(environ) -> dict:
    """The chrome child's env: only LOGIN_ENV_ALLOW / LOGIN_ENV_ALLOW_PREFIXES, never LOGIN_FORBIDDEN_* (see above)."""
    return {k: v for k, v in environ.items()
            if (k in LOGIN_ENV_ALLOW or k.startswith(LOGIN_ENV_ALLOW_PREFIXES))
            and k not in LOGIN_FORBIDDEN_ENV and not k.startswith(LOGIN_FORBIDDEN_PREFIXES)
            and not (k in LOGIN_PROXY_ENV and _has_userinfo(v))}


def _has_userinfo(url) -> bool:
    """A proxy URL that embeds a credential (user[:pass]@host). Unparseable counts as yes: fail closed."""
    u = str(url)
    try:
        return "@" in urllib.parse.urlsplit(u if "://" in u else "//" + u).netloc
    except ValueError:
        return True


def tasks_dir() -> str:
    return os.path.normpath(os.path.abspath(os.path.expanduser(os.environ.get("CORTADOS_TASKS_DIR") or TASKS_DIR)))


def _private_root() -> str:
    d = tasks_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    try:
        session.verify_private_dir(d, os.path.expanduser("~"))
    except session.SessionError as exc:
        raise TaskError(str(exc)) from None
    return d


def task_path(task_id) -> str:
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise TaskError(f"invalid task_id {quoted(task_id)}: expected the id start_task returned (t<14 digits>-<8 hex>)")
    p = os.path.join(_private_root(), task_id)
    if not os.path.isdir(p):
        raise TaskError(f"no such task {task_id}")
    return p


class RecordTooLarge(ValueError):
    """A record over its read cap (_read_json's max_bytes): not parsed. Its type name is what a RecordError names."""


def _read_json(path: str, max_bytes: int | None = None):
    """A task-dir record: None when the file does not exist, RecordError (a TaskError) when it exists but cannot be
    read or parsed, or is over `max_bytes` (RecordTooLarge; None reads it whole). Never a raw JSONDecodeError: its
    text quotes the file."""
    try:
        with open(path, encoding="utf-8") as f:
            if max_bytes is None:
                return json.load(f)
            data = f.read(max_bytes + 1)
        if len(data) > max_bytes:               # characters, not bytes: a bound all the same (at most 4x)
            raise RecordTooLarge()
        return json.loads(data)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise RecordError(os.path.basename(os.path.dirname(path)), os.path.basename(path), exc) from None


def _write_json(path: str, obj, durable: bool = False) -> None:
    # `durable`: on disk (file and directory entry synced) before this returns.
    # Unique temp file per write (concurrent writers never share one), then an atomic rename: no reader sees half a file.
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2, sort_keys=True)
            if durable:
                f.flush()
                os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    if durable:
        dfd = os.open(os.path.dirname(path), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


class Redactor(redact.Redactor):
    """Removes provider credentials from model-visible output (the shared cortados_router.redact implementation).
    Every token must be at least MIN_TOKEN_LEN long (a shorter one is refused, not silently left in). Redact strings
    BEFORE serializing or truncating."""

    def __init__(self, tokens=()):
        toks = {t for t in tokens if t}
        if any(len(t) < MIN_TOKEN_LEN for t in toks):
            raise TaskError(f"a configured provider token is shorter than {MIN_TOKEN_LEN} characters; it is not a "
                            "provider token and could not be redacted safely (check CORTADOS_PROVIDER_TOKEN and the "
                            "token file)")
        super().__init__(toks)


def pin_model(name) -> str:
    """The ONE validation for a model name a tool accepts (start_task's orchestrator, route_task's model): 'cortados'
    (S1 routes) or a pinnable model or alias (fable, opus, sonnet, claude-*, gpt-*, ...). Returns the provider model id:
    'cortados' or 'sub/<id>' (session.resolve_model, which uses the provider's own alias table)."""
    if not isinstance(name, str):
        raise TaskError(f"invalid model {quoted(name)}: use 'cortados' or a pinnable model name (e.g. fable, opus, gpt-6.1-sol)")
    # A friendly name's spaces become dashes (`GPT 6.1` -> `gpt-6.1`): the provider's resolver (routing.resolve_pin)
    # reads the two alike, and the id then stays one argv token for the child's --model.
    name = re.sub(r"\s+", "-", name.strip()).lower()
    if not ORCHESTRATOR_RE.fullmatch(name):
        raise TaskError(f"invalid model {quoted(name)}: use 'cortados' or a pinnable model name (e.g. fable, opus, gpt-6.1-sol, "
                        "'GPT 6.1', 'ollama 27b q3km')")
    try:
        return session.resolve_model(name)
    except session.SessionError as exc:
        raise TaskError(str(exc)) from None


def model_ids(value, what: str = "exclude_models") -> list:
    """start_task's exclude_models (#95): a list of model ids (session.AVOID_MODEL_RE, the provider's header grammar),
    stripped and de-duplicated in order; None or [] for none. Anything else is refused, never ignored."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(m, str) for m in value):
        raise TaskError(f"{what} must be a list of model ids (e.g. [\"claude-opus-5-5\"])")
    ids = list(dict.fromkeys(m.strip() for m in value if m.strip()))
    for m in ids:
        if not session.AVOID_MODEL_RE.fullmatch(m):
            raise TaskError(f"{what}: {quoted(m)} is not a model id (letters, digits, . _ / [ ] : -, up to 128)")
    return ids


def _model_words(name: str) -> set:
    """A model name's identity words for the pin check: routing.normalize_model (aliases, sub/, [1m]) then name_tokens
    (release date dropped, version digits merged)."""
    return set(_routing.name_tokens(_routing.normalize_model(name) or ""))


def pinned_avoided(orchestrator, avoid: list) -> "str | None":
    """The avoided model (#95) a pinned orchestrator names, or None ('cortados', or a pin naming another model). A pin
    matches when its words are all words of an avoided id (`opus`, `claude-opus-5-5[1m]` and a friendly `GPT 6.1` for
    gpt-6.1-sol all match), so a friendly pin cannot slip past; the provider refuses such a pin too, on the child's
    first request (routing.choose)."""
    model = pin_model(orchestrator)
    if not avoid or not model.startswith("sub/"):
        return None
    words = _model_words(model)
    for m in avoid:
        if words and words <= _model_words(m):
            return m
    return None


def _run_builders(rec) -> "list | None":
    """The builder models of a provider run record (fetch_run): builder_models (the entries that had tools), else every
    model it routed to when none had tools (conservative: soft avoidance costs little); None without a usable list."""
    if not isinstance(rec, dict) or rec.get("error"):
        return None
    for key in ("builder_models", "models"):
        got = [m for m in (rec.get(key) or []) if isinstance(m, str) and m]
        if got:
            return got
    return [] if isinstance(rec.get("builder_models"), list) else None


def review_builders(review_of, provider_url: str = "") -> tuple:
    """(builder model ids, note or None) of task `review_of` on THIS host (#95). Read from its result.json (the runner
    records the provider's builder_models there when the run ends), else asked of the provider (GET
    /v1/cortados/runs/<id>: a running task, or one that ended before this field existed). A login-mode task is its
    login model. Refused, never guessed: an unknown id, a task that ran on another host (a stub here), or a record
    that cannot be read; the caller can pass exclude_models instead."""
    if not (isinstance(review_of, str) and TASK_ID_RE.fullmatch(review_of)):
        raise TaskError("review_of must be a task id (t<14 digits>-<8 hex>)")
    here = exec_hosts.short_hostname()
    d = os.path.join(tasks_dir(), review_of)
    if os.path.exists(os.path.join(d, REMOTE_STUB)):
        rec = _read_json(os.path.join(d, REMOTE_STUB)) or {}
        raise TaskError(f"review_of: task {review_of} ran on execution host {rec.get('host') or '?'}, not here "
                        f"({here}); start the review there (host: {rec.get('host') or '?'}), or pass exclude_models "
                        "(task_status's router_run.builder_models)")
    try:
        meta = _read_json(os.path.join(d, "meta.json"))
    except RecordError:
        meta = None
    if not isinstance(meta, dict):
        raise TaskError(f"review_of: no task {review_of} on {here} (unknown, or its record was cleaned up); pass "
                        "exclude_models instead")
    if meta.get("lane"):                        # login mode: not routed, its model is the login model
        return ([meta["model"]] if isinstance(meta.get("model"), str) and meta["model"] else []), None
    try:
        res = _read_json(os.path.join(d, "result.json"))
    except RecordError:
        res = None
    if isinstance(res, dict) and isinstance(res.get("builder_models"), list):
        return [m for m in res["builder_models"] if isinstance(m, str) and m], None
    url = provider_url
    if not url:
        try:
            url = session.resolve_provider_url()
        except session.ProviderURLError:
            url = ""
    rec = None
    for token in _host_tokens() or [""]:
        rec = fetch_run(url, token, review_of)
        if not str(rec.get("error") or "").startswith("provider returned HTTP 401"):
            break
    got = _run_builders(rec)
    if got is None:
        raise TaskError(f"review_of: the builder models of task {review_of} could not be read "
                        f"({(rec or {}).get('error') or 'no run record'}); pass exclude_models instead")
    note = None if isinstance(res, dict) else f"task {review_of} is still running: its builder models so far"
    return got, note


def avoid_list(exclude_models: list, builders: list) -> list:
    """The models a review child stays off (#95): exclude_models then review_of's builders, de-duplicated, at most
    session.AVOID_MODEL_MAX (the provider refuses a longer header)."""
    ids = list(dict.fromkeys(list(exclude_models) + [m for m in builders if session.AVOID_MODEL_RE.fullmatch(m)]))
    if len(ids) > session.AVOID_MODEL_MAX:
        raise TaskError(f"exclude_models and review_of name {len(ids)} models; at most {session.AVOID_MODEL_MAX}")
    return ids


def claude_bin(host_claude=None) -> str:
    """The claude executable: CORTADOS_CHILD_CLAUDE_BIN, else the local host entry's `claude` (`host_claude`), else
    `claude` on PATH. The desktop app starts MCP servers with a thin PATH, so a missing binary is reported (with the
    variable to set) instead of failing inside the runner."""
    name = os.environ.get("CORTADOS_CHILD_CLAUDE_BIN") or host_claude or "claude"
    found = shutil.which(name)
    if not found:
        raise TaskError(f"claude executable {name!r} not found on PATH; set CORTADOS_CHILD_CLAUDE_BIN to its absolute path")
    return found


def auto_mode_supported(model: str) -> bool:
    """Whether Claude Code (2.1.316) keeps a session on `model` (a launcher model: cortados or sub/<id>) in auto mode;
    see AUTO_MODE_EXCEPTIONS for the verified rule."""
    name = model.split("/", 1)[1] if model.startswith("sub/") else model
    name = name.strip().lower()
    return "haiku" not in name or any(name == e or name.startswith(e + "-") for e in AUTO_MODE_EXCEPTIONS)


def resolve_permission_mode(permission_mode, orchestrator, tools=None):
    """(mode, note) for the child. Unset means auto where the child's model supports it; on a model without auto mode it
    is NO_AUTO_FALLBACK when `tools` (the validated allowed_tools) pre-approve something, and the note says why
    (returned by start_task and kept in meta), else refused (no_auto_refusal). An explicit `auto` on a model without
    auto mode is refused: the child would silently run in `default` and be denied every action that needs approval."""
    model = pin_model(orchestrator)
    if permission_mode is None:
        if auto_mode_supported(model):
            return DEFAULT_PERMISSION_MODE, None
        if not tools:
            # Refused, not defaulted: NO_AUTO_FALLBACK with nothing pre-approved can only edit files (see no_auto_refusal).
            raise TaskError(no_auto_refusal(model))
        # With allowed_tools the fallback works as #140 allows an explicit acceptEdits + allowed_tools: say so in the note.
        return NO_AUTO_FALLBACK, (f"{model} has no auto mode in Claude Code, so this task runs in {NO_AUTO_FALLBACK}: "
                                  "file edits in cwd and the allowed_tools go through; other actions that need approval "
                                  "are denied. Pick a model with auto mode (e.g. claude-haiku-5-5) for more.")
    if permission_mode == "auto" and not auto_mode_supported(model):
        raise TaskError(f"permission_mode 'auto' is not available for {model}: Claude Code drops a session on this model "
                        "out of auto mode, and an unattended child would then be denied every action that needs "
                        f"approval. Use {NO_AUTO_FALLBACK} (edits in cwd) or dontAsk with allowed_tools, or a model with "
                        "auto mode (any non-haiku model, or claude-haiku-5-5).")
    return permission_mode, None


def _validate(task, cwd, orchestrator, permission_mode, allowed_tools):
    """Everything about a request that needs no filesystem (so the requesting machine can refuse before forwarding).
    cwd: None, or an absolute path; whether it exists is checked on the execution host (_check_cwd_here)."""
    if not isinstance(task, str) or not task.strip():
        raise TaskError("start_task requires a non-empty 'task'")
    if len(task) > MAX_TASK_CHARS:
        raise TaskError(f"task is {len(task)} characters; the limit is {MAX_TASK_CHARS} (put large inputs in files under cwd)")
    if cwd is not None and (not isinstance(cwd, str) or not os.path.isabs(cwd)):
        raise TaskError("cwd, when given, must be an absolute directory path on the execution host")
    pin_model(orchestrator)
    if permission_mode is not None and permission_mode not in PERMISSION_MODES:   # None: resolve_permission_mode picks
        raise TaskError(f"permission_mode {quoted(permission_mode)} is not allowed; choose one of {', '.join(PERMISSION_MODES)} "
                        "(bypassPermissions is deliberately unavailable for unattended children)")
    tools = []
    if allowed_tools is not None:
        if not isinstance(allowed_tools, list) or len(allowed_tools) > MAX_ALLOWED_TOOLS:
            raise TaskError(f"allowed_tools must be a list of at most {MAX_ALLOWED_TOOLS} tool patterns")
        for t in allowed_tools:
            if (not isinstance(t, str) or not t.strip() or len(t) > MAX_TOOL_PATTERN or "," in t
                    or not t.isprintable()):
                raise TaskError(f"invalid allowed_tools entry {quoted(t)}: a printable pattern such as 'Bash(git diff:*)', "
                                f"no commas, at most {MAX_TOOL_PATTERN} characters")
            tools.append(t.strip())
    refusal = mode_refusal(permission_mode, tools)
    if refusal:
        raise TaskError(refusal)
    return tools


def _new_id() -> str:
    return "t" + time.strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(4)


def _check_cwd_here(cwd: str, host: "exec_hosts.Host") -> None:
    """cwd must exist on THIS host (the execution host). The message names the host so a path that exists only on the
    requesting machine is understood as such (start() adds that it exists there when it does)."""
    if not os.path.isdir(cwd):
        raise TaskError(f"cwd {quoted(cwd)} does not exist on execution host {host.describe()}; name a `repo` (and `branch`) "
                        f"for a workspace under {host.root or '<root>'}/active/<task_id>, or a cwd that exists there")


def _workspace_request(task_id, cwd, repo, branch, host: "exec_hosts.Host"):
    """The workspace spec for a task (None when cwd is given: an existing folder on the host is not ours to move)."""
    if cwd is not None and (repo is not None or branch is not None):
        raise TaskError("pass either cwd (an existing directory on the execution host) or repo [+ branch]; not both")
    if cwd is not None:
        return None
    try:
        spec = workspaces.workspace_spec(task_id, repo, branch)
    except workspaces.WorkspaceError as exc:
        raise TaskError(str(exc)) from None
    if not host.root:
        raise TaskError(f"execution host {host.describe()} has no workspace `root` configured; pass cwd, or add root "
                        f"to its entry in {exec_hosts.config_path()}")
    return spec


def connectors_config() -> str:
    return os.path.abspath(os.path.expanduser(os.environ.get("CORTADOS_CONNECTORS_MCP_CONFIG") or CONNECTORS_CONFIG))


def _prune_export(d: str, meta: dict, res, red, budget: dict) -> str | None:
    """Before a finished task dir is deleted: its run export (#91) must have succeeded. If it has not, try once more
    (a recovered task's logs are released first when this process's credentials cover the launch ones, else the
    record is written with the logs withheld). All of one prune's retries share `budget`: at most
    PRUNE_EXPORT_RETRIES of them within PRUNE_EXPORT_BUDGET_S seconds (the export lock is polled only for what is
    left), so a stuck export lock cannot hold start_task. Returns None when the dir may go, else why it stays."""
    if isinstance(res, dict) and (res.get("export") or {}).get("ok"):
        return None
    if budget["left"] <= 0:
        return f"export not retried in this prune (at most {PRUNE_EXPORT_RETRIES} per call)"
    if budget["until"] - time.monotonic() <= 0:
        return f"export not retried in this prune (its {PRUNE_EXPORT_BUDGET_S:g} s budget for export retries is used up)"
    budget["left"] -= 1
    try:
        cur = _current_redactor(red)
    except TaskError as exc:
        return f"export not retried ({exc})"
    if isinstance(res, dict) and res.get("logs_unredacted"):
        try:
            _release_recovered_logs(d, meta, res, cur)   # on failure the record goes out with the logs withheld
        except OSError:
            pass
    ex = _export_locked(d, meta, cur, EXPORT_LATE_ROUTER_RUN, res, lock_wait_s=budget["until"] - time.monotonic())
    if ex is None:
        return "export not retried (the task's runner still holds its lock)"
    return None if ex.get("ok") else f"export failed ({ex.get('error')})"


def prune(root: str, now: float | None = None, errors: list | None = None, red=None) -> list:
    """Remove task dirs whose task started more than PRUNE_AGE_S ago and is not running. Returns the removed ids. Each
    dir is handled on its own: one that cannot be read or removed is recorded in `errors` and skipped, so it never
    blocks every later start_task (#94). An unreadable record (RecordError) is never deleted automatically, whatever
    its age or lock: a corrupt meta.json means the child's pid cannot be read, so the dir may still belong to a live
    child whose runner died (a free runner.lock and an old dir mtime prove nothing; appending to logs does not touch
    the dir's mtime), and removing it would take away the records _recover() / cancel need to stop that child. It
    stays, reported in `errors` and logged by id, file and type (never content), until a person removes it.
    A finished task whose run export (#91) has not succeeded is not deleted either: the export is retried once per
    prune (_prune_export, at most PRUNE_EXPORT_RETRIES tasks within PRUNE_EXPORT_BUDGET_S per call); while it fails
    the dir stays, reported in `errors` and logged as `task_kept_unexported`."""
    cutoff = (time.time() if now is None else now) - PRUNE_AGE_S
    removed = []
    budget = {"left": PRUNE_EXPORT_RETRIES, "until": time.monotonic() + PRUNE_EXPORT_BUDGET_S}
    for name in os.listdir(root):
        d = os.path.join(root, name)
        try:
            if not TASK_ID_RE.fullmatch(name) or os.path.islink(d) or not os.path.isdir(d):
                continue
            try:
                state, meta, res = _state(d)
            except RecordError as exc:
                if errors is not None:
                    errors.append(_note_unreadable(exc))
                else:
                    _note_unreadable(exc)
                continue                        # kept: see the docstring
            started = meta.get("started_at") if state != "remote" else meta.get("created_at")
            if not isinstance(started, (int, float)):
                started = os.path.getmtime(d)
            # A remote stub is only a pointer (the host prunes the task itself): dropped by age alone, except an
            # unconfirmed start (review r3, P1): it is the only record of a task that may run there, kept until its
            # host answers for the id (status / cancel / the daily reconcile_unconfirmed).
            if state == "remote" and (meta.get(START_UNCONFIRMED) or _cancel_pending(d)):
                continue                        # likewise a stub whose cancel the host has not acknowledged
            if state != "running" and started < cutoff:
                why = _prune_export(d, meta, res, red, budget) if state != "remote" else None
                if why:
                    log_event("task_kept_unexported", task_id=name, reason=why)
                    if errors is not None:
                        errors.append(f"{name}: not pruned: {why}")
                    continue
                if meta.get("launch") == "launchd":
                    _launchd_bootout(d)         # idempotent; a corrupt launchd.json already raised from _state() above
                shutil.rmtree(d)
                removed.append(name)
            elif state == "remote":             # a kept stub from before the index: indexed now (idempotent)
                _index_stub(root, name, clean_origin_meta(meta.get("origin")))
        except OSError as exc:
            if errors is not None:
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
    _prune_origin_index(root, errors)
    return removed


def _prune_origin_index(root: str, errors: list | None = None) -> None:
    """Drop origin-index and machine-index entries whose task dir is gone (pruned above, or removed by hand), then
    empty origin dirs. O(index entries); runs with prune(), never on a view."""
    for index in (ORIGIN_INDEX, MACHINE_INDEX):
        _prune_index(root, index, errors)


def _prune_index(root: str, index: str, errors: list | None = None) -> None:
    idx = os.path.join(root, index)
    try:
        origins = os.listdir(idx)
    except FileNotFoundError:
        return
    except OSError as exc:
        if errors is not None:
            errors.append(f"{index}: {type(exc).__name__}")
        return
    for origin in origins:
        od = os.path.join(idx, origin)
        try:
            if os.path.islink(od) or not os.path.isdir(od):
                continue
            for tid in os.listdir(od):
                if not (TASK_ID_RE.fullmatch(tid) and os.path.isdir(os.path.join(root, tid))):
                    os.unlink(os.path.join(od, tid))
            if not os.listdir(od):
                os.rmdir(od)
        except OSError as exc:
            if errors is not None:
                errors.append(f"{index}/{origin}: {type(exc).__name__}")


def _remove_settings(d: str) -> list:
    """Delete the launcher's token-bearing settings file(s) in a task dir; returns the names removed."""
    gone = []
    for name in os.listdir(d):
        if name.startswith("session-") and name.endswith(".json"):
            try:
                os.unlink(os.path.join(d, name))
                gone.append(name)
            except FileNotFoundError:
                pass
    return gone


def log_event(event: str, **fields):
    """Append one JSON line to $CORTADOS_HOME/child-tasks.jsonl. Only ids, settings, status and timings: never the prompt
    or a secret. Returns None, or the error text (the caller records it; a log failure must not kill a task)."""
    # floored, not rounded (#154): a rounded ts can be up to 0.5 ms in the future, and a reader dropping future events
    # (office._child_timestamp) then missed a record written just before it looked
    rec = {"ts": math.floor(time.time() * 1000) / 1000, "event": event, **fields}
    try:
        d = paths.state_dir()
        d.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(d / EVENT_LOG), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")   # one short write per line: O_APPEND keeps lines whole
    except OSError as exc:
        return f"could not append to the child-task event log: {type(exc).__name__}: {exc}"
    return None


def fetch_run(provider_url: str, token: str, run_id: str, timeout_s: float = RUN_FETCH_TIMEOUT_S) -> dict:
    """The provider's record of this run (GET /v1/cortados/runs/<id>): models and lanes it routed to. Failures come back
    as {"error": ...}, never raised; the token never appears in the text."""
    scrub = (lambda s: s.replace(token, "***")) if token else (lambda s: s)
    if not (provider_url and token):
        return {"error": "provider URL or token not configured"}
    req = urllib.request.Request(provider_url.rstrip("/") + "/v1/cortados/runs/" + run_id, method="GET",
                                 headers={"x-api-key": token})
    try:
        with _urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return {"error": f"provider returned HTTP {exc.code}" + (" (no routed request recorded under this run id)"
                                                                 if exc.code == 404 else "")}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"error": scrub(f"could not reach the provider ({type(exc).__name__}: {exc})")[:300]}
    if not isinstance(data, dict):
        return {"error": f"unexpected run record ({type(data).__name__})"}
    return {k: data[k] for k in ("model", "label", "provider", "models", "builder_models", "refusals") if k in data}


def _max_s(delegate: bool = False) -> int:
    """The run-time cap of a new task: SUB_ORCHESTRATOR_MAX_S_DEFAULT (override SUB_MAX_S_ENV) for a sub-orchestrator,
    else CHILD_MAX_S_DEFAULT (override MAX_S_ENV). A bad override is refused, never replaced by the default."""
    var, default = (SUB_MAX_S_ENV, SUB_ORCHESTRATOR_MAX_S_DEFAULT) if delegate else (MAX_S_ENV, CHILD_MAX_S_DEFAULT)
    raw = os.environ.get(var)
    if raw is None or raw.strip() == "":
        return default
    try:
        v = int(raw)
    except ValueError:
        raise TaskError(f"{var}={raw!r} is not a whole number of seconds") from None
    if v <= 0:
        raise TaskError(f"{var}={raw!r} must be positive")
    return v


ROUTE_SERVER = "cortados-route"     # the router's own MCP server (subagent_mcp.py)


def route_server_entry(provider_url: str, token_file=None) -> dict:
    """cortados-route as a connector child's strict MCP config carries it: the absolute path of subagent_mcp.py and the
    interpreter on THIS host (the execution host: _prepare runs there), with the env the README's registration gives it
    (CORTADOS_PROVIDER_URL, CORTADOS_CHILD_CLAUDE_BIN when set) plus the token FILE when one was given (never a token)
    and NESTED_ENV. Whether its start_task / route_task may run is decided by the caller's task record
    (caller_identity: the runner above the server), not by this env: refused in a plain child or a worker, allowed in a
    sub-orchestrator (docs/NESTED-TASKS.md)."""
    env = {NESTED_ENV: "1"}
    if provider_url:
        env["CORTADOS_PROVIDER_URL"] = provider_url
    if token_file:
        env["CORTADOS_PROVIDER_TOKEN_FILE"] = os.path.abspath(os.path.expanduser(token_file))
    if os.environ.get("CORTADOS_CHILD_CLAUDE_BIN"):
        env["CORTADOS_CHILD_CLAUDE_BIN"] = os.environ["CORTADOS_CHILD_CLAUDE_BIN"]
    py = sys.executable if sys.executable and os.path.isabs(sys.executable) else "python3"
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "subagent_mcp.py")
    return {"type": "stdio", "command": py, "args": [script], "env": env}


MAX_CONNECTORS = 32                 # a selection longer than this is not a selection
# Round 2 of #117 asked each connectors.mcp.json entry for a "cortadosTools" count. Round 3 dropped it: a count bounds
# nothing (descriptions vary without limit) and the host's own MCP servers were outside it. The provider now enforces
# the real serialized size of every request's tools (provider/server.py TOOL_SCHEMA_BUDGET_BYTES). An entry that still
# carries the key is accepted; the key is removed from the child's --mcp-config, where it means nothing to Claude Code.
LEGACY_COUNT_KEY = "cortadosTools"


def select_connectors(names) -> dict | None:
    """The connector servers a child gets: None for none (the default), else {name: server config} for exactly the
    named servers in the connectors MCP config (without a LEGACY_COUNT_KEY). Why opt-in: every connected server's
    tool schemas go up front in every request (children run with tool search off, #117), and the full set measured
    ~1.1 MB (~290k tokens, 495 MCP tools) on 2026-11-02, over a 200k model's input ceiling: the provider refused every
    such child with 413 before it ran. The size of a selection is not checked here (its tools cannot be listed at
    launch); the provider's tool-schema budget refuses an oversized one on the child's first request, naming the
    largest namespaces."""
    if names is None or names == []:
        return None
    if not isinstance(names, list) or len(names) > MAX_CONNECTORS or not all(isinstance(n, str) and n for n in names):
        raise TaskError(f"connectors must be a list of at most {MAX_CONNECTORS} server names from "
                        f"{connectors_config()}")
    path = connectors_config()
    try:
        with open(path, encoding="utf-8") as f:
            servers = (json.load(f) or {}).get("mcpServers") or {}
    except FileNotFoundError:
        raise TaskError(f"connectors were requested but {path} does not exist") from None
    except (OSError, ValueError, AttributeError) as exc:
        raise TaskError(f"cannot read the connectors MCP config {path}: {type(exc).__name__}") from None
    unknown = [n for n in names if n not in servers]
    if unknown:
        # Client names quoted and capped (#117 round 5); the MCP sink (subagent_mcp._err) escapes the whole text again.
        raise TaskError(f"unknown connector(s) {', '.join(quoted(n) for n in unknown[:MAX_CONNECTORS])}; available: "
                        f"{', '.join(sorted(servers)) or 'none'}")
    chosen = list(dict.fromkeys(names))
    return {n: ({k: v for k, v in servers[n].items() if k != LEGACY_COUNT_KEY} if isinstance(servers[n], dict)
                else servers[n]) for n in chosen}


def office_tags(cwd, title=None, session_tag=None) -> dict:
    """The Office fields of a task: title and session (validated, TaskError when bad), project and device (derived,
    omitted when they do not fit). Empty when neither title nor tag is given and nothing could be derived."""
    out = {}
    if title is not None:
        if not isinstance(title, str) or not TITLE_RE.fullmatch(title.strip()):
            raise TaskError("title must be 1-80 printable ASCII characters")
        out["title"] = title.strip()
    if session_tag is not None:
        if not isinstance(session_tag, str) or not SESSION_TAG_RE.fullmatch(session_tag):
            raise TaskError("session must be 16-64 lowercase hex characters (an opaque session tag)")
        out["session"] = session_tag
    project = os.path.basename(os.path.normpath(str(cwd))) if cwd else ""
    if _OFFICE_NAME_RE.fullmatch(project):
        out["project"] = project
    device = socket.gethostname().split(".")[0]
    if _DEVICE_RE.fullmatch(device):
        out["device"] = device
    return out


# The one place the bot gateway's name is written: its client (bot_gateway.CLIENT), its tasks' origin
# (subagent_mcp.task_origin), the live view's ?session= rule and the server's 400 message all derive from it.
BOT_ORIGIN = "grokbot"
ORIGIN_NAMED = (BOT_ORIGIN,)    # origins that are not a session
ORIGIN_SESSION_RE = re.compile("|".join([SESSION_TAG_RE.pattern] + [re.escape(n) for n in ORIGIN_NAMED]))
ORIGIN_KEYS = ("origin_session", "origin_project", "origin_device", "origin_machine")
# origin_machine (pulse review round 1): an opaque keyed hash of the starting machine's Office salt
# (subagent_mcp.machine_tag), recorded on EVERY task a cortados-route server with the salt starts, tagged or not. It is
# the capability that opens a machine's untagged tasks in the session view (GET /v1/cortados/live/session
# ?machine=<tag>): only a process that can read that machine's 0600 salt file can compute it. Never published by any
# view or tool result; hostnames (origin_device) stay display-only.
MACHINE_TAG_RE = SESSION_TAG_RE
OFFICE_NAME_MAX = 64            # cortados-routed-subagents' OFFICE_NAME_MAX


def office_name(s, device=False):
    """A project or device name normalised as cortados-routed-subagents' officeName does it (every run of characters
    outside [A-Za-z0-9._ -] becomes "-", device without spaces; trimmed; cut to 64), or None without a letter or digit.
    The one Python copy: subagent_mcp.origin_identity uses it, and tests/test_child_tasks.OFFICE_NAME_VECTORS pins it
    against the mod (hooks/office-vectors.fixture.ts)."""
    t = re.sub(r"[^A-Za-z0-9._-]+" if device else r"[^A-Za-z0-9._ -]+", "-", str(s or "")).strip()[:OFFICE_NAME_MAX]
    return t if re.search(r"[A-Za-z0-9]", t) else None


def clean_origin(origin) -> dict:
    """The main session that started a task, as {origin_session, origin_project, origin_device}: the session's opaque
    Office tag (16-64 lowercase hex) or a named origin (ORIGIN_NAMED), its folder name and device. Metadata only; a
    value that does not fit is None, never repaired or guessed, and never fails the start (subagent_mcp.task_origin)."""
    o = origin if isinstance(origin, dict) else {}
    sess, proj, dev = o.get("session"), o.get("project"), o.get("device")
    ok = lambda v, rule: v if isinstance(v, str) and rule.fullmatch(v) else None
    return {"origin_session": ok(sess, ORIGIN_SESSION_RE),
            "origin_project": ok(proj, _OFFICE_NAME_RE), "origin_device": ok(dev, _DEVICE_RE),
            "origin_machine": ok(o.get("machine"), MACHINE_TAG_RE)}


ORIGIN_HEADER = "x-cortados-origin"    # provider/office.ORIGIN_HEADER: the run's orchestrator, as the provider records it
_OFFICE_HEADER_OF = {"session": "x-cortados-session", "project": "x-cortados-project", "device": "x-cortados-device",
                     "title": "x-cortados-task-title"}


def _hosts() -> "exec_hosts.Hosts":
    try:
        return exec_hosts.load()
    except exec_hosts.HostError as exc:
        raise TaskError(str(exc)) from None


def _resolve_host(name):
    """The execution host named `name` (None: CORTADOS_EXEC_HOST or the file's default). An unknown name is a
    TaskError carrying the configured names: a bare HostError would escape start() and reach the caller as an
    'internal error (HostError)' with the reason dropped."""
    hosts = _hosts()
    try:
        return hosts.resolve(name)
    except exec_hosts.HostError as exc:
        raise TaskError(str(exc)) from None


def _remote(host_name: str, op: str, args: dict, timeout_s=None) -> dict:
    """One operation on another execution host. Unreachable or failing hosts are TaskErrors with the host named;
    nothing ever falls back to this machine."""
    host = _resolve_host(host_name)
    try:
        out = exec_hosts.call(host, op, args, **({"timeout_s": timeout_s} if timeout_s is not None else {}))
    except exec_hosts.HostError as exc:            # includes HostUnreachable
        failure = getattr(exc, "failure", None)
        if getattr(exc, "protocol", False) or (isinstance(failure, dict) and failure.get("protocol") is True):
            _forget_capabilities(host)          # the host's checkout changed under us: handshake again next start
        if op == "start" and isinstance(failure, dict) and failure.get("refused") is True:
            # the host's own start handler refused, before launching anything (start_refusal): settled at once
            raise RemoteRefused(str(exc)) from None
        if op == "start" and isinstance(failure, dict):
            # The host hit an unexpected exception inside its start(): the same guidance as here, naming the host.
            # Its type is shown to the caller: a bounded identifier only, never free text from the reply.
            exc_type = failure.get("type")
            if not (isinstance(exc_type, str) and EXC_TYPE_RE.fullmatch(exc_type)):
                exc_type = REMOTE_ERROR_TYPE
            raise StartFailed(exc_type, f"execution host {host.describe()}",
                              failure.get("launched"), failure.get("task_id")) from None
        tid = args.get("task_id")
        if op != "start" and isinstance(tid, str) and isinstance(failure, dict) and failure.get("absent") is True \
                and failure.get("task_id") == tid:      # the host's structured answer only, never its text
            raise NoSuchRemoteTask(f"execution host {host.describe()} has no task {tid}") from None
        raise TaskError(str(exc), ambiguous=getattr(exc, "ambiguous", False)) from None
    if not isinstance(out, (dict, list)):
        raise TaskError(f"execution host {host.describe()} answered {op} with {type(out).__name__}, not a record")
    return out


class NoSuchRemoteTask(TaskError):
    """The execution host itself answered (a structured reply, never ssh's exit status, stderr or the error text) that
    it has no task under this id: a confirmed task that is gone there (pruned)."""


class RemoteRefused(TaskError):
    """The execution host's own start handler refused the start before launching anything (a parsed reply carrying
    `failure.refused`, never an ssh failure): the requester settles its intent as start_failed at once."""


def _capability_key(host) -> dict:
    return {"ssh": host.ssh, "router": host.router}


def _invalid_prefix(host) -> str:
    """The name prefix of `host`'s CAPABILITY_INVALID markers: keyed by a hash of the host's name (a name is
    configuration, not a safe file name)."""
    key = hashlib.sha256(str(host.name).encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return f"{CAPABILITY_INVALID}.{key}."


def _invalid_markers(root: str, host):
    """The names of `host`'s invalidation markers in `root` (a frozenset; empty: not invalidated), or None when the
    directory cannot be read (fail closed: callers treat None as invalidated and record nothing)."""
    prefix = _invalid_prefix(host)
    try:
        with os.scandir(root) as it:
            return frozenset(e.name for e in it if e.name.startswith(prefix))
    except OSError:
        return None


def _invalidate(root: str, host) -> None:
    """Invalidate `host`'s cached capabilities: create a NEW uniquely named marker (O_EXCL, no lock, no wait: fix round
    7, review r7 P2/P3). Only a handshake whose snapshot (taken before it was sent) named this marker can remove it."""
    path = os.path.join(root, _invalid_prefix(host) + uuid.uuid4().hex)
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        return
    except OSError as exc:
        log_event("capability_invalidate_failed", host=host.name, error=type(exc).__name__)
    # No marker: try once, without waiting, to drop the cache entry itself (a busy lock is logged, never waited for).
    try:
        fd = os.open(os.path.join(root, CAPABILITY_LOCK), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log_event("capability_cache_failed", host=host.name, error="lock_busy", drop=True)
            return
        try:
            cache = _read_json(os.path.join(root, CAPABILITY_CACHE), REMOTE_STUB_MAX_BYTES)
            if isinstance(cache, dict) and cache.pop(host.name, None) is not None:
                _write_json(os.path.join(root, CAPABILITY_CACHE), cache)
        except (OSError, TaskError):
            pass
    finally:
        os.close(fd)


def _cached_capabilities(root: str, host, need=()) -> bool:
    """True when `host` confirmed REMOTE_CAPABILITIES less than CAPABILITY_CACHE_S ago under its current entry and no
    invalidation marker of it exists (CAPABILITY_INVALID, checked FIRST; an unreadable directory counts as invalid).
    An unreadable cache is no cache (the handshake is asked again)."""
    if _invalid_markers(root, host) != frozenset():
        return False
    try:
        rec = (_read_json(os.path.join(root, CAPABILITY_CACHE), REMOTE_STUB_MAX_BYTES) or {}).get(host.name)
    except (TaskError, AttributeError):
        return False
    if not isinstance(rec, dict) or {k: rec.get(k) for k in ("ssh", "router")} != _capability_key(host):
        return False
    at, have = rec.get("at"), rec.get("capabilities")
    return (isinstance(at, (int, float)) and 0 <= time.time() - at < CAPABILITY_CACHE_S and isinstance(have, list)
            and all(c in have for c in REMOTE_CAPABILITIES + tuple(need)))


def _update_capabilities(root: str, host, have, seen=frozenset()) -> None:
    """Record `host`'s confirmed capabilities `have` (a list). `seen` is the set of its invalidation markers snapshotted
    BEFORE the handshake was sent (_invalid_markers; None: unreadable, nothing recorded). Under CAPABILITY_LOCK (review
    r5, P3) it unlinks exactly those markers and writes the entry; a marker created after the snapshot survives, so the
    cache stays invalid until a later handshake (fix round 7, review r7 P2: no timestamps, no clock). Best effort: a
    busy lock or a failed unlink skips the write, which only costs the next start a handshake."""
    if seen is None:
        return
    path = os.path.join(root, CAPABILITY_CACHE)
    try:
        fd = os.open(os.path.join(root, CAPABILITY_LOCK), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        log_event("capability_cache_failed", host=host.name, error=type(exc).__name__, drop=False)
        return
    try:
        try:
            _flock_wait(fd, CAPABILITY_LOCK_WAIT_S)
        except TimeoutError:
            log_event("capability_cache_failed", host=host.name, error="lock_timeout", drop=False)
            return
        prefix = _invalid_prefix(host)
        for name in seen:
            if not name.startswith(prefix) or os.sep in name:
                continue
            try:
                os.unlink(os.path.join(root, name))
            except FileNotFoundError:
                pass
            except OSError as exc:
                log_event("capability_cache_failed", host=host.name, error=type(exc).__name__, drop=False)
                return
        try:
            cache = _read_json(path, REMOTE_STUB_MAX_BYTES)
            cache = cache if isinstance(cache, dict) else {}
            cache[host.name] = {**_capability_key(host), "at": time.time(), "capabilities": list(have)}
            _write_json(path, cache)
        except (OSError, TaskError):
            pass
    finally:
        os.close(fd)


def _forget_capabilities(host) -> None:
    """Invalidate `host`'s cached capabilities (a protocol error). Lock-free and never waits (review r7, P3: a
    listing's protocol error once waited up to CAPABILITY_LOCK_WAIT_S outside its deadline)."""
    try:
        root = tasks_dir()
        if os.path.isdir(root):
            _invalidate(root, host)
    except TaskError:
        pass


def _write_stub(root: str, task_id: str, host_name: str, origin: dict | None = None, parent_task_id=None,
                unconfirmed=False) -> None:
    """The local record of a task running on execution host `host_name` (status, wait and cancel go there), with the
    orchestrator that started it (clean_origin fields, metadata only) so the live view attributes it here too, and its
    parent task when it has one. `unconfirmed`: written before the start is sent (the remote-start intent); cleared by
    _confirm_stub once the host has answered for this id.
    FileExistsError (the id is taken) leaves everything as it was: the dir belongs to another task. Any other failure
    removes only the dir this call created (review r2, P2: a caller never removes a dir it did not make).
    With `unconfirmed`, returns the fd holding START_LOCK, taken BEFORE remote.json exists (so no reader ever sees an
    unconfirmed stub of an in-flight start without its lock); the caller closes it once the start has settled."""
    d = os.path.join(root, task_id)
    os.mkdir(d, 0o700)                          # FileExistsError propagates with nothing touched
    lock_fd = None
    try:
        if unconfirmed:
            lock_fd = os.open(os.path.join(d, START_LOCK), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)   # a fresh file in a dir just made: never contended
        rec = {"host": host_name, "created_at": time.time()}
        if unconfirmed:
            rec[START_UNCONFIRMED] = True
        if isinstance(parent_task_id, str) and TASK_ID_RE.fullmatch(parent_task_id):
            rec["parent_task_id"] = parent_task_id
        o = {k: v for k, v in (origin or {}).items() if v}
        if o:
            rec["origin"] = o
        _write_json(os.path.join(d, REMOTE_STUB), rec)
        _index_stub(root, task_id, o)
    except BaseException:
        if lock_fd is not None:
            os.close(lock_fd)
        shutil.rmtree(d, ignore_errors=True)    # ours: made by the mkdir above
        raise
    return lock_fd


STUB_ID_TRIES = 5                           # fresh ids tried when one is taken (4 random bytes per second: a
                                            # collision is rare; five in a row means something else is wrong)


def _new_stub(root: str, host_name: str, origin: dict, parent_task_id):
    """(task id, START_LOCK fd): the remote-start intent's stub under a fresh id (start_unconfirmed), its start lock
    held. A taken id is never touched (review r2, P2: an id collision once removed another task's record): a new id is
    drawn, STUB_ID_TRIES times, then refused."""
    for _ in range(STUB_ID_TRIES):
        tid = _new_id()
        try:
            return tid, _write_stub(root, tid, host_name, origin, parent_task_id, unconfirmed=True)
        except FileExistsError:
            continue
        except OSError as exc:
            raise TaskError(f"could not record the remote start locally ({type(exc).__name__}); not started") from None
    raise TaskError(f"could not record the remote start locally: {STUB_ID_TRIES} fresh task ids were all taken in "
                    f"{root}; not started")


def _confirm_stub(root: str, task_id: str) -> None:
    """The host answered for this id (start, status or cancel): the stub is no longer start_unconfirmed. Best effort:
    an unconfirmed flag left behind only adds a note to a status error."""
    path = os.path.join(root, task_id, REMOTE_STUB)
    try:
        rec = _read_json(path, REMOTE_STUB_MAX_BYTES)
        if isinstance(rec, dict) and rec.pop(START_UNCONFIRMED, None):
            _write_json(path, rec)
    except (OSError, TaskError):
        pass


def _fail_stub(root: str, task_id: str, reason: str) -> None:
    """The host answered that this id never started (no such task, or only its cancelled placeholder): the intent
    becomes start_failed, terminal and kept (the parent's child record stays too, for its report). Best effort as
    _confirm_stub: a flag left start_unconfirmed is only reconciled again."""
    path = os.path.join(root, task_id, REMOTE_STUB)
    try:
        rec = _read_json(path, REMOTE_STUB_MAX_BYTES)
        if isinstance(rec, dict) and not rec.get(START_FAILED):
            rec.pop(START_UNCONFIRMED, None)
            rec.update({START_FAILED: reason, "failed_at": time.time()})
            _write_json(path, rec)
            log_event(START_FAILED, task_id=task_id, host=rec.get("host"))
    except (OSError, TaskError):
        pass


NEVER_STARTED_TOMBSTONE = "cancelled before its start reached the execution host; never started there"


def _settle_stub(root: str, task_id: str, answer) -> None:
    """The host answered for this unconfirmed id with a record: its cancelled placeholder (tombstone) is start_failed,
    anything else confirms the start."""
    if not (isinstance(answer, dict) and answer.get("task_id") == task_id):
        return                                  # review r6, P3: only an answer naming this exact id settles it
    if answer.get("tombstone") is True:
        _fail_stub(root, task_id, NEVER_STARTED_TOMBSTONE)
    else:
        _confirm_stub(root, task_id)


def _failed_record(task_id: str, stub: dict) -> dict:
    """status of a start_failed stub, answered here (the host has nothing under this id to ask about)."""
    return {"task_id": task_id, "state": START_FAILED, "host": stub.get("host"), "error": stub.get(START_FAILED),
            "never_started": True}


def _start_in_flight(d: str) -> bool:
    """A requester holds this stub's START_LOCK: its start RPC has not returned yet (review r4, P2). Reconciliation
    then leaves the id alone; a crashed requester's lock is gone, and this is False."""
    return _lock_held(d, START_LOCK) is True


def _cancel_pending(d: str) -> bool:
    """A cancel of this remote stub is owed to its host: CANCEL_PENDING is there, or the `cancelled` marker is there
    without the host's acknowledgement for this exact id (CANCEL_ACKED). Review r6, P2: CANCEL_PENDING is written
    first, but a `cancelled` marker without either (a crash of an older writer, or a lost unlink) still owes the
    cancel; only a recorded acknowledgement settles it."""
    if os.path.exists(os.path.join(d, CANCEL_PENDING)):
        return True
    return os.path.exists(os.path.join(d, "cancelled")) and not _cancel_ack_recorded(d)


def _cancel_ack_recorded(d: str) -> bool:
    """The host's acknowledgement of a cancel for THIS id (the dir's own name) is recorded in CANCEL_ACKED."""
    try:
        rec = _read_json(os.path.join(d, CANCEL_ACKED), REMOTE_STUB_MAX_BYTES)
    except TaskError:
        return False
    return isinstance(rec, dict) and rec.get("task_id") == os.path.basename(os.path.normpath(d))


def _fsync_path(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mark_cancel_pending(d: str) -> None:
    """Before a remote stub's cancel is sent. CANCEL_PENDING FIRST, fsynced with its dir (review r6, P2: written
    second, a crash between the two left `cancelled` alone and the start's post-RPC check took the cancel as
    delivered), then the `cancelled` marker the in-flight start's post-RPC re-check reads. A crash between them leaves
    CANCEL_PENDING, which is always forwarded."""
    path = os.path.join(d, CANCEL_PENDING)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_path(d)
    open(os.path.join(d, "cancelled"), "w").close()


def _cancel_acked(task_id: str, out) -> bool:
    """The host's cancel answer settles the cancel for this id: it cancelled it (or is cancelling it), the task had
    already ended, or the id is its cancelled placeholder (tombstone). The answer must name this exact id (review r6,
    P3: a bare `{"cancelled": true}` once cleared the marker). A refusal (e.g. the recorded pid is not the task's
    runner) is not an acknowledgement: the cancel stays pending and is sent again."""
    return (isinstance(out, dict) and isinstance(task_id, str) and out.get("task_id") == task_id
            and (out.get("cancelled") is True or out.get("tombstone") is True or out.get("state") in TERMINAL_STATES))


def _clear_cancel_pending(d: str, task_id: str) -> None:
    """The host settled the cancel of `task_id`: CANCEL_ACKED (naming the id) is written BEFORE CANCEL_PENDING goes,
    so the `cancelled` marker left behind never reads as owed again, and a crash between leaves the cancel owed."""
    if not _cancel_pending(d):
        return
    try:
        _write_json(os.path.join(d, CANCEL_ACKED), {"task_id": task_id, "at": time.time()})
    except OSError as exc:
        log_event("cancel_ack_record_failed", task_id=task_id, error=type(exc).__name__)
        return                                  # stays owed: sent again, never silently dropped
    try:
        os.unlink(os.path.join(d, CANCEL_PENDING))
    except FileNotFoundError:
        pass
    log_event("cancel_acknowledged", task_id=task_id)


def _in_flight_record(task_id: str, stub: dict) -> dict:
    return {"task_id": task_id, "state": START_UNCONFIRMED, "host": stub.get("host"), "start_in_progress": True,
            "note": "start in progress: its start request to the execution host has not returned yet; ask again"}


def _tombstoned(d: str) -> bool:
    """A task dir that is only the cancelled placeholder of a start that never arrived (_tombstone)."""
    try:
        res = _read_json(os.path.join(d, "result.json"))
    except TaskError:
        return False
    return isinstance(res, dict) and res.get("tombstone") is True


def _require_capabilities(root: str, target, what: str = "start_task", need=()) -> None:
    """Refuse ANY remote start on a host that does not speak the current remote-start protocol (fix round 4: older
    hosts are not supported), BEFORE anything is sent or recorded. Confirmed hosts are cached for CAPABILITY_CACHE_S
    (_cached_capabilities), so only the first start in that window pays the handshake's ssh round trip. `need`: more
    capabilities this one request requires (STACK_CAPABILITY for a start with a profile)."""
    if _cached_capabilities(root, target, need):
        return
    update = (f"update this host's cortados-router checkout ({target.router}) to the current main, or run the task on "
              "another host")
    seen = _invalid_markers(root, target)       # before the request: a marker created during it survives
    try:
        caps = _remote(target.name, "capabilities", {})
    except TaskError as exc:
        raise TaskError(f"{what} refused: execution host {target.describe()} did not confirm the current "
                        f"remote-start protocol ({exc}); nothing was sent. If the host is reachable, {update}") from None
    have = caps.get("capabilities") if isinstance(caps, dict) else None
    missing = [c for c in REMOTE_CAPABILITIES if not (isinstance(have, list) and c in have)]
    if missing:
        raise TaskError(f"{what} refused: execution host {target.describe()} lacks {', '.join(missing)} (an older "
                        f"cortados-router checkout there); nothing was sent: {update}")
    _update_capabilities(root, target, have, seen)     # the current protocol is cached whatever this request needs
    lacking = [c for c in need if c not in have]
    if lacking:
        raise TaskError(f"{what} refused: execution host {target.describe()} lacks {', '.join(lacking)} (an older "
                        f"cortados-router checkout there); nothing was sent: {update}")


def _duplicate_start(d: str, task_id: str, target, depth: int, delegate: bool) -> dict:
    """The reply to a repeated --remote start of `task_id` (its dir exists): the existing task as it is, nothing
    launched. A tombstone (a cancel that arrived before the start) reads as cancelled."""
    try:
        state, meta, _ = _state(d)
    except TaskError:
        state, meta = "unknown", {}
    m_depth = meta.get("depth") if isinstance(meta.get("depth"), int) else depth
    return {"task_id": task_id, "state": state, "host": target.name, "dir": d, "duplicate": True,
            "watch_command": watch_command(task_id), "depth": m_depth,
            **({"delegate": True} if (meta.get("delegate") if meta else delegate) else {})}


class _CancelledBeforeLaunch(Exception):
    """_start_task found its task dir's `cancelled` marker immediately before the launch."""


def _finish_cancelled_before_launch(d: str, meta: dict) -> None:
    """The record of a start cancelled before its launch: result.json cancelled, the settings file (token-bearing,
    written by _prepare) removed, the `cancelled` event logged. No runner ran, so there is nothing to export."""
    now = time.time()
    _write_json(os.path.join(d, "result.json"), {
        "cancelled": True, "exit_code": None, "ended_at": now, "settings_removed": _remove_settings(d),
        "error": "cancelled while its start ran, before the launch; never started",
        "export": {"ok": True, "at": round(now, 3), "note": "cancelled before launch: never started, nothing to export"}})
    log_event("cancelled", **_event_fields(meta), before_launch=True)


def _tombstone(task_id: str, on_exists=None) -> dict:
    """cancel (or status, review r3) of an id this host never started, sent for a start_unconfirmed stub: a cancelled
    record under that id, so a start still in flight finds the dir (mkdir is the start's first step) and launches
    nothing. A requester's start_failed is therefore final: no late start can launch under that id afterwards.
    `on_exists`: what answers when the start got here first (cancel: cancel the task it made; status: its status)."""
    d = os.path.join(_private_root(), task_id)
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        return (on_exists or cancel)(task_id)   # the start got here first
    now = time.time()
    open(os.path.join(d, "cancelled"), "w").close()
    _write_json(os.path.join(d, "result.json"), {
        "cancelled": True, "exit_code": None, "ended_at": now, "tombstone": True,
        "error": "cancelled before its start reached this host (the requester's start was unconfirmed); never started",
        "export": {"ok": True, "at": round(now, 3), "note": "tombstone: never started, nothing to export"}})
    log_event("cancelled", task_id=task_id, tombstone=True)
    return {"task_id": task_id, "state": "cancelled", "cancelled": True, "tombstone": True,
            "note": "no task had started under this id here; a tombstone keeps a late start from launching it"}


def _index_stub(root: str, task_id: str, o: dict) -> None:
    """A remote stub's index entry: under its origin session (ORIGIN_INDEX), or, with none, under its origin machine
    (MACHINE_INDEX): the two lookups the session view makes (remote_stubs_for, remote_stubs_for_machine)."""
    if o.get("origin_session"):
        _index_origin(root, task_id, o.get("origin_session"))
    elif o.get("origin_machine"):
        _index_origin(root, task_id, o.get("origin_machine"), MACHINE_INDEX, MACHINE_TAG_RE)


def _index_origin(root: str, task_id: str, origin_session, index: str = ORIGIN_INDEX, rule=ORIGIN_SESSION_RE) -> None:
    """Record a remote stub under its orchestrator in the origin index (<root>/by-origin/<origin>/<task id>, an empty
    file), so the live session view finds ONE session's stubs without listing every task dir (remote_stubs_for).
    Best effort: the stub itself is the record (the fleet view and status still find it); a failure is logged, never
    a failed start."""
    if not isinstance(origin_session, str) or not rule.fullmatch(origin_session):
        return
    try:
        d = os.path.join(root, index, origin_session)
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.close(os.open(os.path.join(d, task_id), os.O_WRONLY | os.O_CREAT, 0o600))
    except OSError as exc:
        log_event("origin_index_failed", task_id=task_id, error=type(exc).__name__)


def _stub(d: str):
    """The remote stub of a local task dir ({"host": ...}), or None for a task that runs on this machine. Read bounded
    (REMOTE_STUB_MAX_BYTES); an oversized or unparsable stub is a RecordError (a TaskError), as before."""
    rec = _read_json(os.path.join(d, REMOTE_STUB), REMOTE_STUB_MAX_BYTES)
    return rec if isinstance(rec, dict) and isinstance(rec.get("host"), str) else None


STDERR_CAP = 16000


def _stderr(text: str) -> None:
    """One diagnostic line on stderr (a child's stderr.log, the --watch / --remote caller's terminal): control
    characters escaped and capped (safe_text, #117 round 5), so client text in it (an id, a path) cannot forge a line."""
    print(escape_controls(text, STDERR_CAP), file=sys.stderr, flush=True)


def _stderr_traceback() -> None:
    """The current exception's traceback through _stderr: one line, its newlines shown as `\\n`."""
    import traceback
    _stderr(traceback.format_exc())


def start(*args, **kwargs) -> dict:
    """Start a child task (_start has the arguments). A TaskError passes through; any other exception becomes a
    StartFailed classified by how far the launch got (`progress`, advanced by _start at the launch boundary), so the
    caller is told whether a task may be running, and never the exception's text."""
    progress = {"launched": "none", "task_id": None}
    try:
        return _start(progress, *args, **kwargs)
    except TaskError as exc:
        # A refusal that launched nothing (no spawn and no request was under way): serve_remote tells the requester
        # so (failure.refused, start_refusal), and its intent is settled start_failed at once (review r4, P3).
        exc.refused = progress["launched"] == "none" and not isinstance(exc, StartFailed)
        raise
    except Exception as exc:
        _stderr_traceback()                     # the full exception for the operator's log, not for the caller
        raise StartFailed(type(exc).__name__, _start_where(), progress["launched"], progress["task_id"]) from None


def _process_table():
    """{pid: (ppid, command)} of every process (one `ps` call), or raises TaskError: an unreadable table never reads as
    "no runner above me" (that would make any caller depth 0)."""
    try:
        r = subprocess.run([PS, "-axww", "-o", "pid=,ppid=,command="], capture_output=True, text=True,
                           timeout=PS_TIMEOUT_S, errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TaskError(f"cannot tell whether the caller runs inside a child task (ps failed: {type(exc).__name__}); "
                        "start_task refused, try again") from None
    if r.returncode != 0:
        raise TaskError(f"cannot tell whether the caller runs inside a child task (ps exited {r.returncode}); "
                        "start_task refused, try again")
    table = {}
    for line in r.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2] if len(parts) == 3 else "")
    return table


def _ancestor_run_dir(pid=None, table=None):
    """The task dir of the NEAREST child-task runner among `pid`'s ancestors (this process by default), or None. The
    runner's command line names its dir (RUNNER_CMD_RE); with ANCESTRY_SCOPE "tasks_dir" only runners under this
    process's tasks_dir() count."""
    table = _process_table() if table is None else table
    cur, seen = os.getpid() if pid is None else pid, set()
    root = tasks_dir()
    while cur and cur > 1 and cur not in seen and len(seen) < 256:
        seen.add(cur)
        ppid, cmd = table.get(cur, (0, ""))
        m = RUNNER_CMD_RE.search(cmd.rstrip())
        if m and (ANCESTRY_SCOPE != "tasks_dir" or os.path.dirname(m.group(1)) == root):
            return m.group(1)
        cur = ppid
    return None


def _identity_of(d: str) -> dict:
    """A task's nesting record from its meta.json (a task from before nesting existed is depth 1, no delegate)."""
    meta = _read_json(os.path.join(d, "meta.json")) or {}
    depth = meta.get("depth")
    depth = depth if isinstance(depth, int) and 1 <= depth <= MAX_DEPTH else 1
    return {"task_id": os.path.basename(d), "dir": d, "depth": depth,
            "delegate": meta.get("delegate") is True and depth == 1, "host": meta.get("host")}


def caller_identity():
    """None when the caller is not inside a child task (depth 0), else {task_id, dir, depth, delegate, host}: the record
    of the nearest child-task runner among this process's ancestors. Why not an env var: a child can unset any env var,
    or start an edited copy of the cortados-route server, but it cannot change which runner it was started under.
    A process that SAYS it is in a child task (CORTADOS_CHILD_TASK or CORTADOS_TASK_ID set) without a runner among its
    ancestors (it detached) gets its claimed task's record if that task is running here, else is refused: never
    depth 0. Residual (docs/NESTED-TASKS.md): a child that both detaches from its process tree and scrubs its
    environment runs its own code as the owner, which could equally run `claude` itself; that is outside this guard."""
    d = _ancestor_run_dir()
    if d is not None:
        if not os.path.isdir(d):
            raise TaskError(f"the child task this caller runs in ({os.path.basename(d)}) has no record on this host; "
                            "start_task refused")
        return _identity_of(d)
    if not any(os.environ.get(k) for k in CLAIM_ENVS):
        return None
    claim = os.environ.get(TASK_ID_ENV) or ""
    if TASK_ID_RE.fullmatch(claim):
        cd = os.path.join(tasks_dir(), claim)
        if os.path.isdir(cd) and _lock_held(cd):
            return _identity_of(cd)
    raise TaskError("start_task is not available here: this process says it runs inside a child task "
                    f"({'/'.join(CLAIM_ENVS)} set) but no running child task on this host is its ancestor; workers "
                    "never start tasks, and a sub-orchestrator starts them from its own session")


def _refuse_depth(msg: str, **fields):
    """A depth refusal: counted (a `refused` event, reason depth_limit, in child-tasks.jsonl), then raised."""
    log_event("refused", reason="depth_limit", **{k: v for k, v in fields.items() if v is not None})
    raise TaskError(msg)


def check_depth(caller, delegate, chrome, requested_depth=None) -> int:
    """The new task's depth, or a TaskError naming the rule. `caller`: caller_identity(). `requested_depth`: what a
    requesting execution host computed for a --remote start (it can see the caller's process tree; this host cannot);
    the deeper of the two wins."""
    if not isinstance(delegate, bool):
        raise TaskError("delegate must be true or false")
    depth = 1 if caller is None else caller["depth"] + 1
    if requested_depth is not None:
        if not (isinstance(requested_depth, int) and 1 <= requested_depth <= MAX_DEPTH + 1):
            raise TaskError(f"depth must be 1..{MAX_DEPTH} (sent by the requesting execution host)")
        depth = max(depth, requested_depth)
    who = caller["task_id"] if caller else None
    if caller is not None and caller["depth"] >= MAX_DEPTH:
        _refuse_depth(f"start_task refused: this is a worker task (depth {caller['depth']}, started by a "
                      "sub-orchestrator); workers never start tasks. Do the work yourself and report.",
                      caller_task_id=who, caller_depth=caller["depth"])
    if caller is not None and not caller["delegate"]:
        _refuse_depth("start_task refused: this child task was not started with delegate: true, so it may not start "
                      "tasks (children may not start children unless the main session made them a sub-orchestrator). "
                      "Do the work yourself and report.", caller_task_id=who, caller_depth=caller["depth"])
    if depth > MAX_DEPTH:
        _refuse_depth(f"start_task refused: the new task would be at depth {depth}; at most {MAX_DEPTH} levels "
                      "(main session, sub-orchestrator, workers)", caller_task_id=who, depth=depth)
    if delegate and depth != 1:
        _refuse_depth("delegate: true refused: only the main session may start a sub-orchestrator; a "
                      "sub-orchestrator's children are workers (one layer of nesting only)", caller_task_id=who,
                      depth=depth)
    if depth > 1 and chrome:
        _refuse_depth("chrome: true refused from a sub-orchestrator: Chrome serves one client per machine and browser "
                      "tasks are the owner's to start; ask the main session for it in your report",
                      caller_task_id=who, depth=depth)
    if delegate and chrome:
        raise TaskError("delegate: true is not used with chrome: true (a sub-orchestrator plans and delegates; a "
                        "login-mode session would hold the host's Chrome lock the whole time)")
    return depth


@contextlib.contextmanager
def _children_guard(caller):
    """Held around a sub-orchestrator's start: its children lock, and a refusal once cancel() has marked it (the
    `cancelled` marker, written under the same lock). So a cancel either sees every child a start recorded, or the
    start sees the marker and starts nothing: no grandchild escapes a cancel cascade."""
    if caller is None:
        yield
        return
    d = caller["dir"]
    fd = os.open(os.path.join(d, CHILDREN_LOCK), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            _flock_wait(fd, CHILDREN_LOCK_WAIT_S)
        except TimeoutError:
            raise TaskError(f"start_task refused: task {caller['task_id']}'s children lock is busy (a cancel or "
                            "another start holds it); try again") from None
        if os.path.exists(os.path.join(d, "cancelled")):
            raise TaskError(f"start_task refused: task {caller['task_id']} is being cancelled")
        yield
    finally:
        os.close(fd)


def _record_child(caller, child_id: str) -> None:
    """<parent dir>/children/<child id>: the parent's list of the children it started (cancel cascade, status, the
    runner's report). Written under _children_guard; a failure fails the start (an unrecorded child would escape a
    cancel), so callers write it before the spawn where they can."""
    if caller is None:
        return
    cd = os.path.join(caller["dir"], CHILDREN_DIR)
    os.makedirs(cd, mode=0o700, exist_ok=True)
    os.close(os.open(os.path.join(cd, child_id), os.O_WRONLY | os.O_CREAT, 0o600))


def _unrecord_child(caller, child_id: str) -> None:
    """Undo _record_child for a start that was rolled back completely (nothing runs)."""
    if caller is None:
        return
    try:
        os.unlink(os.path.join(caller["dir"], CHILDREN_DIR, child_id))
    except FileNotFoundError:
        pass


def _nesting_fields(out: dict, task_id: str, depth: int, delegate: bool, caller) -> None:
    """start()'s result: the new task's depth, whether it is a sub-orchestrator, and inside a sub-orchestrator its
    parent and the foreground wait command (SUB_ORCHESTRATOR_DIRECTIVE)."""
    out["depth"] = depth
    if delegate:
        out["delegate"] = True
    if caller is not None:
        out["parent_task_id"] = caller["task_id"]
        out["wait_command"] = wait_command(task_id)
        out["wait_note"] = (f"run wait_command in the FOREGROUND (Bash timeout 600000 ms); exit 3 after "
                            f"{SUB_WAIT_TIMEOUT_S} s means still running: run it again. Several ids in one command: "
                            "append them after the first id.")


def children_of(d: str) -> list:
    """The ids of EVERY child task dir `d` started (sorted). Not bounded: the cancel cascade and the end-of-run report
    must reach all of them (review r1, P2); only what task_status shows is bounded (CHILDREN_SHOWN)."""
    try:
        names = os.listdir(os.path.join(d, CHILDREN_DIR))
    except FileNotFoundError:
        return []
    return sorted(n for n in names if TASK_ID_RE.fullmatch(n))


def _parent_cancelled(caller) -> bool:
    return caller is not None and os.path.exists(os.path.join(caller["dir"], "cancelled"))


def _cancel_late_child(caller, tid: str) -> None:
    """A start inside a sub-orchestrator that cancel() marked while the start ran (review r1, P2: cancel writes the
    marker without the children lock once the lock wait times out, and a start that passed its marker check before
    that can still record and launch a worker). The start re-checks the marker AFTER recording and launching: the
    cancel enumerates the children after writing the marker, so either it saw this child, or this check sees the
    marker and cancels the child here. Either way no worker outlives the cancel. Raises TaskError (the start fails)."""
    try:
        r = cancel(tid)
        how = "cancelled" if r.get("cancelled") else f"not cancelled ({r.get('reason') or r.get('state')})"
    except TaskError as exc:
        how = f"its cancel failed ({exc}); cancel it with cancel_task"
    log_event("child_cancelled_late", task_id=tid, parent_task_id=caller["task_id"])
    raise TaskError(f"start_task refused: task {caller['task_id']} was cancelled while this start ran; the worker "
                    f"{tid} it launched was {how}")


def wait_command(task_id: str) -> str:
    """The FOREGROUND form of watch_command for a sub-orchestrator: exits 3 after SUB_WAIT_TIMEOUT_S, under the Bash
    tool's 10-minute limit, so it is run again until it exits 0/1/2."""
    return f"{watch_command(task_id)} --timeout {SUB_WAIT_TIMEOUT_S}"


def _start_where() -> str:
    return (f"execution host {exec_hosts.short_hostname()}" if _REMOTE_SERVING
            else f"the cortados-route server on {exec_hosts.short_hostname()}")


def _start(progress, task, cwd=None, orchestrator="cortados", permission_mode=None, allowed_tools=None,
           provider_url="", token_file=None, chrome=False, red=None, connectors=None, client=None,
           title=None, session_tag=None, repo=None, branch=None, host=None, parent_task_id=None, local=None,
           origin=None, delegate=False, depth=None, task_id=None, profile=None, playbook=None, role=None,
           overlay=None, exclude_models=None, review_of=None, acceptance=None, owned_paths=None,
           acceptance_paths=None, requeue=True) -> dict:
    """Nesting (docs/NESTED-TASKS.md), then _start_task. `requeue` (#166 stage C): False opts this task out of the
    runner's automatic re-queue after a classifier_unavailable denial (default on). `exclude_models` (model ids) / `review_of` (a task id whose
    builder models the host resolves, review_builders): the child's requests carry x-cortados-avoid-model (#95).
    `profile` / `playbook` / `role` [+ `overlay`, and the task file's `acceptance` / `owned_paths` / `acceptance_paths`,
    #161]: run the child under the CortadOS Stack (docs/STACK.md; all three or none, never inherited from a parent task). `task_id` is sent only by a requesting execution host
    (--remote): its remote-start intent, so the start is idempotent on that id. `delegate` (only from depth 0) makes the new task a
    sub-orchestrator; `depth` is sent only by a requesting execution host (--remote). Inside a sub-orchestrator the
    parent, the default host ('here': the sub-orchestrator's own) and the origin (the parent's, so the task stays in
    the main session's tree) are set here, and the whole start runs under its children guard."""
    try:
        stack_req = stack.request(profile, playbook, role, overlay, acceptance, owned_paths, acceptance_paths)
    except stack.StackError as exc:
        raise TaskError(f"start_task refused: {exc}") from None
    review = {"exclude_models": model_ids(exclude_models)}
    if review_of not in (None, ""):
        if not (isinstance(review_of, str) and TASK_ID_RE.fullmatch(review_of)):
            raise TaskError("review_of must be a task id (t<14 digits>-<8 hex>)")
        review["review_of"] = review_of
    caller = caller_identity()
    new_depth = check_depth(caller, delegate, chrome is True, depth)
    if caller is not None:
        if parent_task_id not in (None, "", caller["task_id"]):
            raise TaskError(f"parent_task_id is set for you inside a sub-orchestrator (your own task id, "
                            f"{caller['task_id']}); omit it")
        parent_task_id = caller["task_id"]
        origin = None
        if host is None:
            host = "here"
    if task_id is not None and not (_REMOTE_SERVING and isinstance(task_id, str) and TASK_ID_RE.fullmatch(task_id)):
        # Only a requesting execution host names the id (its remote-start intent, review r1 P1); never a caller.
        raise TaskError("task_id is chosen by start_task itself; omit it")
    if not isinstance(requeue, bool):
        raise TaskError("requeue must be true or false")
    with _children_guard(caller):
        try:
            out = _start_task(progress, task, cwd, orchestrator, permission_mode, allowed_tools, provider_url,
                              token_file, chrome, red, connectors, client, title, session_tag, repo, branch, host,
                              parent_task_id, local, origin, delegate, new_depth, caller, task_id, stack_req, review,
                              requeue)
        except BaseException:
            tid = progress.get("recorded")
            if tid and _parent_cancelled(caller):
                _cancel_late_child(caller, tid)
            raise
    if _parent_cancelled(caller):
        _cancel_late_child(caller, out["task_id"])
    return out


def _origin_arg(o: dict):
    """clean_origin's output back in its input shape (a --remote start's `origin` argument), or None when empty."""
    arg = {"session": o.get("origin_session"), "project": o.get("origin_project"), "device": o.get("origin_device"),
           "machine": o.get("origin_machine")}
    return arg if any(arg.values()) else None


def _send_remote_start(root: str, target, tid: str, args: dict, cwd, parent_id) -> dict:
    """Send the start of intent `tid` (its stub start_unconfirmed, START_LOCK held by the caller) and settle the stub
    from the host's answer: confirmed (the host answered with this id), start_failed (the host's own start handler
    refused before launching anything, RemoteRefused), or left start_unconfirmed for any other failure (review r3, P1:
    an intent is never deleted because its start failed; only the host's answer for the id settles it)."""
    try:
        out = _remote(target.name, "start", args)
    except RemoteRefused as exc:
        msg = _cwd_hint(str(exc), cwd, target)
        _fail_stub(root, tid, f"refused by execution host {target.name}: {msg}"[:ERROR_LINE_CHARS])
        raise TaskError(f"{msg} (task {tid}: {START_FAILED}, nothing was started)") from None
    except StartFailed:
        log_event(START_UNCONFIRMED, task_id=tid, host=target.name, parent_task_id=parent_id)
        raise
    except TaskError as exc:
        # Any other failed start, ambiguous or not (ssh's exit status and stderr prove nothing): the record stays
        # start_unconfirmed, under the parent too, so task_status reconciles it and cancel_task (and a
        # sub-orchestrator's cascade) reaches it by id.
        log_event(START_UNCONFIRMED, task_id=tid, host=target.name, parent_task_id=parent_id)
        raise TaskError(f"{_cwd_hint(str(exc), cwd, target)}. The start of task {tid} on execution host "
                        f"{target.describe()} failed or is unconfirmed: it is recorded here as {START_UNCONFIRMED} "
                        f"until the host answers for that id; task_status {tid} asks the host (no such task there: "
                        f"{START_FAILED}), cancel_task {tid} cancels it there (also if the start arrives later)",
                        ambiguous=exc.ambiguous) from None
    rtid = out.get("task_id") if isinstance(out, dict) else None
    if rtid != tid:
        # A host on the current protocol always answers with the requested id: anything else is a protocol error.
        # Left start_unconfirmed (the host may hold it under our id); the capability cache is dropped.
        _forget_capabilities(target)
        raise TaskError(f"execution host {target.describe()} answered the start without the requested task id; task "
                        f"{tid} is recorded here as {START_UNCONFIRMED} (task_status / cancel_task by that id). Update "
                        "this host's cortados-router checkout", ambiguous=True)
    _confirm_stub(root, tid)
    return out


def _cwd_hint(msg: str, cwd, target) -> str:
    if cwd and "does not exist on execution host" in msg and os.path.isdir(cwd):
        msg += (f" (it exists on this machine, {exec_hosts.short_hostname()}, only: child tasks run on "
                f"{target.describe()}, not here)")
    return msg


def _start_task(progress, task, cwd, orchestrator, permission_mode, allowed_tools, provider_url, token_file, chrome,
                red, connectors, client, title, session_tag, repo, branch, host, parent_task_id, local, origin,
                delegate, depth, caller, requested_id=None, stack_req=None, review=None, requeue=True) -> dict:
    """`client` (optional, e.g. "grokbot" from the bot gateway) is recorded in meta.json and every event line, so usage
    can be attributed to the caller. `red` carries the launch credentials (env token and token file's token as they are now). `permission_mode`
    None picks auto where the model supports it (resolve_permission_mode). `title` (<= 80 chars) and `session_tag`
    (the orchestrator's opaque tag) label the task in the Office view: on its events, and as headers on its routed
    requests. `host` names the execution host (default: the configured default); `cwd` an existing directory THERE,
    or `repo` [+ `branch`] a workspace the host prepares (neither: a plain folder under the host's active/).
    `parent_task_id` (else CORTADOS_PARENT_TASK_ID) names the task that started this one, for the run export (#91);
    none known is recorded as an explicit missing parent. `local` (session.LOCAL_MODES) makes every request of the
    child carry x-cortados-local (the provider's sensitive-request routing); login mode (chrome) is not routed, so the
    two are refused together. `origin` ({session, project, device}, subagent_mcp.task_origin) names the main session
    that started it: meta.json's `origin` and every event's origin_* fields (clean_origin). `review` (_start's
    {exclude_models, review_of?}, #95): resolved on the host that runs the child (review_builders), sent there as is."""
    review = review or {"exclude_models": []}
    tools = _validate(task, cwd, orchestrator, permission_mode, allowed_tools)
    parent_id, parent_note = resolve_parent(parent_task_id)
    if not isinstance(chrome, bool):
        raise TaskError("chrome must be true or false")
    if local in ("", None):
        local = None
    elif local not in session.LOCAL_MODES:
        raise TaskError(f"local must be one of {', '.join(session.LOCAL_MODES)}")
    elif chrome:
        raise TaskError("local is not used with chrome: true (login mode is not routed, so no request could go local); "
                        "omit one of them")
    reviewing = bool(review["exclude_models"] or review.get("review_of"))
    if reviewing and chrome:
        # Login mode is not routed: no request of the child could be kept off a model, so the option would be a lie.
        raise TaskError("review_of / exclude_models are not used with chrome: true (login mode is not routed, so no "
                        "request could be kept off the builder's model); omit one of them")
    if review["exclude_models"]:
        hit = pinned_avoided(orchestrator, review["exclude_models"])
        if hit:
            raise TaskError(f"start_task refused: orchestrator {quoted(orchestrator)} is {hit}, a model this review "
                            "must avoid (exclude_models); pin another model or use cortados")
    if stack_req is not None and chrome:
        # Stage 1 (#133) covers routed children: login mode writes its own settings without the router's launcher.
        raise TaskError("start_task refused: a CortadOS Stack profile is not used with chrome: true yet (stage 1 covers "
                        "routed children only); omit one of them")
    if host is not None and not isinstance(host, str):
        raise TaskError("host must be the name of a configured execution host, or 'here' for this machine")
    target = _resolve_host(host)
    if not target.is_local():
        if _REMOTE_SERVING:
            raise TaskError(f"this request reached {exec_hosts.short_hostname()} for host {target.describe()}, but that "
                            f"entry does not name this machine in `hostnames`; fix {exec_hosts.config_path()} here")
        # Cheap refusals first (the same checks the host makes), so a bad request never costs an ssh round trip.
        office_tags(None, title, session_tag)
        _workspace_request("t00000000000000-00000000", cwd, repo, branch, target)
        # The mode refusals too (explicit auto, or unset, on a model without auto mode): the host would refuse the same
        # request, so refusing here spares the ssh round trip. The host still resolves the mode itself.
        resolve_permission_mode(permission_mode, login_model(orchestrator) if chrome else orchestrator, tools)
        if chrome:
            if not target.gui:
                raise TaskError(f"chrome tasks on execution host {target.describe()} need `gui: true` in its entry: a "
                                "chrome child must start inside the desktop session (an ssh session cannot read the "
                                "login Keychain that holds Claude's login)")
        root = _private_root()  # fail before ssh: a remotely launched task must always be locally trackable
        # The host redacts with ITS credentials only: this machine's are checked here, by the local rules (#91 review
        # round 3, P1): what the task runs with is refused, labels and the prompt are redacted before they leave.
        start_red = _start_redactor(red)
        _refuse_credentials(start_red, {"cwd": cwd, "repo": repo, "branch": branch, "orchestrator": orchestrator,
                                        "allowed_tools": tools, "session": session_tag, **_stack_fields(stack_req)})
        if caller is not None:
            # the host does not know the parent: send it the parent's origin, so the task joins the main session's tree
            origin = _origin_arg(parent_origin(root, parent_id))
        # Every remote start needs a host on the current protocol (fix round 4): asked BEFORE anything is recorded or
        # sent (cached per host, _require_capabilities), so an older host refuses with nothing launched.
        _require_capabilities(root, target, need=((STACK_CAPABILITY,) if stack_req else ())
                              + ((STACK_TASK_CAPABILITY,) if stack_req and any(stack_req.get(k) for k in
                                                                               stack.TASK_FIELDS) else ())
                              + ((STACK_PUSH_CAPABILITY,) if stack_req and repo
                                 and stack_req.get("role") in stack.PUSH_ROLES else ())
                              + ((REVIEW_CAPABILITY,) if reviewing else ())
                              # #166 stage C: only an opt-out needs the host to know it (fail closed, never ignored)
                              + ((REQUEUE_CAPABILITY,) if requeue is False else ()))
        # The remote-start INTENT (review r1, P1): the id is chosen here and the stub (flagged start_unconfirmed) and
        # the parent's child record are written BEFORE the request is sent. The host starts the task under exactly
        # this id (idempotent: a second start with it launches nothing), so a lost or timed-out reply leaves a record
        # here that status reconciles and cancel reaches (by id; a cancel that arrives first leaves a tombstone there).
        args = {"task": start_red.text(task), "cwd": cwd, "orchestrator": orchestrator,
                "permission_mode": permission_mode, "allowed_tools": allowed_tools, "chrome": chrome,
                "connectors": connectors, "client": start_red.text(str(client)) if client else client,
                "title": start_red.text(title) if isinstance(title, str) else title,
                "session_tag": session_tag, "repo": repo, "branch": branch,
                "parent_task_id": parent_id,   # resolved here: the host's own env does not know this session
                "origin": origin, **({"local": local} if local else {}),
                # the caller's depth is known HERE (its process tree); the host records it and refuses what it forbids
                "depth": depth, **({"delegate": True} if delegate else {}),
                # #95: the HOST resolves review_of from its own task record (the builder ran there)
                **({"exclude_models": review["exclude_models"]} if review["exclude_models"] else {}),
                **({"review_of": review["review_of"]} if review.get("review_of") else {}),
                # the HOST resolves these with its own stack.json and pinned checkout (#133); never this machine's
                **({k: stack_req[k] for k in STACK_ARGS if stack_req.get(k) is not None} if stack_req else {}),
                **({"requeue": False} if requeue is False else {})}   # #166 stage C: the opt-out travels (capability checked)
        stub_origin = clean_origin(origin)
        if stub_origin["origin_session"] is None and parent_id:
            stub_origin = {**stub_origin, **parent_origin(root, parent_id)}   # as the host does (_start, local branch)
        tid, lock_fd = _new_stub(root, target.name, stub_origin, parent_id)
        failed = None
        try:
            try:
                _record_child(caller, tid)          # under the children guard: a cancel cascade reaches it
            except OSError as exc:
                shutil.rmtree(os.path.join(root, tid), ignore_errors=True)   # made by _new_stub for this start
                _unrecord_child(caller, tid)
                raise TaskError(f"could not record the remote start locally ({type(exc).__name__}); not started"
                                ) from None
            args["task_id"] = tid
            if caller is not None:
                progress["recorded"] = tid
            progress["launched"] = "maybe"         # from here the request may reach the host and launch a child
            try:
                out = _send_remote_start(root, target, tid, args, cwd, parent_id)
            except TaskError as exc:
                failed = exc
        finally:
            os.close(lock_fd)                   # the start has settled (or stays unconfirmed): reconciliation may run
        if _cancel_pending(os.path.join(root, tid)) or os.path.exists(os.path.join(root, tid, "cancelled")):
            # cancel_task ran while the start was in flight (it marks the stub BEFORE it sends, so this check, after the
            # release, sees every such cancel). It sent the cancel to the host itself (review r5, P2); unless the host's
            # acknowledgement for this exact id is recorded (CANCEL_ACKED), the cancel is sent again here: CANCEL_PENDING
            # or a `cancelled` marker alone both mean it is owed (review r6, P2). If this process dies first, the
            # markers stay and status / list / the daily pass forward it (review r5, P1).
            if _cancel_pending(os.path.join(root, tid)):
                try:
                    r = cancel(tid)
                    how = "cancelled" if r.get("cancelled") else f"not cancelled ({r.get('reason') or r.get('state')})"
                except TaskError as exc:
                    how = f"its cancel failed ({exc}); it stays {CANCEL_PENDING} and is sent again by task_status"
            else:
                how = "cancelled (the cancel reached the host while the start ran)"
            raise TaskError(f"start_task: task {tid} was cancelled while its start ran; what execution host "
                            f"{target.describe()} launched under it was {how}"
                            + (f" (the start itself: {failed})" if failed is not None else ""))
        if failed is not None:
            raise failed
        progress.update(launched="yes", task_id=tid)
        out["host"] = target.name
        out["watch_command"] = watch_command(tid)   # THIS machine's command (the host's own, if any, is not ours)
        host_depth, host_delegate = out.get("depth"), out.get("delegate", False)   # what the HOST recorded
        _nesting_fields(out, tid, depth, delegate, caller)
        # the origin recorded for the task, as this machine recorded it in the stub (the pulse pane follows it, #127)
        out["origin_session"] = stub_origin.get("origin_session")
        if host_depth != depth or host_delegate != delegate:
            # An execution host on an older checkout ignores depth/delegate: the task runs as a plain child there.
            out.setdefault("warnings", []).append(
                f"execution host {target.describe()} did not confirm depth {depth}"
                + (" or delegate: true (it runs as a plain child task there and cannot start workers)" if delegate else "")
                + " (an older cortados-router checkout there?). Update the checkout on that host.")
        if stack_req and not (isinstance(out.get("stack"), dict) and out["stack"].get("pack_digest")):
            out.setdefault("warnings", []).append(
                f"execution host {target.describe()} did not confirm the CortadOS Stack bundle it started the task "
                "under; check task_status there before trusting it")
        if reviewing and not isinstance(out.get("exclude_models"), list):
            out.setdefault("warnings", []).append(
                f"execution host {target.describe()} did not confirm the models this review avoids "
                "(exclude_models); the child's requests may not carry x-cortados-avoid-model. Check task_status there.")
        if local and out.get("local") != local:
            # An execution host on an older checkout ignores the option it does not know: say so, never imply it held.
            out.setdefault("warnings", []).append(
                f"execution host {target.describe()} did not confirm local: {local} (an older cortados-router checkout "
                "there?); the child's requests may not carry x-cortados-local. Update the checkout on that host.")
        return out
    task_id = requested_id or _new_id()
    if requested_id is not None:
        # #95 fix round 1, finding 3: a replayed remote start (same requester-chosen id) answers with the existing task
        # or tombstone BEFORE any input is resolved again (review_of reads the builder's record, the Stack its checkout,
        # the cwd and workspace the filesystem): a builder record that became unreadable since must not turn the replay
        # into a refusal, which the requester reads as "nothing started" although the task exists. The depth/delegate
        # checks ran before this. The same check stands at the mkdir below for a start racing this one.
        existing = os.path.join(_private_root(), task_id)
        if os.path.lexists(existing):
            return _duplicate_start(existing, task_id, target, depth, delegate)
    ws_spec = _workspace_request(task_id, cwd, repo, branch, target)   # validated before anything is created
    # The Office "project" is the cwd's basename, or the repository name for a workspace the runner will create.
    office = office_tags(cwd if cwd else (ws_spec or {}).get("name"), title, session_tag)
    # Caller text is checked against every known credential before anything about the task exists: a credential in
    # what the task runs with is refused, one in a label (the title) is redacted (#91 review round 2, P1).
    caller_fields = {"cwd": cwd, "repo": repo, "branch": branch, "orchestrator": orchestrator, "allowed_tools": tools,
                     "session": session_tag, **_stack_fields(stack_req)}
    start_red = _start_redactor(red)
    _refuse_credentials(start_red, caller_fields)
    office = {k: start_red.text(v) for k, v in office.items()}
    if cwd is not None:
        _check_cwd_here(cwd, target)
    avoid, review_note = [], None
    if reviewing:
        # #95: resolved HERE, on the host whose task records hold review_of, before anything about the task exists.
        builders, review_note = (review_builders(review["review_of"], provider_url) if review.get("review_of")
                                 else ([], None))
        avoid = avoid_list(review["exclude_models"], builders)
        hit = pinned_avoided(orchestrator, avoid)
        if hit:
            raise TaskError(f"start_task refused: orchestrator {quoted(orchestrator)} is {hit}, a model this review "
                            "must avoid (" + (f"it built task {review['review_of']}" if hit in builders
                                              else "exclude_models") + "); pin another model or use cortados")
    stack_plan = None
    if stack_req is not None:
        # Resolved HERE, on the execution host, with its own stack.json and pinned checkout, before anything about the
        # task exists: every refusal (no config, wrong commit, dirty tree, unknown profile, unresolved) starts nothing.
        try:
            stack_plan = stack.prepare(stack.load_config(), stack_req, target.name)
        except stack.StackError as exc:
            raise TaskError(f"start_task refused: {exc}") from None
    login = None
    if chrome:
        login = login_model(orchestrator)
        if connectors:
            # Refused, not ignored: in login mode the user's claude.ai connectors load through the login itself, and a
            # silently dropped list would hide that from the caller.
            raise TaskError("connectors are not used with chrome: true (login mode loads the user's claude.ai "
                            "connectors through the login itself); omit connectors")
        check_login_settings(cwd)               # the project files are checked by the runner once the cwd exists
    permission_mode, mode_note = resolve_permission_mode(permission_mode, login or orchestrator, tools)
    selected = select_connectors(None if chrome else connectors)
    if not provider_url and not chrome:
        try:
            provider_url = session.resolve_provider_url()
        except session.ProviderURLError as exc:
            raise TaskError(f"start_task is not configured: {exc}") from None
    max_s = _max_s(delegate)
    exe = claude_bin(target.claude)
    root = _private_root()
    prune_errors: list = []
    prune(root, errors=prune_errors, red=red)
    # No cap on parallel children. Routed children: capacity is the router's job (S1 and the quota gates refuse or
    # redirect a spent lane). Chrome (login-mode) children bypass S1 and the quota gates, so NOTHING here bounds N of
    # them against the main Claude subscription; they do run one at a time per host (CHROME_LOCK: Chrome serves one
    # client), the rest queue. A cap on their number would be an [ESCALATE] decision, not added silently.
    if ws_spec is not None:
        try:
            workspaces.ensure_root(target.root)
        except workspaces.WorkspaceError as exc:
            raise TaskError(str(exc)) from None
    # chrome, or a routed task with connectors, on a gui host: a LaunchAgent in the desktop session (the only place
    # the login Keychain is readable: Claude's login for chrome, the connectors' MCP OAuth tokens otherwise). A
    # connectors task stays routed: no chrome lock, no login mode.
    launchd = bool(target.gui and (chrome or selected))
    launch_warning = CONNECTORS_NO_GUI_WARNING if (selected and not target.gui) else None
    d = os.path.join(root, task_id)
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        if requested_id is None:
            raise
        # Idempotent remote start (review r1, P1): this id was started already, or a cancel of an unconfirmed start
        # left a tombstone under it. Nothing is launched again; the requester gets the existing task's record.
        return _duplicate_start(d, task_id, target, depth, delegate)
    try:
        _record_child(caller, task_id)          # before the spawn, under the children guard (cancel cascade)
    except OSError as exc:
        shutil.rmtree(d, ignore_errors=True)
        raise TaskError(f"could not record the child in its parent's task dir ({type(exc).__name__}); not started"
                        ) from None
    if caller is not None:
        progress["recorded"] = task_id          # _start re-checks the parent's cancel marker for it (review r1, P2)
    lock_fd = None
    if not launchd:
        # The runner's liveness IS this lock. It is taken before anything about the task is published (so no reader
        # ever sees meta.json with an unheld lock and mistakes a starting task for a crashed one), handed to the runner
        # as an inherited fd (same open file description, so the lock moves with it, no gap), and held by the runner
        # until it has written result.json. A pid alone can be reused. (A launchd runner cannot inherit an fd: it
        # takes the lock itself, and readers give it META_GRACE_S to appear, see _recover.)
        lock_fd = os.open(os.path.join(d, "runner.lock"), os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    runner = None
    try:
        org = clean_origin(origin)
        via_parent = False
        if org["origin_session"] is None and parent_id:
            # No orchestrator of its own (a launching process with CORTADOS_PARENT_TASK_ID and no Claude Code session,
            # a session without the Office salt): the parent's, so the task stays in its root orchestrator's tree.
            inherited = parent_origin(root, parent_id)
            if inherited:
                org = {**org, **inherited}
                via_parent = True
        # Known before the launch: the child's routed requests carry it (x-cortados-origin), the provider's own
        # record of which orchestrator the run belongs to (review round 4: the live view's join key).
        meta, env, cmd = _prepare(d, task_id, task, cwd, orchestrator, permission_mode, tools, provider_url, token_file,
                                  start_red,
                                  chrome, max_s, exe, selected, login, office,
                                  workspace=ws_spec, ws_root=target.root, host_name=target.name, launchd=launchd,
                                  local=local, origin_tag=org["origin_session"], depth=depth, delegate=delegate,
                                  stack_plan=stack_plan, title=office.get("title"), avoid_models=avoid,
                                  requeue=requeue)
        # Again with the child's launch env known: its credentials are the ones the export is checked against.
        launch_red = _start_redactor(red, env)
        _refuse_credentials(launch_red, caller_fields)
        if client:
            meta["client"] = launch_red.text(str(client))[:64]     # redact, THEN slice (a cut token would pass)
        if meta.get("office"):
            meta["office"] = {k: launch_red.text(v) for k, v in meta["office"].items()}
        meta["task_preview"] = launch_red.text(task.strip())[:200]
        if via_parent:
            meta["origin_via"] = "parent"
        if any(org.values()):
            meta["origin"] = {k: launch_red.text(v) if v else v for k, v in org.items()}
        # For the run export (#91): the task that started this one (or why none is known); set before cmd.json's event
        # fields below, so the finished event names the parent too (the live view nests a task under it).
        meta["parent_task_id"] = parent_id
        if parent_note:
            meta["parent_note"] = parent_note
        # cmd.json's event fields were written by _prepare before the client was known; the runner logs the finished
        # event from them, so rewrite them or that event loses its attribution (review r2 P3-8).
        cmd_path = os.path.join(d, "cmd.json")
        with open(cmd_path, encoding="utf-8") as f:
            spec = json.load(f)
        spec["event"] = _event_fields(meta)
        _write_json(cmd_path, spec)
        if mode_note:
            meta["permission_mode_note"] = mode_note
        if launch_warning:
            meta["launch_warning"] = launch_warning
        if local:
            meta["local"] = local
        if reviewing:
            meta["exclude_models"] = avoid        # what the child's requests avoid (x-cortados-avoid-model), #95
            if review.get("review_of"):
                meta["review_of"] = review["review_of"]
        if office.get("title"):
            meta["title"] = launch_red.text(office["title"])
        meta[META_TEXT_MARK] = True             # every caller text above was redacted or refused with launch_red
        _write_json(os.path.join(d, "meta.json"), meta)   # before the spawn: the runner's export reads these
        if os.path.exists(os.path.join(d, "cancelled")):
            # Cancelled while this start ran (review r2, P2: a start paused between its mkdir and here, past
            # META_GRACE_S, read as failed but cancel marks its dir anyway): checked immediately before the launch,
            # and the runner checks it again before spawning the child and while it runs. Nothing is launched.
            raise _CancelledBeforeLaunch()
        progress["launched"] = "maybe"         # the spawn itself: a failure inside it may leave a runner behind
        if launchd:
            # chrome: the allowlisted login env (no credential) rides in the plist; routed: nothing does (_prepare
            # wrote it to RUNNER_ENV_FILE and the runner loads it).
            _launch_launchd(d, env if login else {})
        else:
            with open(os.path.join(d, "runner.log"), "ab") as rlog:
                runner = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--run", d,
                                           "--lock-fd", str(lock_fd)],
                                          cwd=d, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=rlog, start_new_session=True, pass_fds=(lock_fd,))
    except BaseException as exc:
        if lock_fd is not None:
            os.close(lock_fd)
        if isinstance(exc, _CancelledBeforeLaunch):
            # The dir STAYS, recorded as cancelled (a repeated start of this id must find it and launch nothing), as
            # does the parent's child record (its cascade reads it as cancelled).
            _finish_cancelled_before_launch(d, meta)
            raise TaskError(f"start_task: task {task_id} was cancelled before it launched; nothing was started"
                            ) from None
        if isinstance(exc, LaunchUncertain):
            # launchd may have loaded the job and started the runner: the record stays (meta.json and launchd.json are
            # written), so task_status follows it (a runner that never appears fails it after META_GRACE_S) and
            # cancel_task boots it out. Deleting it would leave a possibly running task untrackable, and a retry
            # would run the work twice.
            progress.update(launched="yes", task_id=task_id)
            log_event("started", **_event_fields(meta), launch_uncertain=exc.kind)
            raise StartFailed(exc.kind, _start_where(), "yes", task_id) from None
        # Failure before or in the spawn, with nothing left running: roll back completely (a half-made dir would list
        # forever and could hold a token-bearing settings file). A runner Popen did return is ours to stop first.
        if runner is not None and not _abort_runner(runner, d):
            progress.update(launched="yes", task_id=task_id)
            raise StartFailed("ChildStopUnconfirmed", _start_where(), "yes", task_id) from None
        shutil.rmtree(d, ignore_errors=True)
        _unrecord_child(caller, task_id)
        progress.pop("recorded", None)
        if isinstance(exc, OSError):
            raise TaskError(f"could not start the child task ({type(exc).__name__}: {exc})") from None
        raise
    progress.update(launched="yes", task_id=task_id)
    if lock_fd is not None:
        os.close(lock_fd)                       # our copy only; the runner's inherited fd keeps the lock
    try:
        current = _read_json(os.path.join(d, "meta.json")) or {}
        meta = {**meta, **current}  # preserve fields a fast launchd runner wrote after bootstrap, especially its pid
        if runner is not None:
            meta["runner_pid"] = runner.pid
        meta["event_log_error"] = log_event("started", **_event_fields(meta))
        _write_json(os.path.join(d, "meta.json"), meta)
    except BaseException as exc:
        # Post-spawn failure: a runner (and maybe claude) is live. Stop and reap them before deleting the dir, so no
        # task keeps running undiscoverable.
        # Only a confirmed stop deletes the record; otherwise it is kept, so the task stays trackable and
        # cancellable. The reply names the exception TYPE only: its text may quote record content (#94).
        if runner is not None:
            if not _abort_runner(runner, d):
                raise StartFailed("ChildStopUnconfirmed", _start_where(), "yes", task_id) from None
        else:
            _launchd_bootout(d)
            if not _launchd_gone(d):
                raise StartFailed("LaunchdBootoutFailed", _start_where(), "yes", task_id) from None
        shutil.rmtree(d, ignore_errors=True)
        _unrecord_child(caller, task_id)
        progress.pop("recorded", None)
        raise TaskError(f"child task bookkeeping failed after spawn; the task was stopped ({type(exc).__name__})"
                        ) from None
    if runner is not None:
        _REAP[task_id] = runner
    out = {"task_id": task_id, "state": "running", "dir": d, "permission_mode": permission_mode, "host": target.name,
           "launch": "launchd" if launchd else "spawn", "watch_command": watch_command(task_id),
           # the orchestrator the task is recorded under (an Office tag, "grokbot" or None): the pulse pane of the session
           # that called start_task reads it from this result, so a task recorded under the tag the cortados-route
           # server started with (before a /clear or a resume) is still found by that session (#127)
           "origin_session": org["origin_session"]}
    _nesting_fields(out, task_id, depth, delegate, caller)
    if meta.get("stack"):
        out["stack"] = meta["stack"]
        if not meta["stack"].get("mode_confirmed"):
            out.setdefault("warnings", []).append(
                f"CortadOS Stack mode '{meta['stack']['mode']}' is set in the child's env (CSTACK_MODE / PACK_MODE), but "
                "the pinned Stack's resolver does not confirm it implements that mode; a Stack without log mode "
                "enforces (docs/STACK.md)")
    if ws_spec is not None:
        out["workspace"] = {"kind": ws_spec["kind"], "path": os.path.join(target.root, "active", task_id),
                            **({"repo": ws_spec["name"], "branch": ws_spec.get("branch") or workspaces.TASK_BRANCH_PREFIX + task_id}
                               if ws_spec["kind"] == "repo" else {})}
    else:
        out["cwd"] = cwd
    if login:
        out.update(lane=LOGIN_LANE, model=login, chrome_queue="chrome tasks run one at a time on this host; this one "
                   "waits for the Chrome lock while another browser task runs (task_status shows phase 'queued')")
    if local:
        out["local"] = local
    if reviewing:
        out["exclude_models"] = avoid
        if review.get("review_of"):
            out["review_of"] = review["review_of"]
        if not avoid:
            out.setdefault("warnings", []).append(
                f"review_of: task {review.get('review_of')} has no recorded builder model, so nothing is avoided")
        if review_note:
            out.setdefault("warnings", []).append(review_note)
    if mode_note:
        out["permission_mode_note"] = mode_note
    if launch_warning:
        out["warnings"] = [launch_warning] + out.get("warnings", [])
    if prune_errors:
        out["prune_errors"] = prune_errors[:20]     # bounded: it goes into a tool result
    return out


def _launch_launchd(d: str, env: dict) -> None:
    """Start the runner as a one-shot LaunchAgent in the desktop session (gui/<uid>), so the child it spawns (chrome,
    or routed with connectors) runs where Chrome and the unlocked login Keychain are. The plist (0600, in the task
    dir) carries only `env`: a chrome child's allowlisted login env, nothing for a routed child (whose env the runner
    loads from RUNNER_ENV_FILE and the settings file). It is bootstrapped by path; launchd forgets it at logout/reboot and we boot it out when the task
    is final (_launchd_bootout). Why a LaunchAgent and not a Terminal window or `launchctl asuser`: no TCC
    Automation prompt, no visible window to be closed by someone, and `asuser` needs root."""
    label = LAUNCHD_LABEL_PREFIX + os.path.basename(d)
    domain = f"gui/{os.getuid()}"
    plist = os.path.join(d, "launchd.plist")
    spec = {"Label": label,
            "ProgramArguments": [sys.executable, "-B", str(Path(__file__).resolve()), "--run", d],
            "WorkingDirectory": d,
            **({"EnvironmentVariables": {k: str(v) for k, v in env.items()}} if env else {}),
            "RunAtLoad": True, "KeepAlive": False,
            "StandardOutPath": os.path.join(d, "runner.log"), "StandardErrorPath": os.path.join(d, "runner.log")}
    with open(os.open(plist, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        plistlib.dump(spec, f)
    _write_json(os.path.join(d, LAUNCHD_FILE), {"label": label, "domain": domain, "plist": plist, "booted_out": False})
    try:
        r = subprocess.run([LAUNCHCTL, "bootstrap", domain, plist], capture_output=True, text=True,
                           timeout=LAUNCHCTL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        # Killed while waiting for launchd's answer: the request may already have loaded the job (RunAtLoad starts
        # the runner at once). Not "not started": start() keeps the record and reports the task id.
        raise LaunchUncertain("LaunchctlTimeout") from None
    except OSError:
        raise                                   # launchctl could not be run at all: nothing was sent to launchd
    except Exception as exc:
        # After launchctl ran (e.g. its output did not decode): it may have loaded the job.
        raise LaunchUncertain(type(exc).__name__) from None
    # A definite answer: a non-zero exit is launchd refusing the job before loading it, so nothing runs.
    if r.returncode != 0:
        raise TaskError(f"could not start the task in the desktop session (launchctl bootstrap {domain} exited "
                        f"{r.returncode}: {(r.stderr or r.stdout).strip()[-300:]}); is a user logged in to the desktop "
                        "of this execution host?")


LAUNCHCTL_NO_SUCH_SERVICE = 113        # launchctl's exit status for "Could not find specified service"


def _launchd_bootout(d: str) -> str:
    """Unload a task's one-shot job once it is final (or when a start failed after bootstrap). Idempotent; a job that
    launchd no longer knows is fine. Returns what happened (recorded in launchd.json). `booted_out` is persisted only
    once the job is confirmed gone (bootout succeeded, or `launchctl print` no longer finds the label): after a failed
    bootout the job may still be loaded, so a later status, cancel or cleanup tries again."""
    rec = _read_json(os.path.join(d, LAUNCHD_FILE))
    if not isinstance(rec, dict) or rec.get("booted_out"):
        return "not a launchd task" if not isinstance(rec, dict) else "already booted out"
    gone = False
    try:
        target = f"{rec['domain']}/{rec['label']}"
        r = subprocess.run([LAUNCHCTL, "bootout", target], capture_output=True, text=True, timeout=LAUNCHCTL_TIMEOUT_S)
        if r.returncode == 0:
            note, gone = "booted out", True
        else:
            note = f"launchctl bootout exited {r.returncode}: {(r.stderr or '').strip()[-200:]}"
            p = subprocess.run([LAUNCHCTL, "print", target], capture_output=True, text=True,
                               timeout=LAUNCHCTL_TIMEOUT_S)
            if p.returncode == LAUNCHCTL_NO_SUCH_SERVICE:
                note, gone = "not loaded (launchd no longer knows the job)", True
            else:
                note += "; the job may still be loaded"
    except (OSError, subprocess.TimeoutExpired, KeyError) as exc:
        note = f"launchctl bootout failed: {type(exc).__name__}; the job may still be loaded"
    rec.update(booted_out=gone, bootout_note=note)
    _write_json(os.path.join(d, LAUNCHD_FILE), rec)
    return note


def _launchd_gone(d: str) -> bool:
    """Whether the task's launchd job is confirmed unloaded (as recorded by _launchd_bootout)."""
    rec = _read_json(os.path.join(d, LAUNCHD_FILE))
    return isinstance(rec, dict) and rec.get("booted_out") is True


# _stop_recorded_child notes that leave the child possibly running (its identity could not be checked, so no signal)
CHILD_STOP_UNCONFIRMED = ("start time unknown",)


def _abort_runner(runner, d: str) -> bool:
    """Stop a runner this process just started: SIGTERM (it stops claude's group itself), then SIGKILL it and claude's
    recorded group if it does not exit in time. True when the stop is confirmed: the runner is reaped and claude's
    group is gone or was signalled; False when the group was left alone because its identity could not be checked."""
    try:
        runner.terminate()
        runner.wait(timeout=KILL_GRACE_S + 10)
    except subprocess.TimeoutExpired:
        runner.kill()
        runner.wait()
    return not _stop_recorded_child(d, 0).startswith(CHILD_STOP_UNCONFIRMED)


def requeue_spec(requeue=True, environ=None) -> dict:
    """The re-queue schedule the runner follows (#166 stage C, §4.4), decided at start and written into cmd.json:
    enabled unless the start opted out (`requeue: false`) or the host's CORTADOS_CHILD_REQUEUE is `off`; the module's
    delays, jitter, attempt cap and minimum time left. Read from here only, so a test's shorter schedule reaches the
    spawned runner through the spec and nothing in the runner's environment is consulted."""
    environ = os.environ if environ is None else environ
    off = (environ.get(REQUEUE_ENV) or "").strip().lower() == "off"
    return {"enabled": bool(requeue) and not off, "delays_s": [float(x) for x in REQUEUE_DELAYS_S],
            "jitter": float(REQUEUE_JITTER), "max_attempts": int(REQUEUE_MAX_ATTEMPTS),
            "min_remaining_s": float(REQUEUE_MIN_REMAINING_S)}


def _run_spec(cwd, max_s, meta, workspace=None, ws_root=None, launchd=False, chrome=False, requeue=True) -> dict:
    """cmd.json: what the runner needs. cwd is None until the runner prepares the workspace (it then fills it in)."""
    return {"cwd": cwd, "max_s": max_s, "max_s_env": SUB_MAX_S_ENV if meta.get("delegate") else MAX_S_ENV,
            "grace_s": KILL_GRACE_S, "event": _event_fields(meta),
            "started_at": meta["started_at"], "workspace": workspace, "workspace_root": ws_root,
            "launchd": launchd, "chrome": chrome,
            "chrome_lock": os.path.join(tasks_dir(), CHROME_LOCK) if chrome else None,
            "requeue": requeue_spec(requeue)}


def _prepare(d, task_id, task, cwd, orchestrator, permission_mode, tools, provider_url, token_file, red, chrome, max_s,
             exe, selected=None, login=None, office=None, workspace=None, ws_root=None, host_name=None, launchd=False,
             local=None, origin_tag=None, depth=1, delegate=False, stack_plan=None, title=None, avoid_models=None,
             requeue=True):
    """Everything before the spawn: settings, prompt, cmd.json, meta.json. `stack_plan` (stack.prepare, #133): the
    CortadOS Stack bundle's hooks are merged after ours, its env and files added; None leaves both as they were. Returns (meta, env, cmd). `origin_tag`: the
    task's orchestrator (clean_origin's origin_session), sent as x-cortados-origin on the child's routed requests.
    `depth` / `delegate` (check_depth): recorded in meta.json, the record caller_identity reads; a sub-orchestrator gets
    SUB_ORCHESTRATOR_DIRECTIVE and the cortados-route server."""
    os.chmod(d, 0o700)                          # mkdir's mode is masked by umask; the launcher verifies exactly 0700
    if login:
        meta, env, cmd = _prepare_login(d, task_id, task, cwd, orchestrator, permission_mode, tools, red, max_s, exe,
                                        login, office, workspace, ws_root, host_name, launchd, depth, requeue=requeue)
        return meta, env, cmd
    # `--orchestrator-band any`: a child's main loop keeps S1's free routing (the launcher's default R3 window is for
    # the owner's own routed session; windowing child tasks would be a separate decision).
    launch = ["--orchestrator", orchestrator, "--orchestrator-band", "any", "--provider-url", provider_url,
              "--settings-dir", d, "--run-id", task_id, "--steer-dir", d]   # steering hook (docs/STEER-TASK.md)
    if token_file:
        launch += ["--token-file", token_file]
    for k, v in (office or {}).items():         # validated by office_tags; session.py checks them again
        launch += ["--office-header", f"{_OFFICE_HEADER_OF[k]}: {v}"]
    if local:                                   # validated by _start; session.py checks it again
        launch += ["--local", local]
    for m in avoid_models or ():                # #95: avoid_list checked them; session.avoid_header_value again
        launch += ["--avoid-model", m]
    if cwd:                                     # the boundary hook's interpreter and script must lie outside it
        launch += ["--project-dir", cwd]
    if isinstance(origin_tag, str) and ORIGIN_SESSION_RE.fullmatch(origin_tag):
        launch += ["--office-header", f"{ORIGIN_HEADER}: {origin_tag}"]
    # Never the whole-session ORCHESTRATOR directive or its delegation gate, whatever the orchestrator: a child is the
    # delegate and does the work itself (CHILD_DIRECTIVE). A pinned orchestrator only pins the child's main model; its
    # native subagents are still routed by S1 (CLAUDE_CODE_SUBAGENT_MODEL).
    launch += ["--no-delegate-directive", "--no-gate"]
    # Tool search off (#117): the child's opening request declares every MCP tool, so the provider's backend has them.
    # Bounded by the provider's tool-schema budget (server.TOOL_SCHEMA_BUDGET_BYTES, on the real serialized size),
    # which also covers the host's own MCP servers a child without connectors inherits.
    launch.append("--eager-tools")
    # --permission-prompts none: nobody is there to answer, so anything that would prompt is denied deterministically
    # (as s1/outcome/agents.py runs its headless claude).
    # stream-json (which -p only allows with --verbose): every event, not only the result record, so status can say
    # which tools the child really used, what it wrote where, and which permission mode it actually ran in (a
    # system event names it, also when Claude Code leaves the requested mode).
    extra = ["-p", "--output-format", "stream-json", "--verbose", "--permission-mode", permission_mode,
             "--permission-prompts", "none"]
    if tools:
        extra += ["--allowedTools", ",".join(tools)]
    # Opt-in per task, enforced both ways: --chrome when asked (the child acts in the user's real, signed-in Chrome, in
    # its own tab group), else an explicit --no-chrome, so a claudeInChromeDefaultEnabled setting cannot turn it on.
    extra.append("--chrome" if chrome else "--no-chrome")
    conn, conn_note = None, None
    if selected:
        # Only the named servers, in a private file (session-*.json: removed with the settings when the child exits,
        # since server entries may carry their own credentials).
        conn = os.path.join(d, "session-connectors.json")
        servers = {**selected, ROUTE_SERVER: route_server_entry(provider_url, token_file)}
        with open(os.open(conn, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": servers}, f)
        # --strict-mcp-config (#117): only the selected connectors load, not also the execution host's own Claude Code
        # MCP servers (user, project and plugin ones), which would add schemas the selection never chose. The one
        # exception is cortados-route, added back explicitly (round 4): its local_switch tool IS allowed inside a child
        # (subagent_mcp.py docstring); its start_task and route_task follow the caller's depth record (caller_identity).
        extra += ["--strict-mcp-config", "--mcp-config", conn]
    else:
        conn_note = ("no connectors selected; the child has the user's Claude Code MCP servers only (bounded by the "
                     "provider's tool-schema budget)\n")
        if delegate:
            # A sub-orchestrator must have cortados-route whatever the host's own MCP config holds: added to (not
            # instead of) the host's servers. Its start_task decides by the process tree (caller_identity), not by
            # this entry's env.
            conn = os.path.join(d, "session-connectors.json")
            with open(os.open(conn, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
                json.dump({"mcpServers": {ROUTE_SERVER: route_server_entry(provider_url, token_file)}}, f)
            extra += ["--mcp-config", conn]
            conn_note = ("no connectors selected; the sub-orchestrator has the user's Claude Code MCP servers plus "
                         "cortados-route\n")
    # No Stack variable is ever inherited (a Stack-run sub-orchestrator's role, bundle and state dir stay its own, #133);
    # a child whose parent ran without the Stack has none, so its env is unchanged.
    base = stack.strip_env({k: v for k, v in os.environ.items() if k not in STRIP_ENV})
    extra_hooks = stack.hook_events(stack_plan["bundle"]) if stack_plan else None
    try:
        _args, env, cmd = session.prepare(launch + ["--"] + extra, base, MANAGED_DIRS,
                                          **({"extra_hooks": extra_hooks} if stack_plan else {}))
    except session.SessionError as exc:
        raise TaskError(f"cannot prepare the child session: {exc}") from None
    if stack_plan:
        # the task file's goal is the prompt as redacted with the launch credentials (prompt.txt is redacted later)
        try:
            env.update(stack.materialize(stack_plan, d, task_id, title, red.text(task)))
        except stack.StackError as exc:
            raise TaskError(f"start_task refused: {exc}") from None
    cmd[0] = exe
    _add_child_directive(cmd, SUB_ORCHESTRATOR_DIRECTIVE if delegate else CHILD_DIRECTIVE)
    env[NESTED_ENV] = "1"
    _set_task_env(env, task_id, depth, delegate)
    # Fingerprints (sha256, never the secrets) of the credentials this child runs with: if the runner dies before it
    # redacts the logs, they may be shown later only when today's credentials provably cover all of these.
    launch_fps = credential_fingerprints(launch_tokens(env))
    env_file = _write_runner_env(d, env, cmd) if launchd else None
    if conn_note:
        with open(os.path.join(d, "runner.log"), "a", encoding="utf-8") as f:
            f.write(conn_note)
    with open(os.open(os.path.join(d, "prompt.txt"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w",
              encoding="utf-8") as f:
        f.write(task)
    meta = {"task_id": task_id, "cwd": cwd, "orchestrator": orchestrator, "permission_mode": permission_mode,
            "allowed_tools": tools, "task_chars": len(task), "task_preview": red.text(task.strip())[:200],   # redact, THEN slice
            "started_at": time.time(), "connectors": sorted(selected) if selected else [],
            "chrome": chrome, "max_s": max_s, "runner_pid": None, "cred_fingerprints": launch_fps,
            "host": host_name, "launch": "launchd" if launchd else "spawn", "depth": depth, "delegate": bool(delegate),
            "steer": True,                      # its settings carry the steering hook: steer() may queue notes for it
            "workspace": {"kind": workspace["kind"], "repo": workspace.get("name"), "branch": workspace.get("branch")} if workspace else None,
            # argv carries only the model, settings path and flags; the token lives in the 0600 settings file and env.
            "argv": cmd[1:], **({"office": office} if office else {}),
            **({"stack": stack_plan["record"]} if stack_plan else {})}
    meta["requeue"] = requeue_spec(requeue)["enabled"]   # #166 stage C: whether the runner may re-queue it (status shows it)
    _write_json(os.path.join(d, "cmd.json"), {"argv": cmd, **_run_spec(cwd, max_s, meta, workspace, ws_root, launchd, chrome,
                                                                       requeue),
                                              **({"env_file": env_file} if env_file else {})})
    _write_json(os.path.join(d, "meta.json"), meta)    # before Popen: a task dir always has its meta
    return meta, env, cmd


def _settings_path(cmd: list) -> str:
    return cmd[cmd.index("--settings") + 1]


def _write_runner_env(d: str, env: dict, cmd: list) -> str:
    """A routed launchd runner's env, minus what the 0600 settings file already holds (the runner merges that back):
    a variable the settings file sets is dropped, and a LAUNCH_TOKEN_KEYS variable that equals the provider token is
    recorded by name only. So no copy of the provider token is written here, and nothing at all goes in the plist."""
    with open(_settings_path(cmd), encoding="utf-8") as f:
        senv = json.load(f).get("env") or {}
    token = senv.get("ANTHROPIC_AUTH_TOKEN") or ""
    from_token = sorted(k for k in LAUNCH_TOKEN_KEYS if k not in senv and token and env.get(k) == token)
    base = {k: str(v) for k, v in env.items() if k not in senv and k not in from_token}
    path = os.path.join(d, RUNNER_ENV_FILE)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        json.dump({"env": base, "from_settings_token": from_token}, f)
    return path


def _private_json(path: str):
    """A 0600 JSON file of this user (not a symlink), or TaskError."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise TaskError(f"cannot open {os.path.basename(path)}: {type(exc).__name__}") from None
    with open(fd, encoding="utf-8") as f:
        st = os.fstat(f.fileno())
        if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise TaskError(f"{os.path.basename(path)} is not a private 0600 file of this user")
        return json.load(f)


def _load_runner_env(spec: dict) -> None:
    """In a routed launchd runner, before anything reads the environment: make os.environ exactly the env the spawned
    runner would have inherited (RUNNER_ENV_FILE + the settings file's env), so the child and the redaction see it."""
    rec = _private_json(spec["env_file"])
    senv = _private_json(_settings_path(spec["argv"])).get("env") or {}
    env = dict(rec.get("env") or {})
    env.update({k: str(v) for k, v in senv.items()})
    for k in rec.get("from_settings_token") or ():
        if k in LAUNCH_TOKEN_KEYS:
            env[k] = str(senv.get("ANTHROPIC_AUTH_TOKEN", ""))
    os.environ.clear()
    os.environ.update(env)


def _prepare_login(d, task_id, task, cwd, orchestrator, permission_mode, tools, red, max_s, exe, model, office=None,
                   workspace=None, ws_root=None, host_name=None, launchd=False, depth=1, requeue=True):
    """chrome: true. No launcher, no --settings provider file, no provider env: claude on the user's own login."""
    cmd = [exe, "--model", model, "-p", "--output-format", "stream-json", "--verbose", "--permission-mode",
           permission_mode, "--permission-prompts", "none"]
    if tools:
        cmd += ["--allowedTools", ",".join(tools)]
    # Only the routed-subagents plugin switch: no env, no secret (it would route this session's subagents through the
    # provider, which a login session neither has nor should reach).
    # named session-*.json so _remove_settings deletes it like the routed child's file when the child exits
    settings = os.path.join(d, "session-login.json")
    try:
        steer_hooks = session.steer_hook_entries(d, cwd)    # the steering hook, as a routed child's (docs/STEER-TASK.md)
    except session.SessionError as exc:
        raise TaskError(f"cannot prepare the child session: {exc}") from None
    with open(os.open(settings, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        json.dump({"enabledPlugins": {session.PLUGIN_ID: False}, "hooks": steer_hooks}, f)
    cmd += ["--settings", settings, "--disallowedTools", ",".join(CHROME_DISALLOWED_TOOLS), "--chrome",
            "--append-system-prompt", CHILD_DIRECTIVE + "\n\n" + CHROME_DIRECTIVE]
    env = login_env(os.environ)
    env[NESTED_ENV] = "1"
    _set_task_env(env, task_id, depth, False)
    launch_fps = credential_fingerprints(launch_tokens(env))   # the allowlist admits none, so this is []
    with open(os.open(os.path.join(d, "prompt.txt"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w",
              encoding="utf-8") as f:
        f.write(task)
    meta = {"task_id": task_id, "cwd": cwd, "orchestrator": orchestrator, "permission_mode": permission_mode,
            "allowed_tools": tools, "task_chars": len(task), "task_preview": red.text(task.strip())[:200],
            "started_at": time.time(), "connectors": [], "chrome": True, "lane": LOGIN_LANE, "model": model,
            # Login-mode children never route through CortadOS, so carry no Office identity into lifecycle events.
            "max_s": max_s, "runner_pid": None, "cred_fingerprints": launch_fps, "argv": cmd[1:],
            "host": host_name, "launch": "launchd" if launchd else "spawn", "depth": depth, "delegate": False,
            "steer": True,
            "workspace": {"kind": workspace["kind"], "repo": workspace.get("name"), "branch": workspace.get("branch")} if workspace else None}
    meta["requeue"] = requeue_spec(requeue)["enabled"]   # #166 stage C: chrome children follow the same policy
    _write_json(os.path.join(d, "cmd.json"), {"argv": cmd, **_run_spec(cwd, max_s, meta, workspace, ws_root, launchd, True,
                                                                       requeue)})
    _write_json(os.path.join(d, "meta.json"), meta)
    return meta, env, cmd


def _set_task_env(env: dict, task_id: str, depth: int, delegate: bool) -> None:
    """The child's own id (TASK_ID_ENV: a claim caller_identity checks against this host's records) and, for reading
    only, its depth and sub-orchestrator flag. Nothing decides on these: the process tree does."""
    env[TASK_ID_ENV] = task_id
    env[TASK_DEPTH_ENV] = str(depth)
    if delegate:
        env[TASK_DELEGATE_ENV] = "1"
    else:
        env.pop(TASK_DELEGATE_ENV, None)        # never inherited from a sub-orchestrator by its workers


def _add_child_directive(cmd: list, directive: str = CHILD_DIRECTIVE) -> None:
    """Append CHILD_DIRECTIVE to the system prompt, LAST. Order: claude's own prompt, then CLAUDE.md, then the
    --append-system-prompt text; within that text a pinned orchestrator's whole-session directive comes first and the
    child directive after it, so the child directive is the final word. One flag only: the launcher's value is
    extended rather than a second --append-system-prompt added (whether a repeated flag concatenates or replaces is
    not documented)."""
    if "--append-system-prompt" in cmd:
        i = cmd.index("--append-system-prompt") + 1
        cmd[i] = cmd[i] + "\n\n" + directive
    else:
        cmd += ["--append-system-prompt", directive]


def _event_fields(meta: dict) -> dict:
    out = {k: meta.get(k) for k in ("task_id", "cwd", "orchestrator", "permission_mode", "chrome")}
    if meta.get("client"):
        out["client"] = meta["client"]
    if meta.get("lane"):
        out.update(lane=meta["lane"], model=meta.get("model"))
    if meta.get("host"):
        out["host"] = meta["host"]                  # the execution host's name slug (exec_hosts), for the live view
    # Office fields (title, session tag, project, device): metadata the view shows, never the prompt.
    for k, v in (meta.get("office") or {}).items():
        out[k] = v
    # The main session that started the task (clean_origin): which orchestrator's work this is, for the live view.
    for k, v in clean_origin_meta(meta.get("origin")).items():
        out[k] = v
    if meta.get("origin_via") == "parent" and out.get("origin_session"):
        out["origin_via"] = "parent"
    # The task that started this one (#91), so the live view can nest it under its parent in the orchestrator tree.
    parent = meta.get("parent_task_id")
    if isinstance(parent, str) and TASK_ID_RE.fullmatch(parent):
        out["parent_task_id"] = parent
    if isinstance(meta.get("stack"), dict):
        out["stack"] = stack_summary(meta["stack"])     # the CortadOS Stack bundle the task ran under (#133)
    return out


def stack_summary(rec) -> dict | None:
    """A task's CortadOS Stack record for events, list rows and the run export: everything but the overlay's path
    (its sha256 stays), so no host path leaves meta.json and task_status, and without the task-file fields (#161: the
    acceptance commands and path lists stay in meta.json and task_status; every event and export row would repeat them)."""
    if not isinstance(rec, dict):
        return None
    return {k: v for k, v in rec.items() if k != "overlay" and k not in stack.TASK_FIELDS}


def parent_origin(root: str, parent_id) -> dict:
    """The parent task's recorded origin ({origin_session, ...}, valid fields only) from its meta.json, or its remote
    stub's, in this machine's tasks dir `root`; {} when the parent is unknown here or recorded no origin. Read-only."""
    if not isinstance(parent_id, str) or not TASK_ID_RE.fullmatch(parent_id):
        return {}
    d = os.path.join(root, parent_id)
    for name in ("meta.json", REMOTE_STUB):
        try:
            rec = _read_json(os.path.join(d, name))
        except Exception:                           # unreadable: no origin to inherit, never a failed start
            continue
        o = clean_origin_meta(rec.get("origin")) if isinstance(rec, dict) else {}
        if o.get("origin_session"):
            return o
    return {}


def clean_origin_meta(rec) -> dict:
    """meta.json's `origin` re-checked (the record is a file): its valid origin_* fields, None ones dropped."""
    r = rec if isinstance(rec, dict) else {}
    o = clean_origin({"session": r.get("origin_session"), "project": r.get("origin_project"),
                      "device": r.get("origin_device"), "machine": r.get("origin_machine")})
    return {k: v for k, v in o.items() if v}


_REAP: dict = {}    # Popen handles of runners this server started: polled so an exited runner is reaped, not a zombie


def _lock_held(d: str, name: str = "runner.lock"):
    """True if a live process holds <d>/<name> (the runner's lock, or a requester's START_LOCK), False if not (the
    lock was acquirable), None if there is no lock file. The probe takes the lock for an instant only."""
    try:
        fd = os.open(os.path.join(d, name), os.O_RDWR)
    except FileNotFoundError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)                            # closing releases a lock we took
    return False


def _is_our_runner(pid, d: str) -> bool:
    """The process `pid` is this task's runner: its command line names `--run <d>`. Checked with the lock before any
    signal, so a reused pid (after a reboot or SIGKILL) is never signalled."""
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        cmdline = subprocess.run([PS, "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                                 timeout=PS_TIMEOUT_S).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return f"--run {d} " in cmdline + " "


def _state(d: str):
    """(state, meta, result) where state is running / succeeded / failed / cancelled."""
    tid = os.path.basename(d)
    if tid in _REAP and _REAP[tid].poll() is not None:
        _REAP.pop(tid, None)
    stub = _stub(d)
    if stub:
        return "remote", stub, None             # lives on another execution host; callers ask there
    meta = _read_json(os.path.join(d, "meta.json"))
    res = _read_json(os.path.join(d, "result.json"))
    if res is None and meta is None:
        if time.time() - os.path.getmtime(d) < META_GRACE_S:
            return "running", {}, None          # start() is between mkdir and writing meta.json
        return "failed", {}, {"error": "the task never started (no meta.json)"}
    meta = meta or {}
    if res is None:
        res = _recover(d, meta)
        if res is None:
            return "running", meta, None
    if meta.get("launch") == "launchd":
        _launchd_bootout(d)                     # final: the one-shot job is unloaded (idempotent)
    return classify(res), meta, res


def classify(res: dict) -> str:
    """Final state from a result record. Cancel, timeout and any recorded error override the exit status: a child
    that exits 0 on the SIGTERM sent at its timeout did not succeed."""
    if res.get("cancelled"):
        return "cancelled"
    if res.get("timed_out") or res.get("error") or res.get("output_error") or res.get("redact_error"):
        return "failed"
    act = res.get("activity")
    if isinstance(act, dict) and act.get("browser_disconnected"):
        # The browser tools answered that no extension was connected: the browser work did not happen, so a clean
        # exit and a confident result record do not make this a success (read from the tool results, not the text).
        return "failed"
    # Success needs exit 0 AND a valid claude result record that says it is not an error (parse_output's rules):
    # empty stdout, malformed JSON, a scalar or a record of the wrong shape is a failure, not a quiet success.
    out = res.get("output")
    if result_error(out, act) is not None:
        # The record is an error, or its text is one (an "API Error: ..." the CLI printed as the result, #97, with
        # the stream showing it was the CLI's own message): the child's last request failed, whatever is_error and
        # the exit status say.
        return "failed"
    if blocked_cause(res) is not None:
        # #166 §3.1: the denied calls mean the work was not done (the classifier gave no verdict, gave a policy
        # verdict, or the mode refused every call): read from the stream, never from the result text
        return "blocked"
    if (res.get("exit_code") == 0 and isinstance(out, dict) and out.get("type") == "result"
            and out.get("is_error") is False and isinstance(out.get("result"), str)):
        return "succeeded"
    return "failed"


def blocked_cause(res: dict):
    """Why a result record's denials mean its work was not done (#166, docs/proposals/166-BLOCKED-STATE.md §3.1), or
    None: `policy` when any denial is a classifier verdict (the owner must see it, whatever else was denied), else
    `classifier_unavailable` when any denial got no verdict (the synthetic stopped_by_permission_check entry included),
    else `mode` when EVERY tool call was denied by the permission mode (the #140 case; a partial mode denial is a
    warning, as before). `other` denials alone never block: they are reported, warned about and logged. Read on any
    record, also one whose state is failed or cancelled (classify's precedence): the cause is still worth recording.
    Only the LAST attempt's denials count (#166 stage C, §3.1 / §4.3: a resumed attempt that was not denied is not
    blocked by the one before it); a record without attempts (an older runner's) is one attempt. A single-attempt
    record's own denials may be capped on disk: last_attempt_denial_counts preserves the last attempt before
    capping, including a clean last attempt. Older single-attempt records use denial_counts; older multi-attempt
    records use their attempt-tagged denials (status rebuilds a bounded old projection from its retained stream)."""
    act = res.get("activity") if isinstance(res, dict) else None
    if not isinstance(act, dict) or not isinstance(act.get("denials"), list):
        return None
    last = act.get("attempt") if isinstance(act.get("attempt"), int) and act["attempt"] >= 1 else 1
    causes = [d.get("cause") for d in act["denials"] if isinstance(d, dict) and d.get("attempt", 1) == last]
    counts = act.get("last_attempt_denial_counts")
    if not isinstance(counts, dict):
        counts = (act.get("denial_counts") if last == 1 else None) or denial_counts(
            [d for d in act["denials"] if isinstance(d, dict) and d.get("attempt", 1) == last])
    by_cause = counts.get("by_cause") if isinstance(counts, dict) else {}
    extra = {c for c, n in (by_cause or {}).items() if isinstance(n, int) and n > 0}
    if not causes and not extra:
        return None
    if "policy" in causes or "policy" in extra:
        return "policy"
    if "classifier_unavailable" in causes or "classifier_unavailable" in extra:
        return "classifier_unavailable"
    calls = act.get("attempt_tool_calls")
    if not (isinstance(calls, int) and not isinstance(calls, bool)):
        uses = act.get("tool_uses") if isinstance(act.get("tool_uses"), dict) else {}
        calls = sum(n for n in uses.values() if isinstance(n, int) and n > 0)
    if calls and extra == {"mode"} and by_cause.get("mode", 0) >= calls:
        return "mode"
    return None


def _blocked_fields(res) -> dict:
    """The #166 fields a row with a state carries beside it: blocked_by and needs_owner when the record has a cause
    (recorded by the runner, else read from its denials), plus owner_actions_count when the owner is needed."""
    if not isinstance(res, dict):
        return {}
    cause = res.get("blocked_by") if res.get("blocked_by") in BLOCKED_CAUSES else blocked_cause(res)
    if not cause:
        return {}
    needs = bool(res.get("needs_owner")) if "needs_owner" in res else cause == "policy"
    out = {"blocked_by": cause, "needs_owner": needs}
    if needs:
        out["owner_actions_count"] = len(res["owner_actions"]) if isinstance(res.get("owner_actions"), list) else 0
    return out


def _requeue_wait_record(d: str):
    """The runner's REQUEUE_FILE while it waits to retry (#166 stage C), as a dict, or None (absent, unreadable or not
    a record). Read-only; never raises."""
    try:
        rq = _read_json(os.path.join(d, REQUEUE_FILE))
    except (TaskError, OSError, ValueError):
        return None
    return rq if isinstance(rq, dict) and isinstance(rq.get("attempt"), int) else None


def requeue_phase(rq: dict) -> str:
    """The §3.3 phase string of a re-queued task: fixed per attempt (the epoch is the wait's end), so the watch's stall
    fingerprint changes once per attempt and never while one wait runs."""
    return (f"requeued: retry {rq.get('attempt')} of {rq.get('attempts_max', REQUEUE_MAX_ATTEMPTS)} at {rq.get('next_at')} "
            f"(auto-mode classifier unavailable: {rq.get('denied', 0)} call(s) denied)")


def _recover(d: str, meta: dict):
    """No result.json yet: None while the task runs, else the result of a runner that died without writing one. The
    whole check-and-write runs holding the task lock, so it is serialized against the runner and other recoverers."""
    try:
        fd = os.open(os.path.join(d, "runner.lock"), os.O_RDWR)
    except FileNotFoundError:
        if time.time() - meta.get("started_at", 0) < META_GRACE_S:
            return None                         # a task from before the lock existed, still within its start grace
        fd = None
    if fd is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            # Held: by the live runner, or by another recoverer right now; either way, read what is there.
            return _read_json(os.path.join(d, "result.json"))
    try:
        res = _read_json(os.path.join(d, "result.json"))    # recheck under the lock: the runner may just have finished
        if res is not None:
            return res
        # The runner died without writing result.json: its claude group may still be running (stop it before the
        # terminal state is published, or it could never be cancelled), and it never removed the settings file.
        child = _stop_recorded_child(d, RECOVERY_GRACE_S)
        removed = _remove_settings(d)
        try:
            os.unlink(os.path.join(d, REQUEUE_FILE))   # a runner that died in its re-queue wait: no stale phase
        except OSError:
            pass
        if os.path.exists(os.path.join(d, "cancelled")):
            res = {"cancelled": True, "settings_removed": removed, "ended_at": time.time(),
                   "error": "cancelled before the runner recorded a result; no child output"}
        elif fd is None and meta.get("launch") == "launchd":
            res = {"error": f"the desktop-session runner (launchd) did not start within {META_GRACE_S} s; see "
                            "runner.log and `launchctl print gui/<uid>/" + LAUNCHD_LABEL_PREFIX + os.path.basename(d) + "`",
                   "settings_removed": removed, "ended_at": time.time()}
        else:
            res = {"error": "the runner exited without recording a result (killed or crashed); see runner.log",
                   "settings_removed": removed, "ended_at": time.time()}
        res["child_cleanup"] = child
        if meta.get("delegate"):
            _children_report(d, res)            # a failed sub-orchestrator: its workers are cancelled (owner default)
        res["logs_unredacted"] = True           # the runner never redacted them; see status()
        res["workspace"] = _settle_workspace(d)  # the child is stopped: its folder is archived or held, never left behind
        # Its run export waits for the logs: status() exports it once it may release them (_release_recovered_logs),
        # prune() with the logs withheld if that never happens before the dir would be deleted.
        res["export"] = {"ok": False, "at": round(time.time(), 3), "error": EXPORT_PENDING}
        _write_json(os.path.join(d, "result.json"), res)
        return res
    finally:
        if fd is not None:
            os.close(fd)


def _tail(path: str, n: int, red: "Redactor") -> str:
    """The last ~n characters, redacted: whole tokens are replaced first, then a token fragment at the cut (the read
    may start mid-token) is masked, and only then is the text trimmed."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            start = max(0, size - n)
            f.seek(start)
            text = red.text(f.read().decode("utf-8", "replace"))
    except FileNotFoundError:
        return ""
    return red.leading_fragment(text) if start > 0 else text


def _project_result_activity(d: str, res: dict, cwd, red: "Redactor", policy_inputs=None):
    """Prepare cause/owner fields from the full summary; return the bounded disk activity.
    The full redacted denial list remains in memory for the runner's export (§3.1)."""
    act = res.get("activity")
    if not isinstance(act, dict):
        return act
    inputs = act.pop("policy_inputs", policy_inputs)
    denials = act.get("denials")
    if denials:
        act["denial_counts"] = denial_counts(denials)
    last = act.get("attempt", 1)
    act["last_attempt_denial_counts"] = denial_counts(
        [x for x in denials or [] if isinstance(x, dict) and x.get("attempt", 1) == last])
    cause = blocked_cause(res)
    for key in ("blocked_by", "needs_owner", "owner_actions", "owner_actions_error"):
        res.pop(key, None)
    if cause:
        res["blocked_by"], res["needs_owner"] = cause, cause == "policy"
        try:
            res["owner_actions"] = _owner_actions(d, denials, inputs, cwd, red) if cause == "policy" else []
        except OSError as exc:
            res["owner_actions"] = []
            res["owner_actions_error"] = f"could not write {OWNER_ACTIONS_FILE}: {type(exc).__name__}"
    return {**act, "denials": denials[:MAX_ACTIVITY_PATHS]} if denials else act


def _redact_prompts(d: str, res: dict, red: "Redactor") -> bool:
    """All stored stdin belongs to one redaction boundary, on normal exits and recovery alike."""
    res["prompt_redacted"] = False
    try:
        names = ["prompt.txt"] + sorted(n for n in os.listdir(d) if re.fullmatch(r"prompt-attempt-\d+\.txt", n))
    except OSError as exc:
        res["prompt_redact_error"] = f"could not list prompts: {type(exc).__name__}"
        return False
    ok = True
    for name in names:
        try:
            redact_file(os.path.join(d, name), red)
        except OSError as exc:
            ok = False
            res["prompt_redact_error"] = f"could not redact {name}: {type(exc).__name__}"
    res["prompt_redacted"] = ok
    if ok:
        res.pop("prompt_redact_error", None)
    return ok


def _release_recovered_logs(d: str, meta: dict, res: dict, red: "Redactor") -> bool:
    """A crashed runner left its logs unredacted. They may be shown only after redaction with credentials that
    provably include every launch credential (by fingerprint); then they are redacted on disk and released."""
    # None = an old/odd meta: withhold. [] = the child provably ran with no launch credential (login mode), so nothing
    # needs covering and the logs are released after the usual redaction instead of being withheld forever.
    if not launch_covered(meta, red):
        return False
    stdout = os.path.join(d, "stdout.log")
    structural_error = None
    try:
        unparsed = redact_stream_file(stdout, red)
    except Exception as exc:                    # as in _run: recorded, and the raw pass below still runs
        unparsed, structural_error = 0, f"could not redact stdout.log structurally: {type(exc).__name__}"
    try:
        for name in ("stdout.log", "stderr.log"):
            redact_file(os.path.join(d, name), red)
    except OSError:
        return False
    if not _redact_prompts(d, res, red):
        res["logs_unredacted"] = True
        res["logs_redacted"] = False
        _write_json(os.path.join(d, "result.json"), res)
        return False
    if structural_error:
        res["redact_error"] = structural_error   # the task fails and its logs stay withheld
        _write_json(os.path.join(d, "result.json"), res)
        return False
    if unparsed:
        res["redact_unparsed_lines"] = unparsed
    try:
        res["activity"], n = red.deep_count(summarize_stream(stdout, meta.get("cwd") or d))
        if n:
            res["redact_unparsed_lines"] = res.get("redact_unparsed_lines", 0) + n
    except OSError as exc:
        res["activity_error"] = f"could not read stdout.log: {type(exc).__name__}"
    if "output" in res or res.get("exit_code") == 0 or _attempts_problem(stdout, requeue=res.get("requeue")):
        out, err = _parse_attempt_output(stdout, requeue=res.get("requeue"))
        res.pop("output", None)
        res.pop("output_error", None)
        if out is not None and not err:
            res["output"] = out
        if err:
            res["output_error"] = err
    res["logs_unredacted"] = False
    res["logs_redacted"] = True
    if isinstance(res.get("activity"), dict):
        res["activity"] = _project_result_activity(d, res, meta.get("cwd") or d, red)
    _write_json(os.path.join(d, "result.json"), res)
    return True


def launch_covered(meta: dict, red: "Redactor") -> bool:
    """Whether `red` provably holds every launch credential (sha256 fingerprints in meta.json). None = an old/odd
    meta: not covered. [] = the child ran with no launch credential (login mode): covered."""
    launch = meta.get("cred_fingerprints") if isinstance(meta, dict) else None
    return isinstance(launch, list) and set(launch) <= set(credential_fingerprints(red.raw))


def status(task_id, red=None, provider_url="", token="", deadline=None) -> dict:
    """deadline (time.monotonic()) bounds the run-record fetch: its timeout shrinks to what is left, min
    RUN_FETCH_MIN_S, so wait_task's reply lands inside the client's request timeout. A remote task's one ssh call is
    bounded the same way, and never ABOVE exec_hosts.SSH_RPC_TIMEOUT_S: a far deadline (--watch --timeout 7000) must
    not let one hung ssh hold the caller for hours (#87 review, P1)."""
    red = red or Redactor((token,) if token else ())
    d = task_path(task_id)
    stub = _stub(d)
    if stub and stub.get(START_FAILED):
        _clear_cancel_pending(d, task_id)               # never started there: nothing left to cancel
        return _failed_record(task_id, stub)
    if stub and (stub.get(START_UNCONFIRMED) or _cancel_pending(d)) and _start_in_flight(d):
        return _in_flight_record(task_id, stub)         # passive: never reconcile a start whose RPC is under way
    if stub and _cancel_pending(d):
        # A cancel the host never acknowledged (review r5, P1: the requester died after its start was confirmed, or
        # the cancel's own ssh failed), confirmed stub or not: carried out now, by id (cancel() clears the marker
        # only on the host's acknowledgement).
        return cancel(task_id)
    if stub:
        try:
            out = _remote(stub["host"], "status", {"task_id": task_id,
                                                   **({"tombstone": True} if stub.get(START_UNCONFIRMED) else {})},
                          timeout_s=max(RUN_FETCH_MIN_S, min(exec_hosts.SSH_RPC_TIMEOUT_S, deadline - time.monotonic()))
                          if deadline else None)
        except TaskError as exc:
            if not stub.get(START_UNCONFIRMED):
                raise
            raise TaskError(f"{exc} (task {task_id} is {START_UNCONFIRMED}: its start was sent to execution host "
                            f"{stub['host']} but never confirmed; cancel_task {task_id} cancels it there, also if the "
                            "start arrives later)", ambiguous=exc.ambiguous) from None
        if not isinstance(out, dict):               # _remote lets a list through: not a status record either
            raise TaskError(f"execution host {stub['host']} answered status with {type(out).__name__}, not a record")
        if stub.get(START_UNCONFIRMED):
            _settle_stub(os.path.dirname(d), task_id, out)   # reconciled: the host answered for this id
            if out.get("tombstone") is True and out.get("task_id") == task_id:
                return _failed_record(task_id, {**stub, START_FAILED: NEVER_STARTED_TOMBSTONE})
        out["host"] = stub["host"]
        return out
    state, meta, res = _state(d)
    release = bool(res and res.get("logs_unredacted"))
    withheld = release and not _release_recovered_logs(d, meta, res, red)
    if release and not withheld:
        state = classify(res)                  # releasing/rebuilding the summary may reveal a blocking denial
    started = meta.get("started_at") or os.path.getmtime(d)
    ended = (res or {}).get("ended_at")
    out = {"task_id": task_id, "state": state, "elapsed_s": round((ended or time.time()) - started, 1),
           "cwd": meta.get("cwd"), "orchestrator": meta.get("orchestrator"),
           "permission_mode": meta.get("permission_mode"), "dir": d,
           "stdout_log": os.path.join(d, "stdout.log"), "stderr_log": os.path.join(d, "stderr.log"),
           "host": meta.get("host"), "launch": meta.get("launch"),
           **({"tombstone": True} if (res or {}).get("tombstone") is True else {})}
    if meta.get("lane"):
        out.update(lane=meta["lane"], model=meta.get("model"))
    ws = _workspace_record(d, task_id)
    if isinstance(ws, dict):
        out["workspace"] = {k: ws.get(k) for k in ("kind", "state", "path", "repo", "branch", "reason", "reason_code", "held_paths", "recovery_refs", "error",
                                              "stack_push", "stack_push_detail", "stack_push_sha") if ws.get(k) is not None}
        if ws.get("stack_push"):
            out["stack_push"] = ws["stack_push"]    # #161 part 2: the router's push of a Stack worker's branch
    elif meta.get("workspace"):
        out["workspace"] = {**meta["workspace"], "state": "preparing" if state == "running" else "not created"}
    if state == "running" and os.path.exists(os.path.join(d, QUEUED_MARKER)):
        out["phase"] = "queued: waiting for the host's Chrome (one browser task at a time)"
    elif state == "running":
        rq = _requeue_wait_record(d)
        if rq:
            # #166 stage C (§3.3, §4.4): the runner waits to retry; the phase is fixed per attempt (the watch's stall
            # fingerprint changes once per attempt), last_output_at is left as it is
            out["phase"] = requeue_phase(rq)
            out["requeue"] = {k: rq.get(k) for k in ("attempt", "attempts_max", "next_at", "reason", "denied")}
    if state == "running":
        out["last_output_at"] = _last_output_at(d)    # progress signal for --watch (None until the child has written)
    if "requeue" in meta:
        out["requeue_enabled"] = bool(meta["requeue"])
    if meta.get("depth"):
        out["depth"] = meta["depth"]
    if meta.get("delegate"):
        out["delegate"] = True
    if meta.get("parent_task_id"):
        out["parent_task_id"] = meta["parent_task_id"]
    if isinstance(meta.get("stack"), dict):
        out["stack"] = meta["stack"]                    # the CortadOS Stack bundle it runs under (#133)
    if isinstance(meta.get("exclude_models"), list):
        out["exclude_models"] = meta["exclude_models"]  # what its requests avoid (#95)
    if meta.get("review_of"):
        out["review_of"] = meta["review_of"]
    if meta.get("steer") is True:
        try:
            out["steer"] = steer_notes.counts(d)        # counts only: the note text never leaves the task dir here
        except (OSError, steer_notes.SteerError) as exc:
            out["steer"] = {"error": f"steering notes unreadable: {type(exc).__name__}"}
    kids = children_of(d)
    if kids:
        # ids while it runs; with states once the runner recorded its end-of-run report (_children_report). Shown
        # bounded (CHILDREN_SHOWN, a tool result); the cascade and the report use every child.
        shown = (res or {}).get("children") or [{"task_id": k} for k in kids]
        out["children"] = shown[:CHILDREN_SHOWN]
        if len(shown) > CHILDREN_SHOWN:
            out["children_total"] = len(shown)
            out["children_note"] = f"the first {CHILDREN_SHOWN} of {len(shown)} children are shown"
    for k in ("outcome", "children_running", "children_cancelled", "children_unreachable", "children_blocked",
              "children_needs_owner"):
        if (res or {}).get(k):
            v = res[k]
            out[k] = v[:CHILDREN_SHOWN] if isinstance(v, list) else v
    if res is not None:
        o = res.get("output") or {}
        out["exit_code"] = res.get("exit_code")
        if res.get("timed_out"):
            out["timed_out"] = True
        out["settings_removed"] = bool(res.get("settings_removed"))
        if isinstance(res.get("requeue"), dict):
            # #166 stage C: the attempts, their timings and why the re-queue stopped; a blocked task says how to run it
            # again by hand (the runner's own retries are over)
            out["requeue"] = dict(res["requeue"])
            if res["requeue"].get("stopped_reason") and state == "blocked":
                where = out.get("workspace") if isinstance(out.get("workspace"), dict) else {}
                out["requeue"]["rerun"] = (
                    f"the runner's own retries are over ({res['requeue']['stopped_reason']}): when the classifier is back, "
                    "start the task again by hand with start_task (the same task text, repo and branch); do not hand-run "
                    "its work" + (f". Its folder settled to {where.get('state')} at {where.get('path')}" if where.get("path") else ""))
        blocked = _blocked_fields(res)
        if blocked:
            # #166 §3.2: the cause, whatever the state (a failed run keeps failed, the cause is still said), and the
            # exact policy-denied calls (bounded; the task dir's OWNER_ACTIONS_FILE has them all)
            out["blocked_by"], out["needs_owner"] = blocked["blocked_by"], blocked["needs_owner"]
            oa = res.get("owner_actions")
            if isinstance(oa, list) and oa:
                out["owner_actions"] = oa[:OWNER_ACTIONS_SHOWN]
                if len(oa) > OWNER_ACTIONS_SHOWN:
                    out["owner_actions_total"] = len(oa)
        if o:
            text = o.get("result")
            text = text if isinstance(text, str) else ""
            redacted, n = _text_result(red, text)            # redact BEFORE truncating: a cut never splits a token
            out["result"] = redacted[:RESULT_CHARS]
            if n:
                out["redact_unparsed_lines"] = out.get("redact_unparsed_lines", 0) + n
            if len(text) > RESULT_CHARS:
                out["result_truncated"] = f"{len(text)} characters; the full text is in stdout_log"
            usage = o.get("modelUsage")
            if isinstance(usage, dict):
                out["models"] = sorted(str(k) for k in usage)
            for k in ("num_turns", "total_cost_usd", "session_id", "subtype"):
                if k in o:
                    out[k] = o[k]
        warnings = ([meta["launch_warning"]] if meta.get("launch_warning") else []) + \
            _activity(out, o, res.get("activity"), meta, state) + \
            ([res["children_warning"]] if isinstance(res.get("children_warning"), str) else [])
        if warnings:
            out["warnings"] = warnings
        if res.get("output_error"):
            out["output_error"] = res["output_error"]     # reported even when a (malformed) record was parsed
        if res.get("redact_error"):
            out["redact_error"] = res["redact_error"]
        if res.get("redact_unparsed_lines"):
            # what the structural pass withheld (lines, strings or objects it could not parse or walk): say so
            out["redact_unparsed_lines"] = out.get("redact_unparsed_lines", 0) + res["redact_unparsed_lines"]
        if res.get("error"):
            out["error"] = res["error"]
        elif state == "failed" and result_error(o, res.get("activity")) is not None:
            # a record from a runner that did not surface it (#97); redacted below
            out["error"] = result_error(o, res.get("activity"))
        # The router's own record of what this child was routed to (its requests carried x-cortados-run-id: task_id).
        # A login-mode (chrome) task never went through the provider: there is no run record to fetch.
        out["router_run"] = ({"note": "login mode: not routed, no provider run record"} if meta.get("lane")
                             else fetch_run(provider_url, token, task_id, _fetch_timeout(deadline)))
        ex = res.get("export")
        if (ex is None or (isinstance(ex, dict) and ex.get("error") == EXPORT_PENDING)) and not res.get("logs_unredacted"):
            # Its run export (#91) is due here when the runner could not make it: a recovered task whose logs were just
            # released, or a runner that died between result.json and its export (logs already redacted). Under the
            # task lock: while the runner holds it, the runner is still exporting and this returns None.
            ex = _export_locked(d, meta, red, out["router_run"], res) or ex
        out["export"] = ex if isinstance(ex, dict) else {"pending": "the runner records its export right after the result"}
        # Why the provider refused (Claude Code replaces a 413's message with its own "images" text, so the child's
        # result never says): the most recent refusal recorded under this run, plus a hint for the known cause.
        refusals = out["router_run"].get("refusals") if isinstance(out["router_run"], dict) else None
        if refusals:
            last = refusals[-1]
            out["provider_refusal"] = f"HTTP {last.get('status')} {last.get('type')}: {last.get('reason')}"
        api_status = o.get("api_error_status") if isinstance(o, dict) else None
        if api_status is not None:
            out["api_error_status"] = api_status
        if api_status == 413 or (refusals and refusals[-1].get("status") == 413):
            out["hint"] = ("the request was too large for the model: usually the tool schemas of the connected MCP "
                           "servers; start the task with fewer `connectors` (default none)")
        if state != "succeeded":
            # A log the runner could not redact is never shown, not even through this call's own redaction (it only
            # knows today's credentials).
            out["stderr_tail"] = (REDACT_FAILED_PLACEHOLDER if res.get("redact_error") else
                                  LOGS_WITHHELD_NOTE if withheld else
                                  _tail(os.path.join(d, "stderr.log"), LOG_TAIL_CHARS, red))
        if withheld:
            out["logs_withheld"] = LOGS_WITHHELD_NOTE
            # No pointer to the files that hold the raw credential: not the logs, and not the task dir that holds them.
            for k in ("result", "stdout_log", "stderr_log", "dir"):
                out.pop(k, None)
    # Every other string structurally (before any serialization; fails closed). The result text is already redacted
    # as text and possibly truncated: never reparsed structurally (a cut JSON result would no longer decode).
    result = out.pop("result", None)
    out = red.deep(out)
    if result is not None and isinstance(out, dict):
        out["result"] = result
    return out


def _activity(out: dict, o: dict, act, meta: dict, state=None) -> list:
    """Copy what the child really did into the status `out`, and return the warnings a caller must not miss: a
    "succeeded" child whose result text is only the model's claim (denied tools, no file written where it said, a
    different permission mode). `state`: the task's state, when known (a blocked task's owner warning comes first)."""
    warnings = []
    denials = o.get("permission_denials") if isinstance(o, dict) else None
    if isinstance(denials, list) and denials:
        names = [str((x or {}).get("tool_name") or "?") for x in denials if isinstance(x, dict)]
        out["permission_denials"] = names
        warnings.append(f"{len(names)} tool call(s) were denied ({', '.join(dict.fromkeys(names))}): nobody can "
                        "approve a prompt in a child, so the work they were for was NOT done, whatever the result says")
    if isinstance(act, dict):
        out["tool_uses"] = act.get("tool_uses") or {}
        out["tool_errors"] = act.get("tool_errors") or 0
        calls = sum(n for n in out["tool_uses"].values() if isinstance(n, int) and n > 0)
        denied = len(out.get("permission_denials") or [])
        dn = act.get("denials") if isinstance(act.get("denials"), list) else []
        counts = act.get("denial_counts") or denial_counts(dn)
        by = counts["by_cause"] if dn else {}
        if dn:
            # #166 (docs/proposals/166-BLOCKED-STATE.md §2, §3.2): the denials by cause, items bounded for a tool result
            out["denials"] = {**counts, "items": dn[:MAX_ACTIVITY_PATHS],
                              **({"items_shown": MAX_ACTIVITY_PATHS} if counts["total"] > MAX_ACTIVITY_PATHS else {})}
            cats = sorted({d["category"] for d in dn if isinstance(d, dict) and d.get("cause") == "policy" and d.get("category")})
            if by["classifier_unavailable"] and not (calls and denied >= calls):
                warnings.append(f"{by['classifier_unavailable']} tool call(s) were denied because the auto-mode safety "
                                "classifier was unavailable (no verdict): they did not run")
            if by["policy"]:
                warnings.append(f"{by['policy']} tool call(s) were denied by a safety-classifier policy verdict "
                                f"({', '.join(cats) or 'no category'}): for the owner; the exact call is in "
                                "owner_actions, never to be worked around")
            if by["other"]:
                warnings.append(f"{by['other']} denial(s) have an unrecognized reason (cause 'other', logged as "
                                "denial_unclassified): see denials.items; the router's denial-text table may need "
                                "this Claude Code version's texts")
            if any(isinstance(d, dict) and d.get("code") == SYNTHETIC_DENIAL_CODE for d in dn):
                warnings.append("the auto-mode permission check ended the child's turn by itself "
                                "(stopped_by_permission_check) after responses with no safety verdict: its result is "
                                "partial by Claude Code's own account")
        if calls and denied >= calls:
            # #140: the sign that the child did no work at all; first, so a caller reading one warning reads this one.
            # #166: the cause named (classifier unavailable / policy verdict / the permission mode).
            if by.get("classifier_unavailable"):
                warnings.insert(0, f"all {calls} tool calls were denied: the auto-mode safety classifier was unavailable "
                                   "(no verdict), so the child did no work through a tool; run the task again when the "
                                   "classifier is back")
            elif by.get("policy"):
                warnings.insert(0, f"all {calls} tool calls were denied: the auto-mode safety classifier gave a policy "
                                   f"verdict ({', '.join(cats) or 'no category'}), so the child did no work through a "
                                   "tool; the exact call is in owner_actions, for the owner")
            else:
                warnings.insert(0, f"all {calls} tool calls were denied by the permission mode "
                                   f"({meta.get('permission_mode')!r}): the child did no work through a tool. Use "
                                   "permission_mode 'auto' (the default) or pass allowed_tools")
        if state == "blocked" and by.get("policy"):
            # #166 §5.1: first, so a caller reading one warning reads this one; the call itself is in owner_actions
            cats = sorted({d["category"] for d in dn if isinstance(d, dict) and d.get("cause") == "policy" and d.get("category")})
            warnings.insert(0, f"the task is blocked for the owner: {by['policy']} tool call(s) were denied by a "
                               f"safety-classifier policy verdict ({', '.join(cats) or 'no category'}); the exact "
                               "call(s) are in owner_actions: put them to the owner verbatim and never run them yourself")
        if not out["tool_uses"]:
            # A heuristic (found live, 2026-11-02): a routed Codex child "succeeded" saying its filesystem was
            # read-only, with no tool call and no denial; it had believed the relay backend's own sandbox text. Any
            # claim in the result that something was done, or could not be, is then the model's word alone.
            warnings.append("no tool calls were made: whatever the result says was done (or was blocked) was not "
                            "attempted through a tool; check before trusting it")
        if act.get("files_written"):
            out["files_written"] = act["files_written"]
        if act.get("browser_disconnected"):
            out["browser_disconnected"] = act["browser_disconnected"]   # the state is failed; this says which calls
        mode = act.get("effective_permission_mode")
        if mode:
            out["effective_permission_mode"] = mode
            requested = meta.get("permission_mode")
            if mode != MODE_REPORTED_AS.get(requested, requested):
                warnings.append(f"the child ran in permission mode {mode!r}, not the requested "
                                f"{meta.get('permission_mode')!r} (Claude Code left it)")
        if act.get("writes_outside_cwd"):
            out["writes_outside_cwd"] = act["writes_outside_cwd"]
            warnings.append(f"the child wrote {len(act['writes_outside_cwd'])} file(s) outside its cwd "
                            f"{meta.get('cwd')} (confirmed by their tool results): check writes_outside_cwd before "
                            "trusting the result")
        attempts = act.get("write_attempts_unconfirmed") or []
        if attempts:
            out["write_attempts_unconfirmed"] = attempts
            failed = sum(1 for a in attempts if a.get("outcome") == "failed")
            warnings.append(f"{len(attempts)} file write(s) were attempted but not confirmed ({failed} failed, "
                            f"{len(attempts) - failed} without a result): those files may not exist")
    if meta.get("permission_mode_note"):
        out["permission_mode_note"] = meta["permission_mode_note"]
    return warnings


def _fetch_timeout(deadline) -> float:
    if deadline is None:
        return RUN_FETCH_TIMEOUT_S
    return max(RUN_FETCH_MIN_S, min(RUN_FETCH_TIMEOUT_S, deadline - time.monotonic()))


def wait(task_id, timeout_s=None, red=None, poll_s=0.5, provider_url="", token="", max_s=None) -> dict:
    """Poll for up to timeout_s, then status(). End to end the call takes at most timeout_s + POST_WAIT_RESERVE_S
    (the status() work after the loop is bounded by the same deadline), under CLIENT_REQUEST_TIMEOUT_S at the default."""
    start = time.monotonic()
    try:
        cap = wait_max_s() if max_s is None else float(max_s)
    except (TypeError, ValueError):
        raise TaskError("max_s must be a number of seconds") from None
    if cap != cap or cap <= 0:
        raise TaskError("max_s must be a positive number of seconds")
    try:
        t = float(min(WAIT_MAX_S, cap) if timeout_s is None else timeout_s)
    except (TypeError, ValueError):
        raise TaskError("timeout_s must be a number of seconds") from None
    if t != t or t < 0 or t > cap:
        raise TaskError(f"timeout_s must be between 0 and {cap:g} (MCP clients time out longer tool calls); "
                        "call wait_task again to keep waiting")
    d = task_path(task_id)
    end = start + t
    stub = _stub(d)
    if stub and (stub.get(START_FAILED) or stub.get(START_UNCONFIRMED) or _cancel_pending(d)):
        return status(task_id, red, provider_url, token)   # settled here, or by asking the host for this id first
    if stub:
        # The host waits (one ssh session held open), shortened by the round trip so the reply lands inside our cap;
        # its own cap is given explicitly so a raised CORTADOS_WAIT_MAX_S here is honoured there.
        out = _remote(stub["host"], "wait", {"task_id": task_id, "timeout_s": max(0.0, t - SSH_OVERHEAD_S), "max_s": cap},
                      timeout_s=t + POST_WAIT_RESERVE_S)
        out["host"] = stub["host"]
        if out.get("state") == "running" and "wait_ended" not in out:
            out["wait_ended"] = f"waited {t:g} s; the task is still running: call wait_task again to keep waiting"
        return out
    while time.monotonic() < end and _state(d)[0] == "running":     # deadline first: no state read past it
        time.sleep(max(0.0, min(poll_s, end - time.monotonic())))
    # The fetch gets what the reserve leaves after a possible recovery (RECOVERY_GRACE_S): at most ~5 s past the loop,
    # or RUN_FETCH_MIN_S after a recovery that used its grace. Worst case ~t + 6 s + a ps call, under t + reserve.
    out = status(task_id, red, provider_url, token, deadline=end + POST_WAIT_RESERVE_S - RECOVERY_GRACE_S)
    if out.get("state") == "running":
        out["wait_ended"] = (f"waited {t:g} s; the task is still running: call wait_task again to keep waiting "
                             "(or task_status to poll)")
    return out


def _last_output_at(d: str):
    """Epoch time of the child's latest output: the newer mtime of stdout.log / stderr.log (the runner appends claude's
    stream there as it works), or None before anything was written. A progress signal for --watch; never content."""
    best = None
    for name in ("stdout.log", "stderr.log"):
        try:
            t = os.path.getmtime(os.path.join(d, name))
        except OSError:
            continue
        best = t if best is None else max(best, t)
    return round(best, 3) if best is not None else None


# The two settings that decide where a watcher looks tasks and hosts up; watch_prefix carries them when they are set.
WATCH_ENV_VARS = ("CORTADOS_TASKS_DIR", "CORTADOS_EXEC_HOSTS_FILE")


def watch_prefix(environ=None) -> str:
    """Everything of watch_command before ` --watch`: [env VAR=value ...] <this interpreter's real path> -B <this
    checkout's child_tasks.py, resolved>, each shell-quoted. `environ` (default os.environ) supplies WATCH_ENV_VARS.
    THE one source of the watcher's program: start_task's watch_command, the provider's effect boundary
    (effect_boundary.expected_watch_prefix) and the launcher, which hands the client boundary hook the prefix of the
    delegation MCP server it configures (session.py), all build it here. The real path of the interpreter, so the
    launcher (which starts that server with os.path.realpath(sys.executable)) and the server agree."""
    environ = os.environ if environ is None else environ
    parts = []
    for var in WATCH_ENV_VARS:
        v = environ.get(var)
        if v:
            parts.append(f"{var}={shlex.quote(v)}")
    if parts:
        parts.insert(0, "env")
    parts += [shlex.quote(os.path.realpath(sys.executable)), "-B", shlex.quote(str(Path(__file__).resolve()))]
    return " ".join(parts)


def watch_command(task_id: str) -> str:
    """The shell command the orchestrator runs IN THE BACKGROUND on this machine to be woken when the task ends: this
    interpreter and this checkout's module, both absolute, in --watch mode (watch_prefix). The two settings that decide
    where tasks and hosts are looked up ride along when they are set (paths, never secrets), so the command sees the
    same tasks the server does. Returned by start_task as `watch_command`."""
    return watch_prefix() + " --watch " + task_id


def _watch_row(task_id: str, st: dict, watched_s: float) -> dict:
    """One --watch line: what ended and how, as metadata. Never the result text, the stderr tail or the prompt (the
    orchestrator fetches those with task_status); warnings as a count, for the same reason."""
    row = {"task_id": task_id, "state": st.get("state"), "host": st.get("host"), "elapsed_s": st.get("elapsed_s"),
           "watched_s": round(watched_s, 1)}
    for k in ("exit_code", "timed_out", "error", "output_error", "provider_refusal", "lane", "model"):
        if st.get(k) is not None:
            row[k] = st[k]
    ws = st.get("workspace")
    if isinstance(ws, dict):
        row["workspace"] = {k: ws[k] for k in ("kind", "state", "path", "branch", "reason", "error") if ws.get(k) is not None}
    if st.get("warnings"):
        row["warnings"] = len(st["warnings"])
    for k in ("blocked_by", "needs_owner"):      # #166: the cause and the flag; the calls themselves never
        if st.get(k) is not None:
            row[k] = st[k]
    dn = st.get("denials")
    if isinstance(dn, dict) and isinstance(dn.get("by_cause"), dict):
        # #166: counts only (a denied Bash command can hold a secret); the items are task_status's
        row["denials"] = {"total": dn.get("total"), **{c: dn["by_cause"].get(c, 0) for c in DENIAL_CAUSES}}
    rq = st.get("requeue")
    if isinstance(rq, dict) and isinstance(rq.get("attempts"), int):
        # #166 stage C: how many runs the re-queue made and why it stopped; the runs' timings are task_status's
        row["requeue"] = {k: rq[k] for k in ("attempts", "stopped_reason") if k in rq}
    return row


def watch(task_ids, timeout_s=None, interval_s=WATCH_INTERVAL_S, stall_s=WATCH_STALL_S, out=None, red=None,
          provider_url=None, token=None, sleep=time.sleep, clock=time.monotonic,
          queued_stall_s=WATCH_QUEUED_STALL_S) -> int:
    """Follow the named tasks until each is terminal or stalled, writing one compact JSON line per task to `out` as it
    ends. Every task is read through status(), exactly as task_status is: a remote task is asked on its host over
    ssh, never guessed at here. Exit status: 0 every task ended `succeeded` (the orchestrator still reads each line's
    `warnings` count and `workspace` state, or task_status, before trusting the result); 1 any failed, cancelled or
    stalled; 2 the watch itself could not run (an unknown id, a task whose status never became readable in
    WATCH_CONNECT_ATTEMPTS tries, or an unexpected error); 3 timeout_s passed with tasks still pending (those are
    written with "watch": "timeout"). 2 outranks 3 outranks 1, whichever way the watch ends: an orchestrator reading
    the code can read every line too. Ids must be known before the first poll: one bad id and nothing is watched.
    Stall rules: WATCH_STALL_S and WATCH_QUEUED_STALL_S above. A status() that raises anything but a TaskError (a task
    dir removed between two reads, a permission), or a RecordError (a corrupt meta.json: a TaskError by shape, a local
    read by nature), counts as an unreadable poll for that task, named by exception type only; so does a reply that is
    not a record (a host answering with a list). A task that was
    readable and then was not for the stall window is `stalled` (exit 1) when any of those polls was the host's or the
    id's answer (a TaskError: the task may still be running there), but `unwatchable` (exit 2) when every one of them
    was a local read error: this side cannot read the record, which says nothing about the task. The deadline is
    honoured before every poll, and a remote poll's ssh timeout shrinks to the time left (never above one ssh RPC,
    exec_hosts.SSH_RPC_TIMEOUT_S), so --timeout is overshot by at most one short poll, not by a full pass of ssh
    timeouts."""
    out = sys.stdout if out is None else out
    ids = list(dict.fromkeys(task_ids))             # duplicates watched once; order kept
    if not ids:
        raise TaskError("--watch needs at least one task_id")
    for v, name in ((interval_s, "interval"), (stall_s, "stall"), (queued_stall_s, "queued-stall")) + \
            (((timeout_s, "timeout"),) if timeout_s is not None else ()):
        try:
            ok = float(v) > 0 and float(v) == float(v) and float(v) != float("inf")
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise TaskError(f"--{name} must be a positive number of seconds")
    for tid in ids:
        task_path(tid)                              # unknown or malformed: refused before anything is watched
    if red is None:
        tokens = _host_tokens()
        red = Redactor(tokens)                      # a short token is refused here (nothing unredactable is printed)
        token = tokens[0] if tokens else ""
    if provider_url is None:
        try:
            provider_url = session.resolve_provider_url()
        except session.ProviderURLError:
            provider_url = ""                       # the run record is then reported as unavailable, nothing more

    def emit(row):
        out.write(json.dumps(red.tree(row), separators=(",", ":"), sort_keys=True) + "\n")
        out.flush()

    start = clock()
    deadline = None if timeout_s is None else start + float(timeout_s)

    def past_deadline(now):
        return deadline is not None and now >= deadline

    # per task: read = status has been readable at least once; fails = consecutive unreadable polls; local = every one
    # of those was a local read error (no TaskError among them); mark = the last progress fingerprint; since = when it
    # last changed (watcher's clock: the hosts' clocks are not compared)
    pending = {tid: {"read": False, "fails": 0, "local": True, "mark": None, "since": start, "state": None} for tid in ids}
    any_bad = cannot = False
    while pending:
        for tid in list(pending):
            p = pending[tid]
            now = clock()
            if past_deadline(now):
                break                               # checked before each poll, not once per pass (P2-2, #87 review)
            try:
                # status()'s deadline is on time.monotonic(): a remote poll's ssh timeout shrinks to what is left
                st = status(tid, red, provider_url, token,
                            deadline=None if deadline is None else time.monotonic() + (deadline - now))
                if not isinstance(st, dict):        # status() refuses a list itself; a patched status() may not
                    raise TaskError(f"status answered with {type(st).__name__}, not a record")
            except Exception as exc:
                # A TaskError carries the host's or the id's message (names, never credentials). Anything else is a
                # reading problem on this side (a dir that vanished mid-read, a permission): type only. A RecordError
                # (corrupt JSON in this machine's copy of the record) is a TaskError by shape but a local read too.
                why = str(exc) if isinstance(exc, TaskError) else type(exc).__name__
                p["fails"] += 1
                p["local"] = p["local"] and (isinstance(exc, RecordError) or not isinstance(exc, TaskError))
                if not p["read"] and p["fails"] >= WATCH_CONNECT_ATTEMPTS:
                    emit({"task_id": tid, "state": "unwatchable", "watched_s": round(now - start, 1),
                          "error": f"status could not be read in {p['fails']} attempts: {why}"})
                    pending.pop(tid)
                    cannot = True
                elif p["read"] and now - p["since"] >= float(stall_s):
                    row = {"task_id": tid, "last_state": p["state"], "watched_s": round(now - start, 1),
                           "stalled_after_s": round(now - p["since"], 1)}
                    if p["local"]:
                        # every failed poll since the last good read raised here, not on the host: the watcher cannot
                        # read the record (exit 2), which says nothing about the task itself
                        row["state"] = "unwatchable"
                        row["error"] = (f"status could not be read on this machine for {round(now - p['since'])} s "
                                        f"(local read error, last: {why}); not the host's answer, the task may still "
                                        "be running there (task_status / cancel_task to decide)")
                        cannot = True
                    else:
                        row["state"] = "stalled"
                        row["error"] = (f"status unreadable for {round(now - p['since'])} s (last: {why}); the task "
                                        "may still be running on its host")
                        any_bad = True
                    emit(row)
                    pending.pop(tid)
                continue
            p["read"], p["fails"], p["local"], p["state"] = True, 0, True, st.get("state")
            if p["state"] in TERMINAL_STATES:
                emit(_watch_row(tid, st, now - start))
                pending.pop(tid)
                any_bad = any_bad or p["state"] != "succeeded"
                continue
            phase = st.get("phase") or None
            mark = (p["state"], phase, (st.get("workspace") or {}).get("state") if isinstance(st.get("workspace"), dict) else None,
                    st.get("last_output_at"))
            if mark != p["mark"]:
                p["mark"], p["since"] = mark, now
                continue
            # A queued task waits for the Chrome lock; its window is the long one. A re-queued task (#166 stage C: its
            # runner waits to retry, at most 15 min) has a phase too, but the ordinary window applies: the phase changes
            # once per attempt, and a wait that outlives the window is a runner to look at.
            queued = bool(phase) and str(phase).startswith("queued")
            window = float(queued_stall_s if queued else stall_s)
            if now - p["since"] >= window:
                row = {"task_id": tid, "state": "stalled", "last_state": p["state"], "host": st.get("host"),
                       "watched_s": round(now - start, 1), "stalled_after_s": round(now - p["since"], 1),
                       "elapsed_s": st.get("elapsed_s")}
                if phase:
                    row["last_phase"] = phase
                if queued:
                    row["error"] = (f"queued ({phase}) with no change for {round(now - p['since'])} s, longer than the "
                                    "runner's queue cap plus the stall window; the host's Chrome lock may be stuck "
                                    "(task_status / cancel_task to decide)")
                else:
                    row["error"] = (f"no change in state, phase, workspace or child output for {round(now - p['since'])} s; "
                                    "the task is still running on its host (task_status / cancel_task to decide)")
                emit(row)
                pending.pop(tid)
                any_bad = True
        if not pending:
            break
        now = clock()
        if past_deadline(now):
            for tid, p in pending.items():
                emit({"task_id": tid, "state": p["state"] or "unknown", "watch": "timeout", "watched_s": round(now - start, 1),
                      "error": f"--timeout {float(timeout_s):g} s passed with the task not yet ended"})
            return 2 if cannot else 3               # an unwatchable task outranks the timeout, as it does any ending
        sleep(max(0.0, min(float(interval_s), deadline - now) if deadline is not None else float(interval_s)))
    return 2 if cannot else 1 if any_bad else 0


def watch_main(argv: list) -> int:
    """`--watch <task_id> [<task_id> ...] [--timeout S] [--interval S] [--stall S]`: see watch()."""
    usage = ("usage: python3 cortados_router/child_tasks.py --watch <task_id> [<task_id> ...] [--timeout S] "
             f"[--interval S (default {WATCH_INTERVAL_S})] [--stall S (default {WATCH_STALL_S})]")
    ids, opts = [], {"timeout": None, "interval": WATCH_INTERVAL_S, "stall": WATCH_STALL_S}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--timeout", "--interval", "--stall"):
            if i + 1 >= len(argv):
                print(usage, file=sys.stderr)
                return 2
            try:
                opts[a[2:]] = float(argv[i + 1])
            except ValueError:
                _stderr(f"--watch: {a} needs a number of seconds, got {quoted(argv[i + 1])}")
                return 2
            i += 2
            continue
        if a.startswith("-"):
            print(usage, file=sys.stderr)
            return 2
        ids.append(a)
        i += 1
    if not ids:
        print(usage, file=sys.stderr)
        return 2
    try:
        return watch(ids, opts["timeout"], opts["interval"], opts["stall"])
    except TaskError as exc:
        _stderr(f"--watch: {exc}")     # task_path / option errors: ids and settings, never credentials
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        # Anything watch() did not handle per task is "the watch could not run" (2), never a traceback that exits 1
        # (= "a task failed"); the type names the problem, the message could carry paths or content.
        print(f"--watch: could not run: {type(exc).__name__}", file=sys.stderr)
        return 2


def peek_local(task_id) -> dict | None:
    """For GET /v1/cortados/live: a running task's phase and workspace state as this machine's task dir shows them, or
    None (an invalid id, no dir here, or a remote stub: the task lives on another host and is never asked over ssh).
    Read-only and cheap (a few stats and one small JSON read), unlike _state(), which reaps runners, recovers dead
    ones and unloads launchd jobs: a 5 s dashboard poll must change nothing. Never creates the tasks root."""
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        return None
    d = os.path.join(tasks_dir(), task_id)
    if not os.path.isdir(d) or os.path.exists(os.path.join(d, REMOTE_STUB)):
        return None
    out = {"phase": ("queued" if os.path.exists(os.path.join(d, QUEUED_MARKER)) else
                     "requeued" if os.path.exists(os.path.join(d, REQUEUE_FILE)) else None),   # #166 stage C: the wait
           "ended": os.path.exists(os.path.join(d, "result.json")), "workspace": None}
    try:
        ws = _workspace_record(d, task_id)
    except TaskError:                               # an unreadable record: no state, said as unknown by the view
        ws = None
    if isinstance(ws, dict) and isinstance(ws.get("state"), str):
        out["workspace"] = ws["state"]
    return out


def _stub_row(tid: str, rec: dict) -> dict:
    """One remote stub as the live view reads it: metadata only, and its start state when the start is not confirmed
    (review r4, P3: a settled start_failed must not read as a task running elsewhere)."""
    row = {"task_id": tid, "host": rec.get("host"), "created_at": rec.get("created_at"),
           **clean_origin_meta(rec.get("origin"))}
    if rec.get(START_FAILED):
        row["state"] = START_FAILED
    elif rec.get(START_UNCONFIRMED):
        row["state"] = START_UNCONFIRMED
    return row


REMOTE_STUBS_SCAN = 200            # newest task dirs looked at per call: a day of tasks at the owner's pace, a few stats each


class StubList(list):
    """remote_stubs()'s answer: a list, plus `truncated` True when more task dirs exist than REMOTE_STUBS_SCAN (older
    stubs were not looked at; the live view's tree says so in `inputs_truncated`)."""
    truncated = False


def remote_stubs() -> list:
    """For GET /v1/cortados/live: the remote stubs among the newest REMOTE_STUBS_SCAN task dirs on this machine, as
    [{task_id, host, created_at, origin_*}] — tasks started FROM here onto another execution host. Metadata only, read-only (no
    ssh, never creates the tasks root; a missing root is no stubs). A stub that cannot be read is skipped: it is a
    pointer, and the view says the section's scope rather than guessing its task's state. The list's `truncated`
    (StubList) says the scan stopped at its cap."""
    root = tasks_dir()
    try:
        names = sorted((x for x in os.listdir(root) if TASK_ID_RE.fullmatch(x)), reverse=True)
    except FileNotFoundError:
        return StubList()
    out = StubList()
    out.truncated = len(names) > REMOTE_STUBS_SCAN
    names = names[:REMOTE_STUBS_SCAN]
    for tid in names:
        try:
            rec = _stub(os.path.join(root, tid))
        except Exception:                       # a RecordError, or anything a planted stub makes the read raise
            continue
        if rec is not None:
            out.append(_stub_row(tid, rec))
    return out


def remote_stubs_by_id(task_ids) -> list:
    """For the live view's ownership check (review round 4, P2): the remote stubs, if any, of exactly these task ids
    (the ids other hosts' heartbeats report), as remote_stubs records. Each id is one stub read in its own task dir:
    no listing, so the check sees every stub this machine wrote, not only the newest scanned or one session's index.
    Bounded by the caller (the heartbeat board's ids). Read-only; an id with no stub (or no dir) is skipped, and one
    whose stub exists but cannot be read is {"task_id", "unreadable": True}: the view then trusts no report of it."""
    root = tasks_dir()
    out = []
    for tid in task_ids or ():
        if not (isinstance(tid, str) and TASK_ID_RE.fullmatch(tid)):
            continue
        try:
            rec = _stub(os.path.join(root, tid))
        except Exception:                       # a RecordError, or anything a planted stub makes the read raise
            out.append({"task_id": tid, "unreadable": True})
            continue
        if rec is not None:
            out.append(_stub_row(tid, rec))
    return out


def remote_stubs_for(origin) -> list:
    """For GET /v1/cortados/live/session: the remote stubs ONE orchestrator started from here, found through the origin
    index (by-origin/<origin>/), never by listing the task dirs: other sessions' stubs, however many and however new,
    are neither read nor counted. Cost: one listdir of this origin's own index entries (O(its stubs since the last
    daily prune)), then at most REMOTE_STUBS_SCAN stub reads, newest first. `truncated` (StubList) is True only when
    THIS origin has more entries than that. An entry whose stub is gone, unreadable or names another origin is
    skipped. Read-only; a missing index (or root) is no stubs."""
    out = StubList()
    if not isinstance(origin, str) or not ORIGIN_SESSION_RE.fullmatch(origin):
        return out
    root = tasks_dir()
    try:
        names = sorted((x for x in os.listdir(os.path.join(root, ORIGIN_INDEX, origin)) if TASK_ID_RE.fullmatch(x)),
                       reverse=True)
    except (FileNotFoundError, NotADirectoryError):
        return out
    out.truncated = len(names) > REMOTE_STUBS_SCAN
    for tid in names[:REMOTE_STUBS_SCAN]:
        try:
            rec = _stub(os.path.join(root, tid))
        except Exception:                       # a RecordError, or anything a planted stub makes the read raise
            continue
        o = clean_origin_meta(rec.get("origin")) if rec is not None else {}
        if o.get("origin_session") == origin:
            out.append(_stub_row(tid, rec))
    return out


def remote_stubs_for_machine(machine) -> list:
    """For GET /v1/cortados/live/session?machine=<tag>: the remote stubs started from here that carry NO origin session
    and exactly this origin_machine tag, found through the machine index (by-machine/<tag>/) as remote_stubs_for finds
    a session's: no other stub is read or counted. An entry whose stub is gone, unreadable, carries a session or another
    machine tag is skipped. Read-only; a missing index (or root) is no stubs."""
    out = StubList()
    if not isinstance(machine, str) or not MACHINE_TAG_RE.fullmatch(machine):
        return out
    root = tasks_dir()
    try:
        names = sorted((x for x in os.listdir(os.path.join(root, MACHINE_INDEX, machine)) if TASK_ID_RE.fullmatch(x)),
                       reverse=True)
    except (FileNotFoundError, NotADirectoryError):
        return out
    out.truncated = len(names) > REMOTE_STUBS_SCAN
    for tid in names[:REMOTE_STUBS_SCAN]:
        try:
            rec = _stub(os.path.join(root, tid))
        except Exception:                       # a RecordError, or anything a planted stub makes the read raise
            continue
        o = clean_origin_meta(rec.get("origin")) if rec is not None else {}
        # constant-time (pulse review round 2): the tag is a capability
        om = o.get("origin_machine")
        if not o.get("origin_session") and isinstance(om, str) and om and \
                hmac.compare_digest(om.encode("utf-8", "surrogatepass"), machine.encode("utf-8", "surrogatepass")):
            out.append(_stub_row(tid, rec))
    return out


def list_recent(n=20, ids=None) -> list:
    """`ids` (optional): list only these task ids (the bot gateway passes the ids it started, so a client's tasks
    stay listed however many newer tasks the owner has)."""
    try:
        n = max(1, min(int(n), 200))            # bounded: the listing goes into a tool result
    except (TypeError, ValueError):
        raise TaskError("limit must be an integer") from None
    root = _private_root()
    names = (x for x in os.listdir(root) if TASK_ID_RE.fullmatch(x))
    if ids is not None:
        wanted = {x for x in ids if isinstance(x, str)}
        names = (x for x in names if x in wanted)
    ids = sorted(names, reverse=True)[:n]
    rows, by_host, pending_by_host = [], {}, {}
    for tid in ids:
        try:
            state, meta, res = _state(os.path.join(root, tid))
        except RecordError as exc:                  # one corrupt record must not hide every other task (#94)
            rows.append({"task_id": tid, "state": "unreadable", "error": _note_unreadable(exc)})
            continue
        if state == "remote" and meta.get(START_FAILED):
            rows.append(_failed_record(tid, meta))
            continue
        if state == "remote" and _cancel_pending(os.path.join(root, tid)) \
                and not _start_in_flight(os.path.join(root, tid)):
            # a cancel the host never acknowledged is forwarded by id (review r5, P1), confirmed or not: all of a
            # host's in one request below (review r6, P2)
            pending_by_host.setdefault(meta["host"], []).append(tid)
            rows.append({"task_id": tid, "host": meta["host"], "state": CANCEL_PENDING})
            continue
        if state == "remote" and meta.get(START_UNCONFIRMED):
            # shown as it is, never reconciled by a listing (task_status <id> asks the host for it)
            rows.append({"task_id": tid, "host": meta["host"], "state": START_UNCONFIRMED,
                         **({"start_in_progress": True} if _start_in_flight(os.path.join(root, tid)) else {})})
            continue
        if state == "remote":
            by_host.setdefault(meta["host"], []).append(tid)
            rows.append({"task_id": tid, "host": meta["host"], "state": "unknown"})   # filled in from the host below
            continue
        rows.append({"task_id": tid, "state": state, "cwd": meta.get("cwd"), "orchestrator": meta.get("orchestrator"),
                     **({"tombstone": True} if (res or {}).get("tombstone") is True else {}),
                     **(_blocked_fields(res) if state == "blocked" else {}),      # #166: why, and for whom
                     "task_preview": meta.get("task_preview"), "host": meta.get("host"),
                     **({"workspace": meta["workspace"]} if meta.get("workspace") else {}),
                     **({"stack": stack_summary(meta["stack"])} if isinstance(meta.get("stack"), dict) else {}),
                     **clean_origin_meta(meta.get("origin"))})
    # Every host call of this listing shares LIST_HOSTS_DEADLINE_S (review r6, P2: the MCP client times a request out
    # at 60 s), and a host that failed once is not asked again in this listing.
    deadline = time.monotonic() + LIST_HOSTS_DEADLINE_S
    host_err = {}

    def budget(host):
        if host in host_err:
            return None
        left = deadline - time.monotonic()
        if left < LIST_MIN_CALL_S:
            host_err[host] = (f"execution host '{host}' not asked: this listing's {LIST_HOSTS_DEADLINE_S:g} s for "
                              "host calls ran out")
            return None
        return min(exec_hosts.SSH_RPC_TIMEOUT_S, left)

    for host, tids in pending_by_host.items():
        t = budget(host)
        replies = {}
        if t is not None:
            try:
                replies = _forward_cancels(root, host, tids, t)
            except TaskError as exc:
                host_err[host] = str(exc)
        for row in rows:
            if row.get("host") == host and row["state"] == CANCEL_PENDING and row["task_id"] in tids:
                r = replies.get(row["task_id"])
                if r is None:
                    row["error"] = host_err.get(host) or f"execution host '{host}' did not answer for this id"
                elif r.get("state") == CANCEL_PENDING:
                    row["error"] = r.get("error")
                else:
                    row.update(state=r.get("state"), cancel_forwarded=True)
    for host, tids in by_host.items():         # one round trip per host, never one per task
        t = budget(host)
        if t is None:
            found, err = {}, host_err[host]
        else:
            try:
                remote = _remote(host, "list", {"limit": len(tids), "ids": tids}, timeout_s=t)
                found = {r.get("task_id"): r for r in remote if isinstance(r, dict)} if isinstance(remote, list) else {}
                err = None
            except TaskError as exc:
                found, err = {}, str(exc)
                host_err[host] = err
        for row in rows:
            if row.get("host") == host and row["state"] == "unknown" and row["task_id"] in tids:
                if row["task_id"] in found:
                    row.update(found[row["task_id"]], host=host)
                else:
                    row["error"] = err or f"not listed by execution host '{host}' (pruned there?)"
    for row in rows:
        row.pop("origin_machine", None)         # a capability (ORIGIN_KEYS), never in a tool result
    return rows


STEER_ID_RE = re.compile(r"[0-9a-f]{32}")


def _refuse_steer(msg: str, **fields):
    """A steering refusal by scope: counted (a `refused` event, reason steer_scope; metadata only), then raised."""
    log_event("refused", reason="steer_scope", **{k: v for k, v in fields.items() if v is not None})
    raise TaskError(msg)


def steer(task_id, text) -> dict:
    """Queue a steering note for a RUNNING child task (docs/STEER-TASK.md). Allowed to the main session (depth 0) for
    any task this machine knows, and to a sub-orchestrator for its own workers (caller_identity, the same ancestry rule
    as start_task); refused for anyone else, for an ended task and for a task without the steering hook. A remote task
    is forwarded to its host by id (`steer` op, after the capability check). The child gets the note at its next tool
    boundary, once. Events carry ids only, never the text."""
    try:
        note = steer_notes.check_text(text)
    except steer_notes.SteerError as exc:
        raise TaskError(f"steer_task refused: {exc}") from None
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        task_path(task_id)                      # raises the usual "invalid task_id" error
    try:
        caller = caller_identity()
    except TaskError as exc:
        _refuse_steer(f"steer_task refused: cannot tell who is calling ({exc})", task_id=task_id)
    who = caller["task_id"] if caller else None
    if caller is not None:
        if caller["depth"] >= MAX_DEPTH or not caller["delegate"]:
            _refuse_steer("steer_task refused: only the main session, or a sub-orchestrator for its own workers, may "
                          f"steer a task; this is a {'worker' if caller['depth'] >= MAX_DEPTH else 'plain child'} "
                          "task", task_id=task_id, caller_task_id=who, caller_depth=caller["depth"])
        if task_id not in children_of(caller["dir"]):
            _refuse_steer(f"steer_task refused: {task_id} is not one of this sub-orchestrator's workers; a "
                          "sub-orchestrator steers only the tasks it started", task_id=task_id, caller_task_id=who)
    d = task_path(task_id)
    stub = _stub(d)
    if stub:
        return _steer_remote(d, task_id, stub, note, who)
    state, meta, _ = _state(d)
    if state != "running":
        raise TaskError(f"steer_task refused: task {task_id} has ended ({state}); a steering note reaches only a "
                        "running task")
    if meta.get("steer") is not True:
        raise TaskError(f"steer_task refused: task {task_id} was started before steering existed (its session has no "
                        "steering hook), so a note could never reach it")
    try:
        sid, pending = steer_notes.add(d, note)
    except steer_notes.SteerError as exc:
        raise TaskError(f"steer_task refused: {exc}") from None
    log_event("steer_sent", task_id=task_id, steer_id=sid,
              **({"host": meta["host"]} if meta.get("host") else {}), **({"caller_task_id": who} if who else {}))
    return {"task_id": task_id, "steer_id": sid, "state": "queued", "pending": pending,
            "note": "delivered to the child's main loop at its next tool call, once; task_status shows the counts"}


def _steer_remote(d: str, task_id: str, stub: dict, note: str, who) -> dict:
    """A steering note for a task on another host: refused unless its start is confirmed and no cancel is owed, then
    one `steer` op on the host after the cached capability check (nothing is sent to a host without `steer`)."""
    host = stub["host"]
    if _REMOTE_SERVING:                         # a stub on the host itself: forwarding again would be a loop
        raise TaskError(f"steer_task refused: task {task_id} does not run on this execution host either (it is "
                        f"recorded for {host})")
    if stub.get(START_FAILED):
        raise TaskError(f"steer_task refused: task {task_id} is {START_FAILED} (never started on {host})")
    if stub.get(START_UNCONFIRMED):
        raise TaskError(f"steer_task refused: task {task_id}'s start on {host} is not confirmed yet; call task_status "
                        "first")
    if _cancel_pending(d) or os.path.exists(os.path.join(d, "cancelled")):
        raise TaskError(f"steer_task refused: task {task_id} is being cancelled")
    _require_capabilities(os.path.dirname(d), _resolve_host(host), "steer_task")
    try:
        out = _remote(host, "steer", {"task_id": task_id, "text": note})
    except NoSuchRemoteTask:
        raise TaskError(f"steer_task refused: execution host {host} has no task {task_id} (pruned there)") from None
    if not (isinstance(out, dict) and out.get("task_id") == task_id and isinstance(out.get("steer_id"), str)
            and STEER_ID_RE.fullmatch(out["steer_id"])):
        raise TaskError(f"execution host {host} answered steer without the note's id; it may or may not be queued: "
                        f"task_status {task_id} shows the pending count")
    log_event("steer_sent", task_id=task_id, steer_id=out["steer_id"], host=host,
              **({"caller_task_id": who} if who else {}))
    out["host"] = host
    return out


def cancel(task_id) -> dict:
    """Cancel a task and, for a sub-orchestrator, every child it started (the cascade runs on the sub-orchestrator's
    host, where its children list is: a remote task's own host does it). Order: the parent is marked cancelled under
    its children lock (no new child starts after that), signalled, then each recorded child is cancelled; a finished
    sub-orchestrator's still-running children are cancelled too."""
    d = task_path(task_id)
    state, meta, _ = _state(d)
    if state == "remote" and meta.get(START_FAILED):
        _clear_cancel_pending(d, task_id)
        return {**_failed_record(task_id, meta), "cancelled": False,
                "reason": f"task is already {START_FAILED} (never started on its host)"}
    if state == "remote":
        return _cancel_remote(d, task_id, meta)
    out = _cancel_local(d, task_id, state, meta)
    if _tombstoned(d):
        out["tombstone"] = True
    kids = children_of(d)                       # EVERY child, however many (review r1, P2)
    if kids:
        out["children"] = [_cancel_child(k) for k in kids]
    return out


def _cancel_remote(d: str, task_id: str, meta: dict) -> dict:
    """An explicit cancel of a remote stub: always sent to its host by id at once (review r5, P2: a suspended
    requester holding START_LOCK once blocked every cancel), START_LOCK held or not. The requester-side markers come
    FIRST (_mark_cancel_pending): CANCEL_PENDING until the host acknowledges, and `cancelled` for the in-flight start's
    post-RPC re-check. An unconfirmed id is cancelled with `tombstone`: on the host an id it never started gets the
    cancelled placeholder (the start, in flight or late, then launches nothing), one it started is cancelled."""
    host = meta["host"]
    unconfirmed = bool(meta.get(START_UNCONFIRMED))
    _mark_cancel_pending(d)
    in_flight = unconfirmed and _start_in_flight(d)
    pending = (f"task {task_id} stays {CANCEL_PENDING} here"
               + (f" (its start is {START_UNCONFIRMED})" if unconfirmed else "")
               + f": task_status / wait_task / list_tasks and the daily pass send its cancel to execution host {host} "
                 "again until it answers")
    try:
        out = _remote(host, "cancel", {"task_id": task_id, **({"tombstone": True} if unconfirmed else {})})
    except NoSuchRemoteTask:
        return _cancel_absent(d, task_id, host)
    except TaskError as exc:
        if in_flight:
            return {"task_id": task_id, "state": "cancelling", "cancelled": True, "host": host,
                    "start_in_progress": True, "error": str(exc),
                    "note": f"its start request is in flight and the cancel did not reach the host; {pending} (and "
                            "the start re-checks it as soon as its reply arrives)"}
        raise TaskError(f"{exc} ({pending})", ambiguous=exc.ambiguous) from None
    if not isinstance(out, dict):
        raise TaskError(f"execution host {host} answered cancel with {type(out).__name__}, not a record ({pending})")
    return _apply_cancel_answer(d, task_id, meta, out, in_flight)


def _cancel_absent(d: str, task_id: str, host: str) -> dict:
    """The host's structured answer that it has no task under this (confirmed) id (pruned there): nothing runs under
    it, so the pending cancel is settled."""
    _clear_cancel_pending(d, task_id)
    return {"task_id": task_id, "state": "unknown", "host": host, "cancelled": False,
            "reason": f"execution host {host} has no task under this id (pruned there); nothing to cancel"}


def _apply_cancel_answer(d: str, task_id: str, meta: dict, out: dict, in_flight: bool = False) -> dict:
    """The host's cancel answer (a record) for remote stub `task_id`: settles an unconfirmed stub, clears
    CANCEL_PENDING on an acknowledgement naming this exact id (review r6, P3), and shapes the reply. Shared by the
    single cancel and the batched forward (_forward_cancels)."""
    unconfirmed = bool(meta.get(START_UNCONFIRMED))
    if unconfirmed:
        _settle_stub(os.path.dirname(d), task_id, out)
    if _cancel_acked(task_id, out):
        _clear_cancel_pending(d, task_id)
    if unconfirmed and out.get("tombstone") is True and out.get("task_id") == task_id:
        # the host wrote (or had) the cancelled placeholder: nothing ever started, a late start launches nothing
        return {**_failed_record(task_id, {**meta, START_FAILED: NEVER_STARTED_TOMBSTONE}), "cancelled": True,
                "tombstone": True, **({"start_in_progress": True} if in_flight else {})}
    out["host"] = meta["host"]
    if in_flight:
        out["start_in_progress"] = True
    return out


def _forward_cancels(root: str, host: str, tids: list, timeout_s: float) -> dict:
    """Send the pending cancels of `tids` (remote stubs on `host`) in ONE `cancel_many` request (review r6, P2: one
    30 s cancel per row once held list_tasks for minutes on a down host). Returns {task id: reply}; an id the host did
    not answer by name stays CANCEL_PENDING. A failed request raises TaskError: every id stays pending."""
    metas, items = {}, []
    for tid in tids:
        try:
            meta = _stub(os.path.join(root, tid))
        except (OSError, TaskError):
            continue
        if not meta:
            continue
        metas[tid] = meta
        items.append({"task_id": tid, **({"tombstone": True} if meta.get(START_UNCONFIRMED) else {})})
    if not items:
        return {}
    out = _remote(host, "cancel_many", {"items": items}, timeout_s=timeout_s)
    answers = {}
    for a in out if isinstance(out, list) else ():
        if isinstance(a, dict) and a.get("task_id") in metas and a["task_id"] not in answers:
            answers[a["task_id"]] = a
    replies = {}
    for tid, meta in metas.items():
        d, a = os.path.join(root, tid), answers.get(tid)
        if a is None:
            replies[tid] = {"task_id": tid, "host": host, "state": CANCEL_PENDING,
                            "error": f"execution host {host} did not answer the cancel of this id"}
        elif a.get("absent") is True and not meta.get(START_UNCONFIRMED):
            replies[tid] = _cancel_absent(d, tid, host)
        elif isinstance(a.get("error"), str):
            replies[tid] = {"task_id": tid, "host": host, "state": CANCEL_PENDING, "error": a["error"]}
        else:
            replies[tid] = _apply_cancel_answer(d, tid, meta, dict(a))
    return replies


def _remote_cancel_one(item) -> dict:
    """One item of a `cancel_many` request, answered on this host exactly as a single `cancel` is, by id: an id never
    started here with `tombstone` gets the cancelled placeholder, an unknown id is `absent`, an error is its text."""
    tid = item.get("task_id") if isinstance(item, dict) else None
    if not (isinstance(tid, str) and TASK_ID_RE.fullmatch(tid)):
        return {"task_id": None, "error": "not a task id"}
    tomb = item.get("tombstone") is True
    try:
        if _absent_here({"task_id": tid, **({"tombstone": True} if tomb else {})}):
            return {"task_id": tid, "absent": True}
        if tomb and not os.path.isdir(os.path.join(_private_root(), tid)):
            return _tombstone(tid)
        return cancel(tid)
    except TaskError as exc:
        return {"task_id": tid, "error": str(exc).strip() or type(exc).__name__}


def _cancel_child(task_id: str) -> dict:
    """One row of a cancel cascade: what cancel() said for the child, or why it could not."""
    try:
        r = cancel(task_id)
    except TaskError as exc:
        return {"task_id": task_id, "cancelled": False, "error": str(exc)}
    row = {"task_id": task_id, "state": r.get("state"), "cancelled": bool(r.get("cancelled"))}
    for k in ("host", "reason", "children"):
        if r.get(k):
            row[k] = r[k]
    return row


def _mark_cancelled(d: str) -> str | None:
    """The `cancelled` marker, written under the task's children lock (_children_guard): a start inside this task
    either finished recording its child before, or sees the marker and starts nothing. Returns a note when the lock
    could not be had in time (the marker is written anyway: a stuck holder must not block a cancel). No worker escapes
    then either: a start re-checks the marker after recording and launching its child and cancels that child itself
    (_start, _cancel_late_child), and this cancel enumerates the children only after the marker is written."""
    note = None
    fd = os.open(os.path.join(d, CHILDREN_LOCK), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            _flock_wait(fd, CHILDREN_LOCK_WAIT_S)
        except TimeoutError:
            note = (f"the children lock was busy for {CHILDREN_LOCK_WAIT_S} s; marked cancelled without it (a start in "
                    "progress re-checks the marker and cancels the child it launched)")
        open(os.path.join(d, "cancelled"), "w").close()
    finally:
        os.close(fd)
    return note


def _cancel_local(d: str, task_id: str, state: str, meta: dict) -> dict:
    if state != "running":
        # The marker goes into EVERY existing task dir, whatever _state() says (review r2, P2): a start paused between
        # its mkdir and its meta.json past META_GRACE_S reads as failed, yet it may resume and launch; it checks the
        # marker immediately before the launch (_start_task) and its runner again. On an ended task it changes nothing.
        _mark_cancelled(d)
        if not (os.path.exists(os.path.join(d, "meta.json")) or os.path.exists(os.path.join(d, "result.json"))):
            # no metadata past the grace: a stalled or still-running start, not a failed task, for a cancel
            return {"task_id": task_id, "state": "cancelling", "cancelled": True,
                    "note": "the task's start has not published its record (stalled or still starting); marked "
                            "cancelled, so it launches nothing if it resumes"}
        return {"task_id": task_id, "state": state, "cancelled": False, "reason": f"task is already {state}"}
    pid = meta.get("runner_pid")
    # Signal ONLY while the runner's lock is held AND the pid's command line is this task's runner: a recorded pid can
    # belong to an unrelated session leader after a reboot or a SIGKILL.
    if not _lock_held(d) or not _is_our_runner(pid, d):
        if meta.get("launch") == "launchd":
            # The desktop-session runner has not taken its lock yet (launchd has not started it, or it is between exec
            # and flock): the marker makes it exit before any spawn, and the job is unloaded so it does not start.
            _mark_cancelled(d)
            note = _launchd_bootout(d)
            err = log_event("cancelled", **_event_fields(meta))
            out = {"task_id": task_id, "state": "cancelling", "cancelled": True, "note": f"runner not started yet; {note}"}
            if err:
                out["event_log_error"] = err
            return out
        if not pid:
            # Still starting (between the start's mkdir and its spawn, e.g. a tombstone racing a late remote start):
            # the marker alone stops it; the runner checks it before the spawn and while the child runs.
            _mark_cancelled(d)
            return {"task_id": task_id, "state": "cancelling", "cancelled": True,
                    "note": "the task was still starting; marked cancelled, its runner stops before or right after "
                            "starting the child"}
        return {"task_id": task_id, "state": state, "cancelled": False,
                "reason": "the recorded pid is not this task's runner; refusing to signal it"}
    lock_note = _mark_cancelled(d)
    try:
        os.kill(pid, signal.SIGTERM)            # the runner stops claude's own process group (SIGTERM, then SIGKILL)
    except ProcessLookupError:
        return {"task_id": task_id, "state": "failed", "cancelled": False, "reason": "runner is not running"}
    err = log_event("cancelled", **_event_fields(meta))
    out = {"task_id": task_id, "state": "cancelling", "cancelled": True}
    if err:
        out["event_log_error"] = err
    if lock_note:
        out["note"] = lock_note
    return out


def _children_states(kids: list) -> dict:
    """{child id: row} for EXACTLY these ids (review r1, P2: never a recent-tasks listing, whose cap made older children
    `unknown` and read as running). Local children are read one by one; remote ones by explicit ids, in batches of
    CHILDREN_LIST_BATCH per host. A row's state is the task's own (running / succeeded / failed / cancelled), or
    `unknown` (no record, not listed by its host, unreadable) or `unreachable` (its host did not answer): neither of
    those two is ever taken for running or ended."""
    root = tasks_dir()
    rows, by_host = {}, {}
    for k in kids:
        d = os.path.join(root, k)
        if not os.path.isdir(d):
            rows[k] = {"task_id": k, "state": "unknown", "error": "no record on this host"}
            continue
        try:
            state, meta, res = _state(d)
        except TaskError as exc:
            rows[k] = {"task_id": k, "state": "unknown", "error": str(exc)}
            continue
        if state == "remote" and meta.get(START_FAILED):
            rows[k] = {"task_id": k, "state": START_FAILED, "host": meta["host"], "error": meta[START_FAILED]}
        elif state == "remote" and meta.get(START_UNCONFIRMED):
            rows[k] = {"task_id": k, "state": START_UNCONFIRMED, "host": meta["host"]}
            _reconcile_child_row(k, rows[k])    # asks the host for this id (settles, or stays unconfirmed)
        elif state == "remote":
            by_host.setdefault(meta["host"], []).append(k)
            rows[k] = {"task_id": k, "state": "unknown", "host": meta["host"]}
        else:
            rows[k] = {"task_id": k, "state": state, **({"host": meta["host"]} if meta.get("host") else {}),
                       **(_blocked_fields(res) if state == "blocked" else {})}
    for host, ids in by_host.items():
        for i in range(0, len(ids), CHILDREN_LIST_BATCH):
            batch = ids[i:i + CHILDREN_LIST_BATCH]
            try:
                remote = _remote(host, "list", {"limit": len(batch), "ids": batch})
            except TaskError as exc:
                for k in batch:
                    rows[k].update(state="unreachable", error=str(exc))
                continue
            found = {r.get("task_id"): r for r in remote if isinstance(r, dict)} if isinstance(remote, list) else {}
            for k in batch:
                st = (found.get(k) or {}).get("state")
                if isinstance(st, str) and st in TERMINAL_STATES + ("running",):
                    rows[k]["state"] = st
                    if st == "blocked":         # #166: the host's row says why (list_recent carries the fields)
                        for f in ("blocked_by", "needs_owner", "owner_actions_count"):
                            if f in found[k]:
                                rows[k][f] = found[k][f]
                else:
                    rows[k]["error"] = (f"not listed by execution host '{host}'" if st is None
                                        else f"execution host '{host}' lists it as {st}")
    return rows


def _reconcile_child_row(task_id: str, row: dict) -> None:
    """An end-report row of a start_unconfirmed child: status() asks its host for exactly this id and settles the stub
    (running/ended: confirmed; no such id or its tombstone: start_failed). Unreachable: stays start_unconfirmed."""
    try:
        st = status(task_id)
    except TaskError as exc:
        row.update(state=START_UNCONFIRMED, error=str(exc))
        return
    state = st.get("state")
    row["state"] = state if isinstance(state, str) and state in TERMINAL_STATES + ("running", START_UNCONFIRMED) \
        else "unknown"
    if state == START_FAILED or st.get("start_in_progress"):
        row["error"] = st.get("error") or st.get("note")


def reconcile_unconfirmed(root: str | None = None) -> dict:
    """The daily cleanup's pass over this machine's start_unconfirmed stubs and stubs with a CANCEL_PENDING cancel
    (confirmed or not, review r5 P1): each is asked of its host by id (status), which settles it (confirmed, or
    start_failed when the host has no such id) or forwards its pending cancel. A stub whose start is in flight
    (START_LOCK held) is skipped. One unreachable host leaves its stubs as they are. Returns counts and ids only."""
    root = root or tasks_dir()
    report = {"checked": 0, "settled": 0, "still_unconfirmed": [], "in_progress": [], "cancels_forwarded": 0,
              "cancel_pending": [], "errors": []}
    try:
        names = sorted(x for x in os.listdir(root) if TASK_ID_RE.fullmatch(x))
    except OSError as exc:
        report["errors"].append(f"{root}: {type(exc).__name__}")
        return report
    for tid in names:
        try:
            stub = _stub(os.path.join(root, tid))
        except (OSError, TaskError):
            continue
        d = os.path.join(root, tid)
        pending = bool(stub) and _cancel_pending(d)
        if not (stub and (stub.get(START_UNCONFIRMED) or pending)):
            continue
        report["checked"] += 1
        try:
            st = status(tid)                    # a start still in flight is skipped there (start in progress); a
        except TaskError:                       # pending cancel is forwarded to the host (review r5, P1)
            if stub.get(START_UNCONFIRMED):
                report["still_unconfirmed"].append(tid)
            if pending:
                report["cancel_pending"].append(tid)
            continue
        if st.get("start_in_progress"):
            report["in_progress"].append(tid)
            continue
        if pending:
            if _cancel_pending(d):
                report["cancel_pending"].append(tid)
            else:
                report["cancels_forwarded"] += 1
        if stub.get(START_UNCONFIRMED):
            report["settled"] += 1
    return report


def _named_handoffs(text: str, ids: list) -> list:
    """The ids among `ids` that the final message names on a HANDOFF line: a whole line matching HANDOFF_RE, outside
    fenced code blocks. Anything else (prose mentioning a handoff, a quoted `> HANDOFF:` line, a line in a code block,
    leading whitespace) is not a handoff."""
    named, fence = set(), None
    for ln in (text or "").splitlines():
        f = FENCE_RE.match(ln)
        if f:
            mark = f.group(1)
            if fence is None:
                fence = mark                    # opens a block; its closing fence is the same char, at least as long
                continue
            if mark[0] == fence[0] and len(mark) >= len(fence) and not ln.strip()[len(mark):].strip():
                fence = None
            continue
        if fence is not None:
            continue
        m = HANDOFF_RE.fullmatch(ln)
        if m:
            named.add(m.group(1))
    return [k for k in ids if k in named]


def _children_report(d: str, result: dict) -> None:
    """A sub-orchestrator's end: every child it started, with its state now, into result.json; then the owner's
    defaults (2026-11-25, docs/NESTED-TASKS.md "Lifecycle"):
    - it ended normally (its result would be `succeeded`) with workers still running (or of unknown state) that its
      final message does not name on a HANDOFF line: those are cancelled and the task's outcome is `incomplete` (an
      error, so its state is `failed`), listing them; named handoffs keep running (`children_running`);
    - it failed, was cancelled or hit its run-time cap: every worker not ended is cancelled.
    Workers that could not be cancelled (their host did not answer) are listed in `children_unreachable` with a
    warning, for follow-up. Never raises: a failure to read the children is recorded."""
    kids = children_of(d)
    if not kids:
        return
    try:
        rows = _children_states(kids)
    except Exception as exc:                    # the result stands; the report says why it is missing
        result["children_error"] = f"could not read the children's states: {type(exc).__name__}"
        rows = {k: {"task_id": k, "state": "unknown"} for k in kids}
    result["children"] = [rows[k] for k in kids]
    # #166 §3.4: a blocked worker is terminal (neither cancelled nor a handoff); named here so the main session sees
    # it in one place, and the ones needing the owner with a warning
    blocked = [k for k in kids if rows[k]["state"] == "blocked"]
    if blocked:
        result["children_blocked"] = blocked
        needs = [{"task_id": k, "owner_actions_count": int(rows[k].get("owner_actions_count") or 0)}
                 for k in blocked if rows[k].get("needs_owner")]
        if needs:
            result["children_needs_owner"] = needs
            result["children_warning"] = (f"{len(needs)} worker(s) ended blocked by a safety-classifier policy verdict "
                                          f"and each needs the owner ({', '.join(n['task_id'] for n in needs)}): the "
                                          "exact denied call is in its task_status owner_actions; put it to the owner "
                                          "verbatim, never run it")
    open_ = [k for k in kids if rows[k]["state"] not in TERMINAL_STATES]       # running, unknown, unreachable
    if not open_:
        return
    out = result.get("output")
    text = out.get("result") if isinstance(out, dict) and isinstance(out.get("result"), str) else ""
    ended_ok = classify(result) == "succeeded"
    handoff = _named_handoffs(text, [k for k in open_ if rows[k]["state"] == "running"]) if ended_ok else []
    to_cancel = [k for k in open_ if k not in handoff]
    if handoff:
        result["children_running"] = handoff
        result["children_handoff"] = handoff
    cancelled, unreachable = [], []
    for k in to_cancel:
        r = _cancel_child(k)
        if r.get("cancelled"):
            cancelled.append(k)
            rows[k]["state"] = r.get("state") or "cancelling"
            rows[k]["cancelled_at_end"] = True
        elif r.get("error") or rows[k]["state"] == "unreachable":
            unreachable.append({"task_id": k, "error": r.get("error") or rows[k].get("error") or "not reached"})
        elif isinstance(r.get("state"), str):
            rows[k]["state"] = r["state"]       # it ended meanwhile ("task is already ...")
    if cancelled:
        result["children_cancelled"] = cancelled
    if unreachable:
        result["children_unreachable"] = unreachable
        note = (f"{len(unreachable)} child task(s) could not be cancelled when the "
                f"sub-orchestrator ended ({', '.join(u['task_id'] for u in unreachable)}): "
                "their host did not answer; check them (task_status) and cancel them "
                "(cancel_task)")
        prior = result.get("children_warning")
        result["children_warning"] = f"{prior}; {note}" if isinstance(prior, str) and prior else note
    if ended_ok and to_cancel:
        result["outcome"] = OUTCOME_INCOMPLETE
        result["error"] = (f"incomplete: the sub-orchestrator ended with {len(to_cancel)} worker(s) not finished "
                           f"({', '.join(to_cancel)}) that its final message did not name as a HANDOFF; "
                           + (f"cancelled: {', '.join(cancelled)}" if cancelled else "none could be cancelled")
                           + (f"; not reached: {', '.join(u['task_id'] for u in unreachable)}" if unreachable else ""))


def _workspace_record(d: str, task_id: str):
    """The task's workspace record: workspace.json, except when it says the settle was deferred (`settle_deferred`,
    still active) and the host's index.jsonl says the cleanup has settled it since (#93 round 3): then the index
    record, which names the real state and path. Read-only; the runner's own retry rewrites workspace.json."""
    ws = _read_json(os.path.join(d, WORKSPACE_FILE))
    if not (isinstance(ws, dict) and ws.get("state") == "active" and ws.get("settle_deferred")):
        return ws
    root = (_read_json(os.path.join(d, "cmd.json")) or {}).get("workspace_root")
    if not isinstance(root, str):
        return ws
    try:
        done = workspaces.read_index(root).get(task_id)
    except (OSError, ValueError):
        return ws
    if isinstance(done, dict) and done.get("state") not in (None, "active"):
        return done
    return ws


def _child_group_alive(d: str):
    """For workspaces.settle's writer-quiescence check: False once the child's recorded process group is gone (or no
    child was ever recorded: nothing ran in the folder), True while it is alive, None when child.json cannot be read.
    A pgid reused by another user's process ('foreign') is not ours: gone. One reused by ours reads as alive: held."""
    path = os.path.join(d, "child.json")
    if not os.path.lexists(path):
        return False
    rec = _read_json(path)
    if not isinstance(rec, dict) or not isinstance(rec.get("pgid"), int) or rec["pgid"] <= 1:
        return None
    return _probe_group(rec["pgid"]) == "alive"


def _stack_push(d: str, ws: dict, push_url=None):
    """#161 part 2 (docs/STACK.md "Outward effects"): for a task run under the CortadOS Stack in a role that cannot push
    (stack.PUSH_ROLES: worker), push its own branch at exactly the commit the Stack's stop gate recorded PASS for
    (workspaces.push_task_branch), so settle() then archives it. Returns the `stack_push*` fields to add to the
    workspace record, or None for every other task (no Stack, another role: settling is exactly what it was).
    Never raises: a push that cannot be judged is skipped and the folder is held."""
    try:
        meta = _read_json(os.path.join(d, "meta.json")) or {}
    except RecordError:
        return None
    rec = meta.get("stack") if isinstance(meta, dict) else None
    if not isinstance(rec, dict) or rec.get("role") not in stack.PUSH_ROLES:
        return None
    if ws.get("stack_push") == "pushed":
        return None                                         # a retried settle: the push already happened
    try:
        verdict, record, why = stack.read_acceptance(d)
        if verdict is None:
            return workspaces.push_result("skipped:" + why, "the stop gate's record is not a trustworthy PASS")
        if verdict != "PASS":
            return workspaces.push_result("skipped:acceptance_" + verdict.lower(),
                                           f"the stop gate recorded {verdict}; nothing is pushed")
        # Only the branch the task was started on: the start's own record, not the workspace record alone.
        # A start that named no branch got task/<task id> (workspaces.prepare); its meta records the request (None).
        started = meta.get("workspace") if isinstance(meta.get("workspace"), dict) else {}
        started_on = started.get("branch") or (workspaces.TASK_BRANCH_PREFIX + str(meta.get("task_id"))
                                               if started.get("kind") == "repo" else None)
        if not isinstance(started_on, str) or started_on != ws.get("branch"):
            return workspaces.push_result("skipped:branch_mismatch",
                                           "the workspace's branch is not the one the task was started on")
        # The push is bound to the commit the stop gate tested (`head`, cortados-stack acceptance-head); a record
        # without one (an older pinned Stack) pushes nothing: skipped:stack_too_old.
        # The URL is the runner's own, decided before the child existed (_prepare_run); never workspace.json's.
        return workspaces.push_task_branch(ws, record.get("head"), writers_alive=lambda: _child_group_alive(d),
                                           push_url=push_url, scratch_dir=d)
    except Exception as exc:                                # never lose the settle over the push: skip and hold
        return workspaces.push_result("failed:error", f"{type(exc).__name__}: {exc}")


def _settle_workspace(d: str, push_url=None, blocked: bool = False):
    """Move the task's workspace out of active/ (workspaces.settle) once the child is over, and record it in the
    host's index.jsonl. `push_url`: the Stack push's URL as this runner decided it at start (_prepare_run); a settle
    without it (recovery by another process) pushes nothing (`skipped:url_unverified`) and holds the work. `blocked`
    (#166 stage C, §4.4): the task ended blocked, so a folder that is not pushed is held with the reason code
    `blocked`. Idempotent: a folder already settled (or a task with none) is left alone. Returns the
    workspace record, or None when the task has no managed workspace. Never raises: the task's result stands."""
    ws = _read_json(os.path.join(d, WORKSPACE_FILE))
    spec = _read_json(os.path.join(d, "cmd.json")) or {}
    root = spec.get("workspace_root")
    if not isinstance(ws, dict) or not isinstance(root, str):
        return None
    if ws.get("state") != "active":
        return ws
    try:
        push = _stack_push(d, ws, push_url)
        if push is not None:
            ws = {**ws, **push}
            _write_json(os.path.join(d, WORKSPACE_FILE), ws)    # the push happened: record it before the move
        ws = workspaces.settle(ws, root, writers_alive=lambda: _child_group_alive(d), blocked=blocked)
        _write_json(os.path.join(d, WORKSPACE_FILE), ws)
        workspaces.update_index(root, {**ws, "settled_from": "runner" if ws.get("state") != "active" else None})
    except (OSError, workspaces.WorkspaceError) as exc:
        ws = {**ws, "error": f"settle failed: {type(exc).__name__}: {exc}"}
        try:
            _write_json(os.path.join(d, WORKSPACE_FILE), ws)
        except OSError:
            pass
    return ws


# --- task run export (#91: a finalized, redacted, append-only record per run, for Grounds to capture) ---------------
#
# One JSONL file per execution host: $CORTADOS_HOME/exports/task-runs.jsonl (CORTADOS_TASK_EXPORT names another file).
# One line per finished task (any terminal state), written ONCE, only after the run's logs were redacted and its
# result.json is final: by the runner itself, else (a runner that died) by the first status call that can release the
# logs, else by prune just before the task dir would be deleted (then with the logs withheld). This code only ever
# appends: one os.write of the whole line, under an flock on <file>.lock, so concurrent runners never interleave. A
# sidecar <file>.ids (task id + file size after the line, under the same lock) makes a retry idempotent. Every text
# in the record went through the same Redactor that produced result.json, redacted BEFORE it was capped; the raw
# stdout.log content is never written. A task dir whose export has not succeeded is never pruned (it is reported).

EXPORT_SCHEMA = "cortados.task-run/2"
EXPORT_ENV = "CORTADOS_TASK_EXPORT"         # a file path; unset: paths.state_dir()/EXPORT_FILE
EXPORT_FILE = os.path.join("exports", "task-runs.jsonl")
PARENT_ENV = "CORTADOS_PARENT_TASK_ID"      # set by a launching session that is itself a task (start_task arg wins)
# JSON string-literal layers the credential-key scrub unwinds (json.dumps of json.dumps of an object is one): real
# tool output nests JSON text in a string once or twice; four leaves room, and a deeper chain is withheld rather than
# passed through unscrubbed (transcript review round 2).
KEYED_STRING_LAYERS = 4
EXPORT_TEXT_CHARS = 32_000                  # per text field (prompt, a tool input string, a tool result, the result)
EXPORT_MAX_EVENTS = 2_000                   # per record; later events are counted in events_dropped, not written
EXPORT_LOCK_WAIT_S = 30                     # an export lock held longer than this is a stuck writer: fail, retry later
PRUNE_EXPORT_RETRIES = 10                   # export retries per prune: prune runs inside start_task, which must answer
PRUNE_EXPORT_BUDGET_S = 5.0                 # all of one prune's export retries together, lock waits included
EXPORT_PENDING = "LogsUnredacted"           # export error of a recovered task whose logs are not released yet
EXPORT_LATE_ROUTER_RUN = {"note": "not fetched: exported after the runner (the provider's run record is in memory "
                                  "only); see the router logs"}
EXPORT_LOGS_WITHHELD = "logs withheld: they could not be redacted with the launch credentials"
EXPORT_PROMPT_WITHHELD = ("prompt withheld: the runner did not redact it, and the current credentials do not match the "
                          "launch ones")
EXPORT_REDACT_FAILED = "logs withheld: the runner could not redact them"
EXPORT_FIELDS_WITHHELD = ("caller text withheld: it was not redacted with the launch credentials when the task started, "
                          "and the current credentials do not match the launch ones")
META_TEXT_MARK = "caller_text_redacted"      # meta.json: every caller-supplied text in it was checked at start (#91)
# Record fields that carry caller-supplied text (or text derived from it). A late export includes them only when the
# task's meta is marked (start_task redacted or refused every credential in them with the launch credentials) or the
# current credentials provably cover the launch ones; otherwise they are null and named in withheld_fields.
EXPORT_CALLER_TEXT = ("title", "client", "cwd", "orchestrator", "model", "error", "parent_note")
# The workspace's `reason` is not exported at all: it names paths (held_paths); its path-free `reason_code` is.
EXPORT_CALLER_WORKSPACE = ("repo", "branch")

# Best-effort scrub of well-known secret shapes, applied to export text only, AFTER the known-value redaction and
# BEFORE the cap. Not a guarantee: a secret of any other shape passes. Each match becomes [scrubbed:<type>], counted.
# Linear time on any input (#91 review round 2, P2: a lookahead over the whole run made `"sk-" * N` quadratic). Every
# pattern starts at a fixed prefix behind a word boundary and either fails within a bounded number of characters
# (bounded quantifiers only, no nested or overlapping repetition) or ends with a greedy run of ONE character class
# with nothing after it, so a match that reaches its run always succeeds and swallows the whole run: no start inside
# that run is ever tried again. A shape that needs more than its run (an OpenAI key's digit, a JWT's dotted parts)
# is checked by the replacement callback on the matched run, in one linear pass (_Cap._sub).
SCRUB_PATTERNS = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]{0,64}PRIVATE KEY-----.*?"
                               r"(?:-----END [A-Z0-9 ]{0,64}PRIVATE KEY-----|\Z)", re.S)),
    ("authorization", re.compile(r"(?i)\b(?:proxy-)?authorization[\"']?\s{0,16}[:=]\s{0,16}[\"']?([^\r\n\"',;]+)")),
    ("bearer", re.compile(r"(?i)\bbearer\s{1,16}([A-Za-z0-9._~+/-]{8,}=*)")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_.-]{4,}")),                  # the whole dotted run; _Cap._jwt finds the JWTs
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),            # with a digit: checked on the match
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("slack_token", re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{10,}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
)
SCRUB_SLACK_CHARS = 4_096                    # scrubbed past the cap, so a secret straddling the cut is still caught
_TOKEN_CHARS = string.ascii_letters + string.digits + "._~+/=-"   # a secret's characters: stripped at a scrub cut
SCRUB_KEYS = ("authorization", "proxy-authorization", "x-api-key")   # a dict value under such a key is scrubbed whole
# Other credential-named keys, compared with case, `-`, `_`, `.` and spaces removed: a value under a key ending in one
# of these (api_key, apiKey, X-Api-Key, access_token, client_secret, Set-Cookie, ...) or named exactly as in
# CREDENTIAL_KEY_NAMES is a credential whatever its shape, and every string inside it (a list of cookies, a nested
# credentials object) is scrubbed whole (transcript review round 1: a nested `x-api-key` kept its opaque value).
CREDENTIAL_KEY_SUFFIXES = ("apikey", "authorization", "token", "secret", "password", "passwd", "cookie", "privatekey",
                           "credential", "credentials")
CREDENTIAL_KEY_NAMES = ("auth", "pass", "pwd")
_KEY_PUNCT = re.compile(r"[-_. ]")


def _credential_key_kind(key):
    """The scrub kind of a dict key naming a credential: "authorization" (SCRUB_KEYS, the original set),
    "credential" (CREDENTIAL_KEY_SUFFIXES / _NAMES), else None."""
    if not isinstance(key, str):
        return None
    low = key.lower()
    if low in SCRUB_KEYS:
        return "authorization"
    norm = _KEY_PUNCT.sub("", low)
    if norm in CREDENTIAL_KEY_NAMES or norm.endswith(CREDENTIAL_KEY_SUFFIXES):
        return "credential"
    return None
_ALREADY_MASKED = re.compile(r"\s*(?:[A-Za-z]+\s+)?(?:\*\*\*|\[scrubbed:[a-z_]+\])\s*")


class _ExportLeak(Exception):
    """The encoded record still matched a credential: never written."""


def export_path():
    """(path, kind): the export file and whether it is the default or CORTADOS_TASK_EXPORT's."""
    raw = (os.environ.get(EXPORT_ENV) or "").strip()
    if raw:
        return os.path.abspath(os.path.expanduser(raw)), "env"
    return os.path.join(str(paths.state_dir()), EXPORT_FILE), "default"


def resolve_parent(arg):
    """(parent_task_id or None, note or None) for a new task: start_task's parent_task_id (validated: a bad one is
    refused), else CORTADOS_PARENT_TASK_ID when the launching session sets it (a malformed one is ignored, with a
    note: it must not block every start_task)."""
    if arg is not None:
        if not isinstance(arg, str) or not TASK_ID_RE.fullmatch(arg):
            raise TaskError("parent_task_id must be a task id (t<14 digits>-<8 hex>)")
        return arg, None
    env = (os.environ.get(PARENT_ENV) or "").strip()
    if not env:
        return None, None
    if TASK_ID_RE.fullmatch(env):
        return env, None
    return None, f"{PARENT_ENV} is set but is not a task id; the parent is recorded as missing"


def _start_redactor(red, env=None) -> "Redactor":
    """Every credential a new task can know of at start: `red`'s (the caller's env token and token file), this
    process's (launch env, host token env and file) and, once it exists, the child's launch env (LAUNCH_TOKEN_KEYS).
    Caller text is redacted, or refused, with this before meta.json holds it (#91 review round 2, P1)."""
    toks = set(red.raw if red is not None else ()) | set(launch_tokens(os.environ)) | set(_host_tokens())
    if env is not None:
        toks |= set(launch_tokens(env))
    return Redactor([t for t in toks if len(t) >= MIN_TOKEN_LEN])


def _stack_fields(stack_req) -> dict:
    """The Stack request's caller strings, for _refuse_credentials: the overlay path is stored in meta.json's Stack
    record and sent to the execution host, so a credential in it is refused like one in cwd (review of #133 stage 1,
    finding 2). It stays out of events, list rows and the export (_stack_public) as before. The task-file fields
    (#161) too: the child runs the acceptance command and the paths are stored, so a credential in one is refused."""
    if not stack_req:
        return {}
    return {k: stack_req[k] for k in STACK_ARGS if stack_req.get(k) is not None}


def _refuse_credentials(red: "Redactor", fields: dict) -> None:
    """Caller strings the task runs with (a path, a branch, a model, tool patterns, a session tag) cannot be redacted
    without breaking the task, and would be stored in meta.json and exported: one that holds a credential is refused.
    The message names the field only, never its value."""
    for name, v in fields.items():
        for x in (v if isinstance(v, list) else [v]):
            if isinstance(x, str) and red.text(x) != x:
                raise TaskError(f"{name} contains a provider credential; the task is refused (it would be stored in "
                                "the task record and its run export)")


class _Cap:
    """For already-redacted export text: scrubs well-known secret shapes (SCRUB_PATTERNS, counted by type in
    `scrubbed`), then caps it at EXPORT_TEXT_CHARS with a marker, counting every cut. Callers pass text only after the
    known-value Redactor ran on it, so a known credential is masked as such, never reshaped by the scrub first."""

    def __init__(self, limit=None):
        self.limit = EXPORT_TEXT_CHARS if limit is None else limit
        self.truncated = 0
        self.scrubbed = {}
        self.withheld = 0                       # values _keyed_json could not walk safely, replaced by WITHHELD

    def _mark(self, kind: str) -> str:
        self.scrubbed[kind] = self.scrubbed.get(kind, 0) + 1
        return f"[scrubbed:{kind}]"

    def _jwt(self, run: str) -> str:
        """The JWTs (eyJ<4+>.eyJ<4+>.<sig>, the first part starting at a word boundary) in one dotted run of token
        characters, each replaced by its marker. One pass over the run's parts: linear in its length."""
        parts = run.split(".")
        out, i = [], 0
        while i < len(parts):
            p = parts[i]
            j = -1
            if i + 2 < len(parts) and parts[i + 1].startswith("eyJ") and len(parts[i + 1]) >= 7:
                k = p.find("eyJ")
                while k != -1 and j == -1:
                    if (k == 0 or p[k - 1] == "-") and len(p) - k >= 7:
                        j = k
                    else:
                        k = p.find("eyJ", k + 1)
            if j == -1:
                out.append(p)
                i += 1
                continue
            out.append(p[:j] + self._mark("jwt"))
            i += 3                              # header, payload and signature are the one marker
        return ".".join(out)

    def _sub(self, kind: str, m) -> str:
        if kind == "jwt":
            return self._jwt(m.group(0))
        if kind == "openai_key" and not any(c.isdigit() for c in m.group(0)[3:]):
            return m.group(0)                   # sk-<run> with no digit: prose such as sk-learn-style, left alone
        if m.lastindex:                         # the secret is group 1; the label before it stays readable
            if _ALREADY_MASKED.fullmatch(m.group(1)):
                return m.group(0)
            return m.group(0)[:m.start(1) - m.start(0)] + self._mark(kind)
        return self._mark(kind)

    def scrub_one(self, kind: str, rx, s: str) -> str:
        return rx.sub(lambda m: self._sub(kind, m), s)

    def scrub(self, s: str) -> str:
        for kind, rx in SCRUB_PATTERNS:
            s = self.scrub_one(kind, rx, s)
        return s

    def _keyed(self, kind, v: str):
        """A string under a credential-named key (`kind` from _credential_key_kind, inherited by everything nested
        under that key) is a credential whatever its shape: scrubbed whole."""
        if kind and v and not _ALREADY_MASKED.fullmatch(v):
            return self._mark(kind)
        return None

    def _keyed_walk(self, v, kind=None):
        """`v` (decoded JSON) with every string under a credential-named key scrubbed whole, at any depth, JSON text
        held in a string included; the same object when nothing changed."""
        if isinstance(v, str):
            if kind:
                keyed = self._keyed(kind, v)
                return keyed if keyed is not None else v
            return self._keyed_json(v)
        if isinstance(v, list):
            out = [self._keyed_walk(x, kind) for x in v]
            return v if all(a is b for a, b in zip(out, v)) else out
        if isinstance(v, dict):
            out = {k: self._keyed_walk(x, kind or _credential_key_kind(k)) for k, x in v.items()}
            return v if all(out[k] is x for k, x in v.items()) else out
        return v

    def _withhold(self) -> str:
        """redact.WITHHELD itself (callers test identity), counted."""
        self.withheld += 1
        return redact.WITHHELD

    def _keyed_json(self, s: str, layers: int = 0) -> str:
        """JSON object or array text with credential-keyed values scrubbed (re-encoded only when one was). A JSON
        string literal (JSON text encoded again, e.g. json.dumps(json.dumps(obj))) is decoded and treated the same way,
        up to KEYED_STRING_LAYERS layers, and re-encoded when its content changed; past that, a literal still holding
        JSON-looking text is WITHHELD (fail closed), as is JSON too deep to decode or walk. Other text, or text that does
        not decode, is unchanged (the shape scrub still runs on it)."""
        if s.lstrip()[:1] not in ("{", "[", '"'):
            return s
        try:
            obj = json.loads(s)
        except ValueError:
            return s
        except RecursionError:
            return self._withhold()
        try:
            if isinstance(obj, str):
                if layers >= KEYED_STRING_LAYERS:
                    return self._withhold() if obj.lstrip()[:1] in ("{", "[", '"') else s
                inner = self._keyed_json(obj, layers + 1)
                if inner is redact.WITHHELD:
                    return inner                # the whole chain is withheld, not a quoted marker inside it
                return s if inner is obj else json.dumps(inner)
            if not isinstance(obj, (dict, list)):
                return s
            walked = self._keyed_walk(obj)
            return s if walked is obj else json.dumps(walked)
        except RecursionError:
            return self._withhold()

    def scrub_tree(self, v, key=None, kind=None):
        kind = kind or _credential_key_kind(key)
        if isinstance(v, str):
            keyed = self._keyed(kind, v)
            return keyed if keyed is not None else self.scrub(self._keyed_json(v))
        if isinstance(v, list):
            return [self.scrub_tree(x, kind=kind) for x in v]
        if isinstance(v, dict):
            return {self.scrub(str(k)): self.scrub_tree(x, str(k), kind) for k, x in v.items()}
        return v

    def cut(self, s: str, total=None) -> str:
        """s capped at the limit; `total` is the length of the text s was taken from (text() scrubs only a prefix)."""
        total = max(len(s), total or 0)
        if total <= self.limit:
            return s
        self.truncated += 1
        return s[:self.limit] + f"\n[truncated by cortados: {total - self.limit} of {total} characters cut]"

    def text(self, s: str) -> str:
        """Scrubbed, then capped. Only the first limit + SCRUB_SLACK_CHARS characters are scrubbed: the rest is cut
        anyway, and the slack still catches a secret that straddles the cut. When the prefix was cut and the scrub
        shrank it, its trailing run of token characters goes too: it may be a secret's start, too short for its
        pattern, that the shrink moved in front of the cap (#91 review round 3, P2)."""
        s = self._keyed_json(s)
        n, end = len(s), self.limit + SCRUB_SLACK_CHARS
        head = self.scrub(s[:end])
        if n > end and len(head) < end:
            head = head.rstrip(_TOKEN_CHARS)
        return self.cut(head, n)

    def tree(self, v, key=None, kind=None):
        kind = kind or _credential_key_kind(key)
        if isinstance(v, str):
            keyed = self._keyed(kind, v)
            return keyed if keyed is not None else self.text(v)
        if isinstance(v, list):
            return [self.tree(x, kind=kind) for x in v]
        if isinstance(v, dict):
            return {self.text(str(k)): self.tree(x, str(k), kind) for k, x in v.items()}
        return v


def _home_relative(p):
    """An absolute path under $HOME as ~/...: the export carries no home directory beyond that."""
    if not isinstance(p, str):
        return p
    home = os.path.expanduser("~")
    if home and home != "/" and (p == home or p.startswith(home.rstrip("/") + "/")):
        return "~" + p[len(home.rstrip("/")):]
    return p


def _export_events(path: str, red: "Redactor", cap):
    """(events, counts, extra_withheld, dropped) from a REDACTED stdout.log: assistant text, tool_use (name + input),
    tool_result (content as text, is_error) and the result record, in stream order. Each record is redacted again
    (redact_record, the runner's own rules) and only then capped. A line that does not parse, and the runner's
    WITHHELD_EVENT, become a `withheld` event; a record the second pass withholds is counted in extra_withheld.
    cap None: counts only, for logs that are withheld. Their content is then neither redacted, scrubbed nor kept (the
    events come back empty), so withheld material costs one JSON parse per line and nothing else."""
    events, counts = [], {}
    extra = dropped = 0
    try:
        with open(path, encoding="utf-8", errors="replace", newline="") as f:
            whole = f.read()
    except FileNotFoundError:
        return events, counts, 0, 0
    try:
        legacy = json.loads(whole) if whole.strip() else None
    except (ValueError, RecursionError):
        legacy = None
    lines = [None] if isinstance(legacy, dict) else _attempt_lines(path)

    kept = 0
    attempt = 1                              # #166 stage C (§4.3): the runner's ATTEMPT_EVENT lines delimit attempts

    def add(ev):
        nonlocal dropped, kept
        if kept >= EXPORT_MAX_EVENTS:
            dropped += 1
            return
        kept += 1
        if cap is not None:
            events.append({**ev, "attempt": attempt})
        counts[ev["type"]] = counts.get(ev["type"], 0) + 1

    if cap is None:
        def text_(_s):
            return None

        def tree(_v, key=None):
            return None
    else:
        text_, tree = cap.text, cap.tree

    for line in lines:
        if line is None:
            record = legacy
        else:
            body = line.rstrip("\r")
            if not body.strip():
                continue
            try:
                record = json.loads(body)
            except (ValueError, RecursionError):
                extra += 1                       # never redacted structurally (no credential to redact with): not shown
                add({"type": "withheld"})
                continue
        if isinstance(record, dict) and record.get("type") == "cortados_withheld":
            add({"type": "withheld"})            # the runner withheld it (already counted in redact_unparsed_lines)
            continue
        if isinstance(record, dict) and record.get("type") in (ATTEMPT_EVENT, ATTEMPT_FAILED_EVENT):
            # the runner's own attempt marker (#166 stage C): the events after it belong to attempt n (a launch that
            # produced nothing hands the pointer back); shown as an `attempt` event with its number and mode
            n = record.get("n")
            if isinstance(n, int) and not isinstance(n, bool) and n >= 1:
                attempt = n if record["type"] == ATTEMPT_EVENT else max(1, n - 1)
            add({"type": "attempt", "n": n if isinstance(n, int) else None, "mode": tree(record.get("mode")),
                 "reason": tree(record.get("reason")) if record["type"] == ATTEMPT_EVENT else "launch_failed"})
            continue
        if cap is None:
            cleaned, n = record, 0               # counted, never shown: nothing to redact
        else:
            try:
                cleaned, n = redact_record(red, record)
            except (ValueError, RecursionError):
                cleaned, n = redact.WITHHELD, 1
        extra += n
        if not isinstance(cleaned, dict):
            if cleaned == redact.WITHHELD:
                add({"type": "withheld"})
            continue
        kind = cleaned.get("type")
        if kind == "result":
            t = cleaned.get("result")
            add({"type": "result", "subtype": cleaned.get("subtype"), "is_error": cleaned.get("is_error"),
                 "num_turns": cleaned.get("num_turns"), "text": text_(t) if isinstance(t, str) else None})
            continue
        message = cleaned.get("message")
        content = message.get("content") if isinstance(message, dict) and kind in ("assistant", "user") else None
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if kind == "assistant" and b.get("type") == "text" and isinstance(b.get("text"), str):
                add({"type": "text", "text": text_(b["text"])})
            elif kind == "assistant" and b.get("type") == "tool_use":
                add({"type": "tool_use", "id": tree(b.get("id")), "name": text_(str(b.get("name") or "?")),
                     "input": tree(b.get("input"))})
            elif kind == "user" and b.get("type") == "tool_result":
                c = b.get("content")
                ev = {"type": "tool_result", "tool_use_id": tree(b.get("tool_use_id")), "is_error": b.get("is_error") is True,
                      "content": text_(_result_text(b)) if cap is not None else None}
                if isinstance(c, list):
                    other = sum(1 for p in c if not (isinstance(p, dict) and isinstance(p.get("text"), str)))
                    if other:
                        ev["omitted_parts"] = other  # images and other non-text parts are not exported
                add(ev)
    return events, counts, extra, dropped


def build_export_record(d: str, meta: dict, res: dict, red: "Redactor", router_run) -> dict:
    """The export record of a finished task (schema EXPORT_SCHEMA). Prompt and logs are read only when they are
    marked redacted with the launch credentials (`prompt_redacted` / `logs_redacted`, by the runner or a recovery
    that proved the launch fingerprints), or when `red` itself provably covers the launch credentials (then it
    redacts them here); otherwise they are withheld (`withheld_reason`; event counts and the run's metadata stay).
    `red` alone is never trusted with unredacted material: after a rotation it no longer knows the old token.
    The caller-supplied text in meta (title, client, cwd, workspace names, ...: EXPORT_CALLER_TEXT) follows the same
    rule: included when meta.json is marked META_TEXT_MARK (start_task redacted it, or refused the task, with the
    launch credentials) or `red` covers the launch ones, else null and named in `withheld_fields`.
    The caller encodes it; nothing here is the raw stdout.log."""
    cap = _Cap()
    tid = os.path.basename(d)
    covered = launch_covered(meta, red)
    logs = (not res.get("redact_error") and not res.get("logs_unredacted")
            and (res.get("logs_redacted") is True or covered))
    prompt_ok = res.get("prompt_redacted") is True or covered
    # Caller text (title, client, cwd, workspace names, ...): the same rule as prompt and logs. It is only ever
    # redacted here with `red`, which after a rotation no longer knows the old token (#91 review round 2, P1).
    text_ok = covered or meta.get(META_TEXT_MARK) is True
    started, ended = meta.get("started_at"), res.get("ended_at")
    parent = meta.get("parent_task_id")
    parent = parent if isinstance(parent, str) and TASK_ID_RE.fullmatch(parent) else None
    ws = res.get("workspace") if isinstance(res.get("workspace"), dict) else None
    ws_fallback = ws is None                    # workspace.json / meta: never redacted with the launch credentials
    if ws_fallback:
        ws = _read_json(os.path.join(d, WORKSPACE_FILE))
        if not isinstance(ws, dict):
            ws = meta.get("workspace") if isinstance(meta.get("workspace"), dict) else None
    act = res.get("activity") if isinstance(res.get("activity"), dict) else {}
    # A prune/recovery export reads the bounded result projection. Rebuild only from launch-redacted logs;
    # fail the export (and retain the task for retry) rather than publish an incomplete denial record.
    counts = act.get("denial_counts") or denial_counts(act.get("denials"))
    if counts["total"] > len(act.get("denials") or []):
        if not logs:
            raise ValueError("complete denial export requires redacted logs")
        full = summarize_stream(os.path.join(d, "stdout.log"), meta.get("cwd") or d).get("denials") or []
        if denial_counts(full) != counts:
            raise ValueError("denial export counts do not match the retained stream")
        act = {**act, "denials": full}
    # Metadata: ids, names, flags and the provider's run record; redacted as text (a title such as "[WIP] x" is not
    # JSON to decode), never capped.
    head = {
        "task_id": tid, "parent_task_id": parent, "parent": "known" if parent else "missing",
        **({"parent_note": meta["parent_note"]} if meta.get("parent_note") else {}),
        "title": meta.get("title"), "host": meta.get("host"), "client": meta.get("client"),
        "state": classify(res), "exit_code": res.get("exit_code"), "cancelled": bool(res.get("cancelled")),
        "timed_out": bool(res.get("timed_out")),
        "started_at": started, "ended_at": ended,
        "elapsed_s": round(ended - started, 1) if isinstance(started, (int, float)) and isinstance(ended, (int, float)) else None,
        "cwd": _home_relative(meta.get("cwd")),
        "workspace": ({**{k: ws.get(k) for k in ("kind", "state", "repo", "branch", "reason_code", "stack_push")
                          if ws.get(k) is not None},
                       # how many recovery refs the settle kept in the clone (workspaces.preserve_recovery_refs): a
                       # number only, never their names
                       **({"recovery_refs": ws["recovery_refs"]} if type(ws.get("recovery_refs")) is int else {})}
                      if ws else None),
        "orchestrator": meta.get("orchestrator"), "permission_mode": meta.get("permission_mode"),
        "effective_permission_mode": act.get("effective_permission_mode"),
        "chrome": bool(meta.get("chrome")), "launch": meta.get("launch"),
        **({"lane": meta.get("lane"), "model": meta.get("model")} if meta.get("lane") else {}),
        "router_run": router_run if isinstance(router_run, dict) else None,
        "tool_uses": act.get("tool_uses") or {}, "tool_errors": act.get("tool_errors") or 0,
        # the CortadOS Stack bundle the task ran under (#133); absent for a task without a profile
        **({"stack": stack_summary(meta["stack"])} if isinstance(meta.get("stack"), dict) else {}),
        # #166: every denied call by cause (the items' text fields were redacted with result.json and are scrubbed
        # and capped below with the rest of the head); absent when nothing was denied. The cause and the owner's
        # calls always present (schema cortados.task-run/2: `state` gained the value blocked).
        **({"denials": {**denial_counts(act["denials"]), "items": act["denials"]}}
           if isinstance(act.get("denials"), list) and act["denials"] else {}),
        "blocked_by": _blocked_fields(res).get("blocked_by"), "needs_owner": bool(_blocked_fields(res).get("needs_owner")),
        "owner_actions": res["owner_actions"] if isinstance(res.get("owner_actions"), list) else [],
        # #166 stage C (§4.3): the re-queue's attempts with their timings and why it stopped; null when run once
        "requeue": res["requeue"] if isinstance(res.get("requeue"), dict) else None,
    }
    error = res.get("error") or res.get("output_error") or res.get("redact_error")
    if isinstance(error, str):
        head["error"] = error
    withheld_fields = []
    if not text_ok:                             # dropped before any processing: nothing of it reaches the record
        for k in EXPORT_CALLER_TEXT:
            if head.get(k) is not None:
                head[k] = None
                withheld_fields.append(k)
        for k in EXPORT_CALLER_WORKSPACE:
            if isinstance(head.get("workspace"), dict) and head["workspace"].get(k) is not None:
                head["workspace"][k] = None
                withheld_fields.append("workspace." + k)
    if ws_fallback and not covered and isinstance(head.get("workspace"), dict):
        # Only `red` could redact it, and after a rotation it no longer knows the launch token (#91 review round 3, P2).
        for k in EXPORT_CALLER_WORKSPACE:
            if head["workspace"].get(k) is not None:
                head["workspace"][k] = None
                withheld_fields.append("workspace." + k)
    extra = 0
    error = head.pop("error", None)
    head = cap.scrub_tree(red.tree(head))
    if isinstance(error, str):
        text, n = _text_result(red, error)
        head["error"], extra = cap.text(text), extra + n
    else:
        head["error"] = None                    # always present: null when there is none or it is withheld
    prompt = None
    if logs and prompt_ok:
        try:
            with open(os.path.join(d, "prompt.txt"), encoding="utf-8", errors="replace") as f:
                raw_prompt = f.read()
        except FileNotFoundError:
            raw_prompt = None
        if raw_prompt is not None:
            text, n = _text_result(red, raw_prompt)
            prompt, extra = cap.text(text), extra + n
    stdout = os.path.join(d, "stdout.log")
    if logs:
        events, counts, more, dropped = _export_events(stdout, red, cap)
        extra += more
    else:
        # Counts only (event types): no content of it goes into the record, so none of it is redacted or scrubbed
        # either (withheld material must not cost the export time, #91 review round 2, P2).
        _, counts, _, dropped = _export_events(stdout, red, None)
        events = []
    reason = (EXPORT_FIELDS_WITHHELD if withheld_fields else None) if logs and prompt_ok else (
              EXPORT_REDACT_FAILED if res.get("redact_error") else
              EXPORT_LOGS_WITHHELD if not logs else EXPORT_PROMPT_WITHHELD)
    unparsed = res.get("redact_unparsed_lines") or 0
    return {"schema": EXPORT_SCHEMA, **head, "exported_at": round(time.time(), 3),
            "logs": "included" if logs else EXPORT_LOGS_WITHHELD,
            **({"withheld_reason": reason} if reason else {}),
            **({"withheld_fields": withheld_fields} if withheld_fields else {}),
            "prompt": prompt, "events": events, "event_counts": counts,
            **({"events_dropped": dropped} if dropped else {}),
            "redact_unparsed_lines": unparsed, "withheld": unparsed + extra + cap.withheld,
            "truncated": cap.truncated,
            "scrubbed": dict(sorted(cap.scrubbed.items()))}


def _flock_wait(fd: int, wait_s: float) -> None:
    end = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= end:
                raise TimeoutError("export lock busy") from None
            time.sleep(0.05)


def _open_private(path: str, flags: int, label: str, tightened: list) -> int:
    """Open (creating 0600) an export file without following a symlink; it must be a regular file of this user. A
    mode with any group/other bit is tightened to 0600 through the open fd (recorded in `tightened`); if that fails,
    the file is refused."""
    fd = os.open(path, flags | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise PermissionError(f"export {label} is not a regular file of this user")
        if st.st_mode & 0o077:
            os.fchmod(fd, 0o600)                # an OSError here refuses the file: never appended to while readable
            tightened.append(label)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _export_dir(parent: str, kind: str, tightened: list) -> None:
    """The default export dir is ours: a real directory of this user, exactly 0700 (tightened if looser). An override
    (CORTADOS_TASK_EXPORT) names any directory, but never one that group or others can write (they could swap the
    file or its sidecars)."""
    if not os.path.isdir(parent):
        os.makedirs(parent, mode=0o700, exist_ok=True)
    st = os.lstat(parent) if kind == "default" else os.stat(parent)
    if not stat.S_ISDIR(st.st_mode):
        raise PermissionError("the export directory is not a directory")
    if kind == "default":
        if st.st_uid != os.getuid():
            raise PermissionError("the export directory is not owned by this user")
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.chmod(parent, 0o700)             # makedirs' mode is masked by umask; an existing one may be looser
            if st.st_mode & 0o077:
                tightened.append("dir")
    elif st.st_mode & 0o022:
        raise PermissionError(f"the {EXPORT_ENV} directory is writable by group or others")


def _exported_ids(fd: int, ids_fd: int) -> set:
    """Task ids already in the export file (open as `fd`), from the sidecar <path>.ids (`ids_fd`); lines the sidecar
    does not cover (a writer that died between the line and its id) are read from the file's tail and added to it.
    Call under the lock."""
    ids, end = set(), 0
    with os.fdopen(os.dup(ids_fd), "rb") as f:
        f.seek(0)
        for row in f:
            parts = row.decode("ascii", "replace").split()
            if parts and TASK_ID_RE.fullmatch(parts[0]):
                ids.add(parts[0])
            if len(parts) > 1 and parts[1].isdigit():
                end = int(parts[1])             # "-" rows only move the baseline (a rescanned tail with no ids)
    size = os.fstat(fd).st_size
    if size == end:
        return ids
    start = end if end < size else 0            # smaller: the file was replaced by its reader; rescan it whole
    found = []
    with os.fdopen(os.dup(fd), "rb") as f:
        f.seek(start)
        for line in f:
            try:
                tid = json.loads(line).get("task_id")
            except (ValueError, RecursionError, AttributeError):
                continue                        # a partial first line of the tail, or not ours
            if isinstance(tid, str) and TASK_ID_RE.fullmatch(tid) and tid not in ids:
                ids.add(tid)
                found.append(tid)
    _append_ids(ids_fd, found or [None], size)
    return ids


def _append_ids(ids_fd: int, tids, end: int) -> None:
    os.write(ids_fd, "".join(f"{t or '-'} {end}\n" for t in tids).encode("ascii"))


def append_export(line: bytes, task_id: str, lock_wait_s=None):
    """Append one encoded record to the export file, once per task id. Returns (path_kind, already_there, tightened):
    tightened names what had group/other permission bits and was set to 0600/0700 ("dir", "file", "lock", "ids").
    lock_wait_s (prune's remaining budget) shortens the lock wait below EXPORT_LOCK_WAIT_S."""
    path, kind = export_path()
    tightened: list = []
    _export_dir(os.path.dirname(path), kind, tightened)
    lock = _open_private(path + ".lock", os.O_RDWR, "lock", tightened)
    try:
        _flock_wait(lock, EXPORT_LOCK_WAIT_S if lock_wait_s is None else max(0.0, min(EXPORT_LOCK_WAIT_S, lock_wait_s)))
        fd = _open_private(path, os.O_RDWR | os.O_APPEND, "file", tightened)
        try:
            ids_fd = _open_private(path + ".ids", os.O_RDWR | os.O_APPEND, "ids", tightened)
            try:
                if task_id in _exported_ids(fd, ids_fd):
                    return kind, True, tightened
                st = os.fstat(fd)
                if st.st_size and os.pread(fd, 1, st.st_size - 1) != b"\n":
                    os.write(fd, b"\n")         # a torn line from a dead writer: ours starts on a line of its own
                if os.write(fd, line) != len(line):
                    raise OSError("short write to the export file")
                _append_ids(ids_fd, [task_id], os.fstat(fd).st_size)
                return kind, False, tightened
            finally:
                os.close(ids_fd)
        finally:
            os.close(fd)
    finally:
        os.close(lock)                          # releases the flock


def _export_task(d: str, meta: dict, res: dict, red: "Redactor", router_run, lock_wait_s=None) -> dict:
    """Build, check and append the task's export record; returns the `export` status for result.json and logs
    task_exported / task_export_failed. Never raises (the task's result stands); errors are recorded by type only."""
    tid = os.path.basename(d)
    try:
        rec = build_export_record(d, meta, res, red, router_run)
        line = json.dumps(rec, ensure_ascii=True, separators=(",", ":")) + "\n"
        if red._re is not None and red._re.search(line):
            raise _ExportLeak()                 # belt and braces: a credential spelling survived; write nothing
        kind, already, tightened = append_export(line.encode("ascii"), tid, lock_wait_s)
    except Exception as exc:
        err = type(exc).__name__
        log_event("task_export_failed", task_id=tid, error=err)
        return {"ok": False, "at": round(time.time(), 3), "error": err}
    extra = {**({"already": True} if already else {}), **({"tightened": tightened} if tightened else {})}
    log_event("task_exported", task_id=tid, path_kind=kind, events=len(rec["events"]), logs=rec["logs"] == "included",
              **extra)
    return {"ok": True, "at": round(time.time(), 3), "path_kind": kind, **extra,
            **({"logs_withheld": True} if rec["logs"] != "included" else {}),
            **({"prompt_withheld": True} if rec["prompt"] is None
               and rec.get("withheld_reason") not in (None, EXPORT_FIELDS_WITHHELD) else {}),
            **({"fields_withheld": rec["withheld_fields"]} if rec.get("withheld_fields") else {})}


def _export_locked(d: str, meta: dict, red: "Redactor", router_run, res=None, lock_wait_s=None):
    """Export a finished task from outside its runner (status after a recovered task's logs were released, prune),
    holding the task's runner.lock so it never races the runner's own export or a recoverer. Returns the export
    status, or None when the lock is held (the runner is still finishing: it exports itself)."""
    fd = None
    try:
        fd = os.open(os.path.join(d, "runner.lock"), os.O_RDWR)
    except FileNotFoundError:
        pass
    if fd is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
    try:
        cur = _read_json(os.path.join(d, "result.json"))
        if isinstance(cur, dict):
            res = cur
        if not isinstance(res, dict):
            return None
        if (res.get("export") or {}).get("ok"):
            return res["export"]
        res["export"] = _export_task(d, meta, res, red, router_run, lock_wait_s)
        _write_json(os.path.join(d, "result.json"), res)
        return res["export"]
    finally:
        if fd is not None:
            os.close(fd)


def _current_redactor(red=None) -> "Redactor":
    """This process's credentials (its launch env, the host's token env and file) plus `red`'s."""
    toks = set(launch_tokens(os.environ)) | set(_host_tokens()) | set(red.raw if red is not None else ())
    return Redactor([t for t in toks if len(t) >= MIN_TOKEN_LEN])


def provider_redactor(extra=()) -> "Redactor":
    """Public: the run export's known-credential Redactor for another append-only record kept on this host (the
    provider's Codex transcripts, provider/transcripts.py): this process's credentials (launch env, the host's token
    env and file) plus `extra` (e.g. the provider's own owner token). Tokens shorter than MIN_TOKEN_LEN are not
    provider tokens and are left out, as _current_redactor does."""
    return _current_redactor(redact.Redactor([t for t in extra if t]))


def redact_for_export(red: "Redactor", value, limit=None, *, prose: bool = False):
    """Public: the run export's redaction of one decoded value, for other records kept for Grounds (#91's rules, one
    implementation): redact_record (every known credential, structurally; JSON-looking text that does not decode is
    WITHHELD, fail closed), then _Cap (well-known secret shapes scrubbed, each text capped at `limit`, default
    EXPORT_TEXT_CHARS). Returns (value, withheld, scrubbed counts by type, truncated count).
    prose: `value` is a free-form message text, which may well start with `[`, `{` or `"`: redacted structurally when
    it decodes, else as TEXT (every credential at every ESCAPE_DEPTH escaping), as redact_record treats the result
    prose, instead of being withheld whole."""
    cleaned, withheld = redact_known(red, value, prose=prose)
    out, scrubbed, truncated, cap_withheld = cap_for_export(cleaned, limit)
    return out, withheld + cap_withheld, scrubbed, truncated


def redact_known(red: "Redactor", value, *, prose: bool = False):
    """Public: redact_for_export's first half, (cleaned, withheld): every known credential removed (see there). A
    caller that must treat parts of one structure differently (prose texts inside structured data) runs this per part
    and then cap_for_export ONCE over the whole structure, so the credential-key scrub sees every key at every depth."""
    if prose and isinstance(value, str):
        cleaned, withheld = red.deep_count(value)
        if withheld:
            cleaned, withheld = _text_result(red, value)
        return cleaned, withheld
    return redact_record(red, value)


def cap_for_export(value, limit=None):
    """Public: redact_for_export's second half, for already-redacted values: (value, scrubbed counts, truncated,
    withheld). withheld counts JSON text the credential-key scrub could not walk safely (too many string-literal
    layers, too deep), replaced by WITHHELD."""
    cap = _Cap(limit)
    return cap.tree(value), dict(cap.scrubbed), cap.truncated, cap.withheld


def _runner_router_run(meta: dict, task_id: str) -> dict:
    """The provider's run record, fetched by the runner with its own launch env (the provider forgets it on restart,
    so it is taken while the run is fresh). A login-mode task never went through the provider."""
    if meta.get("lane"):
        return {"note": "login mode: not routed, no provider run record"}
    return fetch_run(os.environ.get("ANTHROPIC_BASE_URL") or "", os.environ.get("ANTHROPIC_AUTH_TOKEN") or "", task_id)


# --- runner (detached child process) -------------------------------------------------------------------------------

def _killpg(pgid: int, sig) -> bool:
    """Signal claude's process group; False once the group is empty."""
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return False


PS = "/bin/ps"           # absolute: MCP servers start with a thin PATH, and an unfound ps must never look like "no process"
UNKNOWN = object()       # _proc_start could not tell (ps failed or hung): never a reason to signal


def _probe_group(pgid: int) -> str:
    """'alive', 'gone', or 'foreign' (EPERM: the group exists but belongs to another user, so the id was reused)."""
    try:
        os.killpg(pgid, 0)
        return "alive"
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "foreign"


def _proc_start(pid: int):
    """The process's start time as ps prints it (lstart); None if ps ran and found no such process; UNKNOWN if ps could
    not be run or timed out. With the pid it names one process: a reused pid has a different start time."""
    try:
        # timeout guards against a hung ps; the same bound as _is_our_runner's ps call
        r = subprocess.run([PS, "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=PS_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return UNKNOWN
    out, err = r.stdout.strip(), (r.stderr or "").strip()
    if r.returncode == 0 and out:
        return out
    if r.returncode == 1 and not out and not err:
        return None                             # macOS ps for a pid with no process: exit 1, nothing printed
    return UNKNOWN                              # any other outcome (a signal, a diagnostic) is a failed ps, not "gone"


def _child_record_writer(d: str):
    """preexec_fn for claude's Popen: runs in the forked child AFTER setsid (start_new_session) and BEFORE exec, so
    child.json names the new group before Popen even returns: no window in which a dying runner leaves no record.
    Plain os calls only (it runs between fork and exec); the start time is added by _note_child afterwards."""
    path = os.path.join(d, "child.json")

    def write():
        pid = os.getpid()
        tmp = f"{path}.{pid}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, json.dumps({"pgid": pid, "start": None}).encode())
        finally:
            os.close(fd)
        os.rename(tmp, path)
    return write


def _note_child(d: str, pgid: int) -> None:
    # pid + start time: lets start() or crash recovery stop exactly this group, never a reused pid's. (The child's
    # preexec_fn already wrote the pgid before Popen returned; the pgid-only rewrite here keeps the record correct even
    # if that write was skipped, then the start time is added.)
    path = os.path.join(d, "child.json")
    _write_json(path, {"pgid": pgid, "start": None})
    start = _proc_start(pgid)
    _write_json(path, {"pgid": pgid, "start": start if isinstance(start, str) else None})


def _stop_recorded_child(d: str, grace: float) -> str:
    """Stop the claude process group a dead or aborted runner left behind. Safe against pid reuse: if the leader is
    alive it must have the recorded start time; if the leader is gone but the group still has members, the group id
    cannot have been reused (a pid is not reissued while it names a live process group). TERM, then KILL after grace.
    Returns what was done."""
    rec = _read_json(os.path.join(d, "child.json"))
    if not isinstance(rec, dict) or not isinstance(rec.get("pgid"), int) or rec["pgid"] <= 1:
        return "no child recorded"
    pgid = rec["pgid"]
    probe = _probe_group(pgid)
    if probe == "gone":
        return "child group already gone"
    if probe == "foreign":
        return "pgid reused by another user's process; not signalled"
    now_start = _proc_start(pgid)
    if now_start is UNKNOWN:
        return "start time unknown (ps failed); not signalled; the child may still be running"
    if now_start is not None:                   # the leader is alive: it must be the very process recorded
        if rec.get("start") is None:
            return "start time unknown (not recorded); not signalled; the child may still be running"
        if now_start != rec["start"]:
            return "pid reused by another process; not signalled"
    # (leader gone but group alive: the id cannot have been reused while the group exists)
    _killpg(pgid, signal.SIGTERM)
    end = time.monotonic() + grace
    while time.monotonic() < end and _probe_group(pgid) == "alive":
        time.sleep(0.1)
    if _probe_group(pgid) == "alive":
        _killpg(pgid, signal.SIGKILL)
    return "child group stopped"


def _stop_group(proc, pgid: int, grace: float) -> None:
    """SIGTERM claude's process group, wait up to `grace` for claude and the rest of the group to exit, then SIGKILL the
    group; claude is reaped either way."""
    _killpg(pgid, signal.SIGTERM)
    end = time.monotonic() + grace
    while time.monotonic() < end:
        if proc.poll() is not None and not _killpg(pgid, 0):
            return
        time.sleep(0.1)
    _killpg(pgid, signal.SIGKILL)               # escalate: something ignored SIGTERM
    proc.wait()


LAUNCH_TOKEN_KEYS = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CORTADOS_PROVIDER_TOKEN")


def launch_tokens(env) -> list:
    """The credentials in a launch environment (the runner's env is the child's launch env). Never written anywhere."""
    return [env.get(k, "") for k in LAUNCH_TOKEN_KEYS if len(env.get(k, "")) >= MIN_TOKEN_LEN]


def _launch_tokens() -> list:
    return launch_tokens(os.environ)


def credential_fingerprints(tokens) -> list:
    return sorted({hashlib.sha256(t.encode("utf-8")).hexdigest() for t in tokens if t})


# A stdout line that could not be redacted structurally is replaced by this event (still one JSON object per line, so
# the file stays a valid stream; readers skip its type).
WITHHELD_EVENT = json.dumps({"type": "cortados_withheld", "reason": redact.WITHHELD})


def _text_result(red: "Redactor", text):
    """The child's final result text, redacted as TEXT (each credential at every ESCAPE_DEPTH escaping): (text, 0),
    or (WITHHELD, 1) if text() cannot run on it or a credential is left in an encoded spelling (red.encoded_hit:
    unicode or percent escapes, base64; transcript review round 1)."""
    try:
        out = red.text(text)
        if red.encoded_hit(out):
            return redact.WITHHELD, 1
        return out, 0
    except Exception:
        return redact.WITHHELD, 1


def redact_record(red: "Redactor", value):
    """(cleaned, withheld) for one decoded stdout record. Everything goes through red.deep_count (strict: JSON-looking
    text that does not decode is withheld), EXCEPT the free-form `result` string of a type "result" record: that is
    what the orchestrator reads, and prose may well start with `[`, `{` or `"`, so it gets text() redaction instead."""
    if isinstance(value, dict) and value.get("type") == "result" and isinstance(value.get("result"), str):
        rest = {k: v for k, v in value.items() if k != "result"}
        cleaned, withheld = red.deep_count(rest)
        if not isinstance(cleaned, dict) or "result" in cleaned:   # withheld, or a key that redacted onto "result"
            return redact.WITHHELD, withheld + (0 if cleaned == redact.WITHHELD else 1)
        text, n = _text_result(red, value["result"])
        cleaned["result"] = text
        return cleaned, withheld + n
    return red.deep_count(value)


def _structural(red: "Redactor", value):
    """(serialized, withheld) for one decoded record: redacted by redact_record and re-serialized ASCII-only (so no
    U+2028 or other line separator is written literally); WITHHELD_EVENT if it cannot be walked or serialized."""
    try:
        cleaned, withheld = redact_record(red, value)
        return json.dumps(cleaned), withheld
    except (ValueError, RecursionError):
        return WITHHELD_EVENT, 1


def redact_stream_file(path: str, red: "Redactor") -> int:
    """Structural redaction of claude's stdout, returning how much was withheld (result.json records it as
    redact_unparsed_lines). A legacy `--output-format json` record (one object, maybe pretty-printed) is parsed whole;
    otherwise each stream-json record (split on "\n" only: a JSON line holds no raw newline, but may hold U+2028) is
    parsed, its strings redacted (red.deep_count, which also decodes JSON held inside strings) and re-serialized. Fail
    closed: a record that does not parse, or is too deep to decode or walk, is replaced wholesale by WITHHELD_EVENT
    and counted, never redacted as text (a credential escaped more often than the raw pass matches would survive).
    redact_file runs after this as the second layer."""
    if not red.tokens or not os.path.exists(path):
        return 0
    with open(path, encoding="utf-8", errors="replace", newline="") as src:
        whole = src.read()
    withheld = 0
    try:
        legacy = json.loads(whole) if whole.strip() else None
    except (ValueError, RecursionError):
        legacy = None
    if isinstance(legacy, dict):
        text, withheld = _structural(red, legacy)
        text += "\n"
    else:
        out = []
        for line in whole.split("\n"):
            body = line.rstrip("\r")
            if not body.strip():
                out.append(body)
                continue
            try:
                record = json.loads(body)
            except (ValueError, RecursionError):
                out.append(WITHHELD_EVENT)
                withheld += 1
                continue
            cleaned, n = _structural(red, record)
            out.append(cleaned)
            withheld += n
        text = "\n".join(out)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as dst:
            dst.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return withheld


def redact_file(path: str, red: "Redactor", chunk: int = 1 << 20) -> None:
    """Rewrite `path` with every token replaced, streaming (a carried overlap keeps a token split across chunks whole),
    via a unique temp file and an atomic rename."""
    if not red.tokens or not os.path.exists(path):
        return
    longest = max(len(t) for t in red.tokens)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with open(path, encoding="utf-8", errors="replace", newline="") as src, \
                os.fdopen(fd, "w", encoding="utf-8", newline="") as dst:
            buf = ""
            while True:
                block = src.read(chunk)
                buf += block
                # Decide matches only where a longest credential would fit entirely inside the buffer: a match that
                # starts before `cut` is final; text from the first undecided position on is carried, still raw.
                cut = len(buf) if not block else max(0, len(buf) - longest + 1)
                out, pos = [], 0
                for m in red._re.finditer(buf):
                    if m.start() >= cut:
                        break
                    out.append(buf[pos:m.start()])
                    out.append("***")
                    pos = m.end()
                emit_to = max(pos, cut)
                out.append(buf[pos:emit_to])
                dst.write("".join(out))
                buf = buf[emit_to:]
                if not block:
                    break
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def parse_output(raw: str):
    """(output, error): claude's result record, or why stdout is not one. stdout is `--output-format stream-json`
    (one event per line, the result record last) or, for a task started before that, the single `json` record. A
    valid record is an object with type "result", a boolean is_error and a string result."""
    raw = raw.strip()
    if not raw:
        return None, "the child printed nothing on stdout (no result record)"
    # The whole of stdout first: a legacy record (also pretty-printed over several lines) or a one-line stream. Then
    # stream records, split on "\n" only (str.splitlines would also split inside a record at U+2028/U+2029).
    try:
        out = json.loads(raw)
    except (ValueError, RecursionError):
        out = None
        lines = raw.split("\n")
        for line in reversed(lines):
            try:
                ev = json.loads(line)
            except (ValueError, RecursionError):  # not the result record (a deep line overflows json.loads)
                continue
            if isinstance(ev, dict) and ev.get("type") == "result":
                out = ev
                break
        if out is None:
            if len(lines) == 1:
                return None, "stdout is not the JSON result claude -p --output-format json prints; see stdout_log"
            return None, "stdout has no result record (the event stream ended without one); see stdout_log"
    if not isinstance(out, dict):
        return None, f"stdout is JSON but not a result record ({type(out).__name__})"
    if out.get("type") != "result" or not isinstance(out.get("is_error"), bool) or not isinstance(out.get("result"), str):
        return out, "stdout is not a claude result record (needs type 'result', boolean is_error, string result)"
    return out, None


# Tools whose input names the file they change, and the input key holding it (Claude Code 2.1.316 built-ins).
WRITE_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
MAX_ACTIVITY_PATHS = 50     # paths kept per list: enough to see what happened, bounded because it goes into status
# Claude in Chrome's tools (a chrome child's only browser surface) and what they answer while the extension is not
# attached to the browser. A child whose browser calls all came back with this did no browser work, whatever its result
# text then claims (seen live 2026-11-08: `tabs_context_mcp` answered it and the task ended "succeeded"). It is matched
# in the TOOL RESULTS of those tools only, never in the model's own text.
CHROME_TOOL_PREFIX = "mcp__claude-in-chrome__"
BROWSER_DISCONNECTED = "Browser extension is not connected"
# The whole result text of a disconnected tool, as Claude in Chrome returns it (tabs_context_mcp, 2026-11-08). A
# successful result is matched only against these exactly (stripped): a page that merely quotes the phrase (read_page,
# get_page_text) is website content, not a disconnection.
BROWSER_DISCONNECTED_TEXTS = frozenset({
    BROWSER_DISCONNECTED, BROWSER_DISCONNECTED + ".",
    BROWSER_DISCONNECTED + ". Please ensure the Claude in Chrome extension is installed and connected.",
})


# --- denied tool calls sorted by cause (#166, docs/proposals/166-BLOCKED-STATE.md §2) --------------------------------
#
# A child whose tool calls were denied did not do the work they were for, whatever its result text says. WHY they were
# denied decides what happens next (stage B: the `blocked` state): the auto-mode safety classifier gave no verdict (an
# outage, or no check in this session: run the task again later), it gave a verdict (a policy: for the owner), or the
# permission mode / a rule / a hook / no approval surface refused the call (deterministic). Structured evidence first:
# Claude Code's `system/permission_denied` event (present since 2.1.333: tool_name, tool_use_id, agent_id?,
# decision_reason_type?, decision_reason_code?, decision_reason?, message), then the denied call's own tool_result text
# against the tables below, pinned per Claude Code version as BROWSER_DISCONNECTED_TEXTS is. A tool_use_id is a denial
# only when the result record's `permission_denials` or such an event names it: a tool result that merely quotes a
# denial text is page content. Read from the installed CLI binaries with python3 -I string searches (no session
# opened), 2026-12-01; tests/fixtures/claude-denial-texts.json holds the same facts and the fake claude emits them, and
# tests/test_child_tasks.py checks the two agree. A new version with new texts: add them to both, with the version.
CLAUDE_DENIAL_TEXTS_VERSION = "2.1.333"
DENIAL_EVENT = "permission_denied"           # the system event's subtype
DENIAL_EVENT_FIELDS = ("tool_name", "tool_use_id", "agent_id", "decision_reason_type", "decision_reason_code",
                       "decision_reason", "message")
DENIAL_CAUSES = ("classifier_unavailable", "policy", "mode", "other")
# decision_reason_code values that say the classifier gave NO verdict (2.1.333: "all four come with
# decision_reason_type 'classifier' and do not mean the call was judged unsafe"); the last three end the turn after
# ten no-verdict responses (the record then carries stopped_by_permission_check).
CLASSIFIER_UNAVAILABLE_CODES = frozenset({"auto_mode_no_check_in_session", "auto_mode_stop_no_check_in_session",
                                          "auto_mode_stop_no_result_for_calls", "auto_mode_stop_no_verdict"})
# Deterministic: the transcript is too long for the classifier; a retry reproduces it, so it sorts as `mode`.
CLASSIFIER_TOO_LONG_CODE = "classifier_transcript_too_long"
# Claude Code prefixes some rejection messages with this ($6a in 2.1.333): stripped before a text is matched.
DENIAL_BLOCKED_PREFIX = "Blocked: "
# Each entry: the text as the CLI holds it, how a tool_result (or the event's message) matches it ("prefix": the text
# begins with it; "contains": the fixed fragment of a template whose variable part comes first) and the CLI version
# it was read from. The 2.1.332 entry is the template behind the text #166 quotes ("<model> is temporarily
# unavailable, so auto mode cannot determine the safety of <tool>"), still present in 2.1.333.
CLASSIFIER_UNAVAILABLE_TEXTS = (
    {"text": "Classifier unavailable", "match": "prefix", "version": "2.1.333"},
    {"text": "Auto mode could not evaluate this action and is blocking it for safety", "match": "prefix", "version": "2.1.333"},
    {"text": "Auto mode unavailable — stopped after repeated responses with no safety verdict", "match": "prefix",
     "version": "2.1.333"},
    {"text": "Auto mode is unavailable: the server returned no safety verdict for ", "match": "prefix", "version": "2.1.333"},
    {"text": "Auto mode is unavailable: its safety check does not run for this session, so ", "match": "prefix",
     "version": "2.1.333"},
    {"text": " is temporarily unavailable, so auto mode cannot determine the safety of ", "match": "contains",
     "version": "2.1.332"},
)
# The no-approval-surface texts (the permission mode: the #140 case) and the transcript-too-long text (same as its code).
MODE_DENIAL_TEXTS = (
    {"text": "Permission for this tool use was denied.", "match": "prefix", "version": "2.1.333"},
    {"text": "no approval surface in this session; permission request denied automatically", "match": "prefix",
     "version": "2.1.333"},
    {"text": "nobody can be asked in this headless run; a call that needs a person's approval was denied automatically",
     "match": "prefix", "version": "2.1.333"},
    {"text": "Auto mode classifier transcript exceeded context window", "match": "prefix", "version": "2.1.333"},
)
DENIAL_REASON_CHARS = 200                  # of the reason text kept per denial (status, result.json, export)
DENIAL_INPUT_CHARS = 200                   # of a Bash command kept as the denial's input summary
DENIAL_LOG_REASON_CHARS = 80               # of the reason in a denial_unclassified event
# Result activity keeps MAX_ACTIVITY_PATHS denial items (§3.1); the in-memory summary and export keep all.
SYNTHETIC_DENIAL_CODE = "stopped_by_permission_check"
# A policy verdict's category: the reason's leading `Title Case Words:` or `[category]`, else its first line.
_POLICY_CATEGORY_RE = re.compile(r"^\s*(?:\[([^\]\n]{1,80})\]|((?:[A-Z][\w'-]*)(?:[ /-][A-Z][\w'-]*){0,5}):)")


def _denial_text_match(text, table) -> bool:
    """Does a denial text (a tool_result's, or the event's message / reason) match an entry of `table`? The whole text
    or its start for "prefix" entries, anywhere for "contains" ones; a leading DENIAL_BLOCKED_PREFIX is dropped first."""
    if not isinstance(text, str):
        return False
    t = text.strip()
    if t.startswith(DENIAL_BLOCKED_PREFIX):
        t = t[len(DENIAL_BLOCKED_PREFIX):].lstrip()
    for entry in table:
        if entry["match"] == "contains":
            if entry["text"] in t:
                return True
        elif t.startswith(entry["text"]):
            return True
    return False


def denial_input_summary(tool, inp):
    """A short, path-or-command-only summary of a denied call's input: Bash -> the command's first DENIAL_INPUT_CHARS;
    a write tool -> its path; anything else -> the input's key names (never their values). None without an input."""
    if not isinstance(inp, dict):
        return None
    if tool == "Bash":
        cmd = inp.get("command")
        return (cmd if isinstance(cmd, str) else str(cmd) if cmd is not None else "")[:DENIAL_INPUT_CHARS]
    key = WRITE_TOOLS.get(tool)
    if key and isinstance(inp.get(key), str):
        return inp[key][:DENIAL_INPUT_CHARS]
    return ", ".join(sorted(str(k) for k in inp))[:DENIAL_INPUT_CHARS]


def policy_category(reason):
    """The category of a policy verdict's reason text: `Data Exfiltration: ...` -> "Data Exfiltration",
    `[Destructive Command] ...` -> "Destructive Command", else the first non-empty line (capped); None for no text."""
    if not isinstance(reason, str) or not reason.strip():
        return None
    m = _POLICY_CATEGORY_RE.match(reason)
    if m:
        return m.group(1) or m.group(2)
    return _error_line(reason)[:120]


def classify_denial(event, result_text):
    """(cause, code, type, reason, category) for one denied call: the rule of docs/proposals/166-BLOCKED-STATE.md §2,
    first match decides. `event`: its system/permission_denied event (None for a CLI without one); `result_text`:
    the text of its own tool_result (None when it got none)."""
    if isinstance(event, dict):
        typ = event.get("decision_reason_type")
        code = event.get("decision_reason_code")
        typ = typ if isinstance(typ, str) else None
        code = code if isinstance(code, str) else None
        reason = next((event[k] for k in ("decision_reason", "message") if isinstance(event.get(k), str) and event[k]),
                      result_text if isinstance(result_text, str) else "")
        if typ == "classifier":
            if code in CLASSIFIER_UNAVAILABLE_CODES:
                return "classifier_unavailable", code, typ, reason, None
            if code is None:
                # No code: a verdict (policy), UNLESS the event's own text is an unavailability text: the schema says a
                # single refusal during an outage carries no code either (2.1.333), and that is not a judgment.
                if any(_denial_text_match(event.get(k), CLASSIFIER_UNAVAILABLE_TEXTS)
                       for k in ("message", "decision_reason")):
                    return "classifier_unavailable", None, typ, reason, None
                return "policy", None, typ, reason, policy_category(reason)
            return "mode", code, typ, reason, None      # classifier_transcript_too_long, or any other code: deterministic
        return "mode", code, typ, reason, None          # mode, rule, hook, asyncAgent, or any other value
    text = result_text if isinstance(result_text, str) else ""
    if _denial_text_match(text, CLASSIFIER_UNAVAILABLE_TEXTS):
        return "classifier_unavailable", None, None, text, None
    if _denial_text_match(text, MODE_DENIAL_TEXTS):
        return "mode", None, None, text, None
    return "other", None, None, text, None


def denial_counts(denials) -> dict:
    """{"total", "by_cause": {cause: n for every cause}} of a denials list (status, the finished event, the watch row)."""
    by = {c: 0 for c in DENIAL_CAUSES}
    n = 0
    for d in denials or []:
        if isinstance(d, dict):
            n += 1
            by[d.get("cause") if d.get("cause") in by else "other"] += 1
    return {"total": n, "by_cause": by}


def _sort_denials(record, events, results, inputs, names, sub_ids, attempt: int = 1) -> list:
    """The §2 list for one attempt of a stream: one entry per denied tool_use_id, in the result record's order (then
    events the record does not name), each sorted by classify_denial and tagged with the `attempt`; plus the synthetic
    stopped_by_permission_check entry when the record says the permission check ended the turn and names no denial."""
    record = record if isinstance(record, dict) else {}
    listed = record.get("permission_denials") if isinstance(record.get("permission_denials"), list) else []
    order, rec_rows = [], {}
    for x in listed:
        if isinstance(x, dict) and isinstance(x.get("tool_use_id"), str) and x["tool_use_id"] not in rec_rows:
            rec_rows[x["tool_use_id"]] = x
            order.append(x["tool_use_id"])
    for tid in events:
        if tid not in rec_rows:
            order.append(tid)
    stopped = record.get("stopped_by_permission_check") is True
    out = []
    for tid in order:
        row, ev = rec_rows.get(tid, {}), events.get(tid)
        tool = names.get(tid) or row.get("tool_name") or (ev or {}).get("tool_name")
        tool = str(tool) if tool is not None else None
        text, _ = results.get(tid, (None, None))
        cause, code, typ, reason, category = classify_denial(ev, text)
        inp = inputs.get(tid) if tid in inputs else row.get("tool_input")
        out.append({"tool": tool, "tool_use_id": tid, "cause": cause, "code": code, "type": typ,
                    "reason": reason[:DENIAL_REASON_CHARS] if isinstance(reason, str) and reason else None,
                    "category": category, "input": denial_input_summary(tool, inp),
                    "in_subagent": tid in sub_ids or bool((ev or {}).get("agent_id")), "attempt": attempt,
                    "ends_turn": False})
    if stopped and not out:
        # The circuit breaker ended the turn with no denial recorded: never read as success (§2 rule 4).
        out.append({"tool": None, "tool_use_id": None, "cause": "classifier_unavailable", "code": SYNTHETIC_DENIAL_CODE,
                    "type": None, "reason": None, "category": None, "input": None, "in_subagent": False,
                    "attempt": attempt, "ends_turn": True})
    elif stopped:
        out[-1]["ends_turn"] = True
    return out


def _cap_strings(value, n: int):
    """`value` with every string in it (at any depth) cut to n characters: an owner-actions input stays readable."""
    if isinstance(value, str):
        return value[:n]
    if isinstance(value, list):
        return [_cap_strings(v, n) for v in value]
    if isinstance(value, dict):
        return {str(k)[:n]: _cap_strings(v, n) for k, v in value.items()}
    return value


def _owner_actions(d: str, denials, inputs, cwd, red: "Redactor") -> list:
    """The §5.1 record of each policy-denied call, written to <task dir>/OWNER_ACTIONS_FILE (0600: _write_json's temp
    file) and returned: id (8 hex), tool, tool_use_id, the FULL tool input (redacted again here, each string capped),
    cwd, category, reason, attempt, decision null (stage D decides). The owner approves or rejects exactly these."""
    out, occurrences, used = [], {}, set()
    for dn in denials or []:
        if not isinstance(dn, dict) or dn.get("cause") != "policy":
            continue
        tid = dn.get("tool_use_id")
        key = json.dumps(tid, sort_keys=True)
        occurrence = occurrences.get(key, 0)
        occurrences[key] = occurrence + 1
        seed = json.dumps([os.path.basename(d), tid, occurrence], sort_keys=True).encode("utf-8")
        number = int(hashlib.sha256(seed).hexdigest()[:8], 16)
        # Stable stream order resolves both duplicate/missing tool ids and truncated hash collisions.
        while number in used:
            number = (number + 1) % (1 << 32)
        used.add(number)
        inp = (inputs or {}).get(tid) if isinstance(inputs, dict) else None
        out.append({"id": f"{number:08x}", "tool": dn.get("tool"), "tool_use_id": tid,
                    "input": red.deep(_cap_strings(inp, OWNER_ACTION_INPUT_CHARS)), "cwd": cwd,
                    "category": dn.get("category"), "reason": dn.get("reason"), "attempt": dn.get("attempt", 1),
                    "decision": None})
    path = os.path.join(d, OWNER_ACTIONS_FILE)
    # Serialize the read/merge/write, not just the atomic rename: a recorded decision must survive.
    fd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        # Bound recovery parsing to 1 MiB (+ one overflow byte). Larger records are
        # preserved for inspection, not trusted as decisions; an unbounded read can exhaust status/watch.
        corrupt = False
        try:
            with open(path, "rb") as f:
                raw = f.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("owner actions exceed recovery budget")
            recorded = json.loads(raw.decode("utf-8"))
            if not isinstance(recorded, list):
                raise ValueError("owner actions must be a list")
        except FileNotFoundError:
            recorded = []
        except (OSError, ValueError, RecursionError):
            recorded, corrupt = [], True
        valid = [a for a in recorded if isinstance(a, dict) and isinstance(a.get("id"), str)]
        if corrupt or len(valid) != len(recorded):
            backup = path + ".corrupt"
            # Never overwrite evidence from an earlier corrupt record.
            if os.path.lexists(backup):
                raise FileExistsError(backup)
            os.chmod(path, 0o600)
            os.rename(path, backup)
        decided = {a["id"]: a for a in valid if a.get("decision") is not None}
        out = [decided.pop(a["id"], a) for a in out]
        out.extend(decided.values())
        _write_json(path, out)
    finally:
        os.close(fd)
    return out


def _result_text(block: dict) -> str:
    """The text of a tool_result block: a plain string, or the text parts of a content list."""
    c = block.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(p["text"] for p in c if isinstance(p, dict) and isinstance(p.get("text"), str))
    return ""


def _is_browser_disconnected(block: dict) -> bool:
    """A chrome tool_result that is structurally the extension's disconnect error: an error result naming it, or a
    result whose entire text is the known message. Never a substring of ordinary (page) content."""
    text = _result_text(block)
    if block.get("is_error") is True:
        return BROWSER_DISCONNECTED in text
    return text.strip() in BROWSER_DISCONNECTED_TEXTS


def browser_disconnected_reason(calls: dict) -> str:
    """The task's error text when its Claude in Chrome tools reported no connected extension."""
    names = ", ".join(sorted(t[len(CHROME_TOOL_PREFIX):] if t.startswith(CHROME_TOOL_PREFIX) else t for t in calls))
    return (f"Claude in Chrome was not connected: {sum(calls.values())} browser tool call(s) ({names}) returned "
            f"'{BROWSER_DISCONNECTED}', so no browser work was done, whatever the result text says. Open Chrome on the "
            "host with the Claude extension attached and start the task again.")


# A child whose last request failed at the API (#97). Claude Code then prints a result record whose TEXT is the error
# ("API Error: <status> <message>"), with subtype "success" and is_error true or false depending on its version (seen
# live 2026-11-10: a pinned gpt-6.1-sol child's Codex turn failed, the provider closed the conversation, and the result
# text was exactly the provider's terminal refusal, printed twice; is_error false, exit 0, so the task "succeeded").
# The error is matched on the FIRST LINE of the result only: an answer that merely quotes an API error further down is
# a normal answer.
API_ERROR_PREFIX = "API Error:"
# The provider's own terminal (never retried) refusals of a conversation it closed, as a client prints them: with or
# without Claude Code's prefix (provider/server.py: Registry.failure, the "closed while waiting" LostSession).
TERMINAL_CONVERSATION_RE = re.compile(
    r"\bconversation (?:[0-9a-f]+ failed at \d\d:\d\d:\d\d \([^\n]*\) and was closed: "
    r"|was closed while this request waited for it; )start a new conversation\b")
# The refusal reason the provider records for a request on a failed conversation (server._failed_reason's fixed
# prefix; the allowlisted diagnostic follows). TERMINAL_STATUS / TERMINAL_ERROR there.
TERMINAL_REFUSAL_PREFIX = "the conversation already failed (terminal)"
TERMINAL_REFUSAL_STATUS = 400
TERMINAL_REFUSAL_TYPE = "invalid_request_error"
ERROR_LINE_CHARS = 500              # the `error` text made from a result: one line, capped (the full text stays in result)
# The `message.model` Claude Code puts on an assistant message IT wrote (its API-error text), not the model: the
# text rule of result_error() needs the child's own last message to be one (summarize_stream's last_message_synthetic),
# because a real answer can begin with "API Error: 429 means ..." (a false positive reported on the first version).
SYNTHETIC_MODEL = "<synthetic>"


def _error_line(text: str) -> str:
    """The first non-empty line of a result text, capped at ERROR_LINE_CHARS (the full text stays in `result`)."""
    first = text.strip().split("\n", 1)[0].strip()
    return first if len(first) <= ERROR_LINE_CHARS else first[:ERROR_LINE_CHARS - 1] + "…"


def result_error(out, activity=None) -> "str | None":
    """Why a parsed result record is an error, else None (#97): the record says so (is_error true), or its text IS an
    API error (first line "API Error: ..." as Claude Code prints one, or the provider's terminal-conversation refusal)
    AND the stream summary (`activity`) shows the child's own last message was Claude Code's synthetic error message
    (last_message_synthetic). The text alone never decides: a model's answer may begin "API Error: 429 means ...",
    and a stored record with no stream evidence (an older runner's) keeps its state. A result that only quotes an
    API error inside a normal answer is not matched either: the first line decides."""
    if not isinstance(out, dict) or out.get("type") != "result":
        return None
    text = out.get("result")
    first = _error_line(text) if isinstance(text, str) else ""
    if out.get("is_error") is True:
        return first or f"the child's result record is an error (subtype {out.get('subtype')!r}) with no text"
    synthetic = isinstance(activity, dict) and activity.get("last_message_synthetic") is True
    if synthetic and (first.startswith(API_ERROR_PREFIX) or TERMINAL_CONVERSATION_RE.search(first)):
        return first
    return None


def terminal_refusal(router_run) -> "str | None":
    """The provider's last recorded refusal of this run, if it was a terminal one (a request on a conversation the
    provider had closed: TERMINAL_REFUSAL_*), as text; else None."""
    refusals = router_run.get("refusals") if isinstance(router_run, dict) else None
    if not isinstance(refusals, list) or not refusals or not isinstance(refusals[-1], dict):
        return None
    last = refusals[-1]
    reason = last.get("reason")
    if (last.get("status") == TERMINAL_REFUSAL_STATUS and last.get("type") == TERMINAL_REFUSAL_TYPE
            and isinstance(reason, str) and reason.startswith(TERMINAL_REFUSAL_PREFIX)):
        return f"HTTP {last.get('status')} {last.get('type')}: {reason}"
    return None


def unanswered_terminal_refusal(router_run, activity) -> "str | None":
    """Rule (c) of #97: the run's last request was refused with a terminal error and the child's own conversation never
    got a later answer (its last message event is not an assistant message: the tool results it delivered, or its
    first request, were never answered). A terminal refusal of a subagent's conversation while the child's own went on
    to answer is NOT this: the child's last message event is its answer. Only the runner can apply it (it has the run
    record and the stream); a result text that is the error is caught by result_error() without it."""
    reason = terminal_refusal(router_run)
    if reason is None or not isinstance(activity, dict):
        return None
    if activity.get("last_message") == "assistant":
        return None
    return (f"the provider refused the run's last request with a terminal error and the child's last request was never "
            f"answered: {reason}")


def summarize_stream(path: str, cwd: str) -> dict:
    """What the child really did, from its stream-json events: tool_use counts by tool, how many tool results were
    errors, the permission mode it actually ran in (the last one a system event named), and its file writes. A write
    counts as done only when its tool_result (matched by tool_use id) came back without an error: `files_written` and
    `writes_outside_cwd` hold those; a write whose result was an error, or that never got one, is in
    `write_attempts_unconfirmed` with its outcome. A `result` saying "done" proves nothing on its own; this does.
    Attempts (#166 stage C, §4.3): the runner's own ATTEMPT_EVENT line starts attempt n; every denial is tagged with
    its attempt and the result record, denied events, tool results and inputs are scoped per attempt (a resumed session
    may reuse tool_use ids), while `tool_uses` / `files_written` stay cumulative. `attempt` is the LAST attempt (the one
    the §3.1 rule reads) and `attempt_tool_calls` its own number of tool calls; an ATTEMPT_FAILED_EVENT (a launch that
    produced no result record) hands the pointer back to the attempt before it."""
    tool_uses: dict = {}
    errors = 0
    mode = None
    attempts: dict = {}                     # tool_use id -> resolved path, in call order (dicts keep insertion order)
    outcome: dict = {}                      # tool_use id -> "ok" | "failed"
    names: dict = {}                        # tool_use id -> tool name (to read a tool_result as its tool's answer)
    disconnected: dict = {}                 # chrome tool name -> results saying BROWSER_DISCONNECTED
    last_message = None                     # type of the child's OWN last message event (subagent events excluded)
    last_synthetic = None                   # ... and whether it is Claude Code's own (model "<synthetic>") message
    root = os.path.realpath(cwd)

    def new_scope():
        return {"denied_events": {},        # tool_use id -> its system/permission_denied event (#166)
                "results": {},              # tool_use id -> (text, is_error) of its FIRST tool_result
                "inputs": {},               # tool_use id -> the call's input (for the denial's input summary)
                "names": {},                # tool_use id -> tool name, this attempt's
                "sub_ids": set(),           # tool_use ids of calls made inside a subagent (parent_tool_use_id)
                "record": None,             # the attempt's result record (its last `result` event)
                "calls": 0}                 # tool calls made in this attempt
    scopes: dict = {1: new_scope()}         # attempt number -> its scope, in order of first sight
    attempt = 1
    for line in _attempt_lines(path):
        try:
            ev = json.loads(line)
        except (ValueError, RecursionError):  # not an event, or nested too deep to be one: skipped
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("type")
        if kind in (ATTEMPT_EVENT, ATTEMPT_FAILED_EVENT):
            n = ev.get("n")
            if isinstance(n, int) and not isinstance(n, bool) and n >= 1:
                attempt = n if kind == ATTEMPT_EVENT else max(1, n - 1)
                scopes.setdefault(attempt, new_scope())
            continue
        sc = scopes[attempt]
        if kind == "system" and isinstance(ev.get("permissionMode"), str):
            mode = ev["permissionMode"]
        if kind == "system" and ev.get("subtype") == DENIAL_EVENT and isinstance(ev.get("tool_use_id"), str):
            sc["denied_events"].setdefault(ev["tool_use_id"], ev)
        if kind == "result":
            sc["record"] = ev
        if kind in ("assistant", "user") and not ev.get("parent_tool_use_id"):
            # A conversation that ended answered ends with an assistant message; one whose last request failed
            # ends with the tool results it delivered (a user message), or with no message at all (#97, rule c).
            # A subagent's events carry parent_tool_use_id and say nothing about the child's own conversation.
            # An assistant message the CLI wrote itself (its "API Error: ..." text) carries model "<synthetic>";
            # that, not the text, is what lets result_error() call a result text an error.
            last_message = kind
            last_synthetic = kind == "assistant" and (ev.get("message") or {}).get("model") == SYNTHETIC_MODEL
        content = (ev.get("message") or {}).get("content") if kind in ("assistant", "user") else None
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if kind == "assistant" and b.get("type") == "tool_use":
                name = str(b.get("name") or "?")
                tool_uses[name] = tool_uses.get(name, 0) + 1
                sc["calls"] += 1
                key = WRITE_TOOLS.get(name)
                target = (b.get("input") or {}).get(key) if key and isinstance(b.get("input"), dict) else None
                if isinstance(target, str) and target and isinstance(b.get("id"), str):
                    attempts[b["id"]] = os.path.realpath(os.path.join(cwd, os.path.expanduser(target)))
                if isinstance(b.get("id"), str):
                    names[b["id"]] = name
                    sc["names"][b["id"]] = name
                    sc["inputs"][b["id"]] = b.get("input")
                    if ev.get("parent_tool_use_id"):
                        sc["sub_ids"].add(b["id"])
            elif kind == "user" and b.get("type") == "tool_result":
                if b.get("is_error"):
                    errors += 1
                tid = b.get("tool_use_id")
                if isinstance(tid, str) and tid not in sc["results"]:
                    sc["results"][tid] = (_result_text(b), bool(b.get("is_error")))
                if tid in attempts and tid not in outcome:
                    outcome[tid] = "failed" if b.get("is_error") else "ok"
                tool = names.get(tid)
                if (isinstance(tool, str) and tool.startswith(CHROME_TOOL_PREFIX)
                        and _is_browser_disconnected(b)):
                    disconnected[tool] = disconnected.get(tool, 0) + 1
    written = [p for i, p in attempts.items() if outcome.get(i) == "ok"]
    unconfirmed = [{"path": p, "outcome": outcome.get(i, "unresolved")} for i, p in attempts.items()
                   if outcome.get(i) != "ok"]
    outside = [p for p in written if os.path.commonpath([root, p]) != root]
    out = {"tool_uses": tool_uses, "tool_errors": errors, "effective_permission_mode": mode,
           "files_written": written[:MAX_ACTIVITY_PATHS], "writes_outside_cwd": outside[:MAX_ACTIVITY_PATHS],
           "write_attempts_unconfirmed": unconfirmed[:MAX_ACTIVITY_PATHS], "last_message": last_message,
           "last_message_synthetic": last_synthetic,
           "attempt": attempt, "attempt_tool_calls": scopes[attempt]["calls"]}   # the last attempt (#166 stage C)
    if disconnected:
        out["browser_disconnected"] = disconnected   # present only when seen: classify() fails the task on it
    denials, policy = [], {}
    for n in sorted(scopes):
        sc = scopes[n]
        rows = _sort_denials(sc["record"], sc["denied_events"], sc["results"], sc["inputs"], sc["names"], sc["sub_ids"],
                             attempt=n)
        denials += rows
        record = sc["record"]
        rec_inputs = {x.get("tool_use_id"): x.get("tool_input") for x in
                      ((record or {}).get("permission_denials") if isinstance((record or {}).get("permission_denials"), list) else [])
                      if isinstance(x, dict)}
        policy.update({d["tool_use_id"]: sc["inputs"].get(d["tool_use_id"], rec_inputs.get(d["tool_use_id"]))
                       for d in rows if d.get("cause") == "policy" and isinstance(d.get("tool_use_id"), str)})
    if denials:
        out["denials"] = denials                     # present only when seen (#166): status, warnings, the export
        if policy:
            # the FULL inputs of the policy-denied calls, for the runner's owner-actions record (§5.1); the runner
            # pops this before the activity is published (it is redacted with the rest of the activity first)
            out["policy_inputs"] = policy
    return out


class _CancelledBeforeSpawn(Exception):
    pass


class _QueueTimeout(Exception):
    pass


def _acquire_chrome_lock(d: str, path: str, flag: dict):
    """Take the host's Chrome lock (one browser child at a time), polling so a cancel is noticed while queued. The
    QUEUED_MARKER in the task dir shows the wait in task_status. Returns the lock fd (closing it releases the lock)."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    marker = os.path.join(d, QUEUED_MARKER)
    end = time.monotonic() + CHROME_QUEUE_MAX_S
    queued = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                pass
            if not queued:
                open(marker, "w").close()
                queued = True
            if flag["pre"] or os.path.exists(os.path.join(d, "cancelled")):
                raise _CancelledBeforeSpawn()
            if time.monotonic() >= end:
                raise _QueueTimeout()
            time.sleep(CHROME_QUEUE_POLL_S)
    except BaseException:
        os.close(fd)
        raise
    finally:
        if queued:
            try:
                os.unlink(marker)
            except FileNotFoundError:
                pass


def _prepare_run(d: str, spec: dict) -> None:
    """Before the spawn, on the execution host: create the workspace (clone/fetch/worktree or plain folder) and
    point the spec and meta at it; then, for a chrome child, the fail-closed project settings check the start could
    not make while the folder did not exist. Raises WorkspaceError / TaskError: the task fails without a spawn.
    Returns the URL a Stack push may use (workspaces.trusted_push_url), decided here before the child exists and kept
    by the runner in memory only (#161 review round 3: every file of the task is writable by the worker), or None."""
    ws_spec, root = spec.get("workspace"), spec.get("workspace_root")
    push_url = None
    if ws_spec:
        ws = workspaces.prepare(ws_spec, root)
        push_url = workspaces.trusted_push_url(ws_spec, ws)
        _write_json(os.path.join(d, WORKSPACE_FILE), ws)
        ev = spec.get("event") or {}
        workspaces.update_index(root, {**ws, **({"client": ev["client"]} if ev.get("client") else {})})
        spec["cwd"] = ws["path"]
        spec["event"]["cwd"] = ws["path"]
        _write_json(os.path.join(d, "cmd.json"), spec)
        meta = _read_json(os.path.join(d, "meta.json")) or {}
        meta["cwd"] = ws["path"]
        _write_json(os.path.join(d, "meta.json"), meta)
    if spec.get("chrome"):
        check_login_settings(spec["cwd"])
    return push_url


STEER_POLL_S = 1.0          # how often the runner looks for notes the child's hook marked delivered


def _log_deliveries(d: str, seen: set) -> None:
    """A `steer_delivered` event (metadata only: task id and note id) for each id the steering hook newly marked."""
    try:
        ids = steer_notes.delivered_ids(d)
    except (OSError, steer_notes.SteerError):
        return                                  # unreadable now: the next pass (or the final one) tries again
    for sid in ids:
        if sid not in seen and STEER_ID_RE.fullmatch(sid):
            seen.add(sid)
            log_event("steer_delivered", task_id=os.path.basename(d), steer_id=sid)


# --- the runner's attempt loop (#166 stage C, docs/proposals/166-BLOCKED-STATE.md §4) --------------------------------

SESSION_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")   # a result record's session_id goes on argv (--resume): shape-checked
ATTEMPT_PROMPT = "prompt-attempt-{n}.txt"               # in the task dir: the stdin of attempt n > 1 (0600, redacted at the end)


def _requeue_wait(d: str, next_at: float, deadline: float, flag: dict, sleep=time.sleep, clock=time.time,
                  mono=time.monotonic) -> str:
    """The re-queue wait (§4.1): sleep until `next_at` (an epoch on `clock`), checking the cancelled marker (and a
    SIGTERM the runner latched in flag["pre"]) and the task's max_s `deadline` (on `mono`) every REQUEUE_POLL_S.
    Returns "ready", "cancelled" or "deadline". The clocks are seams for the tests' fake clock."""
    while True:
        if flag.get("pre") or os.path.exists(os.path.join(d, "cancelled")):
            return "cancelled"
        if mono() >= deadline:
            return "deadline"
        left = next_at - clock()
        if left <= 0:
            return "ready"
        sleep(min(REQUEUE_POLL_S, left))


def _requeue_delay(rq: dict, attempt: int) -> float:
    """The backoff before the retry after `attempt` (1-based): the schedule's delay for that retry (the last one
    repeated past the end), with ±jitter applied. Never negative."""
    delays = rq.get("delays_s") if isinstance(rq.get("delays_s"), list) and rq["delays_s"] else list(REQUEUE_DELAYS_S)
    base = float(delays[min(attempt - 1, len(delays) - 1)])
    jitter = float(rq.get("jitter", REQUEUE_JITTER))
    return max(0.0, base * (1.0 + random.uniform(-jitter, jitter)))


def _requeue_refusal(rq: dict, attempt: int, denials: list, delay_s: float, left_s: float):
    """Why the runner may NOT retry after `attempt` (§4.4; one of REQUEUE_STOPPED_REASONS), or None when it may.
    `denials`: the last attempt's (all classifier_unavailable here); `left_s`: what is left of max_s now. A no-check
    code (the check does not run for this session) is retried once: refused from the second attempt on."""
    if not rq.get("enabled", True):
        return "switched off"
    if attempt >= int(rq.get("max_attempts", REQUEUE_MAX_ATTEMPTS)):
        return "retries exhausted"
    if attempt >= 2 and any(isinstance(x, dict) and x.get("code") in REQUEUE_NO_CHECK_CODES for x in denials):
        return "no check in this session"
    if left_s - delay_s < float(rq.get("min_remaining_s", REQUEUE_MIN_REMAINING_S)):
        return "not enough time left"
    return None


def _resume_note(attempt: int, denials: list) -> str:
    """The §4.2 note the resumed (or fresh) child reads on stdin: attempt number, the denied calls one per line as
    `tool: input summary`, and the re-read-first rule."""
    lines = []
    for x in denials:
        if not isinstance(x, dict):
            continue
        tool = x.get("tool") or "(a tool call the permission check ended the turn on)"
        summary = x.get("input")
        lines.append(f"{tool}: {summary}" if isinstance(summary, str) and summary else str(tool))
    return RESUME_NOTE.format(n=attempt, calls="\n".join(lines) or "(none recorded)")


def _attempt_input(d: str, attempt: int, mode: str, note: str) -> str:
    """Write the stdin of attempt n > 1 (ATTEMPT_PROMPT, 0600): the resume note, or for a fresh start the original
    prompt plus the note prefixed FRESH_NOTE_PREFIX. Returns its path. Redacted with prompt.txt when the task ends."""
    path = os.path.join(d, ATTEMPT_PROMPT.format(n=attempt))
    if mode == "fresh":
        with open(os.path.join(d, "prompt.txt"), encoding="utf-8", errors="replace") as f:
            text = f.read().rstrip("\n") + "\n\n" + FRESH_NOTE_PREFIX + note
    else:
        text = note
    try:
        os.unlink(path)                        # a fresh fallback rewrites the same attempt's file
    except FileNotFoundError:
        pass
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    return path


def _append_stream_line(path: str, obj: dict) -> None:
    """The runner's own line in stdout.log (ATTEMPT_EVENT / ATTEMPT_FAILED_EVENT, §4.3), on a line of its own: a child
    that died mid-line gets its newline first, so neither record is lost to the parsers."""
    with open(path, "a+b") as f:
        f.seek(0, os.SEEK_END)
        if f.tell() > 0:
            f.seek(-1, os.SEEK_END)
            last = f.read(1)
            f.seek(0, os.SEEK_END)
            if last != b"\n":
                f.write(b"\n")
        f.write(json.dumps(obj).encode("utf-8") + b"\n")


ATTEMPT_INDEX = "attempt-boundaries.json"  # runner-owned line positions; never inferred from child-emitted markers


ATTEMPT_INDEX_MAX_BYTES = 64 * 1024         # hundreds of boundaries; a re-queued task has a handful


def _append_attempt_marker(path: str, obj: dict, journal: list) -> None:
    """Journal the runner's boundary, durably, before appending its display marker. Line positions survive redaction.
    `journal` is the runner's own list (extended here): the file is written from it, never from what is on disk."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        data = b""
    line = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
    _write_json(os.path.join(os.path.dirname(path), ATTEMPT_INDEX), journal + [{"line": line, "event": obj}], durable=True)
    journal.append({"line": line, "event": obj})
    _append_stream_line(path, obj)


def _marker(line: str):
    """The line as an attempt marker (the runner's, or a lookalike a child printed), else None."""
    try:
        obj = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) and obj.get("type") in (ATTEMPT_EVENT, ATTEMPT_FAILED_EVENT) else None


def _journal_entries(d: str):
    """(entries, problem) of the task's ATTEMPT_INDEX: ([], None) when there is none (a single attempt), (None, why)
    when it is not one the runner writes. Total: whatever is on disk, it never raises or blocks."""
    try:
        fd = os.open(os.path.join(d, ATTEMPT_INDEX), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return [], None
    except OSError as exc:
        return None, f"unreadable ({type(exc).__name__})"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None, "not a regular file"
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(ATTEMPT_INDEX_MAX_BYTES + 1)
        if len(data) > ATTEMPT_INDEX_MAX_BYTES:
            return None, "too large"
        index = json.loads(data.decode("utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        return None, f"unreadable ({type(exc).__name__})"
    finally:
        os.close(fd)
    if not isinstance(index, list) or not index:
        return None, "malformed"
    prev_line, n, launched = -1, 1, False       # the attempt reached, and whether its launch may still be handed back
    for x in index:
        line, ev = (x.get("line"), x.get("event")) if isinstance(x, dict) else (None, None)
        if type(line) is not int or line <= prev_line or not isinstance(ev, dict) or type(ev.get("n")) is not int \
                or any(isinstance(v, (dict, list)) for v in ev.values()):
            return None, "malformed"
        if ev.get("type") == ATTEMPT_EVENT:
            # the next attempt; or, after a failed launch, the same number again (the fresh start of §4.2)
            ok = ev["n"] == n + 1 or (n > 1 and not launched and ev["n"] == n)
            launched = True
        else:
            ok = ev.get("type") == ATTEMPT_FAILED_EVENT and launched and ev["n"] == n
            launched = False
        if not ok:
            return None, "malformed"
        prev_line, n = line, ev["n"]
    return index, None


def _attempt_boundaries(path: str):
    """({line: event}, entries, problem) for the stdout.log at `path`. Every journaled boundary must be the runner's
    marker at that line, except the last one at the very end (a crash between journal and marker: an empty attempt)."""
    entries, problem = _journal_entries(os.path.dirname(path))
    if problem is None and entries:
        want = {x["line"]: x["event"] for x in entries}
        left, n = dict(want), -1
        try:
            with open(path, encoding="utf-8", errors="replace", newline="\n") as f:
                for n, line in enumerate(f):
                    ev = left.pop(n, None)
                    if ev is not None:
                        m = _marker(line)
                        if m is None or (m.get("type"), m.get("n")) != (ev["type"], ev["n"]):
                            problem = "not matching stdout.log"
                            break
        except FileNotFoundError:
            pass
        if problem is None and left and list(left) != [n + 1]:
            problem = "not matching stdout.log"
        if problem is None:
            return want, entries, None
    return {}, entries, problem


def _attempt_lines(path: str):
    """stdout.log with the runner's journaled boundaries in place of every marker line (a child can print one). No
    journal: one attempt. A journal that cannot be trusted: read as one attempt here, so no denial is lost, and
    _parse_attempt_output refuses the result."""
    boundaries, _, _ = _attempt_boundaries(path)
    with open(path, encoding="utf-8", errors="replace", newline="\n") as f:
        n = -1
        for n, line in enumerate(f):
            if n in boundaries:
                yield json.dumps(boundaries[n]) + "\n"
            if _marker(line) is None:
                yield line
        # A crash between journaling and writing the marker still starts an empty attempt.
        if n + 1 in boundaries:
            yield json.dumps(boundaries[n + 1]) + "\n"


def _attempts_problem(path: str, expected=None, requeue=None):
    """Why the attempts in stdout.log cannot be told apart, or None. `expected`: the journal the live runner wrote
    (anything else on disk is not its record); `requeue`: a result's requeue block, whose attempt count must agree."""
    _, entries, problem = _attempt_boundaries(path)
    if problem is None and expected is not None and entries != expected:
        problem = "not the one the runner wrote"
    attempts = requeue.get("attempts") if isinstance(requeue, dict) else None
    if problem is None and type(attempts) is int and max([1] + [x["event"]["n"] for x in entries]) != max(1, attempts):
        problem = "not covering the recorded attempts"
    return f"the task's re-queue cannot be reconstructed: {ATTEMPT_INDEX} is {problem}" if problem else None


def _parse_attempt_output(path: str, expected=None, requeue=None):
    """Only the effective last attempt may supply a result; a failed resume launch restores its predecessor. Attempts
    that cannot be reconstructed supply none: the reason is the error, which fails the task (classify)."""
    problem = _attempts_problem(path, expected, requeue)
    if problem:
        return None, problem
    segments, attempt = {1: []}, 1
    try:
        for line in _attempt_lines(path):
            try:
                obj = json.loads(line)
            except (ValueError, RecursionError):
                obj = None
            if isinstance(obj, dict) and obj.get("type") in (ATTEMPT_EVENT, ATTEMPT_FAILED_EVENT):
                n = obj.get("n")
                if isinstance(n, int) and not isinstance(n, bool) and n >= 1:
                    attempt = n if obj["type"] == ATTEMPT_EVENT else max(1, n - 1)
                    if obj["type"] == ATTEMPT_EVENT:
                        segments[n] = []
                continue
            segments.setdefault(attempt, []).append(line)
    except FileNotFoundError:
        pass
    return parse_output("".join(segments.get(attempt, [])))


def _read_slice(path: str, offset: int) -> str:
    """stdout.log from `offset` (the bytes one attempt wrote)."""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            return f.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def _launch_failed(att: dict, stdout_path: str, offset: int, elapsed_s: float) -> bool:
    """§4.2: a resumed (or fresh) launch that exited non-zero within REQUEUE_RESUME_FAIL_S and wrote no result record
    did not run the session: the fallback applies. A cancel or a timeout is never that."""
    code = att.get("exit_code")
    if code in (0, None) or att.get("cancelled") or att.get("timed_out"):
        return False
    if elapsed_s >= REQUEUE_RESUME_FAIL_S:
        return False
    out, _ = parse_output(_read_slice(stdout_path, offset))
    return out is None


def _run_attempt(d: str, spec: dict, argv: list, stdin_path: str, flag: dict, holder: dict, deadline: float,
                 grace: float, steer_seen: set, mono=time.monotonic) -> dict:
    """One spawn of the child and the wait for it: the cancel marker and a SIGTERM (flag), the task's max_s `deadline`
    (shared by every attempt), steering deliveries, and the group stop on every exit. Returns this attempt's
    {exit_code, cancelled, timed_out?, error?}; raises _CancelledBeforeSpawn when the task was cancelled first."""
    att = {"exit_code": None, "cancelled": False}
    max_s = spec.get("max_s") or CHILD_MAX_S_DEFAULT
    cancelled_marker = os.path.join(d, "cancelled")
    with open(stdin_path, "rb") as stdin, \
            open(os.path.join(d, "stdout.log"), "ab") as so, open(os.path.join(d, "stderr.log"), "ab") as se:
        if flag["pre"] or os.path.exists(cancelled_marker):
            raise _CancelledBeforeSpawn()
        # claude leads its own process group, so stopping it also stops the tools and servers it spawned.
        proc = subprocess.Popen(argv, cwd=spec["cwd"], stdin=stdin, stdout=so, stderr=se,
                                start_new_session=True, preexec_fn=_child_record_writer(d))
        holder["proc"] = proc
        pgid = proc.pid
        steer_next = 0.0
        try:
            if flag["pre"]:
                flag["term"] = True         # the SIGTERM landed while Popen ran: stop the child now
            _note_child(d, pgid)
            while proc.poll() is None:
                if mono() >= steer_next:
                    steer_next = mono() + STEER_POLL_S
                    _log_deliveries(d, steer_seen)
                if not flag["term"] and os.path.exists(cancelled_marker):
                    flag["term"] = True     # marked without a signal (a cancel while the task was starting)
                if flag["term"] or mono() >= deadline:
                    if not flag["term"]:
                        att["timed_out"] = True
                        att["error"] = (f"child exceeded {max_s} s ({spec.get('max_s_env') or MAX_S_ENV}) "
                                        "and was terminated")
                    _stop_group(proc, pgid, grace)
                    break
                time.sleep(0.1)
            if _killpg(pgid, 0):
                # On EVERY exit (clean, crash, stop): a tool process left in claude's group would be orphaned.
                _stop_group(proc, pgid, grace)
        except BaseException as exc:
            # Anything failing after the spawn (even writing child.pid) must not orphan claude: stop its group first.
            att["error"] = f"runner error after the child started: {type(exc).__name__}: {exc}"
            _stop_group(proc, pgid, grace)
        att["exit_code"] = proc.returncode
        att["cancelled"] = flag["term"]
        _log_deliveries(d, steer_seen)     # a note the child took in its last moments
    return att


def _run(d: str, lock_fd=None, sleep=time.sleep, clock=time.time, mono=time.monotonic) -> int:
    flag = {"term": False, "pre": False}
    holder = {"proc": None}

    def on_term(signum, frame):
        p = holder["proc"]
        if p is None:
            flag["pre"] = True                  # before or during the spawn: latched, acted on once proc exists
        elif p.poll() is None:
            flag["term"] = True                 # a live child is being stopped (a cancel racing a clean exit is not one)
    signal.signal(signal.SIGTERM, on_term)
    if lock_fd is None:                         # started by hand: take the lock ourselves
        lock_fd = os.open(os.path.join(d, "runner.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    spec = _read_json(os.path.join(d, "cmd.json"))
    max_s, grace = spec.get("max_s") or CHILD_MAX_S_DEFAULT, spec.get("grace_s") or KILL_GRACE_S
    result = {"exit_code": None, "cancelled": False}
    tid = os.path.basename(d)
    # #166 stage C (§4): the re-queue schedule as the start decided it (cmd.json), and this run's record of attempts
    rq_spec = spec.get("requeue") if isinstance(spec.get("requeue"), dict) else requeue_spec()
    requeue = {"attempts": 0, "runs": []}
    journal: list = []                          # the boundaries this runner wrote: ATTEMPT_INDEX, absent without any
    stdout_path = os.path.join(d, "stdout.log")
    requeue_file = os.path.join(d, REQUEUE_FILE)
    if spec.get("launchd"):
        # launchd spawned this runner, so start() could not record the pid; cancel() needs it (with the lock and the
        # command-line check, as for a spawned runner).
        meta = _read_json(os.path.join(d, "meta.json")) or {}
        meta["runner_pid"] = os.getpid()
        _write_json(os.path.join(d, "meta.json"), meta)
    chrome_fd = None
    push_url = None                             # the Stack push's URL, set by _prepare_run before the spawn
    try:
        if spec.get("env_file"):
            _load_runner_env(spec)              # a routed launchd runner: launchd gave it no env of the task's
        if flag["pre"] or os.path.exists(os.path.join(d, "cancelled")):
            raise _CancelledBeforeSpawn()       # checked before any clone: a cancelled task costs no fetch
        push_url = _prepare_run(d, spec)
        if spec.get("chrome_lock"):
            chrome_fd = _acquire_chrome_lock(d, spec["chrome_lock"], flag)
        # The attempt loop (§4.1). Attempt 1 is today's argv with the prompt on stdin; a later attempt resumes the
        # same Claude session (`--resume <session_id>`, the same flags, cwd and env) with the resume note on stdin, or
        # starts fresh once with the original prompt plus the note when the session cannot be resumed (§4.2). The
        # max_s deadline is the whole task's, across attempts; the settings file, the workspace and the task dir stay
        # as they are between attempts (the finally below and the settle after the loop run once, at the end).
        deadline = mono() + max_s
        steer_seen: set = set()
        attempt, mode, session_id, note = 1, "start", None, None
        while True:
            if attempt == 1:
                stdin_path, argv = os.path.join(d, "prompt.txt"), list(spec["argv"])
            else:
                stdin_path = _attempt_input(d, attempt, mode, note)
                argv = list(spec["argv"]) + (["--resume", session_id] if mode == "resume" else [])
                _append_attempt_marker(stdout_path, {"type": ATTEMPT_EVENT, "n": attempt, "at": round(clock(), 3),
                                                  "reason": "classifier_unavailable", "mode": mode}, journal)
            offset = os.path.getsize(stdout_path) if os.path.exists(stdout_path) else 0
            run_started = clock()
            requeue["attempts"] = attempt       # the attempt number reached, a failed launch included
            att = _run_attempt(d, spec, argv, stdin_path, flag, holder, deadline, grace, steer_seen, mono)
            run_rec = {"n": attempt, "mode": mode, "started_at": round(run_started, 3), "ended_at": round(clock(), 3),
                       "exit_code": att.get("exit_code")}
            requeue["runs"].append(run_rec)
            if attempt > 1 and _launch_failed(att, stdout_path, offset, run_rec["ended_at"] - run_rec["started_at"]):
                # §4.2 fresh fallback: the resume did not run the session; one fresh start under the same attempt
                # number. The fresh start failing the same way ends the task on the attempt before ("cannot resume").
                run_rec["outcome"] = "launch_failed"
                _append_attempt_marker(stdout_path, {"type": ATTEMPT_FAILED_EVENT, "n": attempt, "mode": mode,
                                                  "exit_code": att.get("exit_code")}, journal)
                if mode == "resume":
                    mode = "fresh"
                    log_event("resumed", task_id=tid, attempt=attempt, mode=mode)
                    continue
                requeue["stopped_reason"] = "cannot resume"
                break
            result.update(att)
            if att.get("cancelled") or att.get("timed_out") or att.get("error"):
                break                           # classify: cancelled / failed, never retried
            # A provisional classification of this attempt, in memory only (the stream is redacted after the loop).
            try:
                if _attempts_problem(stdout_path, expected=journal):
                    break                       # the attempts cannot be told apart: never retried, failed below
                act = summarize_stream(stdout_path, spec.get("cwd") or d)
            except OSError:
                break
            out_n, err_n = parse_output(_read_slice(stdout_path, offset))
            prov = {"exit_code": att.get("exit_code"), "output": out_n, "output_error": err_n, "activity": act}
            cause = blocked_cause(prov)
            last = [x for x in act.get("denials") or [] if isinstance(x, dict) and x.get("attempt", 1) == act.get("attempt", 1)]
            run_rec["denied"] = len(last)
            if classify(prov) != "blocked" or cause != "classifier_unavailable":
                if cause == "policy":
                    requeue["stopped_reason"] = "policy denial"    # the owner must see it; the re-queue is skipped
                break
            delay = _requeue_delay(rq_spec, attempt)
            why = _requeue_refusal(rq_spec, attempt, last, delay, deadline - mono())
            if why:
                requeue["stopped_reason"] = why
                break
            sid = out_n.get("session_id") if isinstance(out_n, dict) else None
            sid = sid if isinstance(sid, str) and SESSION_ID_RE.fullmatch(sid) else None
            next_at = clock() + delay
            note = _resume_note(attempt + 1, last)
            _write_json(requeue_file, {"attempt": attempt + 1, "attempts_max": int(rq_spec.get("max_attempts", REQUEUE_MAX_ATTEMPTS)),
                                       "next_at": round(next_at, 3), "reason": "classifier_unavailable",
                                       "denied": len(last), "session_id": sid})
            log_event("requeued", task_id=tid, attempt=attempt + 1, delay_s=round(delay, 1),
                      reason="classifier_unavailable", denied=len(last))
            holder["proc"] = None               # a SIGTERM during the wait latches flag["pre"]: the wait reads it
            outcome = _requeue_wait(d, next_at, deadline, flag, sleep, clock, mono)
            try:
                os.unlink(requeue_file)
            except FileNotFoundError:
                pass
            if outcome == "cancelled":
                result["cancelled"] = True
                result["error"] = ("cancelled while re-queued (waiting to retry after the auto-mode classifier gave no "
                                   "verdict); the child was not resumed")
                requeue["stopped_reason"] = "cancelled"
                break
            if outcome == "deadline":
                requeue["stopped_reason"] = "not enough time left"
                break
            attempt += 1
            session_id, mode = sid, ("resume" if sid else "fresh")
            log_event("resumed", task_id=tid, attempt=attempt, mode=mode)
    except _CancelledBeforeSpawn:
        result["cancelled"] = True
        result["error"] = "cancelled before the child was started"
    except _QueueTimeout:
        result["error"] = (f"waited {CHROME_QUEUE_MAX_S} s for the host's Chrome (another browser task held it the whole "
                           "time) and gave up; the child was never started")
    except (workspaces.WorkspaceError, TaskError) as exc:
        result["error"] = f"could not prepare the task on this host: {exc}"
    except (OSError, subprocess.SubprocessError) as exc:   # SubprocessError: e.g. preexec_fn failed in the child
        result["error"] = f"could not start the child: {type(exc).__name__}: {exc}"
    finally:
        if chrome_fd is not None:
            os.close(chrome_fd)                 # releases the Chrome lock to the next queued browser task
        # The settings file holds the provider token; once the child has exited (normally, cancelled or timed out)
        # nothing needs it, so it does not stay at rest. (A SIGKILLed runner cannot do this; _state() does it then.)
        result["settings_removed"] = _remove_settings(d)
        try:
            os.unlink(requeue_file)
        except FileNotFoundError:
            pass
        except OSError as exc:
            result["error"] = f"could not remove {REQUEUE_FILE}: {type(exc).__name__}"
    # Redact the child's stored output with the exact launch credentials while the runner still has them: a later
    # status call only knows the token file as it is THEN (it may have been replaced or removed).
    red = Redactor([t for t in _launch_tokens() if len(t) >= MIN_TOKEN_LEN])
    try:
        unparsed = redact_stream_file(os.path.join(d, "stdout.log"), red)   # structural first, then the raw pass
        if unparsed:
            result["redact_unparsed_lines"] = unparsed
    except Exception as exc:
        # Any failure of the structural pass fails the task and withholds its logs (redact_error), and the raw pass
        # below still runs: a runner that died here would leave the raw token in stdout.log.
        result["redact_error"] = f"could not redact stdout.log structurally: {type(exc).__name__}"
    for name in ("stdout.log", "stderr.log"):
        try:
            redact_file(os.path.join(d, name), red)
        except OSError as exc:
            result["redact_error"] = f"could not redact {name}: {type(exc).__name__}"
    result["logs_redacted"] = not result.get("redact_error")
    # The prompt too (in place: temp file 0600, atomic rename): a late export (status after a crash, prune after the
    # credentials rotated) may only know other credentials, so nothing raw may stay for it to read (#91 review, P1).
    _redact_prompts(d, result, red)
    out, err = _parse_attempt_output(os.path.join(d, "stdout.log"), expected=journal)
    if out is not None and not err:
        result["output"], n = redact_record(red, out)  # fails closed: what cannot be walked is WITHHELD, and counted
        if n:
            result["redact_unparsed_lines"] = result.get("redact_unparsed_lines", 0) + n
    if err:
        result["output_error"] = err
    policy_inputs = None
    try:
        result["activity"], n = red.deep_count(summarize_stream(os.path.join(d, "stdout.log"), spec.get("cwd") or d))
        if n:
            result["redact_unparsed_lines"] = result.get("redact_unparsed_lines", 0) + n
        if isinstance(result["activity"], dict):
            policy_inputs = result["activity"].pop("policy_inputs", None)    # redacted above; kept out of the activity
        calls = result["activity"].get("browser_disconnected") if isinstance(result["activity"], dict) else None
        if calls and not result.get("error"):
            result["error"] = browser_disconnected_reason(calls)   # the task fails (classify) with this as its reason
        for dn in (result["activity"].get("denials") or []) if isinstance(result["activity"], dict) else []:
            if isinstance(dn, dict) and dn.get("cause") == "other":
                # #166 §2 rule 5: an unrecognized denial text is logged (tool and the redacted reason's start, never
                # the input), so the text table is updated from the event log, not from lost work
                log_event("denial_unclassified", task_id=os.path.basename(d), tool=dn.get("tool"),
                          reason=(dn.get("reason") or "")[:DENIAL_LOG_REASON_CHARS])
    except OSError as exc:                       # no stdout at all (the child never started): nothing to summarize
        result["activity_error"] = f"could not read stdout.log: {type(exc).__name__}"
    # The provider's record of the run, taken now while it is fresh (the provider forgets it on restart): read for the
    # failure check below and handed to the export after the result is final.
    try:
        meta = _read_json(os.path.join(d, "meta.json")) or {}
    except RecordError:
        meta = {}
    router_run = _runner_router_run(meta, os.path.basename(d))
    builders = _run_builders(router_run)
    if builders is not None:
        # #95: kept with the result (the provider forgets runs on restart), so a later start_task(review_of=<this id>)
        # can keep the review off these models (review_builders).
        result["builder_models"] = [str(m)[:128] for m in builders][:session.AVOID_MODEL_MAX * 4]
    if not result.get("error"):
        # #97: a child whose last request failed at the API. The result record says so (is_error), or its text IS the
        # error (Claude Code's "API Error: ...", with is_error false in some versions), or the provider's record shows
        # the run's last request refused as terminal and the child's own conversation never answered after it. The
        # reason is the task's error (classify fails it on `error`); the result text is kept as it is.
        reason = result_error(result.get("output"), result.get("activity"))
        if reason is None:
            reason = unanswered_terminal_refusal(router_run, result.get("activity"))
        if reason is not None:
            result["error"] = reason
    if requeue["attempts"] > 1 or requeue.get("stopped_reason"):
        # #166 stage C (§4.4): what the re-queue did (attempts with timings) and why it stopped, when it has anything to
        # say; a task run once with nothing to retry carries no block
        result["requeue"] = {"attempts": requeue["attempts"], "runs": requeue["runs"],
                             **({"stopped_reason": requeue["stopped_reason"]} if requeue.get("stopped_reason") else {})}
    if meta.get("delegate"):
        # after every other reason is known: the owner defaults depend on whether the run ended normally
        _children_report(d, result)
    # The child is over: its workspace leaves active/ (archive/ when pushed or no repository, else held/) before the
    # result is published, so a caller that sees the final state also sees where the folder went. A blocked task's
    # folder is held with the reason code `blocked` unless it is pushed (§4.4): it is kept for a resume by hand.
    ws = _settle_workspace(d, push_url, blocked=classify(result) == "blocked")
    if ws is not None:
        result["workspace"] = ws
    # Free text of the result redacted on disk with the launch credentials too: a late export only knows the
    # credentials of its own time (#91 review round 2, P1).
    for k in ("error", "output_error", "activity_error"):
        if isinstance(result.get(k), str):
            result[k] = red.text(result[k])
    if isinstance(result.get("workspace"), dict):
        result["workspace"] = red.tree(result["workspace"])
    result["ended_at"] = time.time()
    denials = result["activity"].get("denials") if isinstance(result.get("activity"), dict) else None
    disk_activity = _project_result_activity(d, result, spec.get("cwd"), red, policy_inputs)
    cause = blocked_cause(result)
    final = classify(result)
    started = spec.get("started_at")
    result["event_log_error"] = log_event(
        "finished", **(spec.get("event") or {}), status=final, exit_code=result["exit_code"],
        timed_out=bool(result.get("timed_out")),
        **({"blocked_by": cause, "needs_owner": result["needs_owner"]} if cause else {}),
        **({"denials_by_cause": denial_counts(denials)["by_cause"]} if denials else {}),
        **({"requeue_attempts": result["requeue"]["attempts"],
            **({"requeue_stopped": result["requeue"]["stopped_reason"]} if result["requeue"].get("stopped_reason") else {})}
           if isinstance(result.get("requeue"), dict) else {}),
        workspace_state=ws.get("state") if isinstance(ws, dict) else None,
        **({"stack_push": ws["stack_push"]} if isinstance(ws, dict) and isinstance(ws.get("stack_push"), str) else {}),
        duration_s=round(result["ended_at"] - started, 1) if isinstance(started, (int, float)) else None)
    # Keep all redacted denials in memory for the export; bound only the result projection (§3.1).
    disk_result = {**result, **({"activity": disk_activity} if isinstance(disk_activity, dict) else {})}
    _write_json(os.path.join(d, "result.json"), disk_result)
    # The run export (#91): only now, with the logs redacted and result.json final, and still under the task lock (so
    # no status call or prune exports it in parallel). Its outcome is added to result.json; a failure is retried by
    # prune, which never deletes an unexported task.
    result["export"] = _export_task(d, meta, result, red, router_run)
    try:
        _write_json(os.path.join(d, "result.json"), {**disk_result, "export": result["export"]})
    except OSError:
        pass                                    # the export line stands; prune finds it by id and marks it then
    os.close(lock_fd)                           # release only after result.json exists
    return 0


# --- remote mode (the execution host's side of exec_hosts.call) ---------------------------------------------------

def _apply_host_env(host: "exec_hosts.Host") -> None:
    """An ssh session gets a bare environment: the host's entry supplies what children need there."""
    if host.path:
        os.environ["PATH"] = host.path
    if host.claude:
        os.environ["CORTADOS_CHILD_CLAUDE_BIN"] = host.claude
    if host.provider_url:
        os.environ["CORTADOS_PROVIDER_URL"] = host.provider_url


def _host_tokens() -> list:
    """This host's provider credentials (env and token file), for redaction of what leaves over ssh."""
    toks = [(os.environ.get("CORTADOS_PROVIDER_TOKEN") or "").strip()]
    try:
        toks.append(session.read_token(os.environ.get("CORTADOS_PROVIDER_TOKEN_FILE") or session.DEFAULT_TOKEN_FILE))
    except session.SessionError:
        pass
    return [t for t in toks if t]


def _absent_here(args: dict) -> bool:
    """A well-formed task id with no task dir on this host, for a request that is not a tombstoning cancel."""
    tid = args.get("task_id")
    if not (isinstance(tid, str) and TASK_ID_RE.fullmatch(tid)) or args.get("tombstone") is True:
        return False
    return not os.path.isdir(os.path.join(_private_root(), tid))


def serve_remote(stdin=None, stdout=None) -> int:
    """Answer ONE request from exec_hosts.call: {"v", "op", "host", "args"} on stdin, one JSON line on stdout. This
    machine must be the named host (its entry's hostnames include this hostname), else the request is refused: a
    misrouted ssh alias must not run tasks on the wrong machine or bounce them on again."""
    global _REMOTE_SERVING
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout

    def reply(ok, payload, failure=None):
        rec = {"v": exec_hosts.PROTOCOL, "ok": ok, ("result" if ok else "error"): payload}
        if failure is not None:
            rec["failure"] = failure            # an unexpected exception's classification (exec_hosts.call carries it)
        stdout.write(json.dumps(rec) + "\n")
        stdout.flush()
        return 0 if ok else 1

    protocol_error = {"protocol": True}         # the requester drops its capability cache for this host
    try:
        req = json.load(stdin)
    except (ValueError, RecursionError):
        return reply(False, "remote request is not JSON", protocol_error)
    if not isinstance(req, dict) or req.get("v") != exec_hosts.PROTOCOL:
        return reply(False, f"remote request protocol {req.get('v') if isinstance(req, dict) else None!r} != {exec_hosts.PROTOCOL}: "
                            "update the cortados-router checkout on both machines", protocol_error)
    op, args = req.get("op"), req.get("args") if isinstance(req.get("args"), dict) else {}
    try:
        host = exec_hosts.load().resolve(req.get("host"))
        if not host.is_local():
            raise exec_hosts.HostError(f"this machine ({exec_hosts.short_hostname()}) is not execution host "
                                       f"{host.describe()}: add its hostname to that entry's `hostnames` in "
                                       f"{exec_hosts.config_path()} here, or fix the ssh alias")
    except exec_hosts.HostError as exc:
        return reply(False, str(exc))
    _REMOTE_SERVING = True
    _apply_host_env(host)
    tokens = _host_tokens()
    try:
        red = Redactor(tokens)
        token = tokens[0] if tokens else ""
        try:
            url = session.resolve_provider_url()
        except session.ProviderURLError:
            url = ""
        if op == "start":
            out = start(args.get("task"), args.get("cwd"), args.get("orchestrator") or "cortados",
                        args.get("permission_mode") or None, args.get("allowed_tools"), "", None,
                        args.get("chrome", False), red, args.get("connectors"), client=args.get("client"),
                        title=args.get("title"), session_tag=args.get("session_tag"), repo=args.get("repo"),
                        branch=args.get("branch"), host=host.name, parent_task_id=args.get("parent_task_id"),
                        local=args.get("local"), origin=args.get("origin"), delegate=args.get("delegate", False),
                        depth=args.get("depth"), task_id=args.get("task_id"), profile=args.get("profile"),
                        playbook=args.get("playbook"), role=args.get("role"), overlay=args.get("overlay"),
                        exclude_models=args.get("exclude_models"), review_of=args.get("review_of"),
                        acceptance=args.get("acceptance"), owned_paths=args.get("owned_paths"),
                        acceptance_paths=args.get("acceptance_paths"), requeue=args.get("requeue", True))
        elif op == "capabilities":
            out = {"capabilities": list(REMOTE_CAPABILITIES) + [STACK_CAPABILITY, STACK_TASK_CAPABILITY,
                                                                STACK_PUSH_CAPABILITY, REVIEW_CAPABILITY,
                                                                REQUEUE_CAPABILITY]}
        elif op == "steer" and _absent_here(args):
            tid = args["task_id"]
            return reply(False, f"no such task {tid}", {"absent": True, "task_id": tid})
        elif op == "steer":
            out = steer(args.get("task_id"), args.get("text"))
        elif op in ("status", "wait", "cancel") and _absent_here(args):
            # The authoritative "no such task id" a requester's start_unconfirmed intent waits for (review r3, P1):
            # a structured answer, so the requester never infers it from free text or from ssh.
            tid = args["task_id"]
            return reply(False, f"no such task {tid}", {"absent": True, "task_id": tid})
        elif op == "status" and args.get("tombstone") is True and _absent_here({"task_id": args.get("task_id")}):
            # a requester settling its start_unconfirmed intent: an id never started here is tombstoned, so its
            # start_failed stays true (a start still in flight then launches nothing)
            out = _tombstone(args["task_id"], on_exists=lambda t: status(t, red, url, token))
        elif op == "status":
            out = status(args.get("task_id"), red, url, token)
        elif op == "wait":
            out = wait(args.get("task_id"), args.get("timeout_s"), red, provider_url=url, token=token,
                       max_s=args.get("max_s"))
        elif op == "list":
            ids = args.get("ids")
            out = list_recent(args.get("limit", 20), ids if isinstance(ids, list) else None)
        elif op == "cancel_many":
            items = args.get("items")
            if not (isinstance(items, list) and len(items) <= CHILDREN_LIST_BATCH):
                raise TaskError(f"cancel_many takes a list of at most {CHILDREN_LIST_BATCH} items")
            out = [_remote_cancel_one(it) for it in items]
        elif op == "cancel":
            tid = args.get("task_id")
            if (args.get("tombstone") is True and isinstance(tid, str) and TASK_ID_RE.fullmatch(tid)
                    and not os.path.isdir(os.path.join(_private_root(), tid))):
                out = _tombstone(tid)
            else:
                out = cancel(tid)
        else:
            return reply(False, f"unknown remote operation {quoted(op)}", protocol_error)
    except StartFailed as exc:                  # classified by start() itself: carry it so the caller can say what to do
        return reply(False, str(exc), exc.failure())
    except TaskError as exc:
        text = str(exc).strip() or (f"{op} failed on execution host {host.name}: {type(exc).__name__} without a "
                                    "message (a cortados-router bug: please report it)")
        refused = {"refused": True, "task_id": args.get("task_id")} if op == "start" and getattr(exc, "refused", False) \
            else None
        return reply(False, Redactor(tokens).text(text) if tokens else text, refused)
    except Exception as exc:                    # the type only: the text is unscrubbed and could echo configuration
        _stderr_traceback()
        # Outside start() (start classifies its own): for a start request nothing was launched yet.
        return reply(False, f"internal error on execution host {host.name} ({type(exc).__name__})",
                     {"type": type(exc).__name__, "launched": "none", "task_id": None})
    return reply(True, red.tree(out))


def cleanup_main(argv: list) -> int:
    """`--cleanup-archive [--root <dir>]`: the daily archive cleanup (integrations/launchd/com.cortados.archive-cleanup.plist).
    The root is the local host entry's unless given. Prints the report as JSON; exit 1 if anything errored."""
    root = None
    if argv[:1] == ["--root"] and len(argv) == 2:
        root = argv[1]
    elif argv:
        print("usage: python3 cortados_router/child_tasks.py --cleanup-archive [--root <workspace root>]", file=sys.stderr)
        return 2
    if root is None:
        try:
            me = exec_hosts.load().local_entry()
        except exec_hosts.HostError as exc:
            _stderr(str(exc))
            return 2
        if me is None or not me.root:
            print(f"no entry in {exec_hosts.config_path()} names this machine with a workspace root; pass --root", file=sys.stderr)
            return 2
        root = me.root
    report = workspaces.cleanup_archive(root)
    try:
        report["unconfirmed_starts"] = reconcile_unconfirmed()
    except TaskError as exc:                    # the tasks dir itself is unusable: reported, the archive pass stands
        report["unconfirmed_starts"] = {"errors": [str(exc)]}
        report["errors"].append(f"unconfirmed starts not reconciled: {exc}")
    print(json.dumps({"root": root, **report}, indent=2))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    a = sys.argv[1:]
    if len(a) in (2, 4) and a[0] == "--run" and (len(a) == 2 or a[2] == "--lock-fd"):
        sys.exit(_run(a[1], int(a[3]) if len(a) == 4 else None))
    if a == ["--remote"]:
        sys.exit(serve_remote())
    if a[:1] == ["--cleanup-archive"]:
        sys.exit(cleanup_main(a[1:]))
    if a[:1] == ["--watch"]:
        sys.exit(watch_main(a[1:]))
    print("usage: python3 cortados_router/child_tasks.py --run <task dir> [--lock-fd N] | --remote | "
          "--cleanup-archive [--root <dir>] | --watch <task_id> [...] [--timeout S] [--interval S] [--stall S]",
          file=sys.stderr)
    sys.exit(2)
