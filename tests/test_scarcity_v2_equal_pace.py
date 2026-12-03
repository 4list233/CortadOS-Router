"""Scarcity v2 → equal pace, stage 3 (#170; docs/SCARCITY-V2-EQUAL-PACE-PLAN.md "Stage 3" and its review round 1
corrections; docs/SCARCITY-V2.md "Equal pace"): the uniform cap, the Cursor / Antigravity / local pools, the least-over
fallback, the controller never picking an excluded route, and each decision's reading age. Fakes and throwaway homes
only: no vendor CLI, no network, no live ~/.cortados."""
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

from cortados_router import scarcity_v2 as sv2
from cortados_router import standard_usage as su
from cortados_router.provider import local_lane
from tests.test_routing_underuse_143 import MS, SERVED, WITH_API, core, dec, model
from tests.test_scarcity_v2 import TABLE, ShadowBase, audit_pools, split, table_with
from tests.test_standard_usage import LOCAL_REPORT, audit_reading, equal_pace_reading, wk

H = 3600.0
NOW = 1_800_000_000.0
CFG = core.scarcity_v2_cfg(TABLE)          # the checked-in table's selection.scarcity_v2 (v25)


def by(pools):
    return {p["pool"]: p for p in pools}


def reading(now, **used):
    """One week window per lane at `used` % (lane=used), resetting in 50 h; lane names with '#' via claude_b."""
    lanes = {}
    for lane, u in used.items():
        lane = lane.replace("_b", "#b")
        name = "week" if lane == "codex" else "week (all models)"
        lanes[lane] = {"fetched_at": now, "windows": [wk(u, 50, now, name)]}
    return {"lanes": lanes}


def local(**kw):
    return lambda: [dict(LOCAL_REPORT, **kw)]


class HeldWiring(ShadowBase):
    def test_core_plans_held_readings_until_their_reset(self):
        v = core._sc_mod.lanes["claude"]
        v.update(error="probe failed", tried_at=self.now, fetched_at=self.now - 7200)
        pools, _ = core.standard_usage_pools(self.now)
        p = by(pools)["claude"]
        self.assertTrue(p["held"])
        self.assertIsNone(p["excluded"])
        self.assertEqual(p["age_s"], 7200)

    def test_each_pool_uses_its_own_binding_reset(self):
        v = core._sc_mod.lanes["claude"]
        v.update(error="probe failed", tried_at=self.now, fetched_at=self.now - 7200)
        # General hold expired; the independent Fable week has not reset.
        v["windows"][0]["reset_epoch"] = self.now - 1
        pools, _ = core.standard_usage_pools(self.now)
        self.assertIsNotNone(by(pools)["claude"]["excluded"])
        self.assertIsNone(by(pools)["claude:fable"]["excluded"])
        self.assertTrue(by(pools)["claude:fable"]["held"])

    def test_sub_pool_binding_reset_expires_hold_even_with_long_week(self):
        v = core._sc_mod.lanes["claude"]
        v.update(error="probe failed", tried_at=self.now, fetched_at=self.now - 7200)
        v["windows"].append({"pool": "fable", "window": "5-hour session", "used_pct": 100,
                             "scarcity": 1.0, "reset_epoch": self.now - 1})
        pools, _ = core.standard_usage_pools(self.now)
        self.assertIsNone(by(pools)["claude"]["excluded"])
        self.assertIsNotNone(by(pools)["claude:fable"]["excluded"])


