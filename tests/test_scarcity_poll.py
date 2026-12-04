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
        # past the floor, short of the cadence
        self.cache["lanes"] = {"codex": {"tried_at": time.time() - (sc.MIN_INTERVAL["codex"] + sc.poll_interval_s("codex")) / 2}}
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
        # #170 round 3: a cached pool is re-rolled under hold from the windows it draws on (finish derives pools from
        # the windows), so the fixture carries the Fable window its pool came from.
        fable = {"window": "week", "pool": "fable", "used_pct": 50, "scarcity": .4,
                 "expiring_pct": 15, "reset_epoch": now + 3600}
        lane = {"fetched_at": now - 1200, "tried_at": now - 10, "error": "RuntimeError",
                "scarcity": .8, "refusing": False, "windows": [window, fable],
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


class HoldPoolClockTests(unittest.TestCase):
    def test_hold_pool_cases_pass_when_the_suite_reaches_them_an_hour_after_import(self):
        # A full suite can run for more than FUTURE's hour before these cases, whose fixtures date from import.
        for age in (0, 3601, 7 * 86400):
            with self.subTest(age=age), patch.object(sc.time, "time", return_value=NOW + age):
                result = unittest.TestResult()
                unittest.defaultTestLoader.loadTestsFromTestCase(HoldPoolTests).run(result)
                self.assertGreater(result.testsRun, 0)
                self.assertEqual([str(case) for case, _ in result.failures + result.errors], [])


NOW = time.time()
PAST, FUTURE = NOW - 1, NOW + 3600


def window(pool, scarcity, used, reset, name="week", expiring=15):
    return {"window": name, "pool": pool, "used_pct": used, "scarcity": scarcity, "expiring_pct": expiring,
            "reset_epoch": reset}


class HoldPoolTests(unittest.TestCase):
    """#170 round 3 (review t20261202103830-7e298131, defect 2): under hold every pool is evaluated against ITS OWN
    binding window's reset and its own spent windows' resets, independently of the lane's general hold. Fakes only: a
    throwaway cache, no vendor probe, no thread."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for key, value in (("STATE", root), ("CACHE", root / "scarcity.json"),
                           ("HISTORY", root / "history.jsonl"), ("PROBE_DIR", root / "probes")):
            p = patch.object(sc, key, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.dict("os.environ", {"CORTADOS_SCARCITY_REFRESH": "off", "CORTADOS_LOCAL_RESOURCES_CONFIG": ""})
        p.start()
        self.addCleanup(p.stop)
        # PAST and FUTURE date from this module's import; a full suite can reach these cases more than an hour later.
        p = patch.object(sc.time, "time", return_value=NOW)
        p.start()
        self.addCleanup(p.stop)

    def publish(self, lane, windows, **extra):
        """A failed try (tried_at > fetched_at) over the last good reading `finish` would have written for `windows`."""
        rec = sc.finish(lane, {"windows": windows})
        rec.update(fetched_at=NOW - 1200, tried_at=NOW - 10, error="RuntimeError", **extra)
        sc.CACHE.write_text(json.dumps({"fetched_at": 0, "learned_at": NOW, "lanes": {lane: rec}}))
        return rec

    def row(self, lane, hold=True):
        return sc.lane_scarcity(refresh=False, hold=hold)[lane]

    def test_reset_group_has_independent_unknown_candidate_health(self):
        from cortados_router import core
        unknown = dict(scarcity=None, spent=False, expiring_pct=0, tightest={}, held=False)
        for reset_pool, live_pool in (("claude-gpt", "gemini"), ("gemini", "claude-gpt")):
            with self.subTest(reset_pool=reset_pool):
                self.publish("antigravity", [window(live_pool, 1, 100, FUTURE),
                                             window(reset_pool, 1, 100, PAST)])
                row = self.row("antigravity")
                self.assertEqual(row["pools"][reset_pool], unknown)
                self.assertTrue(core._health_row(None, {}, 0, False)["ok"])
                with patch.object(core, "_scarcity_module", return_value=sc):
                    health = core.lane_health(refresh=False)
                    candidate = core.candidate_health(
                        dict(lane="antigravity", model="unused", pool=reset_pool), health)
                    self.assertTrue(candidate["ok"], candidate)
                    self.assertIsNone(candidate["scarcity"])
                    self.assertFalse(core.candidate_health(
                        dict(lane="antigravity", model="unused", pool=live_pool), health)["ok"])
        # The general window really is shared: its refusal must still reach Fable.
        self.publish("claude", [window("all", 1, 100, FUTURE), window("fable", 1, 100, PAST)])
        with patch.object(core, "_scarcity_module", return_value=sc):
            self.assertFalse(core.candidate_health(
                dict(lane="claude", model="claude-fable-5-1"), core.lane_health(refresh=False))["ok"])

    def test_fresh_and_held_figures_match_for_every_lane_shape(self):
        shapes = [
            ("claude", [("all", .6, 60), ("fable", 1, 100)]),
            ("codex", [("all", .7, 70), ("all", 1, 100)]),
            ("cursor", [("info", 1, 100)]),
            ("cursor", [("info", 1, 100), ("cursor-models", .4, 40), ("other-models", .9, 90)]),
            ("cursor", [("info", 1, 100), ("cursor-models", 1, 100), ("other-models", .4, 40)]),
            ("antigravity", [("gemini", .4, 40), ("claude-gpt", 1, 100)]),
            ("anthropic-api", [("all", 1, 100)]),
        ]
        with patch.object(sc.time, "time", return_value=NOW):
            for lane, shape in shapes:
                wins = [window(p, s, u, FUTURE + i, name="window-%d" % i)
                        for i, (p, s, u) in enumerate(shape)]
                with self.subTest(lane=lane, shape=shape):
                    fresh = self.publish(lane, wins)
                    held = self.row(lane)
                    self.assertEqual((held["scarcity"], held["refusing"]),
                                     (fresh["scarcity"], fresh["refusing"]))
                    self.assertEqual(held["expiring_pct"], 0)
                    self.assertEqual({p: (r["scarcity"], r["spent"]) for p, r in held["pools"].items()},
                                     {p: (r["scarcity"], r["spent"]) for p, r in fresh["pools"].items()})
                    self.assertTrue(all(r["expiring_pct"] == 0 for r in held["pools"].values()))
                    self.assertIsNone(self.row(lane, hold=False)["scarcity"])
                    for i in range(len(wins)):
                        reset = [dict(w, reset_epoch=PAST) if j == i else dict(w)
                                 for j, w in enumerate(wins)]
                        self.publish(lane, reset)
                        row = self.row(lane)
                        for figure in [row] + list(row["pools"].values()):
                            tight = figure.get("tightest") or {}
                            self.assertNotEqual(tight.get("window"), wins[i]["window"])
                    self.publish(lane, [dict(w, reset_epoch=PAST) for w in wins])
                    row = self.row(lane)
                    self.assertIsNone(row["scarcity"])
                    self.assertFalse(row["refusing"])
                    for pool in row["pools"].values():
                        self.assertEqual(pool, dict(scarcity=None, spent=False, expiring_pct=0,
                                                    tightest={}, held=False))

    def test_a_reset_fable_pool_is_not_published_spent_while_the_general_hold_runs(self):
        # Repro 2a: general week live (binding, .8); Fable's own week spent (99 %) but ALREADY RESET. The cached pool
        # says scarcity 1.0 / spent — under the general hold it must be re-rolled from the windows that have not reset.
        cached = self.publish("claude", [window("all", .8, 80, FUTURE), window("fable", .5, 99, PAST)])
        self.assertTrue(cached["pools"]["fable"]["spent"])          # the cached figure the old code copied unchanged
        row = self.row("claude")
        self.assertTrue(row["held"])
        self.assertEqual(row["scarcity"], .8)
        self.assertFalse(row["refusing"])
        fable = row["pools"]["fable"]
        self.assertFalse(fable["spent"])
        self.assertEqual(fable["scarcity"], .8)                    # the general week it still draws on
        self.assertEqual(fable["tightest"]["pool"], "all")
        self.assertEqual(fable["expiring_pct"], 0)

    def test_an_unreset_spent_fable_pool_survives_the_general_holds_expiry(self):
        # Repro 2b: general week reset (lane hold over); Fable's spent week (99 %) has NOT reset: the lane goes None,
        # but the Fable pool keeps its spent standing — never dropped with the lane's hold, never published fresh.
        self.publish("claude", [window("all", .8, 80, PAST), window("fable", .5, 99, FUTURE)])
        row = self.row("claude")
        self.assertFalse(row["held"])
        self.assertIsNone(row["scarcity"])
        self.assertFalse(row["refusing"])                           # the lane's own general window has reset
        fable = row["pools"]["fable"]
        self.assertTrue(fable["spent"])
        self.assertEqual(fable["tightest"]["pool"], "fable")
        self.assertEqual(fable["expiring_pct"], 0)
        self.assertFalse(fable["scarcity"] is not None and fable["scarcity"] < 1.0)   # never below spent

    def test_fable_pool_bound_by_its_own_tighter_window(self):
        # Fable's week (.95, spent) is the pool's binding window and live; the general week (.8) has reset.
        self.publish("claude", [window("all", .8, 80, PAST), window("fable", .95, 99, FUTURE)])
        row = self.row("claude")
        self.assertFalse(row["held"])
        self.assertIsNone(row["scarcity"])
        self.assertEqual(row["pools"]["fable"]["scarcity"], 1.0)
        self.assertTrue(row["pools"]["fable"]["spent"])
        # Not spent: the pool holds its own figure, rolled from its own live window only.
        self.publish("claude", [window("all", .8, 80, PAST), window("fable", .9, 90, FUTURE)])
        row = self.row("claude")
        self.assertIsNone(row["scarcity"])
        self.assertEqual(row["pools"]["fable"]["scarcity"], .9)
        self.assertFalse(row["pools"]["fable"]["spent"])
        self.assertEqual(row["pools"]["fable"]["expiring_pct"], 0)

    def test_fable_resets_first_not_spent(self):
        # Fable's week (.9, the pool's binding window) reset; the general week (.8) live: the pool's own hold is over
        # (a hold never outlives its binding window's reset), so the pool is not published; the lane is held on the
        # general week, and a Fable candidate falls back to that held lane figure (candidate_health).
        self.publish("claude", [window("all", .8, 80, FUTURE), window("fable", .9, 90, PAST)])
        row = self.row("claude")
        self.assertTrue(row["held"])
        self.assertEqual(row["scarcity"], .8)
        self.assertEqual(row["pools"], {})
        from cortados_router import core
        with patch.object(core, "_scarcity_module", return_value=sc):
            cand = core.candidate_health({"provider": "claude-cli", "lane": "claude", "model": "claude-fable-5-1"},
                                         core.lane_health(refresh=False))
        self.assertTrue(cand["ok"])
        self.assertEqual(cand["scarcity"], .8)
        self.assertIsNone(cand["pool"])
        # Both reset: retain independent unknown health, never a sibling's lane fallback.
        self.publish("claude", [window("all", .8, 80, PAST), window("fable", .9, 90, PAST)])
        row = self.row("claude")
        self.assertFalse(row["held"])
        self.assertIsNone(row["scarcity"])
        self.assertEqual(row["pools"]["fable"], dict(scarcity=None, spent=False, expiring_pct=0,
                                                   tightest={}, held=False))

    def test_nothing_reset_matches_the_cached_figures_minus_expiring(self):
        cached = self.publish("claude", [window("all", .8, 80, FUTURE), window("fable", .9, 90, FUTURE)])
        row = self.row("claude")
        self.assertTrue(row["held"])
        self.assertEqual(row["scarcity"], cached["scarcity"])
        self.assertEqual(row["expiring_pct"], 0)
        for p, cached_pool in cached["pools"].items():
            self.assertEqual(row["pools"][p], {**cached_pool, "expiring_pct": 0})

    def test_lanes_own_spent_window_resets_independently_of_its_binding_window(self):
        # The general week (.8, binding) is live; a general 5-hour window at 99 % (scarcity .5) has reset: the lane
        # is held at .8 and no longer refusing (its spent window reset). With the 5-hour live: refusing, 1.0.
        cached = self.publish("claude", [window("all", .8, 80, FUTURE), window("all", .5, 99, PAST, name="5-hour")])
        self.assertTrue(cached["refusing"])
        row = self.row("claude")
        self.assertTrue(row["held"])
        self.assertFalse(row["refusing"])
        self.assertEqual(row["scarcity"], .8)
        self.publish("claude", [window("all", .8, 80, FUTURE), window("all", .5, 99, FUTURE, name="5-hour")])
        row = self.row("claude")
        self.assertTrue(row["held"])
        self.assertTrue(row["refusing"])
        self.assertEqual(row["scarcity"], 1.0)

    def test_antigravity_two_groups_without_a_general_window(self):
        # No general window: the lane binds to Gemini, exactly as finish does; each group holds on its own.
        self.publish("antigravity", [window("gemini", .7, 70, PAST), window("claude-gpt", .5, 50, FUTURE)])
        row = self.row("antigravity")
        self.assertFalse(row["held"])
        self.assertIsNone(row["scarcity"])
        self.assertEqual(set(row["pools"]), {"gemini", "claude-gpt"})
        self.assertIsNone(row["pools"]["gemini"]["scarcity"])
        self.assertFalse(row["pools"]["gemini"]["spent"])
        self.assertEqual(row["pools"]["claude-gpt"]["scarcity"], .5)
        self.assertEqual(row["pools"]["claude-gpt"]["expiring_pct"], 0)
        self.publish("antigravity", [window("gemini", .7, 70, FUTURE), window("claude-gpt", .5, 50, PAST)])
        row = self.row("antigravity")
        self.assertTrue(row["held"])
        self.assertEqual(row["scarcity"], .7)
        self.assertEqual(row["tightest"]["pool"], "gemini")
        self.assertEqual(set(row["pools"]), {"gemini", "claude-gpt"})
        self.assertIsNone(row["pools"]["claude-gpt"]["scarcity"])
        self.assertFalse(row["pools"]["claude-gpt"]["spent"])
        self.assertEqual(row["pools"]["gemini"]["scarcity"], .7)

    def test_a_pool_window_without_reset_epoch_cannot_hold(self):
        # The pool's binding window (fable, .9) has no reset_epoch: no hold for the pool, whatever the general week does.
        self.publish("claude", [window("all", .8, 80, PAST), window("fable", .9, 90, None)])
        row = self.row("claude")
        self.assertFalse(row["held"])
        self.assertEqual(row["pools"]["fable"], dict(scarcity=None, spent=False, expiring_pct=0,
                                                   tightest={}, held=False))
        self.publish("claude", [window("all", .8, 80, FUTURE), window("fable", .9, 90, None)])
        row = self.row("claude")
        self.assertTrue(row["held"])
        self.assertEqual(row["pools"], {})
        # The general week (.8) binding and live, the unbound fable window below it: the pool holds on the general week
        # alone (the window without a reset_epoch is left out of the roll, never held).
        self.publish("claude", [window("all", .8, 80, FUTURE), window("fable", .5, 50, None)])
        row = self.row("claude")
        self.assertEqual(row["pools"]["fable"]["scarcity"], .8)
        self.assertEqual(row["pools"]["fable"]["tightest"]["pool"], "all")

    def test_cursor_overflow_rule_applies_under_hold(self):
        # cursor-models spent and live, other-models held: the overflow rule (finish) holds the same way.
        self.publish("cursor", [window("all", .6, 60, FUTURE, name="month"), window("cursor-models", .5, 99, FUTURE, name="month"),
                                window("other-models", .4, 40, FUTURE, name="month")])
        row = self.row("cursor")
        self.assertTrue(row["held"])
        self.assertFalse(row["pools"]["cursor-models"]["spent"])
        self.assertEqual(row["pools"]["cursor-models"]["scarcity"], .6)
        self.assertIn("overflow", row["pools"]["cursor-models"]["note"])

    def test_hold_false_still_yields_none_and_no_pools(self):
        for windows in ([window("all", .8, 80, FUTURE), window("fable", .5, 99, PAST)],
                        [window("all", .8, 80, PAST), window("fable", .5, 99, FUTURE)],
                        [window("gemini", .7, 70, FUTURE), window("claude-gpt", .5, 50, PAST)]):
            lane = "antigravity" if windows[0]["pool"] == "gemini" else "claude"
            self.publish(lane, windows)
            strict = self.row(lane, hold=False)
            self.assertFalse(strict["held"])
            self.assertIsNone(strict["scarcity"])
            self.assertEqual(strict["pools"], {})
            self.assertEqual(strict["refusing"], False)

    def test_candidate_health_for_a_fable_pin_in_both_orderings(self):
        from cortados_router import core
        fable_pin = {"provider": "claude-cli", "lane": "claude", "model": "claude-fable-5-1"}
        sonnet = {"provider": "claude-cli", "lane": "claude", "model": "claude-sonnet-5-5"}
        with patch.object(core, "_scarcity_module", return_value=sc):
            # Fable's spent week reset, the general week live: Fable is routable again at the general figure.
            self.publish("claude", [window("all", .8, 80, FUTURE), window("fable", .5, 99, PAST)])
            health = core.lane_health(refresh=False)
            cand = core.candidate_health(fable_pin, health)
            self.assertTrue(cand["ok"], cand)
            self.assertEqual(cand["pool"], "fable")
            self.assertEqual(cand["scarcity"], .8)
            self.assertTrue(core.candidate_health(sonnet, health)["ok"])
            # The general week reset, Fable's spent week live: Fable stays spent; the lane itself is unknown, not spent.
            self.publish("claude", [window("all", .8, 80, PAST), window("fable", .5, 99, FUTURE)])
            health = core.lane_health(refresh=False)
            cand = core.candidate_health(fable_pin, health)
            self.assertFalse(cand["ok"], cand)
            self.assertEqual(cand["pool"], "fable")
            other = core.candidate_health(sonnet, health)
            self.assertTrue(other["ok"])
            self.assertIsNone(other["scarcity"])
