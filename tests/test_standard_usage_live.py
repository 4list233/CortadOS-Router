"""The live split by standardized room (owner 2026-12-03, selection.standard_usage_split): subscriptions are compared by
how many more requests of this kind each can still afford per hour before its reset, never by raw % or raw tokens.
Fakes only (tests/test_routing_underuse_143.py's): no vendor CLI, no network, no live state."""
from __future__ import annotations

import collections
import copy
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from cortados_router import standard_usage as su
from tests import test_routing_underuse_143 as u143

core = u143.core
SWITCH = "standard_usage_split"
H = 3600.0
# The sizes learned on 2026-12-03: raw tokens say Claude is bigger (its traffic is cheap cache reads); in $-eq per 1 %
# the three plans are close.
UCS = {"codex:all": {"tokens_per_pct": 5_716_206, "remaining_tokens": 4e8, "lower_bound": True, "confidence": "rough",
                     "eq_per_pct": 12.0},
       "claude:all": {"tokens_per_pct": 6_955_971, "remaining_tokens": 5e8, "lower_bound": True, "confidence": "rough",
                      "eq_per_pct": 12.5},
       "claude#b:all": {"tokens_per_pct": 10_131_409, "remaining_tokens": 7e8, "lower_bound": True, "confidence": "rough",
                        "eq_per_pct": 12.5}}
SWITCH_OFF = copy.deepcopy(u143._TABLE)
SWITCH_OFF["selection"][SWITCH] = {"enabled": False}
BLOCK_ABSENT = copy.deepcopy(u143._TABLE)
BLOCK_ABSENT["selection"].pop(SWITCH, None)
R3_CODE = u143.dec(outward=True)                         # D 8 code, R3: Sol 6.1 on Codex, Opus 5.5 on Claude qualify


class Base(u143.Base):
    TABLE = u143._TABLE                                   # the shipped table: the switch is on

    def setUp(self):
        super().setUp()
        self.inputs = {"demand": su.demand_from_routes([], {}, self.now), "owner_pct_h": {}, "errors": [],
                       "cost_factor": {}}
        p = mock.patch.object(su, "inputs", side_effect=lambda *a, **k: self.inputs)
        p.start()
        self.addCleanup(p.stop)

    def state(self, used, hours=100.0, ucs=UCS, sc=-0.5):
        """used: {lane: % of its week}; every week resets in `hours` (a number, or one per lane)."""
        n = self.now
        hrs = hours if isinstance(hours, dict) else {l: hours for l in used}
        core._sc_mod = u143.FakeSc({l: {"fetched_at": n, "windows": [u143.week(u, hrs[l], n)]} for l, u in used.items()},
                                   ucs)
        core.lane_health = lambda: u143.health(**{l: sc for l in used})

    def shares(self, d=R3_CODE, n=300, allowed=u143.SERVED, **kw):
        got = collections.Counter(self.resolve(d, allowed=allowed, split_key=f"k{i}", **kw)["chosen"]["lane"]
                                  for i in range(n))
        return {l: got[l] / n for l in ("codex", "claude", "claude#b", core.API_LANE)}

    def rule(self, d=R3_CODE, allowed=u143.SERVED, **kw):
        r = self.resolve(d, allowed=allowed, split_key="k1", **kw)
        return next((x for x in r["hard_rules"] if x.startswith("standard usage")), None)


