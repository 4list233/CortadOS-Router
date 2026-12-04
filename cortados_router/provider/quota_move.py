"""One bounded, history-preserving bridge retry after a held-reset pool fills, and the same one retry of a tool-less
one-shot a vendor rate-limited or stalled (bridge.ThrottledTurn, docs/CODEX-BURST-LIMIT.md).

Only a vendor-error diagnostic can enter this path, never assistant prose.
No tools have been returned for the failed turn; historical results are replayed
as text, not re-executed. The normal router keeps every request policy.

The two causes differ in what they say about the lane. A used-up quota (`exhausted`) is recorded as the lane's
refusal (`mark`, a real vendor sample) and the whole lane is kept out of the one re-route. A burst refusal
(`throttled`: a 429, a capacity error, a silent stall) says nothing about the allowance: nothing is marked, only
the refused model is kept out (strictly, for this move; softly for new routing through provider/cooldown.py),
the S1 band is kept, and only a one-shot is ever moved for it.
"""
from __future__ import annotations
import contextlib
import contextvars
import re
import threading
import time
import logging

logger = logging.getLogger(__name__)

from cortados_router import manual_resets
from cortados_router.provider.bridge import BridgeError, ThrottledTurn
from cortados_router.provider import anthropic_wire, run_procs

_BAND = re.compile(r"^R\d$")


class QuotaUnavailable(BridgeError):
    """Known full pool, but no permitted replacement: retryable, not terminal."""


def exhausted(error: Exception) -> bool:
    message = str(error)
    return (message.startswith("the Codex turn ") and message.endswith("(usageLimitExceeded)")) or (
        message.startswith("the headless CLI reported an error: ") and
        any(token in message for token in ("You've hit your limit", "You've hit your usage limit",
                                           "rate_limit_error", "usage_limit_reached")))


def throttled(error: Exception) -> str | None:
    """The burst-refusal kind a bridge raised the turn with (ThrottledTurn: rate_limit, capacity, stall), else None."""
    return error.kind if isinstance(error, ThrottledTurn) else None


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


TIMED_OUT = "subscription quota fallback timed out; retry"


def _bounded(choose, left):
    """choose() for at most left(): the re-route (S1) runs on its own thread, in this move's context (without_lanes),
    and a late answer is dropped, so a slow one holds neither the turn nor its admission slot. Its S1 call ends then too."""
    from cortados_router import core
    out: dict = {}
    until = time.monotonic() + left()

    def run():
        core.S1_UNTIL.set(until)                        # in the copied context only
        try:
            out["route"] = choose()
        except BaseException as exc:
            out["error"] = exc
    t = threading.Thread(target=contextvars.copy_context().run, args=(run,), daemon=True, name="cortados-reroute")
    t.start()
    t.join(left())
    if t.is_alive():
        raise QuotaUnavailable(TIMED_OUT)
    left()
    if "error" in out:
        raise out["error"]
    return out["route"]


@contextlib.contextmanager
def _stopped_at(backend, deadline):
    """End what `backend` (the one-shot replacement's admission record) started once monotonic `deadline` passes, its
    start-up included: the thread waiting on that process then sees it exit and releases everything. Looks again until
    the block ends, for a process started at the last moment. Yields what the answer calls to call it off: the first to
    take `end` wins, so an answer is never stopped, and one that comes after the stop began is a timeout."""
    done, end = threading.Event(), threading.Lock()

    def watch():
        if done.wait(max(0.0, deadline - time.monotonic())) or not end.acquire(blocking=False):
            return
        while True:
            run_procs.stop_trees(list(backend.trees))
            if done.wait(0.1):
                return

    def answered():
        if not end.acquire(blocking=False):
            raise QuotaUnavailable(TIMED_OUT)
        done.set()
    threading.Thread(target=watch, daemon=True, name="cortados-move-deadline").start()
    try:
        yield answered
    finally:
        end.acquire(blocking=False)                     # a move that failed before the deadline: nothing left to stop
        done.set()


