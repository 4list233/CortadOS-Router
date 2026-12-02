"""The stdio route_task MCP server: protocol handshake, tool listing, and the delegation call against a fake provider.
No network — route_task takes a urlopen stand-in."""
import io
import json
import unittest
import unittest.mock

from cortados_router import subagent_mcp as m


class FakeResp:
    def __init__(self, obj):
        self._b = json.dumps(obj).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._b


def ok_provider(obj):
    def _open(req, timeout=None):
        return FakeResp(obj)
    return _open


class IsolatedChildEnvironment(unittest.TestCase):
    def setUp(self):
        # #142: only deliberate per-test child claims should apply, not the runner's identity.
        clean = {k: v for k, v in os.environ.items() if k not in (
            "CORTADOS_CHILD_TASK", "CORTADOS_TASK_ID", "CORTADOS_TASK_DEPTH", "CORTADOS_TASK_DELEGATE",
            "CORTADOS_WHOLE_SESSION", "CORTADOS_DELEGATE_BUDGET", "CORTADOS_PARENT_TASK_ID")}
        patch = unittest.mock.patch.dict(os.environ, clean, clear=True)
        patch.start()
        self.addCleanup(patch.stop)


class RouteTaskTests(IsolatedChildEnvironment):
    def test_refused_inside_a_child_task(self):
        from cortados_router import child_tasks
        self.assertEqual(m.NESTED_ENV, child_tasks.NESTED_ENV)
        def _never(*a, **k):
            raise AssertionError("a child must not reach the provider")
        with unittest.mock.patch.dict("os.environ", {m.NESTED_ENV: "1"}):
            r = m.route_task("http://x:8432", "tok-test-0001", "do a thing", urlopen=_never)
        self.assertTrue(r["isError"])
        self.assertIn("child task", r["content"][0]["text"])

    def test_returns_the_routed_models_text(self):
        prov = ok_provider({"type": "message", "model": "gpt-6.1-sol",
                            "content": [{"type": "text", "text": "the answer"}]})
        r = m.route_task("http://x:8432", "tok-test-0001", "do a thing", urlopen=prov)
        self.assertNotIn("isError", r)
        self.assertEqual(r["content"][0]["text"], "the answer\n\n[cortados: S1 → gpt-6.1-sol]")   # trailing model line
        self.assertEqual(r["_meta"]["cortados/routed_model"], "gpt-6.1-sol")

    def test_posts_cortados_model_and_token(self):
        seen = {}

        def _open(req, timeout=None):
            seen["url"] = req.full_url
            seen["token"] = req.headers.get("X-api-key")
            seen["body"] = json.loads(req.data)
            return FakeResp({"content": [{"type": "text", "text": "ok"}]})
        m.route_task("http://host:8432/", "secret-test-0001", "task text", context="extra", urlopen=_open)
        self.assertEqual(seen["url"], "http://host:8432/v1/messages")
        self.assertEqual(seen["token"], "secret-test-0001")
        self.assertEqual(seen["body"]["model"], "cortados")
        self.assertIn("task text", seen["body"]["messages"][0]["content"][0]["text"])
        self.assertIn("extra", seen["body"]["messages"][0]["content"][0]["text"])

    def test_route_task_is_attributed_to_its_session(self):
        # #127: the session's Office tag (the start_task origin and the pulse pane's tag) and the via marker; no salt or
        # no session id: no session header, never a guessed one; a named client (the bot) is not a session
        import os
        import tempfile
        from cortados_router.provider import office
        self.assertEqual(m.VIA_HEADER, office.VIA_HEADER)
        self.assertIn("route_task", office.VIA_VALUES)
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d, True)
        salt_file = os.path.join(d, "office-salt")
        sid = "11111111-2222-3333-4444-555555555555"
        env = {m.OFFICE_SALT_ENV: salt_file, m.SESSION_ID_ENV: sid, "HOME": d}
        seen = []

        def _open(req, timeout=None):
            seen.append({k.lower(): v for k, v in req.header_items()})
            return FakeResp({"content": [{"type": "text", "text": "ok"}]})
        with unittest.mock.patch.dict("os.environ", env, clear=True):
            m.route_task("http://h:8432", "secret-test-0001", "t", urlopen=_open)           # no salt file yet
            with open(salt_file, "w") as f:
                f.write("0123456789abcdef0123456789abcdef\n")
            m.route_task("http://h:8432", "secret-test-0001", "t", urlopen=_open)
            m.route_task("http://h:8432", "secret-test-0001", "t", urlopen=_open, client="grokbot")
        self.assertEqual([h.get("x-cortados-via") for h in seen], ["route_task"] * 3)
        self.assertNotIn("x-cortados-session", seen[0])
        self.assertEqual(seen[1]["x-cortados-session"], m.origin_tag("0123456789abcdef0123456789abcdef", sid))
        self.assertEqual(seen[1]["x-cortados-session"], m.origin_identity(env)["session"])    # = start_task's origin
        self.assertNotIn("x-cortados-session", seen[2])
        self.assertNotIn(sid, json.dumps(seen))

    def test_model_pin(self):
        from cortados_router.provider import routing
        seen = []

        def _open(req, timeout=None):
            seen.append(json.loads(req.data)["model"])
            return FakeResp({"model": "claude-opus-backend", "content": [{"type": "text", "text": "ok"}]})
        for given, want in ((None, "cortados"), ("cortados", "cortados"), ("opus", "sub/" + routing.SUB_ALIASES["opus"]),
                            ("gpt-6.1-sol", "sub/gpt-6.1-sol"), ("sub/claude-x-1", "sub/claude-x-1"),
                            # friendly names travel as one dashed token; the provider's resolver reads them
                            ("GPT 6.1", "sub/gpt-6.1"), ("ollama 27b  q3km", "sub/ollama-27b-q3km")):
            r = m.route_task("http://h:8432", "secret-test-0001", "t", urlopen=_open, model=given)
            self.assertNotIn("isError", r, given)
            self.assertEqual(seen[-1], want, given)
            self.assertEqual(r["_meta"]["cortados/requested_model"], want)
            self.assertEqual(r["_meta"]["cortados/routed_model"], "claude-opus-backend")
        n = len(seen)
        for bad in ("../etc", "has space!", "x" * 90, 5, "   "):
            r = m.route_task("http://h:8432", "secret-test-0001", "t", urlopen=_open, model=bad)
            self.assertTrue(r.get("isError"), bad)
        self.assertEqual(len(seen), n, "an invalid model is refused before any request")

    def test_model_pin_via_tools_call_and_shared_validation(self):
        from cortados_router import child_tasks as ct
        real = m.route_task
        seen = []

        def spy(*a, **kw):                      # no network: the fake provider is passed explicitly
            seen.append(kw.get("model"))
            return real(*a, urlopen=ok_provider({"content": [{"type": "text", "text": "ok"}]}), model=kw.get("model"))
        with unittest.mock.patch.object(m, "route_task", spy):
            r = m.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                          "params": {"name": "route_task", "arguments": {"task": "t", "model": "fable"}}},
                         {"url": "http://h:8432", "token": "secret-test-0001"})
        self.assertNotIn("isError", r["result"])
        self.assertEqual(seen, ["fable"])
        self.assertEqual(r["result"]["_meta"]["cortados/requested_model"], ct.pin_model("fable"))
        schema = [t for t in m.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, {})["result"]["tools"]
                  if t["name"] == "route_task"][0]["inputSchema"]["properties"]
        self.assertIn("model", schema)

    def test_reveal_header_and_trailer(self):
        seen = []

        def _open(req, timeout=None):
            seen.append(req.headers.get("X-cortados-reveal"))
            return FakeResp({"model": "claude-haiku-4-5-20251001 · 92% left",
                             "content": [{"type": "text", "text": "hi"}]})
        r = m.route_task("http://h:8432", "secret-test-0001", "t", urlopen=_open)
        self.assertEqual(seen[-1], "1")
        self.assertTrue(r["content"][0]["text"].endswith("[cortados: S1 → claude-haiku-4-5-20251001 · 92% left]"))
        r = m.route_task("http://h:8432", "secret-test-0001", "t", urlopen=_open, model="haiku")
        self.assertEqual(seen[-1], "1")
        self.assertTrue(r["content"][0]["text"].endswith("[cortados: claude-haiku-4-5-20251001 · 92% left]"))

    def test_empty_task_is_an_error(self):
        self.assertTrue(m.route_task("http://x", "t-test-0001", "   ", urlopen=ok_provider({}))["isError"])

    def test_unconfigured_is_an_error(self):
        self.assertTrue(m.route_task("", "", "task", urlopen=ok_provider({}))["isError"])

    def test_provider_error_payload_surfaces(self):
        prov = ok_provider({"type": "error", "error": {"message": "S1 unavailable; no Codex lane"}})
        r = m.route_task("http://x", "t-test-0001", "task", urlopen=prov)
        self.assertTrue(r["isError"])
        self.assertIn("S1 unavailable", r["content"][0]["text"])

    def test_unreachable_provider_is_an_error(self):
        def _boom(req, timeout=None):
            raise OSError("connection refused")
        r = m.route_task("http://x", "t-test-0001", "task", urlopen=_boom)
        self.assertTrue(r["isError"])
        self.assertIn("could not reach", r["content"][0]["text"])