class Cap(unittest.TestCase):
    def test_cap_is_uniform_and_ignores_owner_use(self):
        self.assertEqual(sv2.cap_of({"owner_pct": 61, "K_source": "prior"}), 95.0)
        self.assertEqual(sv2.cap_of({"owner_pct": 61, "K_source": "prior"}, CFG), 95.0)
        self.assertEqual(sv2.cap_of({"owner_pct": 61, "spend_down": True}), 100.0)
        self.assertEqual(sv2.cap_of({"owner_pct": 61, "K_source": "learned", "K_confidence": "weak"}), 85.0)
        self.assertEqual(sv2.cap_of({"K_source": "plan", "K_confidence": "plan"}), 95.0)     # E-F: plan is confident
        self.assertIn("plan", sv2.CONFIDENT_K_SOURCES)
        self.assertFalse(hasattr(sv2, "RESERVE_OWNER_FACTOR"))
        self.assertEqual(sv2.CAP_PCT, 95.0)

    def test_checked_in_table_keeps_v25s_the_uniform_cap(self):
        self.assertGreaterEqual(TABLE["version"], 25)
        self.assertEqual(CFG["cap_pct"], 95)
        self.assertNotIn("reserve_base_pct", CFG)
        self.assertNotIn("reserve_owner_factor", CFG)
        self.assertEqual(CFG["k_plan_included_usd"], {"cursor": 20})
        self.assertNotIn("antigravity:gemini", CFG["k_prior_eq_per_pct"])               # E3: no guessed prior
        self.assertEqual(CFG["local_capacity"], {"enabled": True, "overflow_only": True})
        self.assertIs(CFG["enabled"], False)
        self.assertIn("#170", json.dumps(TABLE.get("updated_by")) + CFG["_doc"])

    def test_section_3_4_under_equal_pace(self):
        # §3.4's inputs (A: the owner's 0.39 %/h; Codex: $3/h degraded) with enough demand to lift L above A's
        # baseline: under the reserve A's cap was 64 % < f_A 86 %, so A took nothing at any demand; now its cap is 95.
        a = sv2.allocate(audit_pools(NOW), 46.0)
        p = a["pools"]
        self.assertEqual(p["claude"]["cap"], 95.0)
        self.assertGreater(a["L"], p["claude"]["f"])
        self.assertGreater(p["claude"]["rate_eq_h"], 0.0)
        for pid in ("claude", "claude#b", "codex"):
            want = a["L"] if p[pid]["f"] < a["L"] else p[pid]["f"]
            self.assertAlmostEqual(p[pid]["F"], min(want, p[pid]["cap"]), delta=0.01)
        self.assertAlmostEqual(sum(x["rate_eq_h"] for x in p.values()), 46.0, places=2)

    def test_owner_use_raises_the_baseline_not_the_cap(self):
        lo = sv2.allocate(su.pools_from_reading(audit_reading(NOW), NOW, owner_pct_h={"claude": 0.1},
                                                forced_eq_h={"codex": 3.0}), 46.0)["pools"]["claude"]
        hi = sv2.allocate(su.pools_from_reading(audit_reading(NOW), NOW, owner_pct_h={"claude": 0.39},
                                                forced_eq_h={"codex": 3.0}), 46.0)["pools"]["claude"]
        self.assertGreater(hi["f"], lo["f"])
        self.assertLess(hi["rate_eq_h"], lo["rate_eq_h"])
        self.assertEqual(hi["cap"], lo["cap"])


