"""The connector broker daemon (#76 stage 2c, docs/CONNECTOR-BROKER.md 3, 4.2, 4.3, 5, 6, 6.4).

    Daemon(...).start()   config + manifest validated (nothing written on a refusal) -> AuditLog.start (6.2 replay)
                          -> mint.sock / owner.sock -> the relay listener and, when enabled, the tailnet listener.
    Broker                the transport-free core: `handle_http(listener, method, path, headers, body, peer_ip)` and
                          the socket handlers (`mint_handlers`, `owner_handlers`).

Every request on either listener, in order (6.4): Host is the listener's own literal (421), no Origin (403), the
tailnet listener drops `x-cortados-task`, `X-Forwarded-For`, `Forwarded`, `X-Real-IP` before anything reads them, only
`/mcp/<server>` and `/health` exist (404 `http_route_refused`), the bearer token (401), its listener kind and tailnet
peer (403), the relay stamp (403), the token's scope (404), then the MCP session, policy (policy.py) and the adapter.
The task identity is always the token's mint record, never a header.

Fail closed: an invalid config or manifest refuses to start; an audit write failure refuses the request it was for,
and the daemon closes every listener and exits (`exit_fn`; launchd restarts it and the next start re-verifies, 6.1).
Nothing here is wired into the router (tests/test_broker_contract.py): stage 3 installs, stage 4 adds the runner.
"""
import errno
import http.server
import ipaddress
import json
import os
import re
import secrets
import socket
import threading
import time
from collections import Counter, namedtuple

from cortados_router.broker import audit, manifest as broker_manifest, policy as broker_policy, rules as broker_rules
from cortados_router.broker import refusals as broker_refusals, sockets, tokens as broker_tokens
from cortados_router.broker.adapters import AdapterError, UpstreamPool
from cortados_router.broker.ended import Ended, oldest_id

MAX_BODY = 1024 * 1024              # 6: 413 over it
RESULT_MAX = 256 * 1024             # 6: results over it are truncated and marked
ASK_HOLD_S = 60                     # 5.2
CALLS_PER_TASK = 8                  # 6: the 9th waits up to 10 s, then busy
BUSY_WAIT_S = 10
SWEEP_S = 30
MAX_SESSIONS = 32                   # per token: 4 per concurrent call; past it the oldest session ends (404, re-initialize)
MAX_SUMMARIES = 256                 # ended tasks whose counts stay for the runner's `summary`, read right after its revoke
PROTOCOLS = ("2025-06-18", "2025-03-26")
_STRIP = ("x-cortados-task", "x-forwarded-for", "forwarded", "x-real-ip")
_ROUTE = re.compile(r"/mcp/([A-Za-z0-9][A-Za-z0-9_.-]{0,127})\Z")
_SESSION = re.compile(r"[0-9a-f]{32}\Z")
_LENGTH = re.compile(r"[0-9]{1,18}\Z")
_JSON = [("Content-Type", "application/json"), ("Cache-Control", "no-store")]

Config = namedtuple("Config", "relay_port tailnet_enabled tailnet_bind tailnet_port rules band_floor")


