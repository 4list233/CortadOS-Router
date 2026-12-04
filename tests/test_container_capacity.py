"""container_capacity: the per-host admission ledger of container tasks (stage 2a of the container PRD).

Pure and faked: the clock, the runner identity, the liveness check and the sleep are injected; the one test that uses
real processes (two subprocesses admitting on the real flock) runs only this module's own code."""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cortados_router import container_capacity as cc  # noqa: E402
from cortados_router import exec_hosts as eh  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def tid(n: int) -> str:
    return f"t20261201000000-{n:08x}"


R = cc.Request
ALIVE = (lambda pid, start: True)
GONE = (lambda task_id: True)          # the injected container check: "the named container is confirmed gone"


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cc-test-")
        self.budget = cc.Budget(memory_mib=2048, cpus=2.0, max_containers=None, subnet="10.77.0.0/24")
        self.live = {}                                     # pid -> start: the injected process table

    def alive(self, pid, start):
        return self.live.get(pid) == start

    def admit(self, n, req, pid=None, now=100.0, budget=None, gone=None):
        pid = pid if pid is not None else 1000 + n
        self.live.setdefault(pid, f"start-{pid}")
        kw = {} if gone is None else {"container_gone": gone}
        return cc.try_admit(self.root, tid(n), req, budget or self.budget, now=now,
                            runner=(pid, self.live[pid]), alive=self.alive, **kw)

    def ledger(self):
        with open(os.path.join(self.root, cc.LEDGER)) as f:
            return json.load(f)


class RequestTableTests(unittest.TestCase):
    def test_repo_defaults(self):
        t = cc.load_requests()
        self.assertEqual(t["claude"], R(768, 1.0))
        self.assertEqual(t["claude+stack"], R(1536, 1.5))
        self.assertEqual(t["codex"], R(768, 1.0))
        self.assertEqual(t["cursor"], R(1024, 1.0))
        self.assertEqual(t["agy"], R(1024, 1.0))

    def test_host_override_wins_and_unknown_key_refused(self):
        h = eh.Host("air", {"root": "/w", "container": {"enabled": True, "runtime": "docker-desktop",
                                                         "docker": "/usr/local/bin/docker", "vm_memory_mib": 8192,
                                                         "vm_cpus": 7,
                                                         "requests": {"claude": {"memory_mib": 1024, "cpus": 2}}}})
        self.assertEqual(cc.request_for(h, "claude"), R(1024, 2.0))
        self.assertEqual(cc.request_for(h.container, "codex"), R(768, 1.0))
        with self.assertRaises(cc.CapacityError):
            cc.request_for(h, "nope")

    def test_bad_table_is_refused(self):
        d = tempfile.mkdtemp()
        bad = [{"version": 2, "requests": {"claude": {"memory_mib": 1, "cpus": 1}}},
               {"version": 1, "requests": {"claude": {"memory_mib": "1", "cpus": 1}}},
               {"version": 1, "requests": {"claude": {"memory_mib": 1, "cpus": 1, "extra": 1}}},
               {"version": 1, "requests": {}},
               {"version": 1, "requests": {"claude": {"memory_mib": 768, "cpus": 1}}, "extra": 1},
               []]
        for obj in bad:
            p = os.path.join(d, "r.json")
            with open(p, "w") as f:
                json.dump(obj, f)
            with self.assertRaises(cc.CapacityError, msg=obj):
                cc.load_requests(p)

    def test_budget_from_the_host_block(self):
        h = eh.Host("air", {"root": "/w", "container": {"enabled": True, "runtime": "docker-desktop",
                                                         "docker": "/usr/local/bin/docker", "vm_memory_mib": 8192,
                                                         "vm_cpus": 7, "max_containers": 3}})
        b = cc.budget_for(h)
        self.assertEqual(b.memory_mib, 8192 - 512 - 128)
        self.assertAlmostEqual(b.cpus, 6.75)
        self.assertEqual(b.max_containers, 3)
        self.assertEqual(b.subnet, "10.77.0.0/24")