class ProtocolTests(IsolatedChildEnvironment):
    CFG = {"url": "http://x:8432", "token": "t-test-0001"}

    def test_initialize_lists_capabilities(self):
        r = m.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, self.CFG)
        self.assertEqual(r["result"]["serverInfo"]["name"], "cortados-route")
        self.assertIn("tools", r["result"]["capabilities"])

    def test_start_task_schema_explains_modes_and_allowed_tools(self):
        # #140: each mode in a line, unset (auto) recommended, and what allowed_tools does
        [start] = [t for t in m.CHILD_TOOLS if t["name"] == "start_task"]
        props = start["inputSchema"]["properties"]
        mode = props["permission_mode"]["description"]
        self.assertTrue(mode.startswith("Leave unset (recommended): auto."), mode)
        for name in m._MODES:
            self.assertIn(name + ":", mode)
        self.assertIn("refused with no allowed_tools", mode)
        tools = props["allowed_tools"]["description"]
        self.assertIn("run without approval in any permission_mode", tools)
        self.assertIn("required for acceptEdits, manual and dontAsk", tools)
        # #166: what happens when the classifier itself is down, or gives a policy verdict
        self.assertIn("classifier itself is unavailable", mode)
        self.assertIn("`blocked`", mode)
        self.assertIn("blocked_by", mode)
        self.assertIn("needs_owner", mode)
        self.assertIn("1 failed/cancelled/blocked/stalled", start["description"])
        [status] = [t for t in m.CHILD_TOOLS if t["name"] == "task_status"]
        self.assertIn("running/succeeded/failed/cancelled/blocked", status["description"])
        self.assertIn("denials", status["description"])
        self.assertIn("owner_actions", status["description"])

    def test_start_task_schema_offers_requeue_and_the_texts_mention_the_wait(self):
        """#166 stage C (§4.4, §6): `requeue: false` is the per-start opt-out of the runner's automatic re-queue (default
        on); the watch_command and task_status texts say a re-queued task may take ~25 min longer and shows a phase."""
        [start] = [t for t in m.CHILD_TOOLS if t["name"] == "start_task"]
        prop = start["inputSchema"]["properties"]["requeue"]
        self.assertEqual(prop["type"], "boolean")
        self.assertIn("default", prop["description"])
        self.assertIn("classifier", prop["description"])
        self.assertIn("re-queue", start["description"])
        self.assertIn("25 min", start["description"])
        [status] = [t for t in m.CHILD_TOOLS if t["name"] == "task_status"]
        self.assertIn("requeue", status["description"])
        self.assertIn("phase", status["description"])

    def test_tools_list_has_route_task(self):
        r = m.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, self.CFG)
        names = [t["name"] for t in r["result"]["tools"]]
        self.assertEqual(names[0], "route_task")             # child-task tools follow (tests/test_child_tasks.py)
        self.assertIn("task", r["result"]["tools"][0]["inputSchema"]["required"])

    def test_notification_gets_no_reply(self):
        self.assertIsNone(m.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, self.CFG))

    def test_unknown_method_is_a_jsonrpc_error(self):
        r = m.handle({"jsonrpc": "2.0", "id": 3, "method": "resources/list"}, self.CFG)
        self.assertEqual(r["error"]["code"], -32601)

    def test_tools_call_unknown_tool(self):
        r = m.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "nope"}}, self.CFG)
        self.assertTrue(r["result"]["isError"])

    def call(self, name, **args):
        return m.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                         "params": {"name": name, "arguments": args}}, self.CFG)["result"]

    def test_start_task_with_model_is_refused_and_points_to_orchestrator(self):
        # #120: `model` used to be ignored, so a call meant to pin a reviewer ran routed.
        with unittest.mock.patch.object(m, "call_child_tool", side_effect=AssertionError("must not run")):
            r = self.call("start_task", task="review", model="gpt-6.1-sol")
        text = r["content"][0]["text"]
        self.assertTrue(r["isError"])
        self.assertIn("unknown argument 'model'", text)
        self.assertIn("nothing was run", text)
        self.assertIn("orchestrator", text)
        self.assertIn("Valid arguments: acceptance, acceptance_paths, allowed_tools, branch,", text)

    def test_every_tool_refuses_an_unknown_argument_and_names_it(self):
        tools = m.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/list"}, self.CFG)["result"]["tools"]
        with unittest.mock.patch.object(m, "call_child_tool", side_effect=AssertionError("must not run")), \
                unittest.mock.patch.object(m, "route_task", side_effect=AssertionError("must not run")), \
                unittest.mock.patch.object(m, "local_switch", side_effect=AssertionError("must not run")):
            for t in tools:
                with self.subTest(tool=t["name"]):
                    r = self.call(t["name"], bogus_arg=1, zzz=2)
                    self.assertTrue(r["isError"])
                    self.assertIn(f"{t['name']}: unknown arguments 'bogus_arg', 'zzz'", r["content"][0]["text"])

    def test_declared_arguments_still_pass(self):
        seen = []
        with unittest.mock.patch.object(m, "route_task", side_effect=lambda *a, **k: seen.append(k) or {"content": []}):
            r = self.call("route_task", task="t", context="c", max_tokens=5, model="opus", local="prefer")
        self.assertNotIn("isError", r)
        self.assertEqual(seen, [{"model": "opus", "local": "prefer"}])