class SplitByRoom(Base):
    def test_equal_raw_percent_but_cheaper_requests_on_codex_gives_codex_more(self):
        self.state({"codex": 30, "claude": 30, "claude#b": 30})
        s = self.shares()
        # Sol costs $4 where Opus costs $8: 1 % of Codex covers about twice the requests of 1 % of either account
        self.assertAlmostEqual(s["codex"], 0.49, delta=0.08)
        self.assertGreater(s["codex"], 1.5 * max(s["claude"], s["claude#b"]))

    def test_the_measured_cost_of_a_request_counts_too(self):
        self.state({"codex": 30, "claude": 30, "claude#b": 30})
        self.inputs["cost_factor"] = {"codex": 0.7, "claude": 1.4, "claude#b": 1.4}
        self.assertAlmostEqual(self.shares()["codex"], 0.66, delta=0.08)     # four times the requests per 1 %

    def test_a_pool_nearly_used_up_gets_little(self):
        self.state({"codex": 30, "claude": 30, "claude#b": 92})
        s = self.shares()
        self.assertLess(s["claude#b"], 0.06)
        self.assertGreater(s["codex"], s["claude"])
        self.assertGreater(s["claude"], 0.2)

    def test_a_pool_past_its_stop_line_gets_none(self):
        self.state({"codex": 99.5, "claude": 30, "claude#b": 30})          # the router's own line: 99 % (fix round 2)
        self.assertEqual(self.shares(n=100)["codex"], 0.0)

    def test_the_sooner_reset_gets_more(self):
        self.state({"claude": 50, "claude#b": 50}, hours={"claude": 25.0, "claude#b": 97.0})
        s = self.shares(allowed=tuple(p for p in u143.SERVED if p[0].startswith("claude")))
        self.assertAlmostEqual(s["claude"], 0.8, delta=0.08)                 # 4 × the hourly room

    def test_a_cache_read_heavy_pool_is_not_judged_bigger(self):
        # Two accounts of the same real size; B's ledger holds ten times the raw tokens because they are cache reads.
        ucs = {**UCS, "claude#b:all": {**UCS["claude#b:all"], "tokens_per_pct": 70_000_000, "remaining_tokens": 5e9}}
        self.state({"claude": 30, "claude#b": 30}, ucs=ucs)
        s = self.shares(allowed=tuple(p for p in u143.SERVED if p[0].startswith("claude")))
        self.assertAlmostEqual(s["claude"], 0.5, delta=0.08)

    def test_a_second_codex_account_is_a_pool_of_its_own(self):
        # #38's accounts (batch C) in the live split: each Codex login is weighed on its own reading, on the vendor's size.
        rows = [{"lane": l, "provider": p, "account": a, "reserve": False, "config_dir": d} for l, p, a, d in
                (("codex", "codex-cli", "a", "/x/ca"), ("codex#b", "codex-cli#b", "b", "/x/cb"))]
        self.state({"codex": 30, "codex#b": 30, "claude": 30})
        h = u143.health(**{"codex": -0.5, "codex#b": -0.5, "claude": -0.5})
        core.lane_health = lambda: h                       # as the real one: each row names the login it was sampled from
        for r in rows:
            core._sc_mod.lanes[r["lane"]]["config_dir"] = h[r["lane"]]["config_dir"] = r["config_dir"]
        allowed = u143.SERVED + tuple(("codex-cli#b", m) for m in u143.CODEX_MODELS)
        pick = lambda n: collections.Counter(self.resolve(R3_CODE, allowed=allowed, split_key=f"k{i}")["chosen"]["lane"]
                                             for i in range(n))
        with mock.patch.object(core, "codex_accounts", lambda: [dict(r) for r in rows]):
            got = pick(300)
            self.assertAlmostEqual(got["codex"] / 300, got["codex#b"] / 300, delta=0.1)
            self.assertGreater(got["codex#b"], got["claude"])
            core._sc_mod.lanes["codex#b"]["config_dir"] = h["codex#b"]["config_dir"] = "/x/other"           # a reading of another login proves nothing
            self.assertEqual(pick(60)["codex#b"], 0)

    def test_the_rule_says_the_shares_and_where_each_size_comes_from(self):
        self.state({"codex": 30, "claude": 30}, ucs={"codex:all": UCS["codex:all"]})
        rule = self.rule()
        self.assertIn("codex", rule); self.assertIn("size learned", rule)
        self.assertIn("claude", rule); self.assertIn("size prior", rule)     # too little data: said, not hidden

    def test_a_pool_without_a_usable_reading_is_named(self):
        self.state({"codex": 30, "claude": 30, "claude#b": 30})
        core._sc_mod.lanes["claude#b"]["windows"][0]["stale"] = True
        self.assertEqual(self.shares(n=60)["claude#b"], 0.0)
        self.assertIn("left out: claude#b (window carried forward", self.rule())

    def test_a_failed_controller_keeps_the_old_ranking_and_says_so(self):
        self.state({"codex": 30, "claude": 30})
        with mock.patch.object(core, "standard_usage_pools", side_effect=RuntimeError("x")):
            self.assertIn("failed (RuntimeError)", self.rule())


