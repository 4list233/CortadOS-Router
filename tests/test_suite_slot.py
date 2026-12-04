"""#110: one full-suite slot per host (scripts/suite_slot.py). Real processes on a throwaway slot directory.

No test touches the host's real slot: every run gets CORTADOS_SUITE_SLOT_DIR, and the variables of an outer slot or gate
(this suite itself runs inside the slot) are removed first.
"""
from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "suite_slot.py"
DEADLINE_S = 30.0

# Waits (bounded) for the file argv[2] after announcing itself in argv[1].
HOLD = ("import os,sys,time\n"
        "open(sys.argv[1],'a').write('%d\\n' % os.getpid())\n"
        "end=time.monotonic()+60\n"
        "while not os.path.exists(sys.argv[2]) and time.monotonic()<end: time.sleep(0.02)\n")


def alive(pid: int) -> bool:
    out = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


class SlotBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="cortados-test-slot-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.slot = self.root / "slot"
        self.log = self.root / "log"

    def env(self, **extra):
        env = dict(os.environ)
        for k in ("CORTADOS_SUITE_SLOT_TOKEN", "CSTACK_STEP_WAIT_FILE"):
            env.pop(k, None)
        env["CORTADOS_SUITE_SLOT_DIR"] = str(self.slot)
        env.update(extra)
        return env

    def argv(self, *command, options=()):
        return [sys.executable, "-B", str(SCRIPT), "run", "--grace", "1", *options, "--", *map(str, command)]

    def start(self, *command, options=(), env=None):
        p = subprocess.Popen(self.argv(*command, options=options), env=env or self.env(), cwd=str(self.root),
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self._end, p)
        return p

    def _end(self, p):
        if p.poll() is None:
            p.kill()                # our own unreaped child; the guard then ends the command's group
        p.wait()
        p.stdout.close()
        p.stderr.close()

    def run_slot(self, *command, options=(), env=None):
        return subprocess.run(self.argv(*command, options=options), env=env or self.env(), cwd=str(self.root),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=DEADLINE_S * 2)

    def py(self, code, *args):
        return (sys.executable, "-B", "-c", code, *args)

    def hold(self, name, **kw):
        """A holder: announces its pid in <name>.up and runs until <name>.go exists."""
        return self.start(*self.py(HOLD, self.root / f"{name}.up", self.root / f"{name}.go"),
                          options=("--label", name), **kw)

    def go(self, name):
        (self.root / f"{name}.go").touch()

    def await_(self, predicate, what):
        end = time.monotonic() + DEADLINE_S
        while time.monotonic() < end:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        self.fail(f"timed out waiting for {what}")

    def up(self, name):
        path = self.root / f"{name}.up"
        return int(self.await_(lambda: path.exists() and path.read_text().strip(), f"{name} to run"))

    def status(self):
        r = subprocess.run([sys.executable, "-B", str(SCRIPT), "status"], env=self.env(), capture_output=True,
                           text=True, timeout=DEADLINE_S)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def queued(self):
        return [q["label"] for q in self.status()["queue"]]

    def await_queue(self, labels):
        self.await_(lambda: self.queued() == labels, f"queue {labels}")