class AdmissionTests(Base):
    def test_admit_while_it_fits_then_queue(self):
        a = self.admit(1, R(1024, 1.0))
        self.assertIsInstance(a, cc.Admitted)
        self.assertEqual((a.ip_index, a.ip), (10, "10.77.0.10"))
        self.assertIsInstance(self.admit(2, R(1024, 1.0)), cc.Admitted)
        q = self.admit(3, R(512, 0.5))
        self.assertIsInstance(q, cc.Queued)
        self.assertEqual(q.position, 1)
        led = self.ledger()
        self.assertEqual(sorted(led["reservations"]), [tid(1), tid(2)])
        self.assertEqual([t["task_id"] for t in led["queue"]], [tid(3)])
        r = led["reservations"][tid(1)]
        self.assertEqual((r["memory_mib"], r["cpus"], r["ip_index"], r["runner_pid"], r["runner_start"]),
                         (1024, 1.0, 10, 1001, "start-1001"))

    def test_admit_is_idempotent_for_a_reserved_task(self):
        a = self.admit(1, R(512, 0.5))
        b = self.admit(1, R(512, 0.5))
        self.assertEqual((a.ip, b.ip), ("10.77.0.10", "10.77.0.10"))
        self.assertEqual(len(self.ledger()["reservations"]), 1)

    def test_cpu_and_max_containers_also_limit(self):
        self.assertIsInstance(self.admit(1, R(256, 1.5)), cc.Admitted)
        self.assertIsInstance(self.admit(2, R(256, 1.0)), cc.Queued)         # 2.5 cpus > 2.0
        self.root = tempfile.mkdtemp()
        b = cc.Budget(memory_mib=8192, cpus=8.0, max_containers=1, subnet="10.77.0.0/24")
        self.assertIsInstance(self.admit(1, R(256, 0.5), budget=b), cc.Admitted)
        self.assertIsInstance(self.admit(2, R(256, 0.5), budget=b), cc.Queued)

    def test_strict_fifo_no_backfill(self):
        self.assertIsInstance(self.admit(1, R(1536, 1.0)), cc.Admitted)       # 512 MiB left
        big = self.admit(2, R(1024, 1.0))
        self.assertIsInstance(big, cc.Queued)
        small = self.admit(3, R(256, 0.25))                                    # would fit, but the big one is first
        self.assertIsInstance(small, cc.Queued)
        self.assertEqual(small.position, 2)
        self.assertIsInstance(self.admit(3, R(256, 0.25)), cc.Queued)         # re-polled: still waits
        cc.release(self.root, tid(1))
        self.assertIsInstance(self.admit(3, R(256, 0.25)), cc.Queued)         # the head has not polled yet
        self.assertIsInstance(self.admit(2, R(1024, 1.0)), cc.Admitted)
        self.assertIsInstance(self.admit(3, R(256, 0.25)), cc.Admitted)

    def test_refused_when_larger_than_the_whole_budget(self):
        for req in (R(4096, 1.0), R(256, 3.0)):
            r = self.admit(1, req)
            self.assertIsInstance(r, cc.Refused)
            self.assertEqual(r.reason, cc.RESOURCES_EXCEED_HOST)
        self.assertEqual(self.ledger()["queue"] if os.path.exists(os.path.join(self.root, cc.LEDGER)) else [], [])

    def test_release_removes_reservation_and_ticket(self):
        self.admit(1, R(2048, 1.0))
        self.admit(2, R(512, 0.5))
        self.assertTrue(cc.release(self.root, tid(2)))
        self.assertEqual(self.ledger()["queue"], [])
        self.assertTrue(cc.release(self.root, tid(1)))
        self.assertEqual(self.ledger()["reservations"], {})
        self.assertFalse(cc.release(self.root, tid(1)))

    def test_ip_lowest_free_and_reuse(self):
        big = cc.Budget(memory_mib=100000, cpus=100.0, max_containers=None, subnet="10.77.0.0/24")
        ips = [self.admit(n, R(64, 0.1), budget=big).ip_index for n in (1, 2, 3)]
        self.assertEqual(ips, [10, 11, 12])
        cc.release(self.root, tid(2))
        self.assertEqual(self.admit(4, R(64, 0.1), budget=big).ip, "10.77.0.11")
        self.assertEqual(self.admit(5, R(64, 0.1), budget=big).ip_index, 13)

    def test_ip_pool_exhaustion_queues(self):
        big = cc.Budget(memory_mib=10 ** 6, cpus=10 ** 4, max_containers=None, subnet="10.77.0.0/24")
        for n in range(cc.IP_FIRST, cc.IP_LAST + 1):
            self.assertIsInstance(self.admit(n, R(1, 0.01), pid=7, budget=big), cc.Admitted)
        self.assertIsInstance(self.admit(999, R(1, 0.01), pid=7, budget=big), cc.Queued)

    def test_dead_runner_entries_are_reclaimed_once_the_container_is_gone(self):
        self.admit(1, R(2048, 1.0))
        self.admit(2, R(512, 0.5))                       # queued
        del self.live[1001]                              # the admitted task's runner died
        self.assertIsInstance(self.admit(2, R(512, 0.5), gone=GONE), cc.Admitted)
        self.assertEqual(list(self.ledger()["reservations"]), [tid(2)])

    def test_pid_reuse_with_another_start_time_is_dead(self):
        self.admit(1, R(2048, 1.0))
        self.live[1001] = "a-later-process"              # same pid, different process
        self.assertIsInstance(self.admit(2, R(512, 0.5), gone=GONE), cc.Admitted)

    def test_dead_queued_ticket_does_not_block_the_queue(self):
        self.admit(1, R(2048, 1.0))
        self.admit(2, R(1024, 1.0))                      # queued head
        self.admit(3, R(512, 0.5))                       # queued behind it
        del self.live[1002]
        cc.release(self.root, tid(1))
        self.assertIsInstance(self.admit(3, R(512, 0.5)), cc.Admitted)
        self.assertEqual(self.ledger()["queue"], [])

    def test_a_corrupt_ledger_refuses_and_is_left_alone(self):
        for body in (b"{not json", b"", b'{"version": 1, "seq": 0, "reservations": [], "queue": []}',
                     b'{"version": 9, "seq": 0, "reservations": {}, "queue": []}',
                     b'{"version": 1, "seq": 0, "reservations": {"x": {"memory_mib": "a"}}, "queue": []}'):
            p = os.path.join(self.root, cc.LEDGER)
            with open(p, "wb") as f:
                f.write(body)
            r = self.admit(1, R(256, 0.5))
            self.assertIsInstance(r, cc.Refused, body)
            self.assertEqual(r.reason, cc.CAPACITY_LEDGER_CORRUPT, body)
            with open(p, "rb") as f:
                self.assertEqual(f.read(), body)
            with self.assertRaises(cc.CapacityError):
                cc.release(self.root, tid(1))
            with self.assertRaises(cc.CapacityError):
                cc.snapshot(self.root)

    def test_ledger_and_lock_are_private_and_writes_atomic(self):
        self.admit(1, R(256, 0.5))
        for name in (cc.LEDGER, cc.LOCK):
            self.assertEqual(os.stat(os.path.join(self.root, name)).st_mode & 0o777, 0o600)
        self.assertEqual([n for n in os.listdir(self.root) if n.endswith(".tmp")], [])

    def test_snapshot(self):
        self.admit(1, R(1024, 1.0))
        self.admit(2, R(2048, 1.0))
        s = cc.snapshot(self.root, runner_state=lambda pid, start: "live")
        self.assertEqual(s["used"], {"memory_mib": 1024, "cpus": 1.0, "containers": 1, "reclaim_pending": 0})
        self.assertEqual([t["task_id"] for t in s["queue"]], [tid(2)])