if __name__ == "__main__":
    unittest.main()


import http.client
import threading
import time


class RobustnessTests(IsolatedChildEnvironment):
    CFG = {"url": "http://x:8432", "token": "t-test-0001"}

    def test_truncated_response_is_an_error_not_a_crash(self):
        class Trunc:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): raise http.client.IncompleteRead(b"partial")
        r = m.route_task("http://x", "t-test-0001", "task", urlopen=lambda req, timeout=None: Trunc())
        self.assertTrue(r["isError"])
        self.assertIn("could not reach", r["content"][0]["text"])

    def test_non_dict_message_is_dropped(self):
        self.assertIsNone(m.handle(123, self.CFG))
        self.assertIsNone(m.handle("oops", self.CFG))

    def test_string_arguments_do_not_crash(self):
        r = m.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "route_task", "arguments": "oops"}}, self.CFG)
        self.assertTrue(r["result"]["isError"])          # empty task → error, but no AttributeError

    def test_non_string_method_is_invalid_request(self):
        r = m.handle({"jsonrpc": "2.0", "id": 2, "method": 5}, self.CFG)
        self.assertEqual(r["error"]["code"], -32600)

    def test_initialize_rejects_unsupported_version(self):
        r = m.handle({"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}, self.CFG)
        self.assertEqual(r["result"]["protocolVersion"], m.PROTOCOL)   # not echoed; we don't implement batching
        r2 = m.handle({"jsonrpc": "2.0", "id": 4, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}, self.CFG)
        self.assertEqual(r2["result"]["protocolVersion"], "2025-06-18")


class ResponsivenessTests(IsolatedChildEnvironment):
    def test_ping_is_answered_while_a_slow_call_is_blocked(self):
        gate = threading.Event()
        orig = m.route_task
        m.route_task = lambda *a, **k: (gate.wait(5), {"content": [{"type": "text", "text": "done"}]})[1]
        out, lock = [], threading.Lock()

        def write(reply):
            with lock:
                out.append(reply)
        try:
            m._dispatch({"jsonrpc": "2.0", "id": "call", "method": "tools/call",
                         "params": {"name": "route_task", "arguments": {"task": "slow"}}}, {"url": "u", "token": "t-test-0001"}, write)
            time.sleep(0.05)
            m._dispatch({"jsonrpc": "2.0", "id": "p", "method": "ping"}, {"url": "u", "token": "t-test-0001"}, write)
            deadline = time.time() + 2
            while not any(r["id"] == "p" for r in out) and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(any(r["id"] == "p" for r in out))            # ping answered...
            self.assertFalse(any(r["id"] == "call" for r in out))        # ...while the call is still blocked
            gate.set()
            deadline = time.time() + 2
            while not any(r["id"] == "call" for r in out) and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(any(r["id"] == "call" for r in out))         # call completes after unblocking
        finally:
            m.route_task = orig
            gate.set()


import os
import shutil
import subprocess
import tempfile
import sys
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1] / "cortados_router" / "subagent_mcp.py"


class TokenSafetyTests(IsolatedChildEnvironment):
    def test_error_text_never_contains_the_token(self):
        tok = "synthetic-review-secret"

        def _boom(req, timeout=None):
            raise ValueError(f"Invalid header value {tok!r}")       # mimics urllib's header-validation error
        r = m.route_task("http://x", tok, "task", urlopen=_boom)
        self.assertTrue(r["isError"])
        self.assertNotIn(tok, r["content"][0]["text"])
        self.assertIn("***", r["content"][0]["text"])

    def test_a_short_token_is_refused_not_sent(self):
        # too short to be a provider token: refused before any request, so it can neither leak nor mangle the scrub
        sent = []
        r = m.route_task("http://x", "abc123", "task", urlopen=lambda req, timeout=None: sent.append(req))
        self.assertTrue(r["isError"])
        self.assertIn("shorter than", r["content"][0]["text"])
        self.assertNotIn("abc123", r["content"][0]["text"])
        self.assertEqual(sent, [])

    def test_a_structured_error_payload_is_never_formatted_into_the_result(self):
        # repr/str escaping (backslashes) would carry the token in a form the scrub no longer matches
        tok = "tok\\with\\backslashes-0001"
        for payload in ({"error": {"message": {"nested": tok}}}, {"type": "error", "error": [tok]}, [tok]):
            r = m.route_task("http://x", tok, "task", urlopen=ok_provider(payload))
            self.assertTrue(r["isError"])
            text = r["content"][0]["text"]
            self.assertIn("unexpected provider response", text)
            self.assertNotIn("backslashes", text)

    def test_a_structured_http_error_message_is_dropped_not_formatted(self):
        tok = "tok\\with\\backslash-0001"
        r = m.route_task("http://x", tok, "task", urlopen=self._http_error(["leak " + tok]))
        text = r["content"][0]["text"]
        self.assertIn("HTTP 401", text)
        self.assertNotIn("backslash", text)

    def test_the_success_path_scrubs_an_echoed_token(self):
        tok = "tok-success-echo-0001"
        r = m.route_task("http://x", tok, "task", urlopen=ok_provider(
            {"model": "m " + tok, "content": [{"type": "text", "text": "the key is " + tok}]}))
        self.assertNotIn(tok, r["content"][0]["text"])
        self.assertNotIn(tok, r["_meta"]["cortados/routed_model"])

    def test_a_non_string_model_is_not_repr_d_into_meta(self):
        tok = "tok\\back-slash-0001"
        r = m.route_task("http://x", tok, "task", urlopen=ok_provider({"model": [tok], "content": [{"type": "text", "text": "ok"}]}))
        self.assertEqual(r["_meta"]["cortados/routed_model"], "?")

    def test_a_non_ascii_token_is_refused_before_any_request(self):
        sent = []
        r = m.route_task("http://x", "tok-\u00e9-unicode-0001", "task", urlopen=lambda req, timeout=None: sent.append(req))
        self.assertIn("printable ASCII", r["content"][0]["text"])
        self.assertNotIn("unicode", r["content"][0]["text"])
        self.assertEqual(sent, [])

    def test_an_internal_error_reply_names_only_the_exception_type(self):
        out = []
        keep = m.handle
        m.handle = lambda msg, cfg: (_ for _ in ()).throw(RuntimeError("secret-config-detail"))
        try:
            m._dispatch({"jsonrpc": "2.0", "id": 1, "method": "ping"}, {}, out.append)
            import time
            for _ in range(100):
                if out:
                    break
                time.sleep(0.01)
        finally:
            m.handle = keep
        self.assertEqual(out[0]["error"]["message"], "internal error (RuntimeError)")

    def test_token_whitespace_is_stripped_from_the_header(self):
        seen = {}

        def _open(req, timeout=None):
            seen["token"] = req.headers.get("X-api-key")
            return FakeResp({"content": [{"type": "text", "text": "ok"}]})
        m.route_task("http://x", "tok-test-0001\n", "task", urlopen=_open)
        self.assertEqual(seen["token"], "tok-test-0001")

    @staticmethod
    def _http_error(message):
        import urllib.error

        def _open(req, timeout=None):
            body = io.BytesIO(json.dumps({"type": "error", "error": {"message": message}}).encode())
            raise urllib.error.HTTPError("http://x/v1/messages", 401, "Unauthorized", {}, body)
        return _open

    def _assert_no_token_trace(self, text, tok):
        # Neither the whole token nor any 8+-char prefix of it may surface (a prefix is what a bad cut leaks).
        self.assertNotIn(tok, text)
        for k in range(8, len(tok) + 1):
            self.assertNotIn(tok[:k], text, f"token prefix of length {k} leaked")

    def test_http_error_body_with_the_token_is_scrubbed(self):
        tok = "synthetic-provider-secret-0123456789"
        r = m.route_task("http://x", tok, "task", urlopen=self._http_error(f"bad key {tok} rejected"))
        self.assertTrue(r["isError"])
        text = r["content"][0]["text"]
        self.assertIn("HTTP 401", text)
        self.assertIn("***", text)
        self._assert_no_token_trace(text, tok)

    def test_http_error_token_straddling_the_300_char_cut_is_not_leaked(self):
        tok = "synthetic-provider-secret-0123456789"
        msg = "x" * 290 + tok + " trailing"          # the token spans chars 290..325, across the 300-char cut
        r = m.route_task("http://x", tok, "task", urlopen=self._http_error(msg))
        self.assertTrue(r["isError"])
        self._assert_no_token_trace(r["content"][0]["text"], tok)

    def test_routing_error_message_with_the_token_is_scrubbed(self):
        tok = "synthetic-provider-secret-0123456789"
        prov = ok_provider({"type": "error", "error": {"message": f"lane refused key {tok}"}})
        r = m.route_task("http://x", tok, "task", urlopen=prov)
        self.assertTrue(r["isError"])
        text = r["content"][0]["text"]
        self.assertIn("routing error", text)
        self.assertIn("***", text)
        self._assert_no_token_trace(text, tok)

    def test_routing_error_payload_without_a_message_is_scrubbed(self):
        tok = "synthetic-provider-secret-0123456789"
        r = m.route_task("http://x", tok, "task", urlopen=ok_provider(["echo", tok]))   # non-dict payload, echoed raw
        self.assertTrue(r["isError"])
        self._assert_no_token_trace(r["content"][0]["text"], tok)


class DeepNestCrashTests(IsolatedChildEnvironment):
    def test_deeply_nested_line_does_not_crash_the_server(self):
        salt_dir = tempfile.mkdtemp()                   # the server creates its Office salt at start: never in ~
        self.addCleanup(shutil.rmtree, salt_dir, True)
        env = {**os.environ, "CORTADOS_PROVIDER_URL": "http://127.0.0.1:1", "CORTADOS_PROVIDER_TOKEN": "t-test-0001",
               "CORTADOS_OFFICE_SALT_FILE": os.path.join(salt_dir, "office-salt")}
        p = subprocess.Popen([sys.executable, str(SERVER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             env=env, text=True, bufsize=1)
        got = {"msg": None}

        def reader():
            for line in p.stdout:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") == "ping-x":
                    got["msg"] = msg
                    break
        t = threading.Thread(target=reader, daemon=True)
        t.start()
        try:
            p.stdin.write("[" * 1500 + "]" * 1500 + "\n")           # pathologically nested → RecursionError in json.loads
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": "ping-x", "method": "ping"}) + "\n")
            p.stdin.flush()
            t.join(6)
            self.assertIsNotNone(got["msg"])                        # the server survived the nested line and still answered the ping
        finally:
            try:
                p.stdin.close()
            except Exception:
                pass
            p.terminate()
            p.wait(timeout=5)


class EmbeddedNewlineTokenTests(IsolatedChildEnvironment):
    def test_token_with_embedded_newline_is_rejected_without_leak(self):
        tok = "synthetic-review-\nsecret-0123456789"
        called = {"n": 0}

        def _open(req, timeout=None):
            called["n"] += 1                                    # must never be reached
            return FakeResp({"content": [{"type": "text", "text": "ok"}]})
        r = m.route_task("http://x", tok, "task", urlopen=_open)
        self.assertTrue(r["isError"])
        self.assertEqual(called["n"], 0)                        # rejected before any request
        self.assertNotIn("secret-0123456789", r["content"][0]["text"])
        self.assertNotIn("synthetic-review", r["content"][0]["text"])

    def test_clean_token_still_reaches_the_provider(self):
        seen = {}

        def _open(req, timeout=None):
            seen["token"] = req.headers.get("X-api-key")
            return FakeResp({"content": [{"type": "text", "text": "ok"}]})
        m.route_task("http://x", "cortados-provider-token-0123456789", "task", urlopen=_open)
        self.assertEqual(seen["token"], "cortados-provider-token-0123456789")   # printable token passes the check


class ConfigResolutionTests(IsolatedChildEnvironment):
    """Env overrides files; an unexpanded URL placeholder is a source-named configuration error."""
    import os as _os
    import tempfile as _tempfile
    from unittest import mock as _mock

    def test_bad_url_does_not_disable_mcp_or_provider_independent_tools(self):
        from cortados_router import child_tasks as ct
        from pathlib import Path

        for selected in ({}, {"CORTADOS_PROVIDER_URL": "invalid-secret-value"},
                         {"CORTADOS_PROVIDER_URL_FILE": "missing-endpoint-file"}):
            with self.subTest(selected=selected), self._tempfile.TemporaryDirectory() as home:
                env = {"HOME": home, "CORTADOS_HOME": home, "CORTADOS_SCARCITY_REFRESH": "off",
                       "CORTADOS_PROVIDER_TOKEN_FILE": str(Path(home) / "missing-token"), **selected}
                messages = [{"id": 1, "method": "initialize"}, {"id": 2, "method": "tools/list"},
                            {"id": 3, "method": "ping"}]
                calls = [("route_task", {"task": "test"}), ("start_task", {"task": "test", "cwd": home}),
                         ("start_task", {"task": "test", "cwd": home, "chrome": True}),
                         ("cancel_task", {"task_id": "test"}), ("task_status", {"task_id": "test"}),
                         ("wait_task", {"task_id": "test"}), ("list_tasks", {})]
                messages += [{"id": i + 4, "method": "tools/call", "params": {"name": name, "arguments": args}}
                             for i, (name, args) in enumerate(calls)]
                replies = []
                # Exercise main's actual config load; synchronous dispatch makes EOF deterministic.
                def dispatch(msg, cfg):
                    replies.append(m.handle(msg, cfg))
                with self._mock.patch.dict(self._os.environ, env, clear=True), \
                     self._mock.patch.object(m.sys, "stdin", io.StringIO("\n".join(map(json.dumps, messages)))), \
                     self._mock.patch.object(m, "_dispatch", dispatch), \
                     self._mock.patch.object(m, "route_task") as route, \
                     self._mock.patch.object(ct, "start", return_value={"task_id": "chrome"}) as start, \
                     self._mock.patch.object(ct, "cancel", return_value={"state": "cancelled"}) as cancel, \
                     self._mock.patch.object(ct, "status", return_value={"state": "running"}) as status, \
                     self._mock.patch.object(ct, "wait", return_value={"state": "running"}) as wait, \
                     self._mock.patch.object(ct, "list_recent", return_value=[]) as recent:
                    m.main()
                self.assertEqual(len(replies), len(messages))
                self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "cortados-route")
                self.assertIn("tools", replies[1]["result"])
                self.assertEqual(replies[2]["result"], {})
                for reply in replies[3:5]:
                    self.assertTrue(reply["result"]["isError"])
                    text = reply["result"]["content"][0]["text"]
                    self.assertIn("CORTADOS_PROVIDER_URL" if "CORTADOS_PROVIDER_URL" in selected else "not found", text)
                    self.assertNotIn("invalid-secret-value", text)
                for reply in replies[5:]:
                    self.assertNotIn("isError", reply["result"])
                route.assert_not_called()
                start.assert_called_once()
                self.assertTrue(start.call_args.args[7])  # Chrome/login path still runs.
                cancel.assert_called_once()
                status.assert_called_once()
                wait.assert_called_once()
                recent.assert_called_once()

    def test_url_drops_unexpanded_placeholder(self):
        with self._mock.patch.dict(self._os.environ, {"CORTADOS_PROVIDER_URL": "${CORTADOS_PROVIDER_URL}"}):
            with self.assertRaisesRegex(m.ProviderURLError, "CORTADOS_PROVIDER_URL"):
                m._resolve_url()
        with self._mock.patch.dict(self._os.environ, {"CORTADOS_PROVIDER_URL": "  http://host:8432 "}):
            self.assertEqual(m._resolve_url(), "http://host:8432")     # stripped

    def test_token_env_takes_precedence(self):
        with self._mock.patch.dict(self._os.environ, {"CORTADOS_PROVIDER_TOKEN": "  env-token  "}):
            self.assertEqual(m._resolve_token(), "env-token")

    def test_token_falls_back_to_the_file(self):
        d = self._tempfile.mkdtemp()
        path = self._os.path.join(d, "provider-token")
        with open(path, "w") as f:
            f.write("file-token\n")
        env = {"CORTADOS_PROVIDER_TOKEN_FILE": path}
        env_clear = {k: v for k, v in self._os.environ.items() if k != "CORTADOS_PROVIDER_TOKEN"}
        env_clear.update(env)
        with self._mock.patch.dict(self._os.environ, env_clear, clear=True):
            self.assertEqual(m._resolve_token(), "file-token")

    def test_token_undecodable_file_is_empty_not_a_crash(self):
        d = self._tempfile.mkdtemp()
        path = self._os.path.join(d, "provider-token")
        with open(path, "wb") as f:
            f.write(b"\xff\xfe\x00\xd8bad")                      # not valid UTF-8
        env_clear = {k: v for k, v in self._os.environ.items() if k != "CORTADOS_PROVIDER_TOKEN"}
        env_clear["CORTADOS_PROVIDER_TOKEN_FILE"] = path
        with self._mock.patch.dict(self._os.environ, env_clear, clear=True):
            self.assertEqual(m._resolve_token(), "")

    def test_token_missing_file_is_empty(self):
        env_clear = {k: v for k, v in self._os.environ.items() if k != "CORTADOS_PROVIDER_TOKEN"}
        env_clear["CORTADOS_PROVIDER_TOKEN_FILE"] = "/nonexistent/cortados/provider-token"
        with self._mock.patch.dict(self._os.environ, env_clear, clear=True):
            self.assertEqual(m._resolve_token(), "")


if __name__ == "__main__":
    unittest.main()
