"""Pure reading-state and usage-view contract; no probes or persistent state."""
import unittest
from unittest.mock import patch

from cortados_router import scarcity
from cortados_router.reading_state import reading_state, held_max_age_s
from cortados_router.provider import usage

NOW = 100000.0


def record(age=1200, **extra):
    return {"fetched_at": NOW - age, "tried_at": NOW - 10, "error": "parser",
            "refusing": True, "windows": [{"used_pct": 99, "reset_epoch": NOW + 60}],
            **extra}


class ReadingStateTests(unittest.TestCase):
    def test_failed_probe_holds_the_last_good_reading(self):
        self.assertEqual(reading_state("codex", record(), 3600, NOW),
                         {"fresh": False, "failed": True, "held": True, "age_s": 1200.,
                          "fetched_at": NOW - 1200, "spent_hold": True})

    def test_held_beyond_max_age_expires_the_pace_but_keeps_spent(self):
        for age in (3600, 14400):
            state = reading_state("codex", record(age), 3600, NOW)
            self.assertFalse(state["held"])
            self.assertTrue(state["spent_hold"])

    def test_spent_hold_resets(self):
        for reset in (NOW, NOW - 1, None):
            v = record(windows=[{"used_pct": 99, "reset_epoch": reset}])
            self.assertFalse(reading_state("codex", v, 3600, NOW)["spent_hold"])
        self.assertFalse(reading_state("codex", record(refusing=False,
            windows=[{"used_pct": 97, "reset_epoch": NOW + 60}]), 3600, NOW)["spent_hold"])

    def test_missing_and_future_readings_are_not_held(self):
        for v in ({}, record(fetched_at=None), record(fetched_at=NOW + 1)):
            state = reading_state("codex", v, 3600, NOW)
            self.assertFalse(state["fresh"])
            self.assertFalse(state["held"])
        self.assertIsNone(reading_state("codex", {}, 3600, NOW)["age_s"])

    def test_reading_freshness_shape_unchanged(self):
        for v, expected in ((record(error=None), (True, False)),
                            (record(), (False, True)),
                            (record(30000, error=None), (False, False))):
            state = reading_state("codex", v, 21600, NOW)
            self.assertEqual((state["fresh"], state["failed"]), expected)
            self.assertEqual(scarcity.reading_freshness("codex", v, 21600, NOW), expected)

    def test_managed_local_and_skip_expiration_are_not_held(self):
        with patch.object(scarcity, "_env_get", return_value="managed"):
            state = reading_state("local", record(121, expires_at=NOW + 10), 3600, NOW)
            self.assertFalse(state["held"])
            self.assertFalse(state["fresh"])
        v = record(last_skip={"reason": "probe-busy", "since": NOW - 100000})
        # Use a real skip code rather than invent a fixture reason.
        v["last_skip"]["reason"] = next(iter(scarcity.SKIP_KINDS))
        self.assertFalse(reading_state("codex", v, 3600, NOW)["held"])

    def test_held_max_age_uses_lane_base(self):
        with patch.object(scarcity, "POLL_INTERVAL", {"codex": 1200}, create=True), \
             patch.object(scarcity, "HOLD_MAX_AGE_FACTOR", 3, create=True):
            self.assertEqual(held_max_age_s("codex#b"), 3600)

    def test_usage_view_publishes_held(self):
        with patch("cortados_router.reading_state.held_max_age_s", return_value=3600):
            row = usage._one_lane("codex", record(), NOW, scarcity.reading_freshness)
            self.assertTrue(row["held"])
            self.assertTrue(row["spent_hold"])
            self.assertFalse(row["stale"])
            self.assertEqual(row["left_pct"], 1.)
            expired = usage._one_lane("codex", record(14400), NOW, scarcity.reading_freshness)
            self.assertTrue(expired["stale"])
            self.assertFalse(expired["held"])
