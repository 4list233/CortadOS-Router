"""Scarcity v2 step 2 (#147, docs/SCARCITY-V2.md §3): the equal-usage controller and its shadow pick. Fakes and
throwaway homes only: no vendor CLI, no live ~/.cortados."""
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
from tests.test_routing_underuse_143 import (MS, UCS, SERVED, WITH_API, ACCOUNTS, FakeSc, core, dec, grant, health,
                                             week)
from tests.test_standard_usage import audit_reading

H = 3600.0


def split(key, weights):
    return core.split_pick(key, weights)


def audit_pools(now, **kw):
    """§3.4's pools: A with the owner's 0.39 %/h, Codex with $3/h of degraded demand."""
    return su.pools_from_reading(audit_reading(now), now, owner_pct_h={"claude": 0.39}, forced_eq_h={"codex": 3.0}, **kw)


class Allocate(unittest.TestCase):
    now = 1_800_000_000.0

    def test_section_3_4_worked_example(self):
        a = sv2.allocate(audit_pools(self.now), 9.0)
        p = a["pools"]
        self.assertAlmostEqual(p["anthropic-api"]["rate_eq_h"], 190.0 / 209, places=3)    # $0.91/h: spend-down first
        self.assertAlmostEqual(a["flex_rest_eq_h"], 9.0 - 190.0 / 209, places=3)
        self.assertEqual(p["claude"]["cap"], 95.0)                     # #170: the uniform cap, no owner reserve
        self.assertEqual(p["claude"]["rate_eq_h"], 0.0)                                    # f_A 86 % > L: nothing
        self.assertAlmostEqual(a["L"], 43.4, delta=0.2)                                    # the doc's 43.5 %
        self.assertAlmostEqual(p["claude#b"]["rate_eq_h"], 3.08, delta=0.05)
        self.assertAlmostEqual(p["codex"]["rate_eq_h"], 5.0, delta=0.05)
        self.assertAlmostEqual(p["claude#b"]["F"], a["L"], places=1)
        self.assertEqual(p["claude"]["F"], p["claude"]["f"])                                # stays at its baseline
        # the water level absorbs exactly the demand left after the grant's pace
        self.assertAlmostEqual(sum(x["rate_eq_h"] for x in p.values()), 9.0, places=3)

    def test_split_of_an_R2_code_call(self):
        a = sv2.allocate(audit_pools(self.now), 9.0)
        base = {"claude#b": 4.0, "codex": 4.0, "anthropic-api": 4.0, "claude": 4.0}
        got = collections.Counter(sv2.pick(base, f"conv-{i}", a, split)["pool"] for i in range(4000))
        share = {k: v / 4000 for k, v in got.items()}
        self.assertNotIn("claude", share)
        self.assertAlmostEqual(share["claude#b"], 0.34, delta=0.03)                       # B 34 % · Codex 56 % · API 10 %
        self.assertAlmostEqual(share["codex"], 0.555, delta=0.03)
        self.assertAlmostEqual(share["anthropic-api"], 0.10, delta=0.02)

    def test_same_conversation_same_pool(self):
        a = sv2.allocate(audit_pools(self.now), 9.0)
        base = {"claude#b": 4.0, "codex": 4.0}
        self.assertEqual({sv2.pick(base, "conv-7", a, split)["pool"] for _ in range(20)}, {sv2.pick(base, "conv-7", a, split)["pool"]})

    def test_expiry_pressure_is_one_over_hours_left(self):
        n = self.now
        def pools(h_b):
            r = {"lanes": {"claude#b": {"windows": [{"window": "week (all models)", "used_pct": 40.0, "reset_epoch": n + (h_b + 1) * H}]},
                           "codex": {"windows": [{"window": "week", "used_pct": 40.0, "reset_epoch": n + 145 * H}]}}}
            return su.pools_from_reading(r, n)
        far = sv2.allocate(pools(144), 5.0)["pools"]
        near = sv2.allocate(pools(24), 5.0)["pools"]
        # same gap, B resetting in 24 h instead of 144: B's share of the rate rises 6×-ish against Codex
        self.assertAlmostEqual(far["claude#b"]["rate_eq_h"] / far["codex"]["rate_eq_h"], 12.5 / 11, places=2)
        self.assertGreater(near["claude#b"]["rate_eq_h"] / near["codex"]["rate_eq_h"], 5 * 12.5 / 11)

    def test_K_scales_the_share(self):
        n = self.now
        r = {"lanes": {"claude#b": {"windows": [{"window": "week (all models)", "used_pct": 20.0, "reset_epoch": n + 101 * H}]},
                       "codex": {"windows": [{"window": "week", "used_pct": 20.0, "reset_epoch": n + 101 * H}]}}}
        p = sv2.allocate(su.pools_from_reading(r, n, cfg={"k_prior_eq_per_pct": {"codex:all": 25.0}}), 10.0)["pools"]
        self.assertAlmostEqual(p["codex"]["rate_eq_h"] / p["claude#b"]["rate_eq_h"], 2.0, places=3)

    def test_demand_fills_to_the_caps(self):
        a = sv2.allocate(audit_pools(self.now), 10_000.0)
        self.assertEqual(a["L"], 100.0)
        self.assertEqual(a["pools"]["claude#b"]["F"], 95.0)                                # the reserve's base, no owner
        self.assertEqual(a["pools"]["anthropic-api"]["F"], 100.0)                          # the stop line

    def test_no_demand(self):
        a = sv2.allocate(audit_pools(self.now), 0.0)
        self.assertEqual(a["L"], 0.0)
        # B1 (2026-12-03 evaluation): a pace with no demand behind it took every conversation when the demand could not
        # be read; with no demand every rate is 0 and the pool with the most room is picked.
        self.assertEqual({p["rate_eq_h"] for p in a["pools"].values()}, {0.0})

    def test_spend_down_pace_never_takes_all_demand(self):
        # B1: until 2026-12-03 this pinned the opposite (flex_rest 0, every other pool's rate 0).
        a = sv2.allocate(audit_pools(self.now), 0.5)
        self.assertAlmostEqual(a["pools"]["anthropic-api"]["rate_eq_h"], 0.25)
        self.assertAlmostEqual(a["flex_rest_eq_h"], 0.25)
        self.assertAlmostEqual(sum(p["rate_eq_h"] for p in a["pools"].values()), 0.5, places=3)

    def test_all_zero_falls_back_to_most_room(self):
        a = sv2.allocate(audit_pools(self.now), 0.0)
        got = sv2.pick({"claude#b": 4.0, "codex": 4.0, "claude": 4.0}, "k", a, split)
        self.assertEqual(got["pool"], "codex")                                             # 95 − 27.5 > 95 − 36
        self.assertIn("most room", got["why"])

    def test_all_zero_tie_is_broken_by_the_hash_not_order(self):
        n = self.now
        r = {"lanes": {l: {"windows": [{"window": "week (all models)", "used_pct": 50.0, "reset_epoch": n + 50 * H}]}
                       for l in ("claude", "claude#b")}}
        a = sv2.allocate(su.pools_from_reading(r, n), 0.0)
        picks = {sv2.pick({"claude": 4.0, "claude#b": 4.0}, f"k{i}", a, split)["pool"] for i in range(50)}
        self.assertEqual(picks, {"claude", "claude#b"})

    def test_five_hour_gate_holds_the_rate_and_skips_the_pool(self):
        r = audit_reading(self.now)
        r["lanes"]["claude#b"]["windows"].append({"window": "5-hour session", "pool": "all", "used_pct": 97.0,
                                                  "reset_epoch": self.now + H})
        a = sv2.allocate(su.pools_from_reading(r, self.now, forced_eq_h={"codex": 3.0}), 9.0)
        self.assertTrue(a["pools"]["claude#b"]["gated"])
        self.assertGreater(a["pools"]["claude#b"]["rate_eq_h"], 0)                         # held, not given away
        got = {sv2.pick({"claude#b": 4.0, "codex": 4.0}, f"k{i}", a, split)["pool"] for i in range(200)}
        self.assertEqual(got, {"codex"})

    def gated_alloc(self, flex, gated=("claude#b", "codex", "anthropic-api")):
        r = audit_reading(self.now)
        for lane in gated:
            r["lanes"][lane]["windows"].append({"window": "5-hour session", "pool": "all", "used_pct": 97.0,
                                                "reset_epoch": self.now + H})
        return sv2.allocate(su.pools_from_reading(r, self.now, forced_eq_h={"codex": 3.0}), flex)

    def test_every_qualifying_pool_gated_gives_no_pick(self):
        # Review round 1 (#147): the fallback used to reinstate gated pools (`... or pools`) and pick one of them.
        for flex in (9.0, 0.0):                                  # with demand (all weights 0 by the gate) and without
            a = self.gated_alloc(flex)
            for i in range(50):
                got = sv2.pick({"claude#b": 4.0, "codex": 4.0}, f"k{i}", a, split)
                self.assertIsNone(got["pool"])
                self.assertIn("5-hour gate", got["why"])
                self.assertEqual(set(got["weights"].values()), {0.0})

    def test_all_zero_fallback_never_picks_a_gated_pool(self):
        a = self.gated_alloc(0.0, gated=("codex",))               # codex has the most room, but it is gated
        got = {sv2.pick({"claude#b": 4.0, "codex": 4.0}, f"k{i}", a, split)["pool"] for i in range(50)}
        self.assertEqual(got, {"claude#b"})

    def test_excluded_pools_get_no_rate(self):
        pools = su.pools_from_reading(audit_reading(self.now), self.now, other_login={"claude#b"})
        a = sv2.allocate(pools, 9.0)
        self.assertNotIn("claude#b", a["pools"])
        self.assertEqual(a["excluded"]["claude#b"], "reading is for another login")
        self.assertIsNone(sv2.pick({"claude#b": 4.0}, "k", a, split))

    def test_unsized_pool_plans_ten_points_lower(self):
        p = {"pool": "x", "sub": "all", "K": 3.0, "K_source": "learned", "K_confidence": "weak", "owner_pct": 0}
        self.assertEqual(sv2.cap_of(p), 85.0)
        self.assertEqual(sv2.cap_of({**p, "K_confidence": "owner prior", "K_source": "prior"}), 95.0)

    def test_uniform_cap_replaces_the_reserve_formula(self):
        # #170 (owner 2026-12-01, docs/SCARCITY-V2.md "Equal pace"): the owner reserve 95 − 0.5 × o_p is gone; every
        # subscription pool plans to the same cap (table cap_pct), spend-down 100; reserve_base_pct is read for one
        # version as a fallback and reserve_owner_factor is ignored.
        self.assertEqual(sv2.cap_of({"owner_pct": 30.0, "K_source": "prior"}), 95.0)
        self.assertEqual(sv2.cap_of({"owner_pct": 30.0, "spend_down": True}), 100.0)
        self.assertEqual(sv2.cap_of({"owner_pct": 30.0, "K_source": "prior"}, {"cap_pct": 90}), 90.0)
        self.assertEqual(sv2.cap_of({"owner_pct": 30.0, "K_source": "prior"},
                                    {"reserve_base_pct": 90, "reserve_owner_factor": 1.0}), 90.0)
        self.assertEqual(sv2.cap_of({"K_source": "prior"}, {"cap_pct": 93, "reserve_base_pct": 90}), 93.0)

    def test_no_key_takes_the_largest_weight(self):
        a = sv2.allocate(audit_pools(self.now), 9.0)
        self.assertEqual(sv2.pick({"claude#b": 4.0, "codex": 4.0}, None, a, split)["pool"], "codex")


