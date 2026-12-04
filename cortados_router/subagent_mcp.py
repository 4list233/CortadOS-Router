"""Stdio MCP server that gives a Claude Code (or any MCP client) session ONE tool, `route_task`, for delegating a
self-contained subtask to the CortadOS router. The main session keeps its own model; when it wants to offload work it
calls this tool, which posts the subtask to the `cortados` provider endpoint (S1 scores it, the router picks the
cheapest capable lane in the resource pool, and the chosen model answers), and returns the answer as text. It does not
replace the session's model or touch its login. No model pins unless the owner names the model:
child callers route by S1 band with scarcity across all vendors; only depth 0 may name a pin.

It also serves `local_switch`: see or flip a local node's manual local-models switch (the Pro's), through the
provider's GET /v1/cortados/local and POST /v1/cortados/local/switch (owner token). Unlike route_task it is NOT refused
inside a CortadOS child task: it routes nothing and spends no quota, and the owner may hand a child the job of turning
local models on or off; it works wherever this server has the provider URL and the owner token.

It also serves the child-task tools (start_task, task_status, wait_task, list_tasks, cancel_task, steer_task): whole
tasks run as separate headless Claude Code sessions on this machine (see cortados_router/child_tasks.py, imported lazily
because it needs the package; route_task does not). steer_task (docs/STEER-TASK.md) queues a short note for a RUNNING
child, delivered at its next tool call; only the main session, or a sub-orchestrator for its own workers, may call it,
and the bot gateway does not expose it.

Stdlib only; runs standalone (the MCP client launches it as a subprocess over stdio); route_task imports nothing from the
package. It forwards to the provider — it does NOT need to sit next to S1 or the provider; it only needs to reach the
provider URL.

Register with Claude Code, e.g. (the token is read from ~/.config/cortados/provider-token by default, so only the URL
need be set; CORTADOS_PROVIDER_TOKEN or CORTADOS_PROVIDER_TOKEN_FILE override it):
  claude mcp add cortados-route \\
    --env CORTADOS_PROVIDER_URL=http://<provider-ip>:8432 \\
    -- python3 /path/to/cortados_router/subagent_mcp.py
"""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import os
import secrets
import socket
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import urllib.parse


# ---- Error text sink (#117 round 5): a COPY of cortados_router.safe_text.escape_controls, since this file runs standalone
# (no package import); tests/test_safe_text.py pins the copy to the original. Every error text this server returns passes
# _safe_error, so the decoded text a model reads has no raw newline or other control character from client input.
SAFE_ERROR_CAP = 2000


def _escape_char(c):
    if c in "\n\r\t":
        return {"\n": "\\n", "\r": "\\r", "\t": "\\t"}[c]
    o = ord(c)
    return f"\\x{o:02x}" if o < 0x100 else f"\\u{o:04x}" if o < 0x10000 else f"\\U{o:08x}"


def escape_controls(value, cap):
    if not isinstance(value, str):
        try:
            value = str(value)
        except Exception:
            value = f"<{type(value).__name__}>"
    head = value[:cap]
    out = head if head.isprintable() else "".join(c if c == " " or c.isprintable() else _escape_char(c) for c in head)
    if len(out) > cap:
        out = out[:cap]
        if out.endswith("\\"):
            out = out[:-1]
    return out + (f"...(+{len(value) - len(head)} chars)" if len(value) > cap else "")


def _safe_error(text):
    return escape_controls(text, SAFE_ERROR_CAP)


PROTOCOL = "2025-06-18"
SUPPORTED_PROTOCOLS = {"2025-06-18"}   # only versions whose required behaviour (no mandatory JSON-RPC batching) we implement
DEFAULT_TIMEOUT_S = 300.0          # a routed subtask can take a while (cold lane, large output)
DEFAULT_MAX_TOKENS = 8000
MIN_TOKEN_LEN = 8                 # shorter is not a provider token (see route_task)

# The x-cortados-local header's values (mirrors provider/routing.LOCAL_MODES; checked by a test). This file runs
# standalone, so it does not import the provider package for them.
LOCAL_MODES = ("sensitive", "prefer")
LOCAL_HEADER = "x-cortados-local"

TOOL = {
    "name": "route_task",
    "description": ("Delegate ONE self-contained subtask to the CortadOS router and get the answer back as text. S1 "
                    "scores the subtask and routes it to the cheapest capable model in the resource pool; the chosen "
                    "model runs it and returns its answer. Use this to offload work (analysis, drafting, a focused "
                    "reasoning or coding question) when you want a result, not to run tools on this machine. The "
                    "delegate has NO access to this conversation or your files — put everything it needs in `task`. "
                    "No model pins unless the owner names the model; otherwise S1 band and scarcity across all vendors."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "task": {"type": "string", "description": "The complete, self-contained subtask or question to delegate."},
            "context": {"type": "string", "description": "Optional extra input or background to include with the task."},
            "max_tokens": {"type": "integer", "description": f"Max tokens for the answer (default {DEFAULT_MAX_TOKENS})."},
            "model": {"type": "string", "description": "No model pins unless the owner names the model; pins are refused inside child tasks. "
                      "Omitted or 'cortados': S1 band and scarcity across all vendors. At depth 0 only, "
                      "a pinnable model or alias (fable, opus, sonnet, claude-*, gpt-*) or a friendly name ('GPT 6.1', "
                      "'Sonnet 5', 'ollama 27b q3km': every word must belong to exactly one pool model; an ambiguous "
                      "name is refused with its candidates), sent as sub/<id> (no S1)."},
            "local": {"type": "string", "enum": list(LOCAL_MODES),
                      "description": "Optional: 'sensitive' marks the subtask as sensitive (red-teaming, a topic cloud "
                      "models refuse) so it runs on the owner's local model when eligible: no effect outside the "
                      "machine and the local node available; otherwise it stays on S1's route. 'prefer': local "
                      "if eligible. Sent as the x-cortados-local header; ignored with a model pin."},
        },
        "required": ["task"],
    },
}


DEFAULT_LOCAL_NODE = "pro"         # the one local node today (#75); `node` names another
LOCAL_TIMEOUT_S = 15.0             # the provider asks the node's gate with a 6 s bound (provider/local_switch.py)
LOCAL_TOOL = {
    "name": "local_switch",
    "description": ("See or flip the manual local-models switch of a CortadOS local node (default the Pro), through the "
                    "provider. 'status' shows every configured node: switch on/off, AC or battery, whether local models "
                    "are allowed now and why, the models loaded in Ollama, and the node's auto_route setting. 'on' / "
                    "'off' set the node's switch (on battery the switch can be on while local models stay refused). "
                    "Turning it off while a model is loaded refuses new local requests at once; it does not unload the "
                    "model. Routes nothing and spends no subscription quota."),
    "inputSchema": {"type": "object", "properties": {
        "state": {"type": "string", "enum": ["on", "off", "status"], "description": "on, off, or status"},
        "node": {"type": "string", "description": f"Optional local node id (default {DEFAULT_LOCAL_NODE!r})."}},
        "required": ["state"]},
}


# Set in every child task (mirrors child_tasks.NESTED_ENV; checked by a test). A child must not route: start_task is
# refused there already, and route_task is refused the same way, so a child (above all an unrouted chrome/login child
# holding a signed-in browser) cannot reach the provider through this server.
NESTED_ENV = "CORTADOS_CHILD_TASK"

