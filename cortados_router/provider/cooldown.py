"""A short routing cool-down of one vendor model after a request-rate refusal (an HTTP 429 or a capacity error).

What was measured (2026-12-03, router.db and provider.out): Codex's short-term limit is per model, not per account or
per request count. gpt-6-astra answered one request a minute with every one held 100-1700 s while gpt-5.6-luna took
203 requests in the same hours at 4.7 s each; gpt-6.1-sol took 101 requests in one 10-minute window without a stall
and stalled in another with 39. The Codex CLI retries a 429 on its own after 65 s and then every 600 s, so the limit's
window is at most 10 minutes. docs/CODEX-BURST-LIMIT.md has the figures.

So this is a ROUTING exclusion of one (lane, model) for a short while: new conversations and one-shots avoid the model
(routing._choose's soft avoidance, the #95 mechanism, so the least bad route is taken when every qualifying one cools),
a pinned request is untouched, and nothing here reads or writes the usage cache (scarcity.py): a 429 says nothing about
the weekly allowance. Gradual re-admission: the first refusal cools the model BASE_S; a refusal while it cools, or
within MEMORY_S of the last one, doubles the window up to MAX_S (the vendor's own retry cadence; longer would only hide
a recovered model); a completed turn on the model clears it. Process state, a lock, no persistence: a provider restart
starts clean, as the refusals are minutes old by then.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

BASE_S = 120.0          # first refusal: longer than the CLI's first silent retry (65 s), shorter than its 600 s wait
MAX_S = 600.0           # the vendor's own retry cadence, the longest window the evidence supports
MEMORY_S = 2 * MAX_S    # a refusal this long after the last one is a new episode: the window starts over
KINDS = ("rate_limit", "capacity")

_lock = threading.Lock()
_state: dict[tuple[str, str], dict[str, Any]] = {}       # (lane, model) -> {until, last, strikes, kind}


def _now(now: float | None) -> float:
    return time.monotonic() if now is None else float(now)


def note(lane: str, model: str, kind: str, *, now: float | None = None) -> float:
    """A refusal of `kind` on `model` of `lane`: start or lengthen its cool-down. Returns the window in seconds."""
    if kind not in KINDS:
        raise ValueError(f"unknown cool-down kind {kind!r}")
    t = _now(now)
    with _lock:
        rec = _state.get((lane, model))
        strikes = rec["strikes"] + 1 if rec and t - rec["last"] <= MEMORY_S else 1
        window = min(BASE_S * 2 ** (strikes - 1), MAX_S)
        _state[(lane, model)] = {"until": t + window, "last": t, "strikes": strikes, "kind": kind}
    logger.warning("codex_burst: %s on %s/%s: new routing avoids the model for %.0f s (refusal %d of this episode)",
                   kind, lane, model, window, strikes)
    return window


def cooling(lane: str, model: str, *, now: float | None = None) -> bool:
    with _lock:
        rec = _state.get((lane, model))
        return bool(rec) and _now(now) < rec["until"]


def models(*, now: float | None = None) -> list[str]:
    """The model ids cooling now, on any lane, sorted (the ids a routing avoidance names)."""
    t = _now(now)
    with _lock:
        return sorted({model for (lane, model), rec in _state.items() if t < rec["until"]})


def entries(*, now: float | None = None) -> list[dict[str, Any]]:
    """Every live cool-down as metadata (lane, model, kind, strikes, seconds left), for a log line or a view."""
    t = _now(now)
    with _lock:
        return [{"lane": lane, "model": model, "kind": rec["kind"], "strikes": rec["strikes"],
                 "left_s": round(rec["until"] - t, 1)}
                for (lane, model), rec in sorted(_state.items()) if t < rec["until"]]


def clear(lane: str, model: str) -> bool:
    """A completed turn on the model: the evidence it answers again; its record goes. True when one was removed."""
    with _lock:
        rec = _state.pop((lane, model), None)
    if rec is not None and _now(None) < rec["until"]:
        logger.info("codex_burst: %s/%s completed a turn; its cool-down ends early", lane, model)
    return rec is not None


def reset() -> None:
    """Tests only."""
    with _lock:
        _state.clear()
