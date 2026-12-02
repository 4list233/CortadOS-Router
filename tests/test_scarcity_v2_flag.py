"""Scarcity v2 step 3 (#147): routing by the controller behind selection.scarcity_v2.enabled. Off: decisions exactly as
without the block. On: the controller's pick goes first among the routes that cleared every rule; the hard rules
(outward floor, degraded never Claude, the client's floor, ceiling_work) are unchanged. Fakes only."""
from __future__ import annotations

import collections
import copy
import json
import unittest
from unittest import mock

from cortados_router import scarcity_v2 as sv2
from cortados_router import standard_usage as su
from tests.test_routing_underuse_143 import MS, WITH_API, core, dec
from tests.test_scarcity_v2 import INPUTS, TABLE, ShadowBase, table_with


def without_block():
    t = table_with()
    del t["selection"]["scarcity_v2"]
    return t


DECISIONS = [dec(), dec(steps=3, ambiguity=2, novelty=2, blast=2), dec(work_kind="planning", steps=1),
             dec(work_kind="planning", steps=3, ambiguity=2, novelty=2, blast=2), dec(steps=0, ambiguity=0, novelty=0),
             dec(outward=True), dec(work_kind="research", steps=2, ambiguity=2, novelty=2)]


def dump(r):
    return json.dumps(r, sort_keys=True, default=str)


class FlagOff(ShadowBase):
    def test_off_routes_exactly_as_without_the_block(self):
        for i in range(25):
            for d in DECISIONS:
                for kw in ({"split_key": f"c{i}"}, {}, {"split_key": f"c{i}", "hold_ok": lambda c: c["lane"] != "codex"}):
                    core.table = without_block
                    base = self.resolve(d, **kw)
                    core.table = lambda: table_with(enabled=False, shadow=False)
                    off = self.resolve(d, **kw)
                    self.assertEqual(dump(off), dump(base))
                    core.table = lambda: table_with(enabled=False, shadow=True)
                    shadow = self.resolve(d, **kw)
                    shadow.pop("scarcity_v2", None)
                    self.assertEqual(dump(shadow), dump(base))

    def test_checked_in_table_has_the_flag_off(self):
        self.assertIs(TABLE["selection"]["scarcity_v2"]["enabled"], False)
        self.assertIs(TABLE["selection"]["scarcity_v2"]["shadow"], True)


