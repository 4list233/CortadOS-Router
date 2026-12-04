"""Fix round 2 of the live split by standardized room (selection.standard_usage_split; review t20261203200655-af8bd9b3):
1. the split and its fallback use the router's own stop lines (manual_resets.spent: 99 %, 100 % while the owner holds a
   manual reset credit); a pool known to be at its stop line or behind its 5-hour gate never comes back ahead of one
   whose room is merely unknown; the router never refuses where the parent served;
2. a pool is charged for the work the ledger shows sent since its reading, and an old reading never raises its room;
3. unitcost's $-eq size aggregates work and meter movement over reset-bounded spans (delayed whole-percent steps);
4. Cursor's included month is learned from the meter that binds it and replaces the plan's dollars on the same terms as
   an owner prior.
Fakes only (tests/test_standard_usage_live.py's): no vendor CLI, no network, no live state."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from cortados_router import standard_usage as su
from tests import test_routing_underuse_143 as u143
from tests import test_standard_usage_live as live

core = live.core
H = live.H
CLAUDE_ONLY = tuple(p for p in u143.SERVED if p[0].startswith("claude"))


def five_hour(used, h_left, now):
    return {"window": "5-hour", "pool": "all", "used_pct": used, "headroom_pct": 100 - used,
            "reset_epoch": now + h_left * 3600}


class Base(live.Base):
    def state(self, used, hours=100.0, ucs=live.UCS, sc=-0.5, gated=(), fetched=None, held=()):
        """used: {lane: % of its week}; gated: lanes whose 5-hour window is at 96 %; fetched: {lane: age of its reading
        in hours}; held: lanes whose last probe failed (the reading is held on its figures until the week resets)."""
        n = self.now
        hrs = hours if isinstance(hours, dict) else {l: hours for l in used}
        lanes = {}
        for l, u in used.items():
            at = n - 3600.0 * (fetched or {}).get(l, 0.0)
            wins = [u143.week(u, hrs[l], n)] + ([five_hour(96, 2.0, n)] if l in gated else [])
            lanes[l] = {"fetched_at": at, "tried_at": at, "windows": wins}
            if l in held:
                lanes[l].update(error="probe failed", tried_at=n)
        core._sc_mod = u143.FakeSc(lanes, ucs)
        # The router's own stop line (scarcity.finish → manual_resets.spent): a week at or past 99 % is spent and its
        # routes unavailable; anything softer is a ranking signal. The fake health says the same.
        rows = u143.health(**{l: sc for l in used})
        for l, u in used.items():
            if u >= 99:
                rows[l].update(ok=False, why=f"week {u}% used", scarcity=1.0)
        core.lane_health = lambda: rows


# ------------------------------------------------------------------------------------------ 1. stop lines, fallback
class StopLines(Base):
    def test_the_stop_line_is_the_routers_own(self):
        self.assertEqual(su.stop_line({}), 99.0)
        self.assertEqual(su.stop_line({"manual_resets_remaining": 0}), 99.0)
        self.assertEqual(su.stop_line({"manual_resets_remaining": 1}), 100.0)    # owner 2026-12-02: a held reset credit
        self.assertEqual(su.stop_line({"spend_down": True}), 100.0)              # the grant's 100 % is its stop line

    def test_a_pool_between_the_old_cap_and_the_stop_line_still_takes_part(self):
        # 96 % used: the parent served these pools (spent at 99 %), so the split weighs them instead of standing aside
        self.state({"codex": 96, "claude": 96, "claude#b": 96})
        rule = self.rule()
        self.assertIn("pools share it", rule)
        self.assertNotIn("old ranking stands", rule)
        s = self.shares()
        self.assertGreater(s["codex"], s["claude"])          # Sol is cheaper than Opus: 1 % of Codex covers more requests
        self.assertGreater(s["claude"], 0.1)

    def test_a_pool_at_the_routers_stop_line_takes_nothing(self):
        self.state({"codex": 99.5, "claude": 30})
        self.assertEqual(self.shares(n=60)["codex"], 0.0)

    def test_a_pool_known_to_be_exhausted_never_comes_back_ahead_of_an_unknown_one(self):
        # Codex behind its 5-hour gate (room 0 on a trusted reading), B spent, A's week carried forward (room unknown):
        # the parent would have served A, and so does the fallback, never Codex, although Sol is the cheaper route.
        self.state({"codex": 30, "claude": 30, "claude#b": 99.5}, gated=("codex",))
        core._sc_mod.lanes["claude"]["windows"][0]["stale"] = True
        r = self.resolve(live.R3_CODE, allowed=u143.SERVED, split_key="k1")
        self.assertEqual(r["chosen"]["lane"], "claude", r["hard_rules"])
        self.assertEqual(self.shares(n=60)["codex"], 0.0)
        rule = self.rule()
        self.assertIn("codex (5-hour gate)", rule)
        self.assertIn("claude/claude-opus-5-5 takes it", rule)
        self.assertIn("window carried forward", rule)

    def test_every_qualifying_pool_known_exhausted_serves_as_the_parent_did(self):
        # every pool behind its gate: the parent served (a 5-hour window is spent at 99 %), the fallback never refuses
        self.state({"codex": 30, "claude": 30, "claude#b": 30}, gated=("codex", "claude", "claude#b"))
        r = self.resolve(live.R3_CODE, allowed=u143.SERVED, split_key="k1")
        self.assertIsNotNone(r["chosen"])
        self.assertIn("the old ranking stands", self.rule())

    def test_exhausted_pools_are_named_next_to_the_shares(self):
        self.state({"codex": 30, "claude": 30}, gated=("codex",))
        rule = self.rule()
        self.assertIn("pools share it", rule)
        self.assertIn("codex (5-hour gate)", rule)


# ------------------------------------------------------------------------------------ 2. work sent since the reading
class WorkSinceTheReading(Base):
    def test_work_the_ledger_shows_since_the_reading_counts_as_used(self):
        self.state({"claude": 30, "claude#b": 30}, fetched={"claude": 0.25, "claude#b": 0.25})
        self.assertAlmostEqual(self.shares(allowed=CLAUDE_ONLY)["claude"], 0.5, delta=0.08)
        # $250 of Opus on B since its reading: at K 12.5 that is 20 points more used than the reading shows
        self.inputs["ledger_eq"] = su.ledger_index([(self.now - 600, "claude#b", 250.0, "claude-opus-5-5")])
        s = self.shares(allowed=CLAUDE_ONLY)
        self.assertGreater(s["claude"], s["claude#b"] + 0.1)

    def test_work_before_the_reading_is_already_in_it(self):
        self.state({"claude": 30, "claude#b": 30})
        self.inputs["ledger_eq"] = su.ledger_index([(self.now - 7200, "claude#b", 250.0, "claude-opus-5-5")])
        self.assertAlmostEqual(self.shares(allowed=CLAUDE_ONLY)["claude"], 0.5, delta=0.08)

    def test_a_held_reading_is_charged_for_the_work_sent_since_and_never_gains_room(self):
        # B's probe failed; its 20-hour-old reading is held on its figures. The room it proves is the room at ITS time,
        # less what we sent since: it never grows as the reset nears.
        self.state({"claude": 30, "claude#b": 30}, fetched={"claude#b": 20.0}, held=("claude#b",))
        base = self.shares(allowed=CLAUDE_ONLY)
        self.assertLess(base["claude#b"], 0.5)
        self.inputs["ledger_eq"] = su.ledger_index([(self.now - 10 * H, "claude#b", 500.0, "claude-opus-5-5")])
        s = self.shares(allowed=CLAUDE_ONLY)
        self.assertLess(s["claude#b"], base["claude#b"] - 0.1)

    def test_room_per_h_of_an_old_reading_never_rises(self):
        n = self.now
        p = {"used_pct": 30.0, "K": 12.5, "H": 99.0, "reset_epoch": n + 100 * H, "fetched_at": n}
        fresh = su.room_per_h(p, 8.0, 1.0, 99.0)
        old = su.room_per_h({**p, "fetched_at": n - 50 * H}, 8.0, 1.0, 99.0)
        self.assertLess(old, fresh)
        self.assertAlmostEqual(old, fresh * 99 / 149)                          # the horizon as of the reading
        self.assertAlmostEqual(su.room_per_h({**p, "sent_pct": 20.0}, 8.0, 1.0, 99.0), fresh * 49 / 69)

    def test_the_ledger_index_sums_what_was_sent_after_a_time(self):
        n = self.now
        idx = su.ledger_index([(n - 30, "claude", 1.0, "claude-opus-5-5"), (n - 20, "claude", 2.0, "claude-fable-5-1"),
                               (n - 10, "codex", 4.0, "gpt-6.1-sol")])
        self.assertEqual(su.sent_since(idx, "claude", n - 25), 2.0)
        self.assertEqual(su.sent_since(idx, "claude", n - 60), 3.0)
        self.assertEqual(su.sent_since(idx, "claude:fable", n - 60), 2.0)    # Fable work moves its own week too
        self.assertEqual(su.sent_since(idx, "codex", n - 10), 0.0)           # at the reading's own time: already in it
        self.assertEqual(su.sent_since(idx, "cursor", n - 60), 0.0)
        self.assertEqual(su.sent_since({}, "claude", n), 0.0)


class LedgerInputs(unittest.TestCase):
    def test_inputs_carry_the_ledger_index(self):
        home = Path(tempfile.mkdtemp(prefix="su-r2-home-"))
        n = (time.time() // 300) * 300 + 10
        u = sqlite3.connect(home / "usage.db")
        u.execute("CREATE TABLE usage (ts REAL, runtime TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, "
                  "cache_read_tokens INTEGER, cache_write_tokens INTEGER, lane TEXT)")
        u.execute("INSERT INTO usage VALUES (?, 'claude', 'claude-opus-5-5', 1000000, 0, 0, 0, 'claude#b')", (n - 60,))
        u.execute("INSERT INTO usage VALUES (?, 'claude', 'claude-opus-5-5', 1000000, 0, 0, 0, 'claude#b')", (n - 3 * H,))
        u.commit(); u.close()
        # Cursor writes no ledger row: the work since its reading is in its routes rows
        r = sqlite3.connect(home / "router.db")
        r.execute("CREATE TABLE routes (ts REAL, lane TEXT, model TEXT, tok_input INTEGER, tok_output INTEGER, "
                  "tok_cache_read INTEGER, tok_cache_write INTEGER)")
        r.execute("INSERT INTO routes VALUES (?, 'cursor', 'claude-opus-5-5', 1000000, 0, 0, 0)", (n - 60,))
        r.execute("INSERT INTO routes VALUES (?, 'codex', 'claude-opus-5-5', 1000000, 0, 0, 0)", (n - 60,))
        r.commit(); r.close()
        got = su.inputs(home, {"lanes": {}}, {"claude-opus-5-5": 8.0}, {}, {}, n)
        self.assertEqual(got["errors"], [])
        self.assertEqual(su.sent_since(got["ledger_eq"], "claude#b", n - H), 4.0)
        self.assertEqual(su.sent_since(got["ledger_eq"], "claude#b", n - 4 * H), 8.0)
        self.assertEqual(su.sent_since(got["ledger_eq"], "cursor", n - H), 4.0)
        self.assertEqual(su.sent_since(got["ledger_eq"], "codex", n - H), 0.0)        # the ledger's own lanes: never twice


# ---------------------------------------------------------------------------------- 3. and 4. the measured size
def learn(used, rows, lane="codex", window="week", runtime="codex", routes=()):
    """unitcost.learn on a throwaway home. used: hourly readings of `window`; rows: (hour, model, input, cache read)
    ledger rows sent in that hour; routes: (hour, lane, model, input) router.db routes rows (a stateless vendor lane's
    only token record)."""
    from cortados_router import unitcost
    home = Path(tempfile.mkdtemp(prefix="su-r2-uc-"))
    n = time.time() - len(used) * H
    with open(home / "scarcity-history.jsonl", "w") as f:
        for i, u in enumerate(used):
            f.write(json.dumps({"ts": n + i * H, "lanes": {lane: {"windows": [[window, u]]}}}) + "\n")
    db = sqlite3.connect(home / "usage.db")
    db.execute("CREATE TABLE usage (ts REAL, runtime TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, "
               "cache_read_tokens INTEGER, cache_write_tokens INTEGER, lane TEXT)")
    for hour, model, inp, cached in rows:
        db.execute("INSERT INTO usage VALUES (?,?,?,?,0,?,0,?)", (n + hour * H + 60, runtime, model, inp, cached, lane))
    db.commit(); db.close()
    if routes:
        r = sqlite3.connect(home / "router.db")
        r.execute("CREATE TABLE routes (ts REAL, lane TEXT, model TEXT, tok_input INTEGER, tok_output INTEGER, "
                  "tok_cache_read INTEGER, tok_cache_write INTEGER)")
        for hour, rl, model, inp in routes:
            r.execute("INSERT INTO routes VALUES (?,?,?,?,0,0,0)", (n + hour * H + 60, rl, model, inp))
        r.commit(); r.close()
    with mock.patch.object(unitcost, "STATE", home), mock.patch.object(unitcost, "OUT", home / "unit-cost.json"), \
            mock.patch.object(su, "load_prices", return_value={"sol": 4.0, "opus": 8.0, "auto": 4.0}):
        return unitcost.learn()


class MeasuredSize(unittest.TestCase):
    def test_a_delayed_meter_step_is_attributed_to_the_work_before_it(self):
        # $10 an hour for two hours; the whole-percent meter stepped 2 points in hour 2 and 2 more in hour 4, with no
        # work of ours in between: $20 moved 4 points, so 1 % is $5 (the later step was dropped before: $10).
        got = learn([10, 10, 12, 12, 14], [(0, "sol", 5_000_000, 0), (1, "sol", 5_000_000, 0)])
        self.assertEqual(got["codex:all"]["eq_per_pct"], 5.0)

    def test_the_owners_direct_use_in_between_never_raises_the_size(self):
        # the same work; a 2-point step of the owner's own use in hour 3, our delayed step in hour 5: the figure stays
        # at or under the $5 our work alone gives, never the $10 the first step alone suggests
        got = learn([10, 10, 12, 14, 14, 16], [(0, "sol", 5_000_000, 0), (1, "sol", 5_000_000, 0)])
        self.assertLessEqual(got["codex:all"]["eq_per_pct"], 5.0)
        self.assertTrue(got["codex:all"]["lower_bound"])

    def test_spans_are_bounded_by_resets(self):
        # 96 → 98, reset, 0 → 2 → 4, $10 each hour: hour 2's work fell into the reset and is attributed to nothing
        got = learn([96, 98, 0, 2, 4], [(h, "sol", 5_000_000, 0) for h in range(4)])
        self.assertEqual(got["codex:all"]["eq_per_pct"], 5.0)                 # ($10 + $20) over (2 + 4) points

    def test_work_after_the_last_observed_step_waits_for_its_step(self):
        # the last hour's $10 has not moved the meter yet: it is not set against the 2 points already seen
        got = learn([10, 12, 12], [(0, "sol", 5_000_000, 0), (1, "sol", 5_000_000, 0)])
        self.assertEqual(got["codex:all"]["eq_per_pct"], 5.0)

    def test_tokens_per_pct_is_unchanged(self):
        got = learn([10, 10, 12, 12, 14], [(0, "sol", 5_000_000, 0), (1, "sol", 5_000_000, 0)])
        self.assertEqual(got["codex:all"]["tokens_per_pct"], 2_500_000)       # the old ranking's figure, as before


class CursorSize(unittest.TestCase):
    def test_the_plan_is_cursors_prior_and_a_measured_size_replaces_it_on_the_same_terms(self):
        cfg = {"k_plan_included_usd": {"cursor": 20}}
        k = lambda ucs: su.pool_size("cursor", "all", {}, ucs, cfg)
        self.assertEqual((k({})["K"], k({})["source"]), (0.2, "plan"))
        above = k({"cursor:all": {"eq_per_pct": 0.54, "lower_bound": True, "confidence": "rough"}})
        self.assertEqual((above["K"], above["source"]), (0.54, "learned"))
        # a lower bound below the plan, too few points, or no record: the plan stands
        self.assertEqual(k({"cursor:all": {"eq_per_pct": 0.1, "lower_bound": True, "confidence": "rough"}})["K"], 0.2)
        self.assertEqual(k({"cursor:all": {"eq_per_pct": 0.54, "lower_bound": True, "confidence": "weak"}})["K"], 0.2)
        # a confident measurement that is not a lower bound wins either way
        self.assertEqual(k({"cursor:all": {"eq_per_pct": 0.1, "lower_bound": False, "confidence": "rough"}})["K"], 0.1)

    def test_cursors_included_month_is_learned_from_the_meter_that_binds_it(self):
        # Cursor is a stateless vendor lane: its tokens are in the routes rows, never in the usage ledger; both model
        # sub-pools draw on the included month, so their work explains that meter
        got = learn([10, 12, 14], [], lane="cursor", window="month (included, both pools)",
                    routes=[(0, "cursor", "auto", 2_500_000), (1, "cursor", "auto", 2_500_000)])
        self.assertEqual(got["cursor:all"]["eq_per_pct"], 2.5)                 # $5 + $5 over 4 points
        self.assertEqual((got["cursor:all"]["confidence"], got["cursor:all"]["lower_bound"]), ("weak", True))
        # the old ranking reads tokens_per_pct: it stays unlearned, so routing with the switch off is as it was
        self.assertIsNone(got["cursor:all"]["tokens_per_pct"])


if __name__ == "__main__":
    unittest.main()
