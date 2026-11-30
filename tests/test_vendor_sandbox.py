import unittest
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from unittest.mock import patch
from cortados_router.provider import vendor_sandbox as s


FIXTURES = Path(__file__).parent / "fixtures"


class RunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.runs = self.root / "runs"
        self.runs.mkdir()

    def run_vendor(self, mode, **kwargs):
        argv = [sys.executable, str(FIXTURES / "fake-vendor-process.py"), mode]
        return s.run(argv + kwargs.pop("args", []), spec=s.SandboxSpec(sys.executable),
                     env={"HOME": str(self.home), "PATH": os.environ["PATH"]},
                     tmp_root=str(self.runs), timeout_s=kwargs.pop("timeout_s", 5),
                     sandbox_exec=str(FIXTURES / "fake-vendor-sandbox"), **kwargs)

    def test_success_cleanup(self):
        result = self.run_vendor("success")
        self.assertEqual(result.stdout, "ok\n")
        self.assertFalse(Path(result.workdir).exists())
        self.assertEqual(list(self.runs.iterdir()), [])

    def test_stdin(self):
        self.assertEqual(self.run_vendor("stdin", stdin_text="hello").stdout, "hello\n")

    def test_refusal_split(self):
        with self.assertRaises(s.LaneError) as cm:
            self.run_vendor("refuse", refusal_patterns=((re.compile("login keychain is locked"), "not-signed-in"),))
        self.assertEqual(cm.exception.kind, "not-signed-in")
        self.assertEqual(list(self.runs.iterdir()), [])

    def test_cap(self):
        with self.assertRaises(s.LaneError) as cm:
            self.run_vendor("cap", max_output_bytes=100)
        self.assertEqual(cm.exception.kind, "bad-output")
        self.assertEqual(list(self.runs.iterdir()), [])

    def test_timeout_group(self):
        pids = self.root / "pids"
        with self.assertRaises(s.LaneError) as cm:
            self.run_vendor("timeout", timeout_s=.5, args=[str(pids)])
        self.assertEqual(cm.exception.kind, "timeout")
        # Darwin reaps descendants asynchronously.
        for pid in map(int, pids.read_text().split()):
            for _ in range(100):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(.02)
            else:
                self.fail("process group member survived")
        self.assertEqual(list(self.runs.iterdir()), [])

    def test_sandbox_failure(self):
        with self.assertRaises(s.LaneError) as cm:
            self.run_vendor("sandbox")
        self.assertEqual(cm.exception.kind, "sandbox-unavailable")

    def test_spawn_failure(self):
        for exc, kind in ((FileNotFoundError(2, "missing", "/missing"), "exec-failed"),
                          (PermissionError(13, "denied", "/missing"), "exec-failed")):
            with patch.object(s.subprocess, "Popen", side_effect=exc):
                with self.assertRaises(s.LaneError) as cm:
                    self.run_vendor("success")
                self.assertEqual(cm.exception.kind, kind)
            self.assertEqual(list(self.runs.iterdir()), [])

    def test_missing_sandbox(self):
        with self.assertRaises(s.LaneError) as cm:
            s.run([sys.executable], spec=s.SandboxSpec(sys.executable),
                  env={"HOME": str(self.home)}, timeout_s=1, tmp_root=str(self.runs),
                  sandbox_exec="/no-such-sandbox")
        self.assertEqual(cm.exception.kind, "sandbox-unavailable")
        self.assertEqual(list(self.runs.iterdir()), [])

    def test_invalid_profile_cleanup(self):
        with self.assertRaises(ValueError):
            s.run([sys.executable], spec=s.SandboxSpec(sys.executable, read_literals=("bad",)),
                  env={"HOME": str(self.home)}, timeout_s=1, tmp_root=str(self.runs))
        self.assertEqual(list(self.runs.iterdir()), [])

    def test_argv_mismatch(self):
        with self.assertRaises(ValueError):
            s.run(["/wrong"], spec=s.SandboxSpec("/bin/echo"), env={}, timeout_s=1)


class ProfileTests(unittest.TestCase):
    def test_profile(self):
        p = s.build_profile(s.SandboxSpec("/bin/echo"), workdir="/tmp/turn", home="/Users/test")
        self.assertIn('(deny network*)', p)
        self.assertIn('(literal "/bin/echo")', p)
        self.assertNotIn('localhost', p)

    def test_paths(self):
        for path in ("relative", "/tmp/../bad", '/bad"', "/bad\\", "/bad\n", "/bad(", "/bad)"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                s.build_profile(s.SandboxSpec(path), workdir="/tmp/turn", home="/Users/test")
