"""Stateless lane switches and routing; no vendor processes."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cortados_router import core
from tests.test_provider_routing import EASY, scored
from tests.test_provider import EndpointHarness

from cortados_router.provider import routing


class VendorConfigBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "lanes.json"
        self.env = patch.dict(os.environ, {"CORTADOS_VENDOR_LANES_CONFIG": str(self.path)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def config(self):
        from cortados_router.provider import vendor_lanes_config
        return vendor_lanes_config


class VendorConfigTests(VendorConfigBase):
    def test_profile_invalid_binary_off(self):
        for binary in ('/fake/(bin)', '/fake/"bin', '/fake/\\bin', '/fake/../bin', '//fake/bin'):
            self.path.write_text(json.dumps({"cursor": {"auto": True, "binary": binary}}))
            self.assertEqual(self.config().load()["cursor"]["why"], "binary-invalid")

    def test_missing_off(self):
        self.assertFalse(self.config().state()["cursor"]["auto"])

    def test_valid_switch(self):
        self.path.write_text(json.dumps({"cursor": {"auto": True, "pins": True, "binary": "/fake/cursor"}}))
        self.assertTrue(self.config().load()["cursor"]["auto"])

    def test_invalid_fails_closed(self):
        for value in ["{", '{"cursor":{"auto":true,"binary":"relative"}}',
                      '{"cursor":{"auto":true,"binary":"/fake","unknown":true}}']:
            self.path.write_text(value)
            self.assertFalse(self.config().state()["cursor"]["auto"])

    def test_default_served_unchanged(self):
        from cortados_router import core
        self.assertEqual({p for p, _ in routing.served_routes(core)}, {"claude-cli", "codex-cli"})

    def test_schema_boundaries(self):
        for cfg in [{"auto": 1}, {"pins": "yes"}, {"timeout_s": True}, {"timeout_s": 29},
                    {"timeout_s": 541}, {"models": "model"}, {"models": [1]},
                    {"pins": True}, {"auto": True, "binary": None}]:
            with self.subTest(cfg=cfg):
                self.path.write_text(json.dumps({"cursor": cfg}))
                self.assertFalse(self.config().state()["cursor"]["auto"])
                self.assertFalse(self.config().state()["cursor"]["pins"])
        for timeout in (30, 540):
            self.path.write_text(json.dumps({"cursor": {"pins": True, "binary": "/fake", "timeout_s": timeout}}))
            self.assertTrue(self.config().state()["cursor"]["pins"])

    def test_lane_invalid_does_not_disable_other_lane(self):
        self.path.write_text(json.dumps({"cursor": {"bad": True},
            "antigravity": {"pins": True, "binary": "/fake/agy"}}))
        self.assertTrue(self.config().state()["antigravity"]["pins"])
        self.assertFalse(self.config().state()["cursor"]["pins"])

    def test_state_hides_paths_and_rereads(self):
        self.path.write_text(json.dumps({"cursor": {"auto": True, "binary": "/private/fake"}}))
        self.assertNotIn("/private", json.dumps(self.config().state()))
        self.path.write_text("{}")
        self.assertFalse(self.config().state()["cursor"]["auto"])


class VendorRoutingBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "lanes.json"
        self.path.write_text(json.dumps({lane: {"auto": True, "pins": True, "binary": "/fake/bin"}
                                        for lane in ("cursor", "antigravity")}))
        self.env = patch.dict(os.environ, {"CORTADOS_VENDOR_LANES_CONFIG": str(self.path)})
        self.env.start()
        self.addCleanup(self.env.stop)
        for p in (patch.object(core, "STATE", Path(self.tmp.name)), patch.object(core, "lane_health", return_value={}),
                  patch.object(core, "decide", side_effect=scored(EASY))):
            p.start()
            self.addCleanup(p.stop)
        routing.execution_routing._scores.clear()
        self.body = {"model": "cortados", "messages": [{"role": "user", "content": "rename a variable"}]}

    def choose(self, body=None, **kw):
        return routing.choose(core, body or self.body, client="test", conversation_id="test",
                              claude_bin="python3", codex_bin="python3", **kw)


class VendorCapabilityTests(unittest.TestCase):
    def test_renderer_and_lane_size_boundaries(self):
        from cortados_router.provider import vendor_lane, text_tools
        from cortados_router.provider.cursor_lane import MAX_PROMPT_BYTES
        from cortados_router.provider.agy_lane import AgyAdapter
        body = {"messages": [{"role": "user", "content": "hello"}]}
        size = len(text_tools.render_prompt(body).encode("utf-8"))
        self.assertEqual(vendor_lane.eligible_lanes(body), {"cursor", "antigravity"})
        for limit, lane in ((MAX_PROMPT_BYTES, "cursor"), (AgyAdapter.max_prompt_bytes, "antigravity")):
            with self.subTest(lane=lane):
                exact = {"messages": [{"role": "user", "content": "hello" + "x" * (limit - size)}]}
                self.assertIn(lane, vendor_lane.eligible_lanes(exact))
                exact["messages"][0]["content"] += "x"
                self.assertNotIn(lane, vendor_lane.eligible_lanes(exact))

    def test_tool_history_and_impossible_choice_are_not_automatic(self):
        from cortados_router.provider import vendor_lane
        for block in ({"type": "tool_use", "id": "a", "name": "Read", "input": {}},
                      {"type": "tool_result", "tool_use_id": "a", "content": "ok"}):
            body = {"messages": [{"role": "user", "content": [block]}]}
            self.assertFalse(vendor_lane.eligible_lanes(body))
        body = {"messages": [{"role": "user", "content": "hi"}], "tool_choice": {"type": "any"}}
        self.assertFalse(vendor_lane.eligible_lanes(body))


class VendorRoutingTests(VendorRoutingBase):
    def test_served_enabled(self):
        providers = {p for p, _ in routing.served_routes(core)}
        self.assertIn("cursor-cli", providers)
        self.assertIn("agy-cli", providers)
        self.assertEqual(routing.SERVED_PROVIDERS, ("claude-cli", "codex-cli"))

    def test_admitted_cursor_can_be_chosen(self):
        pairs = [p for p in routing.served_routes(core) if p[0] == "cursor-cli"]
        with patch.object(routing, "served_routes", return_value=pairs):
            result = self.choose()
        self.assertNotIn("error", result, result)
        self.assertEqual(result["provider"], "cursor-cli")

    def test_unrenderable_turns_exclude_vendor_before_selection(self):
        pairs = routing.served_routes(core)
        bodies = [
            dict(self.body, tools=[{"name": "Read", "input_schema": {"type": "object"}}]),
            dict(self.body, messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "data": "AA=="}}]}]),
            dict(self.body, system=[{"type": "text", "text": "bad\x00text"}]),
        ]
        real_resolve = core.resolve
        for body in bodies:
            seen = []
            def resolve(decision, *args, **kw):
                seen.extend(kw.get("allowed_routes") or ())
                return real_resolve(decision, *args, **kw)
            with self.subTest(body=body), patch.object(routing, "served_routes", return_value=pairs), \
                    patch.object(core, "resolve", side_effect=resolve):
                result = self.choose(body)
                self.assertTrue(seen)
                self.assertFalse(any(p[0] in ("cursor-cli", "agy-cli") for p in seen))
                self.assertNotIn(result.get("provider"), ("cursor-cli", "agy-cli"))

    def test_outward_blast_and_degraded_remove_vendors(self):
        pairs = routing.served_routes(core)
        real_resolve = core.resolve
        seen = []
        def resolve(decision, *args, **kw):
            seen.append(tuple(kw.get("allowed_routes") or ()))
            return real_resolve(decision, *args, **kw)
        for answers, degraded in [(dict(EASY, outward=True), False), (dict(EASY, blast_radius=2), False),
                                  (EASY, True), (dict(EASY, outward=0), False)]:
            with self.subTest(answers=answers, degraded=degraded), patch.object(core, "resolve", side_effect=resolve):
                result = routing._NoClaudeWhenDegraded(core).resolve(
                    {"answers": answers, "degraded": degraded}, allowed_routes=pairs)
                self.assertTrue(all(p[0] not in ("cursor-cli", "agy-cli") for p in seen[-1]))
                if result.get("chosen"):
                    self.assertNotIn(result["chosen"]["provider"], ("cursor-cli", "agy-cli"))

    def test_responses_not_offered(self):
        result = self.choose(dict(self.body, **{routing.NO_LOCAL_KEY: True}))
        self.assertNotIn(result.get("provider"), ("cursor-cli", "agy-cli"))

    def test_agy_zero_ceiling(self):
        pairs = [p for p in routing.served_routes(core) if p[0] == "agy-cli"]
        with patch.object(routing, "served_routes", return_value=pairs):
            result = self.choose()
        self.assertIn("error", result)

    def test_pins_skip_s1_and_unknown_refused(self):
        adapter = Mock()
        adapter.models.return_value = frozenset({"test-model"})
        with patch("cortados_router.provider.vendor_lane.adapter_for", return_value=adapter), \
                patch.object(core, "decide", side_effect=AssertionError("pin scored")):
            result = self.choose(dict(self.body, model="sub/cursor:test-model"))
            self.assertEqual(result["provider"], "cursor-cli")
            self.assertTrue(result["pinned"])
            self.assertTrue(self.choose(dict(self.body, model="sub/cursor:missing"))["client_error"])
        self.path.write_text("{}")
        self.assertIn("pins switch off", self.choose(dict(self.body, model="sub/cursor:test-model"))["error"])

    def test_vendor_pin_exclusion_normalizes(self):
        self.assertEqual(routing.normalize_model("sub/cursor:test-model"), "test-model")
        result = self.choose(dict(self.body, model="sub/cursor:test-model"), exclude_model="test-model")
        self.assertTrue(result["client_error"])

    def _vendor_pin_avoided(self, pin, avoid):
        """A vendor pin on an avoided model (#95) is refused as a `sub/` pin on one is: a client error with the same
        wording, before the lane's adapter is asked (the pin is the client's explicit choice; never relaxed)."""
        adapter = Mock()
        adapter.models.return_value = frozenset({"test-model"})
        with patch("cortados_router.provider.vendor_lane.adapter_for", return_value=adapter) as adapter_for, \
                patch.object(core, "decide", side_effect=AssertionError("pin scored")):
            result = self.choose(dict(self.body, model=pin), avoid_model=avoid)
        self.assertTrue(result.get("client_error"), result)
        self.assertEqual(result["error"], f"{pin} is a model this review must avoid ({routing.AVOID_MODEL_HEADER}: "
                                          "it built the work under review); pin another model or use cortados")
        self.assertNotIn("provider", result)
        self.assertNotIn(routing.EXCLUDE_RELAXED_KEY, result)
        adapter_for.assert_not_called()

    def test_cursor_pin_on_an_avoided_model_is_refused(self):
        # Spelled as the plain model id, as the vendor-qualified pin, and alongside another avoided model: all
        # normalise to the model the cursor lane would serve.
        for avoid in ("test-model", "sub/cursor:test-model", "Test-Model", "claude-opus-5-5,test-model"):
            with self.subTest(avoid=avoid):
                self._vendor_pin_avoided("sub/cursor:test-model", avoid)

    def test_agy_pin_on_an_avoided_model_is_refused(self):
        for avoid in ("test-model", "sub/agy:test-model"):
            with self.subTest(avoid=avoid):
                self._vendor_pin_avoided("sub/agy:test-model", avoid)

    def test_vendor_pin_not_avoided_is_still_served(self):
        adapter = Mock()
        adapter.models.return_value = frozenset({"test-model"})
        with patch("cortados_router.provider.vendor_lane.adapter_for", return_value=adapter), \
                patch.object(core, "decide", side_effect=AssertionError("pin scored")):
            for pin, provider in (("sub/cursor:test-model", "cursor-cli"), ("sub/agy:test-model", "agy-cli")):
                with self.subTest(pin=pin):
                    result = self.choose(dict(self.body, model=pin), avoid_model="claude-opus-5-5,other-model")
                    self.assertNotIn("error", result, result)
                    self.assertEqual(result["provider"], provider)
                    self.assertEqual(result["model"], "test-model")
                    self.assertTrue(result["pinned"])
                    self.assertNotIn(routing.EXCLUDE_RELAXED_KEY, result)


class VendorEndpointBase(EndpointHarness):
    HEADERS = {"x-claude-code-session-id": "vendor-test"}

    def setUp(self):
        super().setUp()
        self.path = Path(self.scratch) / "lanes.json"
        self.path.write_text(json.dumps({"cursor": {"auto": True, "pins": True, "binary": "/fake/bin"}}))
        self.env = patch.dict(os.environ, {"CORTADOS_VENDOR_LANES_CONFIG": str(self.path)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.adapter = Mock()
        self.adapter.models.return_value = frozenset({"test-model"})
        self.ap = patch("cortados_router.provider.vendor_lane.adapter_for", return_value=self.adapter)
        self.ap.start()
        self.addCleanup(self.ap.stop)
        self.reply = {"content": [{"type": "text", "text": "vendor ok"}], "stop_reason": "end_turn",
                      "usage": {"input_tokens": 5, "output_tokens": 2}}
        self.cp = patch("cortados_router.provider.vendor_lane.complete", return_value=self.reply)
        self.complete = self.cp.start()
        self.addCleanup(self.cp.stop)
        self.reg.router = self.router
        self.reg.local_recheck = lambda body, route: (True, "admitted")
        self.body = {"model": "sub/cursor:test-model", "messages": [{"role": "user", "content": "hi"}]}
        self.calls = []
        self.executed = []
        self.reg.executed = self.executed.append

    def router(self, body, client, **kwargs):
        self.calls.append(dict(body))
        if body.get("_no_vendor_lanes"):
            return {"provider": "claude-cli", "model": "fake-model", "band": "R1", "route_id": "fallback"}
        return {"provider": "cursor-cli", "model": "test-model", "band": "R1", "route_id": "vendor",
                "pinned": body.get("model", "").startswith("sub/")}


class VendorEndpointTests(VendorEndpointBase):
    def test_disabled_vendor_binding_starts_nothing(self):
        self.path.write_text("{}")
        self.assertEqual(self.status_of(self.body), 503)
        self.complete.assert_not_called()

    def test_pin_nonstream(self):
        reply = self.post(self.body)
        self.assertEqual(reply["type"], "message")
        self.assertEqual(reply["content"], self.reply["content"])
        self.assertEqual(reply["usage"]["input_tokens"], 5)
        self.assertEqual(self.complete.call_args.args[0], self.body)

    def test_pin_stream(self):
        reply = self.post(dict(self.body, stream=True))
        self.assertIn("event: message_start", reply)
        self.assertIn("event: message_stop", reply)
        self.assertIn("vendor ok", reply)

    def test_pin_failure_no_fallback(self):
        from cortados_router.provider.vendor_sandbox import LaneError
        self.complete.side_effect = LaneError("timeout")
        self.assertEqual(self.status_of(self.body), 503)
        self.assertEqual(len(self.calls), 1)

    def test_auto_failure_reroutes_once(self):
        from cortados_router.provider.vendor_sandbox import LaneError
        self.complete.side_effect = LaneError("model-unavailable")
        reply = self.post(dict(self.body, model="cortados"))
        self.assertEqual(reply["type"], "message")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[-1]["_vendor_lane_error"], "model-unavailable")
        self.assertEqual(self.complete.call_count, 1)

    def test_auto_failure_records_source_and_serving_route(self):
        from cortados_router.provider.vendor_sandbox import LaneError
        self.complete.side_effect = LaneError("unsupported")
        notes, tokens = [], []
        self.reg.route_note = lambda rid, note: notes.append((rid, note)) or True
        self.reg.log_tokens = lambda rid, usage, *a, **kw: tokens.append((rid, usage))
        self.post(dict(self.body, model="cortados"))
        self.assertIn(("vendor", "vendor_unsupported: cursor; rerouted to fallback"), notes)
        self.assertIn(("fallback", "vendor_unsupported: cursor; rerouted from vendor"), notes)
        self.assertTrue(tokens)
        self.assertTrue(all(rid == "fallback" for rid, _ in tokens))
        self.assertEqual(self.executed[-1]["provider"], "claude-cli")
        self.assertEqual(self.executed[-1]["model"], "fake-model")

    def test_continuation_becomes_outward_moves_off(self):
        body = dict(self.body, model="cortados", tools=[{"name": "Read", "input_schema": {"type": "object"}}])
        # Seed a legacy automatic tool-bearing binding (new selections cannot create one).
        with patch("cortados_router.provider.vendor_lane.eligible_lanes", return_value={"cursor"}):
            self.post(body)
        self.reg.local_recheck = lambda body, route: (False, "outward effect")
        later = dict(body, messages=body["messages"] + [{"role": "assistant", "content": self.reply["content"]},
                     {"role": "user", "content": "publish it"}])
        reply = self.post(later)
        self.assertEqual(reply["type"], "message")
        self.assertEqual(self.complete.call_count, 1)
        self.assertTrue(self.calls[-1]["_no_vendor_lanes"])

    def test_pinned_continuation_keeps_lane(self):
        body = dict(self.body, tools=[{"name": "Read", "input_schema": {"type": "object"}}])
        self.post(body)
        self.reg.local_recheck = lambda body, route: self.fail("pin must not score")
        later = dict(body, messages=body["messages"] + [{"role": "assistant", "content": self.reply["content"]},
                     {"role": "user", "content": "again"}])
        self.assertEqual(self.post(later)["content"], self.reply["content"])
        self.assertEqual(self.complete.call_count, 2)


# ---- Review R2 (fix round 2) ----
from cortados_router.provider import server as provider_server
from cortados_router.provider.vendor_sandbox import LaneError


class VendorConfigR2Tests(VendorConfigBase):
    def test_finding7_timeout_range_and_default(self):
        c = self.config()
        for timeout, ok in ((29, False), (30, True), (540, True), (541, False), (1800, False)):
            with self.subTest(timeout=timeout):
                self.path.write_text(json.dumps({"cursor": {"pins": True, "binary": "/fake", "timeout_s": timeout}}))
                self.assertEqual(c.load()["cursor"]["pins"], ok)
        self.path.write_text(json.dumps({"cursor": {"pins": True, "binary": "/fake"}}))
        self.assertEqual(c.load()["cursor"]["timeout_s"], 300)
        self.path.write_text("{}")
        self.assertEqual(c.load()["cursor"]["timeout_s"], 300)


class VendorRoutingR2Tests(VendorRoutingBase):
    def test_finding6_permanent_pin_refusals_are_client_errors(self):
        self.path.write_text("{}")
        result = self.choose(dict(self.body, model="sub/cursor:test-model"))
        self.assertTrue(result.get("client_error"), result)
        self.assertIn("pins switch off", result["error"])
        self.path.write_text(json.dumps({"cursor": {"pins": True, "binary": "/fake/bin"}}))
        with patch("cortados_router.provider.vendor_lane.adapter_for", side_effect=LaneError("settings-refused")):
            result = self.choose(dict(self.body, model="sub/cursor:test-model"))
        self.assertTrue(result.get("client_error"), result)


class VendorEndpointR2Tests(VendorEndpointBase):
    def vendor_sessions(self):
        return [x for x in self.reg.sessions.values() if isinstance(x, provider_server.VendorSession)]

    def reap_all(self):
        """Reap every conversation. The client gets its reply before the server thread releases the turn lock, and
        reap() skips a conversation whose lock it cannot take, so a reap right after post() can lose that race under
        load (seen once in the stop gate's run): reap until the registry is empty, bounded, then assert it is."""
        import time
        for _ in range(500):
            self.reg.reap(-1)
            if not self.reg.sessions:
                break
            time.sleep(0.01)
        self.assertEqual(self.reg.sessions, {})

    def test_finding3_reaped_auto_conversation_reroutes_when_switch_off(self):
        body = dict(self.body, model="cortados", tools=[{"name": "Read", "input_schema": {"type": "object"}}])
        # Seed a legacy binding to exercise retirement across the capability-gate upgrade.
        with patch("cortados_router.provider.vendor_lane.eligible_lanes", return_value={"cursor"}):
            self.post(body)
        self.assertEqual(self.complete.call_count, 1)
        self.reap_all()
        self.assertEqual(self.reg.sessions, {})
        self.path.write_text("{}")
        later = dict(body, messages=body["messages"] + [{"role": "assistant", "content": self.reply["content"]},
                     {"role": "user", "content": "again"}])
        reply = self.post(later)
        self.assertEqual(reply["type"], "message")
        self.assertEqual(self.complete.call_count, 1)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(self.calls[-1]["_no_vendor_lanes"])
        self.assertEqual(self.vendor_sessions(), [])

    def test_finding3_reaped_pin_keeps_the_error(self):
        # #175 finding 1: a reaped PINNED conversation whose pins switch is now off gets the same 400 a live pinned
        # session gets (settings-refused is permanent for a pin), never a retryable 503 the client backs off on.
        body = dict(self.body, tools=[{"name": "Read", "input_schema": {"type": "object"}}])
        self.post(body)
        self.reap_all()
        self.path.write_text("{}")
        later = dict(body, messages=body["messages"] + [
            {"role": "assistant", "content": self.reply["content"]}, {"role": "user", "content": "again"}])
        status, message = self.error_of(later)
        self.assertEqual(status, 400)
        self.assertIn("vendor lane cursor: settings-refused", message)
        self.assertFalse(any(c.get("_no_vendor_lanes") for c in self.calls))
        self.assertEqual(self.complete.call_count, 1)
        self.assertEqual(self.vendor_sessions(), [])

    def test_175_reaped_pin_unreadable_switch_file_is_a_client_error(self):
        # The switch file failing to load is "pins off" (fails closed), so the same terminal 400. (With tools: a
        # tool-less request is a one-shot, never kept, so there would be nothing to reap and rebuild.)
        body = dict(self.body, tools=[{"name": "Read", "input_schema": {"type": "object"}}])
        self.post(body)
        self.reap_all()
        self.assertEqual(self.reg.sessions, {})
        self.path.write_text("not json")
        later = dict(body, messages=body["messages"] + [
            {"role": "assistant", "content": self.reply["content"]}, {"role": "user", "content": "again"}])
        self.assertEqual(self.error_of(later)[0], 400)
        self.assertEqual(self.complete.call_count, 1)

    def test_175_reaped_pin_with_switch_on_is_rebuilt_on_its_lane(self):
        # The guard is only for a switched-off pin: a reaped pin whose lane is still on continues as before.
        body = dict(self.body, tools=[{"name": "Read", "input_schema": {"type": "object"}}])
        self.post(body)
        self.reap_all()
        self.assertEqual(self.reg.sessions, {})
        later = dict(body, messages=body["messages"] + [
            {"role": "assistant", "content": self.reply["content"]}, {"role": "user", "content": "again"}])
        self.assertEqual(self.post(later)["content"], self.reply["content"])
        self.assertEqual(self.complete.call_count, 2)
        self.assertFalse(any(c.get("_no_vendor_lanes") for c in self.calls))
        self.assertEqual(len(self.vendor_sessions()), 1)

    def error_of(self, body):
        """(status, error message) of a refused request."""
        import urllib.error
        try:
            self.post(body)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode()).get("error", {}).get("message", "")
        self.fail("request was served")

    def test_finding5_unexpected_relay_exception_pinned_answers_503_and_drops(self):
        self.complete.side_effect = RuntimeError("private")
        self.assertEqual(self.status_of(self.body), 503)
        self.assertEqual(self.vendor_sessions(), [])

    def test_finding5_unexpected_relay_exception_auto_reroutes(self):
        self.complete.side_effect = RuntimeError("private")
        reply = self.post(dict(self.body, model="cortados"))
        self.assertEqual(reply["type"], "message")
        self.assertEqual(self.calls[-1]["_vendor_lane_error"], "vendor-error")
        self.assertEqual(self.vendor_sessions(), [])

    def test_finding6_permanent_pin_failure_is_a_client_error(self):
        for kind in ("binary-missing", "settings-refused", "forbidden-env", "sandbox-unavailable"):
            with self.subTest(kind=kind):
                self.complete.side_effect = LaneError(kind)
                self.assertEqual(self.status_of(self.body), 400)
        for kind in ("timeout", "not-signed-in", "rate-limited", "vendor-error", "exec-failed"):
            with self.subTest(kind=kind):
                self.complete.side_effect = LaneError(kind)
                self.assertEqual(self.status_of(self.body), 503)

    def test_finding9_vendor_turn_on_the_office_board(self):
        with patch.object(provider_server.Handler, "_office_turn_start", autospec=True,
                          return_value="r:key") as start, \
                patch.object(provider_server.Handler, "_office_turn_end", autospec=True) as end:
            self.post(self.body)
            self.complete.side_effect = LaneError("timeout")
            self.status_of(self.body)
        self.assertEqual(start.call_count, 2)
        outcomes = [c.args[3] for c in end.call_args_list]
        self.assertEqual(outcomes[0]["turn"][0], self.reply["content"])
        self.assertEqual(outcomes[1], {"error": "timeout"})

    def test_finding10_reroute_back_to_a_vendor_is_dropped(self):
        self.router = lambda body, client, **kw: (self.calls.append(dict(body)) or
                                                  {"provider": "cursor-cli", "model": "test-model", "band": "R1",
                                                   "route_id": "vendor"})
        self.reg.router = self.router
        self.complete.side_effect = LaneError("timeout")
        tools = [{"name": "Read", "input_schema": {"type": "object"}}]
        self.assertEqual(self.status_of(dict(self.body, model="cortados", tools=tools)), 503)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.vendor_sessions(), [])
