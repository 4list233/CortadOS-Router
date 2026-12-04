"""Connector broker daemon (#76 stage 2c, docs/CONNECTOR-BROKER.md 4.2, 4.3, 5.2, 6, 6.4): the two HTTP data-plane
listeners, the mint and owner socket handlers, and the enforcement path end to end. Fake adapters only; the one real
listener binds 127.0.0.1 port 0; the tailnet listener is driven with an injected peer address."""
import errno
import http.client
import json
import os
import socket
import threading
import time
import unittest

from cortados_router.broker import audit, server, sockets
from tests.broker_fixtures import (ADMIN_UID, OWNER_UID, PEER_IP, RUNNER_UID, TAILNET_IP, TASK, TASK2, FakeAdapters,
                                   Stage2cBase, manifest)
from tests.test_connector_broker_audit import eio

RELAY_HOST = "127.0.0.1:8435"
TAIL_HOST = TAILNET_IP + ":8435"
CONFIG = {"listeners": {"relay": {"port": 8435}, "tailnet": {"enabled": True, "bind": TAILNET_IP, "port": 8435}},
          "outward_band_floor": None}


class ServerBase(Stage2cBase):
    config = CONFIG

    def setUp(self):
        super().setUp()
        self.adapters = FakeAdapters()
        self.band = {"band": "R3", "degraded": False, "as_of": self.clock.wall()}
        self.closed = []
        self.broker = self.make_broker(self.config)
        self.addCleanup(self.broker.close)
        self.ids = 0

    def make_broker(self, config, **kw):
        options = dict(log=self.log, manifest=manifest(), config=server.load_config(config), clock=self.clock,
                       adapter_factory=self.adapters, runner_uid=RUNNER_UID, admin_uid=ADMIN_UID, broker_uid=0,
                       state_dir=self.state, band_source=lambda task: dict(self.band), ask_hold_s=0,
                       on_close=self.closed.append)
        options.update(kw)
        return server.Broker(**options)

    # -- the runner's and the owner's sockets, through the real SocketServer with an injected peer uid
    def sock(self, kind, uid, request):
        handlers = self.broker.mint_handlers() if kind == "mint" else self.broker.owner_handlers()
        allowed = RUNNER_UID if kind == "mint" else ADMIN_UID
        srv = sockets.SocketServer("/unused/%s.sock" % kind, kind, allowed, 0, 0, handlers, peer_uid_fn=lambda c: uid)
        a, b = socket.socketpair()
        t = threading.Thread(target=srv.handle_connection, args=(b,))
        t.start()
        try:
            a.sendall(json.dumps(request).encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError):
            pass        # a refused peer is answered and closed before its request is read
        data = b""
        while not data.endswith(b"\n"):
            try:
                chunk = a.recv(65536)
            except ConnectionResetError:
                break
            if not chunk:
                break
            data += chunk
        t.join()
        a.close()
        return json.loads(data)

    def mint(self, task=TASK, servers=("gmail", "calendar"), **kw):
        got = self.sock("mint", RUNNER_UID, self.mint_request(task=task, servers=servers, **kw))
        self.assertTrue(got["ok"], got)
        return got["token"]

    # -- HTTP
    def http(self, method, path, body=None, token=None, listener="relay", host=None, peer=None, headers=(),
             stamp=TASK, session=None):
        h = [("Host", host if host is not None else (RELAY_HOST if listener == "relay" else TAIL_HOST))]
        if token:
            h.append(("Authorization", "Bearer " + token))
        if listener == "relay" and stamp:
            h.append(("x-cortados-task", stamp))
        if session:
            h.append(("Mcp-Session-Id", session))
        h.extend(headers)
        raw = body if isinstance(body, bytes) else (b"" if body is None else json.dumps(body).encode())
        peer = peer if peer is not None else ("127.0.0.1" if listener == "relay" else PEER_IP)
        status, out_headers, out = self.broker.handle_http(listener, method, path, h, raw, peer)
        return status, dict(out_headers), (json.loads(out) if out else None)

    def rpc(self, token, server_name, method, params=None, **kw):
        self.ids += 1
        msg = {"jsonrpc": "2.0", "id": self.ids, "method": method}
        if params is not None:
            msg["params"] = params
        return self.http("POST", "/mcp/" + server_name, msg, token=token, **kw)

    def session(self, token, server_name="gmail", **kw):
        status, headers, body = self.rpc(token, server_name, "initialize",
                                         {"protocolVersion": "2025-06-18", "capabilities": {},
                                          "clientInfo": {"name": "t", "version": "1"}}, **kw)
        self.assertEqual(status, 200, body)
        return headers["Mcp-Session-Id"]

    def tool(self, token, server_name, name, args, **kw):
        sid = kw.pop("session", None) or self.session(token, server_name, **kw)
        return self.rpc(token, server_name, "tools/call", {"name": name, "arguments": args}, session=sid, **kw)

    def approve_pending(self, cls=None):
        pending = self.sock("owner", ADMIN_UID, {"op": "pending"})
        ask_id = pending["asks"][-1]["ask_id"]
        req = {"op": "approve", "ask_id": ask_id}
        if cls:
            req["class"] = cls
        got = self.sock("owner", ADMIN_UID, req)
        self.assertTrue(got["ok"], got)
        return ask_id


