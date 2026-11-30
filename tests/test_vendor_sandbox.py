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


# ---- Review R2 (fix round 2) ----
import json
from cortados_router.provider.agy_lane import AgyAdapter
from cortados_router.provider.cursor_lane import CursorAdapter


class RunnerR2Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.runs = self.root / "runs"
        self.runs.mkdir()

    def run_vendor(self, mode, env=None, **kwargs):
        argv = [sys.executable, str(FIXTURES / "fake-vendor-process.py"), mode]
        return s.run(argv, spec=s.SandboxSpec(sys.executable),
                     env=env or {"HOME": str(self.home), "PATH": os.environ["PATH"]},
                     tmp_root=str(self.runs), timeout_s=kwargs.pop("timeout_s", 10),
                     sandbox_exec=str(FIXTURES / "fake-vendor-sandbox"), **kwargs)

    def test_finding1_json_stdout_mentioning_login_words_is_not_refused(self):
        patterns = AgyAdapter("/x").refusal_patterns() + CursorAdapter("/x").refusal_patterns()
        result = self.run_vendor("json-mentions", refusal_patterns=patterns)
        self.assertIn("Authentication required", result.stdout)

    def test_finding1_stderr_refusal_still_kills(self):
        started = time.monotonic()
        with self.assertRaises(s.LaneError) as cm:
            self.run_vendor("refuse-stderr", refusal_patterns=AgyAdapter("/x").refusal_patterns())
        self.assertEqual(cm.exception.kind, "not-signed-in")
        self.assertLess(time.monotonic() - started, 10)

    def test_finding2_tmpdir_is_inside_the_workdir(self):
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "TMPDIR": "/private/var/folders/xx/yy/T/",
               "TMP": "/tmp", "TEMP": "/tmp"}
        out = json.loads(self.run_vendor("env", env=env).stdout)
        workdir = os.path.realpath(out["cwd"])
        self.assertEqual(os.path.realpath(out["TMPDIR"]), os.path.join(workdir, "tmp"))
        self.assertTrue(out["isdir"])
        self.assertEqual(out["TMP"], out["TMPDIR"])
        self.assertEqual(out["TEMP"], out["TMPDIR"])
        self.assertEqual(list(self.runs.iterdir()), [])

    def test_finding2_tmp_and_temp_not_added_when_absent(self):
        out = json.loads(self.run_vendor("env").stdout)
        self.assertIsNone(out["TMP"])
        self.assertIsNone(out["TEMP"])

    def test_finding4_large_output_is_scanned_in_linear_time(self):
        patterns = CursorAdapter("/x").refusal_patterns() + ((re.compile("never-present"), "vendor-error"),)
        started = time.monotonic()
        result = self.run_vendor("big", refusal_patterns=patterns, timeout_s=60)
        self.assertEqual(len(result.stdout), 3_900_000)
        self.assertLess(time.monotonic() - started, 5)

    def test_finding8_runner_error_carries_workdir(self):
        with self.assertRaises(s.LaneError) as cm:
            self.run_vendor("refuse", refusal_patterns=((re.compile("login keychain is locked"), "not-signed-in"),))
        self.assertTrue(cm.exception.workdir.startswith(str(self.runs)))


class ProfileR2Tests(unittest.TestCase):
    USER = "/private/var/folders/ab/abcdef0123"

    def profile(self, loopback=False):
        return s.build_profile(s.SandboxSpec("/bin/echo", loopback=loopback),
                               workdir=self.USER + "/T/cortados-vendor-1", home="/Users/test", user_temp=self.USER)

    def test_finding2_temp_root_denied_then_workdir_allowed(self):
        p = self.profile()
        for verb in ("file-read*", "file-write*"):
            deny = re.search(r"\(deny " + re.escape(verb) + r" [^\n]*", p)
            self.assertIsNotNone(deny, verb)
            for path in (self.USER, "/var/folders/ab/abcdef0123", "/private/tmp", "/tmp"):
                self.assertIn('(subpath "%s")' % path, deny.group(0))
            allow = p[p.index("(allow " + verb, deny.end()):].split("\n", 1)[0]
            self.assertIn('(subpath "%s/T/cortados-vendor-1")' % self.USER, allow)
            self.assertNotIn('(subpath "%s/T")' % self.USER, allow)
            self.assertNotIn('(subpath "%s")' % self.USER, allow)
        self.assertNotIn('(subpath "/private/var/folders")', p)

    def test_finding2_user_temp_root_is_parent_of_T(self):
        with patch.object(s.tempfile, "gettempdir", return_value="/var/folders/ab/abcdef0123/T"), \
                patch.object(s.os.path, "realpath",
                             side_effect=lambda p: "/private" + p if p.startswith("/var/") else p):
            self.assertEqual(s.user_temp_root(), "/private/var/folders/ab/abcdef0123")

    def test_finding2_loopback_denies_known_local_services_after_allow(self):
        p = self.profile(loopback=True)
        allow = p.index('(allow network-outbound (remote ip "localhost:*"))')
        for port in (8431, 8432, 11434, 11435):
            line = '(deny network-outbound (remote ip "localhost:%d"))' % port
            self.assertIn(line, p)
            self.assertGreater(p.index(line), allow)
