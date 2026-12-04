"""Seams between v2 forecasts and the release's live standardized-capacity split."""
import unittest
from cortados_router import standard_usage as su


class ReleaseMerge(unittest.TestCase):
    def test_base_price_forecast_does_not_change_live_grant_share(self):
        row = {"ts": 990, "lane": "codex", "model": "served", "v2_pick": "codex/base",
               "band": "R2", "tok_input": 1000000}
        demand = su.demand_from_routes([row], {"served": 8, "base": 2}, 1000)
        self.assertEqual(demand["flex_eq_h"], round(1 / 24, 4))
        self.assertEqual(demand["served_flex_eq_h"], round(4 / 24, 4))
        self.assertAlmostEqual(su.paced_share("anthropic-api", .1, demand),
                               .1 / round(4 / 24, 4))

    def test_owner_forecast_accepts_release_ledger_model_column(self):
        h = 3600
        history = [(0, "codex", "week", 10), (24*h, "codex", "week", 34),
                   (25*h, "codex", "week", 0), (26*h, "codex", "week", 0)]
        ledger = [(12*h, "codex", 12, "model")]
        got = su.owner_direct_rates(history, ledger, {"codex": 1}, 26*h)
        self.assertGreater(got["codex"], 0)
        self.assertLess(got["codex"], .5)