class WaitLimit(unittest.TestCase):
    def test_default_and_environment_override_and_cli_precedence(self):
        import importlib.util
        from unittest.mock import patch
        spec = importlib.util.spec_from_file_location("suite_slot_limits", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for env, options, want in (({}, [], 14400),
                                  ({"CORTADOS_SUITE_SLOT_MAX_WAIT": "12"}, [], 12),
                                  ({"CORTADOS_SUITE_SLOT_MAX_WAIT": "12"}, ["--max-wait", "3"], 3)):
            with patch.dict(os.environ, env, clear=True), patch.object(mod, "cmd_run", return_value=0) as run:
                self.assertEqual(mod.main(["run", *options, "--", "true"]), 0)
                self.assertEqual(run.call_args[0][0].max_wait, want)

    def test_default_timeout_message(self):
        import importlib.util
        from unittest.mock import patch, MagicMock
        from types import SimpleNamespace
        spec = importlib.util.spec_from_file_location("suite_slot_timeout", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        args = SimpleNamespace(max_wait=14400, command=["true"], label=None, grace=1)
        env = {k: v for k, v in os.environ.items() if k != mod.TOKEN_ENV}     # the suite itself may run inside the slot
        with patch.dict(os.environ, env, clear=True), patch.object(mod, "Slot", return_value=MagicMock()), \
                patch.object(mod, "about", return_value={}), \
                patch.object(mod, "wait_for_slot", side_effect=mod.TimedOut), \
                patch.object(mod, "read_json", return_value=(None, "missing")), \
                patch.object(mod.signal, "signal"), patch.object(mod, "say") as say:
            self.assertEqual(mod.cmd_run(args), 75)
            self.assertIn("suite slot busy after 4 h", say.call_args[0][0])


class ExitAndSignals(SlotBase):
    def test_exit_codes(self):
        for code, want in (("raise SystemExit(0)", 0), ("raise SystemExit(7)", 7),
                           ("import os;os.kill(os.getpid(),9)", 137), ("import os;os.kill(os.getpid(),15)", 143)):
            self.assertEqual(self.run_slot(*self.py(code)).returncode, want, code)

    def test_a_command_that_cannot_start_is_never_a_pass_and_frees_the_slot(self):
        self.assertEqual(self.run_slot(self.root / "absent").returncode, 127)
        plain = self.root / "plain"
        plain.write_text("x")
        self.assertEqual(self.run_slot(plain).returncode, 126)
        self.assertEqual(self.status()["state"], "free")

    def test_stdio_is_inherited(self):
        r = subprocess.run(self.argv(*self.py("import sys;print(sys.stdin.read().upper());print('e',file=sys.stderr)")),
                           env=self.env(), input="abc", capture_output=True, text=True, timeout=DEADLINE_S)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "ABC\n", "e\n"))

    def test_the_command_runs_in_its_own_group(self):
        r = self.run_slot(*self.py("import os;print(os.getpgrp())"))
        self.assertNotEqual(int(r.stdout), os.getpgrp())

    def test_the_lock_is_not_inherited_by_the_command(self):
        code = ("import os,sys\nst=os.stat(sys.argv[1])\n"
                "for fd in range(3,256):\n"
                "  try: f=os.fstat(fd)\n"
                "  except OSError: continue\n"
                "  if (f.st_dev,f.st_ino)==(st.st_dev,st.st_ino): print('LEAK')\n")
        r = subprocess.run(self.argv(*self.py(code, self.slot / "slot.lock")), env=self.env(), capture_output=True,
                           text=True, timeout=DEADLINE_S)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)

    def test_term_and_int_reach_the_group_and_set_the_exit_code(self):
        for sig, want in ((signal.SIGTERM, 143), (signal.SIGINT, 130)):
            for f in self.root.glob("a.*"):
                f.unlink()
            p = self.hold("a")
            pid = self.up("a")
            p.send_signal(sig)
            self.assertEqual(p.wait(DEADLINE_S), want)
            self.assertFalse(alive(pid))
            self.assertEqual(self.status()["state"], "free")

    def test_term_ends_a_survivor_that_ignores_it(self):
        code = ("import os,signal,subprocess,sys,time\n"
                "signal.signal(signal.SIGTERM,signal.SIG_IGN)\n"
                "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])\n"
                "open(sys.argv[1],'w').write('%d' % c.pid)\ntime.sleep(60)\n")
        p = self.start(*self.py(code, self.root / "a.up"))
        pid = self.up("a")
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(DEADLINE_S), 137)
        self.assertFalse(alive(pid))
        self.assertEqual(self.status()["state"], "free")

    def test_term_while_waiting_leaves_the_queue_and_never_runs(self):
        self.hold("a")
        self.up("a")
        b = self.hold("b")
        self.await_queue(["b"])
        b.send_signal(signal.SIGTERM)
        self.assertEqual(b.wait(DEADLINE_S), 143)
        self.assertEqual(self.queued(), [])
        self.assertFalse((self.root / "b.up").exists())


