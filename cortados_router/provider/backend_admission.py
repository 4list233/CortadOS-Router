"""#103: bounded FIFO admission for provider-host Claude/Codex backend lifetimes.

One slot covers construction through confirmed close, including idle/tool waits.
No host memory heuristic or new numeric default: deployment must choose a measured
CORTADOS_PROVIDER_MAX_BACKENDS. Disabled until set. Queue size and wait budget are
supplied by the registry (its existing held-session and turn-timeout limits).
Too small: queue timeouts; too large: OS can still kill processes. Counts are only
this provider process, not task-host test processes, Cursor, Studio or local gates.
"""
from collections import deque
import threading
import time


class Busy(RuntimeError):
    """Retryable: no backend was started."""


class Admission:
    def __init__(self, limit, *, queue_limit, wait_s):
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("backend limit must be a positive integer")
        if type(queue_limit) is not int or queue_limit < 1 or wait_s < 0:
            raise ValueError("invalid backend queue budget")
        self.limit, self.queue_limit, self.wait_s = limit, queue_limit, wait_s
        self._cv = threading.Condition()
        self._active = 0
        self._queue = deque()

    def snapshot(self):
        with self._cv:
            return {"enabled": self.limit is not None, "limit": self.limit,
                    "active": self._active, "queued": len(self._queue), "as_of": time.time(), "errors": [],
                    "status": "disabled" if self.limit is None else "queued" if self._queue else "ok"}

    def _acquire(self):
        deadline = time.monotonic() + self.wait_s
        ticket = object()
        with self._cv:
            if self._active < self.limit and not self._queue:
                self._active += 1
                return
            if len(self._queue) >= self.queue_limit:
                raise Busy("backend admission queue full; retry later")
            self._queue.append(ticket)
            try:
                while self._queue[0] is not ticket or self._active >= self.limit:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise Busy("backend admission queue timeout; retry later")
                    self._cv.wait(remaining)
                self._active += 1
            finally:
                self._queue.remove(ticket)
                self._cv.notify_all()

    def _release(self):
        with self._cv:
            self._active -= 1
            self._cv.notify_all()

    def start(self, factory):
        if self.limit is None:
            return factory()
        self._acquire()
        try:
            session = factory()
        except BaseException:
            self._release()
            raise
        close = session.close
        close_lock = threading.Lock()
        released = False

        def close_and_release():
            nonlocal released
            with close_lock:
                if released:
                    return
                close()  # failed teardown keeps its slot; retrying close may confirm termination
                released = True
                self._release()

        session.close = close_and_release
        return session
