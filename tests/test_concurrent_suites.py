"""#110: two concurrent suite runs on one host must both finish, and neither may be signalled by the other.

Several child tasks on the Air (2026-11-13) saw their background full-suite run die with exit 144 and no unittest
summary whenever another session started its own `python3 -B -m unittest discover -s tests -t .` on the same host.
This module is the reproduction harness and the regression test in one: it starts two LANES at once, each a process
group of its own (start_new_session) holding
  - a CANARY: a process whose command line reads like the suite (`... -B -m unittest discover -s tests -t .`), whose
    cwd is the lane's private temp dir, and which records every signal it receives (everything but KILL/STOP can be
    caught; a KILL shows as its exit status); it is ended by SIGUSR1, the one signal it expects;
  - the suspect part of the suite: every module whose tests signal real processes (process-group stops in
    child_tasks, the probe reaper's descendant/cwd kills, the studio gate's group stop), run by `-m unittest`.
Each lane has its own TMPDIR, CORTADOS_HOME and CORTADOS_TASKS_DIR, so the only thing the two lanes share is the
host's process table: a kill that reaches the other lane's group (a reused or foreign pgid, a kill by command-line
pattern, a kill by cwd outside the killer's own private folder) lands on that lane's canary or its runner and fails
the test.

Ad hoc, with any module list and the logs kept:
    python3 -B tests/test_concurrent_suites.py --repro /tmp/t110 tests.test_router_probe_reaper tests.test_child_tasks
The default module list is DEFAULT_MODULES; CORTADOS_TEST_CONCURRENT_MODULES (space-separated) overrides it and
CORTADOS_TEST_CONCURRENT_LANES the lane count (never below two).
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
THIS_FILE = Path(__file__).resolve()

# A representative of each kill path of the suite that reaches real processes (by ps / lsof listing, pid file or group
# id). Not every signalling test: test_child_tasks, test_s1_nightly and test_router_overnight whole take about 15 min.
DEFAULT_MODULES = (
    "tests.test_router_probe_reaper",                     # descendants(), killpg, kill by cwd in the probe folder
    "tests.test_studio_capacity.GateMainProcessTests",    # the training gate's group stop (real processes)
    "tests.test_studio_capacity.StopRequestReentrancyTests",
    "tests.test_task_watch",                              # real runners stopping fake claude's group
    "tests.test_child_tasks.ChildTaskTests.test_cancel_kills_stubborn_child_and_grandchild",     # TERM, then KILL
    "tests.test_child_tasks.ChildTaskTests.test_group_survivor_reaped_after_crash",              # a recorded group
    "tests.test_s1_outcome.ContainmentTests",             # kill by env token, by lsof of the workspace, killpg after reap
    "tests.test_s1_nightly.NightlyEndToEnd.test_stop_continues_a_sigstopped_run_so_it_gets_its_grace_period",  # pid file
    "tests.test_s1_nightly.NightlyEndToEnd.test_supervisor_term_leaves_no_stop_flag_and_stop_still_prevents_relaunch",
)
LANE_TIMEOUT_S = float(os.environ.get("CORTADOS_TEST_CONCURRENT_TIMEOUT_S") or 1500)
# The decoy argv of the canary: what `ps` shows for a suite run, so a kill by command-line pattern hits it.
DECOY_ARGV = ("-B", "-m", "unittest", "discover", "-s", "tests", "-t", ".")
LANE_ENV_MARK = "CORTADOS_TEST_CONCURRENT_LANE"
EXPECTED_SIGNAL = "SIGUSR1"
RUNNER_ENV = "CORTADOS_TEST_CONCURRENT_RUNNER"        # pid of the process that started the lane (start_lane)
SLOW_ENV_MARK = "CORTADOS_TEST_CONCURRENT_SLOW"      # set only inside LaneCleanup's lanes (SlowLaneModule)


def modules_under_test() -> list[str]:
    raw = os.environ.get("CORTADOS_TEST_CONCURRENT_MODULES", "").split()
    return raw or list(DEFAULT_MODULES)


# --- canary ---------------------------------------------------------------------------------------------------------

def canary_main(log_path: str, leader: int) -> None:
    """Record every catchable signal to log_path, one name per line; exit 0 on SIGUSR1 (the lane's own 'finished')."""
    def note(sig, _frame):
        name = signal.Signals(sig).name
        with open(log_path, "a") as f:
            f.write(name + "\n")
        if name == EXPECTED_SIGNAL:
            os._exit(0)

    for s in signal.Signals:
        if s in (signal.SIGKILL, signal.SIGSTOP):
            continue
        try:
            signal.signal(s, note)
        except (OSError, ValueError, RuntimeError):
            pass
    Path(log_path + ".ready").write_text(str(os.getpid()))
    # A canary never outlives its lane leader. The leader's pid is passed in: read here, it would be 1 for ever when the
    # leader died before this line.
    while os.getppid() == leader:
        time.sleep(1)


def canary_argv(log_path: str, leader: object) -> list[str]:
    return [sys.executable, str(THIS_FILE), "--canary", log_path, str(leader), *DECOY_ARGV]


# --- lane (group leader) --------------------------------------------------------------------------------------------

def lane_main(lane_dir: str, modules: list[str]) -> int:
    """Lead one lane: start the canary in this group, run the modules to the end, end the canary with SIGUSR1, and
    write result.json. Exit 0 whatever the modules did; the test reads result.json."""
    runner = int(os.environ.get(RUNNER_ENV) or os.getppid())
    lane = Path(lane_dir)
    canary_log = str(lane / "canary.log")
    canary = subprocess.Popen(canary_argv(canary_log, os.getpid()), cwd=str(lane))
    deadline = time.monotonic() + 30
    while not Path(canary_log + ".ready").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    started = time.monotonic()
    with open(lane / "unittest.log", "ab") as log:
        suite = subprocess.Popen([sys.executable, "-B", "-m", "unittest", *modules], cwd=str(REPO_ROOT),
                                 stdout=log, stderr=subprocess.STDOUT)
        while True:
            try:
                rc = suite.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                # A killed runner cannot run its own clean-up, and the lane is in a session of its own: end the lane here.
                if os.getppid() != runner and os.getpgrp() == os.getpid():
                    os.killpg(os.getpid(), signal.SIGKILL)
    elapsed = time.monotonic() - started
    canary_rc: object = None
    try:
        canary.send_signal(signal.SIGUSR1)
        canary_rc = canary.wait(timeout=10)
    except ProcessLookupError:
        canary_rc = canary.poll()             # already gone: its status says by what
    except subprocess.TimeoutExpired:
        canary.kill()
        canary.wait()
        canary_rc = "hung"
    result = {"rc": rc, "canary_rc": canary_rc, "pgid": os.getpgrp(), "elapsed_s": round(elapsed, 1),
              "modules": modules}
    (lane / "result.json").write_text(json.dumps(result))
    return 0


# --- the test's side ------------------------------------------------------------------------------------------------

def lane_env(lane: Path) -> dict:
    env = dict(os.environ)
    for k in ("CORTADOS_CHILD_TASK", "CORTADOS_WHOLE_SESSION", "CORTADOS_DELEGATE_BUDGET",
              "CORTADOS_TEST_CONCURRENT_MODULES", "CORTADOS_TEST_CONCURRENT_LANES"):
        env.pop(k, None)
    tmp = lane / "tmp"
    for d in (tmp, lane / "home", lane / "tasks"):
        d.mkdir(parents=True, exist_ok=True)
    env.update({"TMPDIR": str(tmp), "CORTADOS_HOME": str(lane / "home"), "CORTADOS_TASKS_DIR": str(lane / "tasks"),
                "CORTADOS_SCARCITY_REFRESH": "off", "CORTADOS_VENDOR_LANES_CONFIG": str(lane / "absent.json"),
                LANE_ENV_MARK: "1"})
    return env


def start_lane(lane: Path, modules: list[str]) -> subprocess.Popen:
    lane.mkdir(parents=True, exist_ok=True)
    with open(lane / "lane.log", "ab") as log:
        return subprocess.Popen([sys.executable, "-B", str(THIS_FILE), "--lane", str(lane), *modules],
                                cwd=str(REPO_ROOT), env=dict(lane_env(lane), **{RUNNER_ENV: str(os.getpid())}), start_new_session=True,
                                stdout=log, stderr=subprocess.STDOUT)


def read_lane(lane: Path) -> dict:
    out = {"result": None, "canary_signals": [], "unittest_tail": "", "lane_log": ""}
    try:
        out["result"] = json.loads((lane / "result.json").read_text())
    except (OSError, ValueError):
        pass
    try:
        out["canary_signals"] = (lane / "canary.log").read_text().split()
    except OSError:
        pass
    for key, name, n in (("unittest_tail", "unittest.log", 1500), ("lane_log", "lane.log", 1500)):
        try:
            out[key] = (lane / name).read_text(errors="replace")[-n:]
        except OSError:
            pass
    return out


def lane_count() -> int:
    """CORTADOS_TEST_CONCURRENT_LANES, never below two: one lane would pass without testing anything concurrent."""
    return max(2, int(os.environ.get("CORTADOS_TEST_CONCURRENT_LANES") or 2))


def exited_unreaped(proc: subprocess.Popen) -> bool:
    """Whether the leader is a zombie, without reaping it: until it is reaped its pid and group id cannot be reissued, so
    stop_lane's killpg reaches only this lane. (os.waitid(WNOWAIT) is missing on macOS before Python 3.13.)"""
    r = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(proc.pid)], capture_output=True, text=True)
    return r.stdout.strip().startswith("Z")