class FlagOn(ShadowBase):
    T_ON = table_with(enabled=True, shadow=True)

    def setUp(self):
        super().setUp()
        core.table = lambda: self.T_ON

    def test_on_routes_by_the_controller(self):
        got = collections.Counter()
        for i in range(300):
            r = self.resolve(dec(), split_key=f"c{i}")
            rec = r["scarcity_v2"]
            self.assertEqual((r["chosen"]["lane"], r["chosen"]["model"]), (rec["pick"]["lane"], rec["pick"]["model"]))
            self.assertTrue(rec["agree"])
            self.assertNotIn("admission", rec)                          # on: the host's check is applied
            self.assertTrue(any(x.startswith("scarcity v2: ") for x in r["hard_rules"]))
            self.assertFalse(any(x.startswith("underuse split:") for x in r["hard_rules"]))
            got[r["chosen"]["lane"]] += 1
        self.assertNotIn("claude", got)                                 # A: over its owner reserve
        self.assertEqual(set(got), {"claude#b", "codex", core.API_LANE})

    def test_same_conversation_same_route(self):
        picks = {json.dumps(self.resolve(dec(), split_key="conv-x")["chosen"], sort_keys=True) for _ in range(10)}
        self.assertEqual(len(picks), 1)

    def test_on_and_off_differ_only_in_the_ranking(self):
        changed = 0
        for i in range(60):
            core.table = lambda: self.T_ON
            on = self.resolve(dec(), split_key=f"c{i}")
            core.table = lambda: table_with(enabled=False, shadow=False)
            off = self.resolve(dec(), split_key=f"c{i}")
            for k in ("band", "D", "required_index", "features", "subagents", "verifier", "turn_tokens", "skipped"):
                self.assertEqual(dump(on[k]), dump(off[k]), k)
            changed += on["chosen"]["lane"] != off["chosen"]["lane"]
        self.assertGreater(changed, 0)                                  # it does route differently from v21

    def test_outward_floor_unchanged(self):
        for i in range(40):
            r = self.resolve(dec(outward=True), split_key=f"o{i}")
            core.table = lambda: table_with(enabled=False, shadow=False)
            off = self.resolve(dec(outward=True), split_key=f"o{i}")
            core.table = lambda: self.T_ON
            self.assertEqual(r["band"], off["band"])
            self.assertEqual(r["features"]["blast_radius"], 3)
            self.assertNotEqual(r["chosen"]["lane"], core.API_LANE)     # api_lane_refusal ran first

    def test_degraded_scorer_is_never_routed_by_it(self):
        d = {"answers": None, "degraded": True, "engine": "s1", "engine_ms": 1}
        for i in range(20):
            on = self.resolve(d, split_key=f"d{i}")
            core.table = lambda: table_with(enabled=False, shadow=False)
            off = self.resolve(d, split_key=f"d{i}")
            core.table = lambda: self.T_ON
            self.assertEqual(dump(on["chosen"]), dump(off["chosen"]))
            if on.get("scarcity_v2") is not None:
                self.assertIn("scarcity v2: degraded scorer; today's ranking stands", on["hard_rules"])

    def test_client_floor_respected(self):
        asked = []

        def hold(c):
            asked.append(c["lane"])
            return c["lane"] != "codex"
        for i in range(80):
            r = self.resolve(dec(), split_key=f"f{i}", hold_ok=hold)
            self.assertNotEqual(r["chosen"]["lane"], "codex")
        self.assertIn("codex", asked)

    def test_ceiling_work_still_requires_a_frontier_model(self):
        hard = dec(work_kind="planning", steps=3, ambiguity=2, novelty=2, blast=2)
        for i in range(40):
            r = self.resolve(hard, split_key=f"h{i}")
            if core.ceiling_work_applies(TABLE["selection"]["ceiling_work"], "planning", r["D"]):
                self.assertIn(r["chosen"]["model"], ("claude-opus-5-5", "claude-fable-5-1", "gpt-6-astra"))
                self.assertGreaterEqual(r["chosen"]["index"], r["required_index"])

    def test_never_below_the_requirement(self):
        for d in DECISIONS:
            for i in range(20):
                r = self.resolve(d, split_key=f"q{i}")
                if r["required_index"] is not None and r["chosen"]:
                    self.assertGreaterEqual(r["chosen"]["index"], r["required_index"])

    def test_controller_failure_keeps_v21(self):
        with mock.patch.object(core, "standard_usage_pools", side_effect=RuntimeError("x")):
            on = self.resolve(dec(), split_key="c1")
        core.table = lambda: table_with(enabled=False, shadow=False)
        off = self.resolve(dec(), split_key="c1")
        self.assertEqual(dump(on["chosen"]), dump(off["chosen"]))
        self.assertIn("scarcity v2: controller failed (RuntimeError); today's ranking stands", on["hard_rules"])

    def test_no_planned_pool_keeps_v21(self):
        # every pool's reading is stale: the controller plans on none of them, v21's ranking (and its split) stands
        with mock.patch("cortados_router.reading_state.reading_state",
                        return_value={"fresh": False, "failed": False, "held": False}):
            on = self.resolve(dec(), split_key="c1")
        core.table = lambda: table_with(enabled=False, shadow=False)
        off = self.resolve(dec(), split_key="c1")
        self.assertIn("scarcity v2: no planned pool has a qualifying route; today's ranking stands", on["hard_rules"])
        self.assertEqual(dump(on["chosen"]), dump(off["chosen"]))
        self.assertEqual(set(on["scarcity_v2"]["alloc"]["excluded"].values()), {"stale reading"})

    def gate(self, *lanes, used=97.0, reset_h=1.0):
        for lane in lanes:
            core._sc_mod.lanes[lane]["windows"].append({"window": "5-hour session", "pool": "all", "used_pct": used,
                                                        "reset_epoch": self.now + reset_h * 3600})

    def test_every_qualifying_pool_gated_and_nothing_else_refuses_retryably(self):
        # Review round 2 (#147): every qualifying pool behind its 5-hour gate and no other route: no route onto a gated
        # pool (round 1 let today's ranking take one), a retryable refusal at the EARLIEST gate reset instead.
        self.gate("claude", "claude#b", core.API_LANE, reset_h=2.0)
        self.gate("codex", reset_h=0.5)
        for i in range(20):
            on = self.resolve(dec(), split_key=f"g{i}")
            self.assertIsNone(on["scarcity_v2"]["pick"])
            self.assertIsNone(on["chosen"])
            gb = on["gate_blocked"]
            self.assertAlmostEqual(gb["reset_epoch"], self.now + 1800, delta=1)
            self.assertEqual(gb["lanes"], sorted(["claude", "claude#b", "codex", core.API_LANE]))
            self.assertTrue(any(x.startswith("scarcity v2: every qualifying pool is at its 5-hour limit; refused, "
                                             "retry after ") for x in on["hard_rules"]), on["hard_rules"])
            self.assertTrue(all("5-hour window at its limit" in s["why"] for s in on["skipped"]), on["skipped"])

    def test_refusal_names_only_qualifying_gated_routes(self):
        # Review round 3 (#147): a gated route that does not qualify (here Codex, refused by the client's admission
        # check) has the EARLIEST reset, yet neither shortens Retry-After nor appears among the refusal's lanes.
        self.gate("claude", "claude#b", core.API_LANE, reset_h=2.0)
        self.gate("codex", reset_h=0.25)
        for i in range(20):
            on = self.resolve(dec(), split_key=f"n{i}", hold_ok=lambda c: c["lane"] != "codex")
            self.assertIsNone(on["chosen"])
            gb = on["gate_blocked"]
            self.assertAlmostEqual(gb["reset_epoch"], self.now + 7200, delta=1)
            self.assertEqual(gb["lanes"], sorted(["claude", "claude#b", core.API_LANE]))

    def test_gated_pools_leave_todays_ranking_among_the_rest(self):
        # A lane the controller does not plan (here Codex: no reading at all, as for local or Cursor) is not behind a
        # gate: with every planned pool gated, today's ranking stands among the routes not behind one.
        del core._sc_mod.lanes["codex"]
        self.gate("claude", "claude#b", core.API_LANE)
        for i in range(20):
            on = self.resolve(dec(), split_key=f"r{i}")
            self.assertIsNone(on["scarcity_v2"]["pick"])
            self.assertNotIn("gate_blocked", on)
            self.assertEqual(on["chosen"]["lane"], "codex")
            self.assertTrue(any(x.startswith("scarcity v2: every qualifying pool is behind its 5-hour gate")
                                and x.endswith("; today's ranking stands among the routes not behind a 5-hour gate")
                                for x in on["hard_rules"]), on["hard_rules"])
            core.table = lambda: table_with(enabled=False, shadow=False)
            off = self.resolve(dec(), split_key=f"r{i}")
            core.table = lambda: self.T_ON
            if off["chosen"]["lane"] == "codex":            # today's ranking, gated lanes removed
                self.assertEqual(dump(on["chosen"]), dump(off["chosen"]))

    def test_a_rolled_or_untrusted_gate_does_not_hold(self):
        # A gate whose own reset time has passed gates nothing; a lane whose reading is stale has no known gate (its
        # pool is excluded from planning), so neither refuses the turn.
        self.gate("claude", "claude#b", core.API_LANE, reset_h=-0.1)
        self.gate("codex")
        fresh = core._sc_mod.reading_freshness if hasattr(core._sc_mod, "reading_freshness") else None
        with mock.patch.object(core._sc_mod, "reading_freshness", lambda lane, v, now=None: (lane != "codex", False),
                               create=fresh is None):
            on = self.resolve(dec(), split_key="x1")
        self.assertNotIn("gate_blocked", on)
        self.assertIsNotNone(on["chosen"])

    def test_flag_off_unchanged_when_every_pool_gated(self):
        self.gate("claude", "claude#b", "codex", core.API_LANE)
        for i in range(10):
            core.table = without_block
            base = self.resolve(dec(), split_key=f"o{i}")
            for t in (table_with(enabled=False, shadow=False), table_with(enabled=False, shadow=True)):
                core.table = lambda: t
                off = self.resolve(dec(), split_key=f"o{i}")
                off.pop("scarcity_v2", None)
                self.assertNotIn("gate_blocked", off)
                self.assertEqual(dump(off), dump(base))
            self.assertIsNotNone(base["chosen"])           # today's ranking still routes it with the flag off

    def test_select_answers_the_gate_as_a_retryable_refusal(self):
        from cortados_router import execution_routing
        from cortados_router.provider import routing
        self.gate("claude", "claude#b", "codex", core.API_LANE, reset_h=0.25)
        d = dec()
        with mock.patch.object(core, "decide", return_value=d):
            r = execution_routing.select(core, prompt="x", session_id="sel-1", face="provider", entrypoint="provider",
                                         input_fit={"input_tokens": 40000},
                                         constraints={"allowed_routes": list(WITH_API)},
                                         credential_resolver=lambda **k: None, supports_accounts=True)
        self.assertIn("every qualifying pool is at its 5-hour limit; retry after ", r["error"])
        self.assertAlmostEqual(r["gate_blocked"]["reset_epoch"], self.now + 900, delta=1)
        got = routing.gate_refusal(r, now=self.now)
        self.assertTrue(got["quota_blocked"])
        self.assertAlmostEqual(got["retry_after_s"], 900, delta=2)
        self.assertEqual(routing.gate_refusal({"error": "other"}), {})
        self.assertEqual(routing.gate_refusal({**r, "gate_blocked": {"reset_epoch": None, "lanes": ["codex"]}}),
                         {"quota_blocked": True, "gate_blocked": {"reset_epoch": None, "lanes": ["codex"]}})
        self.assertEqual(routing.gate_refusal({**r, "gate_blocked": {"reset_epoch": self.now - 5, "lanes": []}},
                                              now=self.now)["retry_after_s"], 1)

    def test_r4_fable_route_counts_against_its_accounts_pool(self):
        # Review round 2 (#147): routes are keyed by pool id. R4's Fable draws on its account's Fable week (`pool`
        # fable, as in the checked-in table); the controller plans the account's main pool, so Fable on B takes B's
        # share and is routed there, never dropped for want of a matching key.
        ms = copy.deepcopy(MS)
        for m in ms["models"]:
            if m["family"] == "claude-fable-5-1":
                for r in m["reach"]:
                    r["pool"] = "fable"
        core.model_scores = lambda: ms
        allowed = tuple(p for p in WITH_API if p[1] in ("claude-fable-5-1", "gpt-6-astra"))
        got = collections.Counter()
        for i in range(200):
            r = self.resolve(dec(work_kind="general", steps=3, ambiguity=2, novelty=2), allowed=allowed,
                             split_key=f"f{i}", minimum_band="R4")
            self.assertEqual(r["band"], "R4")
            rec = r["scarcity_v2"]
            self.assertEqual((r["chosen"]["lane"], r["chosen"]["model"]), (rec["pick"]["lane"], rec["pick"]["model"]))
            self.assertIn("claude#b ", rec["why"])
            got[(r["chosen"]["lane"], r["chosen"]["model"])] += 1
        self.assertGreater(got[("claude#b", "claude-fable-5-1")], 0)
        self.assertNotIn(("claude", "claude-fable-5-1"), got)           # A: over its owner reserve


    STICKY_ROUTES = (("anthropic-api", "claude-sonnet-5"), ("claude#b", "claude-sonnet-5"), ("codex", "gpt-5.6-luna"),
                     ("claude#b", "claude-opus-5-5"), ("codex", "gpt-6.1-sol"))

    def test_continuation_never_leaves_the_controllers_pool(self):
        # Review round 1 (#147): a near-tie sticky route on another pool used to override the controller's pick.
        overridden = stayed = 0
        for i in range(60):
            first = self.resolve(dec(), split_key=f"s{i}")
            pick = first["scarcity_v2"]["pick"]
            for lane, model in self.STICKY_ROUTES:
                st = {"lane": lane, "model": model, "band": first["band"], "pinned": False}
                r = self.resolve(dec(), split_key=f"s{i}", sticky=st)
                self.assertEqual(r["chosen"]["lane"], pick["lane"], (lane, model, r["hard_rules"]))
                if lane != pick["lane"]:
                    overridden += f"session moves off {lane}/{model}: scarcity v2 picked {pick['lane']}" in r["hard_rules"]
                elif any(x.startswith("sticky: session stays on") for x in r["hard_rules"]):
                    stayed += 1
                    self.assertEqual((r["chosen"]["lane"], r["chosen"]["model"]), (lane, model))
        self.assertGreater(overridden, 0)
        self.assertGreater(stayed, 0)                                    # stickiness still works inside the pool

    def test_continuation_same_route_as_first_turn(self):
        for i in range(30):
            first = self.resolve(dec(), split_key=f"t{i}")
            ch = first["chosen"]
            st = {"lane": ch["lane"], "model": ch["model"], "band": first["band"], "pinned": False}
            for _ in range(3):
                r = self.resolve(dec(), split_key=f"t{i}", sticky=st)
                self.assertEqual((r["chosen"]["lane"], r["chosen"]["model"]), (ch["lane"], ch["model"]))

    def test_browser_pin_still_holds(self):
        # the one exception kept (Forest 2026-09-24): a pinned browser/desktop session stays on its route
        for i in range(20):
            st = {"lane": core.API_LANE, "model": "claude-sonnet-5", "band": "R2", "pinned": True}
            r = self.resolve(dec(), split_key=f"b{i}", sticky=st)
            self.assertEqual((r["chosen"]["lane"], r["chosen"]["model"]), (core.API_LANE, "claude-sonnet-5"))
            self.assertIn(f"sticky: session stays on {core.API_LANE}/claude-sonnet-5 (browser/desktop session pinned)",
                          r["hard_rules"])


