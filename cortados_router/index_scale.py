"""Convert legacy policy points to a generated catalog's index units.

The build records one factor per use case relative to a named policy anchor.
Old catalogs have no metadata: identity is the deliberate compatibility path.
Malformed new metadata is an error, not permission to silently restore old floors.
No I/O, model calls or state.
"""
from __future__ import annotations

import math


def _positive(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("policy index scale needs finite positive numbers")
    return value


def factor(scores: dict, use_case: str = "general") -> float:
    if "policy_index_scale" not in scores:
        return 1.0
    scales = scores["policy_index_scale"]
    if not isinstance(scales, dict) or use_case not in scales:
        raise ValueError(f"policy index scale missing {use_case}")
    for name in {"general", *scores.get("use_cases", {})}:
        if name not in scales:
            raise ValueError(f"policy index scale missing {name}")
    for value in scales.values():
        _positive(value)
    return scales[use_case]


def points(scores: dict, value: float, use_case: str = "general") -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("policy points must be finite and nonnegative")
    return value * factor(scores, use_case)


def calibrate(anchor: dict, ability: dict, top: dict) -> dict:
    """Current unnudged anchor / its pinned legacy index, for each use case.

    Round the anchor as index() does: rebuilding the legacy inputs is identity.
    Missing/zero anchor evidence refuses publication rather than guessing a scale.
    """
    family, baseline = anchor["family"], anchor["index"]
    return {u: _positive(round(100.0 * values[family] / _positive(top[u]), 1))
               / _positive(baseline[u]) for u, values in ability.items()}
