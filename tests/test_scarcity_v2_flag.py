"""Scarcity v2 step 3 (#147): routing by the controller behind selection.scarcity_v2.enabled. Off: decisions exactly as
without the block. On: the controller's pick goes first among the routes that cleared every rule; the hard rules
(outward floor, degraded never Claude, the client's floor, ceiling_work) are unchanged. Fakes only."""
from __future__ import annotations

import collections
import json
import unittest
from unittest import mock

from cortados_router import standard_usage as su
from tests.test_routing_underuse_143 import WITH_API, core, dec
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
        with mock.patch.object(core._sc_mod, "reading_freshness", lambda *a, **k: (False, False)):
            on = self.resolve(dec(), split_key="c1")
        core.table = lambda: table_with(enabled=False, shadow=False)
        off = self.resolve(dec(), split_key="c1")
        self.assertIn("scarcity v2: no planned pool has a qualifying route; today's ranking stands", on["hard_rules"])
        self.assertEqual(dump(on["chosen"]), dump(off["chosen"]))
        self.assertEqual(set(on["scarcity_v2"]["alloc"]["excluded"].values()), {"stale reading"})

    def test_every_qualifying_pool_gated_keeps_v21(self):
        # Review round 1 (#147): with every qualifying pool behind its 5-hour gate the controller has no pick (it used
        # to reinstate the gated pools); today's ranking stands and the rule says why.
        for lane in ("claude", "claude#b", "codex", core.API_LANE):
            core._sc_mod.lanes[lane]["windows"].append({"window": "5-hour session", "pool": "all", "used_pct": 97.0,
                                                        "reset_epoch": self.now + 3600})
        for i in range(20):
            on = self.resolve(dec(), split_key=f"g{i}")
            core.table = lambda: table_with(enabled=False, shadow=False)
            off = self.resolve(dec(), split_key=f"g{i}")
            core.table = lambda: self.T_ON
            self.assertIsNone(on["scarcity_v2"]["pick"])
            self.assertTrue(any(x.startswith("scarcity v2: every qualifying pool is behind its 5-hour gate")
                                and x.endswith("; today's ranking stands") for x in on["hard_rules"]), on["hard_rules"])
            self.assertEqual(dump(on["chosen"]), dump(off["chosen"]))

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
