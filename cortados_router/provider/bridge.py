"""One headless Claude CLI per client conversation, with the client's tools bridged in through mcp_shim.

Owner of the rule that the headless CLI never runs a tool itself: it starts with no built-in tools, no user or
project settings, no hooks and an empty scratch directory, and its only tools are the client's, served by the shim.
One owner-approved exception (2026-11-03), outside this module: search_lane.py answers a web-search-only request
(Claude Code's WebSearch, whose server tool cannot be bridged) on a separate one-shot CLI whose only tool is WebSearch.
A turn ends either when the CLI finishes (end_turn) or when it calls a bridged tool the client has not answered yet
(tool_use); the client's next request carries the results, which unblock the waiting shim calls.
"""
from __future__ import annotations

import json
import logging
import queue
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from cortados_router import paths
from cortados_router.provider import run_procs
from cortados_router.provider.anthropic_wire import log_ids, log_safe, log_text, shown_name
from cortados_router.provider.child_env import backend_env
from cortados_router.provider.timeouts import (
    ABORT_TIMEOUT_S, CALL_SLACK_S, CALL_TIMEOUT_S, CLI_TOOL_TIMEOUT_S, IDLE_S, TOOL_WAIT_S, TURN_TIMEOUT_S,
    effective_tool_wait,
)

BRIDGE_SERVER = "bridge"
TOOL_PREFIX = f"mcp__{BRIDGE_SERVER}__"
SHIM = Path(__file__).with_name("mcp_shim.py")
# Never in the child's environment. BASE_URL and AUTH_TOKEN would send the child back into this endpoint; API_KEY
# would bill an API key instead of the CLI's subscription login. Since #106 the child's environment is an allowlist
# (child_env.py), which lists none of these nor any other ANTHROPIC_* (e.g. ANTHROPIC_CUSTOM_HEADERS carrying
# x-cortados-run-id, which the CLI would send to api.anthropic.com); the names stay as the named minimum that the
# S1 outcome loop and scarcity reuse and the tests cite.
STRIPPED_ENV = ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
# After the first unanswered tool call, the CLI's stdout may still be delivering other tool_use blocks of the same
# assistant message (the shim's HTTP call and the CLI's stdout race). Wait this long for stdout to go quiet.
SETTLE_S = 0.3
# The scratch dir's name prefix (tempfile adds a random suffix); the CLI runs in <scratch>/SCRATCH_WORK. On the default
# login (config_dir None) the CLI writes its transcript under ~/.claude/projects/<slug of that cwd>/, which
# orchestrator_usage recognises by this prefix so a routed turn is not counted again as orchestrator work.
SCRATCH_PREFIX = "cortados-bridge-"
SCRATCH_WORK = "work"
CLOSE_WAIT_S = 5                # how long close() lets the CLI exit on stdin EOF before SIGKILL
logger = logging.getLogger(__name__)

# The headless backend runs in an empty scratch dir on the provider's machine, and its CLI tells the model so: Claude
# Code adds its own "# Environment ... Primary working directory: <scratch>/work" block to the conversation even with
# --system-prompt (seen 2026-11-02 on 2.1.316), next to the client's own environment block naming the user's real
# directory. A model that trusts the backend's block aims the client's file tools at the scratch path, so the work
# lands in a directory on the client machine that nobody looks at (a child task's `c.txt`). Two defences, both keyed
# on the scratch dir's unique name: the system prompt says which block to trust, and a bridged tool call whose input
# names the scratch dir is never forwarded; the model gets SCRATCH_REFUSED as the tool's error and can retry.
SCRATCH_NOTE = ("[cortados relay] This conversation is relayed: any environment block naming the working directory "
                "{work} describes the relay's empty scratch directory on another machine, NOT the user's. Use the "
                "user's working directory and paths from the user's own environment block and messages, and never a "
                "path under {work}. Your tools are the user's tools: every call runs on the user's machine, in the "
                "user's working directory, with the user's permissions. Any sandbox, read-only filesystem, network "
                "limit or approval policy you may be told about belongs to the relay backend, which runs no tool "
                "itself, and does not apply to your tools: never decline a task because of it; call the tool and go by "
                "its result.")
