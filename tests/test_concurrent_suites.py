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
CORTADOS_TEST_CONCURRENT_LANES the lane count.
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
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
THIS_FILE = Path(__file__).resolve()

# Every path of the suite that signals real processes (os.kill / os.killpg on live pids), by module or class.
DEFAULT_MODULES = (
    "tests.test_router_probe_reaper",                     # descendants(), killpg, kill by cwd in the probe folder
    "tests.test_studio_capacity.GateMainProcessTests",    # the training gate's group stop (real processes)
    "tests.test_studio_capacity.StopRequestReentrancyTests",
    "tests.test_task_watch",                              # real runners stopping fake claude's group
)
LANE_TIMEOUT_S = float(os.environ.get("CORTADOS_TEST_CONCURRENT_TIMEOUT_S") or 1500)
# The decoy argv of the canary: what `ps` shows for a suite run, so a kill by command-line pattern hits it.
DECOY_ARGV = ("-B", "-m", "unittest", "discover", "-s", "tests", "-t", ".")
LANE_ENV_MARK = "CORTADOS_TEST_CONCURRENT_LANE"
EXPECTED_SIGNAL = "SIGUSR1"


def modules_under_test() -> list[str]:
    raw = os.environ.get("CORTADOS_TEST_CONCURRENT_MODULES", "").split()
    return raw or list(DEFAULT_MODULES)


# --- canary ---------------------------------------------------------------------------------------------------------

def canary_main(log_path: str) -> None:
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
    while True:
        time.sleep(1)


# --- lane (group leader) --------------------------------------------------------------------------------------------

def lane_main(lane_dir: str, modules: list[str]) -> int:
    """Lead one lane: start the canary in this group, run the modules to the end, end the canary with SIGUSR1, and
    write result.json. Exit 0 whatever the modules did; the test reads result.json."""
    lane = Path(lane_dir)
    canary_log = str(lane / "canary.log")
    canary = subprocess.Popen([sys.executable, str(THIS_FILE), "--canary", canary_log, *DECOY_ARGV], cwd=str(lane))
    deadline = time.monotonic() + 30
    while not Path(canary_log + ".ready").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    started = time.monotonic()
    with open(lane / "unittest.log", "ab") as log:
        rc = subprocess.call([sys.executable, "-B", "-m", "unittest", *modules], cwd=str(REPO_ROOT),
                             stdout=log, stderr=subprocess.STDOUT)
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
                                cwd=str(REPO_ROOT), env=lane_env(lane), start_new_session=True,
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


def run_lanes(root: Path, modules: list[str], lanes: int, timeout_s: float) -> list[dict]:
    procs = [start_lane(root / f"lane{i}", modules) for i in range(lanes)]
    deadline = time.monotonic() + timeout_s
    for p in procs:
        try:
            p.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
    for p in procs:                                 # a lane past the deadline: stop the group we made (ours, Popen held)
        if p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            p.wait()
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


@unittest.skipIf(os.environ.get(LANE_ENV_MARK), "inside a lane: a lane never starts lanes of its own")
class ConcurrentSuiteRuns(unittest.TestCase):
    """#110: two concurrent runs of the process-signalling part of the suite, in separate process groups and temp
    dirs, both finish, and neither lane's canary is signalled."""

    def test_two_concurrent_runs_both_finish_and_no_lane_is_signalled(self):
        root = Path(tempfile.mkdtemp(prefix="cortados-test-concurrent-"))
        self.addCleanup(shutil.rmtree, root, True)
        lanes = int(os.environ.get("CORTADOS_TEST_CONCURRENT_LANES") or 2)
        results = run_lanes(root, modules_under_test(), lanes, LANE_TIMEOUT_S)
        problems = {i: lane_verdict(r) for i, r in enumerate(results)}
        if any(problems.values()):
            detail = "\n".join(f"lane{i}: {'; '.join(p)}\n  unittest.log tail: {results[i]['unittest_tail'][-600:]!r}"
                               f"\n  lane.log tail: {results[i]['lane_log'][-300:]!r}"
                               for i, p in problems.items() if p)
            self.fail(f"#110: a concurrent suite run was disturbed:\n{detail}")


def _main(argv: list[str]) -> int:
    if argv[:1] == ["--canary"]:
        canary_main(argv[1])
        return 0
    if argv[:1] == ["--lane"]:
        return lane_main(argv[1], argv[2:])
    if argv[:1] == ["--repro"]:
        root = Path(argv[1])
        root.mkdir(parents=True, exist_ok=True)
        modules = argv[2:] or modules_under_test()
        lanes = int(os.environ.get("CORTADOS_TEST_CONCURRENT_LANES") or 2)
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