class WaitTests(Base):
    def test_refill_after_release_within_one_poll(self):
        self.admit(1, R(2048, 1.0))
        self.live[2002] = "s"
        clock = [1000.0]
        polls = []

        def sleep(s):
            polls.append(s)
            clock[0] += s
            if len(polls) == 3:
                cc.release(self.root, tid(1))           # freed between two polls

        progress = []
        r = cc.wait_admit(self.root, tid(2), R(1024, 1.0), self.budget, max_s=3600, poll=1.0,
                          on_progress=progress.append, clock=lambda: clock[0], sleep=sleep,
                          runner=(2002, "s"), alive=self.alive)
        self.assertIsInstance(r, cc.Admitted)
        self.assertEqual(polls, [1.0, 1.0, 1.0])        # admitted on the very next poll after the release
        self.assertTrue(progress and all(isinstance(p, cc.Queued) for p in progress))
        self.assertEqual(progress[0].position, 1)

    def test_queue_timeout_with_an_injected_clock(self):
        self.admit(1, R(2048, 1.0))
        self.live[2002] = "s"
        clock = [0.0]

        def sleep(s):
            clock[0] += s

        r = cc.wait_admit(self.root, tid(2), R(1024, 1.0), self.budget, max_s=10, poll=1.0,
                          clock=lambda: clock[0], sleep=sleep, runner=(2002, "s"), alive=self.alive)
        self.assertIsInstance(r, cc.Refused)
        self.assertEqual(r.reason, cc.QUEUE_TIMEOUT)
        self.assertGreaterEqual(clock[0], 10)
        self.assertLess(clock[0], 12)
        self.assertEqual(self.ledger()["queue"], [])     # its ticket is withdrawn

    def test_stop_while_queued_withdraws(self):
        self.admit(1, R(2048, 1.0))
        self.live[2002] = "s"
        r = cc.wait_admit(self.root, tid(2), R(1024, 1.0), self.budget, max_s=100, clock=lambda: 0.0,
                          sleep=lambda s: None, runner=(2002, "s"), alive=self.alive, should_stop=lambda: True)
        self.assertIsInstance(r, cc.Refused)
        self.assertEqual(r.reason, cc.QUEUE_CANCELLED)
        self.assertEqual(self.ledger()["queue"], [])


