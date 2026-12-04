"""Owner addition: a held manual reset permits the last 5%, never a terminal quota failure."""
import unittest
from unittest.mock import patch
from cortados_router import core, scarcity, manual_resets as mr, standard_usage, scarcity_v2
from cortados_router.provider import floor
from tests.test_manual_resets import NOW, END, CFG, reading


class FullMeterTests(unittest.TestCase):
    def test_credit_runs_to_100_not_95_or_99(self):
        with patch.object(mr, "load_config", return_value=CFG):
            for used in (95, 99, 99.9):
                v = scarcity.finish("claude", mr.project("claude", reading(used), NOW))
                self.assertFalse(v["refusing"])
                self.assertIsNone(v["windows"][0]["manual_reset_status"])
            v = scarcity.finish("claude", mr.project("claude", reading(100), NOW))
            self.assertTrue(v["refusing"])
            self.assertEqual(v["windows"][0]["manual_reset_status"], mr.STATUS)

    def test_v2_cap_and_five_hour_gate_allow_last_five_percent(self):
        raw = reading(99)
        raw["windows"].append(scarcity.window_view("5-hour", 99, NOW + 3600, 5 * 3600, NOW))
        with patch.object(mr, "load_config", return_value=CFG):
            rows = standard_usage.pools_from_reading({"lanes": {"claude": raw}}, NOW)
        self.assertFalse(rows[0]["gate"]["gated"])
        self.assertEqual(scarcity_v2.cap_of(rows[0]), 100)
        self.assertIsNone(rows[0]["excluded"])

    def test_client_floor_and_reservations_do_not_stop_active_reset(self):
        raw = reading(99.9)
        raw["windows"][0]["window"] = "week"
        cand = {"lane": "claude", "provider": "claude-cli"}
        with patch.object(mr, "load_config", return_value=CFG), \
                patch.object(floor, "_identity_unproven", return_value=None):
            why, _ = floor.block(core, cand, "opus", 5, {"claude": raw}, now=NOW)
        self.assertIsNone(why)

    def test_floor_missing_figure_is_not_owner_action(self):
        raw = reading(100)
        raw["windows"][0].update(window="week", headroom_pct="invalid")
        cand = {"lane": "claude", "provider": "claude-cli"}
        with patch.object(mr, "load_config", return_value=CFG), \
                patch.object(floor, "_identity_unproven", return_value=None):
            why, _ = floor.block(core, cand, "opus", 5, {"claude": raw}, now=NOW)
        self.assertIn("no usage figure", why)
        self.assertNotIn("owner action", why)

    def test_floor_stale_pool_cannot_use_reset_credit(self):
        raw = reading(20)
        raw["windows"][0]["window"] = "week"
        carried = {**reading(100)["windows"][0], "window": "week (fable)",
                   "pool": "fable", "stale": True}
        raw["windows"].append(carried)
        cfg = {**CFG, "claude:fable": CFG["claude:all"]}
        cand = {"lane": "claude", "provider": "claude-cli"}
        with patch.object(mr, "load_config", return_value=cfg), \
                patch.object(floor, "_identity_unproven", return_value=None):
            why, _ = floor.block(core, cand, "fable", 5, {"claude": raw}, now=NOW)
        self.assertIn("carried-forward reading", why)
        self.assertNotIn("owner action", why)

    def test_projection_missing_or_old_sample_never_requests_owner_reset(self):
        for stamp in (None, NOW - 6 * 3600):
            with self.subTest(stamp=stamp):
                raw = reading(100)
                raw["fetched_at"] = stamp
                with patch.object(mr, "load_config", return_value=CFG):
                    view = mr.project("claude", raw, NOW)
                self.assertIsNone(view["windows"][0].get("manual_reset_status"))

    def test_projection_stale_meter_never_requests_owner_reset(self):
        raw = reading(100)
        raw["windows"][0]["stale"] = True
        with patch.object(mr, "load_config", return_value=CFG):
            view = mr.project("claude", raw, NOW)
        self.assertIsNone(view["windows"][0].get("manual_reset_status"))

    def test_outcome_door_does_not_stop_on_projection_or_reservations(self):
        import sys
        from pathlib import Path
        with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "s1")] + sys.path):
            from outcome import quota
        w = {**reading(99.9)["windows"][0], "manual_resets_remaining": 1}
        ok, _ = quota.verdict([w], {"unused": 100}, NOW)
        self.assertTrue(ok)
        ok, why = quota.verdict([{**w, "used_pct": 100}], {}, NOW)
        self.assertFalse(ok)
        self.assertIn("owner action", why)

    def test_95_to_zero_is_not_a_full_meter_observation(self):
        with patch.object(mr, "load_config", return_value=CFG):
            old = mr.observe("claude", reading(95), {}, NOW)
            low = mr.observe("claude", reading(0, NOW + 1), old, NOW + 1)
            self.assertEqual(mr.project("claude", low, NOW + 1)["windows"][0]["manual_resets_remaining"], 1)
