"""The turn-on blockers B1-B6 of the 2026-12-03 evaluation (#147, #170; docs/SCARCITY-V2.md "Turn-on blockers").
Pure functions, fakes and throwaway homes only: no vendor CLI, no live ~/.cortados."""
from __future__ import annotations

import collections
import json
import re
import unittest
from pathlib import Path
from unittest import mock

from cortados_router import manual_resets as mr
from cortados_router import scarcity
from cortados_router import scarcity_v2 as sv2
from cortados_router import standard_usage as su
from tests.test_routing_underuse_143 import core
from tests.test_scarcity_v2 import INPUTS, ShadowBase, table_with
from tests.test_scarcity_v2_flag import DECISIONS, dump, without_block

H = 3600.0
NOW = 1_800_000_000.0
PRICES = {"claude-opus-5-5": 8.0, "gpt-6.1-sol": 4.0, "claude-sonnet-5": 4.0}


def pool(pid, K, used, hours, **kw):
    return {"pool": pid, "lane": pid, "sub": "all", "K": K, "K_source": "prior", "H": hours, "baseline_pct": used,
            "excluded": None, **kw}


def grant(used=27.0, hours=1.0, **kw):
    return pool("anthropic-api", 1.9, used, hours, spend_down=True, **{"K_source": "grant", **kw})


SUBS = [pool("claude", 12.5, 10.0, 90.0), pool("codex", 11.0, 10.0, 150.0)]


def row(ts, lane="codex", model="gpt-6.1-sol", tokens=1_000_000, **kw):
    return {"ts": ts, "lane": lane, "model": model, "band": "R2", "degraded": 0, "engine": "s1", "tok_input": tokens,
            "tok_turns": 1, **kw}


class B1SpendDownLimit(unittest.TestCase):
    def test_an_expiring_grant_never_starves_the_other_pools(self):
        a = sv2.allocate(SUBS + [grant()], 50.0)                     # pace 1.9 * 73 / 1 = 139 $-eq/h, demand 50
        self.assertLess(a["pools"]["anthropic-api"]["rate_eq_h"], 50.0)
        self.assertGreater(a["flex_rest_eq_h"], 0)
        for p in ("claude", "codex"):
            self.assertGreater(a["pools"][p]["rate_eq_h"], 0, p)

    def test_it_takes_at_most_the_demand_its_lane_may_serve(self):
        a = sv2.allocate(SUBS + [grant(takes_eq_h=11.0)], 50.0)
        self.assertAlmostEqual(a["pools"]["anthropic-api"]["rate_eq_h"], 11.0)
        self.assertAlmostEqual(a["flex_rest_eq_h"], 39.0)

    def test_a_pace_under_the_limit_is_untouched_and_the_stop_line_holds(self):
        a = sv2.allocate(SUBS + [grant(hours=200.0, takes_eq_h=11.0)], 50.0)
        self.assertAlmostEqual(a["pools"]["anthropic-api"]["rate_eq_h"], 1.9 * 73 / 200, places=3)
        a = sv2.allocate(SUBS + [grant(used=100.0, takes_eq_h=11.0)], 50.0)
        self.assertEqual(a["pools"]["anthropic-api"]["rate_eq_h"], 0.0)

    def test_the_picks_deliver_the_pace_from_the_work_it_may_take(self):
        # The grant needs 5.5 of the 11 $-eq/h it may serve: half of THOSE conversations, not 5.5/50 of them.
        a = sv2.allocate(SUBS + [grant(hours=1.9 * 73 / 5.5, takes_eq_h=11.0)], 50.0)
        base = {"claude": 4.0, "codex": 4.0, "anthropic-api": 4.0}
        got = collections.Counter(sv2.pick(base, f"c{i}", a, core.split_pick)["pool"] for i in range(4000))
        self.assertAlmostEqual(got["anthropic-api"] / 4000, 0.5, delta=0.03)

    def test_demand_measures_what_the_api_lane_may_take(self):
        rows = [row(NOW - H), row(NOW - H, blast=3), row(NOW - H, lane="claude", model="claude-sonnet-5", band="pin")]
        d = su.demand_from_routes(rows, PRICES, NOW, api_takes=lambda r: not r.get("blast"))
        self.assertAlmostEqual(d["flex_eq_h"], 6.0 / 24, places=4)
        self.assertAlmostEqual(d["api_eq_h"], 2.0 / 24, places=4)    # never a pin, never a refused opening
        self.assertIsNone(su.demand_from_routes(rows, PRICES, NOW)["api_eq_h"])

    def test_core_judges_a_logged_row_by_the_api_lane_rule(self):
        ok = {"outward": False, "blast_radius": 1}
        for want, answers, degraded in ((True, ok, 0), (False, {**ok, "outward": True}, 0),
                                        (False, {**ok, "blast_radius": 2}, 0), (False, ok, 1), (False, None, 0)):
            self.assertIs(core._api_lane_takes({"answers": json.dumps(answers), "degraded": degraded}), want)
        self.assertFalse(core._api_lane_takes({"answers": "not json", "degraded": 0}))


