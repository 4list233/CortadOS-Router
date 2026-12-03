"""Manual-reset capacity never grants permission to exceed the vendor meter."""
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
            view = scarcity.finish("claude", mr.project("claude", reading(100), NOW))
        self.assertTrue(view["refusing"])
        self.assertEqual(view["windows"][0]["manual_reset_status"], "reset available: owner action")

    def test_observed_reset_consumed_once_and_survives_replay(self):
        from cortados_router import manual_resets as mr
        with patch.object(mr, "load_config", return_value=CFG):
            high = mr.observe("claude", reading(100), {}, NOW)
            low = mr.observe("claude", reading(2, NOW + 10), high, NOW + 10)
            again = mr.observe("claude", reading(2, NOW + 10), low, NOW + 10)
            view = mr.project("claude", again, NOW + 10)
        self.assertEqual(view["windows"][0]["manual_resets_remaining"], 0)
        self.assertEqual(low["manual_reset_state"], again["manual_reset_state"])

    def test_failed_stale_and_natural_reset_do_not_consume(self):
        from cortados_router import manual_resets as mr
        with patch.object(mr, "load_config", return_value=CFG):
            high = mr.observe("claude", reading(100), {}, NOW)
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
        with patch.object(mr, "load_config", return_value={}):
            base = standard_usage.pools_from_reading({"lanes": {"claude": reading()}}, NOW,
                unit_costs={"claude:all": {"tokens_per_pct": 100000}})[0]
        self.assertEqual(row["K"], 2 * base["K"])

    def test_two_codex_resets_are_separate_observations(self):
        from cortados_router import manual_resets as mr
        cfg = {"codex:all": {"manual_resets": 2, "manual_resets_until": END}}
        old = {}
        with patch.object(mr, "load_config", return_value=cfg):
            for index, used in enumerate((100, 2, 100, 1)):
                old = mr.observe("codex", reading(used, NOW + index), old, NOW + index)
                projected = mr.project("codex", old, NOW + index)
                self.assertEqual(projected["windows"][0]["manual_resets_remaining"],
                                 (2, 1, 1, 0)[index])

    def test_config_installed_at_full_reading_and_identity_change(self):
        from cortados_router import manual_resets as mr
        with patch.object(mr, "load_config", return_value=CFG):
            low = mr.observe("claude", reading(2, NOW + 10), reading(100), NOW + 10)
            self.assertEqual(mr.project("claude", low, NOW + 10)["windows"][0]["manual_resets_remaining"], 0)
            high = mr.observe("claude", {**reading(100), "config_dir": "/a"}, {}, NOW)
            low = mr.observe("claude", {**reading(2, NOW + 10), "config_dir": "/b"}, high, NOW + 10)
            self.assertEqual(mr.project("claude", low, NOW + 10)["windows"][0]["manual_resets_remaining"], 1)

    def test_short_window_gate_and_other_pool_not_enlarged(self):
        from cortados_router import manual_resets as mr
        raw = reading()
        raw["windows"].extend([
            scarcity.window_view("5-hour", 99, NOW + 3600, 5 * 3600, NOW),
            {**reading(80)["windows"][0], "pool": "fable"}])
        with patch.object(mr, "load_config", return_value=CFG):
            out = scarcity.finish("claude", mr.project("claude", raw, NOW))
        self.assertFalse(out["refusing"])
        self.assertEqual(out["windows"][1]["manual_resets_remaining"], 1)
        self.assertNotIn("pacing_used_pct", out["windows"][2])

    def test_persisted_consumption_cache_only_decisions_do_not_consume(self):
        from cortados_router import manual_resets as mr
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with patch.object(scarcity, "STATE", state), patch.object(scarcity, "CACHE", state / "scarcity.json"), \
                    patch.object(mr, "load_config", return_value=CFG), patch.object(scarcity.time, "time", return_value=NOW + 2):
                scarcity._write_cache({"claude": reading(100)}, NOW)
                scarcity._write_cache({"claude": reading(2, NOW + 1)}, NOW + 1)
                on_disk = (state / "scarcity.json").read_bytes()
                health = scarcity.lane_scarcity(refresh=False, hold=True)
                self.assertTrue(health["claude"]["scarcity"] < 1)
                self.assertEqual(on_disk, (state / "scarcity.json").read_bytes())
                cached = json.loads(on_disk)["lanes"]["claude"]
                # at the reading's own time or later: a reading from the future is not a current meter
                self.assertEqual(mr.project("claude", cached, NOW + 2)["windows"][0]["manual_resets_remaining"], 0)

    def test_expiry_iso_dates_and_invalid_config(self):
        from cortados_router import manual_resets as mr
        self.assertEqual(mr.expiry("2026-12-07T19:00:00Z"), 1796670000)
        self.assertIsNone(mr.expiry("2026-12-07"))
        for count in (-1, True, "1", 1.5):
            cfg = {"claude:all": {"manual_resets": count, "manual_resets_until": END}}
            with patch.object(mr, "load_config", return_value=cfg):
                self.assertEqual(mr.project("claude", reading(), NOW), reading())

    def test_usage_live_publish_owner_action(self):
        from cortados_router import manual_resets as mr
        from cortados_router.provider import usage, live
        with patch.object(mr, "load_config", return_value=CFG):
            row = usage._one_lane("claude", reading(100), NOW, None)
        published = usage._pub(usage._LANE, row, "scarcity", [])
        status = published["windows"][0]["manual_reset_status"]
        self.assertEqual(status, mr.STATUS)
        section = live.subscriptions_section({"lanes": [published]}, NOW)
        self.assertEqual(section["lanes"][0]["windows"][0]["manual_reset_status"], mr.STATUS)

    def test_cost_burn_and_expected_loss_share_effective_units(self):
        from cortados_router import manual_resets as mr
        with patch.object(mr, "load_config", return_value=CFG):
            w = mr.project("claude", reading(), NOW)["windows"][0]
            # Raw 0.2%/h becomes 0.1%/h of the doubled pool.
            self.assertEqual(core.window_expected_loss_pct(w, NOW, NOW, .2), 51.6)
            with patch.object(core, "_pool_size", return_value={
                    "tpp": 1000, "reading": reading(), "pool": "all"}), \
                    patch.object(core.time, "time", return_value=NOW):
                self.assertEqual(core._pool_tokens_per_pct({"lane": "claude"}), 2000)

    def test_v2_excludes_vendor_limit_despite_credit_capacity(self):
        from cortados_router import manual_resets as mr, scarcity_v2
        with patch.object(mr, "load_config", return_value=CFG):
            pools = standard_usage.pools_from_reading({"lanes": {"claude": reading(100)}}, NOW,
                unit_costs={"claude:all": {"tokens_per_pct": 100000}})
        self.assertEqual(pools[0]["excluded"], mr.STATUS)
        self.assertFalse(scarcity_v2.eligible(pools[0]))
