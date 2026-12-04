"""Task-scoped upstream lifecycle, independent of policy and token storage."""
import json
import re
import threading
import time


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
    """One (server, task) place in the pool. `upstream` is set once made (a revocation can then close it), `ready` once
    its start finished (only then is it handed out)."""
    __slots__ = ("upstream", "ready")

    def __init__(self):
        self.upstream, self.ready = None, False


class UpstreamPool:
    """At most §7's sixteen (server, task) upstreams; no shared task session.

    The lock guards the table only. Nothing of an upstream (making, starting, closing) runs under it, so a hung one holds
    up its own task. The fence decides every race: a task is fenced under the lock before its upstreams are collected,
    and an upstream is published under the same lock only while its task is not fenced, so each one is either closed
    by `revoke` or closed by the thread that made it, and never handed out.
    """
    def __init__(self, max_upstreams=16, wait_s=10):
        self.max_upstreams = max_upstreams
        self.wait_s = wait_s
        self._entries = {}
        self._revoked = set()       # task ids only, kept for the boot: a fence is never lifted
        self._lock = threading.Condition(threading.RLock())

    def get(self, server, task_id, factory, start=None):
        """Return/create one upstream. factory() makes it; start(upstream), its handshake, can be cut off by revoke."""
        key = (server, task_id)
        deadline = time.monotonic() + self.wait_s
        with self._lock:
            while True:
                if task_id in self._revoked:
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
                if task_id in self._revoked:
                    raise AdapterError("task_revoked")
                slot.upstream = upstream
            if start is not None:
                start(upstream)
            with self._lock:
                if task_id in self._revoked:
                    raise AdapterError("task_revoked")
                slot.ready = True
                self._lock.notify_all()
            return upstream
        except Exception:
            self._close(key, slot, upstream)
            with self._lock:
                fenced = task_id in self._revoked
            raise AdapterError("task_revoked" if fenced else "upstream_unavailable") from None

    def _close(self, key, slot, upstream) -> bool:
        """Close one upstream and free its place; one that will not close keeps the place and is never handed out."""
        try:
            if upstream is not None:
                upstream.revoke()
        except Exception:   # noqa: BLE001 - never the upstream's text
            return False
        with self._lock:
            if self._entries.get(key) is slot:
                del self._entries[key]
            self._lock.notify_all()
        return True

    def fence(self, task_id):
        """From here on the task gets no upstream, old or new. Never waits for one."""
        with self._lock:
            self._revoked.add(task_id)
            self._lock.notify_all()

    def revoke(self, task_id):
        """Permanently fence a task, close all its upstreams, even if one fails."""
        self.fence(task_id)
        with self._lock:        # a slot with no upstream yet belongs to the thread making it, which sees the fence
            mine = [(key, slot) for key, slot in self._entries.items() if key[1] == task_id and slot.upstream is not None]
        if not all([self._close(key, slot, slot.upstream) for key, slot in mine]):
            raise AdapterError("upstream_cleanup_failed")