class SlotExclusion(SlotBase):
    def test_contenders_never_overlap(self):
        code = ("import os,sys,time\n"
                "fd=os.open(sys.argv[1],os.O_CREAT|os.O_EXCL|os.O_WRONLY)\n"     # fails (exit 1) on an overlap
                "end=time.monotonic()+0.15\n"
                "while time.monotonic()<end: time.sleep(0.02)\n"
                "os.close(fd);os.unlink(sys.argv[1])\n")
        ps = [self.start(*self.py(code, self.root / "marker")) for _ in range(5)]
        self.assertEqual([p.wait(DEADLINE_S) for p in ps], [0] * 5)

    def test_cold_start_create_race(self):
        """macOS: open(O_CREAT) of a name another process is creating may fail with ENOENT (14 of 480 cold starts)."""
        code = ("import os,sys\nsys.path.insert(0,sys.argv[1])\nimport suite_slot\n"
                "real,failed=os.open,set()\n"
                "def racing(path,flags,*a,**k):\n"
                "  if flags & os.O_CREAT and path in ('queue.lock','slot.lock') and path not in failed:\n"
                "    failed.add(path); raise FileNotFoundError(2,'raced',path)\n"
                "  return real(path,flags,*a,**k)\n"
                "os.open=racing\nsuite_slot.Slot()\nprint(sorted(failed))\n")
        r = subprocess.run(self.py(code, str(SCRIPT.parent)), env=self.env(), capture_output=True, text=True,
                           timeout=DEADLINE_S)
        self.assertEqual((r.returncode, r.stdout), (0, "['queue.lock', 'slot.lock']\n"), r.stderr)

    def test_fifo_order(self):
        self.hold("a")
        self.up("a")
        ps = []
        for i, name in enumerate("bcd"):
            ps.append(self.start(*self.py("import sys;open(sys.argv[1],'a').write(sys.argv[2])", self.log, name),
                                 options=("--label", name)))
            self.await_queue(list("bcd"[:i + 1]))
        self.go("a")
        self.assertEqual([p.wait(DEADLINE_S) for p in ps], [0, 0, 0])
        self.assertEqual(self.log.read_text(), "bcd")

    def test_a_killed_holder_frees_the_slot_only_after_its_group_is_gone(self):
        a = self.hold("a")
        pid = self.up("a")
        b = self.start(*self.py("import subprocess,sys;print(subprocess.run(['/bin/ps','-o','stat=','-p',sys.argv[1]],"
                                "capture_output=True,text=True).stdout.strip())", pid))
        self.await_(lambda: self.status()["queue"], "b to queue")
        a.kill()
        out, _ = b.communicate(timeout=DEADLINE_S)
        self.assertEqual(b.returncode, 0)
        self.assertIn(out.strip()[:1], ("", "Z"), "the dead holder's command still ran when the next one started")

    def test_a_killed_holders_group_kill_does_not_orphan_the_command(self):
        """The gate's timeout: SIGKILL to the wrapper's whole process group."""
        a = subprocess.Popen(self.argv(*self.py(HOLD, self.root / "a.up", self.root / "a.go")), env=self.env(),
                             start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(a.wait)
        self.addCleanup(a.kill)
        pid = self.up("a")
        os.killpg(a.pid, signal.SIGKILL)
        self.await_(lambda: not alive(pid), "the command to end")
        self.await_(lambda: self.status()["state"] == "free", "the slot to be free")

    def test_a_killed_guard_frees_the_slot_and_is_not_a_pass(self):
        a = self.start(*self.py("import os,sys,time\nopen(sys.argv[1],'w').write('%d' % os.getppid())\ntime.sleep(60)",
                                self.root / "a.up"))
        guard = self.up("a")
        self.assertEqual(os.getpgid(guard), guard)
        os.kill(guard, signal.SIGKILL)
        self.assertEqual(a.wait(DEADLINE_S), 137)
        self.assertEqual(self.status()["state"], "free")

    def test_a_killed_waiter_is_skipped(self):
        self.hold("a")
        self.up("a")
        b = self.hold("b")
        self.await_queue(["b"])
        c = self.start(sys.executable, "-c", "", options=("--label", "c"))
        self.await_queue(["b", "c"])
        b.kill()
        b.wait()
        self.await_queue(["c"])
        self.go("a")
        self.assertEqual(c.wait(DEADLINE_S), 0)
        self.assertFalse((self.root / "b.up").exists())
        self.assertEqual(list(self.slot.glob("ticket-*")), [], "the dead ticket is swept once its lock is free")

    def test_a_daemon_outside_the_group_does_not_hold_the_slot(self):
        code = ("import subprocess,sys\n"
                "p=subprocess.Popen([sys.executable,'-c',sys.argv[1],*sys.argv[2:]],start_new_session=True,"
                "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n")
        self.addCleanup(self.go, "d")
        r = self.run_slot(*self.py(code, HOLD, self.root / "d.up", self.root / "d.go"))
        self.assertEqual(r.returncode, 0, r.stderr)
        pid = self.up("d")
        self.assertEqual(self.run_slot(sys.executable, "-c", "").returncode, 0)
        self.assertTrue(alive(pid), "a process outside the group is not ours to end")

    def test_a_process_left_in_the_group_is_ended_before_the_release(self):
        code = ("import subprocess,sys\n"
                "p=subprocess.Popen([sys.executable,'-c','import signal,time;signal.signal(15,signal.SIG_IGN);"
                "print(1,flush=True);time.sleep(60)'],stdout=subprocess.PIPE)\n"
                "p.stdout.readline()\nopen(sys.argv[1],'w').write('%d' % p.pid)\n")
        r = self.run_slot(*self.py(code, self.root / "a.up"))
        self.assertEqual(r.returncode, 0, "the command's own status survives the clean-up of its leftovers")
        self.assertFalse(alive(self.up("a")))
        self.assertEqual(self.status()["state"], "free")

    def test_max_wait_exits_75_with_the_owner(self):
        self.hold("owner-label")
        self.up("owner-label")
        r = self.run_slot(sys.executable, "-c", "", options=("--max-wait", "0.3"))
        self.assertEqual(r.returncode, 75)
        self.assertIn("owner-label", r.stderr)
        self.assertEqual(self.queued(), [])

    def test_bad_max_wait_is_refused(self):
        for bad in ("nan", "-1", "inf", "x"):
            self.assertEqual(self.run_slot("true", options=("--max-wait=" + bad,)).returncode, 2, bad)

    def test_one_progress_line_per_change(self):
        self.hold("a")
        self.up("a")
        b = self.hold("b")
        self.await_queue(["b"])
        c = self.start(sys.executable, "-c", "", options=("--label", "c"))
        self.await_queue(["b", "c"])
        self.go("a")
        self.up("b")
        self.await_(lambda: self.status()["owner"]["label"] == "b", "b to own the slot")
        self.go("b")
        _, err = c.communicate(timeout=DEADLINE_S)
        lines = [x for x in err.splitlines() if "waiting" in x]
        self.assertEqual(len(lines), len(set(lines)), err)
        self.assertIn("position 2", lines[0])
        self.assertIn("position 1", lines[-1])
        self.assertLessEqual(len(lines), 4, err)
        b.wait(DEADLINE_S)


# suite_slot with a process listing that answers argv[2] from the moment argv[3] exists until argv[4] does (bounded), so
# that a group can look unkillable or unlistable. argv: scripts folder, answer, from, until, suite_slot arguments.
UNCONFIRMED = ("import json,os,sys,time\nsys.path.insert(0,sys.argv[1])\nimport suite_slot\n"
               "real,answer,end=suite_slot.live_members,json.loads(sys.argv[2]),time.monotonic()+60\n"
               "def listing(pgid):\n"
               "  stuck=os.path.exists(sys.argv[3]) and not os.path.exists(sys.argv[4]) and time.monotonic()<end\n"
               "  return answer if stuck else real(pgid)\n"
               "suite_slot.live_members=listing\nsuite_slot.KILL_WAIT_S=0.3\n"
               "sys.exit(suite_slot.main(sys.argv[5:]))\n")


class FailClosed(SlotBase):
    """The slot is held until the group is confirmed empty; an unknown answer is not "empty"."""

    def start_unconfirmed(self, answer, command):
        argv = self.py(UNCONFIRMED, str(SCRIPT.parent), json.dumps(answer), str(self.root / "a.up"),
                       str(self.root / "confirm"), "run", "--grace", "0.3", "--", *command)
        with open(self.root / "err", "w") as err:
            p = subprocess.Popen(argv, env=self.env(), cwd=str(self.root), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=err)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def stays_held_until_confirmed(self, text):
        try:
            self.await_(lambda: (self.root / "err").read_text().count(text) >= 2, "two progress lines")
            end = time.monotonic() + 1.5
            while time.monotonic() < end:
                self.assertEqual(self.status()["state"], "held")
            self.assertEqual(self.run_slot("true", options=("--max-wait", "0.2")).returncode, 75)
        finally:
            (self.root / "confirm").touch()
            self.await_(lambda: self.status()["state"] == "free", "the slot to be free")

    def holder(self):
        return self.py("import os,sys,time\nopen(sys.argv[1],'w').write('%d' % os.getppid())\ntime.sleep(60)",
                       self.root / "a.up")

    def test_after_the_guards_death(self):
        for answer, text in (([424242], "424242"), (None, "listing failed")):
            with self.subTest(answer):
                for f in ("a.up", "confirm"):
                    if (self.root / f).exists():
                        (self.root / f).unlink()
                p = self.start_unconfirmed(answer, self.holder())
                os.kill(self.up("a"), signal.SIGKILL)
                self.stays_held_until_confirmed(text)
                self.assertEqual(p.wait(DEADLINE_S), 137)

    def test_after_the_wrappers_death(self):
        for answer, text in (([424242], "424242"), (None, "listing failed")):
            with self.subTest(answer):
                for f in ("a.up", "confirm"):
                    if (self.root / f).exists():
                        (self.root / f).unlink()
                p = self.start_unconfirmed(answer, self.holder())
                self.up("a")
                p.kill()
                p.wait(DEADLINE_S)
                self.stays_held_until_confirmed(text)

    def test_after_a_term_and_then_a_kill_of_the_wrapper(self):
        """A gate's TERM, grace, KILL: the wrapper's own escalation must not have removed the guard."""
        p = self.start_unconfirmed([424242], self.holder())
        self.up("a")
        p.send_signal(signal.SIGTERM)
        time.sleep(1.5)
        p.kill()
        p.wait(DEADLINE_S)
        self.stays_held_until_confirmed("424242")

    def test_after_an_ordinary_end_keeps_the_commands_status(self):
        p = self.start_unconfirmed([424242], self.py("import sys;open(sys.argv[1],'w').write('1');sys.exit(7)",
                                                     self.root / "a.up"))
        self.stays_held_until_confirmed("424242")
        self.assertEqual(p.wait(DEADLINE_S), 7)

    def test_a_stopped_group_still_ends_after_a_term(self):
        p = self.start(*self.py("import os,signal,sys,time\nopen(sys.argv[1],'w').write('%d' % os.getpid())\n"
                                "os.killpg(0,signal.SIGSTOP)\ntime.sleep(60)", self.root / "a.up"))
        pid = self.up("a")
        self.await_(lambda: subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                                           text=True).stdout.startswith("T"), "the group to stop")
        p.send_signal(signal.SIGTERM)
        self.assertIn(p.wait(DEADLINE_S), (137, 143))
        self.assertFalse(alive(pid))
        self.assertEqual(self.status()["state"], "free")


