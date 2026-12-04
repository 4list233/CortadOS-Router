"""Manual reset credits: read-only pacing projection, sampler-owned consumption.

Configuration: tables/manual-resets.json, keyed by lane:pool. Consumption lives
inside scarcity.json and is advanced ONLY under scarcity._write_cache's lock.
Raw vendor percentages/headroom remain admission authority. No vendor calls here.
"""
from __future__ import annotations

import contextlib
import contextvars
import datetime
import json
import math
from typing import Any

# Owner requires a full (100%) meter before action. "Near zero" is <=10%;
# larger drops are not proof. A real vendor quota refusal also proves fullness.
LIMIT = 100.0
NEAR_ZERO = 10.0
STATUS = "reset available: owner action"
# A configured credit that is not applied, and why (usage view and dashboard).
IGNORED = ("reset credit ignored: invalid entry in manual-resets.json",
           "reset credit ignored: its date has expired",
           "reset credit ignored: its date is not this window's end")
UNTIL_SLACK_S = 3600.0      # how far past the window's end a typed date may lie
# A vendor refusal names no window. Any window this full at its last sample may have filled since, so a refusal is
# attributed only when exactly one window is, and that one is at the old spent line (99%).
MAYBE_FULL = 95.0
SURELY_FULL = 99.0

# Lanes one quota move must not choose again. It lives in memory for that move's own routing only (the thread's
# context), so it holds even when the refusal could not be written to the cache. Read by core.candidate_health.
_excluded_lanes: contextvars.ContextVar = contextvars.ContextVar("cortados_excluded_lanes", default=frozenset())


@contextlib.contextmanager
def without_lanes(*lanes: str):
    token = _excluded_lanes.set(_excluded_lanes.get() | frozenset(lanes))
    try:
        yield
    finally:
        _excluded_lanes.reset(token)


def lane_excluded(lane: str) -> bool:
    return lane in _excluded_lanes.get()


def is_short(w: dict) -> bool:
    """A 5-hour window: it waits for its own reset and never asks the owner for a manual one."""
    name = str(w.get("window", "")).lower()
    return name.startswith("5-hour") or name == "5h"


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


def judge(lane: str, w: dict, now: float, cfg: dict) -> tuple[tuple[int, float] | None, str | None]:
    """((count, until), None) of a configured credit that holds for this window, else (None, the fixed reason it is
    ignored); (None, None) when the window has no entry, is short or has no reset ahead."""
    row = cfg.get(lane + ":" + (w.get("pool") or "all"))
    reset = number(w.get("reset_epoch"))
    # Only a known long window owns/consumes a grant. Short windows borrow the
    # matching long grant in project; an unrelated future week gets no credit.
    if (row is None or lane.split("#")[0] not in ("claude", "codex") or is_short(w)
            or reset is None or reset <= now):
        return None, None
    row = row if isinstance(row, dict) else {}
    count, until = row.get("manual_resets"), expiry(row.get("manual_resets_until"))
    if type(count) is not int or count < 0 or until is None:
        return None, IGNORED[0]
    if now >= until:
        return None, IGNORED[1]
    # The entry is for the window that ends at `until`. A later end would grant the same credit again next week.
    if reset > until + 60 or until > reset + UNTIL_SLACK_S:
        return None, IGNORED[2]
    return (count, until), None


def policy(lane: str, w: dict, now: float, cfg: dict) -> tuple[int, float] | None:
    return judge(lane, w, now, cfg)[0]


def ignored_note(lane: str, w: dict, now: float) -> str | None:
    """Why this window's configured credit counts for nothing. Display only: no routing or admission code reads it."""
    return judge(lane, w, now, load_config())[1]


def key(w: dict) -> str:
    return (w.get("pool") or "all") + "/" + str(w.get("window", ""))


def creditable(lane: str, rec: dict, now: float) -> bool:
    """Reset credit needs a current meter: a failed, held or display-stale reading keeps its ordinary hold."""
    from cortados_router.reading_state import reading_state
    from cortados_router.scarcity import reading_freshness
    fresh, _ = reading_freshness(lane, rec, now=now)
    return fresh and not reading_state(lane, rec, 6 * 3600, now)["stale"]


