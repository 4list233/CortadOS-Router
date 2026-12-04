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
    """#110: every individual pid a reap signals comes from a listing (ps, lsof) taken earlier. One that exited since may
    have had its pid reissued to an unrelated process (another suite's runner, a child task), so each signal is sent
    only to a pid whose start time is still the listed one, and never to pid 0 (the caller's own group) or 1. A check
    that cannot be made signals nobody, is retried a bounded number of times, and is then reported, not swallowed."""

    PID = 515151
    TREE = ("  PID  PPID                  STARTED\n"
            "515151     1 Tue Dec  1 16:00:00 2026\n"
            "   777 515151 Tue Dec  1 16:00:01 2026\n"
            "   778 515151 Tue Dec  1 16:00:02 2026\n"
            "   900   778 Tue Dec  1 16:00:03 2026\n")
    # nothing changed since TREE
    SAME = ("  PID                  STARTED\n"
            "515151 Tue Dec  1 16:00:00 2026\n"
            "   777 Tue Dec  1 16:00:01 2026\n"
            "   778 Tue Dec  1 16:00:02 2026\n"
            "   900 Tue Dec  1 16:00:03 2026\n")
    # 777 is now a process started half an hour later (a reused pid), 900 is gone
    RECHECK = ("  PID                  STARTED\n"
               "515151 Tue Dec  1 16:00:00 2026\n"
               "   777 Tue Dec  1 16:30:00 2026\n"
               "   778 Tue Dec  1 16:00:02 2026\n")
    NO_CWD = "p1\nfcwd\nn/\n"

    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="probe-reaper-")))     # lsof prints resolved paths
        self.addCleanup(shutil.rmtree, self.root, True)
        self.folder = self.root / "p1-1"
        self.folder.mkdir()
        self.err = ""

    def _faked(self, ps, lsof):
        """Patches: `ps` feeds successive ps calls (text, (rc, text) or an exception; the last one repeats), `lsof` the
        lsof calls the same way; signals are recorded, none is sent."""
        from unittest import mock
        import contextlib
        events, calls = [], []
        feeds = {"ps": list(ps), "lsof": list(lsof)}

        def run(argv, **kw):
            name = os.path.basename(argv[0])
            calls.append(name)
            feed = feeds[name]
            item = feed.pop(0) if len(feed) > 1 else feed[0]
            if isinstance(item, Exception):
                raise item
            rc, text = item if isinstance(item, tuple) else (0, item)
            return subprocess.CompletedProcess(argv, rc, stdout=text, stderr="")

        @contextlib.contextmanager
        def patches():
            with mock.patch.object(reaper.subprocess, "run", run), \
                    mock.patch.object(reaper.os, "kill", lambda p, s: events.append(("kill", p, s))), \
                    mock.patch.object(reaper.os, "killpg", lambda p, s: events.append(("killpg", p, s))), \
                    mock.patch.object(reaper.os, "close", lambda fd: None), \
                    mock.patch.object(reaper.os, "waitpid", lambda pid, flags: (pid, 0)), \
                    mock.patch.object(reaper.time, "sleep", lambda s: None):
                yield
        return patches(), events, calls

    def _reap(self, ps, lsof=None):
        import contextlib
        import io
        patches, events, calls = self._faked(ps, lsof or [self.NO_CWD])
        err = io.StringIO()
        with patches, contextlib.redirect_stderr(err):
            left = reaper.reap(self.PID, 7, self.root, self.folder)
        self.err = err.getvalue()
        return events, calls, left

    def _signalled(self, events, sig):
        return sorted(p for kind, p, s in events if kind == "kill" and s == sig)

    def test_every_descendant_is_signalled_when_nothing_changed(self):
        import signal
        events, calls, left = self._reap([self.TREE, self.SAME])
        for sig in (signal.SIGTERM, signal.SIGKILL):
            self.assertEqual(self._signalled(events, sig), [777, 778, 900, self.PID])
        self.assertEqual([e for e in events if e[0] == "killpg"],
                         [("killpg", self.PID, signal.SIGTERM), ("killpg", self.PID, signal.SIGKILL)])
        self.assertFalse(left)
        self.assertEqual(self.err, "")
        self.assertLessEqual(calls.count("ps"), 5, calls)      # listings, never one ps per pid

    def test_sigkill_pass_skips_a_descendant_pid_that_was_reissued(self):
        import signal
        events, _, left = self._reap([self.TREE, self.SAME, self.RECHECK])
        self.assertEqual(self._signalled(events, signal.SIGTERM), [777, 778, 900, self.PID])
        self.assertEqual(self._signalled(events, signal.SIGKILL), [778, self.PID],
                         "probe_reaper: a pid whose start time changed since the snapshot is another process (#110)")
        self.assertFalse(left, "a descendant that is gone is not a leftover")

    def test_sigterm_pass_skips_a_descendant_pid_that_was_reissued(self):
        import signal
        events, _, _ = self._reap([self.TREE, self.RECHECK])
        self.assertEqual(self._signalled(events, signal.SIGTERM), [778, self.PID],
                         "probe_reaper: the SIGTERM pass too signals only the process the snapshot saw (#110)")

    def test_cwd_pass_skips_a_pid_that_was_reissued_after_lsof_listed_it(self):
        import signal
        bare = "  PID  PPID                  STARTED\n515151     1 Tue Dec  1 16:00:00 2026\n"
        before = "  PID                  STARTED\n  4001 Tue Dec  1 16:00:09 2026\n  4002 Tue Dec  1 16:00:09 2026\n"
        after = "  PID                  STARTED\n  4001 Tue Dec  1 16:45:00 2026\n  4002 Tue Dec  1 16:00:09 2026\n"
        lsof = f"p4001\nfcwd\nn{self.folder}\np4002\nfcwd\nn{self.folder}\n"
        patches, events, _ = self._faked([bare, before, after], [lsof, f"p4002\nfcwd\nn{self.folder}\n"])
        with patches:
            reaper.reap(self.PID, 7, self.root, self.folder)
        self.assertNotIn(4001, self._signalled(events, signal.SIGKILL),
                         "probe_reaper: the cwd pass kills only the process lsof listed (#110)")
        self.assertIn(4002, self._signalled(events, signal.SIGKILL))

    def test_stale_sweep_skips_a_pid_that_was_reissued_after_lsof_listed_it(self):
        import signal
        os.utime(self.folder, (1, 1))
        before = "  PID                  STARTED\n  4001 Tue Dec  1 16:00:09 2026\n"
        after = "  PID                  STARTED\n  4001 Tue Dec  1 16:45:00 2026\n"
        patches, events, _ = self._faked([before, after], [f"p4001\nfcwd\nn{self.folder}\n", self.NO_CWD])
        with patches:
            reaper.sweep_stale(self.root)
        self.assertEqual(self._signalled(events, signal.SIGKILL), [])

    def test_a_ps_that_exits_nonzero_is_a_failed_recheck_whatever_it_printed(self):
        import signal
        events, _, left = self._reap([self.TREE, (1, self.SAME)])
        self.assertEqual(self._signalled(events, signal.SIGTERM), [self.PID])
        self.assertEqual(self._signalled(events, signal.SIGKILL), [self.PID])
        self.assertTrue(left)

    def test_one_failed_recheck_is_retried(self):
        import signal
        events, _, left = self._reap([self.TREE, OSError("ps"), self.SAME, OSError("ps"), self.SAME])
        for sig in (signal.SIGTERM, signal.SIGKILL):
            self.assertEqual(self._signalled(events, sig), [777, 778, 900, self.PID])
        self.assertFalse(left)

    def test_a_lasting_recheck_failure_signals_no_stranger_and_is_reported(self):
        import signal
        events, calls, left = self._reap([self.TREE, OSError("ps missing")])
        self.assertEqual(self._signalled(events, signal.SIGTERM), [self.PID])
        self.assertEqual(self._signalled(events, signal.SIGKILL), [self.PID])
        self.assertTrue(left, "probe_reaper: an unverifiable descendant is reported to the caller")
        self.assertIn("cleanup incomplete", self.err)
        self.assertLess(calls.count("ps"), 30, "bounded")
        with self.assertRaises(OSError):
            self.folder.rmdir()                        # the folder stays, so the stale sweep finds the leftovers

    def test_a_failed_first_snapshot_is_reported(self):
        _, _, left = self._reap([OSError("ps missing")])
        self.assertTrue(left)
        self.assertIn("cleanup incomplete", self.err)

    def test_a_failed_lsof_is_reported(self):
        for bad in (OSError("lsof"), (2, "")):
            with self.subTest(bad=bad):
                _, _, left = self._reap([self.TREE, self.SAME], [bad])
                self.assertTrue(left)

    def test_the_second_cleanup_path_of_one_child_learns_the_same_outcome(self):
        import contextlib
        import io
        patches, _, _ = self._faked([self.TREE, OSError("ps missing")], [self.NO_CWD])
        claim = reaper.track(self.PID, 7, self.folder, self.root)
        with patches, contextlib.redirect_stderr(io.StringIO()):
            first = reaper.reap(self.PID, 7, self.root, self.folder, claim=claim)
            second = reaper.reap(self.PID, 7, self.root, self.folder, claim=claim)
        self.assertTrue(first)
        self.assertEqual(first, second)

    def test_pid_zero_and_one_are_never_signalled_even_when_ps_lists_them(self):
        extra = "     0 {}Tue Dec  1 16:00:04 2026\n     1 {}Tue Dec  1 16:00:05 2026\n"
        events, _, _ = self._reap([self.TREE + extra.format("515151 ", "515151 "), self.SAME + extra.format("", "")])
        for kind, p, s in events:
            self.assertGreater(p, 1, f"probe_reaper: {kind}({p}, {s}) would reach the caller's own group or launchd")

    def test_a_planted_leftover_record_cannot_name_a_bad_pid_or_a_stranger(self):
        import json
        os.utime(self.folder, (1, 1))
        (self.folder / reaper.LEFTOVER_RECORD).write_text(json.dumps(
            [[0, "x"], [1, "x"], [-5, "x"], [True, "x"], ["9", "x"], [777, "Tue Dec 1 16:00:01 2026"], [778], None]))
        os.utime(self.folder, (1, 1))
        patches, events, _ = self._faked([self.RECHECK], [self.NO_CWD])
        with patches:
            reaper.sweep_stale(self.root)
        self.assertEqual([e for e in events if e[0] == "kill"], [])


