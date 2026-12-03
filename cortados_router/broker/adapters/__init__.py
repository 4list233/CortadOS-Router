"""Task-scoped upstream lifecycle, independent of policy and token storage."""
import threading
import time


class AdapterError(ValueError):
    """A fixed upstream failure reason; never includes an upstream body."""


class UpstreamPool:
    """At most §7's sixteen (server, task) upstreams; no shared task session."""
    def __init__(self, max_upstreams=16, wait_s=10):
        self.max_upstreams = max_upstreams
        self.wait_s = wait_s
        self._entries = {}
        self._revoked = set()
        self._lock = threading.Condition(threading.RLock())

    def get(self, server, task_id, factory):
        """Return/create one upstream. factory() is trusted, runs under the lock."""
        with self._lock:
            if task_id in self._revoked:
                raise AdapterError("task_revoked")
            key = (server, task_id)
            if key not in self._entries:
                deadline = time.monotonic() + self.wait_s
                while len(self._entries) >= self.max_upstreams:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AdapterError("busy")
                    self._lock.wait(remaining)
                    if task_id in self._revoked:
                        raise AdapterError("task_revoked")
                    if key in self._entries:
                        return self._entries[key]
                try:
                    self._entries[key] = factory()
                except Exception:
                    raise AdapterError("upstream_unavailable") from None
            return self._entries[key]

    def revoke(self, task_id):
        """Permanently fence a task, close all its upstreams, even if one fails."""
        with self._lock:
            self._revoked.add(task_id)
            entries = [(key, entry) for key, entry in self._entries.items() if key[1] == task_id]
        failed = False
        for key, entry in entries:
            try:
                entry.revoke()
            except Exception:
                failed = True
            else:
                # A still-closing upstream continues occupying its resource slot.
                with self._lock:
                    if self._entries.get(key) is entry:
                        self._entries.pop(key)
                    self._lock.notify_all()
        if failed:
            raise AdapterError("upstream_cleanup_failed")