class Fallback(unittest.TestCase):
    BASE = {"claude": 4.0, "claude#b": 4.0, "codex": 4.0}

    def test_all_zero_picks_least_over_its_cap(self):
        a = sv2.allocate(su.pools_from_reading(reading(NOW, claude=97, claude_b=96, codex=99), NOW), 5.0)
        self.assertEqual({x["rate_eq_h"] for x in a["pools"].values()}, {0.0})
        for i in range(30):
            got = sv2.pick(self.BASE, f"k{i}", a, split)
            self.assertEqual(got["pool"], "claude#b")
            self.assertIn("least over its cap", got["why"])
            self.assertEqual(got.get("over_by"), 1.0)
        tie = sv2.allocate(su.pools_from_reading(reading(NOW, claude=96, claude_b=96, codex=99), NOW), 0.0)
        picks = {sv2.pick(self.BASE, f"t{i}", tie, split)["pool"] for i in range(40)}
        self.assertEqual(picks, {"claude", "claude#b"})                      # by the hash, never configured order

    def test_flex_zero_picks_a_subscription_pool_not_local(self):
        # Review round 1, E-A: with no forecast demand every rate is 0 although the pools have room: the pick is the
        # subscription pool with the most room, never local (local is the overflow sink only).
        pools = su.pools_from_reading(reading(NOW, claude_b=40, codex=30), NOW, local=local())
        a = sv2.allocate(pools, 0.0)
        self.assertEqual(a["overflow_eq_h"], 0.0)
        self.assertIn("local:pro", a["pools"])
        for i in range(30):
            got = sv2.pick({"claude#b": 4.0, "codex": 4.0, "local:pro": 0.2}, f"z{i}", a, split)
            self.assertEqual(got["pool"], "codex")
            self.assertIn("most room under its cap", got["why"])

    def test_overflow_goes_to_local_capacity_then_least_over(self):
        cap_eq_h = 2 * 40 * 3600 / 1e6 * 0.2 / 2                             # (limit − inflight) × tok/s × 3600 × $/1M ÷ 2
        pools = su.pools_from_reading(reading(NOW, claude_b=94, codex=94.5), NOW, local=local())
        lp = by(pools)["local:pro"]
        self.assertEqual((lp["kind"], lp["plannable"], lp["excluded"]), ("capacity", True, None))
        self.assertAlmostEqual(lp["capacity_eq_h"], cap_eq_h, places=6)
        a = sv2.allocate(pools, 100.0)
        self.assertGreater(a["overflow_eq_h"], 0.0)
        loc = a["pools"]["local:pro"]
        self.assertEqual(loc["kind"], "capacity")
        self.assertAlmostEqual(loc["rate_eq_h"], min(cap_eq_h, a["overflow_eq_h"]), places=4)
        # every subscription pool over its cap and nothing left to absorb: an open local pool with capacity first
        over = su.pools_from_reading(reading(NOW, claude_b=97, codex=96), NOW, local=local())
        a0 = sv2.allocate(over, 0.0)
        got = sv2.pick({"claude#b": 4.0, "codex": 4.0, "local:pro": 0.2}, "o1", a0, split)
        self.assertEqual(got["pool"], "local:pro")
        self.assertIn("overflow: local capacity", got["why"])
        # a full node (inflight == limit: capacity 0) is not: the least over its cap is
        full = sv2.allocate(su.pools_from_reading(reading(NOW, claude_b=97, codex=96), NOW, local=local(inflight=2)), 0.0)
        self.assertEqual(full["pools"]["local:pro"]["capacity_eq_h"], 0.0)
        got = sv2.pick({"claude#b": 4.0, "codex": 4.0, "local:pro": 0.2}, "o1", full, split)
        self.assertEqual(got["pool"], "codex")
        self.assertIn("least over its cap", got["why"])

    def test_local_is_not_offered_below_the_caps(self):
        a = sv2.allocate(su.pools_from_reading(reading(NOW, claude_b=40, codex=30), NOW, local=local()), 5.0)
        self.assertEqual(a["overflow_eq_h"], 0.0)
        self.assertEqual(a["pools"]["local:pro"]["rate_eq_h"], 0.0)
        got = sv2.pick({"claude#b": 4.0, "codex": 4.0, "local:pro": 0.2}, "k", a, split)
        self.assertEqual(got["weights"]["local:pro"], 0.0)
        self.assertNotEqual(got["pool"], "local:pro")

    def test_unsized_local_node_is_not_planned(self):
        for kw in ({"tokens_per_s": None}, {"price": None}, {"limit": None}, {"age_s": 10_000.0}):
            p = by(su.pools_from_reading(reading(NOW, codex=30), NOW, local=local(**kw)))["local:pro"]
            self.assertIsNotNone(p["excluded"], kw)
            a = sv2.allocate([p], 1.0)
            self.assertNotIn("local:pro", a["pools"])
            self.assertIn("local:pro", a["excluded"])

    def test_never_none_while_an_open_planned_pool_qualifies(self):
        for used in ((10, 20), (97, 99), (40, 99)):
            for flex in (0.0, 3.0, 500.0):
                a = sv2.allocate(su.pools_from_reading(reading(NOW, claude_b=used[0], codex=used[1]), NOW), flex)
                for i in range(10):
                    self.assertIsNotNone(sv2.pick({"claude#b": 4.0, "codex": 4.0}, f"n{i}", a, split)["pool"])


