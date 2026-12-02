"""#121: real HTTP/bridge path, with fake vendor executables only."""
import unittest
from tests import test_provider as claude
from tests import test_provider_codex as codex
from tests.provider_fakes import setUpModule, tearDownModule  # noqa: F401


class RefreshTests(unittest.TestCase):
    def exercise(self, fixture):
        fixture.setUp()
        try:
            read = claude.READ_TOOL
            history = [{"role": "user", "content": "hello"}]
            reply = fixture.post({"tools": [read], "messages": history})
            old, = fixture.reg.sessions.values()
            budget = old.rebuild_budget
            for tools in ([dict(read, name="Late"), read], [dict(read, name="Late", description="updated")]):
                history += [{"role": "assistant", "content": reply["content"]},
                            {"role": "user", "content": "please use tool"}]
                reply = fixture.post({"tools": tools, "messages": history})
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
                reply = fixture.post({"tools": tools, "messages": history})
                old = new
        finally:
            fixture.tearDown()

    def test_claude_refresh(self):
        self.exercise(claude.RoutedHarness())

    def test_codex_refresh(self):
        self.exercise(codex.CodexEndpointTests())