def attribute_refusal(lane: str, rec: dict, windows: list, now: float) -> dict:
    """The vendor refusal as scarcity.json keeps it: the windows it may come from (`blocked`) and the one it does come
    from (`window`, None when the reading cannot tell). Only an attributed long window can prompt or arm a reset."""
    # A carried-forward window, or one that reset since the sample, has no known level: it may be the full one.
    used = {key(w): None if w.get("stale") or (number(w.get("reset_epoch")) or 0) <= now
            else number(w.get("used_pct")) for w in windows}
    full = None
    if creditable(lane, rec, now) and None not in used.values():
        near = [k for k, pct in used.items() if pct >= MAYBE_FULL]
        if len(near) == 1 and used[near[0]] >= SURELY_FULL:
            full = near[0]
    return {"blocked": [full] if full else [key(w) for w in windows], "window": full}


def merge_refusal(old: Any, new: dict) -> dict:
    if not isinstance(old, dict):
        return new
    return {"blocked": sorted(set(old.get("blocked") or []) | set(new["blocked"])),
            "window": new["window"] or old.get("window")}


def refused(rec: dict, w: dict, now: float) -> tuple[bool, bool]:
    """(the recorded refusal covers this window, it is attributed to it). It ends at the window's own reset. An
    unattributable record (not a dict) covers every window and prompts for none."""
    mark = rec.get("vendor_exhausted")
    reset = number(w.get("reset_epoch"))
    if not mark or (reset is not None and reset <= now):
        return False, False
    if not isinstance(mark, dict):
        return True, False
    attributed = mark.get("window") == key(w)
    return attributed or key(w) in (mark.get("blocked") or []), attributed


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
        # Only a refusal attributed to THIS window proves it was full.
        armed = armed or refused(previous, w, now)[1]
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
    if not cfg and not rec.get("vendor_exhausted"):
        return rec
    windows = []
    changed = False
    current = creditable(lane, rec, now)

    def grant(w: dict):
        # No credit from a meter that is not current (failed, held, stale, or a carried-forward window).
        return record(lane, w, rec, now, cfg) if current and not w.get("stale") else None
    for w in rec.get("windows") or []:
        hit, attributed = refused(rec, w, now)
        if hit:
            # The vendor's refusal outranks every meter, with or without credit.
            w = {**w, "manual_reset_blocked": True, "scarcity": 1.0}
            changed = True
        found = grant(w)
        if found is None and is_short(w) and current and not w.get("stale"):
            grants = [grant(long) for long in rec.get("windows") or []
                      if (long.get("pool") or "all") == (w.get("pool") or "all")]
            found = next((g for g in grants if g is not None), None)
        if found is None:
            windows.append(w)
            continue
        _, remaining = found
        used, elapsed = number(w.get("used_pct")), number(w.get("elapsed_pct"))
        if used is None or elapsed is None:
            windows.append(w)
            continue
        from cortados_router.scarcity import window_view
        # Capacity is the current vendor window plus the resets still held.
        factor = 1 + remaining
        effective = used / factor
        reset = w["reset_epoch"]
        fetched = number(rec.get("fetched_at")) or now
        span = (reset - fetched) / max(.000001, 1 - elapsed / 100)
        paced = window_view(w["window"], effective, reset, span, fetched)
        full = used >= stop_pct({"manual_resets_remaining": remaining}, 99)
        blocked = full or hit
        # A manual reset restores the weekly pool: a 5-hour window waits for its own reset, and a refusal that
        # cannot be pinned on this window never asks the owner.
        waiting = (full or attributed) and remaining > 0 and not is_short(w)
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
    return 100.0 if (window.get("manual_resets_remaining") or 0) > 0 else default


def spent(window: dict) -> bool:
    return bool(window.get("manual_reset_blocked")) or window.get("used_pct", 0) >= stop_pct(window, 99)


def factor(lane: str, rec: dict, pool: str, now: float) -> float:
    """Effective capacity multiplier; vendor percentages remain raw."""
    view = project(lane, rec, now)
    return min((w.get("capacity_factor", 1) for w in view.get("windows") or []
                if w.get("pool", "all") == pool and "capacity_factor" in w), default=1)