class LocalGateReportsTokensPerSecond(unittest.TestCase):
    """core.local_gate_reports (#170 review round 2, finding 1): tokens_per_s is the matching deployment's
    `measured_tokens_per_second` (docs/SCARCITY-V2-EQUAL-PACE-PLAN.md "Local": "the deployment's
    measured_tokens_per_second, else the model's catalogue tokens_per_s") before the catalogue's, per node + model."""

    NODE = {"node": "pro", "models": [{"id": "qwen3.8-27b-heretic:q4"}]}

    def setUp(self):
        self._keep = (core._sc_mod, core.model_scores)
        self.addCleanup(lambda: setattr(core, "_sc_mod", self._keep[0]))
        self.addCleanup(lambda: setattr(core, "model_scores", self._keep[1]))
        p = mock.patch.object(local_lane, "nodes", return_value=[self.NODE])
        p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(local_lane, "gate_report", return_value={"limit": 2, "inflight": 0})
        p.start(); self.addCleanup(p.stop)

    def catalogue(self, **kw):
        core.model_scores = lambda: {"models": [],
                                     "local_models": [{"local_id": "qwen3.8-27b-heretic:q4",
                                                       "price_1m_blended_usd": 0.2, **kw}]}

    def deployments(self, dep):
        core._sc_mod = mock.Mock(lane_scarcity=mock.Mock(return_value={"local": {"deployments": dep}}))

    def test_deployment_measured_only_sizes_the_node(self):
        # the catalogue gives a price but no throughput; the deployment's measurement alone sizes the pool.
        self.catalogue()
        self.deployments({"qwen3.8-27b-heretic:q4": {"nodes": ["pro"], "measured_tokens_per_second": 55.0}})
        out = core.local_gate_reports()
        self.assertEqual(out, [{"node": "pro", "limit": 2, "inflight": 0, "tokens_per_s": 55.0, "price": 0.2,
                                "age_s": None}])

    def test_deployment_wins_over_the_catalogue(self):
        # both the catalogue and the deployment carry a measurement: the deployment's wins.
        self.catalogue(measured_tokens_per_second=40.0)
        self.deployments({"qwen3.8-27b-heretic:q4": {"nodes": ["pro"], "measured_tokens_per_second": 70.0}})
        out = core.local_gate_reports()
        self.assertEqual(out[0]["tokens_per_s"], 70.0)

    def test_neither_leaves_the_node_unsized(self):
        self.catalogue()
        self.deployments({})
        out = core.local_gate_reports()
        self.assertIsNone(out[0]["tokens_per_s"])

    def test_catalogue_alone_still_sizes_the_node(self):
        # no deployment entry for this node/model: the fallback still works.
        self.catalogue(measured_tokens_per_second=33.0)
        self.deployments({})
        out = core.local_gate_reports()
        self.assertEqual(out[0]["tokens_per_s"], 33.0)

    def test_a_deployment_naming_a_different_node_is_not_used(self):
        # the deployment exists for this model but this node is not one of its members: the catalogue still wins.
        self.catalogue(measured_tokens_per_second=33.0)
        self.deployments({"qwen3.8-27b-heretic:q4": {"nodes": ["studio"], "measured_tokens_per_second": 70.0}})
        out = core.local_gate_reports()
        self.assertEqual(out[0]["tokens_per_s"], 33.0)

    def test_integration_through_pools_from_reading(self):
        # (d) not an injected capacity report: the real core.local_gate_reports, through standard_usage.capacity_pool,
        # sizes local:pro from the deployment's measured_tokens_per_second.
        self.catalogue()
        self.deployments({"qwen3.8-27b-heretic:q4": {"nodes": ["pro"], "measured_tokens_per_second": 55.0}})
        p = mock.patch.object(local_lane, "_gate_reports", {"pro": (time.monotonic(), {})})
        p.start(); self.addCleanup(p.stop)
        pools = su.pools_from_reading(reading(NOW, codex=30), NOW, local=core.local_gate_reports)
        loc = by(pools)["local:pro"]
        self.assertIsNone(loc["excluded"], loc)
        self.assertAlmostEqual(loc["capacity_eq_h"], 2 * 55.0 * 3600 / 1e6 * 0.2 / 2, places=6)


