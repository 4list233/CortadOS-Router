"""One admission owner for the provider's resident backends (docs/BACKEND-ADMISSION.md). Fakes only: fake CLIs, fake
processes, throwaway homes."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("CORTADOS_HOME", tempfile.mkdtemp())
os.environ.setdefault("CORTADOS_SCARCITY_REFRESH", "off")

from cortados_router.provider import admission, anthropic_wire as wire, live, run_procs, search_lane, server, vendor_lane
from cortados_router.provider import vendor_lanes_config
from cortados_router.provider.bridge import BridgeError
from tests import test_provider as tp
from tests.provider_fakes import setUpModule, tearDownModule  # noqa: F401  (FAKE_* reach the fake CLIs)

READ = tp.READ_TOOL
RUN, OTHER = "t20261202000000-aaaaaaaa", "t20261202000000-bbbbbbbb"
CLAUDE, CODEX = admission.WEIGHTS_MB["claude"], admission.WEIGHTS_MB["codex"]


def cap(n):
    return mock.patch.object(server, "MAX_SESSIONS", n)


def until(cond, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return bool(cond())


class Proc:
    """A process that runs until it is told to exit."""
    pid = 0

    def __init__(self):
        self.rc = None

    def poll(self):
        return self.rc


class FakeSession(SimpleNamespace):
    """A backend whose close() ends its process only while `dies`."""

    def close(self):
        self.closes += 1
        if self.dies:
            self.proc.rc = 0


class RegistryBase(unittest.TestCase):
    def setUp(self):
        self.made, self.dies, self.start = [], True, None

        def factory(kind):
            def make(reg, **kw):
                if self.start:
                    self.start()
                s = FakeSession(id=uuid.uuid4().hex, lock=threading.Lock(), last_used=time.time(), history=[],
                                proc=Proc(), dies=self.dies, closes=0)
                run_procs.track(s.proc, kind)
                self.made.append(s)
                return s
            return make
        self.reg = server.Registry(gateway_url="", token="t", session_factories={
            "claude-cli": factory("claude"), "codex-cli": factory("codex")})
        self.reg.ended_runs = lambda: set()
        self.turn = wire.parse_request({"tools": [READ], "messages": [{"role": "user", "content": "x"}]})

    def tearDown(self):
        for s in self.made:                             # ends the registry's watcher thread
            s.proc.rc = 0

    def open(self, provider="claude-cli", conv=None, waiting=False, idle=0.0, **route):
        s = self.reg.new(self.turn, keep=True, route={"provider": provider, "model": "m", **route},
                         scope=conv, wire_path="/v1/messages")
        s.history.append("reply-" + s.id)
        s.awaiting_tool_result = waiting
        s.last_used = time.time() - idle
        return s

    def view(self):
        return self.reg.admission_view()

    def refused(self):
        return self.assertRaises(server.AdmissionRefused)


class CountingTests(RegistryBase):
    @mock.patch.object(run_procs, "same_process", return_value=True)
    def test_orphaned_tracked_helper_keeps_backend_charged(self, _same):
        # The watcher recorded a helper before its root exited. Its reparenting must
        # not free admission; only a later observation proving its exit can do that.
        with mock.patch.object(threading.Thread, "start"):
            with run_procs.scope(self.reg, RUN):
                s = self.open()
        entry = self.reg._run_procs[RUN][0]
        s.proc.pid = 101
        entry.observe({101: (1, "root"), 102: (101, "helper")})
        s.proc.rc = 0
        self.reg.sessions.pop(s.id)
        entry.observe({102: (1, "helper")})
        self.assertEqual(self.view()["mb"], CLAUDE)
        self.assertTrue(s.admitted.running())
        # A failed process-table read keeps the last known helper charged.
        with mock.patch.object(run_procs, "_table", return_value=None):
            run_procs.observe([entry])
        self.assertEqual(self.view()["mb"], CLAUDE)
        # Reused helper pid is not the old process.
        entry.observe({102: (1, "another process")})
        self.assertEqual(self.view()["mb"], 0)

    def real_tree(self):
        """(root, helper pid): a real process and its helper, which outlives it in another session."""
        code = ("import subprocess, sys, time; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
                "start_new_session=True, stdout=subprocess.DEVNULL); print(p.pid, flush=True); time.sleep(120)")
        root = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        self.addCleanup(root.stdout.close)
        self.addCleanup(lambda: (root.kill(), root.wait()))
        helper = int(root.stdout.readline())

        def end():
            try:
                os.kill(helper, 9)                      # ours: it sleeps 120 s, longer than this test
            except ProcessLookupError:
                pass
        self.addCleanup(end)
        return root, helper

    def test_a_backend_without_a_run_counts_its_orphaned_helper(self):
        b = self.reg.reserve_transient()
        root, helper = self.real_tree()
        with run_procs.holding(b):                      # an ordinary session: no x-cortados-run-id, so no scope
            run_procs.track(root, "claude")
        self.assertEqual(self.reg._run_procs, {})       # run-ended release stays run-scoped
        self.assertTrue(until(lambda: any(helper in e.helpers() for e in b.trees)))
        self.reg.release_transient(b)
        root.kill()
        root.wait()
        self.assertTrue(b.running())
        self.assertEqual(self.view()["mb"], CLAUDE)
        self.reg.release_run(RUN)                       # another run's end is not this session's
        os.kill(helper, 0)
        os.kill(helper, 9)
        self.assertTrue(until(lambda: self.view()["mb"] == 0))
        self.assertTrue(until(lambda: not self.reg._watching))  # the watcher ends with the last tree

    def test_a_conversation_without_a_run_is_tracked(self):
        with mock.patch.object(threading.Thread, "start"):
            s = self.open()
        (entry,) = s.admitted.trees
        self.assertIs(entry.proc, s.proc)
        self.assertEqual(self.reg._run_procs, {})

    def test_a_run_and_its_admission_share_one_entry(self):
        with mock.patch.object(threading.Thread, "start"), run_procs.scope(self.reg, RUN):
            s = self.open()
        self.assertEqual([id(e) for e in self.reg._run_procs[RUN]], [id(e) for e in s.admitted.trees])

    def test_a_root_that_is_no_real_child_has_no_descendants(self):
        # pid 0's children are the whole machine: a stand-in's tree must never be that.
        entry = run_procs.Tracked(Proc())
        entry.observe({1: (0, "launchd"), 50: (1, "x")})
        self.assertEqual(entry.helpers(), {})

    def observed_tree(self):
        """(backend, root, helper): a released transient whose real tree was looked at once and never again."""
        root, helper = self.real_tree()
        b = self.reg.reserve_transient()
        with mock.patch.object(threading.Thread, "start"), run_procs.holding(b):
            run_procs.track(root, "claude")             # no watcher: the observation below stays the last one
        run_procs.observe(b.trees)
        self.assertIn(helper, b.trees[0].helpers())
        self.reg.release_transient(b)
        return b, root, helper

    def test_a_helper_that_exited_since_the_last_look_does_not_count(self):
        b, root, helper = self.observed_tree()
        root.kill()
        root.wait()
        self.assertEqual(self.view()["mb"], CLAUDE)     # the live orphan counts, by the same check
        os.kill(helper, 9)
        self.assertTrue(until(lambda: self.view()["mb"] == 0))
        self.assertIn(helper, b.trees[0].helpers())     # by a fresh look at the pid, not by a new observation

    def test_a_reused_helper_pid_does_not_count(self):
        b, root, helper = self.observed_tree()
        root.kill()
        root.wait()
        with b.trees[0].lock:
            b.trees[0].seen[helper] = "Thu Jan  1 00:00:00 1970"        # the pid is another process's since
        self.assertEqual(self.view()["mb"], 0)

    def test_a_helper_whose_start_time_cannot_be_read_counts(self):
        b, root, helper = self.observed_tree()
        root.kill()
        root.wait()
        with mock.patch.object(run_procs, "_start_time", return_value=None):
            self.assertEqual(self.view()["mb"], CLAUDE)

    def test_an_exited_unreaped_process_is_gone(self):
        p = subprocess.Popen(["/bin/sleep", "0"])
        self.addCleanup(p.wait)
        start = run_procs._start_time(p.pid)
        self.assertTrue(until(lambda: not run_procs.same_process(p.pid, start or "x")))

    def test_the_start_time_read_here_is_the_one_the_table_has(self):
        p = subprocess.Popen(["/bin/sleep", "60"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        start = run_procs._table()[p.pid][1]
        if sys.platform == "darwin":
            self.assertEqual(run_procs._start_time(p.pid), start)
        self.assertTrue(run_procs.same_process(p.pid, start))
        with mock.patch.dict(os.environ, {"TZ": "Asia/Tokyo"}):         # whatever zone the provider runs in
            self.assertEqual(run_procs._table()[p.pid][1], start)

    def test_kinds_and_weights(self):
        self.open()
        self.open("codex-cli")
        v = self.view()
        self.assertEqual(v["conversations"], 2)
        self.assertEqual(v["resident"], {"claude": {"count": 1, "mb": CLAUDE}, "codex": {"count": 1, "mb": CODEX}})
        self.assertEqual((v["mb"], v["limit_mb"]), (CLAUDE + CODEX, v["cap"] * CLAUDE))

    def test_the_weights_are_the_measured_ones(self):
        self.assertEqual((CLAUDE, CODEX, admission.WEIGHTS_MB["search"]), (244 + 11, 103, 244))
        self.assertEqual(max(admission.WEIGHTS_MB.values()), admission.SLOT_MB)

    def test_local_and_api_bindings_are_not_counted(self):
        with cap(4):
            for _ in range(6):
                self.open(server.local_lane.LANE_PREFIX + "pro", local={"node": {}, "model": {}})
                self.open(server.routing.API_PROVIDER)
            self.assertEqual((self.view()["conversations"], self.view()["mb"], self.reg._opening), (0, 0, 0))
            self.assertEqual(len(self.reg.sessions), 12)
            for _ in range(4):
                self.open()
            with self.refused():
                self.open()

    def test_default_is_128_conversations_of_any_kind(self):
        for i in range(128):
            self.open("codex-cli" if i % 2 else "claude-cli")
        with self.refused():
            self.open("codex-cli")
        with self.refused():
            self.open()
        b = self.reg.reserve_transient()                                # room by weight
        self.reg.release_transient(b)

    def test_last_slot_race_admits_exactly_one(self):
        with cap(4):
            for _ in range(3):
                self.open()
            go, won, lost, odd = threading.Barrier(16), [], [], []
            self.start = lambda: time.sleep(0.05)

            def run():
                go.wait()
                try:
                    won.append(self.reg.new(self.turn, keep=True))
                except server.AdmissionRefused:
                    lost.append(1)
                except BaseException as exc:
                    odd.append(exc)
            ts = [threading.Thread(target=run) for _ in range(16)]
            [t.start() for t in ts]
            [t.join(20) for t in ts]
            self.assertEqual((len(won), len(lost), odd), (1, 15, []))
            self.assertEqual((self.reg._opening, self.view()["conversations"]), (0, 4))

    def test_a_failed_start_releases_everything(self):
        with cap(4):
            for _ in range(3):
                self.open()

            def boom():
                raise BridgeError("no")
            self.start = boom
            for _ in range(5):
                with self.assertRaises(BridgeError):
                    self.reg.new(self.turn, keep=True)
            b = self.reg.reserve_transient()
            with self.assertRaises(BridgeError):
                self.reg.new(self.turn, keep=False, backend=b)
            self.reg.release_transient(b)
            self.start = None
            self.assertEqual((self.reg._opening, self.view()["conversations"], self.view()["mb"]), (0, 3, 3 * CLAUDE))
            self.open()

    def test_a_process_left_by_a_failed_start_is_counted_until_it_exits(self):
        left = Proc()

        def factory(reg, **kw):
            run_procs.track(left, "codex")
            raise BridgeError("handshake")
        self.reg._factories["codex-cli"] = factory
        with self.assertRaises(BridgeError):
            self.open("codex-cli")
        self.assertEqual((self.view()["mb"], self.view()["closing"], self.reg._opening), (CODEX, 1, 0))
        left.rc = 0
        self.assertEqual(self.view()["mb"], 0)

    def test_a_closing_backend_holds_its_slot_and_weight_until_its_process_exits(self):
        with cap(4):
            ss = [self.open() for _ in range(4)]
            ss[0].dies = False
            self.reg.drop(ss[0])
            v = self.view()
            self.assertEqual((ss[0].closes, v["conversations"], v["mb"], v["closing"]), (1, 4, 4 * CLAUDE, 1))
            with self.refused():
                self.open()
            ss[0].proc.rc = 0
            self.assertEqual(self.view()["closing"], 0)
            self.open()

    def test_a_run_ended_teardown_holds_its_weight_until_exit(self):
        with run_procs.scope(self.reg, RUN):
            s = self.open()
        s.dies = False
        with mock.patch.object(run_procs, "stop_trees", return_value=1):
            self.reg.release_run(RUN)
            self.assertEqual((self.view()["closing"], self.view()["mb"]), (1, CLAUDE))
        s.proc.rc = 0
        self.assertEqual(self.view()["mb"], 0)

    def test_a_transient_is_refused_past_the_weight_and_released_on_release(self):
        with cap(4):
            for _ in range(3):
                self.open()
            b = self.reg.reserve_transient()
            with self.refused():
                self.reg.reserve_transient()
            self.reg.release_transient(b)
            self.reg.release_transient(b)                               # idempotent
            self.assertEqual(self.view()["mb"], 3 * CLAUDE)
            self.reg.release_transient(self.reg.reserve_transient())

    def test_a_released_transient_whose_process_still_runs_is_counted(self):
        b = self.reg.reserve_transient()
        p = Proc()
        with run_procs.holding(b):
            run_procs.track(p, "search")
        self.reg.release_transient(b)
        self.assertEqual(self.view()["mb"], 244)
        p.rc = 0
        self.assertEqual(self.view()["mb"], 0)


class RetirementTests(RegistryBase):
    def test_a_retired_backend_is_gone_before_the_opening_proceeds(self):
        with cap(4):
            old = [self.open(conv=f"c{i}", idle=600 - i) for i in range(4)]
            self.open(conv="new")
            self.assertEqual((old[0].closes, old[0].proc.rc, self.view()["conversations"]), (1, 0, 4))

    def test_a_retired_backends_helper_gets_a_moment_to_exit(self):
        # A CLI's MCP shim ends on its root's exit, moments later: not a reason to refuse the opening.
        with cap(4):
            old = [self.open(conv=f"c{i}", idle=600 - i) for i in range(4)]
            entry, gone = run_procs.Tracked(old[0].proc), []
            entry.seen = {12345: "helper"}
            old[0].admitted.trees.append(entry)

            def same(pid, start):
                if old[0].proc.rc is not None:
                    gone.append(pid)
                return len(gone) < 4
            with mock.patch.object(run_procs, "same_process", side_effect=same):
                self.open(conv="new")
            self.assertEqual(self.reg._opening, 0)

    def test_an_opening_is_refused_when_a_retired_helper_stays(self):
        with cap(4), mock.patch.object(admission, "HELPER_EXIT_S", 0.1):
            old = [self.open(conv=f"c{i}", idle=600 - i) for i in range(4)]
            entry = run_procs.Tracked(old[0].proc)
            entry.seen = {12345: "helper"}
            old[0].admitted.trees.append(entry)
            with mock.patch.object(run_procs, "same_process", return_value=True):
                with self.refused():
                    self.open(conv="new")
            self.assertEqual(self.reg._opening, 0)

    def test_an_opening_is_refused_when_the_retired_backend_will_not_die(self):
        with cap(4):
            old = [self.open(conv=f"c{i}", idle=600 - i) for i in range(4)]
            old[0].dies = False
            made = len(self.made)
            with self.refused():
                self.open(conv="new")
            self.assertEqual((len(self.made), self.reg._opening), (made, 0))

    def test_a_workers_opening_retires_a_waiting_parent_and_the_parent_is_recovered_free(self):
        with cap(admission.MIN_CAP):
            parents = [self.open(conv=f"p{i}", waiting=True, idle=300 - i) for i in range(admission.MIN_CAP)]
            for p in parents:
                p.rebuild_budget.used = server.REBUILD_MAX              # nothing left: the provider's own retirement is free
            with self.refused():
                self.open(conv="main")                                  # a main session never retires a tool wait
            with run_procs.scope(self.reg, RUN):
                w = self.open(conv="w")
            self.assertEqual((parents[0].closes, parents[1].closes), (1, 0))
            rec = self.reg.recoverable[parents[0].id]
            w.last_used = time.time() - 300                             # the worker is done; its parent comes back
            back = wire.ClientTurn("", [READ], [], {}, history=list(parents[0].history))
            with self.assertRaises(server.Rebuild):
                self.reg._rebuild_or_refuse(back, "p0", "/v1/messages")
            with run_procs.scope(self.reg, OTHER):
                new = self.reg.rebuild(rec, back, superseded=True, transcript=[], scope="p0", wire_path="/v1/messages")
            self.assertEqual(new.history, parents[0].history)
            self.assertEqual((new.rebuild_budget.used, new.rebuild_budget.pending), (server.REBUILD_MAX, 0))
            self.assertEqual((w.closes, parents[1].closes), (1, 0))     # idle first, tool waits last
            self.assertEqual((self.view()["conversations"], self.reg._opening), (admission.MIN_CAP, 0))

    def test_every_cap_from_the_minimum_lets_waiting_parents_and_workers_finish(self):
        for n in (admission.MIN_CAP, admission.MIN_CAP + 1, 7):
            with self.subTest(cap=n), cap(n):
                ps = []
                with run_procs.scope(self.reg, RUN):
                    for i in range(n):
                        ps.append(self.open(conv=f"{n}p{i}", waiting=True, idle=200))
                    for i, p in enumerate(ps):                          # each parent's worker opens, then it returns
                        self.open(conv=f"{n}w{i}").last_used = time.time() - 200
                        if self.reg.get(p.id) is not p:
                            back = wire.ClientTurn("", [READ], [], {}, history=list(p.history))
                            got = self.reg.rebuild(self.reg.recoverable[p.id], back, superseded=True, transcript=[],
                                                   scope=p.scope, wire_path="/v1/messages")
                            got.last_used = time.time() - 200
                        self.assertLessEqual(self.view()["conversations"], n)
                for s in list(self.reg.sessions.values()):
                    self.reg.drop(s)

    def test_an_idle_parent_without_a_rebuild_left_makes_room_for_a_worker_only(self):
        with cap(4):
            ps = [self.open(conv=f"p{i}", idle=300 - i) for i in range(4)]
            for p in ps:
                p.rebuild_budget.used = server.REBUILD_MAX
            with self.refused():
                self.open(conv="main")
            with run_procs.scope(self.reg, RUN):
                self.open(conv="w")
            self.assertTrue(self.reg.recoverable[ps[0].id].free)

    def test_nothing_is_retired_when_it_could_not_make_room(self):
        with cap(4):
            idle = self.open(conv="idle", idle=600)
            for _ in range(3):
                self.reg.reserve_transient()
            self.reg.reserve_transient(side=True)
            with mock.patch.object(admission, "SLOT_MB", 2 * admission.SLOT_MB), cap(1), self.refused():
                self.open(conv="new")
            self.assertEqual(idle.closes, 0)

    def test_a_recently_waiting_parent_is_kept(self):
        with cap(4), run_procs.scope(self.reg, RUN):
            for i in range(4):
                self.open(conv=f"p{i}", waiting=True, idle=5)
            with self.refused():
                self.open(conv="w")

    def test_a_free_record_outlives_ordinary_ones(self):
        with cap(4), mock.patch.object(server, "RECOVERABLE_MAX", 2), run_procs.scope(self.reg, RUN):
            p = self.open(conv="p", waiting=True, idle=300)
            rest = [self.open(conv=f"r{i}", waiting=True, idle=1) for i in range(3)]
            self.open(conv="w")                                         # retires p
            for s in rest:
                s.awaiting_tool_result, s.last_used = False, time.time() - 400
            for i in range(3):
                self.open(conv=f"n{i}")
            self.assertIn(p.id, self.reg.recoverable)
            self.assertEqual(len(self.reg.recoverable), 2)


class RebuildTests(RegistryBase):
    def rebuild(self, old):
        t = wire.ClientTurn("", [READ], [], {}, history=["rewritten", old.history[-1]])
        return self.reg.rebuild(old, t, superseded=True, transcript=[], scope=old.scope, wire_path="/v1/messages")

    def test_a_rebuild_at_a_full_cap_runs_and_both_backends_are_counted(self):
        with cap(4):
            ss = [self.open(conv=f"c{i}") for i in range(4)]
            seen = []
            self.start = lambda: seen.append(self.view())
            new = self.rebuild(ss[0])
            self.assertEqual((seen[0]["conversations"], seen[0]["mb"]), (5, 5 * CLAUDE))
            self.assertEqual((ss[0].closes, self.view()["conversations"], self.reg._opening), (1, 4, 0))
            self.assertIs(self.reg.get(new.id), new)

    def test_the_overlap_is_bounded_and_its_refusal_is_retryable(self):
        with cap(4):
            ss = [self.open(conv=f"c{i}") for i in range(4)]
            inside, go, out = threading.Semaphore(0), threading.Event(), []

            def hold():
                inside.release()
                go.wait(10)
            self.start = hold
            ts = [threading.Thread(target=lambda s=s: out.append(self.rebuild(s))) for s in ss[:admission.OVERLAP_MAX]]
            [t.start() for t in ts]
            for _ in ts:
                self.assertTrue(inside.acquire(timeout=10))
            with self.refused() as cm:
                self.rebuild(ss[3])
            self.assertNotIsInstance(cm.exception, server.Refused)
            self.assertIs(self.reg.get(ss[3].id), ss[3])                # untouched
            self.assertEqual((ss[3].closes, ss[3].rebuild_budget.used, ss[3].rebuild_budget.pending), (0, 0, 0))
            self.assertFalse(ss[3].lock.locked())
            go.set()
            [t.join(10) for t in ts]
            self.start = None
            self.assertEqual(len(out), len(ts))
            self.assertEqual((self.reg._opening, self.view()["overlaps"], self.view()["conversations"]), (0, 0, 4))
            self.rebuild(ss[3])

    def test_a_failed_rebuild_start_gives_the_overlap_back(self):
        with cap(4):
            ss = [self.open(conv=f"c{i}") for i in range(4)]

            def boom():
                raise BridgeError("no")
            self.start = boom
            for _ in range(admission.OVERLAP_MAX + 2):
                with self.assertRaises(BridgeError):
                    self.rebuild(ss[0])
            self.assertEqual((self.view()["overlaps"], self.reg._opening, self.view()["conversations"]), (0, 0, 4))
            self.assertIs(self.reg.get(ss[0].id), ss[0])

    def resident(self):
        return sum(s.proc.rc is None for s in self.made)

    def untouched(self, s):
        self.assertIs(self.reg.get(s.id), s)
        self.assertEqual((s.closes, s.rebuild_budget.used, s.rebuild_budget.pending, s.lock.locked()), (0, 0, 0, False))

    def test_replaced_backends_that_survive_close_keep_their_overlap(self):
        with cap(4):
            ss = [self.open(conv=f"c{i}") for i in range(4)]
            for s in ss:
                s.dies = False
            for s in ss[:admission.OVERLAP_MAX]:
                self.rebuild(s)
            for s in ss[admission.OVERLAP_MAX:]:
                with self.refused() as cm:
                    self.rebuild(s)
                self.assertNotIsInstance(cm.exception, server.Refused)
                self.untouched(s)
            v = self.view()
            self.assertEqual((self.resident(), v["conversations"], v["closing"], v["overlaps"], v["refused"]["overlap"]),
                             (6, 6, 2, 2, 2))

    def test_failed_rebuild_starts_that_leave_their_process_keep_their_overlap(self):
        left = []

        def boom():
            left.append(Proc())
            run_procs.track(left[-1], "claude")
            raise BridgeError("handshake")
        with cap(4):
            ss = [self.open(conv=f"c{i}") for i in range(4)]
            self.start = boom
            for _ in range(admission.OVERLAP_MAX):
                with self.assertRaises(BridgeError):
                    self.rebuild(ss[0])
            for _ in range(4):
                with self.refused():
                    self.rebuild(ss[0])
            self.untouched(ss[0])
            v = self.view()
            self.assertEqual((len(left), v["conversations"], v["closing"], v["overlaps"]), (2, 6, 2, 2))

    def test_the_overlap_is_given_back_when_the_process_exits(self):
        with cap(4):
            ss = [self.open(conv=f"c{i}") for i in range(4)]
            for s in ss[:2]:
                s.dies = False
                self.rebuild(s)
            with self.refused():
                self.rebuild(ss[2])
            ss[0].proc.rc = 0
            self.assertEqual((self.view()["overlaps"], self.view()["conversations"]), (1, 5))
            self.rebuild(ss[2])
            self.assertEqual((self.view()["overlaps"], self.view()["conversations"]), (1, 5))
            ss[1].proc.rc = 0
            self.assertEqual((self.view()["overlaps"], self.view()["conversations"]), (0, 4))

    def test_a_rebuild_whose_run_ended_keeps_its_overlap_until_its_backend_is_gone(self):
        with cap(4):
            ss = [self.open(conv=f"c{i}") for i in range(4)]
            made, ss[0].run_id = len(self.made), RUN
            with mock.patch.object(self.reg, "_run_ended_locked", return_value=True), \
                    mock.patch.object(self.reg, "_release"), self.assertRaises(server.RunEnded):
                self.rebuild(ss[0])
            self.assertEqual((self.view()["overlaps"], self.view()["conversations"]), (1, 5))
            self.made[made].proc.rc = 0
            self.assertEqual((self.view()["overlaps"], self.view()["conversations"]), (0, 4))

    def test_vendor_rebuilds_at_a_full_cap_are_bounded_too(self):
        with cap(8):
            self.reg._factories["vendor-x"] = server.VendorSession
            vs = [self.open("vendor-x", conv=f"v{i}") for i in range(4)]
            for v in vs:
                self.reg.release_transient(v.admitted)                  # their first turn ended
            for i in range(8):
                self.open(conv=f"c{i}")
            new = [self.rebuild(v) for v in vs[:admission.OVERLAP_MAX]]
            with self.refused():
                self.rebuild(vs[2])
            for v in new:
                self.reg.release_transient(v.admitted)
            self.assertEqual(self.view()["overlaps"], 0)
            self.rebuild(vs[2])


class SideLaneTests(RegistryBase):
    def test_bounded_outside_the_cap_and_not_taken_by_ordinary_work(self):
        with cap(4), mock.patch.object(admission, "SIDE_WAIT_S", 0.05):
            for _ in range(4):
                self.open()
            got = [self.reg.reserve_transient(side=True) for _ in range(admission.SIDE_LANE_SLOTS)]
            self.assertEqual(self.view()["side_lane"], {"in_use": admission.SIDE_LANE_SLOTS,
                                                       "slots": admission.SIDE_LANE_SLOTS})
            self.assertEqual(self.view()["conversations"], 4)
            with self.refused():
                self.reg.reserve_transient(side=True)
            with self.refused():
                self.reg.reserve_transient()
            with self.refused():
                self.open()
            self.reg.release_transient(got[0])
            with self.refused():
                self.reg.reserve_transient()                            # a free side slot is not ordinary room
            self.reg.reserve_transient(side=True)

    def test_a_full_lane_waits_for_a_slot(self):
        with cap(4):
            for _ in range(4):
                self.open()
            got = [self.reg.reserve_transient(side=True) for _ in range(admission.SIDE_LANE_SLOTS)]
            threading.Timer(0.3, lambda: self.reg.release_transient(got[0])).start()
            self.reg.reserve_transient(side=True)

    def test_a_full_lane_uses_ordinary_room(self):
        for _ in range(admission.SIDE_LANE_SLOTS + 2):
            self.reg.reserve_transient(side=True)
        self.assertEqual(self.view()["side_lane"]["in_use"], admission.SIDE_LANE_SLOTS)
        self.assertEqual(self.view()["mb"], 2 * admission.SLOT_MB)


class MemoryTests(RegistryBase):
    def floor(self, reading, floor=1000):
        self.now = 100.0
        self.reg.memory = admission.MemoryFloor(floor, reader=reading, clock=lambda: self.now)
        self.reg.memory.sample()

    def test_below_the_floor_refuses_a_new_backend_only(self):
        s = self.open(conv="c")
        self.floor(lambda: 999 * admission.MB)
        with self.refused():
            self.open()
        with self.refused():
            self.reg.reserve_transient()
        self.reg.release_transient(self.reg.reserve_transient(side=True))
        t = wire.ClientTurn("", [READ], [], {}, history=["rewritten", s.history[-1]])
        new = self.reg.rebuild(s, t, superseded=True, transcript=[], scope="c", wire_path="/v1/messages")
        with self.reg._lock:
            self.reg._retire_locked(new, time.time())
        new.close()
        back = wire.ClientTurn("", [READ], [], {}, history=list(new.history))
        self.reg.rebuild(self.reg.recoverable[new.id], back, superseded=True, transcript=[], scope="c",
                         wire_path="/v1/messages")                      # a recovery is a continuation
        self.reg.router = lambda body, client, **kw: {"provider": "claude-cli", "model": "m"}
        self.reg.route_new({}, "x", continuation=True)
        self.reg.release_opening()
        with self.refused():
            self.reg.route_new({}, "x")
        self.assertEqual(self.view()["memory"]["state"], "low")
        self.assertEqual(self.view()["refused"]["memory"], 3)

    def test_at_the_floor_admits(self):
        self.floor(lambda: 1000 * admission.MB)
        self.open()
        self.assertEqual(self.view()["memory"], {"state": "ok", "floor_mb": 1000, "available_mb": 1000})

    def test_an_unreadable_sample_fails_open_and_says_so(self):
        def broken():
            raise ValueError("no vm_stat")
        with self.assertLogs("cortados.provider", "WARNING") as logs:
            self.floor(broken)
            self.open()
        self.assertEqual(len([l for l in logs.output if "memory floor" in l]), 1, logs.output)
        self.assertEqual(self.view()["memory"]["state"], "unknown")

    def test_an_old_sample_fails_open(self):
        self.floor(lambda: 1)
        self.now += admission.SAMPLE_MAX_AGE_S + 1
        with self.assertLogs("cortados.provider", "WARNING"):
            self.open()

    def test_no_request_samples(self):
        calls = []
        self.floor(lambda: calls.append(1) or 10 ** 12)
        for _ in range(5):
            self.open()
            self.view()
        self.assertEqual(len(calls), 1)

    def test_off_by_default_and_then_never_read(self):
        self.assertEqual(self.view()["memory"], {"state": "off", "floor_mb": 0, "available_mb": None})
        self.floor(lambda: self.fail("read"), floor=0)
        self.open()

    def test_the_reaper_thread_samples(self):
        self.reg.memory = mock.Mock()
        stop = threading.Event()
        t = threading.Thread(target=server.reap_loop, args=(self.reg, stop, 0.01), daemon=True)
        t.start()
        self.assertTrue(until(lambda: self.reg.memory.sample.call_count >= 2))
        stop.set()
        t.join(5)


class StartupTests(unittest.TestCase):
    def start(self, **env):
        return subprocess.run([sys.executable, "-B", "-c", "from cortados_router.provider import server; "
                               "print(server.MAX_SESSIONS, server.MIN_FREE_MB)"], capture_output=True, text=True,
                              env={"PATH": os.environ["PATH"], "HOME": tempfile.gettempdir(),
                                   "CORTADOS_HOME": os.environ["CORTADOS_HOME"], **env}, timeout=60)

    def test_unset_is_128_and_no_floor(self):
        self.assertEqual(self.start().stdout.split(), ["128", "0"])

    def test_the_minimum_starts(self):
        self.assertEqual(self.start(CORTADOS_PROVIDER_MAX_SESSIONS=str(admission.MIN_CAP)).stdout.split()[0],
                         str(admission.MIN_CAP))

    def test_below_the_minimum_or_garbage_is_refused_with_a_clear_error(self):
        for bad in (str(admission.MIN_CAP - 1), "0", "-1", "many"):
            r = self.start(CORTADOS_PROVIDER_MAX_SESSIONS=bad)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertIn(f"CORTADOS_PROVIDER_MAX_SESSIONS must be an integer of at least {admission.MIN_CAP}", r.stderr)
        r = self.start(CORTADOS_PROVIDER_MIN_FREE_MB="-5")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("CORTADOS_PROVIDER_MIN_FREE_MB", r.stderr)


class EndpointBase(tp.EndpointHarness):
    def setUp(self):
        super().setUp()
        self.reg.ended_runs = lambda: set()

    def request(self, body, path="/v1/messages", **headers):
        h = {"content-type": "application/json", "authorization": "Bearer " + tp.TOKEN, **headers}
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(), method="POST", headers=h)
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.status, r.read().decode(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), e.headers

    def ask(self, text="hello", conv="c", run=None, tools=True, model="cortados", headers=None, **body):
        h = {"X-Claude-Code-Session-Id": conv, "User-Agent": "claude-cli/2.1.304 (external, cli)"}
        if run:
            h["x-cortados-run-id"] = run
        return self.request({"model": model, "messages": [{"role": "user", "content": text}],
                             **({"tools": tools if isinstance(tools, list) else [READ]} if tools else {}), **body},
                            **h, **(headers or {}))

    def fill(self, n):
        for i in range(n):
            self.assertEqual(self.ask(conv=f"fill{i}")[0], 200)

    def mb(self):
        return self.reg.admission_view()["mb"]


class EndpointTests(EndpointBase):
    def test_refusal_is_503_with_retry_after_on_both_wires_and_reserves_nothing(self):
        routed = []
        with cap(2):
            self.fill(2)
            self.reg.router = lambda body, client, **kw: routed.append(1) or {"error": "x"}
            for code, raw, h in (self.ask(conv="new"), self.ask(conv="one", tools=False), self.ask(conv="s", stream=True)):
                self.assertEqual((code, h["Retry-After"]), (503, str(admission.RETRY_AFTER_S)), raw)
                d = json.loads(raw)
                self.assertEqual((d["type"], d["error"]["type"]), ("error", "overloaded_error"))
            tool = {"type": "function", "name": "Read", "description": "r", "parameters": {"type": "object"}}
            code, raw, h = self.request({"model": "cortados", "input": [{"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "x"}]}], "tools": [tool], "stream": True}, path="/v1/responses",
                **{"session-id": "cx"})
            self.assertEqual((code, h["Retry-After"]), (503, str(admission.RETRY_AFTER_S)), raw)
            self.assertEqual(json.loads(raw)["error"]["type"], "overloaded_error")
            self.assertNotEqual(h.get("x-should-retry"), "false")
            self.assertEqual((routed, self.reg._opening), ([], 0))
            v = self.reg.admission_view()
            self.assertEqual(v["refused"]["capacity"], 4)
            self.assertLessEqual(v["refused_since"], time.time())

    def test_the_fixed_model_endpoint_refuses_the_same_way(self):
        with cap(1):
            self.fill(1)
            code, _, h = self.ask(conv="new")
            self.assertEqual((code, h["Retry-After"]), (503, str(admission.RETRY_AFTER_S)))

    def test_a_classifier_side_query_succeeds_at_a_full_cap(self):
        with cap(2):
            self.fill(2)
            for model in ("claude-haiku-5-5", "claude-sonnet-5-5"):
                code, raw, _ = self.ask("classify", run=RUN, tools=False, model=model)
                self.assertEqual(code, 200, raw)
            self.assertTrue(until(lambda: self.mb() == 2 * CLAUDE))
            self.assertEqual(self.reg.admission_view()["side_lane"]["in_use"], 0)

    def test_the_side_lane_is_closed_to_tools_to_the_main_session_and_to_other_one_shots(self):
        with cap(2):
            self.fill(2)
            self.assertEqual(self.ask(run=RUN, conv="t", model="claude-haiku-5-5")[0], 503)          # tools
            self.assertEqual(self.ask(conv="m", tools=False, model="claude-haiku-5-5")[0], 503)      # no run
            self.assertEqual(self.ask(run=RUN, conv="o", tools=False)[0], 503)                       # not a side query
            web = {"type": "web_search_20250305", "name": "web_search"}
            self.assertEqual(self.ask(run=RUN, conv="w", tools=[web], model="claude-haiku-5-5")[0], 503)

    def test_a_continuation_at_a_full_cap_and_low_memory_is_served(self):
        with cap(2):
            code, raw, _ = self.ask("hi", conv="p")
            self.fill(1)
            self.reg.memory = admission.MemoryFloor(1000, reader=lambda: 0)
            self.reg.memory.sample()
            msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": json.loads(raw)["content"]},
                    {"role": "user", "content": "again"}]
            code, raw, _ = self.request({"model": "cortados", "tools": [READ], "messages": msgs},
                                        **{"X-Claude-Code-Session-Id": "p",
                                           "User-Agent": "claude-cli/2.1.304 (external, cli)"})
            self.assertEqual(code, 200, raw)

    def test_one_shots_are_counted_and_released_on_success_failure_and_disconnect(self):
        seen = []
        real = self.reg._new

        def spy(*a, **kw):
            s = real(*a, **kw)
            seen.append(self.mb())
            return s
        with mock.patch.object(self.reg, "_new", spy):
            self.assertEqual(self.ask(tools=False)[0], 200)
        self.assertEqual(seen, [CLAUDE])
        self.assertTrue(until(lambda: self.mb() == 0))
        with mock.patch.object(self.reg, "_new", side_effect=BridgeError("no start")):
            self.assertEqual(self.ask(tools=False)[0], 502)
        self.assertEqual(self.mb(), 0)
        with mock.patch.object(server.Handler, "_office_turn_start", side_effect=RuntimeError("bug")):
            with self.assertRaises(OSError):                            # the handler dies: the connection drops
                self.ask(tools=False)
        self.assertTrue(until(lambda: self.mb() == 0), self.reg.admission_view())
        body = json.dumps({"model": "cortados", "stream": True, "messages": [{"role": "user", "content": "x"}]}).encode()
        s = socket.create_connection(("127.0.0.1", self.httpd.server_port))
        s.sendall(b"POST /v1/messages HTTP/1.1\r\nhost: x\r\nauthorization: Bearer " + tp.TOKEN.encode()
                  + b"\r\ncontent-type: application/json\r\ncontent-length: %d\r\n\r\n" % len(body) + body)
        s.close()
        time.sleep(0.2)
        self.assertTrue(until(lambda: self.mb() == 0), self.reg.admission_view())
        self.assertEqual(self.reg.admission_view()["opening"], 0)

    def test_search_is_counted_refused_at_the_cap_and_released_on_every_path(self):
        web = [{"type": "web_search_20250305", "name": "web_search"}]
        login = search_lane.Login("/x", "claude", "a")
        floors, mbs = [], []
        self.reg.floor_search = lambda *a: floors.append(a) and None

        def run(*a, **kw):
            mbs.append(self.mb())
            return search_lane.SearchResult("found", {})
        ask = lambda: self.ask("Perform a web search for the query: x", tools=web,  # noqa: E731
                               headers={"x-cortados-min-left-pct": "10"})
        with mock.patch.object(search_lane, "login", return_value=login), \
                mock.patch.object(search_lane, "run", side_effect=run) as m, \
                mock.patch("cortados_router.usage_ledger.record_async"):
            self.assertEqual(ask()[0], 200)
            self.assertEqual((mbs, self.mb()), ([admission.WEIGHTS_MB["search"]], 0))
            for exc in (search_lane.SearchFailed("timeout", "x"), RuntimeError("bug")):
                m.side_effect = exc
                self.assertEqual(ask()[0], 200)                         # the explicit unavailable reply
                self.assertEqual(self.mb(), 0)
            with cap(2):
                self.fill(2)
                m.reset_mock()
                floors.clear()
                code, _, h = ask()
                self.assertEqual((code, h["Retry-After"], m.call_count, floors),
                                 (503, str(admission.RETRY_AFTER_S), 0, []))

    def test_vendor_turns_are_counted_and_released_on_every_path(self):
        lane, provider = next(iter(vendor_lanes_config.PROVIDERS.items()))
        cfg = {k: {"auto": True, "pins": True, "timeout_s": 5} for k in vendor_lanes_config.PROVIDERS}
        self.reg.router = lambda body, client, **kw: {"provider": provider, "model": "v", "band": "R1", "route_id": "r",
                                                      "pinned": True}
        mbs = []

        def complete(*a, **kw):
            mbs.append((self.mb(), self.reg.admission_view()["resident"]))
            return {"content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1}}
        with mock.patch.object(vendor_lanes_config, "load", return_value=cfg), \
                mock.patch.object(vendor_lane, "adapter_for"), \
                mock.patch.object(vendor_lane, "complete", side_effect=complete) as m:
            for tools in (False, True):
                code, raw, _ = self.ask(conv=f"v{tools}", tools=tools)
                self.assertEqual(code, 200, raw)
                self.assertEqual((mbs.pop(), self.mb(), self.reg._opening),
                                 ((255, {"vendor": {"count": 1, "mb": 255}}), 0, 0))
            m.side_effect = RuntimeError("bug")
            for tools in (False, True):
                self.assertGreaterEqual(self.ask(conv=f"f{tools}", tools=tools)[0], 400)
                self.assertEqual((self.mb(), self.reg._opening), (0, 0))
            # a later turn of a held vendor conversation is a new process: counted, refused retryably, binding kept
            m.side_effect = complete
            msgs = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": [{"type": "text", "text": "hi"}]},
                    {"role": "user", "content": "more"}]
            held = [s.id for s in self.reg.sessions.values()]
            with cap(4):
                fills = [self.reg.reserve_transient() for _ in range(4)]
                h = {"X-Claude-Code-Session-Id": "vTrue", "User-Agent": "claude-cli/2.1.304 (external, cli)"}
                body = {"model": "cortados", "tools": [READ], "messages": msgs}
                code, raw, hd = self.request(body, **h)
                self.assertEqual((code, hd["Retry-After"]), (503, str(admission.RETRY_AFTER_S)), raw)
                self.assertEqual([s.id for s in self.reg.sessions.values()], held)
                for b in fills:
                    self.reg.release_transient(b)
                self.assertEqual(self.request(body, **h)[0], 200)
            self.assertEqual(self.mb(), 0)

    def test_the_rebuild_path_answers_a_full_cap_retryably_and_the_retry_works(self):
        with cap(1):
            code, raw, _ = self.ask("hi", conv="p")
            self.assertEqual(code, 200, raw)
            s, = self.reg.sessions.values()
            with s.lock:                               # _retire_locked requires ownership of the turn
                with self.reg._lock:
                    self.assertTrue(self.reg._retire_locked(s, time.time()))
                s.close()
            # close() waits for the CLI root, not its MCP helper. Admission correctly
            # charges that helper until it exits; establish empty capacity before filling it.
            self.assertTrue(until(lambda: self.mb() == 0), self.reg.admission_view())
            self.fill(1)
            msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": json.loads(raw)["content"]},
                    {"role": "user", "content": "back"}]
            h = {"X-Claude-Code-Session-Id": "p", "User-Agent": "claude-cli/2.1.304 (external, cli)"}
            body = {"model": "cortados", "tools": [READ], "messages": msgs}
            code, raw, hd = self.request(body, **h)
            self.assertEqual((code, hd["Retry-After"]), (503, str(admission.RETRY_AFTER_S)), raw)
            self.assertNotEqual(hd.get("x-should-retry"), "false")
            for x in list(self.reg.sessions.values()):
                self.reg.drop(x)
            self.assertTrue(until(lambda: self.mb() == 0), self.reg.admission_view())
            code, raw, _ = self.request(body, **h)
            self.assertEqual(code, 200, raw)

    def test_a_real_backend_is_counted_until_its_process_is_gone(self):
        self.fill(1)
        s, = self.reg.sessions.values()
        self.assertEqual(self.reg.admission_view()["resident"], {"claude": {"count": 1, "mb": CLAUDE}})
        self.reg.drop(s)
        self.assertEqual(self.mb(), 0)


class LiveTests(EndpointBase):
    def get(self, path):
        req = urllib.request.Request(self.url + path, headers={"authorization": "Bearer " + tp.TOKEN})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())

    def test_the_snapshot_shows_admission_and_only_numbers_and_fixed_words(self):
        with cap(2):
            self.assertIn("tool_use", self.ask("use tool", conv="w")[1])
            self.fill(1)
            self.assertEqual(self.ask(conv="no")[0], 503)
            a = self.get(live.VIEW_PATH if hasattr(live, "VIEW_PATH") else "/v1/cortados/live")["admission"]
        self.assertEqual(a["status"], "ok")
        self.assertEqual((a["cap"], a["conversations"], a["mb"], a["limit_mb"]), (2, 2, 2 * CLAUDE, 2 * CLAUDE))
        self.assertEqual(a["resident"], {"claude": {"count": 2, "mb": 2 * CLAUDE}})
        self.assertEqual((a["tool_waiting"], a["opening"], a["closing"]), (1, 0, 0))
        self.assertEqual(a["side_lane"], {"in_use": 0, "slots": admission.SIDE_LANE_SLOTS})
        self.assertEqual(a["refused"], {"capacity": 1, "memory": 0, "overlap": 0, "side_lane": 0})
        self.assertEqual(a["memory"]["state"], "off")

    def test_a_failing_source_is_an_error_section_and_a_bad_one_is_dropped(self):
        def boom():
            raise OSError("/secret/path")
        sec = live.admission_section(None, 1.0, [live._err("admission", OSError("/secret"))])
        self.assertEqual((sec["status"], sec["cap"]), ("error", None))
        self.assertNotIn("secret", json.dumps(sec))
        sec = live.admission_section({"cap": "x", "resident": {"/path": {"count": 1, "mb": 1}}, "refused": {"u": 1},
                                      "memory": {"state": "prompt text"}}, 1.0)
        self.assertNotIn("path", json.dumps(sec))
        self.assertNotIn("prompt", json.dumps(sec))

    def test_the_session_and_office_views_do_not_carry_it(self):
        snap = {"overview": {}, "admission": {"cap": 1}}
        self.assertNotIn("admission", live.session_view(snap, "x"))


class SweepLifetimeTests(RegistryBase):
    """wip-sweep-routing's exams of its own process gate (provider/backend_admission.py, 55ea1a3e), asked of the one
    admission owner that replaced it. Its FIFO wait is a retryable refusal here (docs/BACKEND-ADMISSION.md)."""

    def test_no_process_starts_until_one_closes_and_a_double_close_frees_one_slot(self):
        with cap(4):
            ss = [self.open() for _ in range(4)]
            with self.refused():
                self.open()
            self.assertEqual(len(self.made), 4)                         # refused before any process started
            self.reg.drop(ss[0])
            self.open()
            ss[0].close()
            with self.refused():
                self.open()
            self.assertEqual((len(self.made), self.view()["conversations"]), (5, 4))

    def test_a_failed_close_keeps_its_slot_until_the_process_is_gone(self):
        with cap(4):
            ss = [self.open() for _ in range(4)]
            with mock.patch.object(ss[0], "close", side_effect=ValueError("not confirmed")):
                with self.assertRaises(ValueError):
                    self.reg.drop(ss[0])
            with self.refused():
                self.open()
            ss[0].close()
            self.open()

    def test_an_account_alias_is_admitted_before_its_start_and_a_refusal_returns_the_opening(self):
        with cap(4):
            ss = [self.open("claude-cli#b") for _ in range(4)]
            self.assertEqual(self.view()["resident"], {"claude": {"count": 4, "mb": 4 * CLAUDE}})
            with self.refused() as cm:
                self.open("claude-cli#b")
            self.assertIsInstance(cm.exception, server.UnservedProvider)
            self.assertEqual(self.reg._opening, 0)
            self.reg.drop(ss[0])
            self.open("claude-cli#b")

    def test_a_tool_refresh_is_a_bounded_uncharged_overlap(self):
        # #121 on batch B's admission: the refreshed backend is a replacement, so a full cap does not stop it, but only
        # OVERLAP_MAX run over the cap; the next is retryable and leaves its conversation as it is.
        def refresh(old):
            t = wire.ClientTurn("", [dict(READ, name="Late")], [], {}, history=list(old.history))
            return self.reg.rebuild(old, t, superseded=True, refresh=True, transcript=[], scope=old.scope,
                                    wire_path="/v1/messages")
        with cap(4):
            ss = [self.open(conv=f"c{i}") for i in range(4)]
            for s in ss[:admission.OVERLAP_MAX]:
                s.dies = False                                          # its process outlives close()
                self.assertEqual(refresh(s).rebuild_budget.used, 0)
            with self.refused():
                refresh(ss[3])
            self.assertIs(self.reg.get(ss[3].id), ss[3])
            self.assertEqual((ss[3].closes, ss[3].rebuild_budget.pending, ss[3].lock.locked()), (0, 0, False))
            ss[0].proc.rc = 0
            self.assertEqual(refresh(ss[3]).tool_names, {"Late"})


if __name__ == "__main__":
    unittest.main()
