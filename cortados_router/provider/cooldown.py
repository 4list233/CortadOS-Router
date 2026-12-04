"""A short routing cool-down of one vendor model after a request-rate refusal (an HTTP 429 or a capacity error)
or a one-shot that went silent (a stall).

What was measured (2026-12-03, router.db and provider.out): Codex's short-term limit differs between models on the same account,
not by our request count. Cross-account coupling was not measured. gpt-6-astra answered one request a minute with
every one held 100-1700 s while gpt-5.6-luna took
203 requests in the same hours at 4.7 s each; gpt-6.1-sol took 101 requests in one 10-minute window without a stall
and stalled in another with 39. The Codex CLI retries a 429 on its own after 65 s and then every 600 s, so the limit's
window is at most 10 minutes. docs/CODEX-BURST-LIMIT.md has the figures.

So this is a ROUTING exclusion of one (lane, model) for a short while: new conversations and one-shots avoid the model
(routing._choose's soft avoidance, the #95 mechanism, so the least bad route is taken when every qualifying one cools),
a pinned request is untouched, and nothing here reads or writes the usage cache (scarcity.py): a 429 says nothing about
the weekly allowance. The first refusal cools the model BASE_S (a stall, weaker evidence: STALL_BASE_S); one after the
window ended but within MEMORY_S of the last doubles the window, up to MAX_S (the vendor's own retry cadence; longer
would only hide a recovered model). Refusals inside a window are the same episode seen by other turns: they can
extend it, never double it. Recovery: when a window ends, ONE request at a time is let through as a probe (`avoid`);
every other keeps off the model until a turn begun after the last refusal completes cleanly, which clears the record
(`clear`). Process state, a lock, no persistence: a provider restart starts clean, as the refusals are minutes old.

A whole LANE cools the same way when its backend fails to start (#198, kind "start", the model LANE): the outage is the
lane's, not one model's. Only a backend that starts there clears it (Registry._new), so one probe at a time finds out.
A lane's probe is owned by its start-up, not by a clock (#198 review): the decision that took it holds it for
START_PROBE_LEASE_S at most until its backend begins to start; from then on every start in flight on the lane
(`starting`) keeps all other decisions off it until that start ends, whatever it takes, and its end settles the probe
on every path: a start clears the record, an outage renews the window (the server's `note`), anything else gives the
probe back. A probe whose decision never starts a backend is given back by `drop_claims`; a start that hangs is
outlived by START_HOLD_S, the bounded fallback if its owner dies.
"""
from __future__ import annotations

import contextlib
import logging
import threading
import time
from typing import Any

from cortados_router.provider import timeouts

logger = logging.getLogger(__name__)

BASE_S = 120.0          # first refusal: longer than the CLI's first silent retry (65 s), shorter than its 600 s wait
STALL_BASE_S = 60.0     # first stall: one slow answer must not cost a healthy model more than a minute; a real throttle fails
                        # its probe and the window doubles from there
START_BASE_S = 60.0     # a backend that failed to start: the outages seen (2026-12-02, 2026-12-04) come and go within minutes
PROBE_LEASE_S = 60.0    # a probe that reported nothing by then is replaced: S1 + start + the stall limit take under 40 s
# A lane probe's hold from its routing decision to its backend's start: routing, admission and the whole bounded start-up
# (timeouts.START_TOTAL_S) fit in it, so it lapses only when the decision's owner is gone.
START_PROBE_LEASE_S = timeouts.START_TOTAL_S + 60.0
# A start in flight keeps its lane's probe this long at most: longer than any bounded start-up, only a dead owner reaches it.
START_HOLD_S = timeouts.START_TOTAL_S + 30.0
MAX_S = 600.0           # the vendor's own retry cadence, the longest window the evidence supports
MEMORY_S = 2 * MAX_S    # a refusal this long after the last one is a new episode: the window starts over
KINDS = ("rate_limit", "capacity", "stall", "start")
LANE = "*"              # in place of a model: every model of the lane

_lock = threading.Lock()
_state: dict[tuple[str, str], dict[str, Any]] = {}       # (lane, model) -> {until, last, strikes, kind, probe}
_starts: dict[str, dict[object, float]] = {}             # lane -> {start in flight: monotonic deadline}
_claims = threading.local()                              # .lanes: {lane: probe token} this thread routed to, not yet started


def _now(now: float | None) -> float:
    return time.monotonic() if now is None else float(now)


def note(lane: str, model: str, kind: str, *, now: float | None = None) -> float:
    """A refusal of `kind` on `model` of `lane`: start or lengthen its cool-down. Returns the window in seconds."""
    if kind not in KINDS:
        raise ValueError(f"unknown cool-down kind {kind!r}")
    t = _now(now)
    with _lock:
        rec = _state.get((lane, model))
        if rec and t - rec["last"] > MEMORY_S:
            rec = None
        same = bool(rec) and t < rec["until"]               # inside the window: the same episode, not a new strike
        strikes = rec["strikes"] + (0 if same else 1) if rec else 1
        base = {"stall": STALL_BASE_S, "start": START_BASE_S}.get(kind, BASE_S)
        window = min(base * 2 ** (strikes - 1), MAX_S)
        until = t + window
        if same:
            until = max(until, rec["until"])                # weaker evidence never shortens a window
            if kind == "stall":
                until, kind = rec["until"], rec["kind"]     # a herd of stalls neither extends it nor renames it
        _state[(lane, model)] = {"until": until, "last": t, "strikes": strikes, "kind": kind, "probe": None}
        window = until - t
    if model == LANE:
        logger.warning("backend_start: a backend of lane %s failed to start: new routing avoids the lane for %.0f s "
                       "(failure %d of this episode)", lane, window, strikes)
    else:
        logger.warning("codex_burst: %s on %s/%s: new routing avoids the model for %.0f s (refusal %d of this episode)",
                       kind, lane, model, window, strikes)
    return window


