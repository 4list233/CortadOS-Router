"""The host's side of docs/RUN-ENDED.md: tell the provider that a child run on this host ended. Stdlib only.

begin() makes the signal owed in the task dir (run-ended.json, fsynced, before any post); retry() posts an owed one, only
while the child's process group is confirmed gone. Both are called by child_tasks.py (runner, _recover, status, list, the
daily pass) and by the 60 s heartbeat job (child_tasks.flush_run_ended). Nothing here raises into a task.

The token is the heartbeat config's token_file (scope run:ended) and goes to that config's own provider_url: neither is
ever read from a task dir, which the child can write. No owner-token fallback. The token is never logged or recorded.
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Callable

FILE = "run-ended.json"
MAX_BYTES = 4096
PENDING = ("owed", "still_running")
# The whole vocabulary of `run_ended` (result.json, task_status); only PENDING is retried.
STATES = PENDING + ("sent", "unsupported", "refused", "rejected", "no_token", "not_routed", "not_started", "expired")
POST_TIMEOUT_S = 3.0
RETRY_MIN_S = 10.0           # between two posts of one signal by status/list/wait callers
BACKOFF_S = 10.0             # after a provider did not answer: this process posts nothing at all for this long
GIVE_UP_S = 6 * 3600.0       # the provider's own bound on a run (CHILD_RUN_MAX_S): later, nothing is left to close
RUNNER_RETRY_S = 60.0        # how long a runner keeps trying after it published its result
RUNNER_RETRY_ENV = "CORTADOS_RUN_ENDED_RETRY_S"
RUNNER_DELAYS_S = (2.0, 5.0, 10.0, 15.0)

Alive = Callable[[], Any]    # False: the child's process group is gone; True: it lives; None: unknown


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kw: Any) -> None:
        return None          # a redirect would carry the token elsewhere: it is an answer, not a hop


_open = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open
_quiet_until = 0.0


def reset_backoff() -> None:
    global _quiet_until
    _quiet_until = 0.0


# ---------------------------------------------------------------- the record
def _read(d: str) -> dict[str, Any] | None:
    try:
        # The child can write its task dir: a FIFO or a link there must not block or redirect this read.
        fd = os.open(os.path.join(d, FILE), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            rec = json.loads(f.read(MAX_BYTES))
    except (OSError, ValueError, RecursionError):
        return None
    return rec if isinstance(rec, dict) and rec.get("state") in STATES else None


def _write(d: str, rec: dict[str, Any]) -> None:
    """Atomic and durable: a crash right after leaves the old record or this one."""
    fd, tmp = tempfile.mkstemp(prefix="." + FILE + ".", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(rec, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, os.path.join(d, FILE))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    dfd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _save(d: str, state_: str, rec: dict[str, Any], **fields: Any) -> str:
    """Record `state_`; a delivered signal is never set back (two senders may race). A disk failure costs the record, not
    the task: the state is still reported to the caller."""
    cur = _read(d)
    if state_ in PENDING and rec.get("attempts") and cur is not None and cur["state"] not in PENDING:
        return cur["state"]
    try:
        _write(d, {**rec, "state": state_, **fields})
    except OSError:
        pass
    return state_


def state(d: str) -> str | None:
    rec = _read(d)
    return rec["state"] if rec else None


# ---------------------------------------------------------------- sending
def _target() -> tuple[str, str] | None:
    """(provider URL, token) from this host's heartbeat config, or None."""
    from cortados_router import live_heartbeat as hb
    try:
        cfg = hb.load_config()
        return hb.provider_url(cfg), hb.read_token(cfg["token_file"])
    except (hb.ConfigError, OSError, ValueError):
        return None


