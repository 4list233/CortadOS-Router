"""Quota move uses real registry replacement and never re-executes client tools."""
import threading
import types
import unittest
import uuid
from unittest.mock import Mock, patch

from cortados_router.provider import anthropic_wire as wire, server
from cortados_router.provider.bridge import BridgeError


class QuotaMoveTests(unittest.TestCase):
    def make(self):
        self.sent = []
        def factory(reg, **kw):
            s = types.SimpleNamespace(id=uuid.uuid4().hex, lock=threading.Lock(), history=[],
                close=Mock(), last_used=0, tool_names=set(), send_user=lambda content, timeout: self.sent.append(content),
                run_turn=lambda timeout: ([{"type": "text", "text": "continued"}], "end_turn", {}))
            return s
        reg = server.Registry(gateway_url="", token="fake", session_factories={"claude-cli": factory})
        turn = wire.parse_request({"messages": [{"role": "user", "content": "continue"}]})
        old = reg.new(turn, keep=True, route={"provider": "claude-cli", "model": "old",
            "route": {"chosen": {"lane": "claude", "config_dir": None}}})
        return reg, old, turn

    def test_retry_replaces_binding_and_replays_transcript_without_tools(self):
        from cortados_router.provider import quota_move
        reg, old, turn = self.make()
        route = {"provider": "claude-cli", "model": "new", "route": {"chosen": {"lane": "claude#b"}}}
        with patch.object(quota_move, "mark", return_value=True):
            moved = quota_move.move(reg, old, turn, {"messages": [{"role": "user", "content": "continue"}]},
                server.ANTHROPIC, BridgeError("the Codex turn failed: limit (usageLimitExceeded)"),
                choose=lambda: route, timeout=5, one_shot=False)
        new, result = moved
        self.assertTrue(new.lock.locked())
        new.lock.release()
        self.assertEqual(result[0][0]["text"], "continued")
        self.assertIs(reg.get(new.id), new)
        self.assertIsNone(reg.get(old.id))
        old.close.assert_called_once()
        self.assertEqual(len(self.sent), 1)
        reg.drop(new)

    def test_no_fallback_is_retryable_and_does_not_tombstone(self):
        from cortados_router.provider import quota_move
        reg, old, turn = self.make()
        with patch.object(quota_move, "mark", return_value=True):
            with self.assertRaises(quota_move.QuotaUnavailable):
                quota_move.move(reg, old, turn, {}, server.ANTHROPIC,
                    BridgeError("the Codex turn failed: limit (usageLimitExceeded)"),
                    choose=lambda: {"error": "no available route"}, timeout=5, one_shot=False)
        self.assertIs(reg.get(old.id), old)
        reg.drop(old)

    def test_vendor_refusal_is_durable_without_fabricating_a_sample(self):
        import tempfile
        from pathlib import Path
        from cortados_router import scarcity, manual_resets as mr
        from cortados_router.provider import quota_move
        from tests.test_manual_resets import NOW, CFG, reading
        _, old, _ = self.make()
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with patch.object(scarcity, "STATE", state), patch.object(scarcity, "CACHE", state / "scarcity.json"), \
                    patch.object(mr, "load_config", return_value=CFG), \
                    patch.object(quota_move.time, "time", return_value=NOW + 1):
                scarcity._write_cache({"claude": reading(99.9)}, NOW)
                self.assertTrue(quota_move.mark(old))
                rec = scarcity.current(refresh=False)["lanes"]["claude"]
                self.assertEqual(rec["fetched_at"], NOW)
                self.assertEqual(rec["windows"][0]["used_pct"], 99.9)
                self.assertTrue(rec["vendor_exhausted"])
                self.assertEqual(mr.project("claude", rec, NOW + 1)["windows"][0]["manual_reset_status"], mr.STATUS)
                scarcity._write_cache({"claude": reading(2, NOW + 2)}, NOW + 2)
                rec = scarcity.current(refresh=False)["lanes"]["claude"]
                self.assertEqual(mr.project("claude", rec, NOW + 2)["windows"][0]["manual_resets_remaining"], 0)
        old.close()

    def test_structured_claude_quota_error_is_not_an_assistant_answer(self):
        import queue
        from pathlib import Path
        from cortados_router.provider.bridge import BridgeSession
        from cortados_router.provider import quota_move
        session = object.__new__(BridgeSession)
        session._events = queue.Queue()
        session.dir = Path("/unused-fake")
        session._events.put(("event", {"type": "assistant", "error": "rate_limit",
            "message": {"content": [{"type": "text", "text": "vendor usage message"}]}}))
        session._events.put(("event", {"type": "result", "is_error": True, "result": "vendor usage message"}))
        with self.assertRaises(BridgeError) as error:
            session.run_turn(1)
        self.assertTrue(quota_move.exhausted(error.exception))

    def test_nonquota_errors_and_no_credit_preserve_existing_behavior(self):
        from cortados_router.provider import quota_move
        reg, old, turn = self.make()
        choose = Mock()
        for error in (BridgeError("ordinary failure"), BridgeError("the Codex turn failed: limit (usageLimitExceeded)")):
            with patch.object(quota_move, "mark", return_value=False):
                self.assertIsNone(quota_move.move(reg, old, turn, {}, server.ANTHROPIC, error,
                    choose=choose, timeout=5, one_shot=False))
        choose.assert_not_called()
        reg.drop(old)


