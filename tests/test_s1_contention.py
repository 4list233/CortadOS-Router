"""Contention regressions: fakes only, never signal a live process."""
import os
import signal
import unittest
from unittest.mock import patch
from tests.test_s1_latency_guard import night, guard, Clock


class Contention(unittest.TestCase):
    def test_clean_baseline_cannot_ratchet_up_from_unrelated_work(self):
        with patch.dict(os.environ, {}, clear=True):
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
