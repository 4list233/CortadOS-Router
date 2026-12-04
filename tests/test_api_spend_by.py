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

    # ---- the spend-by plan's daily and hourly limits (owner 2026-12-03)
    def test_a_day_never_spends_more_than_the_plans_part(self):
        self.configure()                                   # $190 to spend by 25 November 15:00 -05:00
        plan = self.state()["plan"]
        days = (ts("2026-11-25T15:00:00-05:00") - ts(ac._day(NOW) + "T00:00:00+00:00")) / 86400
        self.assertAlmostEqual(plan["day_limit_usd"], 190 / days, places=3)
        limit = plan["day_limit_usd"]
        self.assertIsNone(self.reserve(limit + 0.01, NOW))
        rid = self.reserve(limit - 1, NOW)
        ac.settle(rid, limit - 1, path=self.ledger)
        self.assertIsNone(self.reserve(1.01, NOW))         # concurrent or later: counted under the ledger lock
        self.assertIsNotNone(self.reserve(0.9, NOW))
        self.assertAlmostEqual(self.state()["plan"]["day_limit_usd"], limit, places=3)   # spending never moves it
        self.assertEqual(self.state()["headroom_usd"], round(190 - limit + 0.1, 6))       # the stop line is unchanged
        self.assertIsNotNone(self.reserve(5, NOW + 86400))                                 # the next day has its own

    def test_a_burst_of_routed_turns_never_spends_the_day_in_an_hour(self):
        self.configure()
        half = self.state()["plan"]["day_limit_usd"] * ac.HOUR_FRACTION
        rid = ac.reserve(half - 1, NOW, path=self.ledger, routed=True)
        self.assertIsNone(ac.reserve(1.01, NOW, path=self.ledger, routed=True))            # open reservations count
        ac.settle(rid, half - 1, path=self.ledger)
        for later in (NOW, NOW + 3540):                                                     # any 60 minutes
            self.assertIsNone(ac.reserve(1.01, later, path=self.ledger, routed=True))
        self.assertAlmostEqual(ac.turn_room_usd(self.state()), 1.0, places=3)
        self.assertIsNotNone(self.reserve(1.01, NOW))                                       # an owner's pin: the day only
        self.assertIsNotNone(ac.reserve(half - 1.02, NOW + 3 * 3600, path=self.ledger, routed=True))

    def test_no_plan_without_a_spend_by_or_once_it_is_overdue(self):
        self.assertIsNone(self.state()["plan"])
        self.assertEqual(ac.turn_room_usd(self.state()), 190)
        self.configure()
        self.assertIsNone(self.state(ts("2026-11-26T15:00:00-05:00"))["plan"])

    def test_routing_offers_the_lane_and_keeps_a_conversation_only_within_the_plan(self):
        from cortados_router.provider import routing
        body = {"model": "cortados", "max_tokens": 1000, "messages": [{"role": "user", "content": "rename a variable"}]}
        route = {"route_id": "r", "bind_reason": routing.API_SCORED_REASON, "model": "claude-sonnet-5"}
        served = (("claude-cli", "claude-sonnet-5"),)
        st = {"on": True, "expiring_soon": False, "headroom_usd": 150.0}
        for room, ok in ((5.0, True), (0.0, False)):
            full = {**st, "plan": {"routed_room_usd": room, "day_limit_usd": 10.0}}
            with mock.patch.object(ac, "state", return_value=full):
                self.assertEqual(bool(routing.api_lane_pairs(mock.Mock(), body, served, local=None)), ok)
                got, why = routing.api_continuation_admission(body, route, local=None,
                                                              recheck=lambda b, r: (True, "fine"))
                self.assertEqual(got, ok, why)
        self.assertIn("spend-by plan", why)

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