class Terminal(SlotBase):
    def test_a_command_reading_a_terminals_stdin_is_not_stopped(self):
        """In its own group it would be a background reader: SIGTTIN, stopped for ever, the slot held."""
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        attach = ("import fcntl,os,sys,termios\nfcntl.ioctl(0,termios.TIOCSCTTY,0)\n"
                  "assert os.tcgetpgrp(0)==os.getpgrp()\nos.execv(sys.argv[1],sys.argv[1:])\n")
        p = subprocess.Popen(self.py(attach, *self.argv(*self.py("import sys;print(repr(sys.stdin.read()))"))),
                             env=self.env(), cwd=str(self.root), stdin=slave, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, start_new_session=True)
        os.close(slave)
        try:
            out, err = p.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            p.terminate()
            p.communicate(timeout=DEADLINE_S)
            self.fail("the command was stopped and the slot stayed held")
        self.assertEqual((p.returncode, out), (0, "''\n"), err)


class Nested(SlotBase):
    def nested(self, code="print('inner')"):
        return (sys.executable, "-B", str(SCRIPT), "run", "--max-wait", "5", "--", *self.py(code))

    def test_a_nested_run_does_not_deadlock(self):
        r = self.run_slot(*self.nested())
        self.assertEqual((r.returncode, r.stdout), (0, "inner\n"), r.stderr)
        self.assertEqual(self.run_slot(*self.nested("import os;os.kill(os.getpid(),15)")).returncode, 143)

    def test_a_nested_command_stays_in_the_holders_group(self):
        r = self.run_slot(*self.py("import os,subprocess,sys\nprint(os.getpgrp(),flush=True)\n"
                                   "sys.exit(subprocess.call(sys.argv[1:]))",
                                   *self.nested("import os;print(os.getpgrp())")))
        a, b = r.stdout.split()
        self.assertEqual(a, b)

    def test_a_process_that_left_the_group_waits_although_it_has_the_token(self):
        """The holder's clean-up cannot reach it, so it must not run beside the holder (or beside the next one)."""
        inner = [sys.executable, "-B", str(SCRIPT), "run", "--max-wait", "0.5", "--", *self.py("print('inner')")]
        for how in ("start_new_session=True", "preexec_fn=os.setpgrp"):
            r = self.run_slot(*self.py("import os,subprocess,sys\nprint('rc',subprocess.call(sys.argv[1:],%s))" % how,
                                       *inner))
            self.assertEqual((r.returncode, r.stdout), (0, "rc 75\n"), (how, r.stderr))

    def test_the_record_names_the_group_of_the_running_command(self):
        self.hold("a")
        pid = self.up("a")
        self.assertEqual(self.status()["owner"].get("group"), os.getpgid(pid))

    def test_a_wrong_or_old_token_waits(self):
        self.run_slot(*self.py("import os,sys;open(sys.argv[1],'w').write(os.environ['CORTADOS_SUITE_SLOT_TOKEN'])",
                               self.log))
        old = self.log.read_text()
        self.assertTrue(old)
        self.hold("a")
        self.up("a")
        for token in (old, "", "forged", "é"):
            r = self.run_slot(sys.executable, "-c", "", options=("--max-wait", "0.2"),
                              env=self.env(CORTADOS_SUITE_SLOT_TOKEN=token))
            self.assertEqual(r.returncode, 75, token)

    def test_a_token_is_not_trusted_when_the_lock_is_free(self):
        record = self.root / "copy"
        r = self.run_slot(*self.py("import os,sys;print(os.environ['CORTADOS_SUITE_SLOT_TOKEN'])\n"
                                   "open(sys.argv[2],'w').write(open(sys.argv[1]).read())",
                                   self.slot / "owner.json", record))
        token = r.stdout.strip()
        # a leftover record with a matching token, lock free: an ordinary run, which takes the slot itself
        (self.slot / "owner.json").write_text(record.read_text())
        os.chmod(self.slot / "owner.json", 0o600)
        r = self.run_slot(*self.py("import os;print(os.environ['CORTADOS_SUITE_SLOT_TOKEN'])"),
                          env=self.env(CORTADOS_SUITE_SLOT_TOKEN=token))
        self.assertEqual(r.returncode, 0)
        self.assertNotEqual(r.stdout.strip(), token)

    def test_status_never_shows_the_token(self):
        self.start(*self.py("import os,sys,time\nopen(sys.argv[1],'w').write(os.environ['CORTADOS_SUITE_SLOT_TOKEN'])\n"
                            "time.sleep(60)", self.log))
        token = self.await_(lambda: self.log.exists() and self.log.read_text(), "the token")
        self.assertNotIn(token, json.dumps(self.status()))
        self.assertNotIn(token, (self.slot / "owner.json").read_text())


