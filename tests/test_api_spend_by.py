"""Spend-by pacing uses fake grants, keys and ledgers only."""
import copy
from unittest import mock

from tests.test_api_credits import Base, CONFIG, NOW, ts
from cortados_router import api_credits as ac


class SpendBy(Base):
    def configure(self, deadline="2026-11-25T15:00:00-05:00"):
        cfg = copy.deepcopy(CONFIG)
        cfg["grants"][0]["spend_by"] = deadline
        self.write_config(cfg)
        return cfg

    def test_default_keeps_real_expiry_window(self):
        used, end, window = ac.window_numbers(NOW, self.ledger)
        self.assertEqual(end, ts(CONFIG["grants"][0]["expires"]) - ac.EXPIRY_MARGIN_S)

    def test_spend_by_changes_pacing_not_accounting(self):
        self.configure()
        st = self.state()
        self.assertTrue(st["on"])
        self.assertEqual(st["headroom_usd"], 190)
        self.assertEqual(st["grant"]["expires_at"], ts(CONFIG["grants"][0]["expires"]))
        self.assertEqual(ac.window_numbers(NOW, self.ledger)[1], ts("2026-11-25T15:00:00-05:00"))

    def test_overdue_stays_available_and_urgent_until_real_cutoff(self):
        self.configure()
        now = ts("2026-11-26T15:00:00-05:00")
        self.assertTrue(self.state(now)["on"])
        self.assertEqual(ac.window_numbers(now, self.ledger)[1], now + 3600)
        self.assertIsNotNone(self.reserve(1, now))
        cutoff = ts(CONFIG["grants"][0]["expires"]) - ac.EXPIRY_MARGIN_S
        self.assertFalse(self.state(cutoff)["on"])

    def test_real_window_drives_core_pace_before_and_after_target(self):
        from tests.test_api_pacing import core

        def pace(now):
            used, end, window = ac.window_numbers(now, self.ledger)
            sc = mock.Mock()
            sc.current.return_value = {"lanes": {core.API_LANE: {
                "fetched_at": now, "windows": [{"pool": "all", "window": "grant",
                "used_pct": used, "reset_epoch": end, "window_s": window}]}}}
            sc.reading_freshness.return_value = (True, False)
            sc.recent_burn_rates.return_value = {(core.API_LANE, "grant"): 0.25}
            with mock.patch.object(core, "_scarcity_module", return_value=sc):
                return core.api_pace(now)

        original = pace(NOW)
        self.configure()
        early = pace(NOW)
        self.assertEqual(early["hours_left"], 72)
        self.assertGreater(early["needed_pct_h"], original["needed_pct_h"])
        self.assertGreater(early["share"], original["share"])
        overdue = pace(ts("2026-11-26T15:00:00-05:00"))
        self.assertEqual(overdue["hours_left"], 1)
        self.assertEqual(overdue["needed_pct_h"], 100)
        self.assertGreater(overdue["share"], 0.99)

    def test_invalid_deadline_fails_closed(self):
        for deadline in (None, "", "2026-11-25T15:00:00",
                         "2026-10-29T00:00:00-04:00", "2026-12-03T00:00:00-05:00"):
            with self.subTest(deadline=deadline):
                self.configure(deadline)
                self.assertFalse(self.state()["on"])

    def test_expiry_preference_uses_spend_by(self):
        self.configure()
        self.assertTrue(self.state()["expiring_soon"])

    def test_monthly_and_grant_stops_still_bind_after_deadline(self):
        self.configure()
        now = ts("2026-11-26T15:00:00-05:00")
        rid = self.reserve(189, now)
        ac.settle(rid, 189, path=self.ledger)
        self.assertIsNone(self.reserve(2, now))
        self.assertIsNotNone(self.reserve(1, now))
        self.assertFalse(self.state(now)["on"])
