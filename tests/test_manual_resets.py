"""Manual-reset capacity never grants permission to exceed the vendor meter."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cortados_router import scarcity, core, standard_usage

NOW = 1800000000.0
END = NOW + 7 * 86400 * .5
CFG = {"claude:all": {"manual_resets": 1, "manual_resets_until": END}}


def reading(used=80, stamp=NOW):
    return {"fetched_at": stamp, "windows": [
        scarcity.window_view("7-day", used, END, 7 * 86400, stamp)]}


class ManualResetTests(unittest.TestCase):
    def test_reset_capacity_changes_pace_not_vendor_meter(self):
        from cortados_router import manual_resets as mr
        raw = reading()
        with patch.object(mr, "load_config", return_value=CFG):
            view = mr.project("claude", raw, NOW)
        self.assertEqual(view["windows"][0]["used_pct"], 80)
        self.assertEqual(view["windows"][0]["pacing_used_pct"], 40)
        health = scarcity.finish("claude", view)
        rank = core.static_scarcity_rank({"tightest": health["windows"][0]}, .7, 50)
        self.assertEqual(rank[1], 0)
        self.assertEqual(core.static_scarcity_rank({"tightest": raw["windows"][0]}, .7, 50)[1], 1)

    def test_limit_still_refuses_and_requests_owner(self):
        from cortados_router import manual_resets as mr
        with patch.object(mr, "load_config", return_value=CFG):
            view = scarcity.finish("claude", mr.project("claude", reading(95), NOW))
        self.assertTrue(view["refusing"])
        self.assertEqual(view["windows"][0]["manual_reset_status"], "reset available: owner action")

    def test_observed_reset_consumed_once_and_survives_replay(self):
        from cortados_router import manual_resets as mr
        with patch.object(mr, "load_config", return_value=CFG):
            high = mr.observe("claude", reading(96), {}, NOW)
            low = mr.observe("claude", reading(2, NOW + 10), high, NOW + 10)
            again = mr.observe("claude", reading(2, NOW + 10), low, NOW + 10)
            view = mr.project("claude", again, NOW + 10)
        self.assertEqual(view["windows"][0]["manual_resets_remaining"], 0)
        self.assertEqual(low["manual_reset_state"], again["manual_reset_state"])

    def test_failed_stale_and_natural_reset_do_not_consume(self):
        from cortados_router import manual_resets as mr
        with patch.object(mr, "load_config", return_value=CFG):
            high = mr.observe("claude", reading(96), {}, NOW)
            for change in ("error", "stale", "natural"):
                low = reading(2, NOW + 10)
                if change == "error":
                    low["error"] = "failed"
                elif change == "stale":
                    low["windows"][0]["stale"] = True
                else:
                    low["windows"][0]["reset_epoch"] += 7 * 86400
                out = mr.observe("claude", low, high, NOW + 10)
                self.assertEqual(out["manual_reset_state"], high["manual_reset_state"])

    def test_expired_and_absent_configuration_are_unchanged(self):
        from cortados_router import manual_resets as mr
        for cfg, now in (({}, NOW), (CFG, END)):
            with patch.object(mr, "load_config", return_value=cfg):
                self.assertEqual(mr.project("claude", reading(), now), reading())

    def test_v2_uses_enlarged_size_and_usage(self):
        from cortados_router import manual_resets as mr
        with patch.object(mr, "load_config", return_value=CFG):
            rows = standard_usage.pools_from_reading({"lanes": {"claude": reading()}}, NOW,
                unit_costs={"claude:all": {"tokens_per_pct": 100000}})
        row = rows[0]
        self.assertEqual(row["used_pct"], 40)
        self.assertEqual(row["manual_resets_remaining"], 1)
