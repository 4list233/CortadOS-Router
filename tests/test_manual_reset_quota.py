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