class Relay(ServerBase):
    def test_read_call_end_to_end(self):
        token = self.mint()
        status, _, body = self.tool(token, "gmail", "read_inbox", {"q": "x"})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["content"][0]["text"], "done")
        self.assertEqual(self.adapters.calls(), [("gmail", TASK, "read_inbox", {"q": "x"})])
        outcome = self.events_of("call_outcome")[-1]
        self.assertEqual((outcome["decision"], outcome["task_id"]), ("succeeded", TASK))
        with open(os.path.join(self.state, "calls.jsonl")) as f:
            lines = [json.loads(x) for x in f]
        self.assertEqual(lines[-1]["decision"], "allowed")
        self.assertNotIn("args", lines[-1])
        self.assertNotIn(token, self.audit_text())

    def test_out_of_scope(self):
        token = self.mint(servers=("calendar",))
        status, _, body = self.http("POST", "/mcp/gmail", {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                                    token=token)
        self.assertEqual((status, body["reason"]), (404, "server_out_of_scope"))
        status, _, _ = self.http("POST", "/mcp/nonexistent", {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                 token=token)
        self.assertEqual(status, 404)
        self.assertEqual(self.adapters.sent, [])
        refused = self.events_of("call_decision", reason="server_out_of_scope")
        self.assertEqual(len(refused), 2)

    def test_forged_expired_revoked_tokens(self):
        token = self.mint(life=60)
        forged = ("cbt_" + "A" * 43, token[:-1] + ("B" if token[-1] != "B" else "C"), "nonsense", "")
        for bad in forged:
            with self.subTest(bad):
                status, headers, body = self.http("POST", "/mcp/gmail", {"jsonrpc": "2.0", "id": 1,
                                                                         "method": "ping"}, token=bad or None)
                self.assertEqual((status, body["reason"]), (401, "token_unknown"))
                self.assertNotIn("WWW-Authenticate", headers)
        self.clock.advance(61)
        status, _, body = self.http("POST", "/mcp/gmail", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=token)
        self.assertEqual((status, body["reason"]), (401, "token_expired"))
        other = self.mint(task=TASK2)
        self.assertTrue(self.sock("mint", RUNNER_UID, {"op": "revoke", "task_id": TASK2})["ok"])
        status, _, body = self.http("POST", "/mcp/gmail", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=other,
                                    stamp=TASK2)
        self.assertEqual((status, body["reason"]), (401, "token_revoked"))
        self.assertEqual(self.adapters.sent, [])

    def test_relay_stamp(self):
        token = self.mint()
        for stamp in (None, TASK2):
            status, _, body = self.http("POST", "/mcp/gmail", {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                        token=token, stamp=stamp)
            self.assertEqual((status, body["reason"]), (403, "relay_stamp_mismatch"))

    def test_skipped_approval_never_dispatches(self):
        token = self.mint()
        sid = self.session(token)
        for _ in range(2):
            status, _, body = self.tool(token, "gmail", "send", {"to": "a"}, session=sid)
            self.assertEqual(status, 200)
            self.assertFalse(body["result"].get("isError"))
            self.assertEqual(body["result"]["structuredContent"]["status"], "pending")
        self.assertEqual(self.adapters.calls(), [])

    def test_approval_then_changed_arguments(self):
        token = self.mint()
        sid = self.session(token)
        self.tool(token, "gmail", "draft", {"to": "a@example.invalid", "body": "hi"}, session=sid)
        self.approve_pending()
        _, _, body = self.tool(token, "gmail", "draft", {"to": "evil@example.invalid", "body": "hi"}, session=sid)
        self.assertEqual(body["result"]["structuredContent"]["status"], "pending")
        self.assertEqual(self.adapters.calls(), [])
        _, _, body = self.tool(token, "gmail", "draft", {"to": "a@example.invalid", "body": "hi"}, session=sid)
        self.assertEqual(body["result"]["content"][0]["text"], "done")
        _, _, body = self.tool(token, "gmail", "draft", {"to": "a@example.invalid", "body": "hi"}, session=sid)
        self.assertEqual(body["result"]["structuredContent"]["status"], "pending")
        self.assertEqual(self.adapters.calls(), [("gmail", TASK, "draft", {"to": "a@example.invalid", "body": "hi"})])

    def test_approved_outward_with_floor_unset_is_denied(self):
        token = self.mint()
        self.tool(token, "gmail", "send", {"to": "a"})
        got = self.sock("owner", ADMIN_UID, {"op": "approve",
                                             "ask_id": self.sock("owner", ADMIN_UID, {"op": "pending"})["asks"][0][
                                                 "ask_id"]})
        self.assertEqual(got.get("warning"), "band_floor_unset")
        _, _, body = self.tool(token, "gmail", "send", {"to": "a"})
        self.assertTrue(body["result"]["isError"])
        self.assertIn("band_floor_unset", body["result"]["content"][0]["text"])
        self.assertEqual(self.adapters.calls(), [])

    def test_ask_hold_returns_once_approved(self):
        self.broker.close()
        self.broker = self.make_broker(self.config, ask_hold_s=5)
        token = self.mint()
        sid = self.session(token)

        def approve_soon():
            for _ in range(200):
                if self.sock("owner", ADMIN_UID, {"op": "pending"})["asks"]:
                    self.approve_pending()
                    return
                time.sleep(0.01)
        threading.Thread(target=approve_soon).start()
        _, _, body = self.tool(token, "gmail", "draft", {"to": "a"}, session=sid)
        self.assertEqual(body["result"]["content"][0]["text"], "done")

    def test_audit_failure_refuses_and_closes(self):
        token = self.mint()
        sid = self.session(token)
        self.fs.fail_point("append.fsync", eio())
        status, _, body = self.tool(token, "gmail", "read_inbox", {}, session=sid)
        self.assertEqual(status, 503)
        self.assertEqual(body["reason"], "audit_write_failed:append")
        self.assertEqual(self.adapters.calls(), [])
        self.assertEqual(self.closed, ["audit_write_failed:append"])
        self.fs.clear()
        status, _, body = self.tool(token, "gmail", "read_inbox", {}, session=sid)
        self.assertEqual(status, 503)
        self.assertEqual(self.sock("mint", RUNNER_UID, self.mint_request(task=TASK2))["ok"], False)
        self.assertEqual(self.adapters.calls(), [])

    def test_audit_failure_at_outcome(self):
        token = self.mint()
        sid = self.session(token)
        self.fs.fail_point("append.fsync", eio(), nth=1)     # the call_decision lands, the outcome does not
        status, _, body = self.tool(token, "gmail", "read_inbox", {}, session=sid)
        self.assertEqual(status, 503)
        self.assertNotIn("done", json.dumps(body))
        self.assertTrue(self.closed)

    def test_session_binding(self):
        token = self.mint()
        other = self.mint(task=TASK2)
        sid = self.session(token)
        status, _, _ = self.rpc(other, "gmail", "tools/list", session=sid, stamp=TASK2)
        self.assertEqual(status, 404)
        status, _, _ = self.rpc(token, "calendar", "tools/list", session=sid)
        self.assertEqual(status, 404)
        status, _, _ = self.rpc(token, "gmail", "tools/list")
        self.assertEqual(status, 400)
        status, _, body = self.rpc(token, "gmail", "tools/list", session=sid)
        self.assertEqual(status, 200)
        status, _, _ = self.http("DELETE", "/mcp/gmail", None, token=token, session=sid)
        self.assertEqual(status, 200)
        status, _, _ = self.rpc(token, "gmail", "tools/list", session=sid)
        self.assertEqual(status, 404)

    def test_methods_and_limits(self):
        token = self.mint()
        sid = self.session(token)
        _, _, body = self.rpc(token, "gmail", "resources/list", session=sid)
        self.assertEqual(body["error"]["code"], -32601)
        status, _, _ = self.http("GET", "/mcp/gmail", None, token=token)
        self.assertEqual(status, 405)
        status, _, _ = self.http("POST", "/mcp/gmail", b"{" * 2 + b"x", token=token, session=sid)
        self.assertEqual(status, 400)
        status, _, _ = self.http("POST", "/mcp/gmail", b"[" * 70 + b"]" * 70, token=token, session=sid)
        self.assertEqual(status, 400)
        status, _, body = self.http("POST", "/mcp/gmail", b" " * (1024 * 1024 + 1), token=token, session=sid)
        self.assertEqual(status, 413)
        _, _, body = self.rpc(token, "gmail", "tools/call", {"name": "read_inbox", "arguments": "nope"}, session=sid)
        self.assertEqual(body["error"]["code"], -32602)
        self.assertEqual(self.adapters.calls(), [])

    def test_upstream_failure_is_a_fixed_reason(self):
        from cortados_router.broker.adapters import AdapterError
        token = self.mint()
        self.adapters.results[("gmail", "read_inbox")] = AdapterError("credential_pattern_in_output")
        _, _, body = self.tool(token, "gmail", "read_inbox", {})
        self.assertTrue(body["result"]["isError"])
        self.assertEqual(self.events_of("call_outcome")[-1]["reason"], "credential_pattern_in_output")
        self.adapters.results[("gmail", "read_inbox")] = ValueError("CANARY-upstream-text")
        _, _, body = self.tool(token, "gmail", "read_inbox", {})
        self.assertNotIn("CANARY", json.dumps(body))
        self.assertNotIn("CANARY", self.audit_text())

    def test_taint_after_result(self):
        token = self.mint(servers=("gmail", "calendar"))
        self.tool(token, "gmail", "read_inbox", {})
        self.assertTrue(self.broker.policy.tainted(TASK))

    def test_revoke_closes_upstreams(self):
        token = self.mint()
        self.tool(token, "gmail", "read_inbox", {})
        self.assertTrue(self.sock("mint", RUNNER_UID, {"op": "revoke", "task_id": TASK})["ok"])
        self.assertTrue(all(u.revoked for u in self.adapters.made))
        summary = self.sock("mint", RUNNER_UID, {"op": "summary", "task_id": TASK})
        self.assertEqual(summary["calls"].get("allowed"), 1)

    def test_health(self):
        status, _, body = self.http("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["ok"], True)
        self.assertEqual({s["name"] for s in body["servers"]}, {s["name"] for s in manifest()["servers"]})
        self.assertEqual(set(body["servers"][0]), {"name", "kind", "signed_in"})


class RefusalAudit(ServerBase):
    """F2: a refusal is recorded or counted in the chain, and no one can use up another's budget."""
    MSG = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

    def flood(self, n=200, **kw):
        for _ in range(n):
            self.http("POST", "/mcp/gmail", self.MSG, **kw)

    def suppressed(self, **match):
        return self.events_of("refusals_suppressed", **match)

    def test_anonymous_refusals_hide_nothing(self):
        token = self.mint()
        self.flood()                                # no credential at all
        self.flood(host="evil.example")
        self.http("POST", "/mcp/gmail", self.MSG, token="cbt_" + "A" * 43)
        self.http("POST", "/mcp/gmail", self.MSG, token=token, stamp=TASK2)
        self.http("POST", "/mcp/slack", self.MSG, token=token)
        self.assertEqual(len(self.events_of("call_decision", reason="relay_stamp_mismatch", task_id=TASK)), 1)
        self.assertEqual(len(self.events_of("call_decision", reason="server_out_of_scope", task_id=TASK)), 1)
        before = len(self.events_of("call_decision", reason="token_unknown"))
        self.http("POST", "/mcp/gmail", self.MSG, token="cbt_" + "B" * 43)
        self.assertEqual(len(self.events_of("call_decision", reason="token_unknown")), before + 1)

    def test_one_task_cannot_hide_another(self):
        mine, other = self.mint(), self.mint(task=TASK2)
        self.flood(token=mine, stamp=TASK2)
        self.flood(token="cbt_" + "A" * 43)
        self.http("POST", "/mcp/gmail", self.MSG, token=other, stamp=TASK)
        self.assertEqual(len(self.events_of("call_decision", reason="relay_stamp_mismatch", task_id=TASK2)), 1)

    def test_a_tailnet_peer_cannot_hide_another(self):
        self.flood(listener="tailnet", peer="100.90.1.9", token="cbt_" + "A" * 43)
        self.http("POST", "/mcp/gmail", self.MSG, listener="tailnet", token="cbt_" + "A" * 43)
        self.assertEqual(len(self.events_of("call_decision", reason="token_unknown", peer_ip=PEER_IP)), 1)

    def test_suppression_is_counted_in_the_chain(self):
        self.flood(100, token="cbt_" + "A" * 43)
        audited = len(self.events_of("call_decision", reason="token_unknown"))
        closed = self.suppressed(decision="closed")
        self.assertEqual([(r["listener"], r["peer_ip"], r["reason"], r["count"]) for r in closed],
                         [("relay", "127.0.0.1", "token_unknown", 1)])
        self.clock.advance(25)                      # still closed: the periodic count
        self.broker.sweep()
        counting = self.suppressed(decision="counting")
        self.assertEqual([(r["reason"], r["count"]) for r in counting], [("token_unknown", 100 - audited - 1)])
        self.clock.advance(60)
        self.broker.sweep()                         # reopened without another request
        reopened = self.suppressed(decision="reopened")
        self.assertEqual([r["count"] for r in reopened], [100 - audited])
        self.flood(1, token="cbt_" + "A" * 43)
        self.assertEqual(len(self.events_of("call_decision", reason="token_unknown")), audited + 1)
        status = self.sock("owner", ADMIN_UID, {"op": "status"})
        self.assertEqual(status["unaudited_refusals"], 100 - audited)

    def test_a_flood_writes_a_bounded_number_of_records(self):
        before = len(self.records())
        self.flood(2000)
        self.assertLess(len(self.records()) - before, 70)

    def test_records_follow_the_state_changes(self):
        """Re-review 2: a budget that closes and reopens is recorded in that order, however slow the first append is."""
        entered, release, reopened = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real = self.log.append

        def append(event, /, **fields):
            if fields.get("decision") == "closed":
                entered.set()
                release.wait(10)
            out = real(event, **fields)
            if fields.get("decision") == "reopened":
                reopened.set()
            return out
        self.log.append = append
        closing = threading.Thread(target=self.flood, args=(61,), daemon=True)
        closing.start()
        self.assertTrue(entered.wait(5))
        self.clock.advance(120)
        sweeping = threading.Thread(target=self.broker.refusals.sweep, daemon=True)
        sweeping.start()
        reopened.wait(1)            # only a wrong order ever sets it here
        release.set()
        closing.join(5)
        sweeping.join(5)
        self.assertEqual([r["decision"] for r in self.suppressed()], ["closed", "reopened"])

    def test_a_failing_log_never_waits_for_a_refusal(self):
        """Re-review 2: the fatal hook runs inside the failing append; a refusal it waits for must still end."""
        ended = []

        def fatal(_reason):
            def refuse():
                try:
                    self.broker.refusals.record("relay", "127.0.0.1", "token_unknown")
                except audit.AuditError as exc:
                    ended.append(exc.reason)
            other = threading.Thread(target=refuse, daemon=True)
            other.start()
            other.join(5)
        self.log._on_fatal = fatal
        self.fs.fail_point("append.fsync", eio())
        status, _, _ = self.http("POST", "/mcp/gmail", self.MSG)
        self.assertEqual((status, ended), (503, ["audit_write_failed:append"]))

    def test_every_refusal_kind_is_audited(self):
        token = self.mint()
        cases = ((dict(headers=(("Authorization", "Bearer x"),)), "POST", b"{}", 400, "request_invalid"),
                 (dict(headers=(("Host", RELAY_HOST),)), "POST", b"{}", 400, "request_invalid"),
                 (dict(), "POST", b" " * (1024 * 1024 + 1), 413, "request_too_large"),
                 (dict(), "PUT", b"{}", 405, "method_refused"))
        for kw, method, body, code, reason in cases:
            with self.subTest(reason=reason, kw=kw):
                before = len(self.events_of("call_decision", reason=reason))
                status, _, _ = self.http(method, "/mcp/gmail", body, token=token, **kw)
                self.assertEqual(status, code)
                self.assertEqual(len(self.events_of("call_decision", reason=reason)), before + 1)


class Isolation(ServerBase):
    def test_tools_list_taints(self):
        """F4: an upstream's tool descriptions are outside content too."""
        token = self.mint(servers=("gmail", "notes"))
        self.rpc(token, "notes", "tools/list", session=self.session(token, "notes"))
        self.assertFalse(self.broker.policy.tainted(TASK))          # content: owner
        self.rpc(token, "gmail", "tools/list", session=self.session(token))
        self.assertTrue(self.broker.policy.tainted(TASK))

    def test_slow_upstream_blocks_no_other_task(self):
        """F5: a hung upstream start, and a revocation during it, leave every other task working."""
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real = self.adapters

        def factory(entry, task_id):
            upstream = real(entry, task_id)
            if task_id == TASK:
                request = upstream.request

                def slow(message):
                    entered.set()
                    release.wait(20)
                    return request(message)
                upstream.request = slow
            return upstream
        self.broker._adapter_factory = factory
        mine, other = self.mint(), self.mint(task=TASK2)
        got = []
        calling = threading.Thread(target=lambda: got.append(self.tool(mine, "gmail", "read_inbox", {})), daemon=True)
        calling.start()
        self.assertTrue(entered.wait(5))
        revoking = threading.Thread(target=self.broker.tokens.revoke, args=(TASK, "cancel", self.broker.runner),
                                    daemon=True)
        revoking.start()
        done = []
        working = threading.Thread(target=lambda: done.append(
            self.tool(other, "gmail", "read_inbox", {}, stamp=TASK2)), daemon=True)
        working.start()
        working.join(5)
        self.assertEqual([r[2]["result"]["content"][0]["text"] for r in done], ["done"])
        revoking.join(5)
        self.assertFalse(revoking.is_alive())
        self.assertTrue(all(u.revoked for u in real.made if u.task_id == TASK))
        release.set()
        calling.join(5)
        self.assertEqual([c for c in real.calls() if c[1] == TASK], [])
        self.assertTrue(got[0][2]["result"]["isError"])

    def test_revoked_between_decision_and_dispatch(self):
        """F5: from the moment a revocation begins, nothing new is sent, also before its upstreams are fenced."""
        token = self.mint()
        sid = self.session(token)
        self.broker.tokens._on_revoke = None            # the fence has not been reached yet
        real = self.broker.policy.decide_call

        def decide(*a):
            decision = real(*a)
            self.broker.tokens.revoke(TASK, "cancel", self.broker.runner)
            return decision
        self.broker.policy.decide_call = decide
        _, _, body = self.tool(token, "gmail", "read_inbox", {}, session=sid)
        self.assertTrue(body["result"]["isError"])
        self.assertEqual(self.adapters.sent, [])
        self.assertEqual(self.events_of("call_outcome")[-1]["reason"], "task_revoked")

    def test_per_task_state_is_bounded(self):
        """F9: sessions per token have a cap (the oldest goes), and an ended task leaves nothing growing."""
        token = self.mint()
        first = self.session(token)
        last = [self.session(token) for _ in range(server.MAX_SESSIONS)][-1]
        self.assertEqual(len(self.broker._sessions), server.MAX_SESSIONS)
        self.assertEqual(self.rpc(token, "gmail", "ping", session=first)[0], 404)
        self.assertEqual(self.rpc(token, "gmail", "ping", session=last)[0], 200)
        for i in range(server.MAX_SUMMARIES + 5):
            task = "t20261202174352-%08x" % i
            bearer = self.mint(task=task)
            self.tool(bearer, "gmail", "read_inbox", {}, stamp=task)
            self.assertTrue(self.sock("mint", RUNNER_UID, {"op": "revoke", "task_id": task})["ok"])
        self.broker.sweep()
        self.assertEqual(len(self.broker._slots), 0)
        self.assertLessEqual(len(self.broker._counts), server.MAX_SUMMARIES)
        summary = self.sock("mint", RUNNER_UID, {"op": "summary", "task_id": task})     # read at revoke (6)
        self.assertEqual(summary["calls"], {"allowed": 1})

    def test_revoke_is_confirmed_only_when_nothing_can_start(self):
        """Re-review 1: the runner's revoke answers ok only once no upstream start of the task is under way."""
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real = self.adapters

        def factory(entry, task_id):
            entered.set()
            release.wait(10)
            return real(entry, task_id)
        self.broker._adapter_factory = factory
        token = self.mint()
        calling = threading.Thread(target=self.tool, args=(token, "gmail", "read_inbox", {}), daemon=True)
        calling.start()
        self.assertTrue(entered.wait(5))
        request = {"op": "revoke", "task_id": TASK}
        for _ in range(2):          # a retry is not told otherwise
            self.assertEqual(self.sock("mint", RUNNER_UID, request),
                             {"ok": False, "reason": "upstream_cleanup_failed"})
        self.assertEqual(len(self.events_of("token_revoked")), 1)
        release.set()
        calling.join(5)
        self.assertTrue(self.sock("mint", RUNNER_UID, request)["ok"])
        self.assertEqual(real.sent, [])
        self.assertTrue(all(u.revoked for u in real.made))

    def test_ended_tasks_are_forgotten_and_stay_ended(self):
        """Re-review 3: one record of ended tasks, dropped with age; a dropped id is refused by its own date."""
        task = "t20261201110000-%08x"
        bearer = self.mint(task=task % 0)
        old = self.broker.tokens.verify(bearer, "relay", "127.0.0.1")
        for i in range(1, 6):
            self.mint(task=task % i)
        for i in range(6):
            self.sock("mint", RUNNER_UID, {"op": "revoke", "task_id": task % i})
        self.assertEqual(len(self.broker.ended), 6)
        self.clock.advance(3 * 86400)
        self.broker.sweep()
        self.assertEqual(len(self.broker.ended), 0)
        self.clock.wall_t -= 86400          # a clock set back brings none of them back
        for i in (0, 99):                   # ended, and never seen but as old
            got = self.sock("mint", RUNNER_UID, self.mint_request(task=task % i))
            self.assertFalse(got["ok"])
        self.clock.wall_t += 86400
        for i in (0, 99):
            self.assertEqual(self.sock("mint", RUNNER_UID, self.mint_request(task=task % i)),
                             {"ok": False, "reason": "task_revoked"})
        late = self.broker.policy.decide_call(old, "gmail", "read_inbox", {}, "0" * 32)
        self.assertEqual((late.decision, late.reason), ("denied", "token_revoked"))
        self.assertTrue(self.broker.tokens.ended(task % 0))
        with self.assertRaisesRegex(Exception, "task_revoked"):
            self.broker.pool.get("gmail", task % 0, lambda: self.fail("an upstream was made"))
        self.mint(task="t20261204110000-00000000")

    def test_taint_goes_with_the_task(self):
        """Re-review 3: the taint set is per task too; a result arriving after the end does not bring it back."""
        self.tool(self.mint(), "gmail", "read_inbox", {})
        self.sock("mint", RUNNER_UID, {"op": "revoke", "task_id": TASK})
        self.broker.policy.note_result(TASK, "gmail")
        self.assertEqual(len(self.broker.policy._tainted), 0)

    def test_a_long_approval_wait_still_gets_its_life(self):
        """Re-review 3: a task minted at the oldest age allowed keeps its whole life."""
        self.clock.advance(47 * 3600)
        token = self.mint(task="t20261201120000-00000001", life=6 * 3600)
        self.clock.advance(6 * 3600 - 60)
        self.broker.sweep()
        _, _, body = self.tool(token, "gmail", "read_inbox", {}, stamp="t20261201120000-00000001")
        self.assertEqual(body["result"]["content"][0]["text"], "done")

    def test_tailnet_health_says_nothing_else(self):
        """F10: exactly {"ok": bool}, whatever the request or the broker's state."""
        for method, kw in (("GET", {}), ("POST", {}), ("GET", dict(host="x")), ("GET", dict(headers=(("Origin", "x"),)))):
            _, _, body = self.http(method, "/health", listener="tailnet", **kw)
            self.assertEqual(set(body), {"ok"}, (method, kw))
        self.broker.close("audit_write_failed:append")
        _, _, body = self.http("GET", "/health", listener="tailnet")
        self.assertEqual(body, {"ok": False})

    def test_pending_survives_large_asks(self):
        """F3: two calls with 600 KB of arguments, then the owner's `pending` still answers."""
        token = self.mint()
        sid = self.session(token)
        for i in range(2):
            _, _, body = self.tool(token, "gmail", "draft", {"to": str(i), "body": "x" * 600000}, session=sid)
            self.assertIn("ask_too_large", body["result"]["content"][0]["text"])
        for i in range(18):
            self.tool(token, "gmail", "draft", {"to": str(i), "body": "x" * 60000}, session=sid)
        seen, after = 0, None
        while True:
            page = self.sock("owner", ADMIN_UID, dict({"op": "pending"}, **({"after": after} if after else {})))
            self.assertTrue(page["ok"], page)
            seen, after = seen + len(page["asks"]), page["next"]
            if after is None:
                break
        self.assertEqual(seen, 18)
        self.assertEqual(self.sock("owner", ADMIN_UID, {"op": "status"})["pending"], 18)


class Sockets(ServerBase):
    def test_child_socket_boundary(self):
        # the runner cannot approve or accept a rule; the admin cannot mint; the owner uid reaches neither
        for uid in (RUNNER_UID, OWNER_UID, 0):
            for op in ({"op": "approve", "ask_id": "0" * 32}, {"op": "rule_accept", "rule_id": "0" * 32},
                       {"op": "pending"}):
                self.assertEqual(self.sock("owner", uid, op), {"ok": False, "reason": "peer_uid_refused"})
        for uid in (ADMIN_UID, OWNER_UID):
            self.assertEqual(self.sock("mint", uid, self.mint_request()), {"ok": False, "reason": "peer_uid_refused"})
        self.assertEqual(self.events_of("token_minted"), [])

    def test_no_secret_release(self):
        for op in ("secret_get", "env_release", "secret_export", "secret_show"):
            self.assertEqual(self.sock("owner", ADMIN_UID, {"op": op}), {"ok": False, "reason": "unknown_op"})
            self.assertEqual(self.sock("mint", RUNNER_UID, {"op": op}), {"ok": False, "reason": "unknown_op"})
        for op in ({"op": "secret_list"}, {"op": "login_finish"}, {"op": "start_approve", "task_id": TASK}):
            self.assertEqual(self.sock("owner", ADMIN_UID, op)["reason"], "op_unavailable")
        token = self.mint()
        for listener in ("relay", "tailnet"):
            for method in ("GET", "POST"):
                for path in ("/secrets/gmail", "/env", "/mcp/gmail/env", "/secrets"):
                    status, _, body = self.http(method, path, {}, token=token, listener=listener)
                    self.assertEqual((status, body["reason"]), (404, "http_route_refused"))

    def test_rule_accept_through_the_owner_socket(self):
        self.broker.close()
        cfg = dict(CONFIG, outward_band_floor="R0")
        self.broker = self.make_broker(cfg)
        token = self.mint(servers=("notes",))
        for i in range(3):      # notes is not confirm: always, so a rule covers its declared target (5.6)
            self.tool(token, "notes", "publish", {"page": "C1", "text": str(i)})
        for i in range(3):
            self.approve_pending()
        pending = self.sock("owner", ADMIN_UID, {"op": "pending"})
        rule_id = pending["suggestions"][0]["rule_id"]
        self.assertEqual(self.sock("owner", RUNNER_UID, {"op": "rule_accept", "rule_id": rule_id})["reason"],
                         "peer_uid_refused")
        self.assertTrue(self.sock("owner", ADMIN_UID, {"op": "rule_accept", "rule_id": rule_id})["ok"])
        self.assertEqual(len(self.sock("owner", ADMIN_UID, {"op": "rule_list"})["rules"]), 1)
        _, _, body = self.tool(token, "notes", "publish", {"page": "C1", "text": "free"})
        self.assertEqual(body["result"]["content"][0]["text"], "done")
        self.assertTrue(self.sock("owner", ADMIN_UID, {"op": "rule_remove", "rule_id": rule_id})["ok"])
        self.assertEqual(self.sock("owner", ADMIN_UID, {"op": "rule_remove", "rule_id": rule_id})["reason"],
                         "rule_not_found")

    def test_owner_ops_and_status(self):
        self.assertEqual(self.sock("owner", ADMIN_UID, {"op": "approve", "ask_id": "0" * 32})["reason"],
                         "ask_not_found")
        self.assertEqual(self.sock("owner", ADMIN_UID, {"op": "deny", "ask_id": "0" * 32})["reason"],
                         "ask_not_found")
        verify = self.sock("owner", ADMIN_UID, {"op": "audit_verify"})
        self.assertEqual(verify["exit_code"], 0)
        status = self.sock("owner", ADMIN_UID, {"op": "status"})
        self.assertEqual(status["ok"], True)
        self.assertEqual(self.sock("mint", RUNNER_UID, {"op": "health"})["ok"], True)


class Tailnet(ServerBase):
    def test_tailnet_task_boundary(self):
        tail = self.mint(task=TASK2, listener="tailnet", peer_ip=PEER_IP)
        relay = self.mint()
        msg = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
        status, headers, _ = self.http("POST", "/mcp/gmail", msg, token=tail, listener="tailnet")
        self.assertEqual(status, 200)
        sid = headers["Mcp-Session-Id"]
        status, _, body = self.rpc(tail, "gmail", "tools/call", {"name": "read_inbox", "arguments": {}},
                                   listener="tailnet", session=sid,
                                   headers=(("x-cortados-task", TASK), ("X-Forwarded-For", "100.90.9.9"),
                                            ("Forwarded", "for=1.2.3.4"), ("X-Real-IP", "100.90.9.9")))
        self.assertEqual(status, 200, body)
        self.assertEqual(self.adapters.calls(), [("gmail", TASK2, "read_inbox", {})])
        self.assertEqual({u.task_id for u in self.adapters.made}, {TASK2})
        self.assertEqual(self.events_of("call_decision", decision="allowed")[-1]["task_id"], TASK2)
        self.assertEqual(self.events_of("call_decision", decision="allowed")[-1]["peer_ip"], PEER_IP)
        cases = ((dict(token=tail, path="/mcp/slack"), 404, "server_out_of_scope"),
                 (dict(token=tail, peer="100.90.1.3"), 403, "peer_ip_mismatch"),
                 (dict(token=relay), 403, "listener_kind_mismatch"),
                 (dict(token=tail, host="air.tail1234.ts.net:8435"), 421, "host_header_refused"),
                 (dict(token=tail, host="100.101.102.104:8435"), 421, "host_header_refused"),
                 (dict(token=tail, host=""), 421, "host_header_refused"),
                 (dict(token=tail, headers=(("Origin", "https://evil.example"),)), 403, "origin_refused"))
        for kw, code, reason in cases:
            with self.subTest(kw=kw):
                path = kw.pop("path", "/mcp/gmail")
                status, _, body = self.http("POST", path, msg, listener="tailnet", **kw)
                self.assertEqual((status, body["reason"]), (code, reason))
        denied = self.events_of("call_decision", reason="peer_ip_mismatch")
        self.assertEqual(denied[-1]["peer_ip"], "100.90.1.3")
        status, _, body = self.http("POST", "/mcp/gmail", msg, token=tail, stamp=TASK2)    # tailnet token on relay
        self.assertEqual((status, body["reason"]), (403, "listener_kind_mismatch"))
        for path in ("/mint", "/admin", "/owner", "/rules", "/secrets", "/login", "/status", "/v1/messages",
                     "/health/x", "/mcp", "/mcp/", "/mcp/gmail/x"):
            for listener in ("relay", "tailnet"):
                with self.subTest(path=path, listener=listener):
                    status, _, body = self.http("POST", path, msg, token=tail, listener=listener)
                    self.assertEqual((status, body["reason"]), (404, "http_route_refused"))
        status, _, body = self.http("GET", "/health", listener="tailnet")
        self.assertEqual((status, body), (200, {"ok": True}))
        self.clock.advance(7200)
        status, _, body = self.http("POST", "/mcp/gmail", msg, token=tail, listener="tailnet")
        self.assertEqual((status, body["reason"]), (401, "token_expired"))

    def test_bind_validation(self):
        for bind in ("0.0.0.0", "::", "[::]", "", "localhost", "air.tail1234.ts.net", "192.168.1.5", "127.0.0.1",
                     "fe80::1", "8.8.8.8", "100.128.0.1", None, 7):
            with self.subTest(bind=bind), self.assertRaises(server.BrokerError) as caught:
                server.load_config({"listeners": {"relay": {"port": 8435},
                                                  "tailnet": {"enabled": True, "bind": bind, "port": 8435}}})
            self.assertEqual(caught.exception.reason, "tailnet_bind_invalid")
        ok = server.load_config({"listeners": {"relay": {"port": 8435},
                                               "tailnet": {"enabled": True, "bind": "fd7a:115c:a1e0::5", "port": 8435}}})
        self.assertEqual(ok.tailnet_host, "[fd7a:115c:a1e0::5]:8435")
        off = server.load_config({"listeners": {"relay": {"port": 8435}}})
        self.assertFalse(off.tailnet_enabled)

    def test_config_refusals(self):
        for bad, reason in ((None, "config_invalid:config"), ({}, "config_invalid:listeners"),
                            ({"listeners": {"relay": {"port": 8435}}, "extra": 1}, "config_invalid:extra"),
                            ({"listeners": {"relay": {"port": 0}}}, "config_invalid:listeners"),
                            ({"listeners": {"relay": {"port": 8435}}, "rules": {"suggest_after": 1}},
                             "config_invalid:rules"),
                            ({"listeners": {"relay": {"port": 8435}}, "outward_band_floor": "R7"},
                             "config_invalid:outward_band_floor")):
            with self.subTest(bad=bad), self.assertRaises(server.BrokerError) as caught:
                server.load_config(bad)
            self.assertEqual(caught.exception.reason, reason)

    def test_tailnet_mint_while_disabled(self):
        self.broker.close()
        self.broker = self.make_broker({"listeners": {"relay": {"port": 8435}}})
        got = self.sock("mint", RUNNER_UID, self.mint_request(listener="tailnet", peer_ip=PEER_IP))
        self.assertEqual(got, {"ok": False, "reason": "tailnet_disabled"})
        got = self.sock("mint", RUNNER_UID, self.mint_request(listener="tailnet"))
        self.assertEqual(got, {"ok": False, "reason": "peer_ip_invalid"})
        status, _, body = self.http("GET", "/health", listener="tailnet")
        self.assertEqual(status, 404)


class Daemon(Stage2cBase):
    def setUp(self):
        super().setUp()
        self.kill(self.log)     # the daemon starts its own log

    def start_daemon(self, config=CONFIG, man=None, **kw):
        options = dict(env=self.env, config=config, manifest=man if man is not None else manifest(),
                       adapter_factory=FakeAdapters(), runner_uid=RUNNER_UID, admin_uid=ADMIN_UID, broker_uid=0,
                       state_dir=self.state, bind_sockets=False, exit_fn=lambda reason: None)
        options.update(kw)
        daemon = server.Daemon(**options)
        self.addCleanup(daemon.stop)
        return daemon

    def test_refuses_before_writing_anything(self):
        before = len(self.records())
        bad_manifest = manifest()
        del bad_manifest["servers"][0]["confirm"]
        cases = ((dict(man=bad_manifest), "confirm_required:gmail"),
                 (dict(config={"listeners": {"relay": {"port": 8435},
                                             "tailnet": {"enabled": True, "bind": "0.0.0.0", "port": 8435}}}),
                  "tailnet_bind_invalid"),
                 (dict(config=None), "config_invalid:config"),
                 (dict(man=None, manifest=None), "manifest_invalid"))
        for kw, reason in cases:
            with self.subTest(reason), self.assertRaises(server.BrokerError) as caught:
                self.start_daemon(**kw).start()
            self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(len(self.records()), before)

    def test_audit_not_usable_refuses_to_serve(self):
        self.fresh()            # no audit state at all: never installed
        daemon = self.start_daemon(listener_factory=lambda *a: self.fail("bound before the audit start sequence"))
        with self.assertRaises(server.BrokerError) as caught:
            daemon.start()
        self.assertEqual(caught.exception.reason, "audit_not_initialized")
        self.assertEqual((daemon.listeners, daemon.sockets), ([], []))
        self.init()
        held = self.start()     # another daemon holds the audit lock
        with self.assertRaises(server.BrokerError) as caught:
            self.start_daemon(listener_factory=lambda *a: self.fail("bound")).start()
        self.assertEqual(caught.exception.reason, "audit_locked")
        self.kill(held)

    def test_tailnet_bind_unavailable(self):
        def factory(kind, host, port, handler):
            if kind == "tailnet":
                raise OSError(errno.EADDRNOTAVAIL, "CANARY")
            return server.make_listener(kind, "127.0.0.1", 0, handler)
        daemon = self.start_daemon(listener_factory=factory)
        with self.assertRaises(server.BrokerError) as caught:
            daemon.start()
        self.assertEqual(caught.exception.reason, "tailnet_bind_unavailable")
        self.assertEqual(daemon.listeners, [])

    def test_real_relay_listener(self):
        def factory(kind, host, port, handler):
            return server.make_listener(kind, "127.0.0.1", 0, handler)
        daemon = self.start_daemon(config={"listeners": {"relay": {"port": 8435}}}, listener_factory=factory)
        daemon.start()
        self.assertEqual(self.events()[-1], "broker_recovered")
        port = daemon.listeners[0].server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/health", headers={"Host": "127.0.0.1:%d" % port})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertTrue(json.loads(resp.read())["ok"])
        conn.request("GET", "/secrets", headers={"Host": "127.0.0.1:%d" % port})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 404)
        resp.read()
        conn.close()

    def test_unread_body_closes_the_connection(self):
        """F7: what a refusal left unread is never taken for the next request."""
        def factory(kind, host, port, handler):
            return server.make_listener(kind, "127.0.0.1", 0, handler)
        daemon = self.start_daemon(config={"listeners": {"relay": {"port": 8435}}}, listener_factory=factory)
        daemon.start()
        port = daemon.listeners[0].server_address[1]
        smuggled = b"GET /health HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n" % port
        for framing in (b"Content-Length: 2000000", b"Content-Length: x", b"Content-Length: \xb2",
                        b"Transfer-Encoding: chunked", b"Content-Length: 0\r\nContent-Length: 9"):
            with self.subTest(framing), socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
                conn.sendall(b"POST /mcp/gmail HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n" % port + framing + b"\r\n\r\n"
                             + smuggled)
                data = b""
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                self.assertEqual(data.count(b"HTTP/1.1 "), 1, data)
                self.assertNotIn(b" 200 ", data)
                self.assertNotIn(b" 500 ", data)

    def test_any_verb_is_audited_and_a_stop_writes_the_counts(self):
        def factory(kind, host, port, handler):
            return server.make_listener(kind, "127.0.0.1", 0, handler)
        daemon = self.start_daemon(config={"listeners": {"relay": {"port": 8435}}}, listener_factory=factory)
        daemon.start()
        port = daemon.listeners[0].server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("PROPFIND", "/mcp/gmail")
        resp = conn.getresponse()
        self.assertEqual((resp.status, json.loads(resp.read())["reason"]), (405, "method_refused"))
        self.assertEqual(len(self.events_of("call_decision", reason="method_refused")), 1)
        for _ in range(70):
            conn.request("POST", "/mcp/gmail", b"{}")
            conn.getresponse().read()
        daemon.stop()
        lines = self.events_of("refusals_suppressed")
        self.assertEqual([r["decision"] for r in lines], ["closed", "counting"])
        self.assertEqual(sum(r["count"] for r in lines) + len(self.events_of("call_decision")), 71)
        self.assertEqual(self.events()[-1], "broker_stop")

    def test_audit_failure_closes_every_listener(self):
        def factory(kind, host, port, handler):
            return server.make_listener(kind, "127.0.0.1", 0, handler)
        exits = []
        daemon = self.start_daemon(config={"listeners": {"relay": {"port": 8435}}}, listener_factory=factory,
                                   exit_fn=exits.append)
        daemon.start()
        self.fs.fail_point("append.fsync", eio())
        with self.assertRaises(audit.AuditError):
            daemon.broker.tokens.mint(self.mint_request(), {"role": "runner", "uid": RUNNER_UID})
        self.assertEqual(exits, ["audit_write_failed:append"])
        self.assertEqual(daemon.listeners, [])


if __name__ == "__main__":
    unittest.main()
