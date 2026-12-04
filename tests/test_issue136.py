"""#136: a read-only backend must relay the client Write tool, not run a local write."""
from pathlib import Path
import unittest
from tests import test_provider_codex as codex
from tests.provider_fakes import setUpModule, tearDownModule  # noqa: F401


class RelayedWriteTests(unittest.TestCase):
    def test_codex_relays_a_write_and_the_client_can_write_its_workspace(self):
        fixture = codex.CodexEndpointTests()
        fixture.setUp()
        try:
            tool = dict(codex.READ_TOOL, name="Write", description="Write a workspace file")
            history = [{"role": "user", "content": "please use tool"}]
            reply = fixture.post({"model": "cortados", "tools": [tool], "messages": history})
            use = reply["content"][-1]
            self.assertEqual(use["name"], "Write")
            # The client executes the relayed call in its own temporary workspace. No model/vendor writes anything.
            target = Path(fixture.scratch, use["input"]["file_path"])
            target.write_text("client workspace is writable")
            self.assertEqual(target.read_text(), "client workspace is writable")
            history += [{"role": "assistant", "content": reply["content"]}, {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": use["id"], "content": "written"}]}]
            reply = fixture.post({"model": "cortados", "tools": [tool], "messages": history})
            self.assertEqual(reply["content"], [{"type": "text", "text": "tool said: written"}])
            starts = [m for m in fixture.inbound() if m.get("method") == "thread/start"]
            self.assertEqual(starts[0]["params"]["sandbox"], "read-only")
            self.assertEqual(starts[0]["params"]["dynamicTools"][0]["name"], "Write")
        finally:
            fixture.tearDown()
