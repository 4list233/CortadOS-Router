"""#170 (owner rule: "within a band, the pool furthest behind its pace wins"): a static-ranking tie-break on an
account's own pace — tightest.used_pct - tightest.elapsed_pct, ascending — placed between the expiring/demoted class
keys and the callers' configured-order fallback, so two scarce accounts no longer always resolve to configured order.

A pool whose raw scarcity reading alone cannot show how far it has run ahead of its own pace (scarcity.window_view
caps scarcity at 0.3 below 25% used and forces it to >= 0.8 at 90%+ used) gets its own `far_over` key, between the
expiring and demoted classes, so it never beats a fresher pool purely because its raw scarcity landed in a lower
class (#170 follow-up). demote_above itself is untouched: a near-spent pool that is still on pace stays behind a pool
that is on pace and not scarce, because neither is running ahead of its own clock.

Fakes only; integration fixtures follow tests/test_provider_routing.py's SubscriptionPinTests style. Every health
below (except the shape/neutrality unit tests, which probe the function's handling of degenerate input directly) is
built from the real scarcity.window_view + scarcity._roll pipeline with an injected `now`, so the real scarcity
classes and caps apply exactly as they do in production — never hand-written scarcity/pace numbers.
"""
import tempfile
import time
import unittest
from pathlib import Path

from cortados_router import core, scarcity
from cortados_router.provider import routing


def real_row(used_pct, elapsed_pct, now, window_s=7 * 86400):
    """A lane (or pool) health row exactly as lane_health() builds one, from the real scarcity.window_view/_roll
    pipeline: {"ok", "why", "scarcity", "tightest", "expiring_pct"}. `now` is injected so the reset time (and so
    elapsed_pct) is reproducible; the scarcity value itself still comes out of the real window_view/_roll math."""
    w = scarcity.window_view("week", used_pct, now + window_s * (1 - elapsed_pct / 100), window_s, now)
    rolled = scarcity._roll([w])
    return core._health_row(rolled["scarcity"], rolled["tightest"], rolled["expiring_pct"], rolled["spent"])


