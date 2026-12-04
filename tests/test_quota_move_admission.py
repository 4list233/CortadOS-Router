"""A quota move (docs/MANUAL-RESETS.md) starts its replacement under the run's scope (docs/RUN-ENDED.md) and under
backend admission (docs/BACKEND-ADMISSION.md), as a rebuild that replaces a live conversation does. Fakes only: no
process is started or signalled."""
import threading
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

from cortados_router.provider import admission, anthropic_wire as wire, quota_move, run_procs, server
from cortados_router.provider.bridge import BridgeError

RUN = "t20261203000000-aaaaaaaa"
LIMIT = BridgeError("the Codex turn failed: limit (usageLimitExceeded)")


class Proc:
    pid = 99999999      # above every pid macOS and Linux hand out: never a real process, and never 0 (whose tree is all)

    def __init__(self):
        self.rc = None

    def poll(self):
        return self.rc


class Session(SimpleNamespace):
    def close(self):
        self.closes += 1
        if self.dies:
            self.proc.rc = 0


class QuotaMoveAdmissionTests(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(quota_move, "mark", return_value=True),
                  mock.patch.object(run_procs, "stop_trees", return_value=0),
                  mock.patch.object(run_procs, "observe")):
            p.start()
            self.addCleanup(p.stop)
        self.made, self.during, self.dies = [], lambda: None, True

        def factory(reg, **kw):
            s = Session(id=uuid.uuid4().hex, lock=threading.Lock(), last_used=time.time(), history=[], proc=Proc(),
                        dies=self.dies, closes=0, tool_names=set(), send_user=lambda content, timeout: None)

            def run_turn(timeout):
                self.during()
                return [{"type": "text", "text": "continued"}], "end_turn", {}
            s.run_turn = run_turn
            run_procs.track(s.proc, "claude")
            self.made.append(s)
            return s
        self.reg = server.Registry(gateway_url="", token="t", session_factories={"claude-cli": factory})
        self.reg.ended_runs = lambda: set()
        self.turn = wire.parse_request({"messages": [{"role": "user", "content": "x"}]})
        self.chosen = 0

    def tearDown(self):
        for s in self.made:                             # ends the registry's watcher thread
            s.proc.rc = 0

    def open(self, run=None, **kw):
        with run_procs.scope(self.reg, run):
            return self.reg.new(self.turn, route={"provider": "claude-cli", "model": "old",
                                                  "route": {"chosen": {"lane": "claude"}}}, **{"keep": True, **kw})

    def choose(self):
        self.chosen += 1
        return {"provider": "claude-cli", "model": "new", "route": {"chosen": {"lane": "claude#b"}}}

    def move(self, old, one_shot=False, until=None):
        """As the server does it: on a worker thread, which has no run scope of its own."""
        out = []

        def work():
            try:
                out.append(quota_move.move(self.reg, old, self.turn, {"messages": [{"role": "user", "content": "x"}]},
                                           server.ANTHROPIC, LIMIT, choose=self.choose, timeout=20, one_shot=one_shot,
                                           until=until))
            except BaseException as exc:
                out.append(exc)
        t = threading.Thread(target=work)
        t.start()
        t.join(20)
        if isinstance(out[0], BaseException):
            raise out[0]
        out[0][0].lock.release()
        return out[0][0]

    def test_the_replacement_belongs_to_the_run_from_its_start(self):
        old = self.open(run=RUN)
        seen = []
        self.during = lambda: seen.append([e.proc for e in self.reg._run_procs.get(RUN, [])])
        new = self.move(old)
        self.assertTrue(any(p is new.proc for p in seen[0]))
        self.assertEqual(new.run_id, RUN)

    def test_a_run_that_ends_during_the_move_keeps_nothing(self):
        old = self.open(run=RUN)
        self.during = lambda: self.reg.release_run(RUN)
        with self.assertRaises(quota_move.QuotaUnavailable):
            self.move(old)
        self.assertEqual((self.reg.sessions, self.reg._opening), ({}, 0))
        self.assertEqual(self.made[1].closes, 1)

    def test_an_ended_run_is_neither_routed_nor_started(self):
        old = self.open(run=RUN)
        self.reg.release_run(RUN)
        with self.assertRaises(quota_move.QuotaUnavailable):
            self.move(old)
        self.assertEqual((self.chosen, len(self.made), self.reg._opening), (0, 1, 0))

    def test_old_and_new_are_both_counted_while_the_move_runs(self):
        old = self.open()
        seen = []
        self.during = lambda: seen.append(self.reg.admission_view())
        self.move(old)
        self.assertEqual((seen[0]["conversations"], seen[0]["opening"]), (2, 1))
        after = self.reg.admission_view()
        self.assertEqual((after["conversations"], after["opening"], after["overlaps"]), (1, 0, 0))

    def test_a_move_at_a_full_cap_is_a_bounded_overlap(self):
        with mock.patch.object(server, "MAX_SESSIONS", 4):
            olds = [self.open() for _ in range(4)]
            self.dies = False
            for s in olds:
                s.dies = False                          # every replaced backend outlives its close
            for s in olds[:admission.OVERLAP_MAX]:
                self.move(s)
            self.assertEqual(self.reg.admission_view()["overlaps"], admission.OVERLAP_MAX)
            made = len(self.made)
            with self.assertRaises(quota_move.QuotaUnavailable):
                self.move(olds[2])
            self.assertIs(self.reg.get(olds[2].id), olds[2])            # kept, and nothing was started
            self.assertEqual((len(self.made), self.reg._opening, olds[2].closes), (made, 0, 0))
            self.assertEqual(self.reg.admission_view()["refused"]["overlap"], 1)
            olds[0].proc.rc = olds[1].proc.rc = 0
            self.move(olds[2])

    def test_a_failed_replacement_gives_its_reservation_back(self):
        old = self.open()

        def boom():
            raise BridgeError("no")
        self.during = boom
        with self.assertRaises(quota_move.QuotaUnavailable):
            self.move(old)
        self.assertIs(self.reg.get(old.id), old)
        view = self.reg.admission_view()
        self.assertEqual((view["conversations"], view["opening"], view["overlaps"]), (1, 0, 0))

    def test_a_one_shot_replacement_is_a_transient(self):
        b = self.reg.reserve_transient()
        old = self.open(keep=False, backend=b)
        seen = []
        self.during = lambda: seen.append(self.reg.admission_view())
        self.move(old, one_shot=True)
        self.assertEqual((seen[0]["conversations"], seen[0]["resident"]["claude"]["count"]), (0, 2))
        self.reg.release_transient(b)
        self.assertEqual(self.reg.admission_view()["resident"], {})

    def test_a_side_query_moves_inside_the_side_lane(self):
        b = self.reg.reserve_transient(side=True)
        old = self.open(keep=False, backend=b)
        seen = []
        self.during = lambda: seen.append(self.reg.admission_view())
        self.move(old, one_shot=True)
        self.assertEqual((seen[0]["side_lane"]["in_use"], seen[0]["mb"]), (2, 0))

    # --- the deadline's watchdog and the answer: exactly one of them wins (#191)
    def test_an_answer_taken_as_the_deadline_passes_is_not_stopped(self):
        class Late(threading.Event):
            """The deadline passes at the very instant the answer calls the watchdog off."""
            raced = False

            def wait(self, timeout=None):
                super().wait(10)
                first, self.raced = not self.raced, True
                return not first
        fake = SimpleNamespace(Thread=threading.Thread, Lock=threading.Lock, Event=Late)
        with mock.patch.object(quota_move, "threading", fake):
            self.move(self.open(keep=False, backend=self.reg.reserve_transient()), one_shot=True,
                      until=time.monotonic() + 15)
            for t in [t for t in threading.enumerate() if t.name == "cortados-move-deadline"]:
                t.join(5)
        run_procs.stop_trees.assert_not_called()

    def test_an_answer_after_the_stop_began_is_a_timeout(self):
        stopped = threading.Event()
        run_procs.stop_trees.side_effect = lambda trees: stopped.set()
        self.during = lambda: stopped.wait(10)
        with self.assertRaises(quota_move.QuotaUnavailable):
            self.move(self.open(keep=False, backend=self.reg.reserve_transient()), one_shot=True,
                      until=time.monotonic() + 0.5)
        self.assertEqual(self.made[1].closes, 1)

    def test_a_conversations_move_keeps_its_longer_limit(self):
        old, given, new = self.open(), [], self.reg._new

        def watched(*a, **kw):
            s = new(*a, **kw)
            run = s.run_turn
            s.run_turn = lambda timeout: given.append(timeout) or run(timeout)
            return s
        with mock.patch.object(self.reg, "_new", watched), \
                mock.patch.object(server, "client_wait_s", lambda tokens: 0.1, create=True):
            self.move(old)
        self.assertGreater(given[0], 15)


if __name__ == "__main__":
    unittest.main()
