"""#170 provider-owned usage cadence. tick() has no thread or sleeping."""
from __future__ import annotations

import logging
import os
import sys
import threading
import time

from cortados_router import scarcity

logger = logging.getLogger("cortados.scarcity.poll")
_default = None
_start_lock = threading.Lock()


def _enabled():
    return (os.environ.get("CORTADOS_SCARCITY_REFRESH") != "off"
            and (os.environ.get("CORTADOS_HOME") or "tests" not in sys.modules))


class Scheduler:
    def __init__(self, sample=scarcity.sample, interval_s=60, clock=time.time, lanes=None):
        self.sample = sample
        self.interval_s = interval_s
        self.clock = clock
        self.lanes = lanes
        self.started_at = clock()
        self._thread = None
        self._stop = threading.Event()
        self._busy_logged = False

    def _lanes(self):
        if self.lanes is not None:
            return list(self.lanes)
        # Managed local telemetry has its own refresh path; nonmanaged local is
        # cheap and stays on its 60 s cadence.
        lanes = [lane for lane, _ in scarcity.claude_lanes()]
        for lane in scarcity.SAMPLERS:
            if lane == "codex":
                lanes.extend(k for k, _ in scarcity.codex_lanes())
            elif lane != "claude":
                lanes.append(lane)
        if os.environ.get("CORTADOS_LOCAL_RESOURCES_CONFIG"):
            lanes = [lane for lane in lanes if lane != "local"]
        return lanes

    def _due(self, cache, now):
        readings = cache.get("lanes") or {}
        due = []
        for lane in self._lanes():
            rec = readings.get(lane) or {}
            tried = rec.get("tried_at")
            if tried:
                ready = now - float(tried) >= scarcity.next_poll_s(lane, rec)   # backs off after failures
            else:
                ready = now - self.started_at >= scarcity.POLL_OFFSET.get(lane, 0)
            if ready:
                due.append(lane)
        return due

    def tick(self):
        now = self.clock()
        cache = scarcity.current(refresh=False)
        # sample() itself does not check the switch (a CLI's own --force must still work with it off): the scheduler
        # is the one caller that must never open a vendor CLI while CORTADOS_SCARCITY_REFRESH=off (#170 round 2).
        if os.environ.get("CORTADOS_SCARCITY_REFRESH") == "off":
            return cache
        due = self._due(cache, now)
        for lane in due:
            # One sample() call per lane, not one call for the whole backlog: each call fully acquires and releases
            # both scarcity.lock (cross-process) and _lock (in-process) on its own, so a backlog of several due
            # lanes after a sleep never holds either for the whole run, only while that one lane probes (#170
            # round 2, risk 5). A caller that wants the old single-call batch still has sample(only=[...], serial=True).
            cache = self.sample(only=[lane], serial=True)
        # A partial sample must not leave the global lazy-trigger stamp old.
        # Stamp only after checking all scheduled lanes, including failed tries.
        if not self._due(cache, now):
            scarcity._write_cache({}, now)
            self._busy_logged = False
        elif not self._busy_logged:
            logger.info("usage schedule still due (probe busy, skipped or lock held); next tick will retry")
            self._busy_logged = True
        return cache

    def start(self):
        if not _enabled() or self.running():
            return self
        self.started_at = self.clock()
        self._stop.clear()
        def loop():
            while not self._stop.is_set():
                try:
                    self.tick()
                except Exception:
                    logger.exception("usage scheduler tick failed")
                self._stop.wait(self.interval_s)
        self._thread = threading.Thread(target=loop, daemon=True, name="cortados-scarcity-poll")
        self._thread.start()
        return self

    def running(self):
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    def stop(self):
        self._stop.set()


def start_default():
    global _default
    if not _enabled():
        return None
    with _start_lock:
        if _default is None:
            _default = Scheduler()
        _default.start()
    logger.info("scheduled usage readings: poll_interval_s=%s; offsets=%s",
                scarcity.POLL_INTERVAL, scarcity.POLL_OFFSET)
    return _default


def running():
    return bool(_default and _default.running())