class WaitFile(SlotBase):
    def lines(self, path):
        return [json.loads(x) for x in path.read_text().splitlines()]

    def test_waiting_then_running(self):
        wait = self.root / "wait"
        wait.write_text('{"kept":1}\n')
        self.hold("a")
        self.up("a")
        before = time.time()
        b = self.start(*self.py("import os;print(os.environ.get('CSTACK_STEP_WAIT_FILE'))"),
                       options=("--label", "b"), env=self.env(CSTACK_STEP_WAIT_FILE=str(wait)))
        self.await_queue(["b"])
        self.assertEqual([x.get("state") for x in self.lines(wait)], [None, "waiting"])
        self.go("a")
        out, _ = b.communicate(timeout=DEADLINE_S)
        self.assertEqual(out, "None\n", "the command must not be able to extend its own timeout")
        rows = self.lines(wait)
        self.assertEqual([x.get("state") for x in rows], [None, "waiting", "running"])
        self.assertTrue(before <= rows[1]["at"] <= rows[2]["at"] <= time.time())

    def test_a_wait_file_that_cannot_be_written_is_reported_and_loses_nothing(self):
        link = self.root / "link"
        link.symlink_to(self.root / "target")
        (self.root / "target").touch()
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        for bad in (self.root / "absent", self.root, link, fifo):
            r = self.run_slot(sys.executable, "-c", "print('ran')", env=self.env(CSTACK_STEP_WAIT_FILE=str(bad)))
            self.assertEqual((r.returncode, r.stdout), (0, "ran\n"), bad)
            self.assertIn("CSTACK_STEP_WAIT_FILE", r.stderr)
        self.assertFalse((self.root / "absent").exists(), "never created")
        self.assertEqual((self.root / "target").read_text(), "")