# ------------------------------------------------------------------ shadow inside core.resolve
TABLE = core.table()


def table_with(**v2):
    t = copy.deepcopy(TABLE)
    t["selection"]["api_pacing"] = {**t["selection"]["api_pacing"], "enabled": False}
    t["selection"]["scarcity_v2"] = {**t["selection"].get("scarcity_v2", {}), **v2}
    return t


INPUTS = {"demand": {"flex_eq_h": 9.0, "owner_band_eq_h": 0.0, "forced_eq_h": {"codex": 3.0}, "absorbing_eq_h": {},
                     "flex_absorbing_eq_h": {},
                     "rows": 0, "unpriced": 0, "hours": 24.0},
          "owner_pct_h": {"claude": 0.39}, "errors": []}


class ShadowBase(unittest.TestCase):
    """The §3.4 state behind core.resolve (fake readings, fixed measured inputs); no tests of its own, so the flag
    tests (tests/test_scarcity_v2_flag.py) can share it."""
    T_SHADOW = table_with(shadow=True)

    def setUp(self):
        self._keep = (core._sc_mod, core.model_scores, core.lane_health, core._vendor_accounts, core.table)
        core.model_scores = lambda: MS
        core._vendor_accounts = lambda *a: [dict(x) for x in ACCOUNTS]
        core.table = lambda: self.T_SHADOW
        self.now = time.time()
        n = self.now
        lanes = {"claude": {"fetched_at": n, "config_dir": "/x/a", "windows": [week(25, 158.7, n), week(6, 158.7, n, "week (Fable)", "fable")]},
                 "claude#b": {"fetched_at": n, "config_dir": "/x/b", "windows": [week(36, 31.7, n), week(4, 31.7, n, "week (Fable)", "fable")]},
                 "codex": {"fetched_at": n, "windows": [week(18, 36.4, n, "week")]},
                 core.API_LANE: {"fetched_at": n, "budget_usd": 200.0, "stop_line_usd": 190.0, "windows": [grant(0.0, 211.0, n)]}}
        core._sc_mod = FakeSc(lanes, UCS)
        core.lane_health = lambda: health(claude=0.9, **{"claude#b": -0.84, "codex": -1.0, core.API_LANE: -1.0})
        self._inputs = mock.patch.object(su, "inputs", return_value=INPUTS)
        self._inputs.start()

    def tearDown(self):
        self._inputs.stop()
        core._sc_mod, core.model_scores, core.lane_health, core._vendor_accounts, core.table = self._keep

    def resolve(self, d, allowed=WITH_API, **kw):
        return core.resolve(d, "interactive", input_fit={"input_tokens": 40000}, allowed_routes=allowed,
                            execution=True, accounts_aware=True, **kw)


