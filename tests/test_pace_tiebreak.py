"""#170 (owner rule: "within a band, the pool furthest behind its pace wins"): a static-ranking tie-break on an
account's own pace — tightest.used_pct - tightest.elapsed_pct, ascending — placed between the expiring/demoted class
keys and the callers' configured-order fallback, so two scarce accounts no longer always resolve to configured order.
Fakes only; integration fixtures follow tests/test_provider_routing.py's SubscriptionPinTests style.
"""
import tempfile
import unittest
from pathlib import Path

from cortados_router import core
from cortados_router.provider import routing


class StaticScarcityRankUnitTests(unittest.TestCase):
    """Direct calls to core.static_scarcity_rank: no account fixtures, no router state."""

    def test_both_scarce_the_one_further_behind_pace_sorts_first(self):
        # issue #170 evidence: A's tightest window is 52% used at 16% elapsed (excess 36), B's is 92/92 (excess 0)
        a = core.static_scarcity_rank({"scarcity": 0.9, "expiring_pct": 0, "tightest": {"used_pct": 52, "elapsed_pct": 16}}, 0.5, 10)
        b = core.static_scarcity_rank({"scarcity": 0.8, "expiring_pct": 0, "tightest": {"used_pct": 92, "elapsed_pct": 92}}, 0.5, 10)
        self.assertLess(b, a)

    def test_11_28_case(self):
        a = core.static_scarcity_rank({"scarcity": 0.9, "expiring_pct": 0, "tightest": {"used_pct": 69, "elapsed_pct": 63}}, 0.5, 10)
        b = core.static_scarcity_rank({"scarcity": 0.9, "expiring_pct": 0, "tightest": {"used_pct": 40, "elapsed_pct": 39}}, 0.5, 10)
        self.assertLess(b, a)

    def test_expiring_class_still_sorts_first_over_pace(self):
        # a: expiring credit and not scarce -> class 0; b: scarce and far behind pace -> class 1, regardless of pace
        a = core.static_scarcity_rank({"scarcity": 0.1, "expiring_pct": 50, "tightest": {"used_pct": 90, "elapsed_pct": 10}}, 0.5, 10)
        b = core.static_scarcity_rank({"scarcity": 0.9, "expiring_pct": 0, "tightest": {"used_pct": 10, "elapsed_pct": 90}}, 0.5, 10)
        self.assertLess(a, b)

    def test_missing_tightest_is_neutral(self):
        self.assertEqual(core.static_scarcity_rank({"scarcity": 0.9, "expiring_pct": 0}, 0.5, 10), (1, 1, 0.0))

    def test_none_and_non_numeric_tightest_values_are_neutral(self):
        for tight in (None, {}, {"used_pct": None, "elapsed_pct": 92}, {"used_pct": "n/a", "elapsed_pct": 92},
                      "not-a-dict"):
            h = {"scarcity": 0.9, "expiring_pct": 0, "tightest": tight}
            self.assertEqual(core.static_scarcity_rank(h, 0.5, 10)[2], 0.0, tight)

    def test_return_shape_is_a_three_tuple(self):
        h = {"scarcity": 0.0, "expiring_pct": 0, "tightest": {"used_pct": 50, "elapsed_pct": 50}}
        self.assertEqual(core.static_scarcity_rank(h, 0.5, 10), (1, 0, 0.0))


class PaceTiebreakPinTests(unittest.TestCase):
    """choose_pinned (routing.py's sub/ pin) and core.resolve's static path rank the same two scarce accounts the
    same way through the shared core.static_scarcity_rank — one canonical ranking, per
    test_provider_routing.py's test_expiring_credit_beats_lower_scarcity_as_in_resolve."""

    def setUp(self):
        self._keep = (core.STATE, core.lane_health, core.decide, core._vendor_accounts)
        core.STATE = Path(tempfile.mkdtemp(prefix="cortados-pace-tiebreak-"))   # never the live router.db

        def no_s1(text, ctx=None):
            raise AssertionError("a pinned request must not be scored")
        core.decide = no_s1
        core._vendor_accounts = lambda *a: [
            {"lane": "claude", "provider": "claude-cli", "account": "a", "reserve": False, "config_dir": "/x/a"},
            {"lane": "claude#b", "provider": "claude-cli#b", "account": "b", "reserve": False, "config_dir": "/x/b"}]

    def tearDown(self):
        core.STATE, core.lane_health, core.decide, core._vendor_accounts = self._keep

    def pin(self, model="sub/opus"):
        body = {"model": model, "tools": [{"name": "Read"}], "messages": [{"role": "user", "content": "plan the work"}]}
        return routing.choose(core, body, client="claude-cli", conversation_id="conv", claude_bin="python3")

    def resolve_static(self):
        keep = core.scored_candidates
        core.scored_candidates = lambda *a, **k: None   # force the static/fallback path
        try:
            return core.resolve({"answers": None, "degraded": True, "engine": "s1", "engine_ms": 0}, execution=True,
                                 accounts_aware=True,
                                 allowed_routes=(("claude-cli", "claude-sonnet-5"), ("claude-cli#b", "claude-sonnet-5")))
        finally:
            core.scored_candidates = keep

    def health(self, a, b):
        core.lane_health = lambda: {"claude": {"ok": True, "pools": {}, "config_dir": "/x/a", **a},
                                    "claude#b": {"ok": True, "pools": {}, "config_dir": "/x/b", **b}}

    def test_both_callers_pick_the_account_further_behind_pace(self):
        # both scarce (>= demote_above 0.5): A is far ahead of its own pace, B is right on pace -> B wins on both paths
        self.health({"scarcity": 0.9, "expiring_pct": 0, "tightest": {"used_pct": 52, "elapsed_pct": 16}},
                    {"scarcity": 0.8, "expiring_pct": 0, "tightest": {"used_pct": 92, "elapsed_pct": 92}})
        self.assertEqual(self.pin("sub/opus")["provider"], "claude-cli#b")
        self.assertEqual(self.resolve_static()["chosen"]["provider"], "claude-cli#b")

    def test_spent_account_is_skipped_regardless_of_pace(self):
        # B would win the pace tie-break, but it is spent (used >= 99, ok False): A is chosen instead
        core.lane_health = lambda: {
            "claude": {"ok": True, "scarcity": 0.9, "expiring_pct": 0, "pools": {}, "config_dir": "/x/a",
                       "tightest": {"used_pct": 52, "elapsed_pct": 16}},
            "claude#b": {"ok": False, "why": "week 100% used", "scarcity": 1.0, "expiring_pct": 0, "pools": {},
                        "config_dir": "/x/b", "tightest": {"used_pct": 99, "elapsed_pct": 92}}}
        self.assertEqual(self.pin("sub/opus")["provider"], "claude-cli")
        self.assertEqual(self.resolve_static()["chosen"]["provider"], "claude-cli")

    def test_missing_tightest_falls_back_to_configured_order_without_error(self):
        # both scarce, neither reports a tightest window: neutral pace excess on both sides -> no exception, and the
        # existing configured-order fallback (A first) still decides it
        self.health({"scarcity": 0.9, "expiring_pct": 0}, {"scarcity": 0.8, "expiring_pct": 0})
        self.assertEqual(self.pin("sub/opus")["provider"], "claude-cli")
        self.assertEqual(self.resolve_static()["chosen"]["provider"], "claude-cli")
