"""Canonical cache-reading validity, without sampling, I/O or clock reads."""
from __future__ import annotations

import math
from typing import Any


def _epoch(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def held_max_age_s(lane: str) -> float:
    """The display-stale budget follows the lane's poll cadence, including account lanes (#170 round 2: this no
    longer bounds `held` itself, which instead runs until the binding window's own reset_epoch)."""
    from cortados_router import scarcity
    intervals = scarcity.POLL_INTERVAL
    interval = intervals.get(lane, intervals.get(lane.split("#", 1)[0], 900))
    return float(interval * scarcity.HOLD_MAX_AGE_FACTOR)


def reading_state(lane: str, v: dict, max_age_s: float, now: float) -> dict:
    """Describe a retained good reading; a failed probe never renews its age.

    `held` (#170 round 2 revision): a failed try holds the last good reading's figures until that reading's own
    BINDING WINDOW resets (used % cannot fall before a reset) — not for a fixed 3xPOLL_INTERVAL age. `stale` is a
    separate, purely cosmetic flag (age_s >= held_max_age_s(lane)) that marks the display state and zeroes expiring
    credit; it never governs `held`. `fresh` keeps today's shape: a good reading younger than `max_age_s` and not
    failed. Managed-local telemetry and extended skips retain their existing hard expiry (no reset-based hold).
    Spent windows retain their refusal only until their own known reset (`spent_hold`, unchanged by this revision).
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
    skip_stale = bool(sk and now - sk["since"] > scarcity.SKIP_STALE_INTERVALS * (
        scarcity.MIN_INTERVAL.get(lane) or scarcity.MIN_INTERVAL.get(lane.split("#", 1)[0], 900)))
    if skip_stale:
        valid = False
    spent = False
    binding_reset = None
    if fetched is not None and age is not None and age >= 0 and not managed:
        windows = list(v.get("windows") or [])
        # A separately-metered model pool cannot refuse the whole account.
        general = [w for w in windows if isinstance(w, dict) and w.get("pool", "all") == "all"]
        fallback = {"cursor": "cursor-models", "antigravity": "gemini"}.get(lane.split("#", 1)[0])
        windows = general or [w for w in windows if isinstance(w, dict) and w.get("pool") == fallback]
        tightest = v.get("tightest")
        if isinstance(tightest, dict) and v.get("refusing"):
            windows = windows + [{**tightest, "scarcity": 1.0}]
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
        # The binding window for `held`: whichever live window this reading's scarcity/refusing figure came from
        # (the tightest, i.e. highest-scarcity, one) — its own reset_epoch is when that figure stops being a safe
        # lower bound on usage.
        candidates = [w for w in windows if isinstance(w, dict) and not w.get("stale")
                      and _epoch(w.get("reset_epoch")) is not None]
        if candidates:
            tight = max(candidates, key=lambda w: (_epoch(w.get("scarcity")) if _epoch(w.get("scarcity")) is not None else float("-inf")))
            binding_reset = _epoch(tight.get("reset_epoch"))
    held = bool(failed and not managed and not skip_stale and binding_reset is not None and binding_reset > now)
    stale = bool(age is not None and age >= held_max_age_s(lane))
    return {"fresh": bool(valid and not failed), "failed": failed, "held": held,
            "stale": stale, "age_s": age, "fetched_at": fetched, "spent_hold": spent}