class Shadow(ShadowBase):
    def test_shadow_is_recorded_and_changes_nothing(self):
        for i in range(40):
            for d in (dec(), dec(steps=3, ambiguity=2, novelty=2, blast=2), dec(work_kind="planning", steps=1)):
                core.table = lambda: self.T_SHADOW
                with_shadow = self.resolve(d, split_key=f"c{i}")
                core.table = lambda: table_with(shadow=False)
                without = self.resolve(d, split_key=f"c{i}")
                rec = with_shadow.pop("scarcity_v2")
                self.assertNotIn("scarcity_v2", without)
                self.assertEqual(json.dumps(with_shadow, sort_keys=True, default=str),
                                 json.dumps(without, sort_keys=True, default=str))
                self.assertEqual(rec["today"], {"lane": without["chosen"]["lane"], "model": without["chosen"]["model"]})

    def test_shadow_follows_the_controller(self):
        got = collections.Counter()
        for i in range(300):
            rec = self.resolve(dec(), split_key=f"c{i}")["scarcity_v2"]
            self.assertNotIn("error", rec)
            got[rec["pick"]["lane"]] += 1
            self.assertEqual(rec["agree"], rec["pick"]["lane"] == rec["today"]["lane"])
        self.assertNotIn("claude", got)                      # A: over its owner reserve
        # weights are rate / price of each pool's base model: Codex's base for this R2 call is Luna ($0.45), B's and
        # the grant's Sonnet ($4), so Codex takes most conversations of this kind and B and the API a share each
        self.assertGreater(got["claude#b"], 5)
        self.assertGreater(got["codex"], 200)
        self.assertGreater(got[core.API_LANE], 1)
        rec = self.resolve(dec(), split_key="c1")["scarcity_v2"]
        self.assertEqual(set(rec["alloc"]["pools"]), {"claude", "claude#b", "codex", core.API_LANE})

    def test_shadow_never_calls_the_hosts_admission_check(self):
        asked = []
        hold = lambda c: asked.append((c["lane"], c["model"])) or True
        core.table = lambda: table_with(shadow=False)
        self.resolve(dec(), split_key="c1", hold_ok=hold)
        without = list(asked)
        asked.clear()
        core.table = lambda: self.T_SHADOW
        rec = self.resolve(dec(), split_key="c1", hold_ok=hold)["scarcity_v2"]
        self.assertEqual(asked, without)                     # exactly the calls today's ranking makes
        self.assertEqual(rec["admission"], "not checked")

    def test_shadow_picks_only_qualifying_routes(self):
        # never an API route for outward work (api_lane_refusal ran first)
        for i in range(60):
            rec = self.resolve(dec(outward=True), split_key=f"o{i}")["scarcity_v2"]
            if rec["pick"]:
                self.assertNotEqual(rec["pick"]["lane"], core.API_LANE)

    def test_controller_failure_is_recorded_not_raised(self):
        with mock.patch.object(core, "standard_usage_pools", side_effect=RuntimeError("x")):
            r = self.resolve(dec(), split_key="c1")
        self.assertEqual(r["scarcity_v2"]["error"], "RuntimeError")
        self.assertIsNone(r["scarcity_v2"]["pick"])
        self.assertIsNotNone(r["chosen"])

    def test_log_route_writes_the_shadow_columns(self):
        home = Path(tempfile.mkdtemp(prefix="sv2-db-"))
        r = self.resolve(dec(), split_key="c1")
        with mock.patch.object(core, "STATE", home):
            self.assertTrue(core.log_route("t1", {"session_id": "c1"}, {"engine": "t", "engine_ms": 1, "degraded": False}, r))
            r2 = {k: v for k, v in r.items() if k != "scarcity_v2"}
            self.assertTrue(core.log_route("t2", {"session_id": "c2"}, {"engine": "t", "engine_ms": 1, "degraded": False}, r2))
        c = sqlite3.connect(home / "router.db")
        rows = dict((t, (p, s)) for t, p, s in c.execute("SELECT turn_id, v2_pick, v2_shadow FROM routes"))
        rec = r["scarcity_v2"]
        self.assertEqual(rows["t1"][0], f"{rec['pick']['lane']}/{rec['pick']['model']}")
        self.assertEqual(json.loads(rows["t1"][1])["today"], rec["today"])
        self.assertEqual(rows["t2"], (None, None))
        # the report reads the copy: one shadow row, today's pool vs the controller's per band
        import importlib.util
        spec = importlib.util.spec_from_file_location("sv2_report", str(Path(__file__).resolve().parents[1]
                                                                         / "scripts/scarcity_v2_shadow_report.py"))
        rep = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rep)
        got = rep.report(home / "router.db", 24)
        self.assertEqual(got["rows"], 1)
        self.assertEqual(got["by_band"][r["band"]]["v2"], {rec["pick"]["lane"]: 1})
        self.assertEqual(got["by_band"][r["band"]]["today"], {r["chosen"]["lane"]: 1})
        self.assertIn("agree on the pool", rep.text(got))
        self.assertIsNotNone(rep.refuse_live(Path.home() / ".cortados" / "router.db"))
        self.assertIsNone(rep.refuse_live(home / "router.db"))

    def test_long_record_is_cut(self):
        rec = {"pick": {"lane": "codex", "model": "m"}, "today": None, "agree": False, "alloc": {"x": "y" * 5000}}
        pick, text = core._v2_columns(rec)
        self.assertEqual(pick, "codex/m")
        self.assertEqual(json.loads(text), {"pick": {"lane": "codex", "model": "m"}, "today": None, "agree": False,
                                            "error": None})


if __name__ == "__main__":
    unittest.main()
