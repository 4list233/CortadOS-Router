"""Pure reading-state and usage-view contract; no probes or persistent state."""
import unittest
from unittest.mock import patch

from cortados_router import scarcity
from cortados_router.reading_state import reading_state, held_max_age_s
from cortados_router.provider import usage

NOW = 100000.0


def record(age=1200, **extra):
    return {"fetched_at": NOW - age, "tried_at": NOW - 10, "error": "parser",
            "refusing": True, "windows": [{"used_pct": 99, "reset_epoch": NOW + 60}],
            **extra}


class ReadingStateTests(unittest.TestCase):
    def test_failed_probe_holds_until_its_binding_window_resets(self):
        # #170 round 2 revision: held is reset_epoch-bound, not a fixed 3xPOLL_INTERVAL age.
        self.assertEqual(reading_state("codex", record(), 3600, NOW),
                         {"fresh": False, "failed": True, "held": True, "stale": False, "age_s": 1200.,
                          "fetched_at": NOW - 1200, "spent_hold": True})

    def test_held_outlives_the_display_stale_age_until_the_window_resets(self):
        # Aging the reading past held_max_age_s (3xPOLL_INTERVAL) alone does not clear the hold: only the window's
        # own reset_epoch passing does. `stale` (display-only) flips independently of `held`.
        with patch.object(scarcity, "POLL_INTERVAL", {"codex": 1200}, create=True), \
             patch.object(scarcity, "HOLD_MAX_AGE_FACTOR", 3, create=True):
            for age, expect_stale in ((1200, False), (3600, True), (14400, True)):
                state = reading_state("codex", record(age), 3600, NOW)
                self.assertTrue(state["held"], age)
                self.assertEqual(state["stale"], expect_stale, age)
            past_reset = reading_state("codex", record(14400, windows=[{"used_pct": 99, "reset_epoch": NOW - 1}]), 3600, NOW)
            self.assertFalse(past_reset["held"])
            self.assertTrue(past_reset["stale"])

    def test_held_max_age_governs_stale_not_held(self):
        with patch.object(scarcity, "POLL_INTERVAL", {"codex": 100}, create=True), \
             patch.object(scarcity, "HOLD_MAX_AGE_FACTOR", 3, create=True):
            held_but_stale = reading_state("codex", record(500), 3600, NOW)   # 500s > 300s held_max_age_s
            self.assertTrue(held_but_stale["held"])
            self.assertTrue(held_but_stale["stale"])

    def test_spent_hold_resets(self):
        for reset in (NOW, NOW - 1, None):
            v = record(windows=[{"used_pct": 99, "reset_epoch": reset}])
            self.assertFalse(reading_state("codex", v, 3600, NOW)["spent_hold"])
        self.assertFalse(reading_state("codex", record(refusing=False,
            windows=[{"used_pct": 97, "reset_epoch": NOW + 60}]), 3600, NOW)["spent_hold"])

    def test_spent_window_does_not_borrow_another_windows_reset(self):
        v = record(windows=[{"used_pct": 99, "reset_epoch": NOW - 1},
                            {"used_pct": 20, "reset_epoch": NOW + 60}])
        self.assertFalse(reading_state("codex", v, 3600, NOW)["spent_hold"])

    def test_spent_hold_from_window_scarcity_and_refused_tightest(self):
        for v in (record(windows=[{"scarcity": 1., "reset_epoch": NOW + 60}]),
                  record(windows=[], tightest={"reset_epoch": NOW + 60})):
            self.assertTrue(reading_state("codex", v, 3600, NOW)["spent_hold"])
        self.assertFalse(reading_state("codex", record(windows=[
            {"used_pct": 20, "reset_epoch": NOW + 60}]), 3600, NOW)["spent_hold"])

    def test_missing_and_future_readings_are_not_held(self):
        for v in ({}, record(fetched_at=None), record(fetched_at=NOW + 1)):
            state = reading_state("codex", v, 3600, NOW)
            self.assertFalse(state["fresh"])
            self.assertFalse(state["held"])
        self.assertIsNone(reading_state("codex", {}, 3600, NOW)["age_s"])

    def test_a_reading_with_no_binding_window_is_never_held(self):
        # No reset_epoch anywhere to bind on: holding indefinitely cannot be justified, so this falls back to
        # today's None rather than an unbounded hold.
        v = record(windows=[{"used_pct": 99}])    # no reset_epoch at all
        self.assertTrue(reading_state("codex", v, 3600, NOW)["failed"])
        self.assertFalse(reading_state("codex", v, 3600, NOW)["held"])

    def test_select_binding_is_rolls_rule(self):
        # #170 round 3, ENG-03: one canonical binding-window rule, shared by scarcity._roll and reading_state. The
        # tightest (highest-scarcity) window binds, unless it is <= 0.3 and some window is negative: then the expiring
        # credit (the lowest) binds — a 5-hour window at 0 never hides a week at -0.9.
        from cortados_router.reading_state import select_binding
        week = {"window": "week", "scarcity": -.9, "used_pct": 5}
        five = {"window": "5-hour", "scarcity": 0., "used_pct": 10}
        tight = {"window": "week", "scarcity": .8, "used_pct": 90}
        self.assertIs(select_binding([five, week]), week)
        self.assertIs(select_binding([five, tight, week]), tight)
        self.assertIs(select_binding([{"scarcity": .2}, low := {"scarcity": -.5}]), low)
        self.assertIs(select_binding([pos := {"scarcity": .4}, {"scarcity": -.5}]), pos)
        self.assertIsNone(select_binding([]))
        # A window without a numeric scarcity can still be the sole pick (a reading without pacing figures).
        only = {"used_pct": 99, "reset_epoch": NOW + 60}
        self.assertIs(select_binding([only]), only)
        self.assertIs(select_binding([only, five]), five)
        # The very same rule is _roll's tightest, by identity (no second implementation).
        for wins in ([five, week], [five, tight, week], [{"window": "week", "scarcity": .2, "used_pct": 1},
                                                           {"window": "week", "scarcity": -.5, "used_pct": 1}]):
            self.assertIs(scarcity._roll(wins)["tightest"], select_binding(wins))

    def test_hold_binds_to_the_window_roll_binds_to(self):
        # Review t20261202103830-7e298131 repro 1: a week at -0.9 (already reset) plus a five-hour window at 0
        # (resetting later): _roll binds the lane's figure to the WEEK (expiring credit wins when nothing is tight),
        # so the hold must expire with the week's reset — not survive on the five-hour window's.
        week = {"window": "week", "pool": "all", "scarcity": -.9, "used_pct": 5, "reset_epoch": NOW - 1}
        five = {"window": "5-hour", "pool": "all", "scarcity": 0., "used_pct": 10, "reset_epoch": NOW + 3600}
        state = reading_state("claude", record(refusing=False, scarcity=-.9, windows=[five, week]), 3600, NOW)
        self.assertTrue(state["failed"])
        self.assertFalse(state["held"])
        # The converse: the binding week is live, the five-hour window has reset — held, bound to the week.
        week["reset_epoch"], five["reset_epoch"] = NOW + 3600, NOW - 1
        self.assertTrue(reading_state("claude", record(refusing=False, scarcity=-.9, windows=[five, week]), 3600, NOW)["held"])
        # When something IS tight, the tightest binds (and only its reset matters).
        tight = {"window": "week", "pool": "all", "scarcity": .8, "used_pct": 90, "reset_epoch": NOW + 3600}
        low = {"window": "5-hour", "pool": "all", "scarcity": -.5, "used_pct": 1, "reset_epoch": NOW - 1}
        self.assertTrue(reading_state("claude", record(refusing=False, windows=[low, tight]), 3600, NOW)["held"])
        tight["reset_epoch"], low["reset_epoch"] = NOW - 1, NOW + 3600
        self.assertFalse(reading_state("claude", record(refusing=False, windows=[low, tight]), 3600, NOW)["held"])

    def test_binding_window_without_reset_epoch_means_no_hold(self):
        # The binding window is chosen FIRST, then its reset_epoch is read: a binding window without one gives no
        # hold, even when another (non-binding) window carries a future reset_epoch (never pre-filtered away).
        tight = {"window": "week", "pool": "all", "scarcity": .8, "used_pct": 90}
        other = {"window": "5-hour", "pool": "all", "scarcity": .1, "used_pct": 10, "reset_epoch": NOW + 3600}
        self.assertFalse(reading_state("claude", record(refusing=False, windows=[other, tight]), 3600, NOW)["held"])
        tight["reset_epoch"] = NOW + 60
        self.assertTrue(reading_state("claude", record(refusing=False, windows=[other, tight]), 3600, NOW)["held"])

    def test_binding_uses_lane_scarcitys_general_set(self):
        # General windows (pool "all") bind when the lane has any; a lane without one (antigravity's two groups) binds
        # over all its windows — the same set lane_scarcity rolls the lane's tightest from.
        gem = {"window": "week", "pool": "gemini", "scarcity": .7, "used_pct": 70, "reset_epoch": NOW - 1}
        cg = {"window": "week", "pool": "claude-gpt", "scarcity": .5, "used_pct": 50, "reset_epoch": NOW + 3600}
        self.assertFalse(reading_state("antigravity", record(refusing=False, windows=[gem, cg]), 3600, NOW)["held"])
        gem["reset_epoch"], cg["reset_epoch"] = NOW + 3600, NOW - 1
        self.assertTrue(reading_state("antigravity", record(refusing=False, windows=[gem, cg]), 3600, NOW)["held"])
        # With a general window present, a tighter pool window never binds the lane.
        gen = {"window": "week", "pool": "all", "scarcity": .2, "used_pct": 20, "reset_epoch": NOW - 1}
        fable = {"window": "week", "pool": "fable", "scarcity": .9, "used_pct": 90, "reset_epoch": NOW + 3600}
        self.assertFalse(reading_state("claude", record(refusing=False, windows=[gen, fable]), 3600, NOW)["held"])

    def test_reading_freshness_shape_unchanged(self):
        for v, expected in ((record(error=None), (True, False)),
                            (record(), (False, True)),
                            (record(30000, error=None), (False, False))):
            state = reading_state("codex", v, 21600, NOW)
            self.assertEqual((state["fresh"], state["failed"]), expected)
            self.assertEqual(scarcity.reading_freshness("codex", v, 21600, NOW), expected)

    def test_managed_local_and_skip_expiration_are_not_held(self):
        with patch.object(scarcity, "_env_get", return_value="managed"):
            state = reading_state("local", record(121, expires_at=NOW + 10), 3600, NOW)
            self.assertFalse(state["held"])
            self.assertFalse(state["fresh"])
        v = record(last_skip={"reason": "probe-busy", "since": NOW - 100000})
        # Use a real skip code rather than invent a fixture reason.
        v["last_skip"]["reason"] = next(iter(scarcity.SKIP_KINDS))
        self.assertFalse(reading_state("codex", v, 3600, NOW)["held"])

    def test_held_max_age_uses_lane_base(self):
        with patch.object(scarcity, "POLL_INTERVAL", {"codex": 1200}, create=True), \
             patch.object(scarcity, "HOLD_MAX_AGE_FACTOR", 3, create=True):
            self.assertEqual(held_max_age_s("codex#b"), 3600)

    def test_usage_view_publishes_held(self):
        with patch("cortados_router.reading_state.held_max_age_s", return_value=3600):
            row = usage._one_lane("codex", record(), NOW, scarcity.reading_freshness)
            self.assertTrue(row["held"])
            self.assertTrue(row["spent_hold"])
            self.assertFalse(row["stale"])
            self.assertEqual(row["left_pct"], 1.)
            published = usage._publish({"lanes": [row]}, [])
            self.assertTrue(published["lanes"][0]["held"])
            self.assertTrue(published["lanes"][0]["spent_hold"])
            # #170 round 2: an old-but-not-yet-reset reading is BOTH held (its window has not reset) and stale
            # (old enough that the dashboard should say so, and expiring credit is withheld) at once.
            expired = usage._one_lane("codex", record(14400), NOW, scarcity.reading_freshness)
            self.assertTrue(expired["stale"])
            self.assertTrue(expired["held"])
            # Only the window's own reset passing clears held (and forces stale, since there is nothing to show).
            past_reset = usage._one_lane("codex", record(14400, windows=[{"used_pct": 99, "reset_epoch": NOW - 1}]),
                                         NOW, scarcity.reading_freshness)
            self.assertFalse(past_reset["held"])
            self.assertTrue(past_reset["stale"])
