"""One `codex app-server` thread per client conversation, with the client's tools served as Codex dynamic tools.

Owner of the rule that the headless Codex never runs a tool itself (bridge.py's invariant, for Codex): the app-server
starts with every built-in tool feature disabled, every MCP server of its config disabled, no hooks, plugins, skills,
apps or web search, in a read-only sandbox with approvals off and an empty scratch cwd; its only tools are the
client's, declared on thread/start as dynamicTools and executed by the client through item/tool/call. A turn ends
when Codex finishes (end_turn) or asks for a client tool the client has not answered yet (tool_use); the client's
next request carries the results, which answer the waiting JSON-RPC server requests. Anything that shows a built-in
tool or an MCP server ran is a BridgeError, never tolerated.

Code mode can still end a turn around an outstanding call (the model may pass its own exec yield_time_ms, overriding
codex_isolation's raised default). Every call is tracked with the turn that issued it, and a turn that completed is
closed for good: a call it still issues afterwards (a code-mode cell that outlived it) is refused to Codex at once and
never reaches the client, and its agent messages and items are dropped from client output, each drop logged. Each
client result is delivered exactly once: to the waiting cell while its turn is live, or, when the turn ended first,
only as text in a follow-up turn/start (MAX_FOLLOWUPS per user message), never both. Queued events are classified
strictly in FIFO order: a sibling call or agent message queued before the turn's completion is the live turn's and
reaches the client; only what follows the completion and names the ended turn is stale. A new user message instead of
the results fails every outstanding call to Codex and starts no follow-up. A state this cannot classify (a call or
message naming a turn this session never started, a turn that ended with a delivered result unread) is a BridgeError.

Verified against Codex CLI 0.163.0 (docs/PROVIDER-PLAN.md, P2). The app-server API is experimental, so the CLI
version is checked against the shared supported range. What the child is started with and what its config and login must show
is codex_isolation's; this module drives the protocol. The child runs on the user's real CODEX_HOME unless
`codex_home` names a dedicated, logged-in one. With the real home its AGENTS.md and skills still reach the thread;
that is logged (instructionSources), not hidden.
"""
from __future__ import annotations

import collections
import contextlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from cortados_router.codex_cli_version import check as check_cli_version
from cortados_router.provider import run_procs, timeouts
from cortados_router.provider.anthropic_wire import log_ids, log_safe, log_text, shown_id, shown_name
from cortados_router.provider import cooldown
from cortados_router.provider.bridge import (SCRATCH_NOTE, SCRATCH_REFUSED, BackendUnavailable, BridgeError, ThrottledTurn, names_scratch,
                                             write_line)
from cortados_router.provider.codex_isolation import (BENIGN_MCP_TOOLS, DEFAULT_EXEC_YIELD_MS, LEAKED_ITEMS,
                                                       REFUSED_EFFORTS, V1_APPROVALS, V2_APPROVALS, check_account,
                                                       check_command_line, check_effective_config, child_env,
                                                       client_tool_instructions, command_line, tool_aliases)

# The dynamic-tools API is experimental; the shared range is intentionally wider than the one live-tested app-server version.
# The app-server's environment is codex_isolation.child_env: an allowlist (child_env.py, #106), so an OpenAI/Codex API
# key or access token, which would bill an API account instead of the subscription login, never reaches it.
# Settle window (seconds) after the first unanswered tool call of a turn. Codex dispatches each item/tool/call as its
# function_call item finishes streaming, so sibling calls of one model message arrive seconds apart when their
# arguments are long (a Write payload), not in one stdout burst as the Claude CLI's do (bridge.SETTLE_S = 0.3).
# Too short: one model message is split into two tool_use replies and the client pays an extra round trip. Too long:
# every tool call waits that much before the client sees it. thread/tokenUsage/updated cannot replace the timer: in
# the live spike it arrived only after the tool result, not when the model's message ended.
CODEX_SETTLE_S = 2.0
# Seconds for initialize / account/read / config/read / thread/start: the app-server loads its config and may refresh
# the login first. Too short: a cold start on a slow disk is refused as a dead server. Too long: a hung binary holds
# the client's request that long before the 502.
HANDSHAKE_S = 60.0
# Seconds for one JSON-RPC line written to the server's stdin. A reply is short, so a pipe that cannot take it is a
# dead or wedged server. Too short: a healthy server under load is killed. Too long: a wedged one holds the session
# lock that long. Every write under a request deadline is bounded by the smaller of the two (_budget).
REPLY_WRITE_S = 10.0
# Seconds for the app-server to complete an interrupted turn: turn/interrupt is local and finishes within seconds.
# Too short: a turn mid-request is declared stuck while still winding down. Too long: an abandoned conversation
# holds its lock that long before the client sees the failure.
INTERRUPT_S = 30.0
# What a pending tool call is answered with when the client sends a new user message instead of its result (§A.13).
MOVED_ON = "cortados: the client moved on without a result"
# What Codex gets for an item/tool/call issued by a turn that already completed: the call is never forwarded, so a
# cancelled or superseded turn cannot make the client run (possibly mutating) work.
TURN_ENDED = "cortados: turn already ended; call refused"
# What the waiting cell gets for a call that was outstanding when its turn completed. The client still runs the call
# (the live turn asked for it), but its result goes to the model in the follow-up turn only, never also to this cell.
ENDED_AROUND = ("cortados: the turn ended before this call's result arrived; the result is given to the model in the "
                "next turn instead")
# Follow-up turns one user message may start to hand the model results its turn ended without. Each one is a model
# request on the subscription; a model that keeps ending turns around outstanding calls would otherwise loop for as
# long as the client keeps answering. Exceeded: a BridgeError naming the calls, never a reply that drops a result.
MAX_FOLLOWUPS = 3
# Characters of each late result's text the follow-up carries. The follow-up is a user message: an unbounded tool
# output there could exceed what one model input takes, and the cut is stated in the text.
LATE_RESULT_CHARS = 20000
# Seconds a MOVABLE turn (a tool-less one-shot, not pinned) may go without any event from the app-server before the
# bridge gives it up for another route (ThrottledTurn "stall"), instead of waiting out the CLI's own reconnects. Claude
# Code's auto-mode safety check gives each attempt 60 s at the shortest (docs/CODEX-BURST-LIMIT.md): S1 (4 s), this limit,
# the re-route's S1 (4 s), both backends' starts (2 s) and a 5-15 s replacement answer must fit. Measured over 5 days
# (2,641 Codex safety checks): 26 of the 2,496 that answered within a minute (1.0 %) took longer than this. A turn
# that is streaming (any event resets the clock) is never cut.
CHECK_STALL_S = 25.0
# The limit of every other movable turn (a route_task subtask, a summary; #191): past the CLI's first visible 429 (63-71 s),
# so a throttle is seen as one, and short enough that a replacement still answers inside timeouts.ONE_SHOT_WAIT_S. Of the
# 15,082 such Codex turns in router.db, 56 (0.4 %) took longer in all.
ONE_SHOT_STALL_S = 90.0
# A safety check's limit once the model refused or stalled ANOTHER turn after it began: the waiters are given up together
# instead of each waiting out its own. Not zero: the throttle is intermittent, and 96 % of sol's answers come within 15 s,
# so one slow answer never cuts siblings that are about to finish.
COOLING_STALL_S = 15.0
logger = logging.getLogger(__name__)
# #198 review: the start-up bound of the backends a thread starts (start_limit); unset: timeouts.START_TOTAL_S.
_start = threading.local()


@contextlib.contextmanager
def start_limit(seconds: float | None):
    """Every CodexSession this thread starts inside the block finishes its whole start-up (initialize to thread/start)
    within `seconds`, or raises BackendUnavailable("timeout"): an outage the server may move once (#198). Each request's
    own HANDSHAKE_S still applies within it. None: timeouts.START_TOTAL_S."""
    before = getattr(_start, "s", None)
    _start.s = seconds
    try:
        yield
    finally:
        _start.s = before