class DirectoryRules(SlotBase):
    def refused(self):
        r = self.run_slot(sys.executable, "-c", "print('ran')")
        self.assertEqual((r.returncode, r.stdout), (125, ""), r.stderr)
        s = subprocess.run([sys.executable, "-B", str(SCRIPT), "status"], env=self.env(), capture_output=True, text=True)
        self.assertEqual(s.returncode, 125)

    def test_modes_of_what_it_creates(self):
        old = os.umask(0)
        try:
            self.assertEqual(self.run_slot(sys.executable, "-c", "").returncode, 0)
        finally:
            os.umask(old)
        self.assertEqual(self.slot.stat().st_mode & 0o7777, 0o700)
        names = {f.name: f.stat().st_mode & 0o7777 for f in self.slot.iterdir()}
        self.assertIn("slot.lock", names)
        self.assertEqual(set(names.values()), {0o600}, names)

    def test_symlinked_directory_refused(self):
        (self.root / "real").mkdir(mode=0o700)
        self.slot.symlink_to(self.root / "real")
        self.refused()
        self.assertEqual(list((self.root / "real").iterdir()), [])

    def test_wrong_mode_directory_refused(self):
        self.slot.mkdir()
        self.slot.chmod(0o755)
        self.refused()

    def test_file_as_directory_refused(self):
        self.slot.touch()
        self.refused()

    def test_symlinked_or_wrong_mode_lock_refused(self):
        for name in ("slot.lock", "queue.lock"):
            self.slot.mkdir(mode=0o700, exist_ok=True)
            lock = self.slot / name
            lock.unlink() if lock.exists() else None
            lock.symlink_to(self.root / "elsewhere")
            (self.root / "elsewhere").touch()
            self.refused()
            lock.unlink()
            lock.touch()
            lock.chmod(0o644)
            self.refused()
            lock.unlink()

    def test_relative_override_refused(self):
        r = self.run_slot(sys.executable, "-c", "", env=self.env(CORTADOS_SUITE_SLOT_DIR="slot"))
        self.assertEqual(r.returncode, 125)

    def test_default_directory_ignores_cortados_home_and_home(self):
        code = "import sys;sys.path.insert(0,sys.argv[1]);import suite_slot;print(suite_slot.slot_dir())"
        seen = set()
        for extra in ({}, {"CORTADOS_HOME": "/nonexistent/x", "HOME": "/nonexistent/y", "TMPDIR": "/nonexistent/z"}):
            env = self.env(**extra)
            del env["CORTADOS_SUITE_SLOT_DIR"]
            seen.add(subprocess.run([sys.executable, "-B", "-c", code, str(SCRIPT.parent)], env=env, check=True,
                                    capture_output=True, text=True).stdout.strip())
        self.assertEqual(len(seen), 1, seen)
        self.assertTrue(seen.pop().endswith("/.config/cortados/suite-slot"))