class NewPools(unittest.TestCase):
    def test_cursor_is_one_pool_sized_by_its_included_dollars(self):
        pools = by(su.pools_from_reading(equal_pace_reading(NOW), NOW, cfg=CFG))
        c = pools["cursor"]
        self.assertEqual((c["lane"], c["sub"], c["kind"], c["K_source"]), ("cursor", "all", "month", "plan"))
        self.assertAlmostEqual(c["K"], 0.20)
        self.assertTrue(c["plannable"])
        self.assertEqual(c["used_pct"], 1.0)
        self.assertFalse(pools["cursor:cursor-models"]["plannable"])
        self.assertFalse(pools["cursor:other-models"]["plannable"])
        self.assertEqual(su.pool_key("cursor", "info"), "cursor")
        a = sv2.allocate(list(pools.values()), 9.0, CFG)
        self.assertEqual(a["pools"]["cursor"]["cap"], 95.0)                    # no unsized penalty
        self.assertEqual(su.route_pool("cursor", "cursor-models", a["pools"]), "cursor")
        self.assertEqual(su.route_pool("cursor", "other-models", a["pools"]), "cursor")
        # the promotion is confined to standard_usage: scarcity keeps excluding `info`
        from cortados_router import scarcity
        self.assertIsNone(scarcity.pool_for("claude", "x", ["info"]))

    def test_antigravity_plans_two_pools_without_an_all_window(self):
        pools = by(su.pools_from_reading(equal_pace_reading(NOW), NOW, cfg=CFG))
        g, c = pools["antigravity:gemini"], pools["antigravity:claude-gpt"]
        self.assertTrue(g["plannable"] and c["plannable"])
        self.assertEqual((g["window"], c["window"]), ("week (gemini)", "week (claude-gpt)"))
        self.assertNotEqual(g["H"], c["H"])
        self.assertEqual((g["gate"]["window"], c["gate"]["window"]), ("5-hour (gemini)", "5-hour (claude-gpt)"))
        self.assertIsNone(g["K"])                                              # E3: no prior → unsized
        a = sv2.allocate(list(pools.values()), 9.0, CFG)
        self.assertEqual(a["excluded"]["antigravity:gemini"], "unsized")
        self.assertEqual(a["excluded"]["antigravity:claude-gpt"], "unsized")
        self.assertNotIn("antigravity:gemini", a["pools"])
        # with an owner prior they are planned, each on its own week
        cfg = {**CFG, "k_prior_eq_per_pct": {**CFG["k_prior_eq_per_pct"], "antigravity:gemini": 2.0,
                                             "antigravity:claude-gpt": 3.0}}
        a = sv2.allocate(su.pools_from_reading(equal_pace_reading(NOW), NOW, cfg=cfg), 9.0, cfg)
        self.assertIn("antigravity:gemini", a["pools"])
        self.assertIn("antigravity:claude-gpt", a["pools"])

    def test_five_hour_gate_is_per_antigravity_pool(self):
        r = equal_pace_reading(NOW)
        r["lanes"]["antigravity"]["windows"][1]["used_pct"] = 96.0              # gemini's five-hour
        pools = by(su.pools_from_reading(r, NOW, cfg=CFG))
        self.assertTrue(pools["antigravity:gemini"]["gate"]["gated"])
        self.assertFalse(pools["antigravity:claude-gpt"]["gate"]["gated"])
        gates = su.gated_lanes(list(pools.values()), NOW)
        self.assertEqual(gates, {"antigravity:gemini": NOW + 3 * H})
        # an account's general five-hour gate still holds for its sub-pools too
        r = audit_reading(NOW)
        r["lanes"]["claude#b"]["windows"].append(wk(97, 1, NOW, "5-hour session"))
        gates = su.gated_lanes(su.pools_from_reading(r, NOW), NOW)
        self.assertIn("claude#b", gates)
        self.assertIn("claude#b:fable", gates)
        self.assertNotIn("claude", gates)

    def test_held_reading_is_planned_and_marked(self):
        def state(kind):
            def f(lane, v):
                if lane != "codex":
                    return {"fresh": True, "failed": False, "held": False, "age_s": 60.0, "fetched_at": NOW - 60,
                            "spent_hold": False}
                return {"held": {"fresh": False, "failed": True, "held": True, "age_s": 1200.0,
                                 "fetched_at": NOW - 1200, "spent_hold": False},
                        "failed": {"fresh": False, "failed": True, "held": False, "age_s": 14400.0,
                                   "fetched_at": NOW - 14400, "spent_hold": False},
                        "stale": {"fresh": False, "failed": False, "held": False, "age_s": 14400.0,
                                  "fetched_at": NOW - 14400, "spent_hold": False}}[kind]
            return f
        p = by(su.pools_from_reading(audit_reading(NOW), NOW, state=state("held")))
        self.assertIsNone(p["codex"]["excluded"])
        self.assertTrue(p["codex"]["held"])
        self.assertEqual(p["codex"]["age_s"], 1200.0)
        self.assertFalse(p["claude"]["held"])
        self.assertEqual(p["claude"]["age_s"], 60.0)
        a = sv2.allocate(list(p.values()), 9.0)
        self.assertIn("codex", a["pools"])
        self.assertTrue(a["pools"]["codex"]["held"])
        self.assertEqual(a["pools"]["codex"]["age_s"], 1200.0)
        self.assertEqual(by(su.pools_from_reading(audit_reading(NOW), NOW, state=state("failed")))["codex"]["excluded"],
                         "last reading failed")
        self.assertEqual(by(su.pools_from_reading(audit_reading(NOW), NOW, state=state("stale")))["codex"]["excluded"],
                         "stale reading")
        # no state callback: every reading fresh, age from the lane's own fetched_at
        p = by(su.pools_from_reading(audit_reading(NOW), NOW + 30))
        self.assertEqual((p["codex"]["held"], p["codex"]["age_s"]), (False, 30.0))

    def test_local_rows_are_absorbing_only(self):
        tok = {"tok_input": 2_400_000, "tok_output": 0, "tok_cache_read": 0, "tok_cache_write": 0}
        rows = [dict(ts=NOW - H, lane="codex", model="gpt-6.1-sol", band="R2", degraded=0, engine="s1", **tok)]
        prices = {"gpt-6.1-sol": 4.0, "qwen": 0.2}
        base = su.demand_from_routes(rows, prices, NOW)
        rows += [dict(ts=NOW - H, lane="local-pro", model="qwen", band="R0", degraded=0, engine="s1", **tok),
                 dict(ts=NOW - H, lane="local-pro", model="qwen", band="R2", degraded=1, engine="s1", **tok)]
        d = su.demand_from_routes(rows, prices, NOW)
        self.assertAlmostEqual(d["absorbing_eq_h"]["local:pro"], 2 * 2.4 * 0.2 / 2 / 24, places=4)
        for k in ("flex_eq_h", "owner_band_eq_h", "forced_eq_h", "flex_absorbing_eq_h", "rows", "unpriced"):
            self.assertEqual(d[k], base[k], k)
        self.assertEqual(su.route_pool("local-pro", None, {"local:pro": {}}), "local:pro")


