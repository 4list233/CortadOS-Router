"""Contention regressions: fakes only, never signal a live process."""
import os
import signal
import unittest
from unittest.mock import patch
from tests.test_s1_latency_guard import night, guard, Clock


class Contention(unittest.TestCase):
    def test_clean_baseline_cannot_ratchet_up_from_unrelated_work(self):
        with patch.dict(os.environ, {'CORTADOS_S1_BASELINE_S': '1.1'}, clear=True):
            g = guard(lambda: 1.1)
        g._record_baseline(night.Reading(1.1, 1.1, 3, 0, 'scorer'))
        for _ in range(20):
            g._record_baseline(night.Reading(5.7, 8.3, 3, 0, 'scorer'))
        self.assertEqual((g.baseline, g.baseline_p90), (1.1, 1.1))
        self.assertEqual(g._over_budget(night.Reading(1.2, 3.2, 3, 0, 'scorer'), None), 'latency')
        g.new_cycle()
        self.assertEqual(g.baseline_p90, 1.1)

    def test_known_baseline_caps_a_busy_startup(self):
        with patch.dict(os.environ, {'CORTADOS_S1_BASELINE_S': '1.1'}):
            g = guard(lambda: 5.0)
        self.assertEqual((g.baseline, g.baseline_p90), (1.1, 1.1))
        for _ in range(6):
            g._record_baseline(night.Reading(5.0, 9.0, 3, 0, 'scorer'))
        self.assertEqual(g.baseline_p90, 1.1)
        g.tick(100)
        self.assertTrue(g.paused)

    def test_labels_resume_only_after_three_good_readings_even_after_limit(self):
        clock, sig = Clock(0), []
        values = iter([4.0, 4.0, 1.2, 1.2, 1.2])
        g = guard(lambda: next(values), clock=clock, sig=sig, baseline=(1.1, 1.1))
        g.cycle_trains = False
        g.tick(100)
        clock.t = 2000
        g.tick(100)
        self.assertTrue(g.paused)
        for _ in range(2):
            clock.t += 30; g.tick(100)
            self.assertTrue(g.paused)
        clock.t += 30; g.tick(100)
        self.assertFalse(g.paused)
        self.assertEqual(sig, [(100, signal.SIGSTOP), (100, signal.SIGCONT)])
        self.assertFalse(g.stop_requested)
        self.assertEqual(g.forced_releases, 0)

    def test_unreadable_labels_at_limit_stay_paused(self):
        clock = Clock(0)
        g = guard(lambda: None, clock=clock, baseline=(1.1, 1.1))
        g.cycle_trains = False
        g._pause(100, 'latency', 'latency')
        for i in range(15):
            clock.t = 2000 + i * 30
            g.tick(100)
        self.assertTrue(g.paused)
        self.assertEqual(g.forced_releases, 0)

    def test_unreadable_labels_before_limit_stay_paused(self):
        clock = Clock(0)
        g = guard(lambda: None, clock=clock, baseline=(1.1, 1.1))
        g.cycle_trains = False
        g._pause(100, 'latency', 'latency')
        for i in range(15):
            clock.t = 30 + i * 30
            g.tick(100)
        self.assertTrue(g.paused)
        self.assertEqual(g.forced_releases, 0)

    def test_background_template_has_inherited_limits(self):
        import plistlib
        from pathlib import Path
        p = Path(__file__).resolve().parents[1] / 'integrations/launchd/com.cortados.s1-continuous.plist'
        d = plistlib.loads(p.read_bytes())
        self.assertEqual(d['Nice'], 19)
        self.assertTrue(d['LowPriorityIO'])
        self.assertEqual(d['ProcessType'], 'Background')
        self.assertEqual(d['EnvironmentVariables']['CORTADOS_S1_TEACHER_ARGS'], '--workers 1')

    def test_build_sft_in_nightly_group_is_covered_eval_is_not(self):
        ps = '100 1 100\n101 100 100\n200 100 200\n74454 74451 74451\n'
        with patch.object(night.os, 'getpgrp', return_value=999):
            self.assertEqual(night.work_groups(100, ps=lambda: ps), [100, 200])


class BaselineRobustness(unittest.TestCase):
    """Review t20261201173114-f2e3b435 finding 1: one unusually fast reading must not lower the baseline for good."""

    def test_one_fast_reading_cannot_lower_an_anchored_baseline(self):
        with patch.dict(os.environ, {'CORTADOS_S1_BASELINE_S': '1.1'}):
            g = guard(lambda: 1.1)
        g._record_baseline(night.Reading(0.05, 0.05, 3, 0, 'scorer'))
        for _ in range(10):
            g._record_baseline(night.Reading(1.1, 1.1, 3, 0, 'scorer'))
        self.assertEqual((g.baseline, g.baseline_p90), (1.1, 1.1))
        # normal latency is in budget, so labelling/training is not held after contention clears
        self.assertIsNone(g._over_budget(night.Reading(1.1, 1.1, 3, 0, 'scorer'), None))

    def test_the_anchor_is_a_floor_too(self):
        with patch.dict(os.environ, {'CORTADOS_S1_BASELINE_S': '1.1'}):
            g = guard(lambda: 1.1)
        for _ in range(10):
            g._record_baseline(night.Reading(0.05, 0.08, 3, 0, 'scorer'))
        floor = 1.1 * night.Guard.BASELINE_FLOOR_FRACTION
        self.assertEqual((g.baseline, g.baseline_p90), (floor, floor))

    def test_an_anchored_low_water_mark_never_rises(self):
        with patch.dict(os.environ, {'CORTADOS_S1_BASELINE_S': '1.1'}):
            g = guard(lambda: 1.1)
        for _ in range(night.Guard.BASELINE_SAMPLES):
            g._record_baseline(night.Reading(0.9, 1.0, 3, 0, 'scorer'))
        for _ in range(20):
            g._record_baseline(night.Reading(5.7, 8.3, 3, 0, 'scorer'))
        self.assertEqual((g.baseline, g.baseline_p90), (0.9, 1.0))

    def test_a_full_window_of_clean_readings_still_lowers_the_baseline(self):
        with patch.dict(os.environ, {'CORTADOS_S1_BASELINE_S': '1.1'}):
            g = guard(lambda: 1.1)
        for _ in range(night.Guard.BASELINE_SAMPLES):
            g._record_baseline(night.Reading(0.9, 1.0, 3, 0, 'scorer'))
        self.assertEqual((g.baseline, g.baseline_p90), (0.9, 1.0))


