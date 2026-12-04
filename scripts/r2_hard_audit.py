#!/usr/bin/env python3
"""#149: metadata-only audit of an explicitly supplied JSON route-row export.

No database access, scorer, vendor CLI, configuration changes or request text output.
Run: python3 -B scripts/r2_hard_audit.py /path/to/offline-route-metadata.json
The input is a JSON list of rows, with band, D, answers, hard_rules. SQLite JSON
columns may be serialized strings. Counts describe this export, not the live fleet.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cortados_router import core


def decoded(value, expected):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return None
    return value if isinstance(value, expected) else None


def breakdown(rows):
    """Classify the policy explanation, NOT whether S1 understood the original task.

    Hard = D >= 8, or the current table ceiling_work predicate for the work kind.
    Missing answers at D >= 8 remain visible. This definition is explicit: #149
    did not attach the original query/sample that produced its 39 percent figure.
    A suspected inconsistency needs a full trace, never a claim of log corruption.
    """
    table = core.table()
    ceiling = table["selection"]["ceiling_work"]
    causes = Counter()
    total = r2 = hard = 0
    for row in rows:
        total += 1
        if row.get("band") != "R2":
            continue
        r2 += 1
        difficulty = row.get("D")
        if type(difficulty) is not int:
            causes["missing_difficulty"] += 1
            continue
        answers = decoded(row.get("answers"), dict)
        kind = (answers or {}).get("work_kind")
        frontier = core.ceiling_work_applies(ceiling, kind, difficulty)
        features = decoded(row.get("features"), dict) or {}
        if difficulty < 8 and not frontier:
            continue
        hard += 1
        rules = decoded(row.get("hard_rules"), list)
        if answers is None:
            cause = "missing_answers"
        elif rules is None:
            cause = "missing_rules"
        elif any(isinstance(rule, str) and
                 (("band window" in rule and "lowered to R2" in rule) or
                  "client workload hint caps band at R2" in rule) for rule in rules):
            cause = "recorded_cap"
        elif difficulty >= 9 or answers.get("outward") or features.get("blast_radius") == 3:
            cause = "needs_full_trace"
        elif frontier:
            cause = "r2_label_frontier_requirement"
        elif difficulty == 8:
            cause = "r2_label_r3_index"
        else:
            cause = "needs_full_trace"
        causes[cause] += 1
    return {"rows": total, "r2": r2, "r2_hard": hard,
            "hard_definition": "D>=8 or current ceiling_work predicate",
            "table_version": table["version"], "causes": dict(sorted(causes.items()))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("metadata_json", type=Path)
    args = parser.parse_args()
    rows = json.loads(args.metadata_json.read_text())
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        parser.error("expected a JSON list of route metadata objects")
    print(json.dumps(breakdown(rows), sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
