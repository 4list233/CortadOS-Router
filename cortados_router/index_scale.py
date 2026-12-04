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
    """Median reference-family ratio; a missing anchor refuses before publication."""
    from statistics import median
    models = anchor.get("models") or {anchor["family"]: anchor["index"]}
    cases = set(ability) | {u for baseline in models.values() for u in baseline}
    scales = {}
    for u in sorted(cases):
        ratios = []
        for family, baseline in models.items():
            try:
                current = _positive(round(100.0 * ability[u][family] / _positive(top[u]), 1))
                ratios.append(current / _positive(baseline[u]))
            except (KeyError, ValueError, TypeError) as exc:
                raise ValueError(f"policy calibration refused: {family} / {u} missing or invalid; previous tables retained") from exc
        scales[u] = median(ratios)
    return scales


def face_floor(scores: dict, value: float) -> float:
    """Cap the converted floor at the weakest still-scored legacy-admitted family.

    The pinned cohort is independent of the current fit; no model-specific exception.
    Missing metadata retains legacy behavior.
    """
    floor = points(scores, value)
    cohort = scores.get("policy_face_cohort", [])
    for row in cohort:
        baseline, current = _positive(row["baseline"]), _positive(row["current"])
        if baseline >= value:
            floor = min(floor, current)
    return floor