class B2BasePrice(unittest.TestCase):
    def test_demand_is_priced_at_the_base_model_not_the_one_that_served(self):
        served = row(NOW - H, lane="claude#b", model="claude-opus-5-5", v2_pick="codex/gpt-6.1-sol")
        d = su.demand_from_routes([served], PRICES, NOW)
        self.assertAlmostEqual(d["flex_eq_h"], 2.0 / 24, places=4)
        self.assertAlmostEqual(d["flex_absorbing_eq_h"]["claude#b"], 4.0 / 24, places=4)   # what it really drew
        for other in (None, "codex/unpriced", "claude/claude-opus-5-5"):                   # never above the served price
            d = su.demand_from_routes([{**served, "v2_pick": other}], PRICES, NOW)
            self.assertAlmostEqual(d["flex_eq_h"], 4.0 / 24, places=4)


class B3CostPerConversation(unittest.TestCase):
    def test_factors_compare_the_same_kind_of_conversation(self):
        rows = [row(NOW - H, tokens=50_000) for _ in range(200)]
        rows += [row(NOW - H, lane=l, model="claude-opus-5-5", tokens=100_000) for l in ("claude", "claude#b")
                 for _ in range(100)]
        f = su.demand_from_routes(rows, PRICES, NOW)["cost_factor"]
        self.assertAlmostEqual(f["claude"] / f["codex"], 2.0, delta=0.25)
        # harder work on one lane only (another band) says nothing about its cost for the same work
        hard = [row(NOW - H, lane="claude", model="claude-opus-5-5", band="R4", tokens=900_000) for _ in range(50)]
        g = su.demand_from_routes(rows + hard, PRICES, NOW)["cost_factor"]
        self.assertLess(g["claude"] / g["codex"], 2.0)
        few = su.demand_from_routes(rows[:5], PRICES, NOW)["cost_factor"]
        self.assertEqual(few, {})                                    # too few to measure: the list price stands

    def test_weights_use_the_measured_cost(self):
        pools = [pool("claude", 10.0, 10.0, 100.0, cost_factor=2.0), pool("codex", 10.0, 10.0, 100.0, cost_factor=0.5)]
        w = sv2.pick({"claude": 4.0, "codex": 4.0}, "k", sv2.allocate(pools, 5.0), core.split_pick)["weights"]
        self.assertAlmostEqual(w["codex"] / w["claude"], 4.0, places=3)


class B4OwnerRateOverReset(unittest.TestCase):
    def history(self, new_hours, new_rate=0.0):
        old = [(NOW - (new_hours + 48 - i) * H, "claude", "week", 10.0 + 0.5 * i) for i in range(48)]
        return old + [(NOW - (new_hours - i) * H, "claude", "week", 1.0 + new_rate * i) for i in range(new_hours + 1)]

    def rate(self, *a):
        return su.owner_direct_rates(self.history(*a), [], {"claude": 12.5}, NOW).get("claude")

    def test_the_known_rate_is_carried_over_a_reset(self):
        self.assertAlmostEqual(self.rate(1), 0.5 * 23 / 24, places=2)

    def test_a_quiet_night_after_the_reset_does_not_erase_it(self):
        self.assertAlmostEqual(self.rate(8), 0.5 * 16 / 24, places=2)

    def test_a_full_day_of_new_readings_replaces_it(self):
        self.assertAlmostEqual(self.rate(24, 0.1), 0.1, places=2)
        self.assertAlmostEqual(self.rate(30, 0.0), 0.0, places=2)


