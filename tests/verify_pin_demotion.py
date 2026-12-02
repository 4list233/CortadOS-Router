"""Supplement #170 to verify-router (its .claude script is outside worker-owned paths).
Run directly: python3 -B tests/verify_pin_demotion.py. Real core.decide/S1, no inference.
Every configuration/state path controlled here is throwaway; no usage refresh.
"""
import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix="verify-pin-170-") as home:
        os.environ.update(HOME=home, CORTADOS_HOME=home, CORTADOS_TASKS_DIR=home,
                          CORTADOS_SCARCITY_REFRESH="off",
                          CORTADOS_VENDOR_LANES_CONFIG="/nonexistent")
        from cortados_router import core
        from cortados_router.provider import routing
        body = {"model": "claude-sonnet-5", "max_tokens": 64,
                "messages": [{"role": "user", "content": "Rename a local variable and update its unit test."}]}
        result = routing.choose(core, body, client="verify-pin-170", conversation_id="verify-pin-170",
                                run_id="verify-run-170", claude_bin=sys.executable, codex_bin=sys.executable)
        evidence = {k: result.get(k) for k in ("band", "provider", "model", "degraded", "error", "pin_demoted")}
        # A subscription fallback or degraded decision cannot prove an S1-driven route.
        decision = result.get("decision") or {}
        if result.get("degraded") or decision.get("answers") is None or decision.get("engine") == "pin":
            verdict = "BLOCKED"
        elif result.get("error") or result.get("band", "") < "R2" or result.get("pinned"):
            verdict = "FAIL"
        else:
            verdict = "PASS"
        print("Child pin demotion: " + verdict + " " + json.dumps(evidence, sort_keys=True))
        return {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[verdict]


if __name__ == "__main__":
    raise SystemExit(main())
