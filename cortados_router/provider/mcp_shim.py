"""Stdio MCP server that the headless CLI loads as `bridge`: it lists the client's tools and forwards each call.

Spawned by the CLI, one per bridge session. A `tools/call` is POSTed to the endpoint's /bridge/call, which blocks
until the client has run the tool and sent the result back. Stdlib only, no package imports: the CLI runs this
file directly.

Usage: mcp_shim.py <gateway url> <session id> <tools.json>; the session's bridge-only credential comes in
CORTADOS_PROVIDER_BRIDGE_TOKEN (minted per session by bridge.BridgeSession; never the endpoint's owner token).

The invariant: the CLI must never generate its OWN synthetic tool error (its MCP tool timeout) and continue a paid turn
unattended. A real tool result written by this shim is never a violation, even one written close to the deadline.
(a) The shim's per-call deadline (CALL_TIMEOUT_S, passed in by the provider as CORTADOS_PROVIDER_CALL_TIMEOUT_S) is
    strictly earlier than the CLI's MCP_TOOL_TIMEOUT by a documented margin (timeouts.CLI_MARGIN_S, floor 30 s); both
    come from one constant in cortados_router/provider/timeouts.py. A write that passes the pre-write check (failed
    flag + deadline, under the dispatcher lock) is a one-line pipe write that completes long before the CLI could time
    out, so it is allowed to finish; stdout writes are deliberately not made cancellable.
(b) Once a deadline passes, the shim publishes nothing new: it SIGKILLs the owning CLI under the lock every writer
    checks, then asks the provider to close the backend. A flush that returns after the deadline also fails closed.
Threat-model boundary: the margin covers pipe latency and normal scheduling between the CLI writing a request and the
shim's stdin reader timestamping it. A host stall of >= CLI_MARGIN_S that freezes this shim's reader while the CLI keeps
running is out of scope: no userspace code in a separate process can bound its own scheduling, and a host-wide stall
freezes the CLI's timer just as well (see timeouts.py).
(c) Retries change the timing of failing closed, never the rule (post-mortem 2026-12-02: a single failed loopback
    connect, a full listen backlog, killed nine paid conversations). Only a failure of connect() itself, refused or
    timed out, is retried: no byte of the request had been sent, so the provider cannot have seen it and a retry
    cannot repeat an effect. It is proven by where the error was raised (_ConnectStageConnection.connect), never
    guessed from the error's type, and never on a redirect. Any other failure may have been delivered: the shim
    aborts at once, as it does when the tries are used up, and SIGKILLs the owner if the abort is unconfirmed. The
    abort follows the same retry rule inside its own ABORT_TIMEOUT_S; the deadline thread of (b) runs independently
    of both, so a retry can never outlast the call's deadline.
(d) The reason is on disk before the kill: _log_event appends one metadata-only line (no tool name, arguments, error
    text or credential) to CORTADOS_PROVIDER_SHIM_LOG, outside the scratch dir, waiting at most LOG_WAIT_S; a full or
    hung disk never stops or meaningfully delays the kill.
Cleanup survives owner death: on stdin EOF (the killed CLI closes our stdin) main() joins the abort for a bounded time
and reports an unconfirmed abort on stderr; independently, the provider removes a conversation whose CLI exited.
"""
import collections
import heapq
import http.client
import queue
import json
import os
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

PROTOCOL = "2025-06-18"
# Client tools include long test suites and permission prompts. Three hours covers the maximum task runtime;
# finite expiry still releases abandoned calls. The provider passes max(idle TTL, tool window) explicitly.
TOOL_WAIT_S = float(os.environ.get("CORTADOS_PROVIDER_TOOL_WAIT_S") or 10800)
if not 0 < TOOL_WAIT_S < float("inf"):
    raise ValueError("CORTADOS_PROVIDER_TOOL_WAIT_S must be positive and finite")
