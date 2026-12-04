"""Re-review round 2 (#170): window attribution, fresh-only credit, truthful refusal writes."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cortados_router import core, scarcity, standard_usage, manual_resets as mr
from cortados_router.provider import floor, quota_move, server
from cortados_router.provider.bridge import BridgeError
from cortados_router.reading_state import reading_state
from tests.test_manual_resets import NOW, CFG, reading

LIMIT_ERROR = BridgeError("the Codex turn failed: limit (usageLimitExceeded)")


def both(week, five, stamp=NOW):
    raw = reading(week, stamp)
    raw["windows"].append(scarcity.window_view("5-hour session", five, NOW + 7200, 5 * 3600, stamp))
    return raw


class Base(unittest.TestCase):
    def make(self):
        from tests.test_manual_reset_quota import QuotaMoveTests   # not module level: discovery would run it twice
        return QuotaMoveTests.make(self)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name)
        for p in (patch.object(scarcity, "STATE", state), patch.object(scarcity, "CACHE", state / "scarcity.json"),
                  patch.object(core, "_scarcity_module", return_value=scarcity),
                  patch.object(mr, "load_config", return_value=CFG),
                  patch.object(scarcity.time, "time", return_value=NOW + 1)):
            p.start()
            self.addCleanup(p.stop)

    def store(self, rec):
        scarcity._write_cache({"claude": rec}, NOW)

    def lane(self):
        return scarcity.current(refresh=False)["lanes"]["claude"]

    def view(self, now=NOW + 1):
        return mr.project("claude", self.lane(), now)


class WindowAttributionTests(Base):
    def test_full_five_hour_window_waits_and_never_prompts(self):
        view = mr.project("claude", both(50, 100), NOW + 1)
        self.assertEqual([w.get("manual_reset_status") for w in view["windows"]], [None, None])
        self.assertTrue(scarcity.finish("claude", view)["refusing"])

    def test_refusal_names_only_the_window_that_is_full(self):
        for i, (week, five, prompt, refused_week, refused_five) in enumerate((
                (50, 99.5, False, False, True), (99.5, 20, True, True, False),
                (50, 50, False, True, True), (99.5, 97, False, True, True))):
            with self.subTest(week=week, five=five):
                _, old, _ = self.make()
                self.store(both(week, five, NOW + i / 10))     # each case its own sample: a refusal stays with one
                self.assertTrue(quota_move.mark(old))
                windows = self.view()["windows"]
                self.assertEqual([w.get("manual_reset_status") for w in windows], [mr.STATUS if prompt else None, None])
                self.assertEqual([bool(w.get("manual_reset_blocked")) for w in windows], [refused_week, refused_five])
                # the lane is unavailable either way: the vendor refused it
                self.assertTrue(scarcity.lane_scarcity(refresh=False, hold=True)["claude"]["refusing"])

    def test_unreadable_sibling_window_makes_the_refusal_unattributed(self):
        for i, change in enumerate(("stale", "reset", "panel")):
            with self.subTest(change=change):
                _, old, _ = self.make()
                raw = both(99.5, 20, NOW + i / 10)
                if change == "stale":
                    raw["windows"][1]["stale"] = True
                elif change == "reset":
                    raw["windows"][1]["reset_epoch"] = NOW
                else:
                    old.route["model"] = "claude-fable-5-2"
                self.store(raw)
                with patch.object(quota_move.time, "time", return_value=NOW + 1):
                    self.assertTrue(quota_move.mark(old))
                self.assertIsNone(self.view()["windows"][0]["manual_reset_status"])

    def test_short_or_unknown_refusal_does_not_consume_the_weekly_credit(self):
        for week, five in ((50, 99.5), (50, 50)):
            _, old, _ = self.make()
            self.store(both(week, five))
            self.assertTrue(quota_move.mark(old))
            self.store(both(2, 1, NOW + 1))
            self.assertEqual(self.view()["windows"][0]["manual_resets_remaining"], 1)

    def test_move_does_not_prompt_for_a_short_window(self):
        reg, old, turn = self.make()
        self.store(both(50, 99.5))
        with self.assertRaises(quota_move.QuotaUnavailable) as caught:
            quota_move.move(reg, old, turn, {}, server.ANTHROPIC, LIMIT_ERROR,
                            choose=lambda: {"error": "none"}, timeout=5, one_shot=False)
        self.assertNotIn("owner action", str(caught.exception))
        reg.drop(old)

    def test_refused_window_is_released_by_its_own_reset(self):
        _, old, _ = self.make()
        self.store(both(50, 99.5))
        quota_move.mark(old)
        self.assertTrue(self.view()["windows"][1].get("manual_reset_blocked"))
        self.assertFalse(self.view(NOW + 7201)["windows"][1].get("manual_reset_blocked"))

    def test_outcome_door_does_not_prompt_for_a_short_window(self):
        with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "s1")] + sys.path):
            from outcome import quota
        w = {**both(50, 100)["windows"][1], "manual_resets_remaining": 1}
        ok, why = quota.verdict([w], {}, NOW)
        self.assertFalse(ok)
        self.assertNotIn("owner action", why)

    def test_v2_gate_honours_a_refused_five_hour_window(self):
        _, old, _ = self.make()
        self.store(both(50, 99.5))
        quota_move.mark(old)
        rows = standard_usage.pools_from_reading(scarcity.current(refresh=False), NOW + 1)
        self.assertTrue(rows[0]["gate"]["gated"])


class FreshCreditTests(Base):
    def held(self, used=99):
        raw = scarcity.finish("claude", reading(used, NOW - 7200))
        return {**raw, "tried_at": NOW, "error": "probe failed"}

    def test_failed_two_hour_old_reading_keeps_its_hold(self):
        raw = self.held()
        view = mr.project("claude", raw, NOW + 1)
        self.assertNotIn("pacing_used_pct", view["windows"][0])
        self.assertTrue(reading_state("claude", view, 21600, NOW + 1)["spent_hold"])
        self.store(raw)
        self.assertTrue(scarcity.lane_scarcity(refresh=False, hold=True)["claude"]["refusing"])

    def test_display_stale_and_future_readings_get_no_credit(self):
        for stamp in (NOW - 7200, NOW + 600):
            view = mr.project("claude", reading(99, stamp), NOW + 1)
            self.assertNotIn("manual_resets_remaining", view["windows"][0])

    def test_carried_forward_week_lends_nothing(self):
        raw = both(50, 99)
        raw["windows"][0]["stale"] = True
        view = mr.project("claude", raw, NOW + 1)
        self.assertFalse([w for w in view["windows"] if "manual_resets_remaining" in w])
        self.assertTrue(scarcity.finish("claude", view)["refusing"])

    def test_held_reading_ignores_credit_it_was_projected_with(self):
        raw = self.held()
        raw["windows"][0].update(manual_resets_remaining=1, scarcity=0.2)
        self.assertTrue(reading_state("claude", raw, 21600, NOW + 1)["spent_hold"])

    def test_stale_reading_refusal_is_recorded_without_a_prompt(self):
        _, old, _ = self.make()
        self.store(self.held())
        self.assertTrue(quota_move.mark(old))
        window = self.view()["windows"][0]
        self.assertIsNone(window.get("manual_reset_status"))
        self.assertTrue(window.get("manual_reset_blocked"))


class RefusalWriteTests(Base):
    def lose_race(self):
        real = scarcity._write_cache

        def raced(update, stamp, extra=None, **kw):
            if kw.get("exhausted"):
                real({"claude": reading(99.5, NOW + .5)}, NOW)
            return real(update, stamp, extra, **kw)
        return patch.object(scarcity, "_write_cache", side_effect=raced)

    def test_lost_compare_and_set_is_reported(self):
        _, old, _ = self.make()
        self.store(reading(99.5))
        with self.lose_race():
            self.assertFalse(quota_move.mark(old))
        self.assertFalse(self.lane().get("vendor_exhausted"))

    def test_lost_write_still_moves_and_never_reselects_the_lane(self):
        reg, old, turn = self.make()
        self.store(reading(99.5))
        pick = {"lane": "claude", "model": "x", "config_dir": None}

        def choose():
            health = core.lane_health(refresh=False)
            lanes = [l for l in ("claude", "claude#b") if core.candidate_health({**pick, "lane": l}, health)["ok"]]
            return {"provider": "claude-cli", "model": "new", "route": {"chosen": {"lane": lanes[0]}}}
        with self.lose_race():
            new, _ = quota_move.move(reg, old, turn, {"messages": [{"role": "user", "content": "go"}]},
                                     server.ANTHROPIC, LIMIT_ERROR, choose=choose, timeout=5, one_shot=False)
        new.lock.release()
        self.assertEqual(new.route["route"]["chosen"]["lane"], "claude#b")
        self.assertTrue(core.candidate_health(pick, {})["ok"])   # the exclusion lived for that move only
        reg.drop(new)

    def test_failed_probe_begun_before_the_refusal_does_not_erase_it(self):
        _, old, _ = self.make()
        self.store(reading(99.5))
        before = self.lane()
        self.assertTrue(quota_move.mark(old))
        self.store({**before, "tried_at": NOW + 1, "error": "probe failed"})
        self.assertTrue(self.lane().get("vendor_exhausted"))


class FloorReadingTests(Base):
    def floor(self, week, cfg):
        raw = reading(week)
        raw["windows"][0]["window"] = "week"
        self.store(raw)
        with patch.object(mr, "load_config", return_value=cfg), \
                patch.object(floor, "_identity_unproven", return_value=None):
            return floor.block(core, {"lane": "claude", "provider": "claude-cli"}, "opus", 5,
                               core.subscription_readings(), now=NOW + 1)[0]

    def test_published_readings_without_credit_do_not_break_the_floor(self):
        self.assertIsNone(self.floor(50, {}))

    def test_published_full_week_with_credit_prompts(self):
        self.assertIn(mr.STATUS, self.floor(100, CFG))
