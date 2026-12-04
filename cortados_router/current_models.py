"""Reviewed succession policy; no name/version guessing and no state or I/O.

The caller supplies only alternatives which clear quality, availability, intact
input, admission and standardized remaining-capacity checks. Explicit pins and
reviewer selection do not call this preference.
"""
from __future__ import annotations


def legacy_routes(candidates: list[dict], config: dict, with_room: list[dict]) -> list[dict]:
    """Return legacy routes to skip while a qualifying current route has room."""
    if config.get("enabled") is not True:
        return []
    successions = config.get("successions") or {}
    if not any(c.get("family") not in successions for c in with_room):
        return []
    return [c for c in candidates if c.get("family") in successions]