# JSON-RPC's "internal error": the app-server failed, it did not refuse. Not read as an outage on config/read, whose
# failure is the home's own config, which the isolation check must be able to read.
INTERNAL_ERROR = -32603


class CodexThrottled(ThrottledTurn):
    """The Codex app-server reported a request-rate refusal (429) or a capacity error mid-turn, or went quiet for
    its stall limit, on a tool-less one-shot: the bridge gives the turn up at once (the app-server would retry after
    65 s and then every 600 s, up to 29 minutes seen live) and the server serves it once on another route."""

    TEXT = {"rate_limit": "the Codex backend reported a rate limit (429) mid-turn on a tool-less turn; not waiting for "
                          "its retries",
            "capacity": "the Codex backend reported that the model is at capacity mid-turn on a tool-less turn; not "
                        "waiting for its retries",
            "stall": "codex app-server produced nothing for {stall:.0f}s on a tool-less turn; not waiting for its retries"}

    def __init__(self, kind: str, model: str, *, stall_s: float = ONE_SHOT_STALL_S):
        super().__init__(kind, model, self.TEXT[kind].format(stall=stall_s))


def throttle_kind(error: Any) -> str | None:
    """The cool-down kind a Codex error object (a mid-turn `error` notification's `error`, or a failed turn's) shows:
    "rate_limit" for an HTTP 429, "capacity" for the vendor's "at capacity" refusal, None for anything else (a 403, a
    TLS alert, a timeout, a used-up quota, which keep their own handling). Read from the fixed fields only."""
    if not isinstance(error, dict):
        return None
    info = error.get("codexErrorInfo")
    status = None
    if isinstance(info, dict):
        for detail in info.values():
            if isinstance(detail, dict) and detail.get("httpStatusCode") is not None:
                status = detail.get("httpStatusCode")
    details = error.get("additionalDetails")
    details = details if isinstance(details, str) else ""
    if status == 429 or re.search(r"\b429\b", details):
        return "rate_limit"
    if "at capacity" in details.casefold():
        return "capacity"
    return None


