"""Offline synthetic old/new comparison; run as python -B -m tests.band_shadow.

tests.__init__ isolates machine configuration. No scorer or vendor is called.
Each case assumes 3,000 input + 1,000 output tokens for list-price estimates.
"""
import argparse
from collections import Counter
from contextlib import ExitStack
import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

from cortados_router import core

ROOT = Path(__file__).resolve().parents[1]


def cases():
    for kind in core.WORK_KINDS:
        for band, features in (
            ("R0", (0, 0, 0, 0)), ("R1", (2, 1, 0, 0)),
            ("R2", (3, 2, 0, 2)), ("R3", (3, 3, 0, 3)),
            ("R4", (3, 3, 1, 3)),
        ):
            for unit in ("interactive", "background"):
                for variant in range(6):
                    steps, ambiguity, blast, novelty = features
                    answers = dict(steps=steps, ambiguity=ambiguity, blast_radius=blast,
                                   novelty=novelty, context_size=variant % 3,
                                   parallelizability=variant % 2, outward=False, work_kind=kind,
                                   urgency="now" if unit == "interactive" else "overnight",
                                   needs_clarification=False, parts=variant % 3, diversity=False)
                    yield {"answers": answers, "degraded": False, "engine": "synthetic", "engine_ms": 0}, {
                        "unit_kind": unit, "minimum_band": band, "history_chars": (variant // 3) * 40000}


def run(module, scores, native_only=False):
    with ExitStack() as stack:
        for name, value in (("model_scores", lambda: scores), ("lane_health", lambda: {})):
            stack.enter_context(patch.object(module, name, value))
        routes = tuple((r["provider"], r["model"]) for m in scores["models"] for r in m["reach"]
                       if r["lane"] in ("claude", "codex")) if native_only else None
        return [module.resolve(d, allowed_routes=routes, **kw) for d, kw in cases()]


def summarize(rows):
    models = Counter((r["chosen"]["lane"], r["chosen"]["model"]) for r in rows)
    prices = [r["chosen"].get("price") for r in rows]
    return {"count": len(rows), "bands": dict(Counter(r["band"] for r in rows)),
            "lanes": dict(Counter(r["chosen"]["lane"] for r in rows)),
            "models": {f"{lane}/{model}": n for (lane, model), n in sorted(models.items())},
            "priced": sum(p is not None for p in prices),
            "list_price_total_usd_4k_each": round(sum(p * .004 for p in prices if p is not None), 6),
            "unknown_price_count": sum(p is None for p in prices)}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--baseline-core", required=True)
    p.add_argument("--new-scores", required=True)
    p.add_argument("--native-only", action="store_true")
    args = p.parse_args()
    spec = importlib.util.spec_from_file_location("baseline_core", args.baseline_core)
    baseline = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(baseline)
    baseline.__file__ = core.__file__  # sibling loaders must see the same package, not /tmp
    old = json.loads((ROOT / "tables/model-scores.generated.json").read_text())
    new = json.loads(Path(args.new_scores).read_text())
    before, compatible, refreshed = (run(baseline, old, args.native_only), run(core, old, args.native_only),
                                     run(core, new, args.native_only))
    differences = sum(a != b for a, b in zip(before, compatible))
    print(json.dumps({"old_table_full_decision_differences": differences,
                      "old": summarize(compatible), "new": summarize(refreshed)}, indent=2))
    if differences:
        raise SystemExit("legacy decisions changed")


if __name__ == "__main__":
    main()
