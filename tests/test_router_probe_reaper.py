"""Usage-probe cleanup: a probe CLI never outlives its probe (cortados_router/probe_reaper.py).

Regression for 2026-10-13: sampler daemon threads killed at interpreter exit skipped tui_capture's cleanup, leaving 47
orphaned vendor CLIs holding PTYs until every usage probe failed with "out of pty devices". The fake CLI is node,
one of the command names the reaper matches; no vendor CLI or account is touched.
"""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "cortados_router"
NODE = shutil.which("node")
# Like the real agy/claude orphans (2026-10-13): survives the PTY hangup (SIGHUP) and SIGTERM, so only an explicit
# reap kills it. A CLI that dies on SIGHUP would make the exit test pass even without the fix.
IDLE_CLI = [NODE, "-e", "process.on('SIGHUP', () => {}); process.on('SIGTERM', () => {}); setInterval(() => {}, 1000)"] if NODE else None


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, str(PLUGIN / file))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod


reaper = _load("router_probe_reaper_test", "probe_reaper.py")


def _wait_gone(proc, timeout=8.0):
    try:
        proc.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


@unittest.skipUnless(NODE, "probe_reaper tests need node as the fake vendor CLI; install node (it is a vendor-CLI dependency)")
class ProbeReaper(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="probe-reaper-"))
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill(); proc.wait()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cli_in(self, folder):
        folder.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(IDLE_CLI, cwd=folder, start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        deadline = time.time() + 5
        while proc.pid not in reaper.probe_cwd_pids(self.tmp, folder) and time.time() < deadline:
            time.sleep(0.2)
        return proc

    def _age(self, folder, seconds):
        past = time.time() - seconds
        os.utime(folder, (past, past))

    def test_exit_mid_probe_leaves_no_cli_behind(self):
        script = textwrap.dedent(f"""
            import importlib.util, os, sys, threading, time
            from pathlib import Path
            spec = importlib.util.spec_from_file_location("scarcity_exit_test", {str(PLUGIN / 'scarcity.py')!r})
            m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
            m.PROBE_DIR = Path({str(self.tmp)!r})
            threading.Thread(target=m.tui_capture, args=({IDLE_CLI!r}, "/usage", "never", dict(os.environ)),
                             kwargs={{"boot_s": 60}}, daemon=True).start()
            deadline = time.time() + 10
            while not any(m.PROBE_DIR.glob("p*")) and time.time() < deadline:
                time.sleep(0.1)
            time.sleep(1.5)
            print("probe-started" if any(m.PROBE_DIR.glob("p*")) else "probe-missing", flush=True)
            sys.exit(0)
        """)
        done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, timeout=60, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("probe-started", done.stdout, "test setup: the probe CLI never started, so exit cleanup was not exercised")
        deadline, left = time.time() + 8, None
        while time.time() < deadline:
            left = reaper.probe_cwd_pids(self.tmp)
            if not left:
                break
            time.sleep(0.5)
        self.assertEqual(left, [], "probe_reaper: a process exiting mid-probe must reap its probe CLI (atexit), "
                                   f"orphans still in {self.tmp}: {left}")

    def test_sweep_reclaims_cli_in_stale_folder(self):
        folder = self.tmp / "p11111-22222"
        proc = self._cli_in(folder)
        self._age(folder, reaper.STALE_PROBE_AGE_S + 60)
        counts = reaper.sweep_stale(self.tmp)
        self.assertTrue(_wait_gone(proc), "probe_reaper: sweep_stale must kill a CLI left in a folder older than STALE_PROBE_AGE_S")
        self.assertEqual(counts["stale"], 1)
        self.assertEqual(counts["killed"], 1)
        deadline = time.time() + 5
        while folder.exists() and time.time() < deadline:
            reaper.sweep_stale(self.tmp)
            time.sleep(0.2)
        self.assertFalse(folder.exists(), "probe_reaper: sweep_stale must remove a stale probe folder once its CLI is gone")

    def test_sweep_spares_fresh_and_tracked_folders(self):
        fresh = self.tmp / "p33333-44444"
        fresh_proc = self._cli_in(fresh)
        tracked = self.tmp / "p55555-66666"
        tracked_proc = self._cli_in(tracked)
        self._age(tracked, reaper.STALE_PROBE_AGE_S + 60)
        reaper.track(tracked_proc.pid, -1, tracked, self.tmp)
        try:
            counts = reaper.sweep_stale(self.tmp)
        finally:
            reaper.untrack(tracked_proc.pid)
        self.assertEqual(counts, {"stale": 0, "killed": 0, "removed": 0},
                         "probe_reaper: sweep_stale must never touch a probe that may still be running")
        self.assertIsNone(fresh_proc.poll(), "probe_reaper: a folder younger than STALE_PROBE_AGE_S belongs to a live probe")
        self.assertIsNone(tracked_proc.poll(), "probe_reaper: a folder tracked by this process belongs to a live probe")

    def test_staleness_ignores_owner_pid_in_folder_name(self):
        folder = self.tmp / f"p{os.getpid()}-77777"     # owner pid alive (this test), but the folder is old: still stale
        folder.mkdir()
        self._age(folder, reaper.STALE_PROBE_AGE_S + 60)
        counts = reaper.sweep_stale(self.tmp)
        self.assertEqual(counts["removed"], 1, "probe_reaper: staleness is by folder age, never by the (reusable) owner pid")


if __name__ == "__main__":
    unittest.main()


class FixedFolderHelpers(unittest.TestCase):
    """#144 fix round 6: the agy probe's shared fixed folder is checked read-only and never swept by cwd."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="probe-reaper-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], cwd=str(self.tmp))
        self.addCleanup(lambda: (self.proc.poll() is None and self.proc.kill(), self.proc.wait()))
        deadline = time.time() + 10
        while reaper.process_identity(self.proc.pid) is None and time.time() < deadline:
            time.sleep(0.05)

    def test_cwd_pids_in_lists_any_command(self):
        deadline = time.time() + 10
        while self.proc.pid not in reaper.cwd_pids_in(self.tmp) and time.time() < deadline:
            time.sleep(0.1)
        self.assertIn(self.proc.pid, reaper.cwd_pids_in(self.tmp))      # python, not one of PROBE_COMMANDS
        empty = self.tmp / "empty"
        empty.mkdir()
        self.assertEqual(reaper.cwd_pids_in(empty), [])

    def test_process_identity(self):
        uid, start = reaper.process_identity(self.proc.pid)
        self.assertEqual(uid, os.geteuid())
        self.assertRegex(start, r"\d{4}$")
        self.proc.kill(); self.proc.wait()
        self.assertIsNone(reaper.process_identity(self.proc.pid))

    def test_reap_without_a_probe_dir_kills_no_bystander_by_cwd(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], cwd=str(self.tmp))
        r, w = os.pipe()
        os.close(w)
        reaper.reap(child.pid, r, None)
        self.assertIsNotNone(child.poll())                # the probe's own child: reaped
        self.assertIsNone(self.proc.poll())               # a process in the same folder: untouched


class OneCleanupClaim(unittest.TestCase):
    """#144 fix round 8: a probe's normal reap and the exit-time reaper share one claim per child, so no signal (and no
    second fd close) reaches a pid or pgid after the child was reaped: a reaped pid may already belong to someone else."""

    PID, FD = 424242, 4242

    def _run(self, normal_first):
        from unittest import mock
        import threading
        events, lock = [], threading.Lock()
        real_sleep = time.sleep
        reaped = {"done": False}
        started = threading.Event()
        other = []

        def log(*e):
            with lock:
                events.append(e)

        def waitpid(pid, flags):
            if reaped["done"]:
                raise ChildProcessError()
            reaped["done"] = True
            log("reaped", pid)
            return pid, 0

        def shutdown():
            started.set()
            reaper._reap_active()

        def sleep(s):
            # the first path is mid-reap (between SIGTERM and SIGKILL): the other path runs now, as in the reproduction
            if not other:
                t = threading.Thread(target=shutdown if normal_first else lambda: (started.set(), reaper.reap(
                    self.PID, self.FD, None, None, claim=claim)))
                other.append(t); t.start(); started.wait(5); real_sleep(0.2)

        with mock.patch.object(reaper.os, "kill", lambda p, s: log("kill", p, s)), \
                mock.patch.object(reaper.os, "killpg", lambda p, s: log("killpg", p, s)), \
                mock.patch.object(reaper.os, "close", lambda fd: log("close", fd)), \
                mock.patch.object(reaper.os, "waitpid", waitpid), \
                mock.patch.object(reaper.time, "sleep", sleep):
            claim = reaper.track(self.PID, self.FD, None, None)
            if normal_first:
                reaper.reap(self.PID, self.FD, None, None, claim=claim)
            else:
                reaper._reap_active()
            for t in other:
                t.join(10)
        self.assertNotIn(self.PID, reaper._active)
        kinds = [e[0] for e in events]
        self.assertEqual(kinds.count("reaped"), 1, events)
        after = kinds[kinds.index("reaped"):]
        self.assertFalse({"kill", "killpg", "close"} & set(after),
                         f"probe_reaper: nothing may be signalled or closed after the child was reaped: {events}")
        self.assertEqual(kinds.count("kill") + kinds.count("killpg"), 4, events)   # SIGTERM + SIGKILL, child + group, once
        self.assertEqual(kinds.count("close"), 1, events)

    def test_shutdown_during_normal_reap_signals_nothing_after_reap(self):
        self._run(normal_first=True)

    def test_normal_reap_during_shutdown_signals_nothing_after_reap(self):
        self._run(normal_first=False)


class ScopedDescendantKill(unittest.TestCase):
    """#110: a reap's SIGKILL pass runs 1.5 s after the descendant snapshot its SIGTERM pass used. A descendant that
    exited in that window may have had its pid reissued to an unrelated process (another suite's runner, a child
    task); the pass must signal only pids whose start time is still the one the snapshot saw, and never pid 0 or 1
    (0 is the caller's own group to kill(2))."""

    PID = 515151
    TREE = ("  PID  PPID                  STARTED\n"
            "515151     1 Tue Dec  1 16:00:00 2026\n"
            "   777 515151 Tue Dec  1 16:00:01 2026\n"
            "   778 515151 Tue Dec  1 16:00:02 2026\n"
            "   900   778 Tue Dec  1 16:00:03 2026\n")
    # the recheck before SIGKILL: 777 is now a process started half an hour later (a reused pid), 900 is gone
    RECHECK = ("  PID                  STARTED\n"
               "515151 Tue Dec  1 16:00:00 2026\n"
               "   777 Tue Dec  1 16:30:00 2026\n"
               "   778 Tue Dec  1 16:00:02 2026\n")

    def _reap(self, snapshots):
        from unittest import mock
        events, calls = [], []
        feed = iter(snapshots)

        def run(argv, **kw):
            calls.append(list(argv))
            text = next(feed)
            if isinstance(text, Exception):
                raise text
            return subprocess.CompletedProcess(argv, 0, stdout=text, stderr="")

        with mock.patch.object(reaper.subprocess, "run", run), \
                mock.patch.object(reaper.os, "kill", lambda p, s: events.append(("kill", p, s))), \
                mock.patch.object(reaper.os, "killpg", lambda p, s: events.append(("killpg", p, s))), \
                mock.patch.object(reaper.os, "close", lambda fd: None), \
                mock.patch.object(reaper.os, "waitpid", lambda pid, flags: (pid, 0)), \
                mock.patch.object(reaper.time, "sleep", lambda s: None), \
                mock.patch.object(reaper, "probe_cwd_pids", lambda *a, **k: []):
            reaper._reap_claimed(self.PID, 7, Path("/nonexistent/probe"), Path("/nonexistent/probe/p1"))
        return events, calls

    def _signalled(self, events, sig):
        return sorted(p for kind, p, s in events if kind == "kill" and s == sig)

    def test_sigkill_pass_skips_a_descendant_pid_that_was_reissued(self):
        import signal
        events, calls = self._reap([self.TREE, self.RECHECK])
        self.assertEqual(self._signalled(events, signal.SIGTERM), [777, 778, 900, self.PID])
        self.assertEqual(self._signalled(events, signal.SIGKILL), [778, self.PID],
                         "probe_reaper: a pid whose start time changed since the snapshot is another process (#110)")
        self.assertEqual([e for e in events if e[0] == "killpg"],
                         [("killpg", self.PID, signal.SIGTERM), ("killpg", self.PID, signal.SIGKILL)])
        self.assertEqual(len(calls), 2, calls)      # one snapshot, one recheck: no per-pid ps storm

    def test_sigkill_pass_signals_no_snapshot_pid_when_the_recheck_fails(self):
        import signal
        events, _ = self._reap([self.TREE, OSError("ps missing")])
        self.assertEqual(self._signalled(events, signal.SIGTERM), [777, 778, 900, self.PID])
        self.assertEqual(self._signalled(events, signal.SIGKILL), [self.PID],
                         "probe_reaper: without a recheck no snapshot pid is signalled (the cwd pass still reaps orphans)")

    def test_pid_zero_and_one_are_never_signalled_even_when_ps_lists_them(self):
        import signal
        planted = self.TREE + "     0 515151 Tue Dec  1 16:00:04 2026\n     1 515151 Tue Dec  1 16:00:05 2026\n"
        events, _ = self._reap([planted, self.RECHECK])
        for kind, p, s in events:
            self.assertGreater(p, 1, f"probe_reaper: {kind}({p}, {s}) would reach the caller's own group or launchd")
