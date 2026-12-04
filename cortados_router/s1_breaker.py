"""Process-local S1 overload breaker and metadata-only degraded warning (#132).

Reuse the route view's existing minimum sample and five-minute window. Cooldown
is the configured scoring deadline: do not queue another wave during one timeout.
No request text is retained. Restarting a process resets this advisory state.
"""
import logging
import os
import threading
import time
from collections import deque

logger = logging.getLogger("cortados.s1")
WINDOW_S = 300
MIN_CALLS = 3
WARN_PCT = float(os.environ.get("CORTADOS_S1_DEGRADED_WARN_PCT", "20"))
TIMEOUTS = MIN_CALLS
SKIPPED = "S1 skipped (breaker open)"
STATES = ("closed", "open", "half-open")


class Call:
    """One S1 call, the owner token of the probe lease admit() may give it."""
    probe = False


class Breaker:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.RLock()
        self.reset()

    def now(self):
        return self._clock()

    def reset(self):
        with self._lock:
            self._timeouts = deque()
            self._calls = deque()
            self._state = "closed"
            self._until = 0
            self._lease = None           # the Call that is the half-open probe
            self._last_score = float("-inf")
            self._warned = False

    def state(self):
        with self._lock:
            return self._state

    def admit(self, timeout, call):
        """None: ask S1; else the reason to skip it. The one probe holds a lease of `timeout`; past it, a probe that
        has not ended (a hung thread) is replaced, or S1 would be skipped for ever."""
        with self._lock:
            if self._state == "closed":
                return None
            if self.now() >= self._until:
                self._state = "half-open"
                self._lease, call.probe = call, True
                self._probe_timeout = timeout
                self._until = self.now() + timeout
                return None
            return SKIPPED

    def timed_out(self, sent, timeout):
        with self._lock:
            if sent < self._last_score:
                return
            now = self.now()
            while self._timeouts and self._timeouts[0] < now - WINDOW_S:
                self._timeouts.popleft()
            self._timeouts.append(now)
            if len(self._timeouts) >= TIMEOUTS and self._state == "closed":
                self._state = "open"
                self._until = now + timeout
                logger.warning("S1 breaker open: repeated scoring timeouts; skipping S1 for %g s", timeout)

    def release(self, call):
        """The call ended, however it ended. A probe still holding the lease gave no score (answered() clears it): skip
        S1 for another period from now. Any other call, a replaced probe included, changes nothing."""
        with self._lock:
            if self._lease is call:
                self._lease = None
                self._state = "open"
                self._until = self.now() + self._probe_timeout

    def answered(self, call=None):
        with self._lock:
            if call is not None and call.probe and self._lease is not call:
                return                   # a replaced probe's late score: the newer probe decides
            self._lease = None
            was = self._state
            self._last_score = self.now()
            self._timeouts.clear()
            self._state = "closed"
            if was != "closed":
                logger.warning("S1 breaker closed: scoring recovered")

    def note(self, degraded):
        with self._lock:
            now = self.now()
            while self._calls and self._calls[0][0] < now - WINDOW_S:
                self._calls.popleft()
            self._calls.append((now, degraded))
            hot = len(self._calls) >= MIN_CALLS and 100 * sum(d for _, d in self._calls) / len(self._calls) > WARN_PCT
            if hot and not self._warned:
                logger.warning("S1 calls degraded above %g%% in %g s", WARN_PCT, WINDOW_S)
            self._warned = hot


BREAKER = Breaker()