class Record(unittest.TestCase):
    def test_nine_pool_record_fits_shadow_max(self):
        reports = lambda: [dict(LOCAL_REPORT), dict(LOCAL_REPORT, node="studio", age_s=7.5)]
        pools = su.pools_from_reading(equal_pace_reading(NOW), NOW, cfg=CFG, local=reports,
                                      owner_pct_h={"claude": 0.39}, forced_eq_h={"codex": 3.0})
        a = sv2.allocate(pools, 9.0, CFG)
        planned_or_excluded = set(a["pools"]) | set(a["excluded"])
        self.assertEqual(planned_or_excluded, {"claude", "claude#b", "codex", "anthropic-api", "cursor",
                                               "antigravity:gemini", "antigravity:claude-gpt", "local:pro",
                                               "local:studio"})
        s = sv2.summary(a)
        self.assertIn("overflow_eq_h", s)
        pk = sv2.pick({p: 4.0 for p in a["pools"]}, "conv-9", a, split)
        rec = core._scarcity_v2_record({"alloc": s, "pick": pk, "route": {"lane": "codex", "model": "gpt-6.1-sol"},
                                        "input_errors": ["owner: ValueError"]},
                                       {"lane": "claude#b", "model": "claude-opus-5-5"})
        rec["why"] = rec["why"] + " " + "x" * 120                                # a long why, as a nine-pool split says
        pick, text = core._v2_columns(rec)
        self.assertLess(len(text), core.V2_SHADOW_MAX)
        got = json.loads(text)
        self.assertIn("alloc", got)                                              # not cut
        self.assertEqual(len(got["alloc"]["pools"]), 7)
        self.assertEqual(set(got["alloc"]["excluded"]), {"antigravity:gemini", "antigravity:claude-gpt"})
        self.assertEqual(got["alloc"]["pools"]["local:studio"][1:4], ["capacity", s["pools"]["local:studio"][2], 8])
        self.assertEqual(got["alloc"]["pools"]["codex"][3], int(NOW))           # [rate, cap, F, fetched_at, flags…]