def cooling(lane: str, model: str, *, now: float | None = None) -> bool:
    """Whether new routing keeps off `model` of `lane`: its own cool-down, or the whole lane's."""
    t = _now(now)
    with _lock:
        return any(rec is not None and t < rec["until"] for rec in (_state.get((lane, model)), _state.get((lane, LANE))))


def models(*, now: float | None = None) -> list[str]:
    """The model ids cooling now, on any lane, sorted (the ids a routing avoidance names)."""
    t = _now(now)
    with _lock:
        return sorted({model for (lane, model), rec in _state.items() if t < rec["until"] and model != LANE})


def entries(*, now: float | None = None) -> list[dict[str, Any]]:
    """Every live cool-down as metadata (lane, model, kind, strikes, seconds left), for a log line or a view."""
    t = _now(now)
    with _lock:
        return [{"lane": lane, "model": model, "kind": rec["kind"], "strikes": rec["strikes"],
                 "left_s": round(rec["until"] - t, 1)}
                for (lane, model), rec in sorted(_state.items()) if t < rec["until"]]


def refused_since(lane: str, model: str, since: float) -> bool:
    """Whether the model refused or stalled another turn after `since` (a monotonic time) and has not cleared it."""
    with _lock:
        rec = _state.get((lane, model))
        return bool(rec) and rec["last"] > since


def avoid(token: object, *, now: float | None = None) -> list[tuple[str, str]]:
    """The (lane, model) routes a routing decision must keep off: those cooling, and those whose window is over but whose probe is
    another decision's. A free probe is taken for `token` in the same step, so of any number of concurrent decisions
    one may return to the model. The caller must `release` the token once it knows its choice."""
    t = _now(now)
    out = set()
    with _lock:
        for key, rec in list(_state.items()):
            if t - rec["last"] > MEMORY_S:
                del _state[key]                             # a past episode nobody probed
            elif (t < rec["until"] or (rec["probe"] and t < rec["probe"][1] and rec["probe"][0] is not token)
                    or (key[1] == LANE and _start_live(key[0], t))):
                out.add(key)
            else:
                rec["probe"] = (token, t + (START_PROBE_LEASE_S if key[1] == LANE else PROBE_LEASE_S))
    return sorted(out)


def _start_live(lane: str, t: float) -> bool:
    """Under _lock: whether a backend start on `lane` is in flight (and within its START_HOLD_S)."""
    return any(t < until for until in (_starts.get(lane) or {}).values())


def _thread_claims() -> dict[str, object]:
    lanes = getattr(_claims, "lanes", None)
    if lanes is None:
        lanes = _claims.lanes = {}
    return lanes


@contextlib.contextmanager
def starting(lane: str):
    """Around one backend start-up on `lane` (Registry._new): while it runs no other decision probes the lane, however
    long it takes (START_HOLD_S at most), and the lane probe this thread's routing decision took for it is settled at its
    end: given back unless the start cleared the record (a backend started) or an outage renewed it."""
    token = _thread_claims().pop(lane, None)
    mine = object()
    with _lock:
        _starts.setdefault(lane, {})[mine] = time.monotonic() + START_HOLD_S
    try:
        yield
    finally:
        with _lock:
            held = _starts.get(lane) or {}
            held.pop(mine, None)
            if not held:
                _starts.pop(lane, None)
            rec = _state.get((lane, LANE))
            if token is not None and rec is not None and rec["probe"] and rec["probe"][0] is token:
                rec["probe"] = None


def drop_claims() -> None:
    """Give back every lane probe this thread's routing took and no start-up used (the request ended or chose
    otherwise before a backend started): the next decision may probe at once, not after START_PROBE_LEASE_S."""
    lanes = _thread_claims()
    claimed = list(lanes.items())
    lanes.clear()
    with _lock:
        for lane, token in claimed:
            rec = _state.get((lane, LANE))
            if rec is not None and rec["probe"] and rec["probe"][0] is token:
                rec["probe"] = None


def release(token: object, chosen: tuple[str, str] | None) -> None:
    """Give back every probe `token` took, except the (lane, model) it was really routed to, and that lane's own."""
    kept = (chosen, (chosen[0], LANE)) if chosen else ()
    with _lock:
        for key, rec in _state.items():
            if key not in kept and rec["probe"] and rec["probe"][0] is token:
                rec["probe"] = None
        lane_rec = _state.get((chosen[0], LANE)) if chosen else None
        owned = lane_rec is not None and lane_rec["probe"] and lane_rec["probe"][0] is token
    if owned:                                               # its start-up takes the probe over (`starting`)
        _thread_claims()[chosen[0]] = token


def clear(lane: str, model: str, *, since: float | None = None) -> bool:
    """A completed turn on the model: the evidence it answers again; its record goes. True when one was removed.
    `since` is when the turn began: one begun before the last refusal was admitted before it and clears nothing."""
    with _lock:
        rec = _state.get((lane, model))
        if rec is not None and since is not None and since <= rec["last"]:
            return False
        rec = _state.pop((lane, model), None)
    if rec is not None and _now(None) < rec["until"]:
        logger.info("cool-down of %s/%s ends early: it %s", lane, model,
                    "started a backend" if model == LANE else "completed a turn")
    return rec is not None


def reset() -> None:
    """Tests only."""
    with _lock:
        _state.clear()
        _starts.clear()
    _thread_claims().clear()