if __name__ == "__main__":
    unittest.main()


class PoolKeys(unittest.TestCase):
    """standard_usage.route_pool: the pool id a route counts against in the allocation."""
    PLANNED = {"claude": {}, "claude#b": {}, "codex": {}, "anthropic-api": {}}

    def test_sub_pool_routes_count_against_the_accounts_main_pool(self):
        self.assertEqual(su.route_pool("claude#b", "fable", self.PLANNED), "claude#b")
        self.assertEqual(su.route_pool("claude", "fable", self.PLANNED), "claude")
        self.assertEqual(su.route_pool("claude#b", None, self.PLANNED), "claude#b")
        self.assertEqual(su.route_pool("anthropic-api", "fable", self.PLANNED), "anthropic-api")

    def test_a_planned_sub_pool_is_its_own_key(self):
        self.assertEqual(su.route_pool("claude#b", "fable", {**self.PLANNED, "claude#b:fable": {}}), "claude#b:fable")

    def test_a_lane_with_two_pools_keeps_them_apart(self):
        self.assertEqual(su.route_pool("cursor", "other-models", self.PLANNED), "cursor:other-models")
        self.assertEqual(su.route_pool("cursor", "cursor-models", self.PLANNED), "cursor:cursor-models")

    def test_an_unknown_agy_model_has_no_sub_pool_and_other_errors_raise(self):
        from cortados_router import scarcity as real_sc

        class Sc:
            def __init__(self, exc):
                self.exc = exc

            def pool_for(self, *a):
                raise self.exc
        self.assertIsNone(core._v2_sub_pool(Sc(real_sc.UnknownAgyModel("x")), {"lane": "antigravity", "model": "x"}))
        with self.assertRaises(ValueError):
            core._v2_sub_pool(Sc(ValueError("other")), {"lane": "antigravity", "model": "x"})
        self.assertEqual(core._v2_sub_pool(Sc(RuntimeError()), {"lane": "claude", "model": "m", "pool": "fable"}),
                         "fable")

    def test_the_controller_picks_by_pool_not_by_lane(self):
        # Two routes on one lane, on two pools: the controller plans only cursor:other-models. Keyed by lane, the
        # cheaper cursor-models route stood for the lane and "cursor" matched no allocation (no pick at all).
        cands = [{"lane": "cursor", "model": "cursor-grok", "pool": "cursor-models", "price": 1.0, "index": 60.0},
                 {"lane": "cursor", "model": "gpt-terra", "pool": "other-models", "price": 2.0, "index": 60.0}]
        alloc = {"L": 50.0, "flex_eq_h": 1.0, "flex_rest_eq_h": 1.0, "excluded": {},
                 "pools": {"cursor:other-models": {"rate_eq_h": 1.0, "cap": 95.0, "f": 10.0, "F": 50.0, "H": 100.0,
                                                   "K": 10.0, "spend_down": False, "gated": False}}}
        with mock.patch.object(core, "standard_usage_pools", return_value=([], dict(INPUTS))), \
                mock.patch.object(sv2, "allocate", return_value=alloc):
            got = core._scarcity_v2_pick(cands, "k", lambda c: True, {})
        self.assertNotIn("error", got)
        self.assertEqual(got["pick"]["pool"], "cursor:other-models")
        self.assertEqual(got["route"]["model"], "gpt-terra")
