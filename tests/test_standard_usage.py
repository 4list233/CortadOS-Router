"""Scarcity v2 step 1 (#147, docs/SCARCITY-V2.md §2): the standardized usage metric. Fakes and throwaway homes only:
no vendor CLI, no live ~/.cortados."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from cortados_router import standard_usage as su

H = 3600.0


def wk(used, h_left, now, window="week (all models)", pool="all", **kw):
    return {"window": window, "pool": pool, "used_pct": used, "headroom_pct": 100 - used,
            "elapsed_pct": round(100 * (1 - h_left / 168), 1), "reset_epoch": now + h_left * H, **kw}


def audit_reading(now):
    """§3.4's reading, 2026-11-23 23:40, with every hours-left one above the planning horizon H of the design's
    example (the floor's last hour is not planned)."""
    return {"fetched_at": now, "lanes": {
        "claude": {"fetched_at": now, "windows": [wk(25, 158, now), wk(6, 158, now, "week (Fable)", "fable")]},
        "claude#b": {"fetched_at": now, "windows": [wk(36, 31, now), wk(4, 31, now, "week (Fable)", "fable")]},
        "codex": {"fetched_at": now, "windows": [wk(18, 36, now, "week")]},
        "anthropic-api": {"fetched_at": now, "budget_usd": 200.0, "stop_line_usd": 190.0,
                          "windows": [{"window": "grant", "used_pct": 0.0, "reset_epoch": now + 210 * H,
                                       "elapsed_pct": 5.0}]}}}


def equal_pace_reading(now):
    """audit_reading plus the lanes the equal-pace controller adds (#170 stage 3): Cursor (its included month 1 % used,
    the two model sub-pools, reset in 225 h; plan Cursor Pro) and Antigravity (two groups, a week and a five-hour window
    each, no `all` window; plan Google AI Pro)."""
    r = audit_reading(now)
    month = lambda used, name, pool: {"window": name, "pool": pool, "used_pct": used, "headroom_pct": 100 - used,
                                      "elapsed_pct": 69.2, "reset_epoch": now + 225 * H}
    r["lanes"]["cursor"] = {"fetched_at": now, "plan": "Cursor Pro", "windows": [
        month(1.0, "month (included, both pools)", "info"),
        month(0.0, "month (Cursor models: Grok, Composer, Auto)", "cursor-models"),
        month(2.0, "month (other models: Claude, GPT, Gemini …)", "other-models")]}
    agy = lambda used, kind, pool, h: {"window": f"{kind} ({pool})", "pool": pool, "used_pct": used,
                                       "headroom_pct": 100 - used, "elapsed_pct": 40.0, "reset_epoch": now + h * H}
    r["lanes"]["antigravity"] = {"fetched_at": now, "plan": "Google AI Pro", "windows": [
        agy(30.0, "week", "gemini", 100), agy(20.0, "5-hour", "gemini", 3),
        agy(10.0, "week", "claude-gpt", 50), agy(5.0, "5-hour", "claude-gpt", 2)]}
    return r


# A local node's gate report as core.local_gate_reports injects it (limit 2, nothing running, 40 tokens/s, $0.2/1M).
LOCAL_REPORT = {"node": "pro", "limit": 2, "inflight": 0, "tokens_per_s": 40.0, "price": 0.2, "age_s": 3.0}


class Metric(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0

    def by(self, pools):
        return {p["pool"]: p for p in pools}

    def test_section_3_4_baselines(self):
        pools = self.by(su.pools_from_reading(audit_reading(self.now), self.now,
                                              owner_pct_h={"claude": 0.39}, forced_eq_h={"codex": 3.0}))
        a, b, c, api = pools["claude"], pools["claude#b"], pools["codex"], pools["anthropic-api"]
        self.assertEqual((a["H"], b["H"], c["H"], api["H"]), (157, 30, 35, 209))
        self.assertEqual((a["K"], b["K"], c["K"]), (12.5, 12.5, 11.0))
        self.assertAlmostEqual(api["K"], 1.90)
        self.assertAlmostEqual(a["owner_pct"], 61.23, places=2)            # 0.39 %/h × 157 h
        self.assertAlmostEqual(a["baseline_pct"], 86.23, places=2)         # f_A ≈ 86 %
        self.assertEqual(b["baseline_pct"], 36.0)
        self.assertAlmostEqual(c["baseline_pct"], 18 + 3 * 35 / 11, places=2)   # f_C = 27.5 %
        self.assertTrue(api["spend_down"])
        self.assertEqual(api["owner_pct"], 0.0)                            # the grant is self-metered
        # the Fable week is a sub-pool, K from the all-models week by the table's ratio
        self.assertEqual(pools["claude#b:fable"]["K"], 6.25)
        self.assertEqual(pools["claude#b:fable"]["K_source"], "derived")

    def test_projected_end_at_what_it_absorbs(self):
        pools = self.by(su.pools_from_reading(audit_reading(self.now), self.now, absorbing_eq_h={"claude#b": 2.5},
                                              flex_absorbing_eq_h={"claude#b": 2.5}))
        self.assertAlmostEqual(pools["claude#b"]["projected_pct"], 36 + 2.5 * 30 / 12.5, places=2)
        self.assertEqual(pools["codex"]["projected_pct"], 18.0)

    def test_forced_and_owner_routed_work_is_not_counted_twice(self):
        # Review round 1 (#147): baseline f already holds the forced forecast g and the owner's routed sessions o;
        # projected_pct used to add ALL routed absorption on top, counting them again.
        n = self.now
        tok = {"tok_input": 2_400_000, "tok_output": 0, "tok_cache_read": 0, "tok_cache_write": 0}
        forced_only = [dict(ts=n - H, lane="codex", model="gpt-6.1-sol", band="R2", degraded=1, engine="s1", **tok),
                       dict(ts=n - 2 * H, lane="codex", model="gpt-6.1-sol", band="pin", degraded=0, engine="pin", **tok)]
        d = su.demand_from_routes(forced_only, {"gpt-6.1-sol": 4.0}, n)
        self.assertGreater(d["absorbing_eq_h"]["codex"], 0)
        self.assertEqual(d["flex_absorbing_eq_h"], {})
        pools = self.by(su.pools_from_reading(audit_reading(n), n, forced_eq_h=d["forced_eq_h"],
                                              absorbing_eq_h=d["absorbing_eq_h"],
                                              flex_absorbing_eq_h=d["flex_absorbing_eq_h"]))
        codex = pools["codex"]
        self.assertGreater(codex["forced_pct"], 0)
        self.assertEqual(codex["projected_pct"], codex["baseline_pct"])          # forced work: in f once
        # the owner's routed orchestrator loop: in o (spread by K), not again in the projection
        owner = [dict(ts=n - H, lane="claude#b", model="claude-opus-5-5", band="R3", degraded=0, engine="s1",
                      band_window="R3", office_run=None, **tok)]
        d = su.demand_from_routes(owner, {"claude-opus-5-5": 8.0}, n)
        self.assertEqual(d["flex_absorbing_eq_h"], {})
        pools = self.by(su.pools_from_reading(audit_reading(n), n, owner_band_eq_h=d["owner_band_eq_h"],
                                              absorbing_eq_h=d["absorbing_eq_h"],
                                              flex_absorbing_eq_h=d["flex_absorbing_eq_h"]))
        self.assertGreater(pools["claude#b"]["owner_pct"], 0)
        self.assertEqual(pools["claude#b"]["projected_pct"], pools["claude#b"]["baseline_pct"])
        # flexible work on top of forced work: only the flexible part is added
        mixed = forced_only + [dict(ts=n - H, lane="codex", model="gpt-6.1-sol", band="R2", degraded=0, engine="s1", **tok)]
        d = su.demand_from_routes(mixed, {"gpt-6.1-sol": 4.0}, n)
        codex = self.by(su.pools_from_reading(audit_reading(n), n, forced_eq_h=d["forced_eq_h"],
                                              absorbing_eq_h=d["absorbing_eq_h"],
                                              flex_absorbing_eq_h=d["flex_absorbing_eq_h"]))["codex"]
        self.assertAlmostEqual(codex["projected_pct"] - codex["baseline_pct"],
                               d["flex_absorbing_eq_h"]["codex"] * codex["H"] / codex["K"], places=1)

    def test_owner_band_sessions_spread_over_the_subscription_pools_by_K(self):
        pools = self.by(su.pools_from_reading(audit_reading(self.now), self.now, owner_band_eq_h=3.6))
        # 3.6 $-eq/h over K 12.5 + 12.5 + 11 = 36: 0.1 % per hour on each, the grant none
        self.assertAlmostEqual(pools["claude#b"]["owner_pct"], 0.1 * 30, places=2)
        self.assertAlmostEqual(pools["codex"]["owner_pct"], 0.1 * 35, places=2)
        self.assertAlmostEqual(pools["claude"]["owner_pct"], 0.1 * 157, places=2)
        self.assertEqual(pools["anthropic-api"]["owner_pct"], 0.0)

    def test_window_kinds_week_5h_month_and_grant(self):
        n = self.now
        reading = {"lanes": {
            "claude": {"windows": [wk(40, 100, n), {"window": "5-hour session", "pool": "all", "used_pct": 96.0,
                                                     "reset_epoch": n + 2 * H}]},
            "codex": {"windows": [wk(10, 80, n, "week"), {"window": "5-hour", "pool": "all", "used_pct": 50.0,
                                                          "reset_epoch": n + H}]},
            "cursor": {"windows": [{"window": "month (Cursor models: Grok, Composer, Auto)", "pool": "cursor-models",
                                    "used_pct": 3.0, "reset_epoch": n + 20 * 24 * H}]},
            "anthropic-api": {"budget_usd": 100.0,
                              "windows": [{"window": "grant", "used_pct": 50.0, "reset_epoch": n + 49 * H}]}}}
        pools = self.by(su.pools_from_reading(reading, n))
        self.assertEqual(pools["claude"]["kind"], "week")
        self.assertTrue(pools["claude"]["gate"]["gated"])                  # a 5-hour window at ≥ 95 %: a gate
        self.assertEqual(pools["claude"]["window"], "week (all models)")   # never the target window
        self.assertFalse(pools["codex"]["gate"]["gated"])
        m = pools["cursor:cursor-models"]
        self.assertEqual((m["kind"], m["H"]), ("month", 479.0))
        self.assertIsNone(m["K"])                                         # no prior, nothing learned: unsized
        self.assertNotIn("baseline_pct", m)
        g = pools["anthropic-api"]
        self.assertEqual(g["kind"], "grant")
        self.assertAlmostEqual(g["K"], 0.95)                               # $95 stop line (before stop_line_usd)
        self.assertEqual(g["H"], 48.0)

    def test_binding_window_is_the_least_headroom(self):
        n = self.now
        reading = {"lanes": {"codex": {"windows": [wk(10, 80, n, "week"), wk(30, 300, n, "month")]}}}
        p = self.by(su.pools_from_reading(reading, n))["codex"]
        self.assertEqual((p["window"], p["used_pct"]), ("month", 30.0))

    def test_stale_failed_and_other_login_readings_are_excluded(self):
        n = self.now
        r = audit_reading(n)
        # #170 stage 3: the `freshness` callback became `state` (the reading_state contract); not held, the two
        # exclusions are as before
        fresh = {"claude": (False, False), "codex": (False, True)}
        state = lambda lane, v: dict(zip(("fresh", "failed"), fresh.get(lane, (True, False))), held=False,
                                     age_s=0.0, fetched_at=n, spent_hold=False)
        pools = self.by(su.pools_from_reading(r, n, state=state, other_login={"claude#b"}))
        self.assertEqual(pools["claude"]["excluded"], "stale reading")
        self.assertEqual(pools["codex"]["excluded"], "last reading failed")
        self.assertEqual(pools["claude#b"]["excluded"], "reading is for another login")
        self.assertIsNone(pools["anthropic-api"]["excluded"])
        r["lanes"]["codex"]["windows"][0]["stale"] = True
        p = self.by(su.pools_from_reading(r, n))["codex"]
        self.assertEqual(p["excluded"], "window carried forward from an earlier read")

    def test_reading_from_before_the_reset_is_excluded(self):
        n = self.now
        r = {"lanes": {"codex": {"windows": [wk(80, -2, n, "week")]}}}
        self.assertEqual(self.by(su.pools_from_reading(r, n))["codex"]["excluded"], "reading is from before the reset")


class PoolSize(unittest.TestCase):
    def k(self, lane, ucs, sub="all", cfg=None):
        return su.pool_size(lane, sub, {}, ucs, cfg or {})

    def test_owner_prior_by_default(self):
        self.assertEqual(self.k("claude#b", {}), {"K": 12.5, "source": "prior", "confidence": "owner prior"})
        self.assertEqual(self.k("codex", {})["K"], 11.0)

    def test_table_overrides_prior(self):
        self.assertEqual(self.k("codex", {}, cfg={"k_prior_eq_per_pct": {"codex:all": 16}})["K"], 16)

    def test_lower_bound_learned_only_when_above_the_prior(self):
        self.assertEqual(self.k("codex", {"codex:all": {"eq_per_pct": 9.2, "lower_bound": True}})["K"], 11.0)
        got = self.k("codex", {"codex:all": {"eq_per_pct": 14.0, "lower_bound": True}})
        self.assertEqual((got["K"], got["source"]), (14.0, "learned"))

    def test_confident_learned_value_wins(self):
        got = self.k("claude#b", {"claude#b:all": {"eq_per_pct": 10.0, "lower_bound": False, "confidence": "rough"}})
        self.assertEqual((got["K"], got["source"]), (10.0, "learned"))
        weak = self.k("claude#b", {"claude#b:all": {"eq_per_pct": 10.0, "lower_bound": False, "confidence": "weak"}})
        self.assertEqual(weak["K"], 12.5)

    def test_account_falls_back_to_the_vendor_record(self):
        got = self.k("claude#b", {"claude:all": {"eq_per_pct": 20.0, "lower_bound": True}})
        self.assertEqual(got["K"], 20.0)

    def test_grant_has_no_estimate(self):
        self.assertEqual(su.pool_size("anthropic-api", "all", {"stop_line_usd": 190.0}, {}, {})["K"], 1.9)
        self.assertIsNone(su.pool_size("anthropic-api", "all", {}, {}, {})["K"])

    def test_floor_constant_matches_the_provider(self):
        from cortados_router.provider import floor
        self.assertEqual(su.STOP_HOURS_BEFORE_RESET, floor.STOP_HOURS_BEFORE_RESET)


class MeasuredInputs(unittest.TestCase):
    now = 1_800_000_000.0

    def test_eq_usd(self):
        w = su.weighted_tokens(1000, 200, 10_000, 400)        # 1000 + 1000 + 1000 + 500
        self.assertEqual(w, 3500.0)
        self.assertAlmostEqual(su.eq_usd(8.0, 1e6), 4.0)       # Opus 5.5: $8 blended → $4 per 1M weighted
        self.assertIsNone(su.eq_usd(None, 1e6))

    def test_owner_direct_rate_is_the_unexplained_move(self):
        n = self.now
        hist = [(n - 10 * H + i * H, "claude", "week (all models)", 20.0 + i) for i in range(11)]   # +10 % in 10 h
        ledger = [(n - 5 * H, "claude", 25.0)]                 # $25 at K 12.5 = 2 % explained
        self.assertEqual(su.owner_direct_rates(hist, ledger, {"claude": 12.5}, n), {"claude": 0.8})

    def test_owner_rate_counts_the_current_window_only(self):
        n = self.now
        # B4: once it holds a full day of readings (tests.test_scarcity_v2_blockers: the carry before that)
        hist = [(n - 40 * H, "codex", "week", 90.0), (n - 32 * H, "codex", "week", 95.0),
                (n - 30 * H, "codex", "week", 1.0), (n, "codex", "week", 16.0)]
        self.assertEqual(su.owner_direct_rates(hist, [], {"codex": 11.0}, n), {"codex": 0.5})

    def test_owner_rate_needs_a_span_and_a_size(self):
        n = self.now
        hist = [(n - 2 * H, "claude", "w", 1.0), (n, "claude", "w", 5.0)]
        self.assertEqual(su.owner_direct_rates(hist, [], {"claude": 12.5}, n), {})
        self.assertEqual(su.owner_direct_rates(hist, [], {}, n, min_span_h=1), {})

    def test_demand_classification(self):
        n = self.now
        tok = {"tok_input": 1_000_000, "tok_output": 0, "tok_cache_read": 0, "tok_cache_write": 0}
        rows = [dict(ts=n - H, lane="claude#b", model="claude-opus-5-5", band="R3", degraded=0, engine="s1", **tok),
                dict(ts=n - H, lane="codex", model="gpt-6.1-sol", band="R2", degraded=1, engine="s1", **tok),
                dict(ts=n - H, lane="codex", model="gpt-6.1-sol", band="pin", degraded=0, engine="pin", **tok),
                dict(ts=n - H, lane="claude", model="claude-sonnet-5", band="pin", degraded=0, engine="pin", **tok),
                dict(ts=n - H, lane="claude", model="claude-opus-5-5", band="R3", degraded=0, engine="s1",
                     band_window="R3", office_run=None, **tok),
                dict(ts=n - H, lane="codex", model="gpt-x-unknown", band="R2", degraded=0, engine="s1", **tok),
                dict(ts=n - 30 * H, lane="codex", model="gpt-6.1-sol", band="R2", degraded=0, engine="s1", **tok),
                dict(ts=n - H, lane="local", model="q", band="R0", degraded=0, engine="s1", **tok)]
        prices = {"claude-opus-5-5": 8.0, "gpt-6.1-sol": 4.0, "claude-sonnet-5": 4.0}
        d = su.demand_from_routes(rows, prices, n)
        self.assertAlmostEqual(d["flex_eq_h"], (4.0 + 2.0) / 24, places=4)   # the routed Opus call + the Claude pin
        self.assertAlmostEqual(d["owner_band_eq_h"], 4.0 / 24, places=4)
        self.assertAlmostEqual(d["forced_eq_h"]["codex"], (2.0 + 2.0) / 24, places=4)   # degraded + the Codex pin
        self.assertAlmostEqual(d["absorbing_eq_h"]["claude"], 6.0 / 24, places=4)
        self.assertAlmostEqual(d["flex_absorbing_eq_h"]["claude"], 2.0 / 24, places=4)   # the pin; not the owner's loop
        self.assertAlmostEqual(d["flex_absorbing_eq_h"]["claude#b"], 4.0 / 24, places=4)
        self.assertNotIn("codex", d["flex_absorbing_eq_h"])                           # degraded + Codex pin: forced
        self.assertEqual((d["rows"], d["unpriced"]), (6, 1))

    def test_inputs_read_a_home_read_only_and_cache(self):
        home = Path(tempfile.mkdtemp(prefix="su-home-"))
        n = (time.time() // 300) * 300 + 10                    # early in a 5-minute tick: n + 1 stays inside it
        c = sqlite3.connect(home / "router.db")
        c.execute("CREATE TABLE routes (turn_id TEXT, ts REAL, lane TEXT, model TEXT, band TEXT, degraded INTEGER, "
                  "engine TEXT, tok_input INTEGER, tok_output INTEGER, tok_cache_read INTEGER, tok_cache_write INTEGER)")
        c.execute("INSERT INTO routes VALUES ('t', ?, 'codex', 'gpt-6.1-sol', 'R2', 0, 's1', 2400000, 0, 0, 0)", (n - H,))
        c.commit(); c.close()
        u = sqlite3.connect(home / "usage.db")
        u.execute("CREATE TABLE usage (ts REAL, runtime TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, "
                  "cache_read_tokens INTEGER, cache_write_tokens INTEGER, lane TEXT)")
        u.execute("INSERT INTO usage VALUES (?, 'codex', 'gpt-6.1-sol', 5500000, 0, 0, 0, 'codex')", (n - 3 * H,))
        u.commit(); u.close()
        with open(home / "scarcity-history.jsonl", "w") as f:
            for i in range(9):
                f.write(json.dumps({"ts": n - 8 * H + i * H, "lanes": {"codex": {"windows": [["week", 10.0 + i, 50.0]],
                                                                                 }}}) + "\n")
        reading = {"lanes": {"codex": {"windows": [wk(18, 30, n, "week")]}}}
        prices = {"gpt-6.1-sol": 4.0}
        got = su.inputs(home, reading, prices, {}, {}, n)
        self.assertEqual(got["errors"], [])
        self.assertAlmostEqual(got["demand"]["flex_eq_h"], 4.8 / 24)
        # moved 8 % in 8 h; the ledger explains $11 / 11 = 1 % → 7 % / 8 h
        self.assertAlmostEqual(got["owner_pct_h"]["codex"], 0.875)
        # cached for the tick: the same answer without reading again, even after another route is logged (router.db
        # changes with every route; re-reading it on every decision is what the tick avoids)
        c = sqlite3.connect(home / "router.db")
        c.execute("INSERT INTO routes VALUES ('t2', ?, 'codex', 'gpt-6.1-sol', 'R2', 0, 's1', 2400000, 0, 0, 0)", (n,))
        c.commit(); c.close()
        with mock.patch.object(su, "_routes_rows", side_effect=AssertionError("re-read")):
            self.assertIs(su.inputs(home, reading, prices, {}, {}, n + 1), got)
        # the next tick reads again
        later = su.inputs(home, reading, prices, {}, {}, n + 301)
        self.assertIsNot(later, got)

    def test_inputs_never_raise(self):
        home = Path(tempfile.mkdtemp(prefix="su-home-"))
        (home / "router.db").write_text("not a database")
        got = su.inputs(home, {"lanes": {}}, {}, {}, {}, time.time())
        self.assertEqual(got["errors"], ["routes: DatabaseError"])
        self.assertEqual(got["demand"]["flex_eq_h"], 0.0)

    def test_prices_from_scores(self):
        ms = {"models": [{"family": "f", "price_1m_blended_usd": 8.0, "reach": [{"model": "m1"}, {"model": "m2"}]},
                         {"family": "g", "price_1m_blended_usd": None, "reach": [{"model": "m3"}]}]}
        self.assertEqual(su.prices_from_scores(ms), {"f": 8.0, "m1": 8.0, "m2": 8.0})


class UnitCostEq(unittest.TestCase):
    def test_learn_adds_eq_per_pct_and_keeps_tokens_per_pct(self):
        from cortados_router import unitcost
        home = Path(tempfile.mkdtemp(prefix="su-uc-"))
        n = time.time()
        with open(home / "scarcity-history.jsonl", "w") as f:
            for i, used in enumerate((10.0, 12.0, 14.0)):
                f.write(json.dumps({"ts": n - 3 * H + i * H, "lanes": {"codex": {"windows": [["week", used]]}}}) + "\n")
        u = sqlite3.connect(home / "usage.db")
        u.execute("CREATE TABLE usage (ts REAL, runtime TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, "
                  "cache_read_tokens INTEGER, cache_write_tokens INTEGER, lane TEXT)")
        for k in (1, 2):
            u.execute("INSERT INTO usage VALUES (?, 'codex', 'gpt-6.1-sol', 11000000, 0, 0, 0, 'codex')",
                      (n - 3 * H + k * H - 60,))
        u.commit(); u.close()
        with mock.patch.object(unitcost, "STATE", home), mock.patch.object(unitcost, "OUT", home / "unit-cost.json"), \
                mock.patch.object(su, "load_prices", return_value={"gpt-6.1-sol": 4.0}):
            out = unitcost.learn()
        rec = out["codex:all"]
        self.assertEqual(rec["tokens_per_pct"], 5_500_000)                  # unchanged meaning
        self.assertEqual(rec["eq_per_pct"], 11.0)                           # $22 over 2 %
        self.assertTrue(rec["lower_bound"])
        self.assertEqual(rec["eq_unpriced_rows"], 0)


if __name__ == "__main__":
    unittest.main()