class ReclaimPendingTests(Base):
    """B1 (review of b5fc7a4): a dead runner's reservation and address are kept, counted and marked reclaim_pending
    until the injected check positively confirms its container is gone (True); False (still there) and None (unknown,
    daemon down) keep it."""

    def fill_and_kill(self):
        self.assertIsInstance(self.admit(1, R(2048, 2.0)), cc.Admitted)     # the whole budget, ip .10
        del self.live[1001]                                                   # its runner died

    def test_reviewer_reproduction_no_double_admission_without_a_check(self):
        # The review's reproduction: task 1 holds the whole budget, its runner dies; task 2 must not be admitted (nor
        # get .10) while nobody has confirmed the container is gone. No check supplied = unknown.
        self.fill_and_kill()
        r = self.admit(2, R(512, 0.5))
        self.assertIsInstance(r, cc.Queued)
        res = self.ledger()["reservations"][tid(1)]
        self.assertEqual(res["ip_index"], 10)
        self.assertIsNotNone(res["reclaim_pending"])

    def test_gone_reclaims(self):
        self.fill_and_kill()
        seen = []
        a = self.admit(2, R(512, 0.5), gone=lambda t: seen.append(t) or True)
        self.assertIsInstance(a, cc.Admitted)
        self.assertEqual(a.ip_index, 10)                                      # the address is free again
        self.assertIn(tid(1), seen)
        self.assertEqual(list(self.ledger()["reservations"]), [tid(2)])

    def test_still_running_unknown_or_failing_check_keeps_the_reservation(self):
        def boom(t):
            raise RuntimeError("docker exploded")
        for answer in (lambda t: False, lambda t: None, boom):
            self.root = tempfile.mkdtemp(prefix="cc-pending-")
            self.live = {}
            self.fill_and_kill()
            r = self.admit(2, R(512, 0.5), gone=answer)
            self.assertIsInstance(r, cc.Queued, answer)
            led = self.ledger()
            self.assertEqual(led["reservations"][tid(1)]["ip_index"], 10)
            self.assertIsNotNone(led["reservations"][tid(1)]["reclaim_pending"])
            s = cc.snapshot(self.root, runner_state=lambda pid, start: "gone")
            self.assertEqual(s["used"]["memory_mib"], 2048)                   # still counted in the budget
            self.assertEqual(s["used"]["reclaim_pending"], 1)

    def test_removal_failure_then_success(self):
        # The cleanup (the dead runner's recovery or the daily prune) failed to remove the container: kept. A later
        # removal succeeds: the next lock holder reclaims.
        self.fill_and_kill()
        state = {"gone": False}

        def check(t):
            return state["gone"]

        self.assertIsInstance(self.admit(2, R(512, 0.5), gone=check), cc.Queued)
        self.assertIsInstance(self.admit(2, R(512, 0.5), gone=check), cc.Queued)
        state["gone"] = True
        self.assertIsInstance(self.admit(2, R(512, 0.5), gone=check), cc.Admitted)

    def test_standalone_reclaim_pass(self):
        self.fill_and_kill()
        out = cc.reclaim(self.root, container_gone=lambda t: False, alive=self.alive, now=5.0)
        self.assertEqual(out, {"reclaimed": [], "pending": [tid(1)]})
        out = cc.reclaim(self.root, container_gone=lambda t: True, alive=self.alive, now=6.0)
        self.assertEqual(out, {"reclaimed": [tid(1)], "pending": []})
        self.assertEqual(self.ledger()["reservations"], {})

    def test_release_with_a_check_keeps_a_container_that_is_still_there(self):
        self.admit(1, R(1024, 1.0))
        self.assertFalse(cc.release(self.root, tid(1), container_gone=lambda t: None))
        res = self.ledger()["reservations"][tid(1)]
        self.assertIsNotNone(res["reclaim_pending"])                          # the runner gave it up; not freed
        # pending entries are re-checked by the next lock holder even while their runner still lives
        self.assertIsInstance(self.admit(2, R(1536, 1.0), gone=lambda t: False), cc.Queued)
        self.assertIsInstance(self.admit(2, R(1536, 1.0), gone=GONE), cc.Admitted)
        self.assertTrue(cc.release(self.root, tid(2), container_gone=GONE))
        self.assertEqual(self.ledger()["reservations"], {})

    def test_the_pending_task_itself_is_not_admitted_again(self):
        self.admit(1, R(1024, 1.0))
        cc.release(self.root, tid(1), container_gone=lambda t: False)
        r = self.admit(1, R(1024, 1.0), gone=lambda t: False)
        self.assertIsInstance(r, cc.Refused)
        self.assertEqual(r.reason, cc.RECLAIM_PENDING)

    def test_concurrent_admission_while_pending_never_over_commits_or_reuses_the_address(self):
        self.assertIsInstance(self.admit(1, R(1024, 1.0)), cc.Admitted)       # .10, runner 1001 (dead to them)
        root = self.root
        go = os.path.join(root, "go")
        script = textwrap.dedent(f"""
            import os, sys, time
            sys.path.insert(0, {REPO!r})
            from cortados_router import container_capacity as cc
            root, base = sys.argv[1], int(sys.argv[2])
            while not os.path.exists({go!r}):
                time.sleep(0.005)
            budget = cc.Budget(memory_mib=2048, cpus=4.0, max_containers=None, subnet="10.77.0.0/24")
            got = []
            for i in range(30):
                t = "t20261201000000-%08x" % (base + i)
                r = cc.try_admit(root, t, cc.Request(512, 0.5), budget, runner=(os.getpid(), "x"),
                                 alive=lambda pid, start: pid != 1001, container_gone=lambda t: False)
                if isinstance(r, cc.Admitted):
                    got.append(r.ip_index)
                cc.release(root, t) if isinstance(r, cc.Queued) else None
            print(",".join(map(str, got)))
        """)
        procs = [subprocess.Popen([sys.executable, "-B", "-c", script, root, str(b)], stdout=subprocess.PIPE,
                                  text=True) for b in (100, 2000)]
        open(go, "w").close()
        outs = [p.communicate(timeout=120)[0] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0, 0])
        ips = [int(x) for o in outs for x in o.strip().split(",") if x]
        self.assertEqual(len(ips), 2)                                         # (2048 - 1024 still held) / 512
        self.assertNotIn(10, ips)
        led = self.ledger()
        self.assertIsNotNone(led["reservations"][tid(1)]["reclaim_pending"])
        self.assertLessEqual(sum(r["memory_mib"] for r in led["reservations"].values()), 2048)


