"""Every backend this provider process started, from before it starts until it is confirmed gone (#107).

Owner of one question: may the recovery store's lock be released? Only when count() is 0 after stop(): the registry's live
conversations are not enough, since a backend still starting, a one-shot's and one whose close() is running are in no
registry. Used only with CORTADOS_PROVIDER_RESTART_SURVIVAL=on (server.Registry.backends); off, nothing here runs.

A backend is gone when its own process has been waited for (Popen.poll), or, without a process of ours, when its close()
returned or its start failed. Only a Popen this module started is ever killed; nothing is signalled from a recorded pid.
"""
from __future__ import annotations

import contextlib
import logging
import subprocess
import threading
import time
from typing import Any, Callable

logger = logging.getLogger("cortados.provider")
POLL_S = 0.02                                           # how often retire() looks at processes nobody reports the end of


class Stopping(Exception):
    """The provider is stopping: no backend starts and none is handed out. `started`: whether a process had started."""

    def __init__(self, started: bool):
        super().__init__("the provider is restarting")
        self.started = started


class _Backend:
    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.session: Any = None
        self.released = False                           # its close() returned, its start failed, or its lane call ended

    def gone(self) -> bool:
        return self.released if self.proc is None else self.proc.poll() is not None


class Backends:
    """Thread-safe; its lock is a leaf (nothing is called under it but Popen.poll)."""

    def __init__(self):
        self._cv = threading.Condition()
        self._all: set[_Backend] = set()
        self.stopped = False

    def _enter(self) -> _Backend:
        with self._cv:
            if self.stopped:
                raise Stopping(False)
            # A released one stays only while its process outlives its close(); it is forgotten once that has ended.
            self._all = {b for b in self._all if not (b.released and b.gone())}
            b = _Backend()
            self._all.add(b)
            return b

    def _release(self, b: _Backend) -> None:
        with self._cv:
            b.released = True
            if b.gone():
                self._all.discard(b)
            self._cv.notify_all()

    def _spawn(self, b: _Backend, *args: Any, **kw: Any) -> subprocess.Popen:
        """The bridges' Popen. A process that started as the provider stopped is killed at once: its session is refused
        when its start returns (start)."""
        with self._cv:
            if self.stopped:
                raise OSError("the provider is restarting")
        proc = subprocess.Popen(*args, **kw)
        with self._cv:
            b.proc, stopped = proc, self.stopped
        if stopped:
            proc.kill()
        return proc

    def start(self, factory: Callable[..., Any], *args: Any, **kw: Any) -> Any:
        """factory(..., popen=...)'s session, tracked until it is gone. Its close() is wrapped, so every way it ends
        reports here. Stopping when stop() came first or meanwhile (the backend is then closed)."""
        b = self._enter()
        try:
            s = factory(*args, popen=lambda *a, **k: self._spawn(b, *a, **k), **kw)
        except BaseException as exc:
            self._release(b)                            # a failed start released what it had; a process that lives counts
            if self.stopped and isinstance(exc, Exception):
                raise Stopping(b.proc is not None) from exc
            raise
        close = s.close

        def tracked_close():
            close()
            self._release(b)
        s.close = tracked_close
        with self._cv:
            b.session, stopped = s, self.stopped
        if stopped:
            s.close()
            raise Stopping(True)
        return s

    @contextlib.contextmanager
    def call(self):
        """A lane whose process lives inside the block and is ended by it (the search lane, the vendor lanes). It kills
        and reaps its own process group, so it is only waited for here: polling its leader from another thread could reap
        it and free the group id under that kill."""
        b = self._enter()
        try:
            yield
        finally:
            self._release(b)

    def stop(self) -> None:
        with self._cv:
            self.stopped = True

    def count(self) -> int:
        with self._cv:
            return sum(not b.gone() for b in self._all)

    def retire(self, close: Callable[[Any], None], close_wait_s: float) -> int:
        """After stop(): end every backend and return how many are not confirmed gone. Bounded, whatever a close() does:
        `close_wait_s` is the bridges' own wait in close(), which gives its process one such wait, kills it and waits once
        more; a process that outlives that (its close() is stuck) is killed here and given one wait."""
        def ended(b: _Backend) -> None:
            try:
                close(b.session)
            except Exception as exc:                    # still counted unless its process is gone
                logger.warning("stopping: closing a backend failed: %s", type(exc).__name__)

        with self._cv:
            every = list(self._all)
        for b in every:
            if b.session is not None:
                threading.Thread(target=ended, args=(b,), daemon=True, name="cortados-provider-retire").start()
            elif b.proc is not None:
                b.proc.kill()                           # still starting; what its start made of it is refused (start)
        if self._wait(2 * close_wait_s):
            return 0
        with self._cv:
            stuck = [b for b in self._all if b.proc is not None and not b.gone()]
        for b in stuck:
            b.proc.kill()
        self._wait(close_wait_s)
        return self.count()

    def _wait(self, timeout: float) -> bool:
        """True as soon as every backend is gone."""
        end = time.monotonic() + timeout
        with self._cv:
            while any(not b.gone() for b in self._all):
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cv.wait(min(left, POLL_S))
        return True