# A shim call can arrive while the backend is still producing the assistant reply. The server deliberately starts
# TOOL_WAIT_S only once that reply is complete, so the outer transports must cover the preceding turn budget.
TURN_TIMEOUT_S = float(os.environ.get("CORTADOS_PROVIDER_TURN_TIMEOUT_S") or 1800)
if not 0 < TURN_TIMEOUT_S < float("inf"):
    raise ValueError("CORTADOS_PROVIDER_TURN_TIMEOUT_S must be positive and finite")
# Slack lets the server return its timeout diagnostic and close the backend before the shim/CLI abandon the call.
CALL_SLACK_S = float(os.environ.get("CORTADOS_PROVIDER_CALL_SLACK_S") or 120)
if not 0 < CALL_SLACK_S < float("inf"):
    raise ValueError("CORTADOS_PROVIDER_CALL_SLACK_S must be positive and finite")
CALL_TIMEOUT_S = float(os.environ.get("CORTADOS_PROVIDER_CALL_TIMEOUT_S") or (TURN_TIMEOUT_S + TOOL_WAIT_S + CALL_SLACK_S))
if not 0 < CALL_TIMEOUT_S < float("inf"):
    raise ValueError("CORTADOS_PROVIDER_CALL_TIMEOUT_S must be positive and finite")
# The provider resolves compatibility aliases and supplies all budgets explicitly to this standalone process.
ABORT_TIMEOUT_S = float(os.environ.get("CORTADOS_PROVIDER_ABORT_TIMEOUT_S") or 120)
if not 0 < ABORT_TIMEOUT_S < float("inf"):
    raise ValueError("CORTADOS_PROVIDER_ABORT_TIMEOUT_S must be positive and finite")

# Connect-stage retries (module docstring (c)). A connect to a full loopback backlog failed after about 7 s on the Air, so
# 10 s lets the OS report first; the waits cover a short stall without hiding a provider that is down: refused
# connects give up after 9 s, timed-out ones after at most 39 s, for the call and again for the abort.
CONNECT_TRIES = 3
CONNECT_BACKOFF_S = (3.0, 6.0)
CONNECT_TIMEOUT_S = 10.0
_pause = time.sleep
_clock = time.monotonic
# The kept kill log (docstring (d)); unset (the shim run by hand) the lines go to stderr.
LOG_PATH = os.environ.get("CORTADOS_PROVIDER_SHIM_LOG") or ""
LOG_WAIT_S = 1.0                # the longest a kill waits for its log line; far inside the CLI margin
LOG_MAX_BYTES = 1024 * 1024     # then the file becomes <file>.1 (one kept), so a crash loop cannot fill the disk

# Claude may issue sibling calls together. Never make a later call spend its CLI timeout queued behind an earlier
# HTTP request: every call's absolute deadline is anchored at the time the stdin reader read its line, before any parsing or queueing.
# Capacity, per shim process (one shim per bridge session; the provider admits at most 128 conversations, so at
# most 128 shims exist): 1 stdin reader + 1 main (parse/dispatch) + 1 deadline thread + MAX_IN_FLIGHT workers = 19 threads, fixed and
# independent of how many calls arrive. Across the 128-conversation cap that is at most 128 * 16 = 2048 concurrent
# /bridge/call requests, each of which the provider parks on one handler thread; abort traffic is sent from the
# deadline thread (overflow included), never from a worker or the stdin reader, so it never waits for worker capacity.
# 16 is well above the parallel tool fan-out Claude Code issues in one assistant turn.
MAX_IN_FLIGHT = 16
# Calls accepted but not yet answered (queued + running + being written). Queued calls cost one small dict, no
# thread. Above this the session is abnormal: fail closed (abort the backend) rather than grow without bound.
MAX_PENDING = 64
# Answered calls leave dead heap entries; compact once they exceed this many beyond 2x the live calls.
HEAP_SLACK = 64
_WRITE_LOCK = threading.Lock()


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