class LeftoverHelper(unittest.TestCase):
    """#110 review: an owned helper that ignores SIGTERM, left the group and changed cwd is reachable only through the
    descendant snapshot. When its recheck fails at reap time, the next stale sweep must still end it (2026-09-26)."""

    HELPER = "import signal,sys,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('up', flush=True); time.sleep(300)"

    def test_the_stale_sweep_ends_a_helper_whose_recheck_failed_at_reap_time(self):
        import contextlib
        import io
        from unittest import mock
        root = Path(tempfile.mkdtemp(prefix="probe-reaper-"))
        self.addCleanup(shutil.rmtree, root, True)
        folder = root / "p1-1"
        folder.mkdir()
        parent = subprocess.Popen(
            [sys.executable, "-c",
             "import subprocess,sys,time\n"
             f"p = subprocess.Popen([sys.executable, '-c', {self.HELPER!r}], cwd='/', start_new_session=True,"
             " stdout=subprocess.PIPE)\n"
             "p.stdout.readline(); print(p.pid, flush=True); time.sleep(300)"],
            cwd=str(folder), start_new_session=True, stdout=subprocess.PIPE)
        self.addCleanup(lambda: (parent.poll() is None and parent.kill(), parent.wait(), parent.stdout.close()))
        helper = int(parent.stdout.readline())
        ident = reaper.process_identity(helper)

        def end_helper():
            if reaper.process_identity(helper) == ident:
                os.kill(helper, 9)
        self.addCleanup(end_helper)
        r, w = os.pipe()
        os.close(w)
        with mock.patch.object(reaper, "start_times", lambda: None), contextlib.redirect_stderr(io.StringIO()):
            left = reaper.reap(parent.pid, r, root, folder)
        self.assertTrue(left)
        self.assertEqual(reaper.process_identity(helper), ident, "unverified: not signalled at reap time")
        os.utime(folder, (1, 1))
        self.assertEqual(reaper.sweep_stale(root)["killed"], 1)
        deadline = time.time() + 5
        while reaper.process_identity(helper) == ident and time.time() < deadline:
            time.sleep(0.1)
        self.assertNotEqual(reaper.process_identity(helper), ident, "probe_reaper: the stale sweep ends the leftover helper")
        self.assertFalse(folder.exists())


if __name__ == "__main__":
    unittest.main()
