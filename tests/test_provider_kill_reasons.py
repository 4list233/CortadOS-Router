"""Every provider-owned backend signal has metadata-only, retained logging."""
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from cortados_router.provider import bridge, codex_bridge, search_lane
from tests.test_vendor_sandbox import RunTests


class KillReasonTests(unittest.TestCase):
    def test_blocked_write_logs_before_killing_without_input(self):
        release = threading.Event()
        self.addCleanup(release.set)
        proc = mock.Mock()
        proc.stdin.write.side_effect = lambda _: release.wait(5)
        with self.assertLogs(bridge.logger, "WARNING") as logs:
            proc.kill.side_effect = lambda: self.assertTrue(logs.output)
            with self.assertRaises(bridge.BridgeError):
                session = object.__new__(bridge.BridgeSession)
                session.proc, session.id = proc, "conversation-id"
                session.send_user([{"type": "text", "text": "PRIVATE prompt/token"}], .01)
        text = "\n".join(logs.output)
        self.assertIn("conversation conv", text)
        self.assertIn("reason=input-write-timeout", text)
        self.assertRegex(text, r"elapsed=[0-9.]+s")
        self.assertNotIn("PRIVATE", text)
        proc.kill.assert_called_once()

    def test_codex_close_timeout_logs_before_killing(self):
        s = object.__new__(codex_bridge.CodexSession)
        s.id, s.thread_id = "conversation-id", None
        s.proc = mock.Mock()
        s.proc.poll.return_value = None
        s.proc.wait.side_effect = [subprocess.TimeoutExpired("PRIVATE", 5), 0]
        s._stderr, s._cv = None, threading.Condition()
        with tempfile.TemporaryDirectory() as folder:
            s.dir = Path(folder) / "scratch"
            with self.assertLogs(codex_bridge.logger, "WARNING") as logs:
                s.proc.kill.side_effect = lambda: self.assertTrue(logs.output)
                s.close()
        text = "\n".join(logs.output)
        self.assertIn("conversation conv", text)
        self.assertIn("reason=close-timeout", text)
        self.assertRegex(text, r"elapsed=[0-9.]+s")
        self.assertNotIn("PRIVATE", text)

    def test_search_group_cleanup_logs_metadata(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertLogs(search_lane.logger, "WARNING") as logs:
                search_lane._run_cli([sys.executable, "-c", "print('PRIVATE')"],
                                     cwd=folder, env={}, timeout=5)
        text = "\n".join(logs.output)
        self.assertIn("reason=cleanup", text)
        self.assertRegex(text, r"elapsed=[0-9.]+s")
        self.assertNotIn("PRIVATE", text)


class VendorKillReasonTests(RunTests):
    def test_output_cap_signal_logs_metadata(self):
        with self.assertLogs("cortados_router.provider.vendor_sandbox", "WARNING") as logs:
            with self.assertRaises(Exception) as error:
                self.run_vendor("cap", max_output_bytes=100)
        self.assertEqual(error.exception.kind, "bad-output")
        text = "\n".join(logs.output)
        self.assertIn("reason=bad-output", text)
        self.assertRegex(text, r"elapsed=[0-9.]+s")
