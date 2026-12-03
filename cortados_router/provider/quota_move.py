"""One bounded, history-preserving bridge retry after a held-reset pool fills.

Only a vendor-error diagnostic can enter this path, never assistant prose.
No tools have been returned for the failed turn; historical results are replayed
as text, not re-executed. The normal router keeps every request policy.
"""
from __future__ import annotations
import time
import logging

logger = logging.getLogger(__name__)

from cortados_router.provider.bridge import BridgeError
from cortados_router.provider import anthropic_wire


class QuotaUnavailable(BridgeError):
    """Known full pool, but no permitted replacement: retryable, not terminal."""


def exhausted(error: Exception) -> bool:
    message = str(error)
    return (message.startswith("the Codex turn ") and message.endswith("(usageLimitExceeded)")) or (
        message.startswith("the headless CLI reported an error: ") and
        any(token in message for token in ("You've hit your limit", "You've hit your usage limit",
                                           "rate_limit_error", "usage_limit_reached")))


def mark(old) -> bool:
    """Persist the real vendor refusal without inventing a usage sample.

    Compare-and-set against the observed sample under the cache owner's lock.
    A successful new vendor sample replaces the refusal normally.
    """
    from cortados_router import scarcity, core, manual_resets
    route = getattr(old, "route", None) or {}
    cand = (route.get("route") or {}).get("chosen") or {}
    lane = cand.get("lane")
    if not lane:
        return False
    rec = (scarcity.current(refresh=False).get("lanes") or {}).get(lane) or {}
    if core._reading_for_other_login(rec, cand):
        return False
    view = manual_resets.project(lane, rec, time.time())
    relevant = [w for w in view.get("windows") or []
                if w.get("pool", "all") in ("all", cand.get("pool") or "all")]
    if not any(w.get("manual_resets_remaining", 0) > 0 for w in relevant):
        return False
    if not isinstance(rec.get("fetched_at"), (int, float)):
        return False
    scarcity._write_cache({}, None, exhausted=(lane, rec["fetched_at"]))
    return True


def move(reg, old, turn, body, wire, error, *, choose, timeout, one_shot):
    """(new session, turn result), None if not eligible; QuotaUnavailable if full.

    Caller holds old.lock. Replacement is published only after its answer exists;
    a failed attempt closes the replacement and leaves the old binding retryable.
    Exactly one reroute/retry; never recurse on a second exhausted backend.
    Success returns new.lock HELD: caller completes history before releasing it.
    """
    if not exhausted(error):
        return None
    try:
        if not mark(old):
            return None
    except Exception as exc:
        raise QuotaUnavailable("subscription exhaustion could not be recorded; retry") from exc
    deadline = time.monotonic() + max(0, timeout)
    def left():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise QuotaUnavailable("subscription quota fallback timed out; retry")
        return remaining
    try:
        route = choose()
        before = ((old.route or {}).get("route") or {}).get("chosen") or {}
        after = ((route.get("route") or {}).get("chosen") or {})
        if (route.get("error") or after.get("lane") == before.get("lane")
                or str(route.get("provider", "")).split("#")[0] not in ("claude-cli", "codex-cli")):
            raise QuotaUnavailable("reset available: owner action; no permitted subscription fallback")
        seed = anthropic_wire.rebuild_transcript(wire.history_messages(body))
        new = reg._new(turn, keep=not one_shot, route=route, scope=getattr(old, "scope", None),
                       wire_path=getattr(old, "wire_path", None), client=getattr(old, "client", None))
        new.lock.acquire()
        try:
            new.history = list(old.history)
            new.rebuild_budget = getattr(old, "rebuild_budget", new.rebuild_budget)
            for name in ("run_id", "run_since", "office_worker", "min_left_pct"):
                if hasattr(old, name):
                    setattr(new, name, getattr(old, name))
            new.send_user(anthropic_wire.rebuild_content(seed, turn), timeout=left())
            result = new.run_turn(left())
            if not one_shot:
                with reg._lock:
                    if reg.sessions.get(old.id) is not old:
                        raise QuotaUnavailable("quota fallback lost its conversation binding; retry")
                    reg.sessions.pop(old.id)
                    reg.sessions[new.id] = new
                if hasattr(new, "set_exit_handler"):
                    new.set_exit_handler(reg._backend_exited)
            if one_shot:
                try:
                    new.close()
                except Exception as exc:
                    logger.warning("quota fallback teardown failed: %s", type(exc).__name__)
            try:
                old.close()
            except Exception as exc:
                logger.warning("quota fallback old backend teardown failed: %s", type(exc).__name__)
            if route.get("route_id") and getattr(reg, "route_note", None):
                try:
                    reg.route_note(route["route_id"], "vendor usage limit reached; reset available: owner action; "
                                   "conversation moved with history to another subscription lane")
                except Exception as exc:
                    logger.warning("quota fallback route note failed: %s", type(exc).__name__)
            return new, result
        except BaseException:
            new.lock.release()
            new.close()
            raise
    except QuotaUnavailable:
        raise
    except Exception as exc:
        raise QuotaUnavailable("reset available: owner action; subscription fallback unavailable") from exc