def move(reg, old, turn, body, wire, error, *, choose, timeout, one_shot, until=None):
    """(new session, turn result), None if not eligible; QuotaUnavailable if full.

    Caller holds old.lock. Replacement is published only after its answer exists;
    a failed attempt closes the replacement and leaves the old binding retryable.
    Exactly one reroute/retry; never recurse on a second exhausted backend.
    Success returns new.lock HELD: caller completes history before releasing it.

    A burst refusal (`throttled`) moves a ONE-SHOT only (a tool-using conversation is left to its CLI's retries, and
    its bridge never raises one): no usage mark, the refused model excluded from this one choice (`choose(exclude_route=,
    band=)`, the server's _quota_fallback reads both), the old route's S1 band kept, the move recorded on both routes rows.

    `until` (monotonic; a movable one-shot's only): when its client stops waiting, the end of everything here: the slot
    wait, the re-route, the replacement's start-up and its turn. Past it nothing is started, what runs is stopped, and
    the answer is the retryable QuotaUnavailable.
    """
    from cortados_router.provider.safety_filter import SafetyContentFilter
    filtered = isinstance(error, SafetyContentFilter) and turn.safety_check
    if filtered and (old.route or {}).get("pinned"):
        return None
    kind = "content_filter" if filtered else throttled(error)
    if kind is not None and not one_shot:
        return None
    if kind is None and not exhausted(error):
        return None
    before = ((old.route or {}).get("route") or {}).get("chosen") or {}
    old_model = str((old.route or {}).get("model") or before.get("model") or "")
    prompt = ""
    if kind is None:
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
    if until is not None:
        deadline = min(deadline, until)
    def left():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise QuotaUnavailable(TIMED_OUT)
        return remaining
    if until is not None:
        left()                                          # the first attempt used the time up: nothing is started
        chooser = choose
        def choose(**kw):
            return _bounded(lambda: chooser(**kw), left)
    try:
        # Admitted and in the run's scope from before routing: an ended run or a full cap starts and reserves nothing.
        with contextlib.ExitStack() as stack:
            backend = stack.enter_context(reg.moving(old, one_shot=one_shot,
                                                     **({} if until is None else {"until": until})))
            answered = None if until is None else stack.enter_context(_stopped_at(backend, deadline))
            if kind is None:
                with manual_resets.without_lanes(*[l for l in (before.get("lane"),) if l]):
                    route = choose()
            else:
                # Only the refused account/model route, not every account serving the same model. Keep the
                # band S1 gave the request: the replacement must qualify for it, not merely be the cheapest route.
                band = str((old.route or {}).get("band") or "")
                route = choose(exclude_route=(str((old.route or {}).get("provider") or before.get("provider") or "codex-cli"),
                                              old_model), band=band if _BAND.match(band) else None)
            after = ((route.get("route") or {}).get("chosen") or {})
            same = (after.get("lane") == before.get("lane") if kind is None else
                    after.get("lane") == before.get("lane") and str(route.get("model") or "") == old_model)
            if (route.get("error") or same
                    or (filtered and str(route.get("provider", "")).split("#")[0] != "claude-cli")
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
                # A safety check is already the complete one-shot input; no transcript rewrite or added instructions.
                content = turn.content if filtered else anthropic_wire.rebuild_content(seed, turn)
                new.send_user(content, timeout=left())
                result = new.run_turn(left())
                if filtered and result[1] != "end_turn":
                    raise QuotaUnavailable("Claude could not answer the safety check; retry")
                if answered is not None:
                    answered()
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
                if kind is not None and not filtered:
                    _record_burst(reg, kind, old_model, before.get("lane"), (old.route or {}).get("route_id"), route)
                elif kind is None and route.get("route_id") and getattr(reg, "route_note", None):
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
        if until is not None and time.monotonic() >= deadline:
            raise QuotaUnavailable(TIMED_OUT) from exc
        raise QuotaUnavailable(prompt + "subscription fallback unavailable") from exc


def _record_burst(reg, kind: str, old_model: str, old_lane, old_rid, route) -> None:
    """The burst move on record: one log line (`codex_burst:`, the dashboard and later analysis count it) and a note on
    both routes rows: the refused route's (what happened to its one-shot) and the replacement's (why it exists). Fixed
    text and ids only; a failed note is logged, never fails the reply."""
    new_rid = route.get("route_id")
    logger.warning("codex_burst: %s on %s/%s (route %s): the tool-less turn was served once on %s/%s (route %s)", kind,
                   old_lane, old_model, old_rid, route.get("provider"), route.get("model"), new_rid)
    note = getattr(reg, "route_note", None)
    if note is None:
        return
    for rid, text in ((new_rid, f"codex_burst: {kind} on {old_lane}/{old_model}; this tool-less turn was served here once "
                                f"instead (was route {old_rid})"),
                      (old_rid, f"codex_burst: {kind} on {old_lane}/{old_model}; its tool-less turn was given up and "
                                f"served once on {route.get('provider')}/{route.get('model')} (route {new_rid})")):
        if not rid:
            continue
        try:
            if not note(str(rid), text):
                logger.warning("route %s: the burst move was not recorded", rid)
        except Exception as exc:
            logger.warning("route %s: recording the burst move failed: %s", rid, type(exc).__name__)
