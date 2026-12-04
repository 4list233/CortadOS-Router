"""Task-scoped upstream lifecycle, independent of policy and token storage."""
import json
import re
import threading
import time

from ..ended import Ended

SETTLE_S = 1        # a revocation's wait for its upstreams: a start or stop takes milliseconds, a hung one a retry


class AdapterError(ValueError):
    """A fixed upstream failure reason; never includes an upstream body."""


GITHUB_TOKEN = re.compile(r"gh[opusr]_[A-Za-z0-9]{20}|github_pat_[A-Za-z0-9_]{20}")
_TOKEN = re.compile(GITHUB_TOKEN.pattern + r"|cbt_[A-Za-z0-9_-]{20}")
_SECRET_KEY = re.compile(r"secret|token|password|private|api.?key", re.I)
MIN_SECRET = 8      # shorter strings are no credential and would match ordinary text


def _texts(value):
    """Every string in a JSON value, object keys included."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            stack.extend(item)
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def _credential_leaves(value):
    """The strings under credential-named keys of a JSON credential file (not its public URLs and ids)."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            for key, leaf in item.items():
                if isinstance(leaf, (dict, list)):
                    stack.append(leaf)
                elif isinstance(leaf, str) and _SECRET_KEY.search(key) and not leaf.startswith(("http:", "https:")):
                    yield leaf


def secret_parts(value):
    """What of one stored value must never come back in a result: whole, JSON-escaped, by line or by credential leaf."""
    parts = {value, value.strip()}
    try:
        bodies = list(_credential_leaves(json.loads(value)))
    except (ValueError, RecursionError):
        bodies = [value]
    for body in bodies:
        parts.add(body)
        parts.update(line.strip() for line in body.splitlines() if not line.startswith("-----"))
    parts |= {json.dumps(part)[1:-1] for part in parts}
    return frozenset(part for part in parts if len(part) >= MIN_SECRET)


def refuse_credentials(result, parts=()):
    """8.5: a stored value or a token never reaches the task, whatever the upstream put in its answer."""
    for text in _texts(result):
        if _TOKEN.search(text) or any(part in text for part in parts):
            raise AdapterError("credential_pattern_in_output")
    return result


class _Slot:
    """One (server, task) place in the pool. `upstream` is None while it is being made; `ready` once its start finished
    (only then is it handed out); `closing` while a revocation closes it."""
    __slots__ = ("upstream", "ready", "closing")

    def __init__(self):
        self.upstream, self.ready, self.closing = None, False, False


class UpstreamPool:
    """At most §7's sixteen (server, task) upstreams; no shared task session.

    The lock guards the table only. Nothing of an upstream (making, starting, closing) runs under it, so a hung one holds
    up its own task. A task's slot is also the admission of its upstream's start: it is taken under the lock only while
    the task has not ended, and goes only when what it started is closed. So once an ended task has no slot, nothing
    of it runs or can start. `revoke` returns on exactly that, or raises after `settle_s`.
    """
    def __init__(self, max_upstreams=16, wait_s=10, *, settle_s=SETTLE_S, ended=None):
        self.max_upstreams = max_upstreams
        self.wait_s, self.settle_s = wait_s, settle_s
        self._entries = {}
        self._ended = Ended() if ended is None else ended
        self._lock = threading.Condition(threading.RLock())

    def get(self, server, task_id, factory, start=None):
        """Return/create one upstream. factory() makes it; start(upstream), its handshake, can be cut off by revoke."""
        key = (server, task_id)
        deadline = time.monotonic() + self.wait_s
        with self._lock:
            while True:
                if task_id in self._ended:
                    raise AdapterError("task_revoked")
                slot = self._entries.get(key)
                if slot is not None and slot.ready:
                    return slot.upstream
                if slot is None and len(self._entries) < self.max_upstreams:
                    slot = self._entries[key] = _Slot()
                    break
                remaining = deadline - time.monotonic()     # the pool is full, or another call is making this one
                if remaining <= 0:
                    raise AdapterError("busy")
                self._lock.wait(remaining)
        upstream = None
        try:
            upstream = factory()
            with self._lock:
                if task_id in self._ended:
                    raise AdapterError("task_revoked")
                slot.upstream = upstream
            if start is not None:
                start(upstream)
            with self._lock:
                if task_id in self._ended:
                    raise AdapterError("task_revoked")
                slot.ready = True
                self._lock.notify_all()
            return upstream
        except Exception:
            self._close(key, slot, upstream)
            raise AdapterError("task_revoked" if task_id in self._ended else "upstream_unavailable") from None

    def _close(self, key, slot, upstream):
        """Close one upstream and free its place; one that will not close keeps the place and is never handed out."""
        closed = True
        try:
            if upstream is not None:
                upstream.revoke()
        except Exception:   # noqa: BLE001 - never the upstream's text
            closed = False
        with self._lock:
            if closed and self._entries.get(key) is slot:
                del self._entries[key]
            slot.upstream, slot.closing = upstream, False       # one that failed to close: a later revoke tries again
            self._lock.notify_all()

    def _close_all(self, mine):
        for key, slot in mine:
            self._close(key, slot, slot.upstream)

    def fence(self, task_id):
        """From here on the task gets no upstream, and the ones it has send nothing more; they close in the background.
        Never waits for one."""
        with self._lock:
            self._ended.add(task_id)
            mine = [(key, slot) for key, slot in self._entries.items()
                    if key[1] == task_id and slot.upstream is not None and not slot.closing]
            for _key, slot in mine:
                slot.closing = True
            self._lock.notify_all()
        for _key, slot in mine:
            getattr(slot.upstream, "fence", lambda: None)()
        if mine:
            threading.Thread(target=self._close_all, args=(mine,), daemon=True, name="broker-close").start()

    def revoke(self, task_id):
        """End a task's upstreams. Returns once none of them runs, starts or sends; `upstream_cleanup_failed` after
        `settle_s` says that is not certain yet. Calling it again asks again."""
        def slots():
            return [slot for key, slot in self._entries.items() if key[1] == task_id]
        self.fence(task_id)
        with self._lock:
            self._lock.wait_for(lambda: not any(s.upstream is None or s.closing for s in slots()), self.settle_s)
            if slots():
                raise AdapterError("upstream_cleanup_failed")