# ------------------------------------------------------------------ inside core.resolve
AGY_MS = copy.deepcopy(MS)
AGY_MS["models"] += [model("agy-gemini-x", "agy-gemini-x", 60.0, {"code": 60.0, "planning": 60.0}, "antigravity",
                           "agy-cli", False, 1.0),
                     model("agy-claude-x", "agy-claude-x", 60.0, {"code": 60.0, "planning": 60.0}, "antigravity",
                           "agy-cli", False, 1.0)]
AGY_MS["models"][-2]["reach"][0]["pool"] = "gemini"
AGY_MS["models"][-1]["reach"][0]["pool"] = "claude-gpt"
AGY_ROUTES = (("agy-cli", "agy-gemini-x"), ("agy-cli", "agy-claude-x"))


class InResolve(ShadowBase):
    def agy(self, gemini_5h=97.0):
        n = self.now
        core.model_scores = lambda: AGY_MS
        core._sc_mod.lanes["antigravity"] = {"fetched_at": n, "windows": [
            {"window": "week (gemini)", "pool": "gemini", "used_pct": 30.0, "reset_epoch": n + 100 * H},
            {"window": "5-hour (gemini)", "pool": "gemini", "used_pct": gemini_5h, "reset_epoch": n + 2 * H},
            {"window": "week (claude-gpt)", "pool": "claude-gpt", "used_pct": 10.0, "reset_epoch": n + 50 * H},
            {"window": "5-hour (claude-gpt)", "pool": "claude-gpt", "used_pct": 5.0, "reset_epoch": n + 2 * H}]}
        hl = core.lane_health()
        core.lane_health = lambda: {**hl, "antigravity": {**hl["codex"], "scarcity": -1.0}}
        cx = core._context_cfg()
        self._cx = mock.patch.object(core, "_context_cfg", return_value={
            **cx, "ceiling_tokens": {**(cx.get("ceiling_tokens") or {}), "antigravity": 200000}})
        self._cx.start()
        self.addCleanup(self._cx.stop)

    def test_five_hour_gate_is_per_antigravity_pool(self):
        # Review round 1, E-H: gates are keyed by pool id. Only gemini is planned (an owner prior for it alone) and its
        # five-hour window is at 97 %: the controller has no pick, the gemini route is taken out, and the claude-gpt
        # route on the same lane still routes the turn (keyed by lane, the gemini gate also blocked it: gate_blocked).
        self.agy()
        cfg = TABLE["selection"]["scarcity_v2"]
        t = table_with(enabled=True, shadow=True,
                       k_prior_eq_per_pct={**cfg["k_prior_eq_per_pct"], "antigravity:gemini": 2.0})
        core.table = lambda: t
        for i in range(10):
            r = self.resolve(dec(), allowed=AGY_ROUTES, split_key=f"a{i}")
            self.assertNotIn("gate_blocked", r, r["hard_rules"])
            self.assertEqual((r["chosen"]["lane"], r["chosen"]["model"]), ("antigravity", "agy-claude-x"),
                             r["hard_rules"])
            self.assertTrue(any(s["model"] == "agy-gemini-x" and "5-hour window at its limit" in s["why"]
                                for s in r["skipped"]), r["skipped"])

    def test_controller_never_picks_an_excluded_route(self):
        # x-cortados-avoid-model / exclude_models remove routes before core.resolve sees them (routing.choose): B's
        # Opus is not in allowed_routes, so the shadow pick never names it even with B's pool on the highest rate.
        allowed = tuple(p for p in WITH_API if p != ("claude-cli#b", "claude-opus-5-5"))
        hard = dec(steps=3, ambiguity=2, novelty=2, blast=2)
        seen = collections.Counter()
        for i in range(80):
            rec = self.resolve(hard, allowed=allowed, split_key=f"x{i}")["scarcity_v2"]
            if rec["pick"]:
                seen[(rec["pick"]["lane"], rec["pick"]["model"])] += 1
        self.assertNotIn(("claude#b", "claude-opus-5-5"), seen)
        self.assertTrue(seen)

    def test_reading_age_is_recorded_per_route(self):
        home = Path(tempfile.mkdtemp(prefix="sv2-age-"))
        for lane in core._sc_mod.lanes.values():
            lane["fetched_at"] = self.now - 600
        r = self.resolve(dec(), split_key="c1")
        for p in r["scarcity_v2"]["alloc"]["pools"].values():      # [rate, cap, F, fetched_at, flags…]
            self.assertAlmostEqual(p[3], self.now - 600, delta=1)
        again = self.resolve(dec(), split_key="c1")                # the record does not move with the clock
        self.assertEqual(json.dumps(again["scarcity_v2"], sort_keys=True), json.dumps(r["scarcity_v2"], sort_keys=True))
        no_reading = dict(r, chosen={**r["chosen"], "lane": "local-pro", "model": "qwen"})
        with mock.patch.object(core, "STATE", home):
            self.assertTrue(core.log_route("t1", {"session_id": "c1"}, {"engine": "t", "engine_ms": 1,
                                                                        "degraded": False}, r))
            self.assertTrue(core.log_route("t2", {"session_id": "c2"}, {"engine": "t", "engine_ms": 1,
                                                                        "degraded": False}, no_reading))
        c = sqlite3.connect(home / "router.db")
        ages = dict(c.execute("SELECT turn_id, reading_age_s FROM routes"))
        self.assertAlmostEqual(ages["t1"], 600, delta=30)
        self.assertIsNone(ages["t2"])
        # an old router.db gains the column
        old = Path(tempfile.mkdtemp(prefix="sv2-old-"))
        o = sqlite3.connect(old / "router.db")
        o.execute("CREATE TABLE routes (turn_id TEXT PRIMARY KEY, ts REAL)")
        o.commit(); o.close()
        with mock.patch.object(core, "STATE", old):
            core._db().close()
        cols = {row[1]: row[2] for row in sqlite3.connect(old / "router.db").execute("PRAGMA table_info(routes)")}
        self.assertEqual(cols.get("reading_age_s"), "REAL")

    def test_over_cap_route_says_so_in_its_rule(self):
        for lane in ("claude", "claude#b", "codex"):
            core._sc_mod.lanes[lane]["windows"][0]["used_pct"] = 97.0
        core.table = lambda: table_with(enabled=True, shadow=True)
        r = self.resolve(dec(), allowed=SERVED, split_key="ov1")             # no API grant: every pool over its cap
        self.assertTrue(any(x.startswith("scarcity v2: ") and "over its cap by" in x and x.endswith("least over)")
                            for x in r["hard_rules"]), r["hard_rules"])


def _run(cls, *names):
    result = unittest.TestResult()
    unittest.TestSuite(cls(n) for n in names).run(result)
    return result


class Invariants(unittest.TestCase):
    def test_hard_rules_unchanged(self):
        from tests.test_scarcity_v2_flag import FlagOn
        res = _run(FlagOn, "test_outward_floor_unchanged", "test_degraded_scorer_is_never_routed_by_it",
                   "test_never_below_the_requirement", "test_client_floor_respected")
        self.assertTrue(res.wasSuccessful(), res.failures + res.errors)
        self.assertEqual(res.testsRun, 4)

    def test_flag_off_routes_exactly_as_main(self):
        from tests.test_scarcity_v2_flag import FlagOff
        res = _run(FlagOff, "test_off_routes_exactly_as_without_the_block", "test_checked_in_table_has_the_flag_off")
        self.assertTrue(res.wasSuccessful(), res.failures + res.errors)
        self.assertIs(CFG["enabled"], False)


if __name__ == "__main__":
    unittest.main()
