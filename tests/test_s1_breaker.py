"""#132: the S1 circuit breaker (cortados_router/s1_breaker.py) and its visibility in the log, the route row and the
views. Fakes only: no scorer, no network, no vendor CLI."""
import io
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import tempfile
import unittest
import urllib.error
from unittest import mock

from cortados_router import core, s1_breaker
from cortados_router.provider import live, tasks, usage
from tests import test_tasks as tt
from tests.test_s1_retry import GOOD, _Resp


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def http(code, body=b""):
    return urllib.error.HTTPError("http://s1/score", code, "x", {}, io.BytesIO(body))


class BreakerBase(unittest.TestCase):
    def setUp(self):
        self.clock, self.calls, self.effects = Clock(), 0, []
        self.breaker = s1_breaker.Breaker(clock=self.clock)

        def fake(req, timeout=None):
            self.calls += 1
            eff = self.effects.pop(0)
            if callable(eff):
                eff = eff()
            if isinstance(eff, BaseException):
                raise eff
            return _Resp(eff)
        for p in (mock.patch.object(core, "S1_BREAKER", self.breaker), mock.patch.object(core, "S1_RETRIES", 0),
                  mock.patch.object(core, "S1_TIMEOUT_S", 15.0), mock.patch.object(core.urllib.request, "urlopen", fake)):
            p.start()
            self.addCleanup(p.stop)

    def ask(self, *effects):
        self.effects = list(effects)
        return [core.decide_s1("do a thing") for _ in effects][-1]

    def trip(self):
        with self.assertLogs("cortados.s1", "WARNING"):
            self.ask(*[socket.timeout("timed out")] * s1_breaker.TIMEOUTS)

    def skipped(self):
        before = self.calls
        res = core.decide_s1("do a thing")
        self.assertEqual(self.calls, before)
        return res


class BreakerTests(BreakerBase):
    def test_thresholds_are_the_configured_values_already_in_use(self):
        self.assertEqual((s1_breaker.TIMEOUTS, s1_breaker.WINDOW_S), (usage.S1_DEGRADED_MIN_CALLS, 300))
        self.assertEqual(dict(usage.S1_ROUTE_WINDOWS)["5m"], s1_breaker.WINDOW_S)
        self.assertEqual(usage.S1_DEGRADED_WARN_PCT, s1_breaker.WARN_PCT)

    def test_repeated_timeouts_skip_s1_and_fall_back_at_once(self):
        self.trip()
        res = self.skipped()
        self.assertTrue(res["degraded"])
        self.assertIsNone(res["answers"])
        self.assertTrue(res["error"].startswith(s1_breaker.SKIPPED))
        self.assertTrue(core.decide("x")["error"].startswith(s1_breaker.SKIPPED))        # the route row's engine_error
        self.assertEqual(self.breaker.state()["state"], "open")

    def test_one_probe_after_the_scoring_timeout_and_a_score_closes_it(self):
        self.trip()
        self.clock.t += 14.9
        self.skipped()
        self.clock.t += 0.1
        seen = []

        def probe():                             # while the probe is in flight, another request is still skipped
            seen.append(self.skipped_inside())
            return GOOD
        with self.assertLogs("cortados.s1", "WARNING") as logs:
            self.assertFalse(self.ask(probe)["degraded"])
        self.assertTrue(seen[0].startswith(s1_breaker.SKIPPED))
        self.assertIn("closed", "\n".join(logs.output))
        self.assertEqual(self.breaker.state()["state"], "closed")
        self.assertFalse(self.ask(GOOD)["degraded"])

    def skipped_inside(self):
        before = self.calls
        res = core.decide_s1("another")
        self.assertEqual(self.calls, before)
        return res["error"]

    def test_a_failed_probe_keeps_it_open_for_another_period(self):
        for failure in (socket.timeout("timed out"), http(503), ConnectionRefusedError(61, "refused")):
            with self.subTest(failure=repr(failure)):
                self.breaker.reset()
                self.trip()
                self.clock.t += 15
                self.assertTrue(self.ask(failure)["degraded"])
                self.skipped()
                self.clock.t += 15
                self.assertFalse(self.ask(GOOD)["degraded"])

    def test_timeouts_outside_the_window_or_broken_by_a_score_do_not_open_it(self):
        n = s1_breaker.TIMEOUTS - 1
        self.ask(*[socket.timeout()] * n)
        self.ask(GOOD)
        self.ask(*[socket.timeout()] * n)
        self.clock.t += s1_breaker.WINDOW_S + 1
        self.ask(*[socket.timeout()] * n)
        self.assertEqual(self.breaker.state()["state"], "closed")
        self.assertFalse(self.ask(GOOD)["degraded"])

    def test_a_timeout_of_a_request_sent_before_the_last_score_is_not_counted(self):
        for _ in range(s1_breaker.TIMEOUTS):
            self.breaker.timed_out(self.clock.t - 1, 15)
        self.breaker.answered()
        for _ in range(s1_breaker.TIMEOUTS):
            self.breaker.timed_out(self.clock.t - 1, 15)
        self.assertEqual(self.breaker.state()["state"], "closed")

    def test_only_spent_deadlines_count(self):
        # S1's own words for a spent deadline: 504, and 503 {"dropped": true} (s1/serve.py). Shed at once (503 backlog
        # full), refused, and any other status cost no wait.
        for make, opens in ((lambda: http(504), True), (lambda: http(503, b'{"busy": true, "dropped": true}'), True),
                            (lambda: urllib.error.URLError(socket.timeout("t")), True), (lambda: TimeoutError(), True),
                            (lambda: http(503, b'{"busy": true}'), False), (lambda: http(503, b"not json"), False),
                            (lambda: http(503, b'"dropped"'), False), (lambda: http(500), False),
                            (lambda: ConnectionRefusedError(61, "refused"), False)):
            with self.subTest(failure=repr(make())):
                self.breaker.reset()
                self.ask(*[make() for _ in range(s1_breaker.TIMEOUTS)])
                self.assertEqual(self.breaker.state()["state"], "open" if opens else "closed")

    def test_a_half_read_reply_that_times_out_counts(self):
        class Slow(_Resp):
            def read(self):
                raise socket.timeout("timed out")
        with mock.patch.object(core.urllib.request, "urlopen", lambda *a, **k: Slow({})):
            for _ in range(s1_breaker.TIMEOUTS):
                core.decide_s1("x")
        self.assertEqual(self.breaker.state()["state"], "open")

    def test_the_real_clock_is_monotonic(self):
        import time
        self.assertIs(s1_breaker.Breaker()._clock, time.monotonic)

    def test_open_and_threshold_crossings_are_logged_once_without_request_text(self):
        with self.assertLogs("cortados.s1", "WARNING") as logs:
            self.ask(*[socket.timeout("timed out")] * s1_breaker.TIMEOUTS)
            for _ in range(5):
                core.decide_s1("SECRET request")
        text = "\n".join(logs.output)
        self.assertEqual(text.count("S1 breaker open"), 1)
        self.assertEqual(text.count("calls degraded"), 1)
        self.assertNotIn("SECRET", text)

    def test_degraded_share_warns_on_crossing_only_and_rearms(self):
        with self.assertNoLogsCompat():
            self.ask(http(500), http(500))                    # below the minimum calls
        with self.assertLogs("cortados.s1", "WARNING") as logs:
            self.ask(http(500), http(500), http(500))
        self.assertEqual(len(logs.output), 1)
        self.clock.t += s1_breaker.WINDOW_S + 1
        self.ask(GOOD)                                        # below: rearmed
        with self.assertLogs("cortados.s1", "WARNING") as logs:
            self.ask(http(500), http(500))
        self.assertEqual(len(logs.output), 1)

    def assertNoLogsCompat(self):                             # assertNoLogs is 3.10+; the fleet runs 3.9
        case = self

        class Ctx:
            def __enter__(self):
                self.p = mock.patch.object(s1_breaker.logger, "warning")
                self.m = self.p.start()

            def __exit__(self, *exc):
                self.p.stop()
                if exc[0] is None:
                    case.assertFalse(self.m.called)
        return Ctx()


