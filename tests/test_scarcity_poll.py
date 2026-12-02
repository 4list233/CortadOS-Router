"""#170 scheduled readings; no vendor probes, real state, or timer threads."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cortados_router import scarcity as sc


class PollTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for key, value in (("STATE", root), ("CACHE", root / "scarcity.json"),
                           ("HISTORY", root / "history.jsonl"), ("PROBE_DIR", root / "probes")):
            p = patch.object(sc, key, value)
            p.start()
            self.addCleanup(p.stop)
        # Deterministic regardless of how the suite was invoked (the acceptance command sets this "off" for safety):
        # a test that wants "off" overrides it in its own `with patch.dict(...)` block.
        p = patch.dict("os.environ", {"CORTADOS_SCARCITY_REFRESH": "on"})
        p.start()
        self.addCleanup(p.stop)
        self.cache = {"fetched_at": 0, "learned_at": time.time(), "lanes": {}}
        self.save()

    def save(self):
        sc.CACHE.write_text(json.dumps(self.cache))

    def scheduler(self, now, lanes):
        from cortados_router.scarcity_poll import Scheduler
        calls = []
        def sample(**kw):
            calls.append(kw)
            for lane in kw["only"]:
                self.cache["lanes"][lane] = {"tried_at": now[0]}
            self.save()
            return self.cache
        return Scheduler(sample=sample, clock=lambda: now[0], lanes=lanes), calls

    def test_poll_interval_never_below_min_interval(self):
        for lane, floor in sc.MIN_INTERVAL.items():
            self.assertGreaterEqual(sc.POLL_INTERVAL[lane], floor)
        path = Path(self.tmp.name) / "budgets.json"
        path.write_text(json.dumps({"lanes": {"codex": {"poll_interval_s": 1800}}}))
        self.assertEqual(sc.load_poll_intervals(path)["codex"], 1800)
        path.write_text(json.dumps({"lanes": {"codex": {"poll_interval_s": 899}}}))
        with self.assertRaises(ValueError):
            sc.load_poll_intervals(path)

    def test_tick_samples_only_due_lanes_serially(self):
        now = [10000.]
        self.cache["lanes"] = {"claude": {"tried_at": 8000}, "codex": {"tried_at": 9900}}
        self.save()
        scheduler, calls = self.scheduler(now, ["claude", "codex"])
        scheduler.tick()
        self.assertEqual(calls, [{"only": ["claude"], "serial": True}])
        now[0] += 60
        scheduler.tick()
        self.assertEqual(len(calls), 1)

    def test_a_multi_lane_backlog_is_one_sample_call_per_lane(self):
        # After a sleep, several lanes can be due at once: one tick() still clears the whole backlog, but as
        # separate sample() calls (one per lane), not one call naming the whole backlog (#170 round 2, risk 5).
        now = [10000.]
        self.cache["lanes"] = {"claude": {"tried_at": 1.0}, "codex": {"tried_at": 1.0}}
        self.save()
        scheduler, calls = self.scheduler(now, ["claude", "codex"])
        scheduler.tick()
        self.assertEqual(calls, [{"only": ["claude"], "serial": True}, {"only": ["codex"], "serial": True}])

    def test_offsets_stagger_the_first_round(self):
        now = [10000.]
        lanes = ["claude", "codex", "claude#b", "cursor", "antigravity"]
        scheduler, calls = self.scheduler(now, lanes)
        # Check each first activation independently, before the next recurrence.
        for lane, offset in zip(lanes, [0, 300, 600, 900, 1500]):
            now[0] = 10000 + offset
            scheduler.tick()
            self.assertIn(lane, calls[-1]["only"])
        first = {}
        for call in calls:
            for lane in call["only"]:
                first.setdefault(lane, True)
        self.assertEqual(set(first), set(lanes))
        self.assertEqual(calls[0]["only"], ["claude"])
        self.assertEqual(calls[1]["only"], ["codex"])

    def test_refresh_off_disables_the_scheduler(self):
        from cortados_router import scarcity_poll as poll
        with patch.dict("os.environ", {"CORTADOS_SCARCITY_REFRESH": "off"}), patch.object(poll.threading, "Thread") as thread:
            poll.start_default()
            self.assertFalse(poll.running())
            thread.assert_not_called()

    def test_lazy_trigger_skipped_while_scheduler_runs(self):
        from cortados_router import scarcity_poll as poll
        sc._refreshing.clear()
        with patch.dict("os.environ", {"CORTADOS_SCARCITY_REFRESH": "on", "CORTADOS_LOCAL_RESOURCES_CONFIG": ""}), patch.object(poll, "running", return_value=True), patch.object(sc.threading, "Thread") as thread:
            sc.current(max_age_s=0)
            thread.assert_not_called()
        with patch.dict("os.environ", {"CORTADOS_SCARCITY_REFRESH": "on", "CORTADOS_LOCAL_RESOURCES_CONFIG": ""}), patch.object(poll, "running", return_value=False), patch.object(sc.threading, "Thread") as thread:
            sc.current(max_age_s=0)
            thread.assert_called_once()
        sc._refreshing.clear()

    def test_force_bypasses_poll_but_not_min_interval(self):
        probe = Mock(return_value={"windows": []})
        self.cache["lanes"] = {"codex": {"tried_at": time.time() - 1000}}
        self.save()
        with patch.object(sc, "SAMPLERS", {"codex": probe}), patch.object(sc, "_plans", return_value={}), patch.object(sc._reaper, "sweep_stale", return_value={}):
            sc.sample(only=["codex"], serial=True)
            probe.assert_not_called()
            sc.sample(force=True, only=["codex"], serial=True)
            probe.assert_called_once()
            sc.sample(force=True, only=["codex"], serial=True)
            probe.assert_called_once()

    def test_serial_run_bounds_a_hung_probe(self):
        release = threading.Event()
        started = time.monotonic()
        with patch.object(sc, "SAMPLERS", {"codex": lambda: release.wait(2)}), patch.object(sc, "PROBE_TIMEOUT_S", {"codex": .02}), patch.object(sc, "_plans", return_value={}), patch.object(sc._reaper, "sweep_stale", return_value={}):
            result = sc.sample(only=["codex"], serial=True)
            self.assertLess(time.monotonic() - started, .5)
            self.assertIn("error", result["lanes"]["codex"])
            release.set()

    def test_a_failed_probe_never_improves_a_credit(self):
        self.test_failed_probe_holds_the_last_good_reading()

    def test_failed_probe_holds_the_last_good_reading(self):
        # #170 round 2 revision: held runs until the BINDING WINDOW's own reset_epoch, not a fixed 3xPOLL_INTERVAL
        # age — so a reading can be old (age far past held_max_age_s, "stale" for display) and still held, as long
        # as its window has not reset. Only passing the reset_epoch clears it.
        now = time.time()
        window = {"window": "week", "pool": "all", "used_pct": 97, "scarcity": .8,
                  "expiring_pct": 15, "reset_epoch": now + 3600}
        lane = {"fetched_at": now - 1200, "tried_at": now - 10, "error": "RuntimeError",
                "scarcity": .8, "refusing": False, "windows": [window],
                "pools": {"fable": {"scarcity": .8, "expiring_pct": 15}}}
        self.cache["lanes"] = {"claude": lane}
        self.save()
        # hold=False (the default, s1/outcome/quota.py's strict door): never holds, regardless of reset_epoch.
        strict = sc.lane_scarcity(refresh=False)["claude"]
        self.assertFalse(strict["held"])
        self.assertIsNone(strict["scarcity"])
        row = sc.lane_scarcity(refresh=False, hold=True)["claude"]
        self.assertTrue(row["held"])
        self.assertFalse(row["stale"])             # age 1200s is well under held_max_age_s(claude)
        self.assertAlmostEqual(row["age_s"], 1200, delta=2)
        self.assertEqual(row["scarcity"], .8)
        self.assertFalse(row["refusing"])
        self.assertEqual(row["expiring_pct"], 0)
        self.assertEqual(row["pools"]["fable"]["expiring_pct"], 0)
        from cortados_router import core
        health = core._health_row(row["scarcity"], row["tightest"], row["expiring_pct"], row["refusing"])
        self.assertTrue(health["ok"])
        self.assertEqual(health["scarcity"], .8)
        # Aging the reading past held_max_age_s does not expire the hold on its own: the window has not reset.
        lane["fetched_at"] = now - 14400
        self.save()
        row = sc.lane_scarcity(refresh=False, hold=True)["claude"]
        self.assertTrue(row["held"])
        self.assertTrue(row["stale"])
        self.assertEqual(row["scarcity"], .8)
        # Only the window's own reset_epoch passing clears the hold.
        window["reset_epoch"] = now - 1
        self.save()
        row = sc.lane_scarcity(refresh=False, hold=True)["claude"]
        self.assertFalse(row["held"])
        self.assertIsNone(row["scarcity"])
        lane["fetched_at"] = now - 1200
        window["reset_epoch"] = now + 3600
        lane.update(refusing=True, scarcity=1.)
        window["used_pct"] = 99
        self.save()
        self.assertTrue(sc.lane_scarcity(refresh=False, hold=True)["claude"]["refusing"])
        window["reset_epoch"] = now - 1
        self.save()
        self.assertFalse(sc.lane_scarcity(refresh=False, hold=True)["claude"]["refusing"])

    def test_health_pipeline_sees_the_held_scarcity(self):
        # Through core.lane_health/candidate_health (not a _health_row passthrough): the one-line core.py change
        # (lane_scarcity(..., hold=True)) must reach the real ranking pipeline.
        now = time.time()
        window = {"window": "week", "pool": "all", "used_pct": 97, "scarcity": .8, "expiring_pct": 15, "reset_epoch": now + 3600}
        lane = {"fetched_at": now - 1200, "tried_at": now - 10, "error": "RuntimeError", "scarcity": .8,
                "refusing": False, "windows": [window], "pools": {}}
        self.cache["lanes"] = {"claude": lane}
        self.save()
        from cortados_router import core
        # core.py loads scarcity.py as its own module instance (no package): point it at the one this test patched.
        with patch.object(core, "_scarcity_module", return_value=sc):
            health = core.lane_health(refresh=False)["claude"]
            self.assertTrue(health["ok"])
            self.assertEqual(health["scarcity"], .8)
            c = {"provider": "claude-cli", "lane": "claude", "model": "claude-sonnet-5"}
            cand = core.candidate_health(c, core.lane_health(refresh=False))
            self.assertTrue(cand["ok"])
            self.assertEqual(cand["scarcity"], .8)

    def test_serial_run_releases_both_locks_between_lanes(self):
        # #170 round 2, risk 5: a multi-lane backlog must not hold _lock for the whole run — only while deciding
        # what is due, and per lane while that lane probes. `_lock` is a C-implemented lock (no monkeypatchable
        # methods): swap the module global for a tracking lookalike instead.
        calls = []

        class TrackingLock:
            def __init__(self):
                self._real = threading.Lock()

            def acquire(self, *a, **k):
                calls.append("acquire")
                return self._real.acquire(*a, **k)

            def release(self, *a, **k):
                calls.append("release")
                return self._real.release(*a, **k)

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *exc):
                self.release()

        def probe_for(name):
            return lambda: {"windows": []}
        with patch.object(sc, "_lock", TrackingLock()), \
             patch.object(sc, "SAMPLERS", {"a": probe_for("a"), "b": probe_for("b")}), \
             patch.object(sc, "_plans", return_value={}), patch.object(sc._reaper, "sweep_stale", return_value={}):
            sc.sample(only=["a", "b"], serial=True)
        acquires = [i for i, c in enumerate(calls) if c == "acquire"]
        self.assertGreaterEqual(len(acquires), 2, calls)   # due-computation, then at least one per lane
        # Between the first and second acquire, the lock was actually dropped (a release precedes the next acquire):
        # the whole backlog is never covered by one continuous hold.
        self.assertEqual(calls[acquires[1] - 1], "release", calls)

    def test_tick_never_calls_sample_with_refresh_off(self):
        # sample() itself does not check the switch: the scheduler is the one caller that must never open a vendor
        # CLI while CORTADOS_SCARCITY_REFRESH=off (#170 round 2).
        now = [time.time()]
        self.cache["lanes"] = {"claude": {"tried_at": now[0] - 100000}}
        self.save()
        scheduler, calls = self.scheduler(now, ["claude"])
        with patch.dict("os.environ", {"CORTADOS_SCARCITY_REFRESH": "off"}):
            scheduler.tick()
        self.assertEqual(calls, [])

    def test_top_level_stamp_keeps_other_processes_from_resampling(self):
        now = [time.time()]
        scheduler, _ = self.scheduler(now, ["claude"])
        scheduler.tick()
        with patch.dict("os.environ", {"CORTADOS_SCARCITY_REFRESH": "on", "CORTADOS_LOCAL_RESOURCES_CONFIG": ""}), patch("cortados_router.scarcity_poll.running", return_value=False), patch.object(sc.threading, "Thread") as thread:
            sc.current()
            thread.assert_not_called()
        self.assertEqual(json.loads(sc.CACHE.read_text())["fetched_at"], now[0])