HOST_TOOL = {
    "name": "host_switch",
    "description": ("Read all execution hosts' hosting switches and slot availability, or let the owner's main "
                    "session switch one host on/off. Off refuses new sessions without killing existing ones. "
                    "Air is the main host; Studio is on with a recommended cap of 1 for S1 protection. "
                    "No task is silently redirected. A status snapshot does not reserve a slot."),
    "inputSchema": {"type": "object", "properties": {
        "state": {"type": "string", "enum": ["on", "off", "status"]},
        "host": {"type": "string", "description": "Configured host name; omit for status of all hosts."}},
        "required": ["state"], "additionalProperties": False}
}

# Whole-task delegation: a separate headless Claude Code session on the execution host.
_MODES = ["auto", "acceptEdits", "manual", "plan", "dontAsk"]   # mirrors child_tasks.PERMISSION_MODES (checked by a test)
CHILD_TOOLS = [
    {"name": "start_task",
     "description": ("Start a WHOLE task as a separate headless Claude Code session on the configured EXECUTION HOST "
                     "(default: the always-on Air, the session powerhouse; `host` picks another configured one). "
                     "Studio is for heavy local-model work only, capped at 1 child to protect S1. "
                     "At a host cap start_task refuses and suggests the Air; never silently redirects. Routed through CortadOS (S1 "
                     "picks the band and scarcity chooses across all vendors). No model pins unless the owner names "
                     "the model; only depth 0 may set an orchestrator pin. The child has every tool and MCP "
                     "server Claude Code has THERE, and runs unattended; only its final result comes back. Where it "
                     "works: give `repo` (+ optional `branch`) and the host clones/fetches the repository and creates a "
                     "git worktree under its CortadOS/active/<task_id>; give nothing and it gets a plain folder there; "
                     "give `cwd` only for a directory that ALREADY EXISTS ON THE EXECUTION HOST (a path that exists only "
                     "on this machine is refused). When the task ends its folder moves to archive/ (pushed, or no repo; "
                     "deleted after 3 days) or held/ (unpushed work; kept). Returns a task_id at once, plus "
                     "`watch_command`: a shell command to run IN THE BACKGROUND on this machine right after every "
                     "start_task. It blocks until the task ends (one JSON line of metadata; exit 0 every task ended "
                     "`succeeded`, 1 failed/cancelled/stalled, 2 could not watch, 3 its --timeout), so the session is "
                     "woken instead of polling task_status / wait_task. Exit 0 is not yet a checked result: read the "
                     "line's `warnings` count and `workspace` state (`held` = unpushed work), or call task_status, "
                     "before trusting it. Watching several ids in ONE command costs less than one watch per task "
                     "(each remote poll is one ssh call). Put everything the child needs in `task`: it does not see "
                     "this conversation."),
     "inputSchema": {"type": "object", "properties": {
         "task": {"type": "string", "description": "The complete, self-contained task prompt."},
         "isolation": {"type": "string", "enum": ["host", "container"],
                       "description": "Optional: execution host default (host while disabled). Explicit container fails closed; never host fallback."},
         "repo": {"type": "string", "description": "Optional: a clone URL (https://github.com/owner/name.git, "
                  "git@github.com:owner/name.git, or GitHub's owner/name), or the name of a repository already cloned "
                  "on the host. The host "
                  "clones it to repos/<name> if needed, fetches, and gives the task a worktree in active/<task_id>."},
         "branch": {"type": "string", "description": "Optional, with repo: the branch to check out (created from the "
                    "default branch if it does not exist; refused if another task has it checked out). Omitted: a new "
                    "branch task/<task_id> from the default branch."},
         "cwd": {"type": "string", "description": "Optional: absolute path of a directory that already exists ON THE "
                 "EXECUTION HOST. Not for repositories (use repo); a path that exists only on the requesting machine "
                 "is refused with a message saying so."},
         "host": {"type": "string", "description": "Optional: the name of a configured execution host "
                  "(~/.config/cortados/exec-hosts.json). Default: the file's default, the Air. 'here' (or 'local'): "
                  "the machine this server runs on; use it when the task needs this machine's signed-in browser "
                  "(e.g. Duo/SSO sites like Quercus), local files or local apps. 'studio' for heavy local-model/GPU "
                  "work only (recommended cap 1; Air is the session powerhouse). Chrome serves one client at a time per machine: while a 'here' chrome task "
                  "runs, do not use Chrome yourself. No entry for this machine is an error, never another host."},
         "title": {"type": "string", "description": "Optional short label for the task (1-80 printable ASCII "
                   "characters), shown in the CortadOS Office view. A label only: never secrets or file contents."},
         "parent_task_id": {"type": "string", "description": "Optional: the task id (t<14 digits>-<8 hex>) of the "
                            "task this one is part of, recorded in the run export. Omitted: CORTADOS_PARENT_TASK_ID "
                            "if this session sets it, else the export marks the parent as missing."},
         "orchestrator": {"type": "string", "description": "No model pins unless the owner names the model (depth 0 only). "
                          "Sub-orchestrators must use cortados; review_of/exclude_models gives reviewer independence. "
                          "'cortados' (default): S1 band and scarcity across all vendors. An owner may name a pinnable "
                          "model such as fable, opus, sonnet, gpt-6.1-sol, or a friendly name ('GPT 6.1', 'Sonnet 5', "
                          "'ollama 27b q3km'; an ambiguous name is refused with its candidates): that pins the child's "
                          "MAIN model; the child's subagents are still routed by S1."},
         "permission_mode": {"type": "string", "enum": _MODES, "description": "Leave unset (recommended): auto. "
                             "The child is headless and nobody can approve a prompt, so: auto: a safety classifier "
                             "approves or denies each action (Bash, web, MCP tools work); haiku models other than "
                             "claude-haiku-5-5 have no auto mode (unset, they run in acceptEdits only with "
                             "allowed_tools and are refused without them; 'auto' is refused). "
                             "acceptEdits: only file edits in cwd, every other approval-needing tool denied. manual: "
                             "every approval-needing tool denied (read-mostly). dontAsk: only allowed_tools run. plan: "
                             "read-only planning. acceptEdits, manual and dontAsk are refused with no allowed_tools "
                             "(such a child could only read or edit files). bypassPermissions is deliberately not "
                             "offered."},
         "delegate": {"type": "boolean", "description": "Opt-in (default false), main session only: make the child "
                      "a SUB-ORCHESTRATOR that plans the task, starts its own worker tasks (one more layer: its "
                      "workers can never start tasks), verifies them and reports with every worker's id and state. "
                      "It gets start_task/route_task and the other task tools; cancelling it cancels its workers. "
                      "It may run 6 h (every other child: 3 h). Use it for a big task that splits into several "
                      "independent pieces. Refused from inside a child task and with chrome: true."},
         "chrome": {"type": "boolean", "description": "Opt-in (default false): LOGIN MODE. The child runs directly on "
                    "the user's claude.ai login (NOT routed by S1; spends the main Claude subscription) so Claude in "
                    "Chrome loads; it acts in the user's real signed-in Chrome in its own tab group. Model: cortados -> "
                    "claude-sonnet-5-5, a claude-* or sub/claude-* model as given; non-Claude models are refused. "
                    "osascript/open -a/Playwright/Puppeteer are blocked. connectors are refused (the login loads the "
                    "user's claude.ai connectors). Refused if Claude settings set an API key/token/base URL."},
         "connectors": {"type": "array", "items": {"type": "string"}, "description": "Optional: names of servers "
                        "from ~/.config/cortados/connectors.mcp.json the child needs (default none). Each server's "
                        "tool schemas are sent up front with every request, and only these servers load (not the "
                        "host's own MCP servers). A selection whose schemas exceed the provider's tool-schema budget "
                        "(~40k tokens of MCP tools) is refused on the child's first request; choose few."},
         "allowed_tools": {"type": "array", "items": {"type": "string"}, "description": "Optional tool patterns "
                           "pre-approved for the child: they run without approval in any permission_mode, e.g. "
                           "['WebSearch', 'WebFetch', 'Bash(npm test:*)', 'Bash(git diff:*)']. Not needed with auto; "
                           "required for acceptEdits, manual and dontAsk."},
         "local": {"type": "string", "enum": list(LOCAL_MODES), "description": "Optional: 'sensitive' marks the "
                   "task as sensitive (red-teaming, a topic cloud models refuse): every request of the child carries "
                   "x-cortados-local: sensitive, so each one runs on the owner's local model when eligible (no effect "
                   "outside the machine, local node available) and stays on S1's route otherwise. 'prefer': local if "
                   "eligible. Not with chrome: true (login mode is not routed)."},
         "review_of": {"type": "string", "description": "Optional: the task id (t<14 digits>-<8 hex>) of the task whose "
                       "work this one reviews. The execution host reads that task's builder models (task_status's "
                       "router_run.builder_models) from its own record and every routed request of this child avoids "
                       "them: S1 skips them while another model clears the band, and only when none does takes the "
                       "best of them (recorded as exclude_relaxed on the route; the task never fails for it). The task "
                       "must have run on the same execution host. An `orchestrator` pin naming one of them is refused. "
                       "Not with chrome: true."},
         "exclude_models": {"type": "array", "items": {"type": "string"}, "description": "Optional: model ids "
                            "(e.g. ['claude-opus-5-5']) every routed request of this child avoids, as for review_of "
                            "(and added to its builder models); at most 8 in all."},
         "profile": {"type": "string", "description": "Optional, with playbook and role (all three or none): run the "
                     "child under the CortadOS Stack (docs/STACK.md). The execution host resolves the bundle with its "
                     "own pinned Stack checkout (`cstack resolve`) and the child gets its hooks, brief and env; "
                     "unknown values, a host without the Stack set up, or anything left unresolved refuse the start. "
                     "Profiles: e.g. built-to-last, ship-fast, business (and the v0.1 aliases such as infra-strict). "
                     "Never inherited: a sub-orchestrator passes it to each worker that needs it."},
         "playbook": {"type": "string", "description": "With profile and role: the Stack playbook (e.g. feature, "
                      "bug-fix, research)."},
         "role": {"type": "string", "description": "With profile and playbook: the Stack role (e.g. worker, "
                  "verifier, reviewer, planner, orchestrator)."},
         "overlay": {"type": "string", "description": "Optional, with profile: absolute path of the project's Stack "
                     "overlay file ON THE EXECUTION HOST (e.g. <repo>/.cstack/overlay.json); profiles that require "
                     "project commands or banned APIs are refused without one."},
         # a plain array (no anyOf: not every client of this schema reads it); a single string is accepted too
         "acceptance": {"type": "array", "items": {"type": "string"},
                        "description": "Optional, with profile: the task's acceptance command(s), written into the "
                        "Stack task file (task.json `acceptance.command`), which the Stack's stop gate runs from the "
                        "project folder before the child may end (without it a worker's Stop is BLOCKED: 'step task "
                        "has no command'). One element is passed unchanged (compound commands allowed); several are "
                        "joined with && and may not hold ||, ;, a background & or #. A single string is accepted as "
                        "one command. One line each, at most 4000 characters in all, at most 16. Must exit non-zero "
                        "on failure."},
         "owned_paths": {"type": "array", "items": {"type": "string"}, "description": "Optional, with profile: the "
                         "only repo-relative paths or globs the child may write (Stack task file; its "
                         "protect-verifier-specs hook refuses writes elsewhere). No absolute paths, '..' or "
                         "backslashes; at most 64."},
         "acceptance_paths": {"type": "array", "items": {"type": "string"}, "description": "Optional, with profile: "
                              "repo-relative paths or globs of the verifier-owned exam and fixtures, read-only to "
                              "the worker (Stack task file). Same rules as owned_paths."},
         "files": {"type": "array", "items": {"type": "string"}, "description": "Optional: absolute paths ON THE "
                   "EXECUTION HOST of the files or folders this task will change. Name them for any task that edits "
                   "local files outside its own repo worktree (host 'here' with cwd): the start is REFUSED, naming the "
                   "holder, while another running task there has reserved one of them, so two tasks never write one "
                   "file. Released when the task is over. At most 64; a folder covers everything in it."}},
         "required": ["task"]}},
    {"name": "task_status",
     "description": "State of a child task (running/succeeded/failed/cancelled), elapsed time, models used, and the final "
                    "result text when done (bounded; the full log path is included).",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
    {"name": "wait_task"},              # built at tools/list time by _wait_task_tool(): its cap comes from the env
    {"name": "list_tasks",
     "description": "Most recent child tasks, newest first, with state and a short preview.",
     "inputSchema": {"type": "object", "properties": {
         "limit": {"type": "integer", "description": "1-200, default 20"},
         "mine": {"type": "boolean", "description": "true: instead, EVERY task of THIS session that has not ended "
                  "(limit ignored), with one watch_command for all of them. Use it after a resume or restart, when "
                  "the session's background watch commands are gone, and run watch_command in the background."}}}},
    {"name": "cancel_task",
     "description": "Terminate a running child task (its own process group only, on whichever execution host runs it).",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
    {"name": "steer_task",
     "description": ("Send a short steering note to a RUNNING child task (on whichever execution host runs it). The "
                     "child sees it once, after its next tool call, with a one-time marker it was told at start, so it "
                     "can tell the note from planted text. At most 40 notes per task. Use it to correct course (a wrong file, a changed requirement, stop after step 2); "
                     "it is guidance text only and changes none of the child's tools or permissions. Main session: "
                     "any task; a sub-orchestrator: only its own workers; refused for workers, plain children, "
                     "ended tasks and tasks started before steering existed. task_status shows pending/delivered "
                     "counts."),
     "inputSchema": {"type": "object", "properties": {
         "task_id": {"type": "string", "description": "The id start_task returned."},
         "message": {"type": "string", "description": "The note: 1-2000 printable characters (newlines and tabs "
                     "allowed). Never secrets: it is kept in the task's folder and in the child's conversation."}},
         "required": ["task_id", "message"]}},
]
_CHILD_NAMES = {t["name"] for t in CHILD_TOOLS}


def _wait_task_tool() -> dict:
    """The wait_task entry with the cap in force now (CORTADOS_WAIT_MAX_S, or the 50 s default) interpolated. A bad
    CORTADOS_WAIT_MAX_S is named in the description; wait_task itself then fails with the same error."""
    try:
        ct = _child_module()
        default = f"{ct.WAIT_MAX_S:g}"
        try:
            cap, bad = f"{ct.wait_max_s():g}", ""
        except ct.TaskError as exc:
            cap, bad = default, f" Misconfigured: {exc}; wait_task returns this error until it is fixed."
    except ImportError:
        cap = default = "50"
        bad = ""
    dflt = default if float(default) <= float(cap) else cap
    return {"name": "wait_task",
            "description": f"Block until a child task ends or timeout_s passes (default {dflt} s, max {cap} s: the "
                           "Claude desktop app times MCP requests out at 60 s; CORTADOS_WAIT_MAX_S raises the cap for "
                           "other clients), then return what task_status returns. If the result says state "
                           "'running', the task is not done: call wait_task again to keep waiting." + bad,
            "inputSchema": {"type": "object", "properties": {
                "task_id": {"type": "string"},
                "timeout_s": {"type": "number", "description": f"0-{cap}, default {dflt}"}},
                "required": ["task_id"]}}


def _child_tools() -> list:
    return [_wait_task_tool() if t["name"] == "wait_task" else t for t in CHILD_TOOLS]


def _child_module():
    """Import cortados_router.child_tasks. This file is normally launched as a script, so its directory, not the repo
    root, is on sys.path; the root is added here, lazily, so route_task never depends on the package importing."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    from cortados_router import child_tasks
    return child_tasks


# ---- Task origin: which main session started a task (live view, dashboard, cortados-pulse) -------------------------
# The orchestrating session is named by the SAME opaque tag its Office floor has: sha256("<salt>:<session id>") cut to
# 16 hex, as cortados-routed-subagents computes it (hooks/register.ts sessionTag). The salt is one random value per
# machine in OFFICE_SALT_FILE (0600), created here at server start when missing; the mod and the cortados-pulse pane
# read the same file, so the three agree on the tag without ever sending the raw session id (which `claude --resume`
# takes). No salt file or no session id: the origin session is None, never guessed.
OFFICE_SALT_ENV = "CORTADOS_OFFICE_SALT_FILE"
OFFICE_SALT_DEFAULT = "~/.config/cortados/office-salt"
SESSION_ID_ENV = "CLAUDE_CODE_SESSION_ID"          # set by Claude Code for the MCP servers a session launches
ORIGIN_TAG_HEX = 16                                # the mod's OFFICE_TAG_HEX
_SALT_RE = re.compile(r"[0-9a-f]{32}")
_SESSION_ID_RE = re.compile(r"[0-9A-Za-z-]{8,128}")


def office_salt_path(env=None) -> str:
    env = os.environ if env is None else env
    path = (env.get(OFFICE_SALT_ENV) or OFFICE_SALT_DEFAULT).strip()
    if path == "~" or path.startswith("~/"):
        path = (env.get("HOME") or os.path.expanduser("~")) + path[1:]
    return path


def read_office_salt(env=None):
    """The machine's Office salt (32 lowercase hex), or None when the file is missing or holds anything else."""
    try:
        with open(office_salt_path(env), encoding="ascii") as f:
            salt = f.read(256).strip()
    except (OSError, UnicodeError, ValueError):
        return None
    return salt if _SALT_RE.fullmatch(salt) else None


def ensure_office_salt(env=None):
    """The salt, created when missing; None when it cannot be read or made. Never raises: start_task must work without
    an origin, and this runs at server start. The value is written whole to a 0600 temp file in the same directory and
    published with os.link, which fails if the name exists: so the salt file is never seen partial or empty (a write
    that failed half way, ENOSPC or EIO, once left a 0-byte file read_office_salt rejected forever; review 2026-11-13),
    and a racing creator's value is never overwritten (rename would replace it after the other side read it)."""
    salt = read_office_salt(env)
    if salt is not None:
        return salt
    path = office_salt_path(env)
    tmp = None
    try:
        os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".office-salt.", dir=os.path.dirname(path) or ".")   # 0600
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(secrets.token_hex(16) + "\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass                                        # another server made it first: its value is the one read back
    except Exception as exc:                            # never raises (see above); said once on stderr, not swallowed
        print(f"cortados-route: cannot create the Office salt {path}: {type(exc).__name__}; task origins stay unset",
              file=sys.stderr)
        return None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass                                    # already gone; nothing else to undo
    return read_office_salt(env)


def origin_tag(salt: str, session_id: str) -> str:
    """The session's opaque Office tag (cortados-routed-subagents' sessionTag)."""
    return hashlib.sha256(f"{salt}:{session_id}".encode()).hexdigest()[:ORIGIN_TAG_HEX]


# The machine tag's domain label (pulse review round 1). The session tag hashes "<salt>:<session id>"; a session id
# never holds ":" (_SESSION_ID_RE), so "<salt>:cortados:machine" is never the input of any session's tag.
MACHINE_TAG_LABEL = "cortados:machine"


def machine_tag(salt: str) -> str:
    """This machine's opaque origin_machine tag: sha256("<salt>:cortados:machine") cut like origin_tag (the pulse pane's
    machineTag). Recorded on every task this server starts; the session view's untagged group is opened by it, so only
    a process that can read this machine's 0600 salt can ask for this machine's untagged tasks."""
    return hashlib.sha256(f"{salt}:{MACHINE_TAG_LABEL}".encode()).hexdigest()[:ORIGIN_TAG_HEX]


def origin_identity(env=None) -> dict:
    """{session, project, device, machine} of the session this server serves: session the Office tag (None without a
    salt or a session id), project the session's folder name, device this machine's short hostname (display only),
    machine the salt's machine_tag (None without a salt; set with or without a session id). Metadata only."""
    env = os.environ if env is None else env
    sid = (env.get(SESSION_ID_ENV) or "").strip()
    salt = read_office_salt(env)
    root = env.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    name = _child_module().office_name                  # the one Python copy of the mod's officeName
    return {"session": origin_tag(salt, sid) if salt and _SESSION_ID_RE.fullmatch(sid) else None,
            "project": name(os.path.basename(os.path.normpath(root))),
            "device": name(socket.gethostname().split(".")[0], device=True),
            "machine": machine_tag(salt) if salt else None}


# Why a task can have no session tag, said in start_task's result (`origin_note`) and once on stderr at server start.
# Reason: on 2026-11-22 three tasks started from a Claude desktop-app Code session were recorded with only their
# device. The app had passed that session its OWN cortados-route server (registered in claude_desktop_config.json, run
# by the app with cwd / and no CLAUDE_CODE_SESSION_ID or CLAUDE_PROJECT_DIR), which shadows the session's own
# server of the same name; the pulse pane then said "no task started from this session". Nothing in the call tells
# such a server which session asked, so it cannot recover the tag: it says so, and the pane shows these tasks under
# "started on this machine without a session tag" (provider/live.py `untagged`, docs/PULSE-PER-SESSION.md §11).
UNTAGGED_NO_SESSION = (
    "this cortados-route server has no Claude Code session id ({env} is unset or not one): it was started by an app, not by a "
    "Claude Code session (e.g. a cortados-route registered in the Claude desktop app's own MCP config, which the app "
    "also hands to its Code sessions and which then shadows the session's own server). The task is recorded with "
    "this machine's tag only and shows in the Pulse pane of this machine's sessions under \"started on this machine "
    "without a session tag\".")
UNTAGGED_NO_SALT = (
    "the Office salt file ({path}) is missing or unreadable, so neither this session's tag nor this machine's could be "
    "computed. The task is recorded with this machine's name only, which opens nothing: no session's Pulse pane shows "
    "it (the dashboard does).")


def untagged_reason(env=None):
    """Why origin_identity() gives no session tag here, as one sentence; None when it gives one. Without the salt the
    task gets no machine tag either, so it is shown in no session's pane (UNTAGGED_NO_SALT), whatever the session id."""
    env = os.environ if env is None else env
    sid = (env.get(SESSION_ID_ENV) or "").strip()
    if read_office_salt(env) is None:
        return UNTAGGED_NO_SALT.format(path=office_salt_path(env))
    if not _SESSION_ID_RE.fullmatch(sid):
        return UNTAGGED_NO_SESSION.format(env=SESSION_ID_ENV)
    return None


def task_origin(cfg: dict) -> dict:
    """The origin recorded on a start_task: the bot gateway's tasks are the bot's; anything else is this session's."""
    bot = _child_module().BOT_ORIGIN                    # bot_gateway.CLIENT
    if cfg.get("client") == bot:
        return {"session": bot, "project": None, "device": None, "machine": None}
    return origin_identity()


def recovery_note(cfg: dict):
    """The MCP `instructions` of a session that has tasks which may still be running (#102: after a restart its
    background watch commands are gone and it hears of no end), or None. Claude Code starts this server anew for a
    resumed session and shows its instructions to the model. Local records only, no ssh; never fails the handshake."""
    try:
        tag = task_origin(cfg)["session"] if cfg.get("client") is None else None
        n = len(_child_module().session_candidates(tag)) if tag else 0
    except Exception as exc:                            # said on stderr, never a failed handshake
        print(f"cortados-route: cannot look up this session's tasks: {type(exc).__name__}", file=sys.stderr)
        return None
    if not n:
        return None
    return (f"This session started {n} child task(s) earlier that may still be running, and its background watch "
            "commands ended with the previous process. Before other work, call list_tasks with mine: true and run the "
            "watch_command it returns in the background, so you are told when each task ends.")


def call_child_tool(name: str, a: dict, cfg: dict) -> dict:
    """Run one child-task tool. Errors come back as isError tool results; the provider token is scrubbed from every
    model-visible string (a child could echo it)."""
    if name == "start_task" and not a.get("chrome", False) and cfg.get("url_error"):
        return _err(cfg["url_error"])
    token = (cfg.get("token") or "").strip()
    try:
        ct = _child_module()
    except ImportError as exc:
        return _err(f"child tasks unavailable: cannot import cortados_router.child_tasks ({exc})")
    # Redact BOTH secrets: the env token (what route_task uses) and the token file's (what the child launcher uses);
    # they can differ, and a child could echo the one it was given. A token shorter than MIN_TOKEN_LEN is refused
    # outright (route_task refuses it too): it could not be redacted without mangling ordinary words.
    tokens = [token]
    try:
        tokens.append(ct.session.read_token(cfg.get("token_file") or ct.session.DEFAULT_TOKEN_FILE))
    except ct.session.SessionError:
        pass                                    # no token file: nothing more to redact (start_task reports it if needed)
    try:
        red = ct.Redactor(tokens)
    except ct.TaskError as exc:
        return _err(f"{name}: {exc}")
    try:
        if name == "start_task":
            out = ct.start(a.get("task"), a.get("cwd"), a.get("orchestrator") or "cortados",
                           a.get("permission_mode") or None, a.get("allowed_tools"),
                           cfg.get("url", ""), cfg.get("token_file"), a.get("chrome", False), red,
                           a.get("connectors"), client=cfg.get("client"), title=a.get("title"),
                           session_tag=cfg.get("session_tag"), repo=a.get("repo"), branch=a.get("branch"),
                           host=a.get("host"), parent_task_id=a.get("parent_task_id"), local=a.get("local"),
                           origin=task_origin(cfg), delegate=a.get("delegate", False),
                           profile=a.get("profile"), playbook=a.get("playbook"), role=a.get("role"),
                           overlay=a.get("overlay"), exclude_models=a.get("exclude_models"),
                           review_of=a.get("review_of"), acceptance=a.get("acceptance"),
                           owned_paths=a.get("owned_paths"), acceptance_paths=a.get("acceptance_paths"),
                           files=a.get("files"), isolation=a.get("isolation"))
            if isinstance(out, dict) and out.get("origin_session") is None and cfg.get("client") != \
                    ct.BOT_ORIGIN and "origin_note" not in out:
                # a nested task may have inherited its parent's origin (then origin_session is set): only a task that
                # really has none is explained
                out["origin_note"] = untagged_reason() or "no session tag was recorded for this task"
        elif name == "task_status":
            out = ct.status(a.get("task_id"), red, cfg.get("url", ""), token)
        elif name == "wait_task":
            out = ct.wait(a.get("task_id"), a.get("timeout_s"), red, provider_url=cfg.get("url", ""),
                          token=token)              # wait() reads the cap via wait_max_s(); a bad one is a TaskError
        elif name == "list_tasks":
            ids = a.get("ids")                  # internal (bot gateway): not advertised in the schema
            if a.get("mine") is True and cfg.get("client") != ct.BOT_ORIGIN:
                tag = task_origin(cfg)["session"]
                if tag is None:
                    raise ct.TaskError("this session's tasks cannot be told apart: " + (untagged_reason() or "no tag"))
                rows = ct.session_tasks(tag)
                for r in rows:
                    r.pop("origin_machine", None)
                out = {"tasks": rows}
                if rows:                        # --watch takes at most 64 ids per command (effect_boundary's rule)
                    tids = [r["task_id"] for r in rows]
                    cmds = [ct.watch_command(" ".join(tids[i:i + 64])) for i in range(0, len(tids), 64)]
                    out["watch_command"] = cmds[0]
                    if cmds[1:]:
                        out["more_watch_commands"] = cmds[1:]
            else:
                out = {"tasks": ct.list_recent(a.get("limit", 20), ids if isinstance(ids, list) else None)}
        elif name == "steer_task":
            out = ct.steer(a.get("task_id"), a.get("message"))
        else:
            out = ct.cancel(a.get("task_id"))
    except ct.TaskError as exc:
        ambiguous = getattr(exc, "ambiguous", False)
        if isinstance(exc, ct.StartFailed):
            # An unexpected exception inside start(), here or on the execution host, classified there by how far the
            # launch got: its message is already the whole guidance (type, where, what to do).
            text = str(exc)
        else:
            detail = (str(exc).strip()
                      or f"{type(exc).__name__} without a message (a cortados-router bug: please report it)")
            text = f"{name}: {detail}"
            if ambiguous and name == "start_task":
                text += AMBIGUOUS_START_HINT
        res = _err(red.text(text))
        if ambiguous:
            # The request may have reached the execution host (e.g. it timed out after sending a start), or the
            # failure came after a possible spawn: a child may be running. Machine-readable for callers that hold a
            # slot for it (bot_gateway); MCP's _meta is the protocol's place for such extensions, and clients ignore
            # keys they do not know.
            res["_meta"] = {AMBIGUOUS_META: True}
            if getattr(exc, "task_id", None):
                res["_meta"][TASK_ID_META] = exc.task_id
        return res
    except Exception as exc:
        # Anything else is a bug, but the caller must still get a specific, non-empty answer as a tool result (a
        # JSON-RPC 'internal error (X)' reads as an empty failure to a model). The exception TEXT is not passed on:
        # it is unscrubbed and may quote a record's content (#94); its type and where it happened are. Not ambiguous:
        # start() classifies every exception from the launch itself (StartFailed, above), so one that reaches here
        # happened outside it, before anything was launched.
        text = (f"{name} failed: unexpected {type(exc).__name__} in the cortados-route server on "
                f"{_short_host()} (a cortados-router bug: please report it with the time).")
        return _err(text + " Retrying may work.")
    # Redact the structure's strings BEFORE serializing: json.dumps escapes quotes and backslashes, so a token holding
    # either would no longer match once serialized.
    return {"content": [{"type": "text", "text": json.dumps(red.tree(out), indent=2)}]}


AMBIGUOUS_META = "cortados/ambiguous"     # call_child_tool's _meta key: the failed operation may have taken effect
TASK_ID_META = "cortados/task_id"         # with AMBIGUOUS_META: the id of the task that was launched, when one is known
AMBIGUOUS_START_HINT = (" No task id came back, but a task may have started anyway: run list_tasks and look for it "
                        "(by title or start time) before calling start_task again, so it does not run twice.")


def _short_host() -> str:
    try:
        return socket.gethostname().split(".")[0] or "this machine"
    except OSError:
        return "this machine"


def _err(text: str) -> dict:
    """An isError tool result: THE sink of every error text this server's tools return (start_task's unknown connector,
    route_task's routing error, ...), through _safe_error."""
    return {"content": [{"type": "text", "text": _safe_error(text)}], "isError": True}


def _rpc_error(base: dict, code: int, message: str) -> dict:
    """A JSON-RPC error reply; its message through _safe_error (a method name is client text)."""
    return {**base, "error": {"code": code, "message": _safe_error(message)}}


VIA_HEADER = "x-cortados-via"                       # provider/office.VIA_HEADER (a test keeps the two equal)


def _sub_orchestrator() -> bool:
    """Inside a child task, route_task is allowed only to a sub-orchestrator (start_task's `delegate: true`), decided as
    start_task decides depth: by the caller's record on this host (child_tasks.caller_identity: the nearest child-task
    runner among this process's ancestors), never by an env var. Anything that cannot be decided is a refusal."""
    try:
        ident = _child_module().caller_identity()
    except Exception:
        return False
    return bool(ident and ident.get("delegate") and ident.get("depth") == 1)


def route_task_office_headers(client=None, env=None) -> dict:
    """The work split's attribution of a route_task call (#127): x-cortados-session = this session's Office tag (the same
    tag start_task records as a task's origin and the pulse pane computes: origin_tag of the machine's shared salt and
    CLAUDE_CODE_SESSION_ID), and x-cortados-via: route_task. Without the salt or a session id, no session header: the
    call stays unattributed rather than guessed. A named client (the bot gateway) is not a session: via only."""
    out = {VIA_HEADER: "route_task"}
    if client:
        return out
    env = os.environ if env is None else env
    sid = (env.get(SESSION_ID_ENV) or "").strip()
    salt = read_office_salt(env) if _SESSION_ID_RE.fullmatch(sid) else None
    if salt:
        out["x-cortados-session"] = origin_tag(salt, sid)
    return out


def route_task(provider_url: str, token: str, task: str, context: str = "", max_tokens: int = DEFAULT_MAX_TOKENS,
               urlopen=urllib.request.urlopen, model=None, client=None, local=None) -> dict:
    """Post the subtask to the provider's /v1/messages and return the routed model's text as an MCP tool result.
    `local` (LOCAL_MODES) is sent as the x-cortados-local header; anything else is refused before any request."""
    provider_url, token = (provider_url or "").strip(), (token or "").strip()   # strip stray whitespace/newlines that break header validation
    # Never let the token reach model-visible text: every error below is scrubbed. A token too short to be a provider
    # token (a real one is a long random string) is refused instead of sent, so the scrub never has to choose between
    # leaking a short credential and mangling ordinary words that happen to contain it.
    scrub = lambda s: s.replace(token, "***") if token else s
    if model not in (None, "", "cortados"):
        try:
            ct = _child_module()
            ct.check_model_pin(ct.caller_identity(), model)
        except Exception as exc:
            return _err(f"route_task: {scrub(str(exc))}")
    if os.environ.get(NESTED_ENV) and not _sub_orchestrator():
        return _err("route_task is not available inside a CortadOS child task: do the work yourself")
    if not (provider_url and token):
        return _err("cortados route_task is not configured: set CORTADOS_PROVIDER_URL and CORTADOS_PROVIDER_TOKEN")
    if len(token) < MIN_TOKEN_LEN:
        return _err(f"cortados route_task: the provider token is shorter than {MIN_TOKEN_LEN} characters; it is not a "
                    f"provider token (check CORTADOS_PROVIDER_TOKEN or the token file)")
    if not (token.isascii() and token.isprintable()):
        # Reject a token that is not printable ASCII (control chars such as an embedded newline from a wrapped paste, or
        # non-ASCII) BEFORE building the request: urllib's header validator / latin-1 encoder would otherwise raise with
        # the token's escaped bytes or one of its characters, which the whole-token scrub misses.
        return _err("cortados route_task: CORTADOS_PROVIDER_TOKEN must be printable ASCII (no control characters such as "
                    "an embedded newline, no non-ASCII); fix it")
    if not (task and str(task).strip()):
        return _err("route_task requires a non-empty 'task'")
    if local in ("", None):
        local = None
    elif local not in LOCAL_MODES:
        return _err(f"route_task: local must be one of {', '.join(LOCAL_MODES)}")
    requested = "cortados"
    if model not in (None, "", "cortados"):
        # A pin: validated by the same function start_task's orchestrator uses (child_tasks.pin_model), so both tools
        # accept exactly the same names. Only this path imports the package; plain route_task stays standalone.
        try:
            ct = _child_module()
        except ImportError as exc:
            return _err(f"route_task: model pins need cortados_router.child_tasks ({exc})")
        try:
            requested = ct.pin_model(model)
        except ct.TaskError as exc:
            return _err(f"route_task: {exc}")
    prompt = str(task) if not context else f"{task}\n\nContext:\n{context}"
    try:
        mx = int(max_tokens) if max_tokens else DEFAULT_MAX_TOKENS
    except (TypeError, ValueError):
        mx = DEFAULT_MAX_TOKENS
    body = json.dumps({"model": requested, "max_tokens": mx,
                       "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}]}).encode()
    req = urllib.request.Request(provider_url.rstrip("/") + "/v1/messages", data=body, method="POST",
                                 # reveal: the provider answers with the backend model (and the lane's % left)
                                 # instead of `cortados`, so the trailer below can name what really ran
                                 headers={"content-type": "application/json", "x-api-key": token,
                                          "x-cortados-reveal": "1",
                                          # attribution: which front door asked (e.g. the bot gateway's "grokbot")
                                          **({"x-cortados-client": str(client)} if client else {}),
                                          **({LOCAL_HEADER: local} if local else {}),
                                          **route_task_office_headers(client)})
    try:
        # Parse this operation-specific setting only when route_task needs it. Importers use the URL resolver too;
        # unrelated ambient route settings must not break those imports.
        timeout_s = float(os.environ.get("CORTADOS_ROUTE_TIMEOUT_S", str(DEFAULT_TIMEOUT_S)))
        with urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            # Scrub the FULL message before truncating: cutting first could split the token at the 300-char boundary,
            # leaving a prefix of it that the whole-token scrub no longer matches (and so would leak).
            # Only a plain string message is passed on (as for routing errors below): str() of a list or dict is its
            # repr, whose escaping could carry the token past the scrub.
            msg = json.loads(exc.read()).get("error", {}).get("message")
            detail = (": " + scrub(msg)[:300]) if isinstance(msg, str) and msg else ""
        except Exception:
            pass
        return _err(scrub(f"cortados route_task: provider returned HTTP {exc.code}{detail}"))
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        # http.client.HTTPException covers a truncated body (IncompleteRead) after a dropped connection; ValueError covers
        # urllib's header validation, whose message would otherwise echo the token (scrubbed above).
        return _err(scrub(f"cortados route_task: could not reach the provider ({type(exc).__name__}: {exc})"))
    if not isinstance(data, dict) or data.get("type") == "error" or data.get("error"):
        err = data.get("error") if isinstance(data, dict) else None
        msg = err.get("message") if isinstance(err, dict) else None
        # The provider's error text is not ours to trust: it may echo the request's credential, so scrub it. Only a plain
        # string message is passed on; a raw payload is never formatted into the result, because repr/str escaping
        # (backslashes, quotes) would carry a token in a form the scrub no longer matches.
        if isinstance(msg, str) and msg:
            return _err("cortados route_task: routing error: " + scrub(msg)[:400])   # scrub, then truncate
        return _err(f"cortados route_task: routing error: unexpected provider response ({type(data).__name__})")
    blocks = [b.get("text", "") for b in (data.get("content") or []) if isinstance(b, dict) and b.get("type") == "text"]
    text = "\n".join(b for b in blocks if b).strip()
    model = data.get("model")
    model = model if isinstance(model, str) and model else "?"    # a non-string would be repr'd past the scrub
    # The delegate's own text is model-visible too: scrub it in case the provider or the delegate echoes the credential.
    # One trailing line names the model that really ran, so the orchestrator can see and report it (MCP clients may not
    # show _meta to the model).
    shown = scrub(model)
    shown = f"S1 → {shown}" if requested == "cortados" else shown      # routed by S1, or the pin that ran
    body_text = (scrub(text) or "(the delegate returned no text)") + f"\n\n[cortados: {shown}]"
    return {"content": [{"type": "text", "text": body_text}],
            "_meta": {"cortados/routed_model": scrub(model), "cortados/requested_model": requested}}


def local_switch(provider_url: str, token: str, state: str, node: str | None = None, urlopen=None) -> dict:
    """The local_switch tool: GET /v1/cortados/local (status) or POST /v1/cortados/local/switch, as an MCP result.
    The token is scrubbed from every model-visible string, as in route_task."""
    provider_url, token = (provider_url or "").strip(), (token or "").strip()
    scrub = lambda s: s.replace(token, "***") if token else s
    if state not in ("on", "off", "status"):
        return _err("local_switch: state must be 'on', 'off' or 'status'")
    if not (provider_url and token):
        return _err("local_switch is not configured: set CORTADOS_PROVIDER_URL and CORTADOS_PROVIDER_TOKEN (or the "
                    "token file)")
    if len(token) < MIN_TOKEN_LEN or not (token.isascii() and token.isprintable()):
        return _err("local_switch: the provider token is not a provider token (too short, or not printable ASCII)")
    named = node not in (None, "")              # status: a named node shows that node only; omitted, every node
    if named and not (isinstance(node, str) and node.strip()):
        return _err("local_switch: node must be a node id such as 'pro'")
    node = node.strip() if named else DEFAULT_LOCAL_NODE
    headers = {"x-api-key": token, "content-type": "application/json"}
    base = provider_url.rstrip("/")
    if state == "status":
        req = urllib.request.Request(base + "/v1/cortados/local", method="GET", headers=headers)
    else:
        req = urllib.request.Request(base + "/v1/cortados/local/switch", method="POST", headers=headers,
                                     data=json.dumps({"node": node, "on": state == "on"}).encode())
    try:
        with (urlopen or urllib.request.urlopen)(req, timeout=LOCAL_TIMEOUT_S) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            msg = json.loads(exc.read()).get("error", {}).get("message")
            detail = (": " + scrub(msg)[:400]) if isinstance(msg, str) and msg else ""
        except Exception:
            pass
        return _err(scrub(f"local_switch: provider returned HTTP {exc.code}{detail}"))
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        return _err(scrub(f"local_switch: could not reach the provider ({type(exc).__name__}: {exc})"))
    if not isinstance(data, dict):
        return _err("local_switch: unexpected provider response")
    if state == "status" and named:
        rows = [n for n in data.get("nodes") or [] if isinstance(n, dict)
                and str(n.get("node", "")).casefold() == node.casefold()]
        if not rows:
            return _err(scrub(f"local_switch: no local node {node[:40]!r} is configured on the provider"))
        data = {**data, "nodes": rows}
    return {"content": [{"type": "text", "text": scrub(json.dumps(data, indent=2))}]}


# Arguments a tool takes, though its schema does not advertise them, from the MCP boundary. None today: the bot
# gateway's list_tasks `ids` reaches call_child_tool directly, never through handle().
UNADVERTISED_ARGS: dict = {}
# Arguments callers reach for by another tool's name: named in the refusal so the caller fixes the call.
ARG_HINTS = {("start_task", "model"): "start_task pins its model with `orchestrator`, not `model`"}


def unknown_args(name: str, a: dict, tools: list) -> str | None:
    """#120: the refusal text when `a` holds an argument tool `name` does not declare, else None. A silently ignored
    argument is worse than a refused call: start_task with `model` ran routed while the caller believed it pinned a
    reviewer. Checked against the schema advertised in tools/list, so the two never drift."""
    schema = next((t.get("inputSchema", {}) for t in tools if t.get("name") == name), None)
    if schema is None:
        return None
    known = set(schema.get("properties", {})) | set(UNADVERTISED_ARGS.get(name, ()))
    extra = sorted(k for k in a if k not in known)
    if not extra:
        return None
    hints = [ARG_HINTS[(name, k)] for k in extra if (name, k) in ARG_HINTS]
    return (f"{name}: unknown argument{'s' if len(extra) > 1 else ''} {', '.join(repr(k[:60]) for k in extra[:10])}"
            f"{' (and more)' if len(extra) > 10 else ''}; nothing was run. Valid arguments: "
            f"{', '.join(sorted(schema.get('properties', {})))}." + "".join(f" Note: {h}." for h in hints))


def handle(msg: dict, cfg: dict) -> dict | None:
    """One JSON-RPC message in, one reply message out (None for a notification). Pure, for tests. Validates shapes so a
    malformed request yields a JSON-RPC error instead of crashing the session."""
    if not isinstance(msg, dict):
        return None                                     # a non-object line: no id to answer, drop it
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params")
    if not isinstance(params, dict):
        params = {}
    if mid is None:
        return None                                     # notifications need no answer
    base = {"jsonrpc": "2.0", "id": mid}
    if not isinstance(method, str):
        return _rpc_error(base, -32600, "invalid request: 'method' must be a string")
    if method == "initialize":
        req = params.get("protocolVersion")
        version = req if req in SUPPORTED_PROTOCOLS else PROTOCOL   # only echo versions we actually implement
        note = recovery_note(cfg)
        return {**base, "result": {"protocolVersion": version, "capabilities": {"tools": {}},
                                    "serverInfo": {"name": "cortados-route", "version": "0"},
                                    **({"instructions": note} if note else {})}}
    if method == "tools/list":
        return {**base, "result": {"tools": [TOOL] + _child_tools() + [LOCAL_TOOL, HOST_TOOL]}}
    if method == "tools/call":
        a = params.get("arguments")
        if not isinstance(a, dict):
            a = {}
        refused = unknown_args(params.get("name"), a, [TOOL] + _child_tools() + [LOCAL_TOOL, HOST_TOOL])
        if refused:
            return {**base, "result": _err(refused)}
        if params.get("name") in _CHILD_NAMES:
            return {**base, "result": call_child_tool(params["name"], a, cfg)}
        if params.get("name") == "host_switch":
            from cortados_router import child_tasks
            try:
                result = child_tasks.host_switch(a.get("state"), a.get("host"))
                return {**base, "result": {"content": [{"type": "text", "text": json.dumps(result)}]}}
            except (child_tasks.TaskError, child_tasks.exec_hosts.HostError, OSError, ValueError):
                return {**base, "result": _err("host_switch refused: hosting status/control unavailable or not owner-authorized")}
        if params.get("name") == "local_switch":
            if cfg.get("url_error"):
                return {**base, "result": _err(cfg["url_error"])}
            return {**base, "result": local_switch(cfg.get("url", ""), cfg.get("token", ""), a.get("state"),
                                                   a.get("node"))}
        if params.get("name") != "route_task":
            return {**base, "result": _err(f"unknown tool {params.get('name')!r}")}
        if cfg.get("url_error"):
            return {**base, "result": _err(cfg["url_error"])}
        return {**base, "result": route_task(cfg.get("url", ""), cfg.get("token", ""), a.get("task", ""),
                                              a.get("context", ""), a.get("max_tokens", DEFAULT_MAX_TOKENS),
                                              model=a.get("model"), local=a.get("local"))}
    if method == "ping":
        return {**base, "result": {}}
    return _rpc_error(base, -32601, f"method not found: {method}")


_out_lock = threading.Lock()


def _write(reply: dict) -> None:
    with _out_lock:                                     # serialize stdout across concurrent workers
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


def _dispatch(msg, cfg, write=_write) -> None:
    """Run one message's handler on its own thread so a slow route_task never blocks the stdin reader (pings stay
    prompt). Replies are matched by id, so out-of-order writes are fine."""
    def run():
        try:
            reply = handle(msg, cfg)
        except Exception as exc:                        # never let one bad request kill the session; the reply names only
                                                        # the exception type, as its text is unscrubbed and may echo config
            mid = msg.get("id") if isinstance(msg, dict) else None
            reply = (_rpc_error({"jsonrpc": "2.0", "id": mid}, -32603, f"internal error ({type(exc).__name__})")
                     if mid is not None else None)
        if reply is not None:
            write(reply)
    threading.Thread(target=run, daemon=True).start()


def _resolve_token() -> str:
    """The provider token: CORTADOS_PROVIDER_TOKEN if set, else the token file (CORTADOS_PROVIDER_TOKEN_FILE, default
    ~/.config/cortados/provider-token) — the same file the routed-subagents mod reads, so route_task needs only the URL
    configured, not the secret inlined in .mcp.json."""
    tok = (os.environ.get("CORTADOS_PROVIDER_TOKEN") or "").strip()
    if tok:
        return tok
    path = os.path.expanduser(os.environ.get("CORTADOS_PROVIDER_TOKEN_FILE") or "~/.config/cortados/provider-token")
    try:
        with open(path) as f:
            return f.read().strip()
    except (OSError, ValueError):                       # unreadable, or undecodable (UnicodeDecodeError is a ValueError):
        return ""                                       # never crash the stdio server; route_task reports 'not configured'


class ProviderURLError(ValueError):
    """Invalid endpoint configuration; messages name the source, never its contents."""


def resolve_provider_url(environ=None, *, required=True) -> str:
    """Resolve env > explicit file > per-machine file (stdlib, standalone-safe).

    Only an absent DEFAULT file may mean unconfigured for optional clients. An
    explicitly selected file or malformed value must never silently fall back.
    """
    env = os.environ if environ is None else environ
    source = "CORTADOS_PROVIDER_URL"
    url = (env.get(source) or "").strip()
    if not url:
        selected = env.get("CORTADOS_PROVIDER_URL_FILE")
        path = selected or "~/.config/cortados/provider-url"
        if path.startswith("~/"):
            path = os.path.join(env.get("HOME") or os.path.expanduser("~"), path[2:])
        source = f"provider URL file {path}"
        try:
            with open(path, encoding="utf-8") as f:
                url = f.read().strip()
        except FileNotFoundError:
            if not selected and not required:
                return ""
            raise ProviderURLError(f"{source}: not found") from None
        except (OSError, UnicodeError, ValueError):
            raise ProviderURLError(f"{source}: cannot read URL") from None
    try:
        parsed = urllib.parse.urlsplit(url)
        valid = (url.startswith(("http://", "https://")) and bool(parsed.hostname)
                 and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url))
        parsed.port  # malformed ports must fail before any request
    except ValueError:
        valid = False
    if not valid:
        raise ProviderURLError(f"{source}: expected one http:// or https:// URL with a host")
    return url.rstrip("/")


def _resolve_url() -> str:
    return resolve_provider_url()


def main() -> None:
    cfg = {"url": "", "token": _resolve_token(),
           "token_file": os.environ.get("CORTADOS_PROVIDER_TOKEN_FILE") or None,   # the child launcher reads the file
           # One opaque Office tag per server process: Claude Code starts one cortados-route server per session, so
           # the children it starts share a floor (provider/office.py). Random, not derived from any session id.
           "session_tag": secrets.token_hex(8)}
    ensure_office_salt()                                # the task origin's salt, shared with the mods (task_origin)
    why = untagged_reason()
    if why:                                             # said once where the app logs this server's stderr
        print("cortados-route: tasks started through this server carry no session tag: " + why, file=sys.stderr)
    try:
        cfg["url"] = _resolve_url()
    except ProviderURLError as exc:
        # Keep task management and unrouted Chrome/login tasks available without a provider.
        # Only provider-dependent calls report the retained, source-named configuration error.
        cfg["url_error"] = str(exc)
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            continue                                    # a malformed or pathologically nested line is skipped, not fatal
        for one in (msg if isinstance(msg, list) else [msg]):   # tolerate a JSON-RPC batch by dispatching each element
            _dispatch(one, cfg)


if __name__ == "__main__":
    main()