SCRATCH_REFUSED = ("cortados: not run. This call names {name}, the relay backend's scratch directory, which is not the "
                   "user's working directory (that environment block describes the relay, not the user's machine). "
                   "Use the working directory from the user's own environment block and retry with that path.")


# The Claude CLI's (2.1.3xx) stream-json event when the model ended its answer with stop_reason "refusal" and the CLI did
# not retry it on a fallback model; the CLI's own detector also reads an assistant frame with stop_reason "refusal",
# which run_turn checks as well. This bridge passes no --fallback-model, so a refusal always reaches it.
REFUSAL_EVENT = "model_refusal_no_fallback"

# What the CLI names the API errors that no retry can help, the ONE classification both error paths read. A used-up quota
# (QUOTA_ERRORS, an assistant frame's `error`) is raised with the message quota_move.exhausted matches, so the server's
# quota fallback can move the turn to another subscription. Every limit (LIMIT_ERRORS, or the result's HTTP status) and
# the API's own policy blocks (`api_error`) are a BridgeError, never a TurnError, so the cache-marker retry
# (Registry.run_unmarked) never repeats one. Seen on 2.1.336 with a local stub.
QUOTA_ERRORS = ("rate_limit", "rate_limit_error", "usage_limit")
LIMIT_ERRORS = QUOTA_ERRORS + ("billing_error",)
LIMIT_STATUSES = (402, 429)
POLICY_ERRORS = ("safety_monitor_blocked", "dlp_request_denied")

# Accounts (config_dir; None = the default login) whose last turn with a provider-owned cache marker
# (anthropic_wire.classifier_prompt) failed and then worked without it, and until when no marker is sent on them. The
# CLI's own markers leave no spare one (the API allows four), so a CLI update can cause this. 15 minutes: a lasting
# refusal then costs one extra rejected call per account each time, a passing error at most 15 minutes of cache savings.
MARKER_PAUSE_S = 15 * 60
_marker_refused: dict[str | None, float] = {}


def marker_allowed(config_dir: str | None) -> bool:
    return time.monotonic() >= _marker_refused.get(config_dir, 0.0)


def pause_marker(config_dir: str | None) -> None:
    _marker_refused[config_dir] = time.monotonic() + MARKER_PAUSE_S
    logger.warning("cortados bridge: a side query failed with its cache marker and worked without it; none is sent on "
                   "Claude account %s for %d minutes", log_safe(Path(config_dir).name if config_dir else "default"),
                   MARKER_PAUSE_S // 60)


def exit_text(code: Any) -> str:
    """A backend's returncode for a log line: which signal ended it, when one did."""
    if code is None:
        return "running"
    if not isinstance(code, int):
        return "unknown"
    if code >= 0:
        return f"code {code}"
    try:
        return f"signal {-code} ({signal.Signals(-code).name})"
    except ValueError:
        return f"signal {-code}"


def names_scratch(args: Any, scratch: Path) -> bool:
    """Whether a tool call's input names the backend's scratch dir. Its basename (cortados-bridge-<random>) is unique,
    so it matches every spelling of the path (/var vs /private/var, relative forms) and nothing else."""
    try:
        return scratch.name in json.dumps(args, default=str)
    except (ValueError, RecursionError):        # a circular or absurdly deep input: treat as naming it (fail closed)
        return True


def claude_env(config_dir: str | None, extra: dict[str, str] | None = None) -> dict[str, str]:
    """The env a headless Claude CLI runs with: the allowlist of child_env.backend_env("claude") (no ANTHROPIC_*, no
    provider token, no other secret of this process), on the routed account's login when one is named, plus `extra`
    (variables the caller sets on purpose, e.g. MCP_TOOL_TIMEOUT). One builder for every Claude spawn site (the bridge,
    the search lane), so the login a session runs on can be stated (server reveal, floor) without starting one."""
    env = backend_env("claude")
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir       # run this turn on the routed account's login, not the default
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)    # an inherited ambient token would override the account's stored login: drop it so config_dir wins
    env.update(extra or {})
    return env