class B5ForcedBurst(unittest.TestCase):
    def forced(self, hours_ago):
        rows = [row(NOW - h * H, degraded=1) for h in hours_ago] + [row(NOW - 71.9 * H)]
        return su.forced_forecast(rows, PRICES, NOW).get("codex", 0.0)

    def test_a_burst_is_not_a_steady_rate(self):
        self.assertEqual(self.forced([5 + i / 60 for i in range(94)]), 0.0)
        steady = [i + 0.5 for i in range(72)]
        burst = self.forced(steady + [5 + i / 60 for i in range(94)])
        self.assertAlmostEqual(burst, 2.0, delta=0.1)                # the steady $2/h stays, the burst does not add

    def test_steady_and_working_hours_demand_is_kept(self):
        self.assertAlmostEqual(self.forced([i + 0.5 for i in range(72)]), 2.0, delta=0.1)
        day = [24 * d + h + 0.5 for d in range(3) for h in range(8)]  # 8 hours of every day
        self.assertAlmostEqual(self.forced(day), 2.0 / 3, delta=0.1)

    def test_the_inputs_plan_on_the_forecast(self):
        rows = [row(NOW - 5 * H - i, degraded=1) for i in range(94)] + [row(NOW - 71.9 * H), row(NOW - H)]
        with mock.patch.object(su, "_routes_rows", return_value=rows) as read:
            got = su._read_inputs((Path("r"), Path("/nonexistent"), Path("/nonexistent")), {}, PRICES, {}, {}, NOW)
        self.assertLessEqual(read.call_args[0][1], NOW - 72 * H)
        self.assertEqual(got["demand"]["forced_eq_h"].get("codex", 0.0), 0.0)
        self.assertAlmostEqual(got["demand"]["flex_eq_h"], 2.0 / 24, places=4)


class B6ResetCredit(unittest.TestCase):
    END = NOW + 84 * H

    def view(self, until, lane="codex", now=NOW, count=1):
        from cortados_router.provider import live, usage
        rec = {"fetched_at": now, "windows": [scarcity.window_view("week", 80, self.END, 168 * H, now)]}
        cfg = {"codex:all": {"manual_resets": count, "manual_resets_until": until}}
        with mock.patch.object(mr, "load_config", return_value=cfg):
            credited = "manual_resets_remaining" in mr.project(lane, rec, now)["windows"][0]
            shown = usage._pub(usage._LANE, usage._one_lane(lane, rec, now, None), "scarcity", [])
        w = live.subscriptions_section({"lanes": [shown]}, now)["lanes"][0]["windows"][0]
        self.assertIsNone(w.get("manual_reset_status"))              # floor.py reads that one as a refusal
        return credited, w.get("manual_reset_note")

    def test_a_current_entry_is_credited_without_a_note(self):
        self.assertEqual(self.view(self.END), (True, None))

    def test_an_expired_or_out_of_date_entry_gives_nothing_and_says_why(self):
        for until, why in ((NOW - H, "expired"), (self.END - 24 * H, "window"), (self.END + 168 * H, "window"),
                           ("2026-12-10", "invalid")):
            credited, note = self.view(until)
            self.assertFalse(credited, until)
            self.assertIn("reset credit ignored", note or "", until)
            self.assertIn(why, note)
        self.assertIn("invalid", self.view(self.END, count="1")[1])
        self.assertEqual(self.view(self.END, lane="claude"), (False, None))     # no entry for this lane: nothing to say

    def test_the_documented_example_is_one_codex_reset(self):
        doc = (Path(__file__).resolve().parents[1] / "docs/MANUAL-RESETS.md").read_text()
        blocks = [json.loads(b) for b in re.findall(r"```json\n(.*?)```", doc, re.S)]
        self.assertEqual([list(b) for b in blocks], [["codex:all"]])
        self.assertEqual(blocks[0]["codex:all"]["manual_resets"], 1)
        self.assertIsNotNone(mr.expiry(blocks[0]["codex:all"]["manual_resets_until"]))


class FlagOffUnchanged(ShadowBase):
    def test_live_routing_is_unchanged_while_the_flag_is_off(self):
        self.assertIs(core.table()["selection"]["scarcity_v2"]["enabled"], False)
        new = {**INPUTS, "demand": {**INPUTS["demand"], "api_eq_h": 2.0, "cost_factor": {"claude": 3.0, "codex": 0.3}}}
        for i in range(10):
            for d in DECISIONS:
                core.table = without_block
                base = self.resolve(d, split_key=f"c{i}")
                core.table = lambda: table_with(enabled=False, shadow=True)
                with mock.patch.object(su, "inputs", return_value=new):
                    off = self.resolve(d, split_key=f"c{i}")
                self.assertNotIn("error", off.pop("scarcity_v2", {}))
                self.assertEqual(dump(off), dump(base))


if __name__ == "__main__":
    unittest.main()
