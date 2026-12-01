"""Canonical cache-reading validity, without sampling, I/O or clock reads."""
from __future__ import annotations

import math
from typing import Any


def _epoch(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def held_max_age_s(lane: str) -> float:
    """The hold budget follows the lane's poll cadence, including account lanes."""
    from cortados_router import scarcity
    intervals = scarcity.POLL_INTERVAL
    interval = intervals.get(lane, intervals.get(lane.split("#", 1)[0], 900))
    return float(interval * scarcity.HOLD_MAX_AGE_FACTOR)


def reading_state(lane: str, v: dict, max_age_s: float, now: float) -> dict:
    """Describe a retained good reading; a failed probe never renews its age.

    Managed-local telemetry and extended skips retain their existing expiry rules.
    Spent windows retain their refusal only until their own known reset.
    """
    from cortados_router import scarcity
    fetched = _epoch(v.get("fetched_at"))
    age = now - fetched if fetched is not None else None
    valid = age is not None and 0 <= age < max_age_s
    managed = lane == "local" and bool(scarcity._env_get("CORTADOS_LOCAL_RESOURCES_CONFIG"))
    if managed:
        valid = valid and age < min(max_age_s, 120) and now < (_epoch(v.get("expires_at")) or 0)
    tried = _epoch(v.get("tried_at")) or 0
    failed = bool(v.get("error")) and tried > (fetched or 0)
    sk = scarcity.current_skip(v)
    if sk and now - sk["since"] > scarcity.SKIP_STALE_INTERVALS * (
            scarcity.MIN_INTERVAL.get(lane) or scarcity.MIN_INTERVAL.get(lane.split("#", 1)[0], 900)):
        valid = False
    spent = False
    if fetched is not None and age >= 0 and not managed:
        windows = list(v.get("windows") or [])
        # A separately-metered model pool cannot refuse the whole account.
        general = [w for w in windows if isinstance(w, dict) and w.get("pool", "all") == "all"]
        fallback = {"cursor": "cursor-models", "antigravity": "gemini"}.get(lane.split("#", 1)[0])
        windows = general or [w for w in windows if isinstance(w, dict) and w.get("pool") == fallback]
        tightest = v.get("tightest")
        if isinstance(tightest, dict) and v.get("refusing"):
            windows.append({**tightest, "scarcity": 1.0})
        for w in windows:
            if not isinstance(w, dict) or w.get("stale"):
                continue
            reset = _epoch(w.get("reset_epoch"))
            used = _epoch(w.get("used_pct"))
            scarcity_value = _epoch(w.get("scarcity"))
            if reset is not None and reset > now and (
                    (used is not None and used >= 99) or
                    (scarcity_value is not None and scarcity_value >= 1.0)):
                spent = True
                break
    return {"fresh": bool(valid and not failed), "failed": failed,
            "held": bool(valid and failed), "age_s": age, "fetched_at": fetched,
            "spent_hold": spent}