class RunnerStateTests(Base):
    def test_snapshot_distinguishes_unknown_from_live(self):
        self.admit(1, R(512, 0.5))
        self.admit(2, R(512, 0.5))
        states = {1001: "live", 1002: "unknown"}
        s = cc.snapshot(self.root, runner_state=lambda pid, start: states[pid])
        self.assertEqual(s["reservations"][tid(1)]["runner"], "live")
        self.assertEqual(s["reservations"][tid(2)]["runner"], "unknown")

    def test_runner_state_of_real_processes(self):
        me = os.getpid()
        start = cc.process_start(me)
        self.assertEqual(cc.runner_state(me, start), "live")
        self.assertEqual(cc.runner_state(me, None), "unknown")              # no start recorded: cannot prove it
        self.assertEqual(cc.runner_state(me, start + " other"), "gone")
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.assertEqual(cc.runner_state(p.pid, "whatever"), "gone")


class WaitCancelTests(Base):
    """B3 (review of b5fc7a4): cancellation and the deadline are checked before every admission attempt."""

    def test_cancel_during_sleep_while_capacity_frees_is_cancelled_without_a_reservation(self):
        self.admit(1, R(2048, 1.0))
        self.live[2002] = "s"
        flag = {"stop": False}

        def sleep(s):
            cc.release(self.root, tid(1))                 # capacity frees ...
            flag["stop"] = True                           # ... and the task is cancelled in the same second

        r = cc.wait_admit(self.root, tid(2), R(1024, 1.0), self.budget, max_s=3600, clock=lambda: 0.0,
                          sleep=sleep, runner=(2002, "s"), alive=self.alive, should_stop=lambda: flag["stop"])
        self.assertIsInstance(r, cc.Refused)
        self.assertEqual(r.reason, cc.QUEUE_CANCELLED)
        led = self.ledger()
        self.assertEqual(led["reservations"], {})
        self.assertEqual(led["queue"], [])

    def test_cancel_racing_the_admission_itself_releases_the_new_reservation(self):
        # should_stop() turns true between the pre-check and the admission (the handoff): the reservation just made,
        # never launched, is released rather than leaked.
        self.live[2002] = "s"
        calls = {"n": 0}

        def should_stop():
            calls["n"] += 1
            return calls["n"] > 1                          # false on the pre-check, true right after

        r = cc.wait_admit(self.root, tid(2), R(1024, 1.0), self.budget, max_s=3600, clock=lambda: 0.0,
                          sleep=lambda s: None, runner=(2002, "s"), alive=self.alive, should_stop=should_stop)
        self.assertIsInstance(r, cc.Refused)
        self.assertEqual(r.reason, cc.QUEUE_CANCELLED)
        self.assertEqual(self.ledger()["reservations"], {})

    def test_capacity_freeing_after_the_deadline_is_a_timeout(self):
        self.admit(1, R(2048, 1.0))
        self.live[2002] = "s"
        clock = [0.0]

        def sleep(s):
            clock[0] += 20                                # one long sleep runs past max_s ...
            cc.release(self.root, tid(1))                 # ... and capacity frees only then

        r = cc.wait_admit(self.root, tid(2), R(1024, 1.0), self.budget, max_s=10, clock=lambda: clock[0],
                          sleep=sleep, runner=(2002, "s"), alive=self.alive)
        self.assertIsInstance(r, cc.Refused)
        self.assertEqual(r.reason, cc.QUEUE_TIMEOUT)
        led = self.ledger()
        self.assertEqual(led["reservations"], {})
        self.assertEqual(led["queue"], [])

    def test_container_gone_is_passed_through(self):
        self.admit(1, R(2048, 1.0))
        del self.live[1001]
        self.live[2002] = "s"
        r = cc.wait_admit(self.root, tid(2), R(1024, 1.0), self.budget, max_s=5, clock=lambda: 0.0,
                          sleep=lambda s: None, runner=(2002, "s"), alive=self.alive, container_gone=GONE)
        self.assertIsInstance(r, cc.Admitted)


