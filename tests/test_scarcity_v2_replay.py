"""scripts/scarcity_v2_replay.py on a SYNTHETIC copy (fixtures only; never a real route log, never a live home): the
replay runs end to end for today's policy and v2, and v2's controller is the router's own scarcity_v2.allocate."""
from __future__ import annotations

import collections
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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


class Replay(unittest.TestCase):
    def replay(self, data: Path, *args: str, env_extra=None, home=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("CORTADOS_")}
        env["HOME"] = str(home or data.parent / "home")       # the replay makes its own throwaway homes
        env.update(env_extra or {})
        return subprocess.run([sys.executable, "-B", str(ROOT / "scripts/scarcity_v2_replay.py"), *args],
                              capture_output=True, text=True, timeout=300, env=env, cwd=str(data.parent))

    def run_policy(self, data: Path, policy: str) -> dict:
        out = data.parent / "out" / f"{policy}.json"
        out.parent.mkdir(exist_ok=True)
        p = self.replay(data, "--repo", str(ROOT), "--data", str(data), "--db", str(data / "router-copy.db"),
                        "--policy", policy, "--out", str(out), "--start", str(START), "--end", str(START + 40 * H))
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
        self.assertEqual(before["notes"], [])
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
        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            import scarcity_v2_replay as rp
        finally:
            sys.path.remove(str(ROOT / "scripts"))
        data = self.copy_dir()
        con = rp.open_db(data / "router-copy.db")
        try:
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("DELETE FROM routes")
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