class HardRulesStand(Base):
    def test_the_hosts_floor_and_the_band_are_unchanged(self):
        self.state({"codex": 30, "claude": 30, "claude#b": 30})
        self.assertEqual(self.shares(n=60, hold_ok=lambda c: c["lane"] != "codex")["codex"], 0.0)
        r = self.resolve(R3_CODE, allowed=u143.SERVED, split_key="k1")
        self.assertEqual((r["band"], r["D"], r["required_index"]), ("R3", 8, 66.2))
        self.assertGreaterEqual(r["chosen"]["index"], r["required_index"])

    def test_a_degraded_scorer_is_never_routed_by_room(self):
        self.state({"codex": 30, "claude": 30})
        d = {"answers": None, "degraded": True, "engine": "none", "engine_ms": 1}
        r = self.resolve(d, allowed=u143.SERVED, split_key="k1")
        self.assertFalse(any(x.startswith("standard usage split") for x in r["hard_rules"]))

    def test_loss_at_reset_rules_do_not_run(self):
        self.state({"codex": 30, "claude": 30, "claude#b": 30}, sc=-1.0)
        for i in range(20):
            r = self.resolve(R3_CODE, allowed=u143.SERVED, split_key=f"k{i}",
                             previous={"R3": {"lane": "claude", "model": "claude-opus-5-5"}})
            text = " ".join(r["hard_rules"])
            for gone in ("underuse split", "paid-for frontier capacity", "switching margin"):
                self.assertNotIn(gone, text)

    def test_another_pools_expiring_credit_never_moves_a_session_inside_the_picked_pool(self):
        # The split picked the pool; what Codex would lose at its reset (selection.expiring_soon_points) must not also
        # decide whether a session on claude#b keeps its model.
        self.state({"codex": 30, "claude": 30, "claude#b": 30})
        key = next(f"k{i}" for i in range(50)
                   if self.resolve(LIGHT, allowed=u143.SERVED, split_key=f"k{i}")["chosen"]["lane"] == "claude#b")
        st = {"lane": "claude#b", "model": "claude-opus-5-5", "band": "R1", "pinned": False}
        got = []
        for expiring in (0, 60):
            h = u143.health(**{l: -0.5 for l in ("codex", "claude", "claude#b")})
            h["codex"]["expiring_pct"] = expiring
            core.lane_health = lambda h=h: h
            c = self.resolve(LIGHT, allowed=u143.SERVED, split_key=key, sticky=st)["chosen"]
            got.append((c["lane"], c["model"]))
        self.assertEqual(got, [("claude#b", "claude-opus-5-5")] * 2)


LIGHT =u143.dec(steps=2, ambiguity=1, novelty=1, blast=1)            # D 5 code, R1: the API lane may take it
API = core.API_LANE
PACING_OFF = copy.deepcopy(u143._TABLE)
PACING_OFF["selection"]["api_pacing"] = {**PACING_OFF["selection"]["api_pacing"], "enabled": False}


