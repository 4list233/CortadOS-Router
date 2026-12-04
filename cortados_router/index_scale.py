"""Convert legacy policy points to a generated catalog's index units.

The build records one factor per use case relative to a named policy anchor.
Old catalogs have no metadata: identity is the deliberate compatibility path.
Malformed new metadata is an error, not permission to silently restore old floors.
No I/O, model calls or state.
"""
from __future__ import annotations

import math


QUALITY_REFERENCES_HELP = (
    "tiering.quality_references is missing, empty or names no eligible catalog model: add the pinned reference models "
    "for R1, R2, R3 and R4 to routing-table.json, using family names from model-scores.generated.json")


def _family_key(name: str) -> str:
    """A quality-reference name as the catalog's family id (build_tiers.family: lower case, '.' and '_' as '-')."""
    return name.strip().lower().replace(".", "-").replace("_", "-")


def quality_cohort_error(table: dict, models: list) -> str | None:
    """Name every configured band without an eligible pinned model; never accept a partial cohort."""
    refs = (table.get("tiering") or {}).get("quality_references")
    if not isinstance(refs, dict) or not refs:
        return QUALITY_REFERENCES_HELP
    by_score = bool((table.get("selection") or {}).get("ceiling_by_score"))
    eligible = {_family_key(m.get("family", "")) for m in models if by_score or not m["ceiling"]}
    missing = [str(band) for band, fams in refs.items()
               if not isinstance(fams, list) or not any(
                   isinstance(f, str) and _family_key(f) in eligible for f in fams)]
    if missing:
        return QUALITY_REFERENCES_HELP + "; unmatched bands: " + ", ".join(sorted(missing))
    return None


def quality_cohort(table: dict, models: list) -> list:
    """The catalog models tiering.quality_references names that may set the `best` knot; [] when the setting is unusable.
    Shared by the live router, `core.py table` and build_tiers.py, so all three agree on what matches."""
    if quality_cohort_error(table, models):
        return []
    refs = (table.get("tiering") or {}).get("quality_references")
    names = {_family_key(f) for fams in (refs.values() if isinstance(refs, dict) else ())
             if isinstance(fams, list) for f in fams if isinstance(f, str)}
    by_score = bool((table.get("selection") or {}).get("ceiling_by_score"))
    return [m for m in models if _family_key(m.get("family", "")) in names and (by_score or not m["ceiling"])]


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
