"""scripts/scarcity_v2_replay.py on a SYNTHETIC copy (fixtures only; never a real route log, never a live home): the
replay runs end to end for today's policy and v2, and v2's controller is the router's own scarcity_v2.allocate."""
from __future__ import annotations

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


def write_copy(d: Path) -> None:
    def w(window, used, reset):
        return {"window": window, "used_pct": used, "reset_epoch": reset, "elapsed_pct": 50.0, "resets_in_h": (reset - START) / H}
    lanes = {"claude": {"windows": [w("week (all models)", 25.0, START + 150 * H), w("week (Fable)", 6.0, START + 150 * H)]},
             "claude#b": {"windows": [w("week (all models)", 36.0, START + 30 * H), w("week (Fable)", 4.0, START + 30 * H)]},
             "codex": {"windows": [w("week", 18.0, START + 35 * H)]},
             "anthropic-api": {"windows": [{"window": "grant", "used_pct": 0.0, "reset_epoch": START + 60 * H,
                                            "elapsed_pct": 90.0, "resets_in_h": 60.0}]},
             "cursor": {}, "local": {}, "antigravity": {}}
    (d / "scarcity.json").write_text(json.dumps({"fetched_at": START, "lanes": lanes}))
    (d / "unit-cost.json").write_text(json.dumps({"pools": {}}))
    (d / "scarcity-history.jsonl").write_text(json.dumps({"ts": START - H, "lanes": {}}) + "\n")
    con = sqlite3.connect(d / "router-audit-143.db")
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
    def run_policy(self, data: Path, policy: str) -> dict:
        out = data / f"{policy}.json"
        env = {k: v for k, v in os.environ.items() if not k.startswith("CORTADOS_")}
        env["HOME"] = str(data / "home")                      # the replay makes its own throwaway homes
        p = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/scarcity_v2_replay.py"), "--repo", str(ROOT),
                            "--data", str(data), "--policy", policy, "--out", str(out), "--start", str(START),
                            "--end", str(START + 40 * H), "--demand-from", str(DEMAND_FROM), "--gap", "0", "0"],
                           capture_output=True, text=True, timeout=300, env=env, cwd=str(data))
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        return json.loads(out.read_text())

    def test_before_and_v2_run_on_a_synthetic_copy(self):
        data = Path(tempfile.mkdtemp(prefix="sv2-replay-"))
        (data / "home").mkdir()
        write_copy(data)
        before = self.run_policy(data, "before")
        v2 = self.run_policy(data, "v2-nodrain")
        self.assertEqual(before["calls"], v2["calls"])
        self.assertGreater(before["calls"], 0)
        # v2 paces the grant from the first sample; today's ranking may or may not use it
        self.assertGreater(v2["api_spent_usd"], 0)
        self.assertTrue(v2["trace"] and "L" in v2["trace"][0])
        ends = {(e["lane"], e["window"]): e["used_pct"] for e in v2["window_ends"]}
        self.assertIn(("claude#b", "all"), ends)               # B's week ended inside the replay and was recorded


if __name__ == "__main__":
    unittest.main()