def stop_lane(proc: subprocess.Popen) -> None:
    """End every process left in the lane's group (a leader that died first leaves its canary and runner there), then
    reap the leader. proc must not have been polled before."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):      # only the zombie leader is left (EPERM on macOS)
        pass
    proc.wait()


def run_lanes(root: Path, modules: list[str], lanes: int, timeout_s: float) -> list[dict]:
    procs: list[subprocess.Popen] = []
    try:
        for i in range(lanes):
            procs.append(start_lane(root / f"lane{i}", modules))
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline and not all(exited_unreaped(p) for p in procs):
            time.sleep(0.5)
    finally:
        for p in procs:
            stop_lane(p)
    return [dict(read_lane(root / f"lane{i}"), leader_rc=p.returncode) for i, p in enumerate(procs)]


def lane_verdict(r: dict) -> list[str]:
    """Everything wrong with one lane's outcome ([] when it finished untouched)."""
    bad = []
    res = r["result"]
    if res is None:
        bad.append(f"the lane never wrote result.json (leader exit {r['leader_rc']})")
        return bad
    if res["rc"] != 0:
        bad.append(f"the suite run exited {res['rc']}")
    if res["canary_rc"] != 0:
        bad.append(f"the canary ended with {res['canary_rc']!r} (a negative number is the signal that killed it)")
    if r["canary_signals"] != [EXPECTED_SIGNAL]:
        bad.append(f"the canary saw signals {r['canary_signals']} (expected only {EXPECTED_SIGNAL} at the end)")
    if "\nOK" not in r["unittest_tail"] and not r["unittest_tail"].rstrip().endswith("OK"):
        bad.append("the unittest log has no OK summary")
    return bad