class Status(SlotBase):
    def test_absent_directory_is_free_and_not_created(self):
        self.assertEqual(self.status(), {"state": "free", "owner": None, "queue": []})
        self.assertFalse(self.slot.exists())

    def test_owner_and_queue(self):
        a = self.hold("a")
        self.up("a")
        b = self.hold("b")
        self.await_queue(["b"])
        s = self.status()
        self.assertEqual((s["state"], s["owner"]["pid"], s["owner"]["label"]), ("held", a.pid, "a"))
        self.assertEqual(s["owner"]["record"], "current")
        self.assertEqual(s["owner"]["cwd"], str(self.root))
        for key in ("start_time", "commit", "since"):
            self.assertIn(key, s["owner"])
        self.assertEqual([(q["position"], q["pid"]) for q in s["queue"]], [(1, b.pid)])

    def test_a_record_left_by_a_dead_holder_is_stale(self):
        a = self.hold("a")
        self.up("a")
        a.kill()
        a.wait()
        self.await_(lambda: self.status()["state"] == "free", "the slot to be free")
        self.assertEqual(self.status()["owner"]["record"], "stale")

    def test_the_kernel_lock_alone_decides(self):
        """A held lock with no record, and a live-looking record with a free lock."""
        self.run_slot(sys.executable, "-c", "")
        with open(self.slot / "slot.lock") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            s = self.status()
            self.assertEqual((s["state"], s["owner"]), ("held", {"record": "missing"}))
            self.assertEqual(self.run_slot("true", options=("--max-wait", "0.2")).returncode, 75)
        (self.slot / "owner.json").write_text(json.dumps({"pid": os.getpid(), "label": "x"}))
        (self.slot / "owner.json").chmod(0o600)
        self.assertEqual(self.status()["owner"]["record"], "stale")
        self.assertEqual(self.run_slot(sys.executable, "-c", "", options=("--max-wait", "5")).returncode, 0)


if __name__ == "__main__":
    unittest.main()