class _ConnectStageError(OSError):
    """connect() failed: no byte of the request was sent. `retryable` when it was refused or timed out."""

    def __init__(self, cause):
        super().__init__(str(cause))
        self.cause = cause
        # socket.timeout is its own class before Python 3.10
        self.retryable = isinstance(cause, (ConnectionRefusedError, TimeoutError, socket.timeout))


class _ConnectStageConnection(http.client.HTTPConnection):
    def connect(self):
        whole = self.timeout
        if isinstance(whole, (int, float)):
            self.timeout = min(whole, CONNECT_TIMEOUT_S)
        try:
            super().connect()
        except OSError as exc:
            raise _ConnectStageError(exc) from exc
        finally:
            self.timeout = whole
        if isinstance(whole, (int, float)):
            self.sock.settimeout(whole)         # the connect bound must not cut the wait for the tool's result


class _ConnectStageHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        # A redirect's follow-up request: the original was delivered, so its connect failure is not a "nothing sent".
        return self.do_open(http.client.HTTPConnection if req.unverifiable else _ConnectStageConnection, req)


def install_transport():
    """Make this process's urlopen report connect-stage failures. Without it nothing is retried (fails closed)."""
    urllib.request.install_opener(urllib.request.build_opener(_ConnectStageHandler))


def _post(req, budget, info):
    """Send `req` and return its decoded reply, retrying connect-stage failures only, all inside `budget` seconds."""
    started = _clock()
    for attempt in range(CONNECT_TRIES):
        info["attempts"] = attempt + 1
        try:
            with urllib.request.urlopen(req, timeout=budget - (_clock() - started)) as resp:
                return json.loads(resp.read())
        except urllib.error.URLError as exc:
            reason = exc.reason
            if not (isinstance(reason, _ConnectStageError) and reason.retryable) or attempt + 1 >= CONNECT_TRIES:
                raise
            wait = CONNECT_BACKOFF_S[attempt]
            if _clock() - started + wait >= budget:
                raise
            _pause(wait)
            if _clock() - started >= budget:    # the pause overslept
                raise


def _failure(exc, info, started):
    """Describe a failed request for the log: types and numbers only, never the error's text."""
    cause = exc.reason if isinstance(getattr(exc, "reason", None), BaseException) else exc
    stage = "maybe-delivered"
    if isinstance(cause, _ConnectStageError):
        stage, cause = "connect", cause.cause
    elif isinstance(exc, (urllib.error.HTTPError, KeyError, ValueError, AttributeError)):
        stage = "reply"
    info.update(stage=stage, error=type(cause).__name__, errno=getattr(cause, "errno", None),
                http_status=getattr(exc, "code", None), elapsed_s=round(_clock() - started, 3))


def _append_log(line):
    """Append one line to the kept log; an OSError is the caller's to report."""
    os.makedirs(os.path.dirname(LOG_PATH), mode=0o700, exist_ok=True)
    try:
        if os.stat(LOG_PATH).st_size >= LOG_MAX_BYTES:
            os.replace(LOG_PATH, LOG_PATH + ".1")
    except FileNotFoundError:
        pass                                    # the first line, or another shim just rotated it
    fd = os.open(LOG_PATH, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, line.encode())             # one write: lines of concurrent shims do not interleave
    finally:
        os.close(fd)


def _log_event(event, session, **fields):
    """Record why this shim is about to end its conversation. Never raises; waits at most LOG_WAIT_S."""
    try:
        line = json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event,
                           "session": str(session)[:8], "shim_pid": os.getpid(), "owner_pid": os.getppid(),
                           **fields}) + "\n"

        def write():
            try:
                if LOG_PATH:
                    _append_log(line)
                    return
                why = ""
            except Exception as exc:
                why = f" (log unwritable: {type(exc).__name__})"
            try:
                sys.stderr.write(f"cortados-bridge{why}: {line}")
                sys.stderr.flush()
            except (OSError, ValueError):
                pass                            # no stderr either: nowhere left to say it
        writer = threading.Thread(target=write, daemon=True, name="cortados-mcp-log")
        writer.start()
        writer.join(LOG_WAIT_S)
    except Exception:
        pass                                    # e.g. no thread can start under load: the kill must still happen