class ApiGrantPaced(Base):
    """The API credit grant in the live split (owner 2026-12-03: the credit is spent on its planned pace): while
    selection.api_pacing is on, its share is the one its pacing plan says it needs (core.api_pace, the same share
    underuse_split paces it to), never its room; the subscriptions share the rest by room."""

    def paced(self, used, h_left, burn, n=600):
        self.audit_state(api_used=used, api_h_left=h_left, burns={(API, "grant"): burn})
        return self.shares(LIGHT, n=n, allowed=u143.WITH_API)

    def test_behind_pace_it_gets_the_share_its_plan_needs(self):
        # 40 % used, 100 h left: needs 0.6 %/h, absorbing 0.1 -> share 0.6 / 0.7 (by room it would get under 1 %)
        s = self.paced(40.0, 100.0, 0.1)
        self.assertAlmostEqual(s[API], 0.6 / 0.7, delta=0.06)
        self.assertIn(f"{API} 85.7%, paced", self.rule(LIGHT, allowed=u143.WITH_API))

    def test_the_share_is_the_plans_dollars_over_the_days_work(self):
        # 40 % used, 100 h left: 0.6 %/h of a $190 stop line is $1.14/h. With $11.40/h of work to share that is 10 % of
        # it, not the 86 % the two paces alone suggest (they say how far behind it is, never how much work there is).
        self.inputs["demand"] = {**self.inputs["demand"], "flex_eq_h": 11.4}
        self.assertAlmostEqual(self.paced(40.0, 100.0, 0.1, n=900)[API], 0.10, delta=0.04)
        self.assertIn(f"{API} 10.0%, paced", self.rule(LIGHT, allowed=u143.WITH_API))

    def test_a_lane_whose_conversations_are_cheap_gets_more_of_them(self):
        # 50 of 1,000 conversations brought it $0.57/h where the plan needs $1.14/h: twice the share, 10 %
        self.inputs["demand"] = {**self.inputs["demand"], "flex_eq_h": 114.0, "flex_rows": {API: 50, "codex": 950},
                                 "flex_absorbing_eq_h": {API: 0.57, "codex": 113.43}}
        self.assertAlmostEqual(self.paced(40.0, 100.0, 0.1, n=900)[API], 0.10, delta=0.04)
        # too few to judge their cost: the plan's dollars over all the work
        d = {"flex_eq_h": 114.0, "flex_rows": {API: 5, "codex": 950}, "flex_absorbing_eq_h": {API: 0.01}}
        self.assertAlmostEqual(su.paced_share(API, 1.14, d), 0.01)
        self.assertIsNone(su.paced_share(API, 1.14, {}))

    def test_unreadable_demand_gives_no_paced_share(self):
        self.inputs["errors"] = ["routes: OperationalError"]
        self.assertEqual(self.paced(40.0, 100.0, 0.1, n=200)[API], 0.0)
        self.assertIn(f"left out: {API} (demand unknown", self.rule(LIGHT, allowed=u143.WITH_API))

    def test_a_grant_on_its_pace_is_not_an_unknown_pool_for_the_fallback(self):
        # every subscription behind its 5-hour gate, the grant on pace: the old ranking stands, the split adds nothing
        self.audit_state(api_used=40.0, api_h_left=100.0, burns={(API, "grant"): 0.7})
        with mock.patch.object(su, "room_per_h", return_value=0.0):
            rule = self.rule(LIGHT, allowed=u143.WITH_API)
        self.assertIn("no room", rule)
        self.assertIn("the old ranking stands", rule)

    def test_the_subscriptions_share_the_rest_by_room(self):
        on = self.paced(40.0, 100.0, 0.1, n=900)
        alone = self.shares(LIGHT, n=900, allowed=u143.SERVED)
        ratio = lambda s: s["codex"] / (s["codex"] + s["claude"] + s["claude#b"])
        self.assertAlmostEqual(ratio(on), ratio(alone), delta=0.08)
        self.assertGreater(on["codex"], 0); self.assertGreater(on["claude#b"], 0)

    def test_on_or_ahead_of_pace_no_forced_share(self):
        for burn in (0.6, 0.7):                           # forecast 100 % and 110 %: it reaches its stop line on its own
            self.assertEqual(self.paced(40.0, 100.0, burn, n=300)[API], 0.0)
            self.assertIn(f"left out: {API} (on pace for its stop line", self.rule(LIGHT, allowed=u143.WITH_API))

    def test_at_the_stop_line_or_past_its_last_counting_hour_nothing(self):
        self.assertEqual(self.paced(100.0, 100.0, 0.1, n=300)[API], 0.0)
        self.assertEqual(self.paced(50.0, -0.5, 0.1, n=300)[API], 0.0)

    def test_missing_pacing_data_nothing_with_a_reason(self):
        self.audit_state(api_used=40.0, api_h_left=100.0, burns={(API, "grant"): 0.1})
        core._sc_mod.reading_freshness = lambda lane, v: (lane != API, False)      # the grant's pool still looks fresh
        self.assertEqual(self.shares(LIGHT, n=300, allowed=u143.WITH_API)[API], 0.0)
        self.assertIn(f"left out: {API} (no pacing data", self.rule(LIGHT, allowed=u143.WITH_API))
        core._sc_mod.reading_freshness = lambda lane, v: (True, False)
        core._sc_mod.recent_burn_rates = lambda *a, **k: 1 / 0                     # the pace computation failed
        self.assertEqual(self.shares(LIGHT, n=300, allowed=u143.WITH_API)[API], 0.0)
        r = self.resolve(LIGHT, allowed=u143.WITH_API, split_key="k1")
        self.assertIn("api pacing: failed (ZeroDivisionError); the grant takes no paced share", r["hard_rules"])
        self.assertIn(f"left out: {API} (no pacing data", self.rule(LIGHT, allowed=u143.WITH_API))

    def test_pacing_off_the_grant_is_a_pool_weighed_by_room_as_before(self):
        core.table = lambda: PACING_OFF
        self.audit_state(api_used=40.0, api_h_left=100.0, burns={(API, "grant"): 0.1})
        rule = self.rule(LIGHT, allowed=u143.WITH_API)
        self.assertIn(f"{API} ", rule); self.assertIn("size grant", rule); self.assertNotIn("paced", rule)
        self.assertLess(self.shares(LIGHT, n=300, allowed=u143.WITH_API)[API], 0.05)


