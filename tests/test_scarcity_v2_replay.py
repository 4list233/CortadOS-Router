"""scripts/scarcity_v2_replay.py on a SYNTHETIC copy (fixtures only; never a real route log, never a live home): the
replay runs end to end for today's policy and v2, and v2's controller is the router's own scarcity_v2.allocate."""
from __future__ import annotations

import collections
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
H = 3600.0
START = 1_800_000_000.0          # the copied readings' fetch time
DEMAND_FROM = START - 7 * 86400  # the copied week of demand, replayed one week later


def answers(steps=1, amb=1, blast=1, novelty=1, kind="code"):
    return json.dumps({"steps": steps, "ambiguity": amb, "blast_radius": blast, "context_size": 0, "novelty": novelty,
                       "parallelizability": 0, "outward": False, "work_kind": kind, "urgency": "now",
                       "needs_clarification": False, "parts": 0, "diversity": False})


def write_copy(d: Path, history: bool = True) -> None:
    def w(window, used, reset):
        return {"window": window, "used_pct": used, "reset_epoch": reset, "elapsed_pct": 50.0, "resets_in_h": (reset - START) / H}
    lanes = {"claude": {"windows": [w("week (all models)", 25.0, START + 150 * H), w("week (Fable)", 6.0, START + 150 * H)]},
             "claude#b": {"windows": [w("week (all models)", 36.0, START + 30 * H), w("week (Fable)", 4.0, START + 30 * H)]},
             "codex": {"windows": [w("week", 18.0, START + 35 * H)]},
             "anthropic-api": {"windows": [{"window": "grant", "used_pct": 0.0, "reset_epoch": START + 60 * H,
                                            "elapsed_pct": 90.0, "resets_in_h": 60.0}],
                               "stop_line_usd": 190.0, "spent_usd": 0.0},
             "cursor": {}, "local": {}, "antigravity": {}}
    (d / "scarcity.json").write_text(json.dumps({"fetched_at": START, "lanes": lanes}))
    (d / "unit-cost.json").write_text(json.dumps({"pools": {}}))
    if history:
        (d / "scarcity-history.jsonl").write_text(json.dumps({"ts": START - H, "lanes": {}}) + "\n")
    con = sqlite3.connect(d / "router-copy.db")
    con.execute("CREATE TABLE routes (turn_id TEXT, ts REAL, band TEXT, degraded INTEGER, lane TEXT, model TEXT, "
                "answers TEXT, tok_input INTEGER, tok_output INTEGER, tok_cache_read INTEGER, tok_cache_write INTEGER)")
    rows = []
    for i in range(60):
        ts = DEMAND_FROM + 1800 + i * 1800                      # one call every 30 minutes over 30 hours
        if i % 10 == 0:
            rows.append((f"d{i}", ts, "R2", 1, "codex", "gpt-6.1-sol", None, 200000, 20000, 0, 0))
        elif i % 10 == 1:
            rows.append((f"p{i}", ts, "pin", 0, "claude", "claude-sonnet-5", None, 200000, 20000, 0, 0))
        else:
            rows.append((f"r{i}", ts, "R2", 0, "codex", "gpt-6.1-sol", answers(steps=1 + i % 3), 300000, 30000, 1000000, 0))
    con.executemany("INSERT INTO routes VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def script(name):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        return importlib.import_module(name)
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def edit_reading(data: Path, change) -> None:
    p = data / "scarcity.json"
    d = json.loads(p.read_text())
    change(d["lanes"])
    p.write_text(json.dumps(d))


def set_used(**used):
    """{lane: used %} of the lane's long general window (claude_b = claude#b)."""
    def change(lanes):
        for lane, u in used.items():
            lanes[lane.replace("_b", "#b")]["windows"][0]["used_pct"] = u
    return change


def add_vendor_lanes(lanes) -> None:
    def w(window, pool, used, reset_h):
        return {"window": window, "pool": pool, "used_pct": used, "reset_epoch": START + reset_h * H,
                "elapsed_pct": 50.0, "resets_in_h": reset_h}
    lanes["cursor"] = {"fetched_at": START, "windows": [
        w("month (included, both pools)", "info", 1.0, 225), w("month (Cursor models: Grok)", "cursor-models", 2.0, 225),
        w("month (other models: Claude)", "other-models", 3.0, 225)]}
    lanes["antigravity"] = {"fetched_at": START, "windows": [
        w("week (gemini)", "gemini", 10.0, 35), w("5-hour (gemini)", "gemini", 99.0, 2),
        w("week (claude-gpt)", "claude-gpt", 20.0, 100), w("5-hour (claude-gpt)", "claude-gpt", 5.0, 2)]}


def write_usage_db(data: Path, rows=()) -> None:
    con = sqlite3.connect(data / "usage.db")
    con.execute("CREATE TABLE usage (ts REAL, runtime TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, "
                "cache_read_tokens INTEGER, cache_write_tokens INTEGER, lane TEXT)")
    con.executemany("INSERT INTO usage VALUES (?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def write_history(data: Path, per_hour, hours=48) -> None:
    """One partial line per lane and hour, as the per-lane scheduler writes them."""
    names = {"claude": "week (all models)", "claude#b": "week (all models)", "codex": "week",
             "cursor": "month (included, both pools)", "antigravity": "week (gemini)"}
    lines = []
    for i in range(hours + 1):
        for lane, rate in per_hour.items():
            lines.append(json.dumps({"ts": START - (hours - i) * H - 5, "lanes": {
                lane: {"windows": [["5-hour (x)", 90 - i, 1], [names[lane], 1 + rate * i, 1]]}}}))
    (data / "scarcity-history.jsonl").write_text("\n".join(lines) + "\n")


class Replay(unittest.TestCase):
    def replay(self, data: Path, *args: str, env_extra=None, home=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("CORTADOS_")}
        env["HOME"] = str(home or data.parent / "home")       # the replay makes its own throwaway homes
        env.update(env_extra or {})
        return subprocess.run([sys.executable, "-B", str(ROOT / "scripts/scarcity_v2_replay.py"), *args],
                              capture_output=True, text=True, timeout=300, env=env, cwd=str(data.parent))

    def run_policy(self, data: Path, policy: str, *extra: str) -> dict:
        out = data.parent / "out" / f"{policy}.json"
        out.parent.mkdir(exist_ok=True)
        p = self.replay(data, "--repo", str(ROOT), "--data", str(data), "--db", str(data / "router-copy.db"),
                        "--policy", policy, "--out", str(out), "--start", str(START), "--end", str(START + 40 * H), *extra)
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        return json.loads(out.read_text())

    def copy_dir(self, history=True) -> Path:
        root = Path(tempfile.mkdtemp(prefix="sv2-replay-"))
        (root / "home").mkdir()
        data = root / "copy"
        data.mkdir()
        write_copy(data, history)
        return data

    def test_before_and_v2_run_on_a_synthetic_copy(self):
        data = self.copy_dir()
        before = self.run_policy(data, "before")
        v2 = self.run_policy(data, "v2-nodrain")
        # #170 stage 4: the notes now always say where each pool's owner rate comes from; nothing else is noted here
        self.assertTrue(all(n.startswith("owner rate") or "usage.db" in n for n in before["notes"]), before["notes"])
        self.assertEqual(set(v2["actual_7d"]["pools"]), {"claude", "claude#b", "codex", "anthropic-api"})
        self.assertAlmostEqual(sum(x["share"] for x in v2["replay_share"].values() if x["share"]), 100.0, delta=0.5)
        eq = collections.Counter()
        for k, v in v2["eq_by_pool_kind"].items():
            if not k.endswith("|drain"):
                eq[k.split("|")[0]] += v
        for pool, x in v2["replay_share"].items():               # every kind of a pool summed, not the last one
            self.assertAlmostEqual(x["eq"], eq.get(pool, 0.0), delta=0.2 * max(1, len(eq)))
        self.assertIn("claude#b", v2["projected_end"])
        p = self.replay(data, "--compare", str(data.parent / "out" / "before.json"),
                        str(data.parent / "out" / "v2-nodrain.json"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Claude B", p.stdout)
        self.assertIn("check v2-nodrain:", p.stdout)
        self.assertEqual(before["calls"], v2["calls"])
        self.assertGreater(before["calls"], 0)
        # v2 paces the grant from the first sample; today's ranking may or may not use it
        self.assertGreater(v2["api_spent_usd"], 0)
        self.assertTrue(v2["trace"] and "L" in v2["trace"][0])
        ends = {(e["lane"], e["window"]): e["used_pct"] for e in v2["window_ends"]}
        self.assertIn(("claude#b", "all"), ends)               # B's week ended inside the replay and was recorded

    def test_missing_history_degrades_with_a_note(self):
        data = self.copy_dir(history=False)
        r = self.run_policy(data, "v2-nodrain")
        self.assertTrue(any("readings from scarcity.json only" in n for n in r["notes"]), r["notes"])
        self.assertGreater(r["calls"], 0)

    def test_refuses_the_live_home_and_writing_into_the_copy(self):
        data = self.copy_dir()
        base = ["--repo", str(ROOT), "--policy", "before", "--start", str(START), "--end", str(START + 40 * H)]
        # the copy's folder is CORTADOS_HOME (a live home): refused before anything is read
        p = self.replay(data, *base, "--data", str(data), "--db", str(data / "router-copy.db"),
                        "--out", str(data.parent / "o.json"), env_extra={"CORTADOS_HOME": str(data)})
        self.assertEqual(p.returncode, 2)
        self.assertIn("refused", p.stderr)
        self.assertIn("live state directory", p.stderr)
        # a fake ~ whose .cortados holds the db: refused the same way
        fake_home = data.parent / "fakehome"
        (fake_home / ".cortados").mkdir(parents=True)
        db = fake_home / ".cortados" / "router.db"
        db.write_bytes((data / "router-copy.db").read_bytes())
        p = self.replay(data, *base, "--data", str(data), "--db", str(db), "--out", str(data.parent / "o.json"),
                        home=fake_home)
        self.assertEqual(p.returncode, 2)
        self.assertIn("live state directory", p.stderr)
        # the result may not be written into the copy's folder
        p = self.replay(data, *base, "--data", str(data), "--db", str(data / "router-copy.db"),
                        "--out", str(data / "o.json"))
        self.assertEqual(p.returncode, 2)
        self.assertIn("inside the input folder", p.stderr)
        self.assertFalse((data / "o.json").exists())

    def test_db_is_opened_read_only(self):
        rp = script("scarcity_v2_replay")
        data = self.copy_dir()
        con = rp.open_db(data / "router-copy.db")
        try:
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("DELETE FROM routes")
        finally:
            con.close()


class EqualPace(Replay):
    """#170 stage 4 (docs/SCARCITY-V2-EQUAL-PACE-PLAN.md "Stage 4", review round 1 E-H)."""

    # the base class's tests run once, in Replay
    test_before_and_v2_run_on_a_synthetic_copy = None
    test_missing_history_degrades_with_a_note = None
    test_refuses_the_live_home_and_writing_into_the_copy = None
    test_db_is_opened_read_only = None

    def compare(self, *results):
        d = Path(tempfile.mkdtemp(prefix="sv2-cmp-"))
        paths = []
        for i, r in enumerate(results):
            (d / f"{i}.json").write_text(json.dumps(r))
            paths.append(str(d / f"{i}.json"))
        p = self.replay(d / "x", "--compare", *paths)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_equal_pace_policy_runs_with_the_new_pools(self):
        data = self.copy_dir()
        edit_reading(data, add_vendor_lanes)
        (data / "unit-cost.json").write_text(json.dumps(
            {"pools": {"antigravity:gemini": {"eq_per_pct": 3.0, "confidence": "good"}}}))
        files = {f.name: f.read_bytes() for f in data.iterdir()}
        before = self.run_policy(data, "before", "--local-capacity-eq-h", "pro=2")
        got = self.run_policy(data, "equal-pace", "--local-capacity-eq-h", "pro=2")
        new = {"cursor", "antigravity:gemini", "antigravity:claude-gpt", "local:pro"}
        for r in (before, got):
            self.assertLessEqual(new, set(r["projected_end"]))
        self.assertEqual(got["policy"], "equal-pace")
        self.assertEqual(got["calls"], before["calls"])
        al = got["trace"][0]["alloc"]
        self.assertEqual(al["pools"]["claude"]["cap"], 95.0)                       # the shipped uniform cap
        self.assertEqual(al["pools"]["cursor"]["K"], 0.2)
        self.assertIn("antigravity:gemini", al["pools"])
        self.assertFalse(al["pools"]["antigravity:gemini"]["gated"])               # 5-hour windows are not simulated
        self.assertEqual(al["excluded"].get("antigravity:claude-gpt"), "unsized")  # no K prior (E3): never guessed
        self.assertAlmostEqual(al["pools"]["local:pro"]["capacity_eq_h"], 2.0, places=4)
        out = self.compare(before, got)
        for name in ("Cursor", "Antigravity gemini", "Antigravity claude-gpt", "local:pro"):
            self.assertIn(name, out)
        self.assertIn("today end %", out)
        self.assertIn("equal-pace end %", out)
        self.assertIn("owner", out)
        self.assertIn("routed", out)
        self.assertEqual(files, {f.name: f.read_bytes() for f in data.iterdir()})  # the copy is input only
        table = json.loads((ROOT / "tables/routing-table.json").read_text())
        self.assertIs(table["selection"]["scarcity_v2"]["enabled"], False)

    def test_cursor_takes_and_is_charged_for_work_its_route_qualifies_for(self):
        data = self.copy_dir()
        edit_reading(data, add_vendor_lanes)
        edit_reading(data, set_used(claude=97, claude_b=97, codex=97))
        edit_reading(data, lambda l: l.pop("anthropic-api"))          # or the grant's own pace takes it all
        lanes = data.parent / "vendor-lanes.json"
        lanes.write_text(json.dumps({"cursor": {"auto": True, "binary": "/usr/bin/false"}}))
        r = self.run_policy(data, "equal-pace", "--vendor-lanes", str(lanes))
        self.assertGreater(r["eq_by_pool_kind"].get("cursor|routed", 0), 0)
        self.assertGreater(r["projected_end"]["cursor"]["used_pct"], 1.0)
        # without the file no vendor lane has a route (the owner's own ~/.config switch is never read)
        off = self.run_policy(data, "equal-pace")
        self.assertNotIn("cursor|routed", off["eq_by_pool_kind"])

    def test_pins_follow_the_controllers_account_weights(self):
        data = self.copy_dir()
        edit_reading(data, set_used(claude=96, claude_b=20))
        r = self.run_policy(data, "equal-pace")
        self.assertGreater(r["eq_by_pool_kind"].get("claude#b|pin", 0), 0)
        self.assertNotIn("claude|pin", r["eq_by_pool_kind"])
        self.assertEqual(r["pins_by"], {"controller": r["pins_by"]["controller"]})

    def test_owner_rate_is_measured_per_account_from_the_history(self):
        data = self.copy_dir()
        edit_reading(data, add_vendor_lanes)
        # A moves 0.6 %/h of which the ledger explains 0.2 %/h (Sonnet 5, $2 per weighted Mtok, K 12.5); B 0.1 %/h
        write_history(data, {"claude": 0.6, "claude#b": 0.1, "cursor": 0.02})
        write_usage_db(data, [(START - (47 - i) * H - 600, "claude-code", "claude-sonnet-5", 1250000, 0, 0, 0, "claude")
                              for i in range(48)])
        r = self.run_policy(data, "before", "--owner-rate", "0.05", "--owner-rate", "claude=9")
        rates = r["owner_rates"]
        self.assertAlmostEqual(rates["claude"]["pct_per_h"], 0.4, delta=0.02)
        self.assertAlmostEqual(rates["claude#b"]["pct_per_h"], 0.1, delta=0.02)
        self.assertAlmostEqual(rates["cursor"]["pct_per_h"], 0.02, delta=0.002)
        self.assertEqual({p for p in rates if rates[p]["source"] == "measured"}, {"claude", "claude#b", "cursor"})
        self.assertEqual(rates["codex"], {"pct_per_h": 0.05, "source": "--owner-rate"})
        notes = " | ".join(r["notes"])
        self.assertIn("owner rate measured from the history: claude 0.4", notes)
        self.assertIn("owner rate from --owner-rate (no measurable span): ", notes)
        self.assertIn("--owner-rate ignored", notes)
        # the owner's rate is in the simulated usage: A's window (open, 150 h to its reset), B's (reset after 30 h)
        self.assertAlmostEqual(r["pace"]["claude"]["owner_pct"], 60.0, delta=3)
        self.assertAlmostEqual(r["pace"]["claude#b"]["owner_pct"], 3.0, delta=0.6)

    def test_no_ledger_or_span_means_no_measurement_and_a_note(self):
        data = self.copy_dir()
        write_history(data, {"claude": 0.6})
        r = self.run_policy(data, "before")
        self.assertEqual(r["owner_rates"]["claude"], {"pct_per_h": 0.0, "source": "none"})
        self.assertTrue(any("usage.db" in n for n in r["notes"]), r["notes"])
        self.assertTrue(any(n.startswith("owner rate 0") for n in r["notes"]), r["notes"])

    def test_lanes_tick_on_their_own_cadence(self):
        data = self.copy_dir()
        edit_reading(data, add_vendor_lanes)
        r = self.run_policy(data, "equal-pace")
        want = {"claude": 1200, "claude#b": 1200, "codex": 1200, "cursor": 2100, "antigravity": 2100,
                "anthropic-api": 300}
        self.assertEqual({k: v["interval_s"] for k, v in r["ticks"].items()}, want)
        for lane, every in want.items():
            at = r["ticks"][lane]["fetched_at"]
            self.assertGreater(len(at), 5)
            self.assertEqual({round(b - a, 3) for a, b in zip(at, at[1:])}, {float(every)}, lane)

    def test_grant_absent_or_expired_still_replays(self):
        for change in (lambda l: l.pop("anthropic-api"),
                       lambda l: l["anthropic-api"]["windows"][0].update(reset_epoch=START - H, resets_in_h=0.0),
                       lambda l: l["anthropic-api"].update(windows=[])):
            data = self.copy_dir()
            edit_reading(data, change)
            r = self.run_policy(data, "equal-pace")
            self.assertGreater(r["calls"], 0)
            self.assertNotIn("anthropic-api", r["calls_by_pool"])
            self.assertTrue(any("grant" in n for n in r["notes"]), r["notes"])

    def result(self, ends, baseline=None, L=60.0, idle=(), **kw):
        """A compact result as the replay writes it: each pool's end and its owner-only baseline."""
        pools = {p: {"end_pct": e, "owner_pct": 10.0, "routed_pct": 20.0, "at": "reset", "qualified": True,
                     "planned": True, "spend_down": p == "anthropic-api", "cap": 95.0,
                     "baseline_pct": (baseline or {}).get(p, 5.0)} for p, e in ends.items()}
        share = {p: {"eq": 1.0, "share": 25.0} for p in pools}
        return {"policy": "equal-pace", "notes": [], "actual_7d": {"pools": share}, "replay_share": share,
                "projected_end": {p: {"used_pct": e, "at": "reset"} for p, e in ends.items()}, "pace": pools,
                "level": {"L": L}, "idle_room": list(idle),
                "idle_evidence": {"ticks": 9, "qualified": sorted(pools), "measured": sorted(pools), "hours": 3}, **kw}

    def test_within_five_points_check_passes_on_a_balanced_synthetic_week_and_fails_on_an_unbalanced_one(self):
        ok = self.compare(self.result({"claude": 58.0, "claude#b": 60.0, "codex": 62.5}))
        self.assertRegex(ok, r"check 1 \(equal-pace\).*spread 4\.5 points.*PASS")
        bad = self.compare(self.result({"claude": 58.0, "claude#b": 60.0, "codex": 64.0}))
        self.assertRegex(bad, r"check 1 \(equal-pace\).*spread 6\.0 points.*FAIL")
        # E-H: the owner alone brings A to or past the water level: A is out of the check, and named
        out = self.compare(self.result({"claude": 90.0, "claude#b": 60.0, "codex": 62.0}, {"claude": 88.0}))
        self.assertRegex(out, r"check 1 \(equal-pace\).*PASS")
        self.assertRegex(out, r"excluded.*Claude A")
        # ... at exactly the level too; one point below it stays in
        for f, want in ((60.0, "PASS"), (59.0, "FAIL")):
            self.assertRegex(self.compare(self.result({"claude": 90.0, "claude#b": 60.0, "codex": 62.0}, {"claude": f})),
                             rf"check 1 \(equal-pace\).*{want}")
        # a saturated level (L 100) is the pool's own cap
        out = self.compare(self.result({"claude": 99.0, "claude#b": 93.0, "codex": 92.0}, {"claude": 96.0}, L=100.0))
        self.assertRegex(out, r"check 1 \(equal-pace\).*PASS")
        # a spend-down pool is paced to its stop line, a pool nobody could use or plan is not compared
        r = self.result({"anthropic-api": 99.0, "claude#b": 60.0, "codex": 62.0, "cursor": 1.0, "antigravity:gemini": 2.0})
        r["pace"]["cursor"]["qualified"] = False
        r["pace"]["antigravity:gemini"]["planned"] = False
        self.assertRegex(self.compare(r), r"check 1 \(equal-pace\).*PASS")
        # fewer than two pools left is no evidence, never a PASS
        self.assertRegex(self.compare(self.result({"claude": 90.0, "codex": 60.0}, {"claude": 88.0})),
                         r"check 1 \(equal-pace\).*n/a")

    def test_no_unused_pool_check(self):
        rp = script("scarcity_v2_replay")
        tick = lambda a, b: {"claude": {"cap": 95.0, "F": a}, "codex": {"cap": 95.0, "F": b},
                             "local:pro": {"kind": "capacity"}}
        h = int(START // 3600)
        idle = rp.idle_room([(h, tick(96.0, 40.0)), (h + 1, tick(96.0, 90.0)), (h + 2, tick(95.0, 40.0)),
                             (h + 3, tick(96.0, 40.0)), (h + 4, tick(96.0, 89.9))],
                            {h: {"codex"}, h + 1: {"codex"}, h + 2: {"codex"}, h + 3: {"claude"}, h + 4: {"codex"}},
                            {h: {"claude"}})
        # h+1: exactly 5 points of room; h+2: nobody over its cap; h+3: codex had no qualifying route
        self.assertEqual([(x["hour"], x["pool"], x["over"], x["over_took_work"]) for x in idle],
                         [(h * 3600, "codex", ["claude"], True), ((h + 4) * 3600, "codex", ["claude"], False)])
        out = self.compare(self.result({"claude": 60.0, "codex": 60.0}, idle=idle))
        self.assertRegex(out, r"check 2 \(equal-pace\).*FAIL")
        self.assertIn(rp.hour_label(h * 3600), out)
        self.assertIn(rp.hour_label((h + 4) * 3600), out)
        self.assertRegex(self.compare(self.result({"claude": 60.0, "codex": 60.0})), r"check 2 \(equal-pace\).*PASS")

    def test_no_unused_pool_check_end_to_end(self):
        data = self.copy_dir()
        edit_reading(data, set_used(claude=97, claude_b=20, codex=18))
        r = self.run_policy(data, "before")
        self.assertTrue(any(x["pool"] == "codex" and "claude" in x["over"] for x in r["idle_room"]), r["idle_room"][:3])
        data = self.copy_dir()
        self.assertEqual(self.run_policy(data, "equal-pace")["idle_room"], [])

    def test_checks_without_evidence_are_na_never_pass(self):
        rp = script("scarcity_v2_replay")
        ends = {"claude": 60.0, "codex": 60.0}
        two = {"claude": {"cap": 95.0, "F": 40.0}, "codex": {"cap": 95.0, "F": 50.0}}
        h = int(START // 3600)
        ok = rp.idle_evidence([(h, two)], {h: {"codex"}})
        self.assertEqual(ok, {"ticks": 1, "qualified": ["codex"], "measured": ["claude", "codex"], "hours": 1})
        cases = (("no readings", [], {h: {"codex"}}),
                 ("no qualifying demand", [(h, two)], {}),
                 ("no measurable pool", [(h, {"local:pro": {"kind": "capacity"}})], {h: {"codex"}}),
                 ("only one measurable pool", [(h, {"codex": two["codex"]})], {h: {"codex"}}),
                 ("no hour", [(h, two)], {h: {"cursor"}}),            # demand only on a pool nobody measures
                 ("no hour", [(h, two)], {h + 5: {"codex"}}))          # readings and demand never in one hour
        for why, ticks, qual in cases:
            self.assertEqual(rp.idle_room(ticks, qual, {}), [])
            out = self.compare(self.result(ends, idle_evidence=rp.idle_evidence(ticks, qual)))
            self.assertRegex(out, rf"check 2 \(equal-pace\).*n/a \(insufficient evidence: {why}")
            self.assertNotRegex(out, r"check 2 \(equal-pace\).*PASS")
            self.assertRegex(out, r"overall \(equal-pace\): n/a")
        old = self.result(ends)
        del old["idle_evidence"]                                       # a result that does not carry its evidence
        self.assertRegex(self.compare(old), r"check 2 \(equal-pace\).*n/a")
        # check 1: no pool, or one pool, with qualifying demand
        for q, why in ((set(), "no pool"), ({"codex"}, "only Codex")):
            r = self.result(ends)
            for p in r["pace"]:
                r["pace"][p]["qualified"] = p in q
            out = self.compare(r)
            self.assertRegex(out, rf"check 1 \(equal-pace\).*n/a \(insufficient evidence: {why}")
            self.assertRegex(out, r"overall \(equal-pace\): n/a")
        self.assertRegex(self.compare(self.result(ends)), r"overall \(equal-pace\): PASS")
        self.assertRegex(self.compare(self.result({"claude": 60.0, "codex": 70.0})), r"overall \(equal-pace\): FAIL")
        # a finding is a finding even when the other check has no evidence
        self.assertRegex(self.compare(self.result({"claude": 60.0, "codex": 70.0}, idle_evidence={})),
                         r"overall \(equal-pace\): FAIL")

    def test_a_replay_without_demand_passes_nothing(self):
        data = self.copy_dir()
        con = sqlite3.connect(data / "router-copy.db")
        con.execute("DELETE FROM routes")
        con.commit()
        con.close()
        out = self.compare(self.run_policy(data, "equal-pace"))
        self.assertRegex(out, r"check 1 \(equal-pace\).*n/a")
        self.assertRegex(out, r"check 2 \(equal-pace\).*n/a")
        self.assertNotIn("PASS", out)

    def test_refuses_live_paths_for_the_new_inputs(self):
        data = self.copy_dir()
        live = data.parent / "home" / ".cortados"
        live.mkdir()
        for flag, name in (("--usage-db", "usage.db"), ("--vendor-lanes", "vendor-lanes.json")):
            (live / name).write_text("{}")
            p = self.replay(data, "--repo", str(ROOT), "--data", str(data), "--db", str(data / "router-copy.db"),
                            "--policy", "equal-pace", "--out", str(data.parent / "o.json"), flag, str(live / name))
            self.assertEqual(p.returncode, 2, flag)
            self.assertIn("live state directory", p.stderr)

    def test_bad_numbers_are_refused(self):
        data = self.copy_dir()
        for flag, v in (("--owner-rate", "claude=-1"), ("--owner-rate", "nan"), ("--owner-rate", "nopool=1"),
                        ("--local-capacity-eq-h", "-2"), ("--local-capacity-eq-h", "pro=x")):
            p = self.replay(data, "--repo", str(ROOT), "--data", str(data), "--db", str(data / "router-copy.db"),
                            "--policy", "equal-pace", "--out", str(data.parent / "o.json"), f"{flag}={v}")
            self.assertEqual(p.returncode, 2, (flag, v, p.stderr))
            self.assertFalse((data.parent / "o.json").exists())


class LiveGuard(unittest.TestCase):
    """The one live-home guard of the scarcity v2 scripts, on FAKE homes only."""

    def test_the_live_directory_itself_is_refused_and_every_way_to_name_it(self):
        sr = script("scarcity_v2_shadow_report")
        self.assertIs(script("scarcity_v2_replay").refuse_live, sr.refuse_live)
        root = Path(tempfile.mkdtemp(prefix="sv2-guard-"))
        home, other = root / "home", root / "other"
        for d in (home / ".cortados" / "sub", other, root / "copy"):
            d.mkdir(parents=True)
        (home / ".cortados" / "scarcity.json").write_text("{}")
        (root / "link-live").symlink_to(home / ".cortados")
        (root / "link-home").symlink_to(home)
        (root / "copy" / "linked.json").symlink_to(home / ".cortados" / "scarcity.json")
        (root / "copy-2").mkdir()
        live = [home / ".cortados", home / ".cortados" / "scarcity.json", home / ".cortados" / "sub" / "new.json",
                home / "x" / ".." / ".cortados", root / "link-live", root / "link-live" / "router.db",
                root / "link-home" / ".cortados", root / "copy" / "linked.json", other, other / "router.db"]
        for named_home in (home, root / "link-home"):                  # symlinks on the guard's own side too
            for state in (other, root / "link-other"):
                if not state.exists():
                    state.symlink_to(other)
                with mock.patch.dict(os.environ, {"HOME": str(named_home), "CORTADOS_HOME": str(state)}):
                    for p in live:
                        self.assertIn("live state directory", sr.refuse_live(p) or "", str(p))
                    for p in (root / "copy", root / "copy" / "router.db", home, root / "copy-2" / "none.json"):
                        self.assertIsNone(sr.refuse_live(p), str(p))
        if (home / ".CORTADOS").exists():                              # a case-insensitive volume (macOS)
            with mock.patch.dict(os.environ, {"HOME": str(home), "CORTADOS_HOME": ""}):
                self.assertIn("live state directory", sr.refuse_live(home / ".CORTADOS" / "router.db") or "")

    def test_the_replay_refuses_the_live_directory_as_data_and_linked_inputs(self):
        r = Replay("test_db_is_opened_read_only")
        data = r.copy_dir()
        home = data.parent / "home"
        live = home / ".cortados"
        live.mkdir()
        for f in list(data.iterdir()):
            (live / f.name).write_bytes(f.read_bytes())
        (data.parent / "link").symlink_to(live)
        linked = data.parent / "linked"                                # a "copy" whose scarcity.json is the live file
        linked.mkdir()
        for f in data.iterdir():
            (linked / f.name).write_bytes(f.read_bytes())
        (linked / "scarcity.json").unlink()
        (linked / "scarcity.json").symlink_to(live / "scarcity.json")
        for d in (live, data.parent / "link", linked):
            p = r.replay(data, "--repo", str(ROOT), "--data", str(d), "--db", str(data / "router-copy.db"),
                         "--policy", "before", "--out", str(data.parent / "o.json"), home=home)
            self.assertEqual(p.returncode, 2, str(d))
            self.assertIn("live state directory", p.stderr)
            self.assertFalse((data.parent / "o.json").exists())

    def test_compare_refuses_any_live_result_before_opening_one(self):
        r = Replay("test_db_is_opened_read_only")
        data = r.copy_dir()
        live = data.parent / "home" / ".cortados"
        live.mkdir()
        (live / "r.json").write_text("{}")
        (data.parent / "link.json").symlink_to(live / "r.json")
        for bad in (live / "r.json", data.parent / "link.json"):
            # the first input does not exist: a refusal (2), not a traceback, shows every input is guarded before any open
            p = r.replay(data, "--compare", str(data.parent / "missing.json"), str(bad), home=data.parent / "home")
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertIn("live state directory", p.stderr)


class ShadowReport(unittest.TestCase):
    def test_prints_reading_age_percentiles_and_held_counts_per_pool(self):
        sr = script("scarcity_v2_shadow_report")
        db = Path(tempfile.mkdtemp(prefix="sv2-shadow-")) / "copy.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE routes (ts REAL, band TEXT, lane TEXT, model TEXT, v2_pick TEXT, v2_shadow TEXT, "
                    "reading_age_s REAL)")
        for i in range(1, 101):
            rec = {"pick": {"lane": "codex"}, "agree": True, "alloc": {"L": 50, "flex": 1, "pools": {
                "codex": [1.0, 95, 50, START + i - 10 * i] + (["held"] if i <= 3 else []),
                "claude": [0.0, 95, 96, START, "gated", "held"], "local:pro": [0.0, "capacity", 2.0, 30]}}}
            con.execute("INSERT INTO routes VALUES (?,?,?,?,?,?,?)",
                        (START + i, "R2", "codex", "m", "codex/m", json.dumps(rec), 10.0 * i if i != 50 else None))
        con.commit()
        con.close()
        r = sr.report(db, 24)
        self.assertEqual(r["reading_age_s"]["codex"], {"n": 99, "null": 1, "p50": 510.0, "p90": 910.0, "p99": 1000.0, "max": 1000.0})
        self.assertEqual(r["pools"]["codex"]["held"], 3)
        self.assertEqual(r["pools"]["codex"]["n"], 100)
        self.assertEqual(r["pools"]["claude"]["held"], 100)
        self.assertEqual(r["pools"]["local:pro"]["held"], 0)
        out = sr.text(r)
        self.assertIn("reading_age_s", out)
        self.assertRegex(out, r"codex .*510.*910.*1000.*1000")
        self.assertRegex(out, r"held.*")

    def test_a_copy_without_the_age_column_still_reports(self):
        sr = script("scarcity_v2_shadow_report")
        db = Path(tempfile.mkdtemp(prefix="sv2-shadow-")) / "copy.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE routes (ts REAL, band TEXT, lane TEXT, model TEXT, v2_pick TEXT, v2_shadow TEXT)")
        con.execute("INSERT INTO routes VALUES (?,?,?,?,?,?)", (START, "R2", "codex", "m", None, json.dumps(
            {"pick": None, "agree": False, "alloc": {"L": 1, "pools": {"codex": [1.0, 95, 50]}}})))
        con.commit()
        con.close()
        r = sr.report(db, 24)
        self.assertEqual(r["reading_age_s"], {})
        self.assertEqual(r["pools"]["codex"], {"n": 1, "held": 0})
        self.assertIn("no reading_age_s", sr.text(r))


if __name__ == "__main__":
    unittest.main()
