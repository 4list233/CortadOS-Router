"""One bounded, history-preserving bridge retry after a held-reset pool fills.

Only a vendor-error diagnostic can enter this path, never assistant prose.
No tools have been returned for the failed turn; historical results are replayed
as text, not re-executed. The normal router keeps every request policy.
"""
from __future__ import annotations
import time
import logging

logger = logging.getLogger(__name__)

from cortados_router import manual_resets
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


def _refusal(old):
    """(lane, observed sample stamp, attributed refusal, owner prompt) of a reset-eligible conversation, or None.

    Eligibility is the held credit itself, not a current meter: a refusal seen on a stale reading still moves the
    conversation, unattributed, without asking the owner for anything.
    """
    from cortados_router import scarcity, core
    route = getattr(old, "route", None) or {}
    cand = (route.get("route") or {}).get("chosen") or {}
    lane = cand.get("lane")
    if not lane:
        return None
    rec = (scarcity.current(refresh=False).get("lanes") or {}).get(lane) or {}
    if core._reading_for_other_login(rec, cand) or manual_resets.number(rec.get("fetched_at")) is None:
        return None
    now, cfg = time.time(), manual_resets.load_config()
    windows = [w for w in rec.get("windows") or [] if isinstance(w, dict)]
    pool = cand.get("pool") or scarcity.pool_for(
        lane, cand.get("family") or cand.get("model") or route.get("model") or "",
        list(rec.get("pools") or {})) or "all"
    relevant = [w for w in windows if (w.get("pool") or "all") in ("all", pool)]
    held = {manual_resets.key(w) for w in relevant
            if (manual_resets.record(lane, w, rec, now, cfg) or (None, 0))[1] > 0}
    if not held:
        return None
    refusal = manual_resets.attribute_refusal(lane, rec, relevant, now)
    if pool != "all" and not any(w.get("pool") == pool for w in relevant):
        # The model's own pool was not read (Claude's per-model panel): it may be the one that is full.
        refusal = {"blocked": [manual_resets.key(w) for w in relevant], "window": None}
    # `held` only ever names long windows (manual_resets.policy), so a 5-hour refusal cannot prompt.
    return lane, rec["fetched_at"], refusal, refusal["window"] in held


def mark(old, refusal=None) -> bool:
    """Persist the real vendor refusal without inventing a usage sample; True only when it was written.

    Compare-and-set against the observed sample under the cache owner's lock.
    A successful new vendor sample replaces the refusal normally.
    """
    from cortados_router import scarcity
    refusal = refusal or _refusal(old)
    if refusal is None:
        return False
    lane, stamp, found, _ = refusal
    out = scarcity._write_cache({}, None, exhausted=(lane, stamp, found))
    written = (out.get("lanes") or {}).get(lane) or {}
    return written.get("fetched_at") == stamp and bool(written.get("vendor_exhausted"))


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
        refusal = _refusal(old)
        marked = mark(old, refusal)
        if not marked and refusal is None:
            return None
    except Exception as exc:
        raise QuotaUnavailable("subscription exhaustion could not be recorded; retry") from exc
    if not marked:
        logger.warning("quota refusal not recorded: a newer usage sample replaced the observed one; "
                       "the lane is excluded for this move only")
    # A newer sample contradicts the attribution: only a recorded refusal may ask the owner.
    prompt = manual_resets.STATUS + "; " if marked and refusal is not None and refusal[3] else ""
    deadline = time.monotonic() + max(0, timeout)
    def left():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise QuotaUnavailable("subscription quota fallback timed out; retry")
        return remaining
    try:
        # Admitted and in the run's scope from before routing: an ended run or a full cap starts and reserves nothing.
        with reg.moving(old, one_shot=one_shot):
            before = ((old.route or {}).get("route") or {}).get("chosen") or {}
            with manual_resets.without_lanes(*[l for l in (before.get("lane"),) if l]):
                route = choose()
            after = ((route.get("route") or {}).get("chosen") or {})
            if (route.get("error") or after.get("lane") == before.get("lane")
                    or str(route.get("provider", "")).split("#")[0] not in ("claude-cli", "codex-cli")):
                raise QuotaUnavailable(prompt + "no permitted subscription fallback")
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
                if not one_shot and not reg.publish_move(old, new):
                    raise QuotaUnavailable("quota fallback lost its conversation binding; retry")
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
                        reg.route_note(route["route_id"], "vendor usage limit reached; " + prompt +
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
        raise QuotaUnavailable(prompt + "subscription fallback unavailable") from exc