class BrokerError(Exception):
    """A fixed reason (docs/CONNECTOR-BROKER.md 12)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _port(value):
    return type(value) is int and 0 < value < 65536


def load_config(value) -> Config:
    """The broker config (`listeners`, `rules`, `outward_band_floor`), closed; any other value refuses to start."""
    if type(value) is not dict:
        raise BrokerError("config_invalid:config")
    for key in sorted(value):
        if key not in ("listeners", "rules", "outward_band_floor"):
            raise BrokerError("config_invalid:" + audit.clean_name(key))
    listeners = value.get("listeners")
    if type(listeners) is not dict or set(listeners) - {"relay", "tailnet"} or "relay" not in listeners:
        raise BrokerError("config_invalid:listeners")
    relay = listeners["relay"]
    if type(relay) is not dict or set(relay) != {"port"} or not _port(relay["port"]):
        raise BrokerError("config_invalid:listeners")
    tail = listeners.get("tailnet", {"enabled": False})
    if type(tail) is not dict or set(tail) - {"enabled", "bind", "port"} or type(tail.get("enabled", False)) is not bool:
        raise BrokerError("config_invalid:listeners")
    enabled = tail.get("enabled", False)
    bind = port = None
    if enabled:
        bind = sockets.tailnet_ip(tail.get("bind"))     # a literal inside the tailnet ranges; nothing is resolved
        if bind is None:
            raise BrokerError("tailnet_bind_invalid")
        port = tail.get("port", relay["port"])
        if not _port(port):
            raise BrokerError("config_invalid:listeners")
    try:
        rules = broker_rules.validate_config(value.get("rules"))
    except broker_rules.RuleError as exc:
        raise BrokerError(exc.reason) from None
    floor = value.get("outward_band_floor")
    if floor is not None and (type(floor) is not str or floor not in broker_policy.BANDS):
        raise BrokerError("config_invalid:outward_band_floor")
    return Config(relay["port"], enabled, bind, port, rules, floor)


def _host_literal(address, port):
    return ("[%s]:%d" if ":" in address else "%s:%d") % (address, port)


Config.relay_host = property(lambda c: _host_literal("127.0.0.1", c.relay_port))
Config.tailnet_host = property(lambda c: _host_literal(c.tailnet_bind, c.tailnet_port) if c.tailnet_enabled else None)


def _reply(status, obj=None, extra=()):
    body = b"" if obj is None else json.dumps(obj, sort_keys=True, allow_nan=False).encode("utf-8")
    return status, list(_JSON) + list(extra), body


def _refusal(status, reason):
    return _reply(status, {"ok": False, "reason": reason})


def _rpc(msg_id, result=None, error=None):
    out = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        out["error"] = {"code": error[0], "message": error[1]}
    else:
        out["result"] = result
    return out


def _tool_text(text, is_error, structured=None):
    out = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if structured is not None:
        out["structuredContent"] = structured
    return out


class _Fatal(Exception):
    """The audit log failed: answer 503 with its reason, after the broker closed."""


class Broker:
    def __init__(self, *, log, manifest, config, clock, adapter_factory, runner_uid, admin_uid, broker_uid, state_dir,
                 band_source=None, signed_in=None, ask_hold_s=ASK_HOLD_S, on_close=None, max_upstreams=16,
                 calls_per_task=CALLS_PER_TASK, busy_wait_s=BUSY_WAIT_S):
        if not isinstance(config, Config):
            raise BrokerError("config_invalid:config")
        try:
            self.manifest = broker_manifest.validate_manifest(manifest)
        except broker_manifest.ManifestError as exc:
            raise BrokerError(str(exc)) from None
        self.log, self.clock, self.config = log, clock, config
        self._entries = {s["name"]: s for s in self.manifest["servers"]}
        self.runner = {"role": "runner", "uid": runner_uid}
        self.admin = {"role": "owner", "uid": admin_uid}
        self.ended = Ended()            # one record for tokens, policy and upstreams (4.2)
        try:
            self.rules = broker_rules.Rules(log, clock, self.manifest, config.rules)
            self.policy = broker_policy.Policy(self.manifest, log, clock, rules=self.rules,
                                               band_floor=config.band_floor, band_source=band_source,
                                               state_dir=state_dir, ended=self.ended)
        except (broker_rules.RuleError, broker_policy.PolicyError) as exc:
            raise BrokerError(exc.reason) from None
        self.tokens = broker_tokens.Tokens(log, clock, servers=self._entries, tailnet_enabled=config.tailnet_enabled,
                                           broker_principal={"role": "broker", "uid": broker_uid},
                                           on_revoke=self._task_ended, ended=self.ended)
        self.pool = UpstreamPool(max_upstreams, ended=self.ended)
        self._adapter_factory = adapter_factory
        self._signed_in = signed_in
        self._hold = ask_hold_s
        self._calls_per_task, self._busy_wait = calls_per_task, busy_wait_s
        self._state_dir = state_dir
        self._mu = threading.RLock()
        self._sessions = {}             # session id -> (token_id, task_id, server)
        self._slots = {}                # task id -> BoundedSemaphore
        self._counts = {}               # task id -> Counter of decisions (summary)
        self.refusals = broker_refusals.Refusals(log, clock)
        self.closed = None
        self._on_close = on_close
        self._rpc_id = 0
        self._hosts = {"relay": config.relay_host, "tailnet": config.tailnet_host}    # 6.4: the bind literal + port

    def bound(self, listener, address):
        """The listener's actual (address, port): its Host literal is that, never a name."""
        if listener in self._hosts and self._hosts[listener] is not None:
            self._hosts[listener] = _host_literal(address[0], address[1])

    # -- failure
    def _fail(self, exc):
        """An AuditError reached the broker. A failed log closes everything; anything else is this request's."""
        if self.log.failed is not None:
            self.close(self.log.failed)
            raise _Fatal(self.log.failed) from None
        return exc.reason

    def close(self, reason="broker_stop"):
        with self._mu:
            if self.closed is not None:
                return
            self.closed = reason
        if self._on_close is not None:
            try:
                self._on_close(reason)
            except Exception:   # noqa: BLE001 - closing must not be stopped by a callback
                pass

    def _task_ended(self, task_id, reason):
        """A task's token ended: upstreams fenced, then closed; asks and grants expire; sessions go (5.2, 7).

        The runner's revoke is answered ok only when the pool confirms the end; otherwise the runner retries it."""
        self.pool.fence(task_id)
        self.policy.end_task(task_id, reason)
        self._forget_ended()
        try:
            self.pool.revoke(task_id)
        except AdapterError:
            if reason != "expiry":      # an expiry has nobody to tell; a stuck upstream keeps only its slot
                raise broker_tokens.TokenError("upstream_cleanup_failed") from None

    def _forget_ended(self):
        """Per-task state of ended tasks goes, also what a call still in flight left after the end (the sweep)."""
        with self._mu:
            tasks = set(self._slots) | set(self._counts) | {v[1] for v in self._sessions.values()}
        ended = {t for t in tasks if self.tokens.ended(t)}      # for good: an ended task is never minted again (4.2)
        with self._mu:
            self._sessions = {s: v for s, v in self._sessions.items() if v[1] not in ended}
            self._slots = {t: v for t, v in self._slots.items() if t not in ended}
            for task_id in [t for t in self._counts if t in ended][:-MAX_SUMMARIES]:
                del self._counts[task_id]

    def sweep(self):
        if self.closed is None:
            try:
                self.tokens.expire_due()
                self.policy.sweep()
                self.refusals.sweep()
                self._forget_ended()
                if self.log.clock_trusted():        # a wrong jump forward must not make new tasks look old
                    self.ended.forget_before(oldest_id(self.clock.wall() - broker_tokens.KEEP_S))
            except audit.AuditError as exc:
                try:
                    self._fail(exc)
                except _Fatal:
                    pass

    # -- audited refusals at a listener (6.4): refusals.py keeps the budgets and counts what it does not record
    @property
    def unaudited_refusals(self):
        return self.refusals.unaudited

    def _refuse(self, listener, peer, status, reason, token=None, server=None, guess=False, extra=()):
        """`token`: anything with the token_id and task_id the refusal belongs to (a Token or a TokenError)."""
        try:
            self.refusals.record(listener, _peer(peer), reason, guess=guess, server=server,
                                 token_id=getattr(token, "token_id", None), task_id=getattr(token, "task_id", None))
        except audit.AuditError as exc:
            self._fail(exc)
        return _reply(status, {"ok": False, "reason": reason}, extra)

    # -- HTTP (both listeners)
    def handle_http(self, listener, method, path, headers, body, peer_ip):
        """`body` None: the listener did not read it (over the limit, or framed in a way it does not accept)."""
        try:
            out = self._http(listener, method, path, headers, body, peer_ip)
        except _Fatal as exc:
            out = _refusal(503, str(exc))
        if listener == "tailnet" and path == "/health":     # 6.4: one boolean, whatever happened
            return _reply(out[0], {"ok": out[0] == 200})
        return out

    def _http(self, listener, method, path, headers, body, peer):
        if self.closed is not None:
            return _refusal(503, self.closed)
        expected = self._hosts.get(listener)
        if expected is None:
            return _refusal(404, "http_route_refused")
        h = {}
        for name, value in headers:
            key = str(name).lower()
            if key in h:
                if listener == "tailnet" and key in _STRIP:
                    continue
                return self._refuse(listener, peer, 400, "request_invalid")     # two Hosts or two Authorizations are never a guess
            h[key] = str(value)
        if listener == "tailnet":
            for key in _STRIP:
                h.pop(key, None)
        if h.get("host") != expected:
            return self._refuse(listener, peer, 421, "host_header_refused")
        if "origin" in h:
            return self._refuse(listener, peer, 403, "origin_refused")
        if "transfer-encoding" in h:
            return self._refuse(listener, peer, 411, "request_invalid")
        if not _LENGTH.match(h.get("content-length", "0")):
            return self._refuse(listener, peer, 400, "request_invalid")
        if path == "/health":
            if method != "GET":
                return self._refuse(listener, peer, 405, "http_route_refused")
            if listener == "tailnet":
                return _reply(200, {"ok": self.closed is None})
            return _reply(200, {"ok": self.closed is None, "servers": [
                {"name": n, "kind": e["kind"], "signed_in": self._is_signed_in(n)} for n, e in self._entries.items()]})
        route = _ROUTE.match(path) if isinstance(path, str) else None
        if route is None:
            return self._refuse(listener, peer, 404, "http_route_refused")
        server = route.group(1)
        if method not in ("POST", "DELETE"):
            return self._refuse(listener, peer, 405, "method_refused", extra=[("Allow", "POST, DELETE")])
        auth = h.get("authorization", "")
        bearer = auth[7:] if auth.startswith("Bearer ") else None
        try:
            token = self.tokens.verify(bearer, listener, _peer(peer))
        except broker_tokens.TokenError as exc:
            return self._refuse(listener, peer, exc.status or 401, exc.reason, exc, guess=broker_tokens.shaped(bearer))
        except audit.AuditError as exc:
            return _refusal(503, self._fail(exc))
        if listener == "relay" and h.get("x-cortados-task") != token.task_id:
            return self._refuse(listener, peer, 403, "relay_stamp_mismatch", token)
        if server not in token.servers or server not in self._entries:
            return self._refuse(listener, peer, 404, "server_out_of_scope", token)
        if body is None or len(body) > MAX_BODY:
            return self._refuse(listener, peer, 413, "request_too_large", token, server)
        return self._mcp(token, server, method, h, body)

    def _is_signed_in(self, server):
        try:
            return bool(self._signed_in(server)) if self._signed_in is not None else False
        except Exception:   # noqa: BLE001
            return False

    # -- MCP
    def _session(self, token, server, h):
        sid = h.get("mcp-session-id")
        if sid is None:
            return None, _reply(400, _rpc(None, error=(-32600, "session required")))
        with self._mu:
            bound = self._sessions.get(sid) if _SESSION.match(sid) else None
        if bound is None or bound[0] != token.token_id or bound[2] != server:
            return None, _reply(404, _rpc(None, error=(-32001, "session not found")))
        return sid, None

    def _mcp(self, token, server, method, h, body):
        if method == "DELETE":
            sid, refused = self._session(token, server, h)
            if refused:
                return refused
            with self._mu:
                self._sessions.pop(sid, None)
            return _reply(200)
        try:
            msg = sockets.decode_json(body, MAX_BODY)
        except sockets.SocketError:
            return _reply(400, _rpc(None, error=(-32700, "parse error")))
        if (type(msg) is not dict or msg.get("jsonrpc") != "2.0" or type(msg.get("method")) is not str
                or ("id" in msg and type(msg["id"]) not in (str, int))):
            return _reply(400, _rpc(None, error=(-32600, "invalid request")))
        name, msg_id = msg["method"], msg.get("id")
        if name == "initialize":
            params = msg.get("params") if type(msg.get("params")) is dict else {}
            wanted = params.get("protocolVersion")
            sid = secrets.token_hex(16)
            with self._mu:
                mine = [s for s, v in self._sessions.items() if v[0] == token.token_id]
                for old in mine[:max(0, len(mine) - MAX_SESSIONS + 1)]:
                    del self._sessions[old]
                self._sessions[sid] = (token.token_id, token.task_id, server)
            return _reply(200, _rpc(msg_id, {"protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[0],
                                             "capabilities": {"tools": {}},
                                             "serverInfo": {"name": server, "version": "1"}}),
                          [("Mcp-Session-Id", sid)])
        _sid, refused = self._session(token, server, h)
        if refused:
            return refused
        if name == "notifications/initialized" and "id" not in msg:
            return _reply(202)
        if "id" not in msg:
            return _reply(202)
        if name == "ping":
            return _reply(200, _rpc(msg_id, {}))
        if name == "tools/list":
            return self._tools_list(token, server, msg_id)
        if name == "tools/call":
            params = msg.get("params")
            if (type(params) is not dict or type(params.get("name")) is not str
                    or type(params.get("arguments", {})) is not dict or set(params) - {"name", "arguments", "_meta"}):
                return _reply(200, _rpc(msg_id, error=(-32602, "invalid params")))
            return self._call(token, server, msg_id, params["name"], params.get("arguments", {}))
        return _reply(200, _rpc(msg_id, error=(-32601, "method not found")))

    def _upstream(self, token, server):
        entry = self._entries[server]
        if self.tokens.ended(token.task_id):        # true from the start of a revocation, before the pool's fence
            raise AdapterError("task_revoked")

        def start(upstream):
            got = upstream.request({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
                "protocolVersion": PROTOCOLS[0], "capabilities": {},
                "clientInfo": {"name": "cortados-broker", "version": "1"}}})
            if type(got) is not dict or type(got.get("result")) is not dict:
                raise AdapterError("upstream_invalid_response")     # the pool closes it
            upstream.request({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self.pool.get(server, token.task_id, lambda: self._adapter_factory(entry, token.task_id),
                             start if entry["adapter"] != "github" else None)

    def _next_id(self):
        with self._mu:
            self._rpc_id += 1
            return self._rpc_id

    def _tools_list(self, token, server, msg_id):
        try:
            got = self._upstream(token, server).request({"jsonrpc": "2.0", "id": self._next_id(),
                                                         "method": "tools/list", "params": {}})
            result = got.get("result") if type(got) is dict else None
            if type(result) is not dict or type(result.get("tools")) is not list:
                raise AdapterError("upstream_invalid_response")
        except AdapterError as exc:
            return _reply(200, _rpc(msg_id, error=(-32000, _reason(exc))))
        except Exception:   # noqa: BLE001
            return _reply(200, _rpc(msg_id, error=(-32000, "upstream_error")))
        self.policy.note_result(token.task_id, server)      # 5.3: tool descriptions are the server's text too
        return _reply(200, _rpc(msg_id, {"tools": result["tools"]}))

    def _slot(self, task_id):
        with self._mu:
            return self._slots.setdefault(task_id, threading.BoundedSemaphore(self._calls_per_task))

    def _count(self, task_id, decision):
        with self._mu:
            self._counts.setdefault(task_id, Counter())[decision] += 1

    def _call(self, token, server, msg_id, tool, args):
        slot = self._slot(token.task_id)
        if not slot.acquire(timeout=self._busy_wait):
            return _reply(200, _rpc(msg_id, error=(-32000, "busy")))
        try:
            return self._call_in_slot(token, server, msg_id, tool, args)
        except audit.AuditError as exc:
            return _refusal(503, self._fail(exc))
        finally:
            slot.release()

    def _call_in_slot(self, token, server, msg_id, tool, args):
        d = self.policy.decide_call(token, server, tool, args, audit.new_id())
        self._count(token.task_id, d.decision)
        if d.decision == "ask" and self._hold > 0 and self.policy.wait_for_grant(d.ask_id, self._hold):
            if self.closed is not None:
                return _refusal(503, self.closed)
            d = self.policy.decide_call(token, server, tool, args, audit.new_id())
            self._count(token.task_id, d.decision)
        if d.decision != "allowed":
            self._project(token, server, tool, d)
        if d.decision == "denied":
            return _reply(200, _rpc(msg_id, _tool_text("denied: " + d.reason, True)))
        if d.decision == "ask":
            pending = {"status": "pending", "ask_id": d.ask_id,
                       "how": "the owner must approve this exact call; call again with identical arguments once approved"}
            return _reply(200, _rpc(msg_id, _tool_text(json.dumps(pending, sort_keys=True), False, pending)))
        return self._dispatch(token, server, tool, args, d, msg_id)

    def _dispatch(self, token, server, tool, args, d, msg_id):
        started = time.monotonic()
        outcome, reason, result = "failed", None, None
        try:
            got = self._upstream(token, server).request({"jsonrpc": "2.0", "id": self._next_id(), "method": "tools/call",
                                                         "params": {"name": tool, "arguments": args}})
            if type(got) is dict and type(got.get("result")) is dict:
                outcome, result = "succeeded", got["result"]
            else:
                reason = "upstream_error" if type(got) is dict and "error" in got else "upstream_invalid_response"
        except AdapterError as exc:
            reason = _reason(exc)
        except Exception:   # noqa: BLE001 - never the upstream's text
            reason = "upstream_error"
        if result is not None:
            encoded = json.dumps(result, sort_keys=True, allow_nan=False)
            if len(encoded.encode("utf-8")) > RESULT_MAX:
                reason = "result_truncated"
                result = {"content": [{"type": "text", "text": encoded[:RESULT_MAX // 2]}], "isError": False,
                          "_meta": {"cortados/result_truncated": True}}
        fields = dict(task_id=token.task_id, call_id=d.call_id, decision=outcome, token_id=token.token_id,
                      server=server, tool=tool, call_hash=d.call_hash, approval_id=d.approval_id, reason=reason)
        self.log.append("call_outcome", **{k: v for k, v in fields.items() if v is not None})   # before the result
        self._project(token, server, tool, d, upstream_status=outcome, outcome_reason=reason,
                      elapsed_ms=int((time.monotonic() - started) * 1000))
        if outcome != "succeeded":
            return _reply(200, _rpc(msg_id, _tool_text("failed: " + reason, True)))
        self.policy.note_result(token.task_id, server)
        return _reply(200, _rpc(msg_id, result))

    def _project(self, token, server, tool, d, upstream_status=None, outcome_reason=None, elapsed_ms=None):
        """calls.jsonl (6): one rebuildable, redacted line per call; never arguments or results. The audit log is
        the authority, so a failed projection line costs the line, not the call."""
        line = {"task_id": token.task_id, "server": server, "tool": audit.clean_name(tool), "class": d.cls,
                "decision": d.decision, "reason": d.reason, "call_hash": d.call_hash, "call_id": d.call_id,
                "approval_id": d.approval_id, "rule_id": d.rule_id, "elapsed_ms": elapsed_ms,
                "upstream_status": upstream_status, "outcome_reason": outcome_reason}
        try:
            fd = os.open(os.path.join(self._state_dir, "calls.jsonl"),
                         os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                os.write(fd, (json.dumps(line, sort_keys=True) + "\n").encode("utf-8"))
            finally:
                os.close(fd)
        except OSError:
            pass

    # -- mint.sock (cortadosrunner only; SocketServer checked the peer uid and the closed schema)
    def _guard(self, fn):
        def handler(request, **kw):
            if self.closed is not None:
                return {"ok": False, "reason": self.closed}
            try:
                return fn(request, **kw)
            except (broker_tokens.TokenError, broker_policy.PolicyError, broker_rules.RuleError) as exc:
                return {"ok": False, "reason": exc.reason}
            except audit.AuditError as exc:
                try:
                    return {"ok": False, "reason": self._fail(exc)}
                except _Fatal as fatal:
                    return {"ok": False, "reason": str(fatal)}
        return handler

    def mint_handlers(self):
        def mint(req):
            return {"ok": True, "token": self.tokens.mint(req, self.runner)}

        def revoke(req):
            return {"ok": True, "revoked": self.tokens.revoke(req["task_id"], "task_end", self.runner)}

        def summary(req):
            with self._mu:
                return {"ok": True, "calls": dict(self._counts.get(req["task_id"], {}))}

        def health(_req):
            return {"ok": self.closed is None}
        return {k: self._guard(v) for k, v in
                {"mint": mint, "revoke": revoke, "summary": summary, "health": health}.items()}

    # -- owner.sock (cortadosadmin only). No op returns a stored value; secrets, sign-in and starts are stages 3-4.
    def owner_handlers(self):
        def pending(req):
            return dict(self.policy.pending(req.get("after", 0)), ok=True)

        def approve(req):
            return self.policy.approve(req["ask_id"], req.get("class"), self.admin)

        def deny(req):
            return self.policy.deny(req["ask_id"], self.admin)

        def rule_accept(req):
            return {"ok": True, "rule_id": self.rules.accept(req["rule_id"], self.admin)}

        def rule_list(req):
            return dict(self.rules.list_page(req.get("after", 0)), ok=True)

        def rule_remove(req):
            self.rules.remove(req["rule_id"], self.admin)
            return {"ok": True}

        def status(_req):
            return {"ok": True, "serving": self.closed is None, "live_tokens": self.tokens.live_count(),
                    "pending": self.policy.pending_count(), "rules": len(self.rules.list()),
                    "band_floor": self.policy.band_floor, "unaudited_refusals": self.unaudited_refusals}

        def audit_verify(_req):
            result = self.log.verify()
            return {"ok": result.exit_code == 0, "exit_code": result.exit_code, "condition": result.condition,
                    "reason": result.reason, "summary": list(result.summary) if result.summary else None}
        return {k: self._guard(v) for k, v in
                {"pending": pending, "approve": approve, "deny": deny, "rule_accept": rule_accept,
                 "rule_list": rule_list, "rule_remove": rule_remove, "status": status,
                 "audit_verify": audit_verify}.items()}


def _peer(value):
    """A canonical address literal or None (audit's `peer_ip` rule)."""
    try:
        return str(ipaddress.ip_address(value)) if isinstance(value, str) and "%" not in value else None
    except ValueError:
        return None


def _reason(exc):
    """An adapter's fixed reason if the audit vocabulary has it, else `upstream_error` (never upstream text)."""
    reason = str(exc)
    try:
        ok = audit._fields_ok("call_outcome", {"task_id": "t00000000000000-00000000", "call_id": "0" * 32,
                                                "decision": "failed", "reason": reason})
    except Exception:   # noqa: BLE001
        ok = False
    return reason if ok else "upstream_error"


# ---------------------------------------------------------------- the HTTP listeners

class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cortados-broker"
    sys_version = ""
    timeout = 30

    def log_message(self, *_args):     # never a request line, header or body in an ordinary log
        pass

    def _serve(self):
        data = None     # not read: the core refuses the request, and the connection closes (below)
        try:
            lengths = self.headers.get_all("Content-Length") or ["0"]
            if ("Transfer-Encoding" not in self.headers and len(lengths) == 1 and _LENGTH.match(lengths[0])
                    and int(lengths[0]) <= MAX_BODY):
                data = self.rfile.read(int(lengths[0]))
            status, headers, body = self.server.broker_handle(
                self.command, self.path, list(self.headers.items()), data, self.client_address[0])
        except Exception:   # noqa: BLE001
            status, headers, body = _refusal(500, "handler_failed")
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        if data is None:        # the unread bytes would be taken for the next request
            self.send_header("Connection", "close")     # also sets close_connection
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def __getattr__(self, name):        # every verb reaches the core, so a refused one is audited like any other
        if name.startswith("do_"):
            return self._serve
        raise AttributeError(name)


class _Listener(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def make_listener(kind, host, port, handler):
    """Bind one data-plane listener. `handler(method, path, headers, body, peer)` -> (status, headers, body)."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    cls = type("Listener_" + kind, (_Listener,), {"address_family": family})
    listener = cls((host, port), _Handler)
    listener.broker_handle = handler
    listener.kind = kind
    return listener


class Daemon:
    """Start order (6.2): validate config and manifest -> audit start sequence -> sockets -> listeners."""

    def __init__(self, *, env, config, manifest, adapter_factory, runner_uid, admin_uid, broker_uid, state_dir,
                 band_source=None, signed_in=None, listener_factory=make_listener, bind_sockets=True,
                 socket_specs=None, exit_fn=None):
        self._env, self._config, self._manifest = env, config, manifest
        self._options = dict(adapter_factory=adapter_factory, runner_uid=runner_uid, admin_uid=admin_uid,
                             broker_uid=broker_uid, state_dir=state_dir, band_source=band_source, signed_in=signed_in)
        self._listener_factory = listener_factory
        self._bind_sockets, self._socket_specs = bind_sockets, socket_specs
        self._exit = exit_fn if exit_fn is not None else (lambda reason: os._exit(70))
        self.listeners, self.sockets, self._threads = [], [], []
        self.broker = self.log = None
        self._stop = threading.Event()
        self._fatal_once = threading.Lock()
        self.fatal = None

    def start(self):
        cfg = load_config(self._config)
        try:
            manifest = broker_manifest.validate_manifest(self._manifest)
        except broker_manifest.ManifestError as exc:
            raise BrokerError(str(exc)) from None
        state_dir = self._options["state_dir"]
        try:
            self.log = audit.AuditLog.start(self._env, on_fatal=self._fatal,
                                            clear_asks=lambda: broker_policy.clear_ask_files(state_dir))
        except audit.AuditError as exc:
            raise BrokerError(exc.reason) from None
        try:
            self.broker = Broker(log=self.log, manifest=manifest, config=cfg, clock=self._env.clock,
                                 on_close=self._fatal_from_broker, **self._options)
            if self._bind_sockets:
                self._start_sockets()
            self._start_listener("relay", "127.0.0.1", cfg.relay_port)
            if cfg.tailnet_enabled:
                self._start_listener("tailnet", cfg.tailnet_bind, cfg.tailnet_port)
            sweeper = threading.Thread(target=self._sweep, name="broker-sweep", daemon=True)
            sweeper.start()
            self._threads.append(sweeper)
        except BaseException:
            self.stop()
            raise
        return self

    def _start_listener(self, kind, host, port):
        def handler(method, path, headers, body, peer):
            return self.broker.handle_http(kind, method, path, headers, body, peer)
        try:
            listener = self._listener_factory(kind, host, port, handler)
        except OSError as exc:
            if kind == "tailnet" and exc.errno == errno.EADDRNOTAVAIL:
                raise BrokerError("tailnet_bind_unavailable") from None
            raise BrokerError("socket_bind_failed") from None
        self.listeners.append(listener)
        self.broker.bound(kind, listener.server_address)
        t = threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True,
                             name="broker-" + kind)
        t.start()
        listener._serving_thread = t

    def _start_sockets(self):
        try:
            specs = self._socket_specs if self._socket_specs is not None else production_socket_specs()
        except (KeyError, OSError):
            raise BrokerError("socket_bind_failed") from None
        uids = {"mint": self._options["runner_uid"], "owner": self._options["admin_uid"]}
        handlers = {"mint": self.broker.mint_handlers(), "owner": self.broker.owner_handlers()}
        for kind, path, owner_uid, group_gid in specs:
            srv = sockets.SocketServer(path, kind, uids[kind], owner_uid, group_gid, handlers[kind])
            try:
                srv.bind()
            except sockets.SocketError as exc:
                raise BrokerError(str(exc)) from None
            self.sockets.append(srv)
            t = threading.Thread(target=self._serve_socket, args=(srv,), daemon=True, name="broker-" + kind)
            t.start()

    def _serve_socket(self, srv):
        try:
            srv.serve_forever()
        except sockets.SocketError as exc:      # socket_dir_invalid while serving: this daemon stops accepting
            if not self._stop.is_set():
                self._fatal(str(exc))

    def _sweep(self):
        while not self._stop.wait(SWEEP_S):
            self.broker.sweep()

    def _close_listeners(self):
        listeners, self.listeners = self.listeners, []
        for listener in listeners:
            t = getattr(listener, "_serving_thread", None)
            if t is not None and t.is_alive() and t is not threading.current_thread():
                threading.Thread(target=listener.shutdown, daemon=True).start()
            listener.server_close()
        socks, self.sockets = self.sockets, []
        for srv in socks:
            srv.close()

    def _fatal_from_broker(self, reason):
        if reason != "broker_stop":
            self._fatal(reason)

    def _fatal(self, reason):
        """6.1: an audit failure closes every listener and the daemon exits; launchd restarts it."""
        with self._fatal_once:
            if self.fatal is not None:
                return
            self.fatal = reason
        self._stop.set()
        if self.broker is not None:
            self.broker.close(reason)
        self._close_listeners()
        self._exit(reason)

    def stop(self):
        """Graceful: listeners closed, then `broker_stop` (which exempts nothing from the next start's replay)."""
        self._stop.set()
        if self.broker is not None:
            self.broker.close("broker_stop")
        self._close_listeners()
        if self.log is not None:
            try:
                if self.broker is not None and self.log.failed is None:
                    self.broker.refusals.sweep(final=True)
            except audit.AuditError:
                pass
            try:
                self.log.close()
            except audit.AuditError:
                pass


def production_socket_specs():
    """mint.sock and owner.sock from paths.SOCKETS (4.3); the broker owns both, each group from the system."""
    import grp
    import pwd
    from cortados_router.broker import paths
    out = []
    for kind in ("mint", "owner"):
        spec = paths.SOCKETS[kind]
        out.append((kind, os.path.join(spec.directory, spec.name), pwd.getpwnam(spec.owner).pw_uid,
                    grp.getgrnam(spec.group).gr_gid))
    return out