def _post(run_id: str) -> str:
    global _quiet_until
    if time.monotonic() < _quiet_until:
        return "owed"
    target = _target()
    if target is None:
        return "no_token"
    again = False
    from cortados_router.provider.clients import RUN_ENDED_PATH
    try:
        req = urllib.request.Request(target[0] + RUN_ENDED_PATH, data=json.dumps({"run_id": run_id}).encode(),
                                     method="POST", headers={"Authorization": "Bearer " + target[1],
                                                             "Content-Type": "application/json"})
        with _open(req, timeout=POST_TIMEOUT_S) as r:
            r.read(1024)
            code = r.status
    except urllib.error.HTTPError as exc:
        code = exc.code
        again = exc.headers.get("x-should-retry") == "true"
        exc.close()
    except Exception:                                   # refused, timed out, cut off: never its text, which names the URL
        code = 0
    if code == 200:
        return "sent"
    if code == 404:
        return "unsupported"
    if code == 403 and again:                           # this run's host is not recorded there yet (no heartbeat told it)
        return "owed"
    if code in (401, 403):
        return "refused"
    if code == 0 or code in (408, 429) or code >= 500:
        _quiet_until = time.monotonic() + BACKOFF_S
        return "owed"
    return "rejected"


def begin(d: str, *, lane: Any, alive: Alive) -> str:
    """The run of task dir `d` is over for its runner (or its recoverer): make the signal owed, durably. Whatever record
    was there is replaced: before this point only the child could have written one. A run nothing routed owes none."""
    now = time.time()
    rec = {"first_at": now, "attempts": 0}
    if lane:
        return _save(d, "not_routed", rec)
    if not os.path.lexists(os.path.join(d, "child.json")):
        return _save(d, "not_started", rec)
    return _save(d, "owed" if alive() is False else "still_running", rec)


def pending(d: str, fallback: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The owed record, or None. `fallback`: the result record of a task whose run-ended.json is missing (its write
    failed): result.json's own `run_ended` then says it is owed. A result from before this feature has none: not owed."""
    rec = _read(d)
    if rec is None and isinstance(fallback, dict) and fallback.get("run_ended") in PENDING:
        rec = {"state": fallback["run_ended"], "first_at": fallback.get("ended_at"), "attempts": 0}
    return rec if rec is not None and rec["state"] in PENDING else None


def retry(d: str, *, alive: Alive, fallback: dict[str, Any] | None = None) -> str | None:
    """Post an owed signal once, if it is due and the child's group is gone. Returns the state afterwards (None: no
    record). Cheap when nothing is owed. Never raises."""
    rec = pending(d, fallback) or _read(d)
    if rec is None or rec["state"] not in PENDING:
        return rec["state"] if rec else None
    now = time.time()
    first, last = rec.get("first_at"), rec.get("last_at")
    if not isinstance(first, (int, float)) or now - first > GIVE_UP_S:
        return _save(d, "expired", rec)
    if isinstance(last, (int, float)) and 0 <= now - last < RETRY_MIN_S:
        return rec["state"]
    try:
        if alive() is not False:
            return rec["state"] if rec["state"] == "still_running" else _save(d, "still_running", rec)
    except Exception:
        return rec["state"]
    n = rec.get("attempts")
    return _save(d, _post(os.path.basename(d)), rec, attempts=(n if isinstance(n, int) else 0) + 1,
                 last_at=time.time())


def linger(d: str, *, alive: Alive, fallback: dict[str, Any] | None = None) -> None:
    """The runner, after it published the result and released its lock: keep trying an owed signal for RUNNER_RETRY_S, so
    a transient failure converges within 60 s even when nobody asks for the task."""
    try:
        total = float(os.environ.get(RUNNER_RETRY_ENV) or RUNNER_RETRY_S)
    except ValueError:
        total = RUNNER_RETRY_S
    end, i = time.monotonic() + total, 0
    while pending(d, fallback) is not None:
        delay = RUNNER_DELAYS_S[min(i, len(RUNNER_DELAYS_S) - 1)]
        if time.monotonic() + delay > end:
            return
        time.sleep(delay)
        reset_backoff()
        rec = _read(d)
        if rec is not None:
            rec.pop("last_at", None)                    # its own schedule, not the status callers' spacing
            _save(d, rec["state"], rec)
        if retry(d, alive=alive, fallback=fallback) not in PENDING:
            return
        i += 1