class ViewTests(unittest.TestCase):
    def test_skipped_calls_and_the_breaker_state_reach_every_view(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch.object(core, "STATE", d):
            core._db().close()
        now = 1_800_000_000.0
        c = sqlite3.connect(d / "router.db")
        c.executemany("INSERT INTO routes (turn_id, ts, degraded, engine_ms, engine, engine_error) VALUES (?,?,?,?,'s1',?)",
                      [("t", now - 60, 1, 15000, "timeout: timed out"), ("s1", now - 50, 1, 0, s1_breaker.SKIPPED + ": x"),
                       ("s2", now - 900, 1, 0, s1_breaker.SKIPPED + ": x")])
        c.commit()
        c.close()
        b = s1_breaker.Breaker(clock=Clock())
        for _ in range(s1_breaker.TIMEOUTS):
            b.timed_out(1000.0, 15)
        with mock.patch.object(core, "S1_BREAKER", b):
            s = usage._s1_routes(d / "router.db", now)
        self.assertEqual([w["skipped"] for w in s["windows"]], [1, 2])
        self.assertEqual(s["breaker"], "open")
        pub = usage._publish({"generated_at": now, "s1_routes": s}, [])["s1_routes"]
        self.assertEqual((pub["breaker"], pub["windows"][0]["skipped"]), ("open", 1))
        r = live.s1_routing({"s1_routes": s})
        self.assertEqual((r["breaker"], r["status"], r["windows"][0]["skipped"]), ("open", "warn", 1))
        self.assertIn("S1 breaker open", r["warning"])
        r = live.s1_routing({"s1_routes": {**s, "breaker": "anything", "windows": []}})
        self.assertEqual((r["breaker"], r["status"]), (None, "ok"))
        self.assertIsNone(live.s1_routing({})["breaker"])

    def test_dashboard_shows_the_breaker(self):
        html = (Path(usage.__file__).parent / "dashboard.html").read_text()
        self.assertIn("w.skipped", html)
        self.assertIn("r.breaker", html)

    def test_task_row_says_why_it_was_degraded(self):
        d = tt.home()
        self.addCleanup(shutil.rmtree, d, True)
        tt.insert(d, turn_id="skip", ts=tt.NOW, degraded=1, engine_ms=0, turn_ms=5, engine_error=s1_breaker.SKIPPED + ": x")
        tt.insert(d, turn_id="plain", ts=tt.NOW - 1, degraded=1, engine_ms=9, turn_ms=5, engine_error="SECRET")
        v = {t["task_id"]: t for t in tasks.collect(d, now=tt.NOW)["tasks"]}
        self.assertIn("S1 skipped (breaker open)", v["skip"]["s1_reason"])
        self.assertNotIn("breaker", v["plain"]["s1_reason"])
        self.assertNotIn("SECRET", json.dumps(v))


if __name__ == "__main__":
    unittest.main()