def _abort(gateway, session, token, info=None):
    """Ask the server to close the backend, returning only once closure is confirmed."""
    info = {} if info is None else info
    started = _clock()
    body = json.dumps({"session": session, "abort": True}).encode()
    req = urllib.request.Request(gateway.rstrip("/") + "/bridge/call", data=body, method="POST",
                                 headers={"content-type": "application/json", "x-cortados-token": token})
    try:
        closed = _post(req, ABORT_TIMEOUT_S, info).get("closed") is True
        if not closed:
            info.update(stage="reply", error="not-closed", elapsed_s=round(_clock() - started, 3))
        return closed
    except (urllib.error.URLError, OSError, ValueError, AttributeError) as exc:
        _failure(exc, info, started)
        return False


def _terminate_owner():
    """Last-resort fail closed: the CLI must die before it can synthesize an MCP error result."""
    try:
        os.kill(os.getppid(), signal.SIGKILL)
    finally:
        # Never serialize a tool result; SIGKILL delivery to the parent is asynchronous.
        os._exit(1)


def _kill_owner():
    """Fail closed on expiry: SIGKILL the owning CLI now, without exiting the shim (it still sends the abort)."""
    try:
        os.kill(os.getppid(), signal.SIGKILL)
    except OSError:
        _terminate_owner()          # could not signal the owner: exit so no write of ours can ever reach it


def _emit(line):
    """Write one JSON-RPC line; the caller holds _WRITE_LOCK."""
    sys.stdout.write(line)
    sys.stdout.flush()


