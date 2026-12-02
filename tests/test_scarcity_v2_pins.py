"""Equal-pace Claude pins: real controller, fake readings and credentials only."""
import copy
from unittest import mock

from cortados_router.provider import routing
from tests.test_scarcity_v2 import ShadowBase, INPUTS, table_with
from tests.test_routing_underuse_143 import core, ACCOUNTS


class PinBase(ShadowBase):
    def setUp(self):
        super().setUp()
        core.table = lambda: table_with(enabled=True)
        core.lane_health = lambda: {}
        self.inputs = copy.deepcopy(INPUTS)
        self.inputs["owner_pct_h"] = {}
        self.inputs["demand"]["flex_eq_h"] = 30
        # Replace, rather than nest, the shared patch so teardown restores the real function.
        from cortados_router import standard_usage
        self._inputs.stop()
        self._inputs = mock.patch.object(standard_usage, "inputs", return_value=self.inputs)
        self._inputs.start()
        for lane, used in (("claude", 69), ("claude#b", 40)):
            core._sc_mod.lanes[lane]["windows"][0]["used_pct"] = used
        p = mock.patch.object(core, "log_route")
        self.logged = p.start()
        self.addCleanup(p.stop)

    def pin(self, key="id", model="claude-opus-5-5", **kw):
        return routing.choose_pinned(core, {"messages": [{"role": "user", "content": "hello"}]}, model,
                                     client="claude-cli", conversation_id=key,
                                     claude_bin="python3", codex_bin="python3", **kw)


class Pins(PinBase):
    def test_pin_account_follows_the_rates(self):
        w = core.scarcity_v2_account_weights("claude-opus-5-5", ACCOUNTS, "id")["weights"]
        share = sum(self.pin(str(i))["account"] == "b" for i in range(1000)) / 1000
        self.assertAlmostEqual(share, w["claude#b"] / sum(w.values()), delta=.05)

    def test_all_zero_most_room_and_least_over(self):
        self.inputs["demand"]["flex_eq_h"] = 0
        for a, b, word in ((96, 73, "most room"), (99, 97, "least over")):
            for lane, used in (("claude", a), ("claude#b", b)):
                core._sc_mod.lanes[lane]["windows"][0]["used_pct"] = used
            r = self.pin()
            self.assertEqual(r["account"], "b")
            self.assertIn(word, " ".join(r["route"]["hard_rules"]))

    def test_reserve_account_still_spared(self):
        core._vendor_accounts = lambda *a: [dict(x, reserve=x["account"] == "b") for x in ACCOUNTS]
        self.assertEqual(self.pin()["account"], "a")

    def test_client_floor_and_reservation_apply_to_executing_account(self):
        with mock.patch.object(core, "subscription_readings", return_value={}), \
             mock.patch.object(routing.floor, "check", side_effect=lambda c, a, *x: "floor" if a["account"] == "b" else None), \
             mock.patch.object(routing.floor, "reserve", return_value=None) as reserve:
            r = self.pin(min_left_pct=10)
        self.assertEqual(r["account"], "a")
        self.assertEqual(reserve.call_args.args[1]["account"], "a")

    def test_fable_pin_needs_the_fable_sub_pool(self):
        core._sc_mod.lanes["claude#b"]["windows"][1]["stale"] = True
        got = core.scarcity_v2_account_weights("claude-fable-5-1", ACCOUNTS, "id")
        self.assertNotIn("claude#b", got["weights"])
        self.assertEqual(got["pick"], "claude")

    def test_codex_pin_unchanged(self):
        with mock.patch.object(core, "scarcity_v2_account_weights", side_effect=AssertionError("Claude only")):
            r = self.pin(model="gpt-6-astra")
        self.assertNotIn("error", r)
        self.assertEqual(r["provider"], "codex-cli")

    def test_flag_off_is_static_rank_then_configured_order(self):
        core.table = lambda: table_with(enabled=False)
        with mock.patch.object(core, "scarcity_v2_account_weights", side_effect=AssertionError("flag off")):
            self.assertEqual(self.pin()["account"], "a")
            core.lane_health = lambda: {"claude": {"ok": True, "scarcity": .9},
                                        "claude#b": {"ok": True, "scarcity": -.8}}
            self.assertEqual(self.pin()["account"], "b")

    def test_malformed_selection_does_not_break_pin(self):
        for selection in (["bad"], "bad", 1):
            with self.subTest(selection=selection):
                table = table_with(enabled=True)
                table["selection"] = selection
                core.table = lambda: table
                self.assertEqual(self.pin()["account"], "a")

    def test_controller_error_keeps_static_rank(self):
        with mock.patch.object(core, "standard_usage_pools", side_effect=RuntimeError("fixture")):
            r = self.pin()
        self.assertEqual(r["account"], "a")
        self.assertIn("controller failed (RuntimeError)", " ".join(r["route"]["hard_rules"]))