class RealProcessTests(unittest.TestCase):
    def test_default_liveness_uses_pid_and_start_time(self):
        me = os.getpid()
        start = cc.process_start(me)
        self.assertTrue(start)
        self.assertTrue(cc.runner_alive(me, start))
        self.assertFalse(cc.runner_alive(me, start + " not this one"))
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.assertFalse(cc.runner_alive(p.pid, "whatever"))

    def test_concurrent_admits_from_two_processes_never_over_commit(self):
        root = tempfile.mkdtemp(prefix="cc-race-")
        go = os.path.join(root, "go")
        script = textwrap.dedent(f"""
            import os, sys, time
            sys.path.insert(0, {REPO!r})
            from cortados_router import container_capacity as cc
            root, base = sys.argv[1], int(sys.argv[2])
            while not os.path.exists({go!r}):
                time.sleep(0.005)
            budget = cc.Budget(memory_mib=2048, cpus=4.0, max_containers=None, subnet="10.77.0.0/24")
            got = 0
            for i in range(40):
                t = "t20261201000000-%08x" % (base + i)
                r = cc.try_admit(root, t, cc.Request(512, 0.5), budget, runner=(os.getpid(), "x"),
                                 alive=lambda pid, start: True)
                if isinstance(r, cc.Admitted):
                    got += 1
                cc.release(root, t) if isinstance(r, cc.Queued) else None
            print(got)
        """)
        procs = [subprocess.Popen([sys.executable, "-B", "-c", script, root, str(b)], stdout=subprocess.PIPE,
                                  text=True) for b in (0, 1000)]
        open(go, "w").close()
        outs = [p.communicate(timeout=120)[0] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0, 0])
        admitted = sum(int(o.strip()) for o in outs)
        with open(os.path.join(root, cc.LEDGER)) as f:
            led = json.load(f)
        self.assertEqual(admitted, len(led["reservations"]))
        self.assertLessEqual(sum(r["memory_mib"] for r in led["reservations"].values()), 2048)
        self.assertEqual(admitted, 4)                    # 2048 / 512: filled exactly, never more
        ips = [r["ip_index"] for r in led["reservations"].values()]
        self.assertEqual(len(set(ips)), len(ips))


if __name__ == "__main__":
    unittest.main()