def _reply(mid, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": mid}
    if error:
        error = {**error, "message": _safe_error(error.get("message"))}     # the sink of every JSON-RPC error text
    msg.update({"error": error} if error else {"result": result})
    with _WRITE_LOCK:
        _emit(json.dumps(msg) + "\n")


def _forward(gateway, session, token, params):
    tool_use_id = (params.get("_meta") or {}).get("claudecode/toolUseId")
    if not tool_use_id:
        # Without the id the result cannot be matched to the client's tool_use; never guess by order.
        return {"content": [{"type": "text", "text": "cortados bridge: the CLI sent no tool use id"}], "isError": True}
    body = json.dumps({"session": session, "tool_use_id": tool_use_id, "name": params.get("name"),
                       "arguments": params.get("arguments") or {}}).encode()
    req = urllib.request.Request(gateway.rstrip("/") + "/bridge/call", data=body, method="POST",
                                 headers={"content-type": "application/json", "x-cortados-token": token})
    info, started = {}, _clock()
    try:
        reply = _post(req, CALL_TIMEOUT_S, info)
        if not isinstance(reply, dict):
            raise ValueError("bridge reply must be a JSON object")
        return reply["result"]
    except (urllib.error.URLError, OSError, KeyError, ValueError) as exc:
        _failure(exc, info, started)
        # Before the abort: a confirmed abort closes the CLI first, and its death can end this shim before the reply.
        _log_event("call-failed-aborting", session, **info)
        abort_info = {}
        if not _abort(gateway, session, token, abort_info):
            _log_event("kill-owner", session, **info, abort=abort_info)
            _terminate_owner()
        return {"content": [{"type": "text", "text": _safe_error(f"cortados bridge: tool call failed: {exc}")}], "isError": True}


class _Dispatcher:
    """Runs tools/call requests on a fixed worker pool, with one deadline thread for all of them.

    Each call's deadline is an absolute monotonic time captured in submit(), on the stdin thread. The deadline thread
    stays armed for a call until its reply line has been written and flushed: a call counts as answered only after
    flush returns AND the deadline still had not passed when it returned. A worker whose result is ready at or after
    the deadline never writes it, and one whose flush returns after the deadline reports expiry instead of marking the
    call answered. Fail closed means, synchronously and under the dispatcher lock: SIGKILL the owning CLI (a dead
    owner cannot consume any later write, whatever a paused worker does), mark the session failed, then ask the
    server to close the backend for cleanup. Workers check the failed flag under that same lock immediately before
    writing, so after failure no call of this session writes a result.
    """

    def __init__(self, gateway, session, token, workers=None, max_pending=None, clock=time.monotonic):
        self._gateway, self._session, self._token = gateway, session, token
        self._max_pending = MAX_PENDING if max_pending is None else max_pending
        self._clock = clock
        self._cond = threading.Condition()
        self._heap = []                     # (deadline, seq); entries whose seq left _live are dead
        self.cleanup_done = threading.Event()   # set once the fail-closed abort has returned (either way)
        self.abort_confirmed = False
        self._live = {}                     # seq -> call, for calls not yet answered
        self._queue = collections.deque()
        self._seq = 0
        self._failed = False                # set once; from then on nothing is written for any call
        self._overflow = False              # set by submit()/register()/signal_overflow(); the deadline thread fails closed on it
        self._failing = False               # a fail closed was decided but _fail_closed has not yet set _failed
        self._claimed = False               # one thread runs _fail_closed (it logs, then kills)
        threading.Thread(target=self._watch, daemon=True, name="cortados-mcp-deadlines").start()
        for i in range(MAX_IN_FLIGHT if workers is None else workers):
            threading.Thread(target=self._work, daemon=True, name=f"cortados-mcp-worker-{i}").start()

    def submit(self, mid, params, received=None):
        # `received` is the monotonic time the stdin reader took the moment the line was read (see _read_stdin);
        # the deadline is anchored there, never at processing time, so parsing/dispatch delay cannot eat the margin.
        deadline = (self._clock() if received is None else received) + CALL_TIMEOUT_S
        with self._cond:
            if self._failed:
                return
            overflow = len(self._live) >= self._max_pending
            if not overflow:
                self._seq += 1
                call = {"mid": mid, "params": params, "deadline": deadline, "state": "queued", "seq": self._seq}
                self._live[self._seq] = call
                heapq.heappush(self._heap, (deadline, self._seq))
                self._queue.append(call)
            else:
                # Never fail closed (kill + network abort) on the submitting thread: hand it to the deadline thread.
                self._overflow = True
            self._cond.notify_all()

    def register(self, received):
        """Called by the stdin reader for EVERY line, before parsing: arm a provisional deadline at once.

        The entry is in _live and the heap immediately, so _watch sees it even while main() is blocked (e.g. in a stdout
        write); main() later adopts it (tools/call) or releases it (anything else). Returns a token, or None when the
        session already failed or is over MAX_PENDING (overflow is then signalled; the deadline thread fails closed)."""
        with self._cond:
            if self._failed:
                return None
            if len(self._live) >= self._max_pending:
                self._overflow = True
                self._cond.notify_all()
                return None
            self._seq += 1
            call = {"mid": None, "params": None, "deadline": received + CALL_TIMEOUT_S, "state": "inbox",
                    "seq": self._seq}
            self._live[self._seq] = call
            heapq.heappush(self._heap, (call["deadline"], self._seq))
            self._cond.notify_all()
            return self._seq

    def signal_overflow(self):
        """The reader's bounded inbox was full: fail closed via the deadline thread (no kill/network here)."""
        with self._cond:
            self._overflow = True
            self._cond.notify_all()

    def adopt(self, token, mid, params):
        """main(): the provisional entry `token` is a tools/call; queue it, keeping the deadline set at read time."""
        with self._cond:
            call = self._live.get(token) if token is not None else None
            if self._failed or call is None or call["state"] != "inbox":
                return                      # failed, overflowed or already expired: the deadline thread owns it
            call.update(mid=mid, params=params, state="queued")
            self._queue.append(call)
            self._cond.notify_all()

    def release(self, token):
        """main(): the line under `token` was answered inline (or needs no answer); disarm its provisional deadline."""
        with self._cond:
            call = self._live.get(token) if token is not None else None
            if call is not None and call["state"] == "inbox" and not self._expired_locked(call):
                self._answered_locked(call)

    def _expired_locked(self, call):
        # _failing too: nothing is published while the decided kill writes its (bounded) log line.
        return self._failed or self._failing or call["state"] == "expired" or self._clock() >= call["deadline"]

    def _answered_locked(self, call):
        del self._live[call["seq"]]
        call["state"] = "answered"
        # Dead heap entries behind one slow earliest call would otherwise pile up while _live stays under the cap.
        # Bound: the heap never holds more than 2 * live + HEAP_SLACK entries (so <= 2 * MAX_PENDING + HEAP_SLACK).
        if len(self._heap) > 2 * len(self._live) + HEAP_SLACK:
            self._heap = [(c["deadline"], seq) for seq, c in self._live.items()]
            heapq.heapify(self._heap)
        self._cond.notify_all()

    def _work(self):
        while True:
            with self._cond:
                while not self._queue and not self._failed:
                    self._cond.wait()
                if self._failed:
                    return
                call = self._queue.popleft()
                if self._expired_locked(call):
                    continue                # the deadline thread owns this call's failure
                call["state"] = "running"
            result = _forward(self._gateway, self._session, self._token, call["params"])
            line = json.dumps({"jsonrpc": "2.0", "id": call["mid"], "result": result}) + "\n"
            late = None
            with _WRITE_LOCK:
                with self._cond:            # the lock _fail_closed holds while killing the owner and setting failed
                    if self._expired_locked(call):
                        late = not self._failed
                        self._failing = self._failing or late
                        call["state"] = "expired"
                    else:
                        call["state"] = "writing"   # still armed: only a completed, in-time flush answers the call
                if late is None:
                    _emit(line)
            if late is None:
                with self._cond:
                    if self._expired_locked(call):
                        # The flush returned at or after the deadline: the CLI may already be past its budget.
                        late = not self._failed
                        self._failing = self._failing or late
                        call["state"] = "expired"
                    else:
                        self._answered_locked(call)
            if late:
                self._fail_closed()

    def _watch(self):
        while True:
            with self._cond:
                while True:
                    while self._heap and self._heap[0][1] not in self._live:
                        heapq.heappop(self._heap)
                    if self._failed:
                        return
                    if self._overflow:
                        self._failing = True
                        break
                    if self._heap and self._heap[0][0] <= self._clock():
                        self._live[heapq.heappop(self._heap)[1]]["state"] = "expired"
                        self._failing = True
                        break
                    timeout = self._heap[0][0] - self._clock() if self._heap else None
                    self._cond.wait(timeout)
            self._fail_closed()
            return

    def _fail_closed(self):
        with self._cond:
            if self._failed or self._claimed:
                return                      # the claiming thread kills: its log wait is bounded and cannot raise
            self._claimed = self._failing = True
            stage = "overflow" if self._overflow else "deadline"
            oldest = min((c["deadline"] for c in self._live.values()), default=None)
            elapsed = None if oldest is None else round(self._clock() - (oldest - CALL_TIMEOUT_S), 3)
        _log_event("kill-owner", self._session, stage=stage, elapsed_s=elapsed)     # outside the lock: the reader takes it
        with self._cond:
            # Kill first, under the lock every writer checks: no write can be decided between the kill and the flag,
            # and any write already past its check lands on a dead owner. Never write a synthetic MCP result.
            _kill_owner()
            self._failed = True
            self._cond.notify_all()
        ok = False
        try:
            ok = _abort(self._gateway, self._session, self._token)   # backend cleanup; the owner is already dead
        finally:
            self.abort_confirmed = ok
            self.cleanup_done.set()

    def finish(self, timeout):
        """On stdin EOF: wait (bounded) for a started fail-closed cleanup; report it on stderr if unconfirmed.

        A signalled overflow or a decided expiry that the deadline thread has not processed yet counts as started:
        otherwise EOF could win the race and interpreter exit would discard the daemon thread's kill and abort."""
        with self._cond:
            failed = self._failed or self._overflow or self._failing
        if not failed:
            return True
        if not self.cleanup_done.wait(timeout) or not self.abort_confirmed:
            sys.stderr.write(f"cortados-bridge: backend abort for session {self._session} unconfirmed; "
                             "the provider removes the conversation when its CLI exits\n")
            sys.stderr.flush()
            return False
        return True


_EOF = None


def _read_stdin(stream, inbox, dispatcher, clock=time.monotonic):
    """The stdin reader thread: read a line, timestamp it, arm its provisional deadline, enqueue it. Nothing else.

    No parsing, no network, no abort, and it never blocks on main(): register() takes the dispatcher lock, which is only
    ever held for bookkeeping (never across I/O), and the inbox is bounded (MAX_PENDING) and fed with put_nowait. A full
    inbox signals overflow to the deadline thread (fail closed) and drops the line. So a call is visible to the deadline
    thread from the instant it is read, whatever main() is blocked on; the delay before the timestamp is pipe latency and
    normal scheduling, which CLI_MARGIN_S covers (timeouts.py states the boundary)."""
    for line in iter(stream.readline, ""):
        received = clock()
        token = dispatcher.register(received)
        try:
            inbox.put_nowait((received, line, token))
        except queue.Full:
            dispatcher.signal_overflow()
    # EOF must reach main() so it runs finish(); blocking here is harmless: the reader has nothing left to read.
    inbox.put(_EOF)


def main(argv):
    gateway, session, tools_path = argv[1], argv[2], argv[3]
    install_transport()
    token = os.environ.get("CORTADOS_PROVIDER_BRIDGE_TOKEN", "")
    with open(tools_path) as f:
        tools = [{"name": t["name"], "description": t.get("description", ""),
                  "inputSchema": t.get("input_schema") or {"type": "object"}} for t in json.load(f)]
    dispatcher = _Dispatcher(gateway, session, token)
    # Bounded at MAX_PENDING: every queued line holds a provisional deadline in the dispatcher, which admits at most
    # MAX_PENDING live entries; more than that unread is an abnormal session and fails closed instead of growing.
    inbox = queue.Queue(maxsize=MAX_PENDING)
    threading.Thread(target=_read_stdin, args=(sys.stdin, inbox, dispatcher), daemon=True,
                     name="cortados-mcp-stdin").start()
    try:
        _serve(inbox, dispatcher, tools)
    finally:
        # stdin EOF, a broken stdout (owner gone) or malformed input: the owner may be dead (possibly killed by our own
        # fail-closed path). Do not let interpreter exit cut the daemon-thread abort short: join it for its own bound.
        dispatcher.finish(ABORT_TIMEOUT_S + 5)


def _serve(inbox, dispatcher, tools):
    while True:
        item = inbox.get()
        if item is _EOF:
            return
        _received, line, token = item
        if token is None:
            continue                                    # overflow or failure was signalled: fail closed, answer nothing
        if not line.strip():
            dispatcher.release(token)
            continue
        msg = json.loads(line)
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if mid is None:
            dispatcher.release(token)
            continue                                    # notifications need no answer
        if method == "tools/call":
            dispatcher.adopt(token, mid, params)
            continue
        # Answered inline. The provisional deadline stays armed across the write, so a stdout write that blocks past
        # it is caught by the deadline thread; release only afterwards.
        if method == "initialize":
            _reply(mid, {"protocolVersion": params.get("protocolVersion", PROTOCOL), "capabilities": {"tools": {}},
                         "serverInfo": {"name": "cortados-bridge", "version": "0"}})
        elif method == "tools/list":
            _reply(mid, {"tools": tools})
        elif method == "ping":
            _reply(mid, {})
        else:
            _reply(mid, error={"code": -32601, "message": f"method not found: {method}"})
        dispatcher.release(token)


if __name__ == "__main__":
    main(sys.argv)