def _result_text(content: Any) -> str:
    """The text of a tool_result's content: a string or a list of content blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(c.get("text", "") for c in content if isinstance(c, dict) and isinstance(c.get("text"), str))
    return ""


class BridgeError(RuntimeError):
    """The CLI died, timed out or reported an error; the server answers 502 (or 409 for a lost session)."""


class BackendUnavailable(BridgeError):
    """An outage: the started backend did not answer (`cause` "timeout"), died ("exited") or answered a request with its
    own internal error ("internal_error"). Raised by a session's constructor it means no turn began, and the server may
    open the conversation once on another lane (#198). Never a login, isolation, version, model or tool refusal, and never
    a process this host could not launch (no such binary, too many open files: every lane here would meet it): those stay
    a plain BridgeError, so the type alone tells them apart. Raised today by codex_bridge only."""

    def __init__(self, cause: str, message: str):
        super().__init__(message)
        self.cause = cause


class TurnError(BridgeError):
    """The backend answered a turn with an error, or exited during it. Never a refusal, a rate limit or a used-up quota."""


class ToolWaitExpired(BridgeError):
    """The client did not return a tool result inside its post-reply window."""


class ThrottledTurn(BridgeError):
    """A tool-less one-shot the backend's vendor rate-limited (`kind` "rate_limit"), had no capacity for ("capacity") or
    left without any event for too long ("stall"), given up on by the bridge instead of waiting out the CLI's own
    retries. Never a refusal, a used-up quota or a TurnError: the server's quota fallback (quota_move) serves the turn
    once on another route that qualifies, with the refused `model` kept out. Raised today by codex_bridge only."""

    def __init__(self, kind: str, model: str, message: str):
        super().__init__(message)
        self.kind, self.model = kind, model


def write_line(proc: subprocess.Popen, line: str, timeout: float, who: str, *, conversation_id: str) -> None:
    """Write one line to a child's stdin under a deadline. A child that stops reading stdin would block the write
    forever once the pipe buffer fills, so the write runs on its own thread and the child is killed if it misses the
    deadline. The one owner of that rule for both bridges (the Claude CLI and the Codex app-server)."""
    started = time.monotonic()
    failed: list[BaseException] = []

    def write():
        try:
            proc.stdin.write(line)
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            failed.append(exc)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    writer.join(max(timeout, 0))
    if writer.is_alive():
        logger.warning("conversation %s: backend SIGKILL reason=input-write-timeout elapsed=%.3fs",
                       conversation_id[:8], time.monotonic() - started)
        proc.kill()
        raise BridgeError(f"{who} did not read its input within {timeout:.0f}s; killed")
    if failed:
        raise BridgeError(f"{who} is gone: {failed[0]}")


class BridgeSession:
    def __init__(self, *, system: str, tools: list[dict[str, Any]], gateway_url: str,
                 claude_bin: str | list[str] = "claude", model: str | None = None, scratch_root: str | None = None,
                 config_dir: str | None = None, popen: Callable[..., subprocess.Popen] = subprocess.Popen):
        self.config_dir = config_dir            # CLAUDE_CONFIG_DIR of the routed account; None = the default login
        self.id = uuid.uuid4().hex
        # The shim's credential (#106 review): random, minted per session, good for POST /bridge/call on THIS session
        # only (server.Registry.bridge_session) and revoked when the session leaves the registry or closes. The
        # owner token never reaches the CLI, its mcp.json or the shim. Never logged.
        self.bridge_token: str | None = secrets.token_urlsafe(32)
        self.lock = threading.Lock()                    # one client request at a time per conversation
        self.last_used = time.time()
        self.emitted: set[str] = set()                  # tool_use ids handed to the client
        self.history: list[str] = []                    # reply_fingerprint of each reply, in order
        self._results: dict[str, dict[str, Any]] = {}
        self.tool_names: set[str] = {t["name"] for t in tools}   # the only tools the shim serves (and the CLI has)
        self._skipped: set[str] = set()                 # ids of skipped non-bridged tool_uses, awaiting the CLI's error
        self._waiting: set[str] = set()                 # tool_use ids a shim call is blocked on
        # Armed only after the complete tool_use reply is ready. A shim call commonly arrives while the CLI is still
        # producing that reply, and must not silently consume part of the client's tool-result window.
        self._tool_result_deadline: float | None = None
        self._tool_result_expired = False
        self._cv = threading.Condition()
        self._closed = False
        self._events: queue.Queue = queue.Queue()
        # Provider-side cleanup when the CLI (and so its shim) exits on its own, e.g. killed by the shim on expiry:
        # independent of the shim's abort, which may never be sent if the shim dies with its owner.
        self._exited = False
        self._closing = False
        self._exit_logged = False
        self._exit_handler: Callable[[Any], None] | None = None
        self.dir = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=scratch_root))
        self._stderr = None
        prefix = [claude_bin] if isinstance(claude_bin, str) else list(claude_bin)   # a list lets tests run a fake CLI
        try:
            (self.dir / SCRATCH_WORK).mkdir()
            # A tool-less session is one call on its own CLI, so it can only reuse a cache another CLI wrote: its system
            # prompt must not name this CLI's random directory (docs/SIDE-QUERY-CACHE.md). With tools it must: the model
            # can aim a call at that path.
            named = self.dir if tools else self.dir.with_name(SCRATCH_PREFIX + "<random>")
            # The marker of anthropic_wire.classifier_prompt lasts 5 minutes and the API refuses a longer one after it.
            # The CLI's own last 5 minutes by default; this keeps them so if that default changes.
            settings = {"disableAllHooks": True, **({} if tools else {"promptCacheTtl": "5m"})}
            args = prefix + ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                    "--tools", "", "--setting-sources", "", "--settings", json.dumps(settings),
                    "--system-prompt", (system or "You are a helpful assistant.") + "\n\n"
                    + SCRATCH_NOTE.format(work=named / SCRATCH_WORK)]
            if tools:
                (self.dir / "tools.json").write_text(json.dumps(tools))
                (self.dir / "mcp.json").write_text(json.dumps({"mcpServers": {BRIDGE_SERVER: {
                    "command": sys.executable,
                    "args": ["-I", str(SHIM), gateway_url, self.id, str(self.dir / "tools.json")],
                    "env": {"CORTADOS_PROVIDER_BRIDGE_TOKEN": self.bridge_token,
                            "CORTADOS_PROVIDER_TOOL_WAIT_S": str(effective_tool_wait(IDLE_S, TOOL_WAIT_S)),
                            "CORTADOS_PROVIDER_TURN_TIMEOUT_S": str(TURN_TIMEOUT_S),
                            "CORTADOS_PROVIDER_CALL_SLACK_S": str(CALL_SLACK_S),
                            "CORTADOS_PROVIDER_ABORT_TIMEOUT_S": str(ABORT_TIMEOUT_S),
                            # Outside the scratch dir, which close() deletes: why the shim killed its CLI must outlive it.
                            "CORTADOS_PROVIDER_SHIM_LOG": str(paths.state_dir() / "logs" / "mcp-shim.log"),
                            # The shim's deadline, verbatim from timeouts.py (the same constant MCP_TOOL_TIMEOUT
                            # below is derived from), so the two can never drift apart.
                            "CORTADOS_PROVIDER_CALL_TIMEOUT_S": repr(CALL_TIMEOUT_S)}}}}))
                args += ["--strict-mcp-config", "--mcp-config", str(self.dir / "mcp.json"),
                         "--allowedTools", ",".join(TOOL_PREFIX + t["name"] for t in tools)]
            else:
                args += ["--strict-mcp-config"]
            if model:
                args += ["--model", model]
            env = claude_env(config_dir, {"MCP_TOOL_TIMEOUT": str(int(CLI_TOOL_TIMEOUT_S * 1000))})  # call + abort + startup slack
            self._stderr = open(self.dir / "stderr.log", "w")
            self.proc = popen(args, cwd=self.dir / SCRATCH_WORK, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=self._stderr, text=True, bufsize=1)
        except OSError as exc:
            # No process exists yet, so close() cannot run: release the stderr handle and the scratch dir by hand and
            # report the start failure (binary gone or not executable, fork refused) as the BridgeError server.py
            # answers with 502, instead of an OSError that would drop the client's connection without a response.
            if self._stderr:
                self._stderr.close()
            shutil.rmtree(self.dir, ignore_errors=True)
            raise BridgeError(f"cannot start {prefix[0]!r} as the headless Claude CLI: {exc}") from exc
        run_procs.track(self.proc, "claude")            # ended with its run, published or not (docs/RUN-ENDED.md)
        threading.Thread(target=self._read_stdout, daemon=True, name=f"cortados-bridge-{self.id[:8]}").start()

    # ------------------------------------------------------------------ CLI side
    def _read_stdout(self) -> None:
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    self._events.put(("cli", json.loads(line)))
                except ValueError:
                    logger.warning("cortados bridge %s: non-JSON stdout line: %s", self.id[:8], log_safe(line, 200))
        except ValueError:
            pass                                        # close() shut stdout under us: the session is ending anyway
        self._events.put(("exit", self.proc.wait()))
        with self._cv:
            self._exited = True
            handler = None if self._closing else self._exit_handler
        if handler:
            try:
                handler(self)
            except Exception:
                logger.exception("cortados bridge %s: exit cleanup failed", self.id[:8])

    def set_exit_handler(self, handler: Callable[[Any], None]) -> None:
        """Run `handler(self)` once when the CLI exits on its own (not via close()); at once if it already has."""
        with self._cv:
            self._exit_handler = handler
            run_now = self._exited and not self._closing
        if run_now:
            handler(self)

    def send_user(self, content: list[dict[str, Any]], timeout: float) -> None:
        """Write one user message, under write_line's deadline rule."""
        self.last_used = time.time()
        write_line(self.proc, json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n",
                   timeout, "the headless CLI", conversation_id=self.id)

    # ------------------------------------------------------------------ shim side
    def wait_result(self, tool_use_id: str, timeout: float) -> dict[str, Any]:
        """Block until the client answers, using the absolute deadline armed when its reply was complete."""
        with self._cv:
            if tool_use_id not in self._results:
                self._waiting.add(tool_use_id)
                self._events.put(("call", tool_use_id))
                while tool_use_id not in self._results and not self._closed:
                    deadline = self._tool_result_deadline
                    if deadline is None:                 # reply incomplete: none of the client window has elapsed
                        self._cv.wait()
                        continue
                    remaining = deadline - time.time()
                    if remaining <= 0 or not self._cv.wait(timeout=remaining):
                        if tool_use_id not in self._results:
                            self._waiting.discard(tool_use_id)
                            # This transition shares _cv with deliver(): exactly one of expiry or delivery wins.
                            self._tool_result_expired = True
                            raise ToolWaitExpired(f"no result for {log_safe(tool_use_id)} before the tool-result deadline")
                if self._closed and tool_use_id not in self._results:
                    raise BridgeError("the session was closed")
            self._waiting.discard(tool_use_id)
            return self._results.pop(tool_use_id)

    def arm_tool_result_deadline(self, deadline: float) -> None:
        """Start the client window for the tool calls belonging to the reply that just completed."""
        with self._cv:
            self._tool_result_deadline = deadline
            self._cv.notify_all()

    def deliver(self, results: dict[str, dict[str, Any]], timeout: float | None = None) -> None:
        """Hand the client's results to the shim's waiting calls. In-process, so `timeout` (the request's remaining
        budget, part of the session contract the Codex bridge needs for its pipe writes) has nothing to bound here."""
        unknown = [i for i in results if i not in self.emitted]
        if unknown:
            raise BridgeError(f"tool results for ids this session never issued: {log_ids(unknown)}")
        self.last_used = time.time()
        with self._cv:
            if getattr(self, "_tool_result_expired", False) or self._closed:
                raise BridgeError("the session was closed")
            self._results.update(results)
            # A later shim call belongs to the next reply and waits for that reply's own deadline.
            self._tool_result_deadline = None
            self._cv.notify_all()

    def expire_transport(self) -> None:
        """Make transport abort terminal before the potentially slow process teardown begins."""
        with self._cv:
            self._closed = True
            self._cv.notify_all()

    # ------------------------------------------------------------------ one turn
    def run_turn(self, timeout: float) -> tuple[list[dict[str, Any]], str, dict[str, int]]:
        """Read the CLI until it finishes or blocks on a bridged tool. Returns (blocks, stop_reason, usage). The stop is
        "refusal" when the CLI reports that the model refused (REFUSAL_EVENT, or an assistant frame whose stop_reason is
        "refusal"), so the server can apply its refusal fallback; otherwise "end_turn" or "tool_use"."""
        blocks: list[dict[str, Any]] = []
        refused = False
        quota_refused = False                            # QUOTA_ERRORS: the server's quota fallback may move the turn
        limited = False                                  # LIMIT_ERRORS / LIMIT_STATUSES / POLICY_ERRORS: no retry helps
        usage: dict[str, int] = {}
        pending: set[str] = set()                        # tool_use ids of this turn, not yet answered
        blocked_on: str | None = None
        deadline = time.time() + timeout
        settle_until = None
        while True:
            wait = (settle_until if settle_until else deadline) - time.time()
            try:
                kind, item = self._events.get(timeout=max(wait, 0))
            except queue.Empty:
                if settle_until:
                    return blocks, "tool_use", usage
                raise BridgeError(f"the headless CLI produced nothing for {timeout:.0f}s")
            if kind == "exit":
                raise (BridgeError if refused or limited else TurnError)(
                    f"the headless CLI exited with code {item}; see {self.dir / 'stderr.log'}")
            if kind == "call":
                if item in pending:
                    blocked_on = item
                    settle_until = time.time() + SETTLE_S
                elif item in self.emitted:
                    raise BridgeError(f"the client answered an earlier turn without a result for {log_safe(item)}")
                else:
                    # The call came before its tool_use reached stdout; it is put back once the block arrives.
                    blocked_on = item
                continue
            ev = item
            if ev.get("type") == "system" and ev.get("subtype") == REFUSAL_EVENT:
                refused = True
            if ev.get("type") == "assistant":
                quota_refused = quota_refused or ev.get("error") in QUOTA_ERRORS
                msg = ev.get("message") or {}
                usage = msg.get("usage") or usage
                limited = limited or ev.get("error") in LIMIT_ERRORS
                if msg.get("stop_reason") == "refusal":
                    refused = True
                for b in msg.get("content") or []:
                    if b.get("type") == "text" and b.get("text"):
                        blocks.append({"type": "text", "text": b["text"]})
                    elif b.get("type") == "tool_use":
                        name = b.get("name", "")
                        if not (name.startswith(TOOL_PREFIX) and name[len(TOOL_PREFIX):] in self.tool_names):
                            # A model can garble a tool name, in the server part (seen live: mcp__bashbridge__Bash) or
                            # in the tool part (mcp__bridge__Bsh). Nothing can run it: the CLI has no built-in tools
                            # (--tools "") and no MCP server but the bridge (--strict-mcp-config), whose shim serves
                            # exactly self.tool_names, so the CLI answers the call itself with a tool error and the
                            # model goes on. So skip the block (not forwarded, never pending or emitted) instead of
                            # killing the conversation: forwarding it would let the client answer a call the CLI has
                            # already answered. This tolerance relies on both flags: revisit it if either changes; the
                            # tool_result check on "user" events below enforces it at runtime.
                            logger.warning("cortados bridge %s: skipped a tool_use of non-bridged tool %s",
                                           self.id[:8], shown_name(name))
                            if b.get("id"):
                                self._skipped.add(b["id"])
                            continue
                        if names_scratch(b.get("input"), self.dir):
                            # Never forwarded (SCRATCH_NOTE): the shim's call gets the refusal as its result, at once
                            # or when it arrives, and the CLI goes on with the turn.
                            logger.warning("cortados bridge %s: tool_use %s of %s names the backend's scratch dir; "
                                           "answered with an error, not forwarded", self.id[:8], log_safe(b.get("id")),
                                           shown_name(name))
                            with self._cv:
                                self._results[b["id"]] = {"content": [{"type": "text", "text": SCRATCH_REFUSED.format(
                                    name=self.dir.name)}], "isError": True}
                                self._cv.notify_all()
                            continue
                        blocks.append({"type": "tool_use", "id": b["id"], "name": name[len(TOOL_PREFIX):],
                                       "input": b.get("input") or {}})
                        pending.add(b["id"])
                        self.emitted.add(b["id"])
                if blocked_on in pending and not settle_until:
                    settle_until = time.time() + SETTLE_S
                elif settle_until:
                    settle_until = time.time() + SETTLE_S
            elif ev.get("type") == "user":
                # The runtime safety net for the rule that the headless CLI never runs a tool itself. A skipped
                # tool_use must come back from the CLI as its own tool error ("No such tool available"); a non-error
                # result means something executed it locally (a built-in tool or a stray MCP server got through),
                # which must not happen, so fail the conversation instead of letting the model build on it.
                for b in (ev.get("message") or {}).get("content") or []:
                    if not isinstance(b, dict) or b.get("type") != "tool_result" or b.get("tool_use_id") not in self._skipped:
                        continue
                    self._skipped.discard(b["tool_use_id"])
                    if not (b.get("is_error") or "No such tool available" in _result_text(b.get("content"))):
                        raise BridgeError(f"the headless CLI ran a non-bridged tool itself (tool_use {log_safe(b['tool_use_id'])}); "
                                          "it must have no tools but the bridge's")
            elif ev.get("type") == "result":
                if refused:
                    # A refusal is the model's answer, not a backend failure, even when the CLI marks the result an
                    # error: the conversation stays usable and the server decides what the client sees.
                    return blocks, "refusal", usage or ev.get("usage") or {}
                if quota_refused:                       # a BridgeError, never a TurnError: quota_move.exhausted reads it
                    raise BridgeError("the headless CLI reported an error: usage_limit_reached")
                if ev.get("is_error"):
                    limited = (limited or ev.get("api_error_status") in LIMIT_STATUSES
                               or ev.get("api_error") in POLICY_ERRORS)
                    raise (BridgeError if limited else TurnError)(
                        f"the headless CLI reported an error: {log_text(ev.get('result') or ev.get('subtype'))}")
                return blocks, "end_turn", usage or ev.get("usage") or {}

    # ------------------------------------------------------------------ lifecycle
    def close(self) -> None:
        self.bridge_token = None                        # revoked: the shim's calls are refused from here on
        with self._cv:
            self._closing = True                        # an exit we caused is not an unexpected exit
        killed = ""
        try:
            if self.proc.poll() is None:
                self.proc.stdin.close()
                try:
                    self.proc.wait(timeout=CLOSE_WAIT_S)
                except subprocess.TimeoutExpired:
                    logger.warning("cortados bridge %s: the CLI did not exit %ss after its stdin closed; "
                                   "close() sent SIGKILL", self.id[:8], CLOSE_WAIT_S)
                    killed = ", killed by close()"
                    self.proc.kill()
                    self.proc.wait(timeout=5)
        finally:
            with self._cv:
                first, self._exit_logged = not self._exit_logged, True
            if first:                                   # close() can run twice (an abort, then the failed turn)
                logger.info("cortados bridge %s: backend closed (exit=%s%s)", self.id[:8],
                            exit_text(self.proc.poll()), killed)
            for pipe in (self.proc.stdin, self.proc.stdout):
                try:
                    if pipe:
                        pipe.close()
                except OSError:
                    pass                                # a broken pipe to a dead CLI: nothing left to flush
            if self._stderr:
                self._stderr.close()
            with self._cv:
                self._closed = True
                self._cv.notify_all()
            shutil.rmtree(self.dir, ignore_errors=True)