class RequiredAnchor(unittest.TestCase):
    # A host measurement is required: guessing from one fast probe can permanently shrink the budget.
    def test_missing_or_invalid_anchor_refuses_guard(self):
        for raw in (None, "", "bad", "nan", "inf", "0", "-1"):
            with self.subTest(raw=raw), patch.dict(os.environ, {}, clear=True):
                if raw is not None:
                    os.environ["CORTADOS_S1_BASELINE_S"] = raw
                with self.assertRaisesRegex(ValueError, "CORTADOS_S1_BASELINE_S"):
                    night.Guard()

    def test_anchor_is_host_specific(self):
        with patch.dict(os.environ, {"CORTADOS_S1_BASELINE_S": "3.7"}):
            g = night.Guard()
        self.assertEqual((g.baseline, g.baseline_p90), (3.7, 3.7))


class RunningUnreadable(unittest.TestCase):
    # A previous good reading or a release hold-off cannot authorize running blind.
    def test_running_tree_pauses_records_and_alerts_on_missing_reading(self):
        for hold in (False, True):
            with self.subTest(hold=hold), patch.dict(os.environ, {"CORTADOS_S1_BASELINE_S": "1.1"}):
                clock, sig, alerts = Clock(0), [], []
                values = iter([1.1, None])
                g = guard(lambda: next(values), clock=clock, sig=sig)
                g.alerter = lambda name, detail: alerts.append(name)
                g.in_cycle = True
                g.tick(100)
                self.assertFalse(g.paused)
                if hold:
                    g.hold_until = 2000
                    g.blind = True
                clock.t += 30
                g.tick(100)
                self.assertTrue(g.paused)
                self.assertEqual(sig, [(100, signal.SIGSTOP)])
                self.assertEqual(g.state()["reason"], "refused")
                self.assertIn("guard_scorer_unreadable", alerts)


    def test_unreadable_stops_all_groups_then_requires_three_good_readings(self):
        clock, sig, alerts = Clock(0), [], []
        values = iter([None, None, 1.1, 1.1, 1.1])
        g = guard(lambda: next(values), clock=clock, sig=sig, baseline=(1.1, 1.1),
                  groups=lambda pg: [pg, 200])
        g.alerter = lambda name, detail: alerts.append(name)
        g.tick(100)
        self.assertEqual(sig, [(100, signal.SIGSTOP), (200, signal.SIGSTOP)])
        for _ in range(3):
            clock.t += 30
            g.tick(100)
            self.assertTrue(g.paused)
        clock.t += 30
        g.tick(100)
        self.assertFalse(g.paused)
        self.assertEqual(sig[-2:], [(100, signal.SIGCONT), (200, signal.SIGCONT)])
        self.assertEqual(alerts, ["guard_scorer_unreadable"])


class UnreadableFailsClosed(unittest.TestCase):
    """Review t20261201173114-f2e3b435 finding 2: a cycle that may train is never released without a scorer reading."""

    def mk(self):
        clock, sig, alerts = Clock(0), [], []
        g = guard(lambda: None, clock=clock, sig=sig, baseline=(1.1, 1.1))
        g.alerter = lambda n, d: alerts.append(n)
        g.cycle_trains = True
        return g, clock, sig, alerts

    def test_unreadable_probes_before_the_limit_keep_training_paused_and_alert(self):
        g, clock, sig, alerts = self.mk()
        g._pause(100, 'latency', 'latency')
        for i in range(night.Guard.MAX_UNREADABLE * 2):
            clock.t = 30 + i * 30
            g.tick(100)
        self.assertTrue(g.paused)
        self.assertEqual(g.forced_releases, 0)
        self.assertNotIn((100, signal.SIGCONT), sig)
        self.assertEqual(alerts, ['guard_scorer_unreadable'])   # once per pause, not every reading

    def test_unreadable_at_the_pause_limit_keeps_training_paused(self):
        g, clock, sig, alerts = self.mk()
        g._pause(100, 'latency', 'latency')
        for i in range(5):
            clock.t = 2000 + i * 30
            g.tick(100)
        self.assertTrue(g.paused)
        self.assertFalse(g.stop_requested)
        self.assertEqual(g.forced_releases, 0)
        self.assertNotIn('guard_forced_resume', alerts)