INSIDE_LANE = "inside a lane: a lane never starts lanes of its own"


@unittest.skipIf(os.environ.get(LANE_ENV_MARK), INSIDE_LANE)
class ConcurrentSuiteRuns(unittest.TestCase):
    """#110: two concurrent runs of the process-signalling part of the suite, in separate process groups and temp
    dirs, both finish, and neither lane's canary is signalled."""

    def test_two_concurrent_runs_both_finish_and_no_lane_is_signalled(self):
        root = Path(tempfile.mkdtemp(prefix="cortados-test-concurrent-"))
        self.addCleanup(shutil.rmtree, root, True)
        lanes = lane_count()
        results = run_lanes(root, modules_under_test(), lanes, LANE_TIMEOUT_S)
        problems = {i: lane_verdict(r) for i, r in enumerate(results)}
        if any(problems.values()):
            detail = "\n".join(f"lane{i}: {'; '.join(p)}\n  unittest.log tail: {results[i]['unittest_tail'][-600:]!r}"
                               f"\n  lane.log tail: {results[i]['lane_log'][-300:]!r}"
                               for i, p in problems.items() if p)
            self.fail(f"#110: a concurrent suite run was disturbed:\n{detail}")


@unittest.skipIf(os.environ.get(LANE_ENV_MARK), INSIDE_LANE)
class LaneCleanup(unittest.TestCase):
    """#110 review: whatever happens to a lane leader or to run_lanes itself, no process of a lane outlives run_lanes."""

    def _root(self):
        root = Path(tempfile.mkdtemp(prefix="cortados-test-lanes-"))
        self.addCleanup(shutil.rmtree, root, True)
        return root

    def _group_members(self, pgid: int) -> list[int]:
        out = subprocess.run(["/bin/ps", "-Ao", "pid=,pgid=,stat="], capture_output=True, text=True, check=True).stdout
        rows = [line.split() for line in out.splitlines()]
        return [int(p) for p, g, stat in rows if int(g) == pgid and not stat.startswith("Z")]

    def _end_canaries(self, root: Path):
        """Failure cleanup: a canary is ours only while its command line names this test's own private folder."""
        for ready in root.glob("lane*/canary.log.ready"):
            pid = ready.read_text()
            out = subprocess.run(["/bin/ps", "-o", "command=", "-p", pid], capture_output=True, text=True).stdout
            if str(root) in out:
                os.kill(int(pid), signal.SIGKILL)

    def _run(self, root: Path, act, timeout_s: float = 15.0):
        started: list[subprocess.Popen] = []
        real = start_lane

        def starting(lane, modules):
            proc = real(lane, modules)
            started.append(proc)
            act(root, started)
            return proc
        self.addCleanup(self._end_canaries, root)
        with mock.patch.dict(os.environ, {SLOW_ENV_MARK: "1"}), \
                mock.patch.object(sys.modules[__name__], "start_lane", starting):
            try:
                return run_lanes(root, [f"{__name__}.SlowLaneModule"], 2, timeout_s), started
            except RuntimeError as exc:
                return exc, started

    def _await_canary(self, lane: Path):
        deadline = time.monotonic() + 20
        while not (lane / "unittest.log").exists() and time.monotonic() < deadline:   # written after the canary is up
            time.sleep(0.05)
        self.assertTrue((lane / "unittest.log").exists(), "test setup: the lane never started")

    def test_a_dead_leader_leaves_no_survivor(self):
        root = self._root()

        def kill_first_leader(root, started):
            if len(started) == 2:
                self._await_canary(root / "lane0")
                os.kill(started[0].pid, signal.SIGKILL)         # our own unreaped child: only the leader
        results, started = self._run(root, kill_first_leader)
        self.assertEqual(results[0]["leader_rc"], -signal.SIGKILL)
        self.assertTrue(lane_verdict(results[0]), "a lane whose leader was killed is never OK")
        for p in started:
            self.assertEqual(self._group_members(p.pid), [], "a process of a lane survived run_lanes")

    def test_a_failing_start_stops_the_lanes_already_started(self):
        root = self._root()

        def fail_on_second(root, started):
            if len(started) == 2:
                self._await_canary(root / "lane0")
                self._await_canary(root / "lane1")
                os.killpg(started[1].pid, signal.SIGKILL)       # this one is the test's own, run_lanes never got it
                started[1].wait()
                raise RuntimeError("no second lane")
        outcome, started = self._run(root, fail_on_second)
        self.assertIsInstance(outcome, RuntimeError)
        self.assertEqual(self._group_members(started[0].pid), [], "a process of a lane survived run_lanes")

    def _await(self, predicate, what, timeout_s=20.0):
        deadline = time.monotonic() + timeout_s
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(predicate(), f"timed out waiting for {what}")

    def test_a_canary_whose_leader_died_before_it_started_ends(self):
        """-r2 gap: a canary that started after its leader died read ppid 1 as its parent and lived for ever."""
        root = self._root()
        self.addCleanup(self._end_canaries, root)
        (root / "lane0").mkdir()
        log = root / "lane0" / "canary.log"
        gate = root / "gate"
        # The leader starts the canary behind a gate and dies; only then is the canary allowed to start.
        leader = ("import os,subprocess,sys\n"
                  "subprocess.Popen(['/bin/sh','-c','until [ -e \"$0\" ]; do /bin/sleep 0.05; done; exec \"$@\"',"
                  "sys.argv[1],*[a.replace('LEADER',str(os.getpid())) for a in sys.argv[2:]]],"
                  "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n")
        subprocess.run([sys.executable, "-c", leader, str(gate), *canary_argv(str(log), "LEADER")], check=True,
                       timeout=20)
        gate.touch()
        ready = Path(str(log) + ".ready")
        self._await(ready.exists, "the canary to start")
        pid = ready.read_text()
        self._await(lambda: not self._alive(pid), "the orphaned canary to end", 10.0)

    def _alive(self, pid) -> bool:
        stat = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return bool(stat) and not stat.startswith("Z")

    def test_a_killed_runner_leaves_no_survivor(self):
        for sig in (signal.SIGKILL, signal.SIGTERM):
            with self.subTest(sig=sig):
                root = self._root()
                self.addCleanup(self._end_canaries, root)
                env = dict(os.environ, **{SLOW_ENV_MARK: "1"})
                runner = subprocess.Popen([sys.executable, "-B", str(THIS_FILE), "--repro", str(root),
                                           f"{__name__}.SlowLaneModule"], cwd=str(REPO_ROOT), env=env,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.addCleanup(runner.wait)
                self.addCleanup(runner.kill)
                for lane in ("lane0", "lane1"):
                    self._await((root / lane / "unittest.log").exists, f"{lane} to start")
                pids = [(root / lane / "canary.log.ready").read_text() for lane in ("lane0", "lane1")]
                groups = [os.getpgid(int(p)) for p in pids]
                runner.send_signal(sig)
                runner.wait()
                self._await(lambda: not any(self._group_members(g) for g in groups), "the lanes to end", 15.0)

    def test_a_lane_leader_that_raises_leaves_no_canary(self):
        root = self._root()
        self.addCleanup(self._end_canaries, root)
        lane = root / "lane0"
        (lane / "unittest.log").mkdir(parents=True)             # open() of the log raises after the canary is up
        proc = start_lane(lane, [f"{__name__}.SlowLaneModule"])
        self._await(lambda: exited_unreaped(proc), "the leader to fail")
        pid = (lane / "canary.log.ready").read_text()
        self._await(lambda: not self._alive(pid), "the canary to end", 10.0)
        stop_lane(proc)
        self.assertNotEqual(proc.returncode, 0)

    def test_a_normal_exit_leaves_no_survivor(self):
        root = self._root()
        self.addCleanup(self._end_canaries, root)
        proc = start_lane(root / "lane0", [f"{__name__}.SlowLaneModule"])       # skipped without SLOW_ENV_MARK
        self._await(lambda: exited_unreaped(proc), "the leader to finish")
        self.assertEqual(self._group_members(proc.pid), [])
        stop_lane(proc)
        self.assertEqual(proc.returncode, 0)

    def test_an_override_never_cuts_the_lanes_below_two(self):
        for raw, want in (("", 2), ("0", 2), ("1", 2), ("-3", 2), ("2", 2), ("3", 3)):
            with mock.patch.dict(os.environ, {"CORTADOS_TEST_CONCURRENT_LANES": raw}):
                self.assertEqual(lane_count(), want, raw)


@unittest.skipUnless(os.environ.get(SLOW_ENV_MARK), "fixture of LaneCleanup: runs only inside its lanes")
class SlowLaneModule(unittest.TestCase):
    def test_sleep(self):
        time.sleep(120)


def _main(argv: list[str]) -> int:
    if argv[:1] == ["--canary"]:
        canary_main(argv[1], int(argv[2]))
        return 0
    if argv[:1] == ["--lane"]:
        return lane_main(argv[1], argv[2:])
    if argv[:1] == ["--repro"]:
        root = Path(argv[1])
        root.mkdir(parents=True, exist_ok=True)
        modules = argv[2:] or modules_under_test()
        lanes = lane_count()
        print(f"lanes={lanes} modules={modules} root={root}", flush=True)
        results = run_lanes(root, modules, lanes, LANE_TIMEOUT_S)
        ok = True
        for i, r in enumerate(results):
            bad = lane_verdict(r)
            ok = ok and not bad
            print(f"lane{i}: result={r['result']} canary_signals={r['canary_signals']} "
                  f"verdict={'OK' if not bad else bad}", flush=True)
        return 0 if ok else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