from tests.test_provider import EndpointHarness, READ_TOOL


class QuotaMoveHttpTests(EndpointHarness):
    HEADERS = {"x-claude-code-session-id": "reset-move-test"}

    def setUp(self):
        super().setUp()
        self.routes = []
        self.turns = {}
        self.inputs = []
        def factory(reg, **kw):
            model = kw["model"]
            def run(timeout):
                self.turns[model] = self.turns.get(model, 0) + 1
                if model == "old" and self.turns[model] == 2:
                    raise BridgeError("the Codex turn failed: limit (usageLimitExceeded)")
                return ([{"type": "text", "text": "continued" if model == "new" else "first"}], "end_turn", {})
            return types.SimpleNamespace(id=uuid.uuid4().hex, lock=threading.Lock(), history=[],
                close=Mock(), last_used=0, emitted=set(),
                send_user=lambda content, timeout: self.inputs.append((model, content)), run_turn=run)
        self.reg._factories = {**self.reg._factories, "claude-cli": factory}
        def choose(body, client, **kw):
            model = "old" if not self.routes else "new"
            self.routes.append((body, kw))
            return {"provider": "claude-cli", "model": model, "band": "R2", "route_id": model,
                    "route": {"chosen": {"lane": "claude" if model == "old" else "claude#b"}}}
        self.reg.router = choose
        from cortados_router.provider import quota_move
        self.mark_patch = patch.object(quota_move, "mark", return_value=True)
        self.mark_patch.start()
        self.addCleanup(self.mark_patch.stop)

    def test_json_continuation_moves_and_next_turn_keeps_new_binding(self):
        messages = [{"role": "user", "content": "opening"}]
        first = self.post({"model": "cortados", "tools": [READ_TOOL], "messages": messages})
        messages += [{"role": "assistant", "content": first["content"]},
                     {"role": "user", "content": "continue after quota"}]
        reply = self.post({"model": "cortados", "tools": [READ_TOOL], "messages": messages})
        self.assertEqual(reply["content"][0]["text"], "continued")
        self.assertEqual(len(self.reg.sessions), 1)
        self.assertEqual(next(iter(self.reg.sessions.values())).route["model"], "new")
        messages += [{"role": "assistant", "content": reply["content"]},
                     {"role": "user", "content": "one more"}]
        again = self.post({"model": "cortados", "tools": [READ_TOOL], "messages": messages})
        self.assertEqual(again["content"][0]["text"], "continued")
        self.assertEqual(len(self.routes), 2)
        self.assertEqual(self.turns, {"old": 2, "new": 2})

    def test_streaming_continuation_has_no_terminal_error(self):
        messages = [{"role": "user", "content": "opening"}]
        first = self.post({"model": "cortados", "tools": [READ_TOOL], "messages": messages})
        messages += [{"role": "assistant", "content": first["content"]},
                     {"role": "user", "content": "continue after quota"}]
        stream = self.post({"model": "cortados", "tools": [READ_TOOL], "messages": messages, "stream": True})
        self.assertIn("continued", stream)
        self.assertNotIn("event: error", stream)
        self.assertIn("message_stop", stream)

    def test_responses_wire_moves_and_continues_with_history(self):
        from tests.test_provider_responses import request, user
        items = [user("opening")]
        first = self.post(request(*items), path="/v1/responses")
        items += first["output"] + [user("continue after quota")]
        reply = self.post(request(*items), path="/v1/responses")
        self.assertEqual(reply["output"][0]["content"][0]["text"], "continued")
        items += reply["output"] + [user("one more")]
        again = self.post(request(*items), path="/v1/responses")
        self.assertEqual(again["output"][0]["content"][0]["text"], "continued")
        self.assertEqual(len(self.routes), 2)

    def test_responses_stream_completes_instead_of_terminal_failure(self):
        from tests.test_provider_responses import request, user
        items = [user("opening")]
        first = self.post(request(*items), path="/v1/responses")
        items += first["output"] + [user("continue after quota")]
        stream = self.post(request(*items, stream=True), path="/v1/responses")
        self.assertIn("continued", stream)
        self.assertIn("response.completed", stream)
        self.assertNotIn("response.failed", stream)
