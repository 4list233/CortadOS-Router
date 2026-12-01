import json
import unittest
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from unittest.mock import patch
from cortados_router import local_backend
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

    def test_175_before_start_gets_the_real_workdir_before_launch(self):
        # #175 finding 3: the driver's per-turn check (agy's dotenv guard) runs on the actual fresh workdir, after it is
        # made and before the process starts.
        seen = []

        def hook(workdir):
            self.assertTrue(Path(workdir).is_dir())
            self.assertEqual(Path(workdir).parent, self.runs)
            self.assertEqual(sorted(p.name for p in Path(workdir).iterdir()), ["tmp"])
            seen.append(workdir)
        result = self.run_vendor("success", before_start=hook)
        self.assertEqual(seen, [result.workdir])
        self.assertEqual(result.stdout, "ok\n")
        self.assertEqual(list(self.runs.iterdir()), [])

    def test_175_before_start_failure_aborts_before_launch_and_cleans(self):
        pids = self.root / "pids"

        def hook(workdir):
            raise s.LaneError("forbidden-env")
        with self.assertRaises(s.LaneError) as cm:
            self.run_vendor("timeout", timeout_s=5, args=[str(pids)], before_start=hook)
        self.assertEqual(cm.exception.kind, "forbidden-env")
        self.assertTrue(cm.exception.workdir)
        self.assertFalse(pids.exists())                 # the vendor process never ran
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
        # The backend config override points at a missing file: never the node's own ~/.config (#175 finding 2).
        with patch.dict(os.environ, {local_backend.CONFIG_ENV: os.path.join(tempfile.mkdtemp(), "none.json")}):
            p = self.profile(loopback=True)
        allow = p.index('(allow network-outbound (remote ip "localhost:*"))')
        for port in (8431, 8432, 11434, 11435):
            line = '(deny network-outbound (remote ip "localhost:%d"))' % port
            self.assertIn(line, p)
            self.assertGreater(p.index(line), allow)


# ---- Follow-ups (#175) ----
class ProfileFollowUpTests(unittest.TestCase):
    """#175 finding 2: the loopback deny list covers this repo's own vllm-mlx backend (local_backend.py, default serve
    port 8000, configurable via vllm_mlx.serve.port), which sits behind the gate's token and governor. The port is read
    through local_backend's own reader; a missing or invalid config denies the default and never fails the profile open."""
    USER = "/private/var/folders/ab/abcdef0123"
    EXAMPLE = Path(__file__).resolve().parent.parent / "tables" / "local-backend.example.json"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = Path(self.temp.name) / "local-backend.json"
        env = patch.dict(os.environ, {local_backend.CONFIG_ENV: str(self.cfg)})
        env.start()
        self.addCleanup(env.stop)

    def profile(self, loopback=True):
        return s.build_profile(s.SandboxSpec("/bin/echo", loopback=loopback),
                               workdir=self.USER + "/T/cortados-vendor-1", home="/Users/test", user_temp=self.USER)

    def denied(self, p):
        """The loopback ports denied AFTER the loopback allow, in profile order."""
        allow = p.index('(allow network-outbound (remote ip "localhost:*"))')
        return [int(m) for m in re.findall(r'\(deny network-outbound \(remote ip "localhost:(\d+)"\)\)', p[allow:])]

    def example(self, **changes):
        data = json.loads(self.EXAMPLE.read_text())
        data.update(changes)
        return data

    def test_default_port_denied_without_a_backend_config(self):
        # No file at the default path (HOME patched to an empty dir, the override removed): Ollama, no vllm-mlx.
        with patch.dict(os.environ, {"HOME": self.temp.name}):
            os.environ.pop(local_backend.CONFIG_ENV)
            ports = self.denied(self.profile())
        self.assertIn(8000, ports)
        for port in (8431, 8432, 11434, 11435):
            self.assertIn(port, ports)

    def test_configured_serve_port_denied_with_the_default(self):
        data = self.example()
        data["vllm_mlx"]["serve"]["port"] = 9123
        self.cfg.write_text(json.dumps(data))
        ports = self.denied(self.profile())
        self.assertIn(9123, ports)
        self.assertIn(8000, ports)
        self.assertEqual(len(ports), len(set(ports)))

    def test_upstream_port_denied(self):
        self.cfg.write_text(json.dumps(self.example(upstream="http://127.0.0.1:9124")))
        ports = self.denied(self.profile())
        self.assertIn(9124, ports)
        self.assertIn(8000, ports)

    def test_example_config_adds_no_duplicate(self):
        self.cfg.write_text(self.EXAMPLE.read_text())
        ports = self.denied(self.profile())
        self.assertEqual(ports.count(8000), 1)

    def test_invalid_or_missing_config_denies_default_and_never_fails_open(self):
        for content in (None, "not json", '{"backend": "vllm-mlx"}', '{"backend": "nope"}'):
            with self.subTest(content=content):
                if content is None:
                    if self.cfg.exists():
                        self.cfg.unlink()
                else:
                    self.cfg.write_text(content)
                p = self.profile()
                self.assertIn('(deny network-outbound (remote ip "localhost:8000"))', p)
                self.assertIn('(allow network-outbound (remote ip "localhost:*"))', p)

    def test_reader_failure_denies_default(self):
        with patch.object(local_backend, "load", side_effect=RuntimeError("PRIVATE")):
            ports = self.denied(self.profile())
        self.assertIn(8000, ports)

    def test_no_loopback_reads_no_backend_config(self):
        with patch.object(local_backend, "load") as load:
            p = self.profile(loopback=False)
        load.assert_not_called()
        self.assertNotIn("localhost", p)