class StaticScarcityRankUnitTests(unittest.TestCase):
    """Direct calls to core.static_scarcity_rank: no account fixtures, no router state."""

    def setUp(self):
        self.now = time.time()
        self.demote, self.expiring = core.static_thresholds({})   # defaults: demote_above 0.5, prefer_expiring... 10

    def rank(self, used_pct, elapsed_pct):
        return core.static_scarcity_rank(real_row(used_pct, elapsed_pct, self.now), self.demote, self.expiring)

    def test_both_scarce_the_one_further_behind_pace_sorts_first(self):
        # issue #170 evidence: A's tightest window is 52% used at 16% elapsed (excess 36), B's is 92/92 (excess 0)
        self.assertLess(self.rank(92, 92), self.rank(52, 16))

    def test_11_28_case(self):
        self.assertLess(self.rank(40, 39), self.rank(69, 63))

    def test_expiring_class_still_sorts_first_over_pace(self):
        # a: expiring credit (near the reset, low used, so most of it would be wasted) and not scarce -> class 0;
        # b: scarce (demoted) and not near its reset (elapsed < 85%, so not expiring) -> class 1, regardless of pace
        a_row, b_row = real_row(20, 95, self.now), real_row(85, 50, self.now)
        self.assertEqual(b_row["expiring_pct"], 0)
        self.assertGreaterEqual(b_row["scarcity"], self.demote)
        a, b = core.static_scarcity_rank(a_row, self.demote, self.expiring), core.static_scarcity_rank(b_row, self.demote, self.expiring)
        self.assertLess(a, b)

    def test_a_pool_far_over_its_own_pace_ranks_behind_a_fresher_one_even_across_scarcity_classes(self):
        # #170 follow-up evidence: A is 24% used at 2% elapsed -- window_view caps that at scarcity 0.3 (not demoted,
        # demote_above 0.5), yet A is running 22 points ahead of its own pace. B is 92% used at 92% elapsed -- right on
        # pace, but window_view forces scarcity to >= 0.8 there (demoted). Demoted class alone puts A first (wrong);
        # far_over must put B first instead.
        a, b = real_row(24, 2, self.now), real_row(92, 92, self.now)
        self.assertLess(0.3, self.demote)                  # A's raw scarcity really is in the "not demoted" class
        self.assertGreaterEqual(b["scarcity"], self.demote)  # B's raw scarcity really is in the "demoted" class
        self.assertLess(core.static_scarcity_rank(b, self.demote, self.expiring),
                        core.static_scarcity_rank(a, self.demote, self.expiring))

    def test_both_far_over_pace_the_least_over_one_still_sorts_first(self):
        # within far_over's own bucket the demoted key cannot decide (both are forced to 0): pace_excess alone orders
        # two pools that are each running well ahead of their own pace.
        a, b = real_row(80, 40, self.now), real_row(70, 50, self.now)   # excess 40 vs excess 20
        self.assertLess(core.static_scarcity_rank(b, self.demote, self.expiring),
                        core.static_scarcity_rank(a, self.demote, self.expiring))

    def test_demoted_but_not_far_over_still_loses_to_a_fresher_not_demoted_account(self):
        # neither account is far over its own pace (excess well under 15 points either way): the ordinary demoted
        # class still decides, as it did before #170's far_over key existed.
        a, b = real_row(60, 55, self.now), real_row(30, 32, self.now)   # a demoted (scarcity >= 0.5), b is not
        self.assertGreaterEqual(a["scarcity"], self.demote)
        self.assertLess(b["scarcity"], self.demote)
        self.assertLess(abs(a["tightest"]["used_pct"] - a["tightest"]["elapsed_pct"]), 15)
        self.assertLess(abs(b["tightest"]["used_pct"] - b["tightest"]["elapsed_pct"]), 15)
        self.assertLess(core.static_scarcity_rank(b, self.demote, self.expiring),
                        core.static_scarcity_rank(a, self.demote, self.expiring))

    def test_fable_pool_tightest_decides_not_the_lane_general_window(self):
        # candidate_health binds a model to its own separately-metered pool (scarcity.pool_for): the fable pool here
        # is far over its own pace even though the lane's general window looks excellent (deep behind its own pace).
        # static_scarcity_rank must see the pool's numbers, not the lane's.
        lane_general = real_row(10, 90, self.now)                  # excess -80: looks great if used by mistake
        fable_pool = real_row(95, 20, self.now)                    # excess +75: far over pace on the fable pool
        health = {"claude": {**lane_general, "pools": {"fable": fable_pool}, "config_dir": "/x/a"}}
        ch = core.candidate_health({"lane": "claude", "model": "claude-fable-5", "config_dir": "/x/a"}, health)
        self.assertEqual(ch["pool"], "fable")
        pool_rank = core.static_scarcity_rank(ch, self.demote, self.expiring)
        lane_rank = core.static_scarcity_rank(lane_general, self.demote, self.expiring)
        self.assertEqual(pool_rank[-1], 75.0)            # the pool's own pace_excess, not the lane's -80
        self.assertNotEqual(pool_rank, lane_rank)

    def test_missing_tightest_is_neutral(self):
        self.assertEqual(core.static_scarcity_rank({"scarcity": 0.9, "expiring_pct": 0}, 0.5, 10), (1, 0, 1, 0.0))

    def test_none_and_non_numeric_tightest_values_are_neutral(self):
        for tight in (None, {}, {"used_pct": None, "elapsed_pct": 92}, {"used_pct": "n/a", "elapsed_pct": 92},
                      "not-a-dict", {"used_pct": float("nan"), "elapsed_pct": 92},
                      {"used_pct": float("inf"), "elapsed_pct": 92}, {"used_pct": 92, "elapsed_pct": float("-inf")},
                      {"used_pct": True, "elapsed_pct": 92}):
            h = {"scarcity": 0.9, "expiring_pct": 0, "tightest": tight}
            self.assertEqual(core.static_scarcity_rank(h, 0.5, 10)[-1], 0.0, tight)

    def test_return_shape_is_a_four_tuple_expiring_far_over_demoted_pace(self):
        h = {"scarcity": 0.0, "expiring_pct": 0, "tightest": {"used_pct": 50, "elapsed_pct": 50}}
        self.assertEqual(core.static_scarcity_rank(h, 0.5, 10), (1, 0, 0, 0.0))

    def test_far_over_forces_the_demoted_key_to_zero(self):
        # a account is scarce (demoted) AND far over its own pace: the demoted key must read 0, not 1, so that two
        # far-over accounts are compared on pace_excess alone rather than (both being demoted) a tie.
        h = {"scarcity": 0.95, "expiring_pct": 0, "tightest": {"used_pct": 80, "elapsed_pct": 40}}   # excess 40
        self.assertEqual(core.static_scarcity_rank(h, 0.5, 10), (1, 1, 0, 40.0))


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
        self.now = time.time()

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
                                 allowed_routes=(("claude-cli", "claude-sonnet-5-5"), ("claude-cli#b", "claude-sonnet-5-5")))
        finally:
            core.scored_candidates = keep

    def health(self, a, b):
        core.lane_health = lambda: {"claude": {**a, "pools": {}, "config_dir": "/x/a"},
                                    "claude#b": {**b, "pools": {}, "config_dir": "/x/b"}}

    def row(self, used_pct, elapsed_pct):
        return real_row(used_pct, elapsed_pct, self.now)

    def assert_both_callers_pick(self, winner_provider):
        self.assertEqual(self.pin("sub/opus")["provider"], winner_provider)
        self.assertEqual(self.resolve_static()["chosen"]["provider"], winner_provider)

    def test_both_callers_pick_the_account_further_behind_pace(self):
        # both scarce (>= demote_above 0.5): A is far ahead of its own pace, B is right on pace -> B wins on both paths
        self.health(self.row(52, 16), self.row(92, 92))
        self.assert_both_callers_pick("claude-cli#b")

    def test_11_28_case_through_both_callers(self):
        self.health(self.row(69, 63), self.row(40, 39))
        self.assert_both_callers_pick("claude-cli#b")

    def test_far_over_pace_loses_to_a_fresher_account_even_across_scarcity_classes(self):
        # #170 follow-up: A 24% used at 2% elapsed (window_view caps its scarcity at 0.3, not demoted) is running 22
        # points ahead of its own pace; B 92% used at 92% elapsed (window_view forces its scarcity to >= 0.8, demoted)
        # is exactly on pace. The demoted class alone picks A (wrong); far_over must pick B on both paths.
        self.health(self.row(24, 2), self.row(92, 92))
        self.assert_both_callers_pick("claude-cli#b")

    def test_both_far_over_pace_the_least_over_account_wins(self):
        self.health(self.row(80, 40), self.row(70, 50))   # excess 40 vs excess 20
        self.assert_both_callers_pick("claude-cli#b")

    def test_demoted_but_not_far_over_still_loses_to_a_fresher_not_demoted_account(self):
        self.health(self.row(60, 55), self.row(30, 32))
        self.assert_both_callers_pick("claude-cli#b")

    def test_an_expiring_not_scarce_account_beats_a_fresh_account_regardless_of_pace(self):
        # A's window is nearly over with most of its headroom about to be wasted (expiring, not scarce) -> class 0.
        # B is a brand-new 0/0 window: not expiring, not scarce, dead on pace -> class 1. The expiring class still
        # sorts first even though B's raw pace looks at least as good.
        self.health(self.row(20, 95), self.row(0, 0))
        self.assert_both_callers_pick("claude-cli")

    def test_spent_account_is_skipped_regardless_of_pace(self):
        # B would win the pace tie-break, but it is spent (used >= 99 -> window_view forces scarcity to 1.0, ok False)
        self.health(self.row(52, 16), self.row(99, 92))
        self.assert_both_callers_pick("claude-cli")

    def test_missing_tightest_falls_back_to_configured_order_without_error(self):
        # both scarce, neither reports a tightest window: neutral pace excess on both sides -> no exception, and the
        # existing configured-order fallback (A first) still decides it
        self.health({"scarcity": 0.9, "expiring_pct": 0}, {"scarcity": 0.8, "expiring_pct": 0})
        self.assert_both_callers_pick("claude-cli")

    def test_cross_lane_static_path_pace_precedes_work_kind_preference(self):
        # resolve's static path: a real (non-degraded) decision gives work_kind "code", whose table preference lists
        # "claude" (account A's exact lane) ahead of "claude#b" (account B's), which is not in the list at all. Pace
        # must still decide first: B is less ahead of its own pace than A, so B wins even though the work-kind
        # preference favours A.
        self.assertIn("claude", (core.table().get("work_kind_preference") or {}).get("code", []))
        self.assertNotIn("claude#b", (core.table().get("work_kind_preference") or {}).get("code", []))
        self.health(self.row(18, 6), self.row(20, 25))      # A excess 12, B excess -5: neither demoted nor far over
        keep = core.scored_candidates
        core.scored_candidates = lambda *a, **k: None       # force the static/fallback path
        answers = {"steps": 2, "ambiguity": 2, "blast_radius": 0, "context_size": 0, "novelty": 2,
                   "parallelizability": 0, "outward": False, "work_kind": "code", "urgency": "now",
                   "needs_clarification": False, "parts": 1, "diversity": False}
        try:
            r = core.resolve({"answers": answers, "degraded": False, "engine": "s1", "engine_ms": 0}, execution=True,
                             accounts_aware=True,
                             allowed_routes=(("claude-cli", "claude-sonnet-5-5"), ("claude-cli#b", "claude-sonnet-5-5")))
        finally:
            core.scored_candidates = keep
        self.assertEqual(r["chosen"]["provider"], "claude-cli#b")
