"""#121: real HTTP/bridge path, with fake vendor executables only."""
import unittest
import json
import urllib.request
import urllib.error
from tests import test_provider as claude
from tests import test_provider_codex as codex
from tests.provider_fakes import setUpModule, tearDownModule  # noqa: F401


class RefreshTests(unittest.TestCase):
    def exercise(self, fixture):
        fixture.setUp()
        try:
            def post(body):
                body["model"] = "cortados"
                request = urllib.request.Request(fixture.url + "/v1/messages", data=json.dumps(body).encode(),
                    headers={"content-type": "application/json", "authorization": "Bearer test-token",
                             "x-claude-code-session-id": "refresh-test", "user-agent": "claude-cli/test"})
                with urllib.request.urlopen(request, timeout=30) as response:
                    return json.loads(response.read())
            read = claude.READ_TOOL
            history = [{"role": "user", "content": "hello"}]
            reply = post({"tools": [read], "messages": history})
            old, = fixture.reg.sessions.values()
            budget = old.rebuild_budget
            # Unchanged schemas keep the existing backend rather than replaying its history.
            history += [{"role": "assistant", "content": reply["content"]},
                        {"role": "user", "content": "hello again"}]
            reply = post({"tools": [read], "messages": history})
            self.assertIs(next(iter(fixture.reg.sessions.values())), old)
            for tools in ([dict(read, name="Late"), read], [dict(read, name="Late", description="updated")],
                          [dict(read, name="Late", input_schema={"type": "object"})]):
                history += [{"role": "assistant", "content": reply["content"]},
                            {"role": "user", "content": "please use tool"}]
                reply = post({"tools": tools, "messages": history})
                new, = fixture.reg.sessions.values()
                self.assertIsNot(new, old)
                self.assertTrue(old._closed)
                self.assertEqual(new.tool_names, {t["name"] for t in tools})
                self.assertIs(new.rebuild_budget, budget)
                self.assertEqual(budget.used, 0)
                self.assertEqual(reply["content"][-1]["name"], "Late")
                use = reply["content"][-1]
                history += [{"role": "assistant", "content": reply["content"]}, {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": use["id"], "content": "ok"}]}]
                reply = post({"tools": tools, "messages": history})
                old = new
            # Reordering the same two schemas must not start yet another backend.
            tools = [read, dict(read, name="Late")]
            history += [{"role": "assistant", "content": reply["content"]},
                        {"role": "user", "content": "hello"}]
            reply = post({"tools": tools, "messages": history})
            old, = fixture.reg.sessions.values()
            use = reply["content"][-1]
            self.assertEqual(use["type"], "tool_use")
            history += [{"role": "assistant", "content": reply["content"]},
                        {"role": "user", "content": [
                            {"type": "tool_result", "tool_use_id": use["id"], "content": "ok"}]}]
            reply = post({"tools": list(reversed(tools)), "messages": history})
            self.assertIs(next(iter(fixture.reg.sessions.values())), old)
            # Exercise the handler's fit refusal, not just the token estimator:
            # oversized schemas must leave the healthy parent and budget untouched.
            old.route = dict(old.route, context_length=100)
            history += [{"role": "assistant", "content": reply["content"]},
                        {"role": "user", "content": "next"}]
            with self.assertRaises(urllib.error.HTTPError) as refused:
                post({"tools": [dict(read, description="x" * 8000)], "messages": history})
            self.assertEqual(refused.exception.code, 400)
            self.assertEqual(refused.exception.headers["x-should-retry"], "false")
            refused.exception.close()
            self.assertIs(next(iter(fixture.reg.sessions.values())), old)
            self.assertFalse(old._closed)
            self.assertEqual((budget.used, budget.pending, fixture.reg._opening), (0, 0, 0))
        finally:
            fixture.tearDown()

    def test_claude_refresh(self):
        self.exercise(claude.RoutedHarness())

    def test_codex_refresh(self):
        self.exercise(codex.CodexEndpointTests())

    def test_refresh_does_not_spend_an_exhausted_failure_budget(self):
        fixture = claude.RebuildRegistryTests()
        fixture.setUp()
        old = fixture.opened(["a"])
        old.rebuild_budget.used = claude.server.REBUILD_MAX
        turn = fixture.turn(["a"])
        turn.tools = [dict(claude.READ_TOOL, name="Late")]
        new = fixture.reg.rebuild(old, turn, superseded=True, refresh=True,
            transcript=[{"type": "text", "text": "seed"}], scope=fixture.SCOPE,
            wire_path=fixture.WIRE, client=fixture.CLIENT)
        self.assertEqual(new.rebuild_budget.used, claude.server.REBUILD_MAX)
        self.assertEqual(new.rebuild_budget.pending, 0)
        self.assertEqual(list(fixture.reg.sessions.values()), [new])

    def test_failed_refresh_preserves_parent_and_returns_reservation(self):
        fixture = claude.RebuildRegistryTests()
        fixture.setUp()
        old = fixture.opened(["a"])
        fixture.fail_create = claude.server.BridgeError("cannot start fake backend")
        with self.assertRaises(claude.server.BridgeError):
            fixture.reg.rebuild(old, fixture.turn(["a"]), superseded=True, refresh=True,
                transcript=[], scope=fixture.SCOPE, wire_path=fixture.WIRE, client=fixture.CLIENT)
        self.assertEqual(list(fixture.reg.sessions.values()), [old])
        old.close.assert_not_called()
        self.assertEqual(old.rebuild_budget.used, 0)
        self.assertEqual(old.rebuild_budget.pending, 0)
        self.assertEqual(fixture.reg._opening, 0)

    def test_grown_schema_is_counted_before_refresh(self):
        from types import SimpleNamespace
        turn = claude.wire.ClientTurn("", [dict(claude.READ_TOOL, description="x" * 8000)],
            [{"type": "text", "text": "next"}], {})
        self.assertIsNotNone(claude.server.replay_overflow(
            SimpleNamespace(route={"context_length": 100}), [], turn))
