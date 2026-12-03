"""Manual reset credits: read-only pacing projection, sampler-owned consumption.

Configuration: tables/manual-resets.json, keyed by lane:pool. Consumption lives
inside scarcity.json and is advanced ONLY under scarcity._write_cache's lock.
Raw vendor percentages/headroom remain admission authority. No vendor calls here.
"""
from __future__ import annotations

import datetime
import json
import math
from typing import Any

# Owner requires a full (100%) meter before action. "Near zero" is <=10%;
# larger drops are not proof. A real vendor quota refusal also proves fullness.
LIMIT = 100.0
NEAR_ZERO = 10.0
STATUS = "reset available: owner action"


def number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def expiry(value: Any) -> float | None:
    if number(value) is not None:
        return float(value)
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.timestamp() if dt.tzinfo is not None else None
    except ValueError:
        return None


def load_config() -> dict:
    """Absent file disables credits; malformed file disables credits, never quota gates."""
    from cortados_router.paths import tables_dir
    try:
        obj = json.loads((tables_dir() / "manual-resets.json").read_text())
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def policy(lane: str, w: dict, now: float, cfg: dict) -> tuple[int, float] | None:
    row = cfg.get(lane + ":" + w.get("pool", "all"))
    if not isinstance(row, dict) or lane.split("#")[0] not in ("claude", "codex"):
        return None
    count, until = row.get("manual_resets"), expiry(row.get("manual_resets_until"))
    reset = number(w.get("reset_epoch"))
    # Only a known long window owns/consumes a grant. Short windows borrow the
    # matching long grant in project; an unrelated future week gets no credit.
    if (type(count) is not int or count < 0 or until is None or now >= until
            or reset is None or reset <= now or reset > until + 60
            or str(w.get("window", "")).lower().startswith("5-hour")):
        return None
    if w.get("window") in ("5h", "5-hour"):
        return None
    return count, until


def key(w: dict) -> str:
    return w.get("pool", "all") + "/" + str(w.get("window", ""))


def record(lane: str, w: dict, rec: dict, now: float, cfg: dict) -> tuple[dict, int] | None:
    pol = policy(lane, w, now, cfg)
    if pol is None:
        return None
    count, until = pol
    old = (rec.get("manual_reset_state") or {}).get(key(w), {})
    # Reordering account lanes must not consume another login's credit.
    if (old.get("until") != until or old.get("reset_epoch") != w.get("reset_epoch")
            or old.get("config_dir") != rec.get("config_dir")):
        old = {}
    consumed = old.get("consumed", 0)
    if type(consumed) is not int or consumed < 0:
        consumed = count  # corrupted state grants no extra capacity
    return old, max(0, count - consumed)


def observe(lane: str, new: dict, previous: dict, now: float) -> dict:
    """Advance a fresh monotonic sample once; caller serializes and atomically saves."""
    cfg = load_config()
    if not cfg and not previous.get("manual_reset_state"):
        return new
    states = dict(previous.get("manual_reset_state") or {})
    if not states and not any(policy(lane, w, now, cfg) is not None for w in new.get("windows") or []):
        return new
    out = {**new, "manual_reset_state": states}
    if new.get("error") or new.get("skip") or number(new.get("fetched_at")) is None:
        return out
    if new.get("config_dir") != previous.get("config_dir") and previous:
        states = {}
        out["manual_reset_state"] = states
    for w in new.get("windows") or []:
        if w.get("stale") or number(w.get("used_pct")) is None:
            continue
        found = record(lane, w, {**out, "manual_reset_state": states}, now, cfg)
        if found is None:
            continue
        old, remaining = found
        stamp = new["fetched_at"]
        if stamp <= old.get("fetched_at", 0):
            continue
        consumed = old.get("consumed", 0)
        armed = bool(old.get("armed"))
        if (not old and not previous.get("error") and not previous.get("skip")
                and new.get("config_dir") == previous.get("config_dir")):
            # Config may be installed after the last full reading. That real
            # reading still proves fullness; installing config is not a sample.
            prior_stamp = number(previous.get("fetched_at"))
            armed = bool(prior_stamp is not None and prior_stamp < stamp and any(
                key(pw) == key(w) and not pw.get("stale")
                and pw.get("reset_epoch") == w.get("reset_epoch")
                and (number(pw.get("used_pct")) or 0) >= LIMIT
                for pw in previous.get("windows") or []))
        armed = armed or bool(previous.get("vendor_exhausted"))
        if armed and remaining and w["used_pct"] <= NEAR_ZERO:
            consumed += 1
            armed = False
        if w["used_pct"] >= LIMIT and remaining:
            armed = True
        states[key(w)] = {"until": policy(lane, w, now, cfg)[1], "reset_epoch": w["reset_epoch"],
                          "config_dir": new.get("config_dir"), "consumed": consumed,
                          "armed": armed, "fetched_at": stamp}
    return out


def project(lane: str, rec: dict, now: float) -> dict:
    """Re-read live policy each decision; never mutate readings or consume credit."""
    cfg = load_config()
    windows = []
    changed = False
    for w in rec.get("windows") or []:
        found = record(lane, w, rec, now, cfg)
        if found is None and str(w.get("window", "")).lower().startswith("5-hour"):
            grants = [record(lane, long, rec, now, cfg) for long in rec.get("windows") or []
                      if long.get("pool", "all") == w.get("pool", "all")]
            found = next((grant for grant in grants if grant is not None), None)
        if found is None:
            windows.append(w)
            continue
        old, remaining = found
        used, elapsed = number(w.get("used_pct")), number(w.get("elapsed_pct"))
        if used is None or elapsed is None:
            windows.append(w)
            continue
        from cortados_router.scarcity import window_view, reading_freshness
        # Capacity is the current vendor window plus the resets still held.
        factor = 1 + remaining
        effective = used / factor
        reset = w["reset_epoch"]
        fetched = number(rec.get("fetched_at")) or now
        span = (reset - fetched) / max(.000001, 1 - elapsed / 100)
        paced = window_view(w["window"], effective, reset, span, fetched)
        blocked = used >= stop_pct({"manual_resets_remaining": remaining}, 99) or bool(rec.get("vendor_exhausted"))
        # A carried-forward meter can hold spending, but cannot justify asking
        # the owner to spend a reset without a current vendor observation.
        fresh, _ = reading_freshness(lane, rec, now=now)
        waiting = blocked and remaining > 0 and not w.get("stale") and fresh
        windows.append({**w, "pacing_used_pct": effective, "capacity_factor": factor,
                        "manual_resets_remaining": remaining,
                        "manual_reset_status": STATUS if waiting else None,
                        "manual_reset_blocked": blocked,
                        **{k: paced[k] for k in ("scarcity", "projected_pct_at_reset",
                                                 "allowance_pct_per_h", "expiring_pct")},
                        "scarcity": 1.0 if blocked else paced["scarcity"]})
        changed = True
    return {**rec, "windows": windows} if changed else rec


def stop_pct(window: dict, default: float) -> float:
    """Owner 2026-12-02: held reset credit overrides near-full stops to 100%."""
    return 100.0 if window.get("manual_resets_remaining", 0) > 0 else default


def spent(window: dict) -> bool:
    return bool(window.get("manual_reset_blocked")) or window.get("used_pct", 0) >= stop_pct(window, 99)


def factor(lane: str, rec: dict, pool: str, now: float) -> float:
    """Effective capacity multiplier; vendor percentages remain raw."""
    view = project(lane, rec, now)
    return min((w.get("capacity_factor", 1) for w in view.get("windows") or []
                if w.get("pool", "all") == pool and "capacity_factor" in w), default=1)
