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
        token = self.mint(servers=("slack",))
        for i in range(3):      # three asks before any result: a run tainted by a result never counts (5.6)
            self.tool(token, "slack", "post_message", {"channel": "C1", "text": str(i)})
        for i in range(3):
            self.approve_pending()
        pending = self.sock("owner", ADMIN_UID, {"op": "pending"})
        rule_id = pending["suggestions"][0]["rule_id"]
        self.assertEqual(self.sock("owner", RUNNER_UID, {"op": "rule_accept", "rule_id": rule_id})["reason"],
                         "peer_uid_refused")
        self.assertTrue(self.sock("owner", ADMIN_UID, {"op": "rule_accept", "rule_id": rule_id})["ok"])
        self.assertEqual(len(self.sock("owner", ADMIN_UID, {"op": "rule_list"})["rules"]), 1)
        _, _, body = self.tool(token, "slack", "post_message", {"channel": "C1", "text": "free"})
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