def _content_items(content: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """MCP tool-result content (anthropic_wire.mcp_content) as Codex DynamicToolCallResponse content items."""
    out = []
    for c in content:
        if c.get("type") == "text":
            out.append({"type": "inputText", "text": c.get("text", "")})
        elif c.get("type") == "image" and c.get("data"):
            # Codex refuses remote image URLs; a data URL is the one form that reaches the model.
            out.append({"type": "inputImage", "imageUrl": f"data:{c.get('mimeType') or 'image/png'};base64,{c['data']}"})
        else:
            out.append({"type": "inputText", "text": json.dumps(c)})
    return out


def _late_text(content: list[dict[str, Any]]) -> str:
    """One late result's content as text, cut at LATE_RESULT_CHARS (the cut is stated)."""
    parts = []
    for c in content:
        if c.get("type") == "text":
            parts.append(c.get("text", ""))
        elif c.get("type") == "image":
            parts.append(f"[image result ({c.get('mimeType') or 'image'}) not carried: the follow-up states results as text]")
        else:
            parts.append(json.dumps(c))
    text = "\n".join(parts)
    if len(text) > LATE_RESULT_CHARS:
        text = text[:LATE_RESULT_CHARS] + f"\n[cut at {LATE_RESULT_CHARS} of {len(text)} characters]"
    return text


def _late_input(late: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The follow-up turn's input, text only: every late result by call id, tool name, status and (cut) content."""
    out: list[dict[str, Any]] = [{"type": "text", "text": (
        "cortados: your previous turn ended before the results of these client tool calls arrived. They are below, by "
        "call id; use them to continue the task (do not call the tools again for the same results).")}]
    for entry in late:
        status = "error" if entry["is_error"] else "ok"
        out.append({"type": "text", "text": f"Result of call {entry['call_id']} (tool {entry['tool']}, status {status}):\n"
                                            f"{_late_text(entry['content'])}"})
    return out


def _turn_input(content: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Anthropic user content blocks as turn/start UserInput items."""
    out = []
    for b in content:
        if b.get("type") == "text":
            out.append({"type": "text", "text": b.get("text", "")})
        elif b.get("type") == "image" and (b.get("source") or {}).get("type") == "base64":
            src = b["source"]
            out.append({"type": "image", "url": f"data:{src.get('media_type') or 'image/png'};base64,{src.get('data', '')}"})
        else:
            out.append({"type": "text", "text": json.dumps(b)})     # unknown block: the model still sees it, as JSON
    return out


# Codex 0.166.0's thread/start refusals of one dynamic tool name (app-server thread_processor; the name always ends the
# message after ": "). Namespace refusals ("dynamic tool namespace ...") are deliberately not matched: this bridge
# declares no namespaces. _call appends " (code N)" to the message, which is not part of the name.
_REFUSAL = re.compile(
    r"(?:dynamic tool name is reserved"
    r"|duplicate dynamic tool name"
    r"|dynamic tool name has leading/trailing whitespace"
    r"|dynamic tool name must match \S+ to match Responses API"
    r"|dynamic tool name must be at most \d+ characters to match Responses API)"
    r": (?P<name>.*?)(?: \(code -?\d+\))?$", re.S)


def refused_tool_name(message: str) -> str | None:
    """The wire name a Codex dynamic-tool refusal spells out, or None when the message is in no known format."""
    m = _REFUSAL.search(message)
    return m.group("name") if m else None


class CodexSession:
    """Same contract as bridge.BridgeSession for server.py: id, lock, last_used, history, emitted, route,
    route_logged, dir, send_user, deliver, run_turn, close. Tool results arrive in-process (JSON-RPC), so there is
    no wait_result / MCP shim path; the Codex callId is the tool_use id handed to the client."""

    # Defaults for the burst-limit state (docs/CODEX-BURST-LIMIT.md), so a session built without __init__ (the unit
    # tests' bare sessions) is never movable and clears nothing.
    route: dict[str, Any] | None = None
    _one_shot = False
    safety_check = False                                # ClientTurn.safety_check, set by the registry
    _turn_throttled = False
    _turn_began = 0.0
    _model: str | None = None
    _fatal: BridgeError | None = None
    _initialized = False                                # the app-server answered `initialize`: it accepted its home
    _start_by = float("inf")                            # time.time() by which its start-up must end (start_limit)
    _start_limit = timeouts.START_TOTAL_S

    def __init__(self, *, system: str, tools: list[dict[str, Any]], model: str | None = None,
                 codex_bin: str | list[str] = "codex", codex_home: str | None = None, scratch_root: str | None = None,
                 exec_yield_ms: int = DEFAULT_EXEC_YIELD_MS,
                 popen: Callable[..., subprocess.Popen] = subprocess.Popen):
        self.id = uuid.uuid4().hex
        self.lock = threading.Lock()                    # one client request at a time per conversation
        self.last_used = time.time()
        self.emitted: set[str] = set()                  # tool_use ids (Codex callIds) handed to the client
        self.history: list[str] = []                    # reply_fingerprint of each reply, in order
        self.route: dict[str, Any] | None = None        # set by the registry
        self.route_logged = False
        self._pending: dict[str, Any] = {}              # callId -> JSON-RPC id of a LIVE turn's call awaiting its result
        self._delivered: dict[str, Any] = {}            # callIds whose result went to a live cell, item/completed due
        self._call_tools: dict[str, str] = {}           # callId -> client tool name, for naming late results
        self._call_turn: dict[str, str] = {}            # callId -> id of the turn that issued it
        self._orphaned: dict[str, str] = {}             # callId -> tool: its turn ended first; Codex already answered
        self._late: list[dict[str, Any]] = []           # client results for orphaned calls, for the follow-up turn
        self._turns: set[str] = set()                   # every turn id this session started
        self._ended: set[str] = set()                   # turns that completed: nothing of theirs reaches the client
        self._backlog: collections.deque = collections.deque()  # events taken off the queue early, read first
        self._carried: list[dict[str, Any]] = []        # blocks of an ended turn's events that preceded its completion,
                                                        # classified early by _absorb_backlog, due to the client next
        self._followups = 0                             # follow-up turns started for the current user message
        self._exec_yield_ms = exec_yield_ms
        self._events: queue.Queue = queue.Queue()       # ("request"|"notify", msg) | ("exit", code), from the reader
        self._replies: dict[Any, dict[str, Any]] = {}   # replies to our requests, by id
        self._cv = threading.Condition()
        self._closed = False
        self._exited: int | None = None
        self._fatal: BridgeError | None = None          # set by the reader on an isolation failure
        self._next_id = 0
        self._usage_total: dict[str, Any] = {}          # tokenUsage.total as last reported
        self._usage_mark: dict[str, Any] = {}           # tokenUsage.total at the last run_turn boundary
        self.thread_id: str | None = None
        self._turn_id: str | None = None
        self._aliases: dict[str, str] = {}              # dynamic tool name -> client tool name (tool_aliases)
        self._one_shot = not tools                      # a tool-less one-shot: movable on a 429 / capacity error / stall
        self._model = model                             # the routed model, for the cool-down when no route is set yet
        self._turn_throttled = False                    # this turn saw a 429 / capacity error: its completion clears nothing
        # One home for both readers: the explicit dedicated home, else an inherited CODEX_HOME, else the user's own.
        # This process reads its config.toml from its own cwd while the child's cwd is the scratch work dir, so a
        # relative value would name two different directories; it is made absolute once and the child is told it.
        home = os.path.abspath(os.path.expanduser(codex_home or os.environ.get("CODEX_HOME") or "~/.codex"))
        self.dir = Path(tempfile.mkdtemp(prefix="cortados-codex-", dir=scratch_root))
        self._stderr = None
        prefix = [codex_bin] if isinstance(codex_bin, str) else list(codex_bin)   # a list lets tests run a fake
        try:
            (self.dir / "work").mkdir()
            args, env = command_line(prefix, home, exec_yield_ms), child_env(home)
            check_command_line(args, exec_yield_ms)
            self._stderr = open(self.dir / "stderr.log", "w")
            self.proc = popen(args, cwd=self.dir / "work", env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=self._stderr, text=True, bufsize=1)
        except (OSError, BridgeError) as exc:
            # No process exists yet, so close() cannot run: release the stderr handle and the scratch dir by hand and
            # report the start failure as the BridgeError server.py answers with 502 (a backend that refused to start),
            # instead of an OSError that would drop the client's connection without a response.
            if self._stderr:
                self._stderr.close()
            shutil.rmtree(self.dir, ignore_errors=True)
            if isinstance(exc, BridgeError):
                raise
            raise BridgeError(f"cannot start {prefix[0]!r} as codex app-server: {exc}") from exc
        run_procs.track(self.proc, "codex")             # ended with its run, the handshake included (docs/RUN-ENDED.md)
        threading.Thread(target=self._read_stdout, daemon=True, name=f"cortados-codex-{self.id[:8]}").start()
        limit = getattr(_start, "s", None)
        self._start_limit = timeouts.START_TOTAL_S if limit is None else max(0.0, float(limit))
        self._start_by = time.time() + self._start_limit
        try:
            self._handshake(system, tools, model)
        except BaseException:
            self.close()                                # never leave an app-server behind a refused session
            raise

    # ------------------------------------------------------------------ app-server side
    def _handshake(self, system: str, tools: list[dict[str, Any]], model: str | None) -> None:
        info = self._call("initialize", {"clientInfo": {"name": "cortados-provider", "version": "0"},
                                         "capabilities": {"experimentalApi": True}}, self._start_left("initialize"))
        self._initialized = True
        self._notify("initialized")
        # Both checks run before thread/start: that is when Codex starts MCP servers and binds the provider, so a
        # refusal here means nothing ran. refreshToken=false: a refresh would spend the home's single-use token.
        check_account(self._call("account/read", {"refreshToken": False}, self._start_left("account/read")))
        config = self._call("config/read", {}, self._start_left("config/read"))
        check_effective_config(config["config"] if isinstance(config.get("config"), dict) else config, self._exec_yield_ms)
        self._aliases = tool_aliases(tools)
        declared = {v: k for k, v in self._aliases.items()}
        if self._aliases:
            logger.info("codex conversation %s: client tools Codex would refuse or swallow are declared as %s", self.id[:8],
                        ", ".join(f"{shown_name(wire)} -> {shown_name(client)}" for wire, client in sorted(self._aliases.items())))
        params: dict[str, Any] = {
            "cwd": str(self.dir / "work"), "ephemeral": True, "sandbox": "read-only", "approvalPolicy": "never",
            # Codex tells the model its cwd too (the scratch work dir): the same note and guard as bridge.SCRATCH_NOTE.
            "developerInstructions": client_tool_instructions([t["name"] for t in tools], self._aliases),
            "baseInstructions": (system or "You are a helpful assistant.") + "\n\n"
                                + SCRATCH_NOTE.format(work=self.dir / "work"),
            "dynamicTools": [{"type": "function", "name": declared.get(t["name"], t["name"]),
                              "description": t.get("description", ""),
                              "inputSchema": t.get("input_schema") or {"type": "object"}} for t in tools]}
        if model:
            params["model"] = model
        try:
            started = self._call("thread/start", params, self._start_left("thread/start"))
        except BridgeError as exc:
            raise self._tool_refusal(exc, params["dynamicTools"]) from exc
        thread = started.get("thread") or {}
        version = thread.get("cliVersion")
        try:
            check_cli_version(version, "app-server bridge")
        except ValueError as exc:
            # A literal template keeps the "cliVersion" category match in server._FAILURE_CATEGORIES (the drift
            # guard in test_provider.py requires it) while still carrying codex_cli_version's own bounded message.
            raise BridgeError(f"codex app-server reports cliVersion {log_safe(version)}: {exc}") from exc
        if not thread.get("id"):
            raise BridgeError("codex app-server answered thread/start without a thread id")
        if model and started.get("model") != model:
            # The route log and the x-cortados-route header name the routed model as the one that ran; a thread
            # Codex started on another slug (one the account's model/list lacks) must be refused, never run quietly.
            raise BridgeError(f"codex app-server started the thread on {log_safe(started.get('model'))}, not the routed "
                              f"{log_safe(model)}; the route log must name the model that ran")
        sandbox = (started.get("sandbox") or {}).get("type")
        if sandbox != "readOnly" or started.get("approvalPolicy") != "never":
            # Both were asked for on thread/start; a managed requirements.toml can override either, and a thread that
            # could write or ask for approvals is not the isolated one this bridge promises.
            raise BridgeError(f"codex app-server started the thread with sandbox {log_safe(sandbox)} and approvalPolicy "
                              f"{log_safe(started.get('approvalPolicy'))}, not the read-only / never that was requested")
        self.thread_id = thread["id"]
        logger.info("codex conversation %s: thread %s, model %s, codexHome %s, instructionSources %s", self.id[:8],
                    log_safe(self.thread_id), log_safe(started.get("model")), log_safe(info.get("codexHome"), 200),
                    log_safe(started.get("instructionSources"), 300))
        self._check_fatal()

    def _start_left(self, method: str) -> float:
        """The wait for one handshake request: HANDSHAKE_S, cut to what is left of the whole start-up's bound."""
        left = self._start_by - time.time()
        if left <= 0:
            raise BackendUnavailable("timeout", f"codex app-server did not finish starting within "
                                                f"{self._start_limit:.0f}s (before {method})")
        return min(HANDSHAKE_S, left)

    def _tool_refusal(self, exc: BridgeError, declared: list[dict[str, Any]]) -> BridgeError:
        """A thread/start refusal that names a declared dynamic tool, restated with the client's own tool name: the
        client must learn which of its tools Codex refused, never get a silently shortened tool set. Only the name
        Codex spelled out in one of its known refusal formats is looked up; the rest of the message is never scanned,
        so a client tool named like a word of the boilerplate ("tool", "reserved", ...) is never blamed."""
        # Parsed on Codex's raw text; shown only as str(exc), whose Codex text _call rendered with log_safe.
        raw = getattr(exc, "codex_message", None)
        msg = raw if isinstance(raw, str) else str(exc)
        if "dynamic tool" not in msg:
            return exc
        wire = refused_tool_name(msg)
        if wire is None or wire not in {d["name"] for d in declared}:
            return BridgeError(f"codex app-server refused a dynamic tool name this bridge cannot match to any of the "
                               f"client's declared tools (none of them is known to be wrong): {exc}")
        client = self._aliases.get(wire, wire)
        # The names as shown_name renders them (#117): a client's tool name never enters this message raw.
        shown = f"'{shown_name(client)}'" + (f" (declared to Codex as '{shown_name(wire)}')" if client != wire else "")
        return BridgeError(f"codex app-server refused client tool {shown}: {exc}")

    def _read_stdout(self) -> None:
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    logger.warning("cortados codex %s: non-JSON stdout line: %s", self.id[:8], log_safe(line, 200))
                    continue
                if not isinstance(msg, dict):
                    logger.warning("cortados codex %s: non-object stdout line: %s", self.id[:8], log_safe(line, 200))
                    continue
                if "method" in msg:                     # server request (with id) or notification (without)
                    if msg["method"] == "mcpServer/startupStatus/updated":
                        self._set_fatal(BridgeError("codex app-server started an MCP server "
                                                    f"({json.dumps(msg.get('params'))[:200]}): isolation failed"))
                    self._events.put(("request" if "id" in msg else "notify", msg))
                else:                                   # reply to one of our requests
                    with self._cv:
                        self._replies[msg.get("id")] = msg
                        self._cv.notify_all()
        except ValueError:
            pass                                        # close() shut stdout under us: the session is ending anyway
        code = self.proc.wait()
        with self._cv:
            self._exited = code
            self._cv.notify_all()
        self._events.put(("exit", code))

    def _set_fatal(self, exc: BridgeError) -> None:
        with self._cv:
            self._fatal = self._fatal or exc
            self._cv.notify_all()

    def _check_fatal(self) -> None:
        if self._fatal:
            raise self._fatal

    def _write(self, line: str, timeout: float) -> None:
        try:
            write_line(self.proc, line, timeout, "codex app-server", conversation_id=self.id)
        except BridgeError as exc:
            self._check_fatal()                         # an isolation failure is never reported as an outage
            if not self._initialized:
                raise
            raise BackendUnavailable("exited", str(exc)) from exc

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"method": method}
        if params is not None:
            msg["params"] = params
        self._write(json.dumps(msg) + "\n", REPLY_WRITE_S)

    def _reply(self, rid: Any, result: dict[str, Any] | None = None, error: dict[str, Any] | None = None,
               timeout: float = REPLY_WRITE_S) -> None:
        msg: dict[str, Any] = {"id": rid}
        msg.update({"error": error} if error else {"result": result})
        self._write(json.dumps(msg) + "\n", timeout)

    @staticmethod
    def _budget(deadline: float, what: str) -> float:
        """The write budget left under an absolute deadline; a passed deadline is a BridgeError, never a 0 s write
        (which would kill a healthy server for being a few microseconds late)."""
        left = deadline - time.time()
        if left <= 0:
            raise BridgeError(f"the request deadline passed {what}")
        return min(REPLY_WRITE_S, left)

    def _left(self, deadline: float | None, what: str) -> float:
        """_budget under a request deadline; REPLY_WRITE_S when the caller set none (deliver without a timeout)."""
        return REPLY_WRITE_S if deadline is None else self._budget(deadline, what)

    def _call(self, method: str, params: dict[str, Any], timeout: float, service: bool = False) -> dict[str, Any]:
        """One client request; returns its result or raises BridgeError for an error reply, exit or timeout. With
        `service`, tool calls of ended turns are refused while waiting (_service_while_waiting)."""
        self._next_id += 1
        rid = f"c-{self._next_id}"                      # strings: never in the server's integer id space
        deadline = time.time() + timeout
        self._write(json.dumps({"id": rid, "method": method, "params": params}) + "\n", timeout)
        done = lambda: rid in self._replies or self._closed or self._exited is not None or self._fatal
        while service:
            with self._cv:
                if self._cv.wait_for(done, timeout=min(0.02, max(deadline - time.time(), 0))) or time.time() >= deadline:
                    break
            self._service_while_waiting(deadline)
        with self._cv:
            self._cv.wait_for(done, timeout=max(deadline - time.time(), 0))
            reply = self._replies.pop(rid, None)
        self._check_fatal()
        if reply is None:
            if self._exited is not None:
                gone = BridgeError(f"codex app-server exited with code {self._exited} before answering {method}; "
                                   f"see {self.dir / 'stderr.log'}")
                # An exit by its own choice before `initialize` is how Codex refuses its home or config, not an outage.
                raise BackendUnavailable("exited", str(gone)) if self._initialized or self._exited < 0 else gone
            if self._closed:
                raise BridgeError("the session was closed")
            raise BackendUnavailable("timeout", f"codex app-server did not answer {method} within {timeout:.0f}s")
        if "error" in reply:
            err = reply.get("error") or {}
            refused = BridgeError(f"codex app-server refused {method}: {log_safe(err.get('message'), 300)} "
                                  f"(code {log_safe(err.get('code'))})")
            if err.get("code") == INTERNAL_ERROR and method != "config/read":
                refused = BackendUnavailable("internal_error", str(refused))
            # The raw text, for _tool_refusal's parser only (it never goes into a message or log line as it is).
            refused.codex_message = err.get("message") if isinstance(err.get("message"), str) else ""
            raise refused
        return reply.get("result") or {}

    def _drain_snapshot(self, deadline: float | None) -> bool:
        """Move the events queued when this is called into the backlog, in order; False when the deadline passed
        first. Bounded by the queue length seen on entry, not "until queue.Empty": a server that keeps streaming would
        otherwise hold the session lock (and grow the backlog) for as long as it streams. Whatever is not moved stays
        queued behind the backlog, so _next_event still sees every event once, in FIFO order."""
        for _ in range(self._events.qsize()):
            if deadline is not None and time.time() >= deadline:
                return False
            try:
                self._backlog.append(self._events.get_nowait())
            except queue.Empty:
                break
        return True

    def _service_while_waiting(self, deadline: float) -> None:
        """Refuse item/tool/call requests of ended turns now, whether already in the backlog or queued on entry; every
        other event keeps its order in the backlog. Each event is classified as it is taken, and only the events queued
        on entry are taken (see _drain_snapshot). Best effort under the deadline: it only runs between polls for a
        reply, so on expiry it stops cleanly and leaves the rest in order, the backlog's ahead of the queue's (_call
        then reports its own timeout, and run_turn refuses any stale call it later meets); nothing here must complete."""
        old, self._backlog = self._backlog, collections.deque()
        snapshot = self._events.qsize()
        while time.time() < deadline:
            event = old.popleft() if old else None
            if event is None:
                if snapshot <= 0:
                    break
                snapshot -= 1
                try:
                    event = self._events.get_nowait()
                except queue.Empty:
                    break
            kind, msg = event
            if (kind == "request" and msg.get("method") == "item/tool/call"
                    and (msg.get("params") or {}).get("turnId") in self._ended):
                # Never raise on the clock here (nothing must complete): out of time, the call is kept in order and
                # run_turn refuses it later; raising would lose it and the events still in `old`.
                left = deadline - time.time()
                if left <= 0:
                    self._backlog.append(event)
                    break
                self._refuse_stale_call(msg, min(REPLY_WRITE_S, left))
            else:
                self._backlog.append(event)
        self._backlog.extend(old)                       # not reached before the deadline: kept, in order

    # ------------------------------------------------------------------ client side
    def send_user(self, content: list[dict[str, Any]], timeout: float) -> None:
        """Start a turn with one user message. Pending tool calls are abandoned first (§A.13)."""
        self.last_used = time.time()
        deadline = time.time() + timeout
        self._followups = 0                             # MAX_FOLLOWUPS counts per user message
        if self._pending:
            self._abandon_turn(deadline)                # a live turn's calls: failed to Codex, the turn interrupted
        if self._orphaned or self._late:
            # Calls of a turn that already ended: Codex was answered when the turn ended (ENDED_AROUND), and the
            # client moved on instead of sending their results. No follow-up turn: the new message supersedes them.
            logger.warning("codex conversation %s: new user message while the ended turn %s still had calls %s "
                           "outstanding; they stay failed and no follow-up turn starts", self.id[:8], log_safe(self._turn_id),
                           log_ids(list(self._orphaned) + [e["call_id"] for e in self._late]))
        if self._carried:
            logger.warning("codex conversation %s: new user message before %d block(s) of the ended turn %s reached "
                           "the client; they are dropped", self.id[:8], len(self._carried), log_safe(self._turn_id))
        self._orphaned, self._late, self._delivered, self._carried = {}, [], {}, []
        self._start_turn(_turn_input(content), deadline)

    def _start_turn(self, items: list[dict[str, Any]], deadline: float) -> None:
        """turn/start with these input items, under the request's deadline."""
        self._budget(deadline, "before the turn could start")      # never start backend work for an expired request
        self._turn_throttled = False                    # per turn: a clean later turn may clear the cool-down
        self._turn_began = time.monotonic()             # cooldown: which refusals this turn came before
        params: dict[str, Any] = {"threadId": self.thread_id, "summary": "none", "input": items}
        effort = (self.route or {}).get("effort")       # only a route that carries one; otherwise the model default
        if effort:
            if str(effort).lower() in REFUSED_EFFORTS:
                raise BridgeError(f"reasoning effort {log_safe(effort)} is refused on the Codex backend: it turns on Codex's "
                                  f"automatic task delegation (its own sub-agents), which this bridge must never run")
            params["effort"] = effort
        # While turn/start waits, a cell of an ended turn may still call a tool; it is refused there and then, so a
        # server that serves requests in order never waits on us (_service_while_waiting).
        result = self._call("turn/start", params, deadline - time.time(), service=True)
        turn_id = (result.get("turn") or {}).get("id")
        if not isinstance(turn_id, str) or not turn_id:
            raise BridgeError("codex app-server answered turn/start without a turn id")
        if turn_id in self._turns:
            raise BridgeError(f"codex app-server answered turn/start with the id of an earlier turn ({log_safe(turn_id)})")
        self._turn_id = turn_id
        self._turns.add(turn_id)

    def _start_followup(self, deadline: float) -> None:
        """A follow-up turn that hands the model the results its previous turn ended without."""
        late, ids = self._late, [e["call_id"] for e in self._late]
        if self._followups >= MAX_FOLLOWUPS:
            raise BridgeError(f"the Codex turn ended around outstanding tool calls {MAX_FOLLOWUPS} times for one user "
                              f"message; refusing another follow-up turn (late results for {log_ids(ids)})")
        self._followups += 1
        logger.warning("codex conversation %s: turn %s ended before the results for %s were consumed; follow-up turn "
                       "%d/%d carries them", self.id[:8], log_safe(self._turn_id), log_ids(ids), self._followups, MAX_FOLLOWUPS)
        self._start_turn(_late_input(late), deadline)
        self._late = []

    def _abandon_turn(self, deadline: float) -> None:
        """The client sent a new user message instead of the results Codex is waiting for (a Claude Code interrupt):
        every pending call is failed with MOVED_ON, the turn is interrupted and drained, so the next turn/start starts
        a turn instead of steering the old one."""
        logger.warning("codex conversation %s: new user message while %d tool call(s) are unanswered; failing them "
                       "and interrupting the turn", self.id[:8], len(self._pending))
        # Every write here is bounded by what is left of the request's deadline, not by a fresh REPLY_WRITE_S each: a
        # server that drains stdin slowly would otherwise hold the session lock for pending × REPLY_WRITE_S.
        for rid in list(self._pending.values()):
            self._reply(rid, {"success": False, "contentItems": [{"type": "inputText", "text": MOVED_ON}]},
                        timeout=self._budget(deadline, "while failing the abandoned tool calls"))
        self._pending.clear()
        turn_id = self._turn_id
        try:
            self._call("turn/interrupt", {"threadId": self.thread_id, "turnId": turn_id}, min(INTERRUPT_S, deadline - time.time()))
        except BridgeError as exc:
            # The turn may have ended on its own between the failed results and the interrupt; its turn/completed is
            # then already queued and the drain below finds it. Anything else surfaces there as a timeout.
            logger.warning("codex conversation %s: turn/interrupt refused: %s", self.id[:8], exc)
        drain_until = min(deadline, time.time() + INTERRUPT_S)
        while True:
            # Checked on every iteration, not only when the queue runs dry: a backlog that keeps the queue non-empty
            # (a server streaming errors) would otherwise hold the request thread and the lock past the deadline.
            if time.time() >= drain_until:
                raise BridgeError(f"codex app-server did not complete the interrupted turn within {INTERRUPT_S:.0f}s")
            try:
                kind, msg = self._next_event(max(drain_until - time.time(), 0))
            except queue.Empty:
                continue
            if kind == "exit":
                raise BridgeError(f"codex app-server exited with code {msg} while a turn was being interrupted")
            if kind == "request":
                budget = self._budget(drain_until, "while draining the abandoned turn")
                if msg["method"] == "item/tool/call":   # a late sibling call of the abandoned turn
                    self._reply(msg["id"], {"success": False, "contentItems": [{"type": "inputText", "text": MOVED_ON}]},
                                timeout=budget)
                else:
                    self._answer(msg, timeout=budget)
                continue
            self._note_notification(msg)
            if msg.get("method") == "turn/completed" and (msg.get("params") or {}).get("turn", {}).get("id") == turn_id:
                logger.info("codex conversation %s: abandoned turn %s ended %s", self.id[:8], log_safe(turn_id),
                            log_safe(msg["params"]["turn"].get("status")))
                if turn_id:
                    self._ended.add(turn_id)
                return

    def deliver(self, results: dict[str, dict[str, Any]], timeout: float | None = None) -> None:
        """Answer the pending item/tool/call requests with the client's results, all of them in one request. With
        `timeout`, every reply write is bounded by what is left of it, not by a fresh REPLY_WRITE_S each."""
        deadline = time.time() + timeout if timeout is not None else None
        unknown = [i for i in results if i not in self.emitted]
        if unknown:
            raise BridgeError(f"tool results for ids this session never issued: {log_ids(unknown)}")
        if self._pending and self._orphaned:
            raise BridgeError(f"calls of a live turn {log_ids(self._pending)} and of an ended one {log_ids(self._orphaned)} "
                              f"are outstanding at once; this bridge cannot tell which turn the results belong to")
        waiting = list(self._pending) + list(self._orphaned)
        stale = [i for i in results if i not in waiting]
        if stale:
            raise BridgeError(f"tool results for calls no longer waiting (answered earlier, or abandoned when the "
                              f"client moved on): {log_ids(stale)}")
        missing = [i for i in waiting if i not in results]
        if missing:
            # Codex continues only once every call of the model's message is answered; a partial answer would hang
            # the turn until the deadline. Refuse it instead.
            raise BridgeError(f"results for {len(results)} of {len(waiting)} pending tool calls; every call of "
                              f"one assistant message must be answered in one request (missing {log_ids(missing)})")
        self.last_used = time.time()
        # A completion the reader already queued decides where these results go: a turn that ended is never written
        # to. Whatever the turn sent before that completion is still the live turn's (FIFO): _absorb_backlog keeps it.
        self._absorb_backlog(deadline)
        for call_id, r in results.items():
            entry = {"call_id": call_id, "tool": self._call_tools.get(call_id, "?"), "is_error": bool(r.get("isError")),
                     "content": r.get("content") or []}
            if call_id in self._orphaned:
                del self._orphaned[call_id]
                self._late.append(entry)                # the follow-up turn carries it; the cell never gets it
                continue
            self._reply(self._pending.pop(call_id), {"success": not r.get("isError"),
                                                     "contentItems": _content_items(r.get("content") or [])},
                        timeout=self._left(deadline, "while delivering the tool results"))
            self._delivered[call_id] = True

    def _absorb_backlog(self, deadline: float | None) -> None:
        """Before results are written: when the reader has already queued the live turn's completion, classify every
        queued event up to and including it now, strictly in FIFO order, exactly as run_turn would. What precedes the
        completion belongs to the live turn: a sibling call becomes pending (then orphaned with the rest when the
        completion closes the turn) and goes to the client as tool_use, an agentMessage is kept as text; both wait in
        _carried for the next run_turn. Only events after the completion that name the ended turn are stale; they stay
        in the backlog, where run_turn or _service_while_waiting refuses or drops them.

        Exactly-once for the results being delivered: the completion was emitted before this write could be, so the
        turn is over whether or not siblings came first, and every one of its calls is answered ENDED_AROUND by
        _end_turn; those results then go only as text in a follow-up turn/start, never also to the cell. With no
        completion queued yet the results go to the live cells and nothing is classified early.

        The drain covers the events queued on entry (a completion queued before this call is among them; one queued
        later is the ordinary race _end_turn guards) and keeps the deadline. Unlike _service_while_waiting this must
        complete: results written without having looked for a queued completion could reach an ended turn's cells. So
        on expiry it raises the request-deadline BridgeError before any result is written, with every event not yet
        classified kept in the backlog (or the queue) in order. That restore only guarantees nothing was written: any
        BridgeError from deliver ends the session (the server drops it), so no later pass resumes from this state."""
        if not self._drain_snapshot(deadline):
            self._budget(deadline, "while reading the queued events before the tool results")
        if self._turn_id in self._ended:
            return
        events = list(self._backlog)
        boundary = next((i for i, (kind, msg) in enumerate(events)
                         if kind == "notify" and msg.get("method") == "turn/completed"
                         # Any status: a failed or interrupted turn has ended too, and its cells must not be written
                         # to; _handle_event raises the failed-turn BridgeError at the boundary before any result is.
                         and ((msg.get("params") or {}).get("turn") or {}).get("id") == self._turn_id), None)
        if boundary is None:
            return
        logger.warning("codex conversation %s: turn %s completed before the client's results arrived; they go to a "
                       "follow-up turn, not to the turn's cell (%d earlier event(s) of the turn kept in order)",
                       self.id[:8], log_safe(self._turn_id), boundary)
        self._backlog = collections.deque(events[boundary + 1:])
        for i, (kind, msg) in enumerate(events[:boundary + 1]):
            if deadline is not None and time.time() >= deadline:
                self._backlog.extendleft(reversed(events[i:boundary + 1]))   # unclassified, back in front, in order
                self._budget(deadline, "while classifying the queued events before the tool results")
            self._handle_event(kind, msg, self._carried, deadline)

    def _end_turn(self, turn_id: str, deadline: float | None) -> None:
        """Close a completed turn for good: its outstanding calls are answered to Codex with ENDED_AROUND and become
        orphaned (the client still owes their results, which only a follow-up turn will carry). A result already
        written to its cell and never consumed (no item/completed) is a BridgeError: whether the model read it cannot
        be known, and replaying it could deliver it twice."""
        self._ended.add(turn_id)
        unread = sorted(self._delivered)
        if unread:
            raise BridgeError(f"the Codex turn {log_safe(turn_id)} completed without consuming the delivered tool results for "
                              f"{log_ids(unread)}; whether the model saw them is unknown, so they are neither dropped nor replayed")
        for call_id in [c for c in self._pending if self._call_turn.get(c) == turn_id]:
            self._reply(self._pending.pop(call_id), {"success": False, "contentItems": [
                {"type": "inputText", "text": ENDED_AROUND}]}, timeout=self._left(deadline, "while closing the ended turn's calls"))
            self._orphaned[call_id] = self._call_tools.get(call_id, "?")
        if self._pending:
            raise BridgeError(f"calls {log_ids(self._pending)} are pending but belong to no live turn")

    def _next_event(self, timeout: float) -> tuple[str, Any]:
        """The next event: the backlog first, then the reader's queue. Raises queue.Empty after `timeout`."""
        if self._backlog:
            return self._backlog.popleft()
        return self._events.get(timeout=timeout)

    def _refuse_stale_call(self, msg: dict[str, Any], timeout: float) -> None:
        """Answer an item/tool/call of an ended turn with TURN_ENDED; it never reaches the client."""
        params = msg.get("params") or {}
        logger.warning("codex conversation %s: item/tool/call %s (tool %s) from ended turn %s refused, not forwarded",
                       self.id[:8], log_safe(params.get("callId")), shown_name(params.get("tool")),
                       log_safe(params.get("turnId")))
        self._reply(msg["id"], {"success": False, "contentItems": [{"type": "inputText", "text": TURN_ENDED}]},
                    timeout=timeout)

    def _owning_turn(self, params: dict[str, Any], what: str) -> str:
        """The turn a call or item names; a turn this session never started is a BridgeError (never guessed)."""
        turn_id = params.get("turnId")
        if turn_id not in self._turns and turn_id not in self._ended:
            raise BridgeError(f"codex app-server sent {what} for turn {log_safe(turn_id)}, which this session never "
                              f"started (current {log_safe(self._turn_id)})")
        return turn_id

    # ------------------------------------------------------------------ the burst limit (docs/CODEX-BURST-LIMIT.md)
    def _lane_model(self) -> tuple[str, str]:
        """(lane, model) of this session's route, for the cool-down's key; the codex lane and the started model when the
        registry set no route (a fixed-model endpoint)."""
        route = self.route or {}
        lane = ((route.get("route") or {}).get("chosen") or {}).get("lane") or "codex"
        return str(lane), str(route.get("model") or self._model or "")

    def _movable(self) -> bool:
        """Whether a refusal or stall ends this turn here, for the server to serve it once elsewhere: a tool-less
        one-shot the client did not pin. A pinned request is the person's choice of model and is left to the CLI's
        retries; so is every tool-using conversation, which is never moved mid-turn."""
        return self._one_shot and not (self.route or {}).get("pinned")

    def _throttled(self, error: Any, where: str) -> None:
        """A 429 or capacity error the app-server reported: the model cools down for new routing (routing._choose), and
        a movable turn is given up (CodexThrottled) for the server's fallback; any other turn is logged and left to
        the CLI's own retries. Nothing here touches the usage cache: a burst refusal says nothing about the allowance."""
        kind = throttle_kind(error)
        if kind is None:
            return
        self._turn_throttled = True
        lane, model = self._lane_model()
        cooldown.note(lane, model, kind)
        if self._movable():
            logger.warning("codex_burst: %s on %s/%s %s conversation %s: the tool-less turn is given up for another "
                           "route, not left to the CLI's retries", kind, lane, model, where, self.id[:8])
            raise CodexThrottled(kind, model)
        logger.warning("codex_burst: %s on %s/%s %s conversation %s: %s; left to the CLI's retries", kind, lane, model,
                       where, self.id[:8], "pinned" if (self.route or {}).get("pinned") else "a tool-using conversation")

    # ------------------------------------------------------------------ one turn
    def run_turn(self, timeout: float) -> tuple[list[dict[str, Any]], str, dict[str, int]]:
        """Read the app-server until the turn completes or blocks on client tool calls. Returns (blocks, stop, usage)."""
        blocks, self._carried = self._carried, []       # what _absorb_backlog kept of the ended turn comes first
        deadline = time.time() + timeout
        settle_until: float | None = None               # set once a call is pending: sibling calls arrive together
        # A movable turn (the burst limit above) is given up when the app-server sends nothing at all for
        # ONE_SHOT_STALL_S (a safety check: CHECK_STALL_S, or COOLING_STALL_S once the model refused another turn since it
        # began); every event, content or not, resets the clock, so a streaming answer is never cut.
        quiet_from = time.time() if self._movable() else None
        if self._turn_id in self._ended:
            shown = {b["id"] for b in blocks if b["type"] == "tool_use"}
            if self._orphaned and not self._pending and set(self._orphaned) <= shown:
                # Sibling calls the ended turn issued before its completion: the client sees them now, and their
                # results join the late ones in the follow-up turn.
                logger.warning("codex conversation %s: turn %s ended with sibling calls %s the client has not seen; "
                               "returning them as tool_use", self.id[:8], log_safe(self._turn_id), log_ids(self._orphaned))
                return self._finish(blocks, "tool_use")
            if self._pending or self._orphaned:
                raise BridgeError(f"run_turn on the ended Codex turn {log_safe(self._turn_id)} with calls "
                                  f"{log_ids(list(self._pending) + list(self._orphaned))} still unanswered")
            if not self._late:
                raise BridgeError(f"run_turn on the ended Codex turn {log_safe(self._turn_id)} with no late results to continue from")
            self._start_followup(deadline)
        while True:
            self._check_fatal()
            now = time.time()
            if now >= deadline:
                # The absolute deadline holds whatever keeps arriving: a server that streams notifications forever
                # (each one re-arming the settle window) would otherwise hold the request thread, the session lock and
                # the backend past TURN_TIMEOUT_S. Calls already collected are returned; nothing collected is a failure.
                if settle_until:
                    return self._finish(blocks, "tool_use")
                raise BridgeError(f"codex app-server did not finish the turn within {timeout:.0f}s")
            wait = min(settle_until, deadline) - now if settle_until else deadline - now
            early = False
            if quiet_from is not None:
                early = self.safety_check and cooldown.refused_since(*self._lane_model(), self._turn_began)
                stall_s = CHECK_STALL_S if self.safety_check else ONE_SHOT_STALL_S
                if early:
                    stall_s = min(COOLING_STALL_S, stall_s)
                wait = min(wait, quiet_from + stall_s - now, 0.5)     # 0.5: another turn's refusal is seen promptly
            try:
                kind, msg = self._next_event(max(wait, 0))
            except queue.Empty:
                if settle_until and time.time() >= settle_until:
                    return self._finish(blocks, "tool_use")
                if quiet_from is not None and time.time() >= quiet_from + stall_s:
                    lane, model = self._lane_model()
                    if not early:                       # a full silent wait is evidence; a shortened one is not
                        cooldown.note(lane, model, "stall")
                    logger.warning("codex_burst: stall on %s/%s conversation %s: no event for %.0fs on a tool-less turn; "
                                   "given up for another route", lane, model, self.id[:8], stall_s)
                    raise CodexThrottled("stall", model, stall_s=stall_s)
                continue                                # the deadline check at the top of the loop decides
            if quiet_from is not None:
                quiet_from = time.time()
            if self._handle_event(kind, msg, blocks, deadline) == "completed":
                if self._orphaned:
                    # The model ended the turn around calls it had issued (code mode yielded): they still go to the
                    # client, and their results come back through deliver() for a follow-up turn.
                    logger.warning("codex conversation %s: turn %s completed with calls %s outstanding; returning them "
                                   "as tool_use", self.id[:8], log_safe(self._turn_id), log_ids(self._orphaned))
                    return self._finish(blocks, "tool_use")
                return self._finish(blocks, "end_turn")
            if self._pending:
                settle_until = time.time() + CODEX_SETTLE_S   # the server is still talking: keep collecting siblings

    def _handle_event(self, kind: str, msg: Any, blocks: list[dict[str, Any]], deadline: float | None) -> str | None:
        """One event, in arrival order: a client tool call of the live turn becomes a tool_use block and a pending
        call, its agentMessage a text block, server requests are answered, and the live turn's completion closes it
        (returns "completed"). A call naming an ended turn is refused and its agentMessage dropped. Shared by run_turn
        and _absorb_backlog, so every event is classified the same way, strictly in FIFO order."""
        if kind == "exit":
            raise BridgeError(f"codex app-server exited with code {msg}; see {self.dir / 'stderr.log'}")
        if kind == "request":
            params = msg.get("params") or {}
            if msg["method"] == "item/tool/call":
                call_id, args = params.get("callId"), params.get("arguments")
                if args is None:
                    args = {}
                if not isinstance(call_id, str) or not call_id or not isinstance(args, dict):
                    raise BridgeError(f"codex app-server sent a malformed item/tool/call: {json.dumps(params)[:300]}")
                owner = self._owning_turn(params, f"item/tool/call {log_safe(call_id)}")
                if owner in self._ended:
                    self._refuse_stale_call(msg, self._left(deadline, "while refusing a stale tool call"))
                    return None
                if owner != self._turn_id:
                    raise BridgeError(f"codex app-server sent item/tool/call {log_safe(call_id)} for turn {log_safe(owner)}, "
                                      f"which is neither current ({log_safe(self._turn_id)}) nor ended")
                if call_id in self.emitted:
                    raise BridgeError(f"codex app-server reused tool call id {log_safe(call_id)}")
                name = params.get("tool") or ""
                scratch = self.dir
                if names_scratch(args, scratch):
                    # Never forwarded (bridge.SCRATCH_NOTE): answered here with the refusal, and the turn goes on.
                    logger.warning("codex conversation %s: item/tool/call %s (tool %s) names the backend's scratch "
                                   "dir; answered with an error, not forwarded", self.id[:8], log_safe(call_id),
                                   shown_name(self._aliases.get(name, name)))
                    self._reply(msg["id"], {"success": False, "contentItems": [
                        {"type": "inputText", "text": SCRATCH_REFUSED.format(name=scratch.name)}]},
                        timeout=self._left(deadline, "while refusing a scratch-dir tool call"))
                    return None
                blocks.append({"type": "tool_use", "id": call_id, "name": self._aliases.get(name, name), "input": args})
                self._call_tools[call_id] = self._aliases.get(name, name)
                self._call_turn[call_id] = owner
                self._pending[call_id] = msg["id"]
                self.emitted.add(call_id)
            else:
                self._answer(msg, timeout=self._left(deadline, "while answering a server request"))
        else:
            self._note_notification(msg)
            params = msg.get("params") or {}
            method = msg.get("method")
            if method == "item/completed":
                item = params.get("item") or {}
                if item.get("type") == "dynamicToolCall":
                    self._delivered.pop(item.get("id"), None)   # Codex consumed this delivered result
                elif item.get("type") == "agentMessage" and item.get("text"):
                    owner = self._owning_turn(params, "an agentMessage")
                    if owner in self._ended:
                        logger.warning("codex conversation %s: agentMessage from ended turn %s dropped (%d chars), "
                                       "not shown to the client", self.id[:8], log_safe(owner), len(item["text"]))
                    elif owner != self._turn_id:
                        raise BridgeError(f"codex app-server sent an agentMessage for turn {log_safe(owner)}, which is "
                                          f"neither current ({log_safe(self._turn_id)}) nor ended")
                    else:
                        blocks.append({"type": "text", "text": item["text"]})
            elif method == "turn/completed":
                turn = params.get("turn") or {}
                if turn.get("id") in self._ended:
                    logger.info("codex conversation %s: turn/completed again for ended turn %s; ignored", self.id[:8],
                                log_safe(turn.get("id")))
                    return None
                if turn.get("id") != self._turn_id:
                    raise BridgeError(f"codex app-server completed turn {log_safe(turn.get('id'))}, which is not the "
                                      f"current turn {log_safe(self._turn_id)}")
                if turn.get("status") == "completed":
                    self._end_turn(self._turn_id, deadline)
                    if not self._turn_throttled:
                        # A clean answer is the evidence a cool-down waits for. A turn that answered only after the
                        # CLI's retry wait saw the limit itself and clears nothing (it would re-admit a throttled model
                        # every time one of its stalled turns finally came through, and reset the lengthening window).
                        cooldown.clear(*self._lane_model(), since=self._turn_began)
                    return "completed"
                self._ended.add(self._turn_id)
                err = turn.get("error") or {}
                from cortados_router.provider import safety_filter
                safety_filter.check(err, safety_check=self.safety_check)
                self._throttled(err, "ended the turn of")  # a turn Codex gave up on after its own 429 / capacity retries
                info = err.get("codexErrorInfo")
                raise BridgeError(f"the Codex turn {log_text(turn.get('status'), 60)}: {log_text(err.get('message') or 'no message')} "
                                  f"({shown_id(info) if isinstance(info, str) else json.dumps(info)[:300]})")
        return None

    def _note_notification(self, msg: dict[str, Any]) -> None:
        """Notifications that are not turn content: isolation and item checks, usage, mid-turn errors."""
        method, params = msg.get("method"), msg.get("params") or {}
        if method == "mcpServer/startupStatus/updated":
            self._check_fatal()                         # the reader set it; raise it here, on the request thread
        if method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            itype = item.get("type")
            if itype == "mcpToolCall" and item.get("server") == BENIGN_MCP_TOOLS[0] and item.get("tool") in BENIGN_MCP_TOOLS[1]:
                if method == "item/started":
                    logger.info("codex conversation %s: the model listed MCP resources (%s); none are served", self.id[:8], shown_name(item.get("tool")))
            elif itype in LEAKED_ITEMS:
                raise BridgeError(f"codex app-server ran a built-in tool ({log_safe(itype)} item) despite isolation; "
                                  f"the headless Codex must never run a tool itself: {json.dumps(params.get('item'))[:400]}")
        elif method == "model/rerouted":
            # Codex moved the turn to another model (one it could not serve under the routed slug); the route log
            # would then name a model that did not answer. The routed model is the one that must run.
            raise BridgeError(f"codex rerouted the turn from {log_safe(params.get('fromModel'))} to "
                              f"{log_safe(params.get('toModel'))} ({log_safe(params.get('reason'))}): the routed model is the one that must run")
        elif method == "thread/tokenUsage/updated":
            self._usage_total = (params.get("tokenUsage") or {}).get("total") or self._usage_total
        elif method == "error":
            from cortados_router.provider import safety_filter
            safety_filter.check(params.get("error"), safety_check=self.safety_check)
            logger.warning("codex conversation %s: mid-turn error %s (willRetry=%s)", self.id[:8],
                           json.dumps(params.get("error"))[:300], log_safe(params.get("willRetry")))
            # A 429 or capacity error the app-server will retry itself (65 s, then 600 s per attempt, seen live): the
            # model cools down, and a movable turn is given up here rather than held for those retries.
            self._throttled(params.get("error"), "mid-turn in")

    def _answer(self, msg: dict[str, Any], timeout: float = REPLY_WRITE_S) -> None:
        """Defensive answers to the server requests that are not tool calls (§A.10): the turn hangs otherwise."""
        method, rid = msg["method"], msg["id"]
        if method == "item/tool/requestUserInput":
            # request_user_input is the one built-in tool that cannot be switched off; an empty answer lets the turn go on.
            self._reply(rid, {"answers": {}}, timeout=timeout)
            logger.warning("codex conversation %s: the model asked the user a question; answered empty", self.id[:8])
        elif method in V2_APPROVALS:
            self._reply(rid, V2_APPROVALS[method], timeout=timeout)
            raise BridgeError(f"codex app-server asked for approval of a built-in tool ({method}) despite isolation")
        elif method in V1_APPROVALS:
            self._reply(rid, V1_APPROVALS[method], timeout=timeout)
            raise BridgeError(f"codex app-server asked for approval of a built-in tool ({method}) despite isolation")
        elif method == "item/permissions/requestApproval":
            self._reply(rid, {"permissions": {}}, timeout=timeout)
            logger.warning("codex conversation %s: permissions request declined", self.id[:8])
        elif method == "mcpServer/elicitation/request":
            self._reply(rid, {"action": "decline"}, timeout=timeout)
            logger.warning("codex conversation %s: MCP elicitation declined", self.id[:8])
        else:
            self._reply(rid, error={"code": -32601, "message": f"cortados: unsupported server request {log_safe(method)}"}, timeout=timeout)
            logger.warning("codex conversation %s: unsupported server request %s refused", self.id[:8], log_safe(method))

    def _finish(self, blocks: list[dict[str, Any]], stop: str) -> tuple[list[dict[str, Any]], str, dict[str, int]]:
        # One client request may span several model requests; tokenUsage.total is cumulative per thread, so the
        # request's usage is the delta since the previous boundary.
        # The session usage contract is the Messages shape, which the Messages wire passes through: input_tokens
        # excludes cache reads and writes, which come as cache_read_input_tokens / cache_creation_input_tokens. Codex's
        # inputTokens includes its cachedInputTokens (spike: 12309 with 3968 cached), so the cached part is taken out.
        total, mark = self._usage_total, self._usage_mark
        delta = lambda k: int(total.get(k) or 0) - int(mark.get(k) or 0)
        usage = {"input_tokens": delta("inputTokens") - delta("cachedInputTokens"), "output_tokens": delta("outputTokens"),
                 "cache_read_input_tokens": delta("cachedInputTokens"),
                 "cache_creation_input_tokens": delta("cacheWriteInputTokens"),
                 "reasoning_output_tokens": delta("reasoningOutputTokens")}
        self._usage_mark = dict(total)
        if stop == "end_turn":
            self._call_tools.clear()                    # every call of this exchange is answered and consumed
            self._call_turn.clear()
        return blocks, stop, usage

    # ------------------------------------------------------------------ lifecycle
    def close(self) -> None:
        started = time.monotonic()
        try:
            if self.proc.poll() is None:
                if self.thread_id:
                    try:
                        self._write(json.dumps({"id": "c-close", "method": "thread/unsubscribe",
                                                "params": {"threadId": self.thread_id}}) + "\n", 1)
                    except BridgeError as exc:          # a server that cannot take one line is dead; stdin close + kill follow
                        logger.debug("codex conversation %s: unsubscribe not written: %s", self.id[:8], exc)
                try:
                    self.proc.stdin.close()             # "stdin closed" ends the app-server
                except OSError:
                    pass                                # a broken pipe to a dead server: nothing left to flush
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    logger.warning("codex conversation %s: backend SIGKILL reason=close-timeout elapsed=%.3fs",
                                   self.id[:8], time.monotonic() - started)
                    self.proc.kill()
                    self.proc.wait(timeout=5)
        finally:
            for pipe in (self.proc.stdin, self.proc.stdout):
                try:
                    if pipe:
                        pipe.close()
                except OSError:
                    pass
            if self._stderr:
                self._stderr.close()
            with self._cv:
                self._closed = True
                self._cv.notify_all()
            shutil.rmtree(self.dir, ignore_errors=True)