class SwitchOff(Base):
    def test_off_is_the_old_routing(self):
        self.state({"codex": 30, "claude": 45, "claude#b": 30})
        for d in (R3_CODE, u143.dec(steps=2), u143.dec(steps=3, ambiguity=2, novelty=2, blast=0, work_kind="planning")):
            for i in range(25):
                got = []
                for t in (SWITCH_OFF, BLOCK_ABSENT):
                    core.table = lambda t=t: t
                    r = self.resolve(d, split_key=f"k{i}")
                    r.pop("scarcity_v2", None)
                    got.append(json.dumps(r, sort_keys=True, default=str))
                self.assertEqual(got[0], got[1])
                self.assertNotIn("standard usage", got[0])

    def test_the_shipped_switch_is_on_and_v2_stays_off(self):
        sel = u143._TABLE["selection"]
        self.assertIs(sel[SWITCH]["enabled"], True)
        self.assertIs(sel["scarcity_v2"]["enabled"], False)


class MeasuredSize(unittest.TestCase):
    """unitcost.learn's eq_per_pct: what 1 % of a pool is worth, in list-price dollars of the work we sent it."""

    def learn(self, used, ledger, lane="codex", window="week", runtime="codex"):
        """used: hourly readings; ledger: one (model, input, cache read) row per hour, sent within that hour."""
        from cortados_router import unitcost
        home = Path(tempfile.mkdtemp(prefix="su-live-"))
        n = time.time() - len(used) * H
        with open(home / "scarcity-history.jsonl", "w") as f:
            for i, u in enumerate(used):
                f.write(json.dumps({"ts": n + i * H, "lanes": {lane: {"windows": [[window, u]]}}}) + "\n")
        db = sqlite3.connect(home / "usage.db")
        db.execute("CREATE TABLE usage (ts REAL, runtime TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, "
                   "cache_read_tokens INTEGER, cache_write_tokens INTEGER, lane TEXT)")
        for i, (model, inp, cached) in enumerate(ledger):
            db.execute("INSERT INTO usage VALUES (?,?,?,?,0,?,0,?)", (n + i * H + 60, runtime, model, inp, cached, lane))
        db.commit(); db.close()
        with mock.patch.object(unitcost, "STATE", home), mock.patch.object(unitcost, "OUT", home / "unit-cost.json"), \
                mock.patch.object(su, "load_prices", return_value={"sol": 4.0, "opus": 8.0, "fable": 20.0}):
            return unitcost.learn()

    def test_work_between_two_equal_readings_counts(self):
        # The meter shows whole percents: 4 hours of $10 each moved it 2 points, so 1 % is $20, not $10.
        got = self.learn([10, 10, 11, 11, 12], [("sol", 5_000_000, 0)] * 4)
        self.assertEqual(got["codex:all"]["eq_per_pct"], 20.0)

    def test_a_reset_is_not_movement(self):
        got = self.learn([96, 98, 0, 2, 4], [("sol", 10_000_000, 0)] * 4)
        self.assertEqual(got["codex:all"]["eq_per_pct"], 10.0)

    def test_cache_reads_weigh_what_they_cost(self):
        plain = self.learn([10, 12, 14], [("sol", 5_000_000, 0)] * 2)["codex:all"]
        cached = self.learn([10, 12, 14], [("sol", 0, 50_000_000)] * 2)["codex:all"]
        self.assertEqual(plain["eq_per_pct"], cached["eq_per_pct"])
        self.assertEqual(cached["tokens_per_pct"], 10 * plain["tokens_per_pct"])

    def test_fable_work_also_moves_the_accounts_all_models_week(self):
        kw = {"lane": "claude", "window": "week (all models)", "runtime": "claude"}
        got = self.learn([10, 12, 14], [("opus", 2_500_000, 0), ("fable", 2_000_000, 0)], **kw)
        self.assertEqual(got["claude:all"]["eq_per_pct"], 7.5)               # $10 + $20 over 4 %

    def test_few_data_points_never_outweigh_the_prior(self):
        weak = {"codex:all": {"eq_per_pct": 40.0, "lower_bound": True, "confidence": "weak"}}
        got = su.pool_size("codex", "all", {}, weak, {})
        self.assertEqual((got["K"], got["source"]), (11.0, "prior"))


if __name__ == "__main__":
    unittest.main()
