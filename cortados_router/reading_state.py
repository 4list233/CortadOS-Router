"""Canonical cache-reading validity, without sampling, I/O or clock reads."""
from __future__ import annotations

import math
from typing import Any


def _epoch(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def reset_epoch(window: dict) -> float | None:
    """A window's reset_epoch as a float, or None when it has no usable one (then nothing can be held on it)."""
    return _epoch(window.get("reset_epoch"))


def select_binding(windows: list) -> dict | None:
    """The one binding-window rule (ENG-03, #170 round 3), shared by `scarcity._roll` and `reading_state` so a lane's
    (or pool's) figure and its hold never disagree about which window governs: the tightest (highest-scarcity) window
    binds, UNLESS it is <= 0.3 and some window is negative (expiring, unused credit) — then the lowest binds. A 5-hour
    window at 0 never hides a week at -0.9; when nothing is tight, the expiring credit wins. A window without a finite
    numeric `scarcity` ranks lowest and is never the expiring-credit pick, but can still be the sole pick. Returns one
    of the given dicts (by identity) or None for no windows."""
    if not windows:
        return None
    def key(w):
        s = _epoch(w.get("scarcity"))
        return s if s is not None else float("-inf")
    tight = max(windows, key=key)
    if key(tight) <= 0.3:
        finite = [w for w in windows if _epoch(w.get("scarcity")) is not None]
        if finite:
            low = min(finite, key=key)
            if key(low) < 0:
                return low
    return tight


def binding_windows(windows: list, lane: str) -> list:
    """The lane's routing windows, shared by finish, lane_scarcity and the hold.
    General windows win; otherwise only the vendor's default routing pool contributes.
    Display-only info and independently metered sibling pools never bind the lane."""
    windows = [w for w in windows if isinstance(w, dict)]
    general = [w for w in windows if w.get("pool", "all") == "all"]
    fallback = {"cursor": "cursor-models", "antigravity": "gemini"}.get(lane.split("#", 1)[0])
    return general or [w for w in windows if fallback is not None and w.get("pool") == fallback]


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
    from cortados_router.manual_resets import stop_pct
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
    stale = bool(age is not None and age >= held_max_age_s(lane))
    # Reset credit lifts the stop line only on a current meter; a failed or stale one keeps the ordinary hold.
    stop = (lambda w: 99) if failed or stale else (lambda w: stop_pct(w, 99))
    if fetched is not None and age is not None and age >= 0 and not managed:
        all_windows = [w for w in (v.get("windows") or []) if isinstance(w, dict)]
        # The binding window for `held`: the SAME rule _roll binds the lane's figure with (select_binding, ENG-03,
        # #170 round 3), over the same set finish and lane_scarcity roll (general windows, else the default pool) — chosen FIRST, its
        # reset_epoch read second: a week at -0.9 binds over a five-hour window at 0, so the hold expires with the
        # week; a binding window without a reset_epoch gives no hold at all (never pre-filtered away in favour of a
        # non-binding window that has one). That reset is when the figure stops being a safe lower bound on usage.
        binding = select_binding(binding_windows(all_windows, lane))
        if binding is not None:
            binding_reset = reset_epoch(binding)
        # A separately-metered model pool cannot refuse the whole account.
        windows = binding_windows(all_windows, lane)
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
                    (used is not None and used >= stop(w)) or
                    (scarcity_value is not None and scarcity_value >= 1.0)):
                spent = True
                break
    held = bool(failed and not managed and not skip_stale and binding_reset is not None and binding_reset > now)
    return {"fresh": bool(valid and not failed), "failed": failed, "held": held,
            "stale": stale, "age_s": age, "fetched_at": fetched, "spent_hold": spent}
