"""router.db access shared by the writer (core.log_route & co.) and the in-process readers (usage, tasks, live, core).

Two things live here, both stdlib and import-free so the provider views can use them without loading core's tables:

1. reader(): how a process that also WRITES router.db must open it for reading. Not `?mode=ro`. Issue #99: the
   provider on the Air answered `503 routing failed` because core.log_route raised `sqlite3.OperationalError: disk I/O
   error`. SQLite's extended code was SQLITE_IOERR_LOCK (3850) with errno EBADF: router.db is a rollback-journal
   (journal_mode=delete) database, SQLite's unix VFS keeps ONE lock state per file per process (POSIX locks are
   per-process), and once the same process also holds `mode=ro` connections (opened O_RDONLY) the writer's lock
   transition can fail with EBADF. A stress run on a throwaway db (1 writer, 3 readers, same process, 4 s) gave
   hundreds of writer failures with `mode=ro` readers and none with readers opened `mode=rw` + `PRAGMA query_only`,
   with readers in another process, or with a WAL database. The dashboard / live / pulse polls (usage.collect,
   tasks.collect, live) made such readers frequent in the provider process. `mode=rw` never creates the file (a
   missing db is still an error) and query_only refuses every write on the connection.

2. The route-log error counter: a failure to LOG a route must never fail the routed request, but it must not be
   silent either. core counts every failed write attempt here; the usage and live views publish stats().

3. The reader backoff (#187): a read that found router.db locked is not tried again on every poll. On 2026-12-02 the
   usage view hit `database is locked` 875 times in three hours: every dashboard, live and pulse poll opened its own
   reader, waited DB_TIMEOUT_S on a request thread (holding a SHARED lock the writer then waited on) and failed, and
   the next poll did the same (docs/POSTMORTEM-AIR-OVERLOAD-2026-12-02.md §3). After a locked read, reader() raises
   LockedBackoff at once, without opening the db, for a hold of READ_BACKOFF_S, doubling per consecutive locked read
   to READ_BACKOFF_MAX_S and jittered by READ_BACKOFF_JITTER so pollers (and processes) do not come back in step. The
   hold is visible: the views report the error type `LockedBackoff` for the source, one warning names its length, and
   stats()["read_backoff"] carries it. A successful read clears it. One hold per db path.
"""
from __future__ import annotations

import logging
import random
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("cortados.router_db")

LOG_EVERY_S = 60.0          # at most one warning line per minute; the suppressed count rides on the next one
# 2 s: the usage and live views memoise their bodies 2 s, so the first skipped window is one a poller would have
# been served from memo anyway. 30 s: a router.db that was locked is read again within half a minute, so the views
# say `locked` at most that long after the lock cleared. 25 %: enough spread that the provider's poller threads and
# another process reading the same file do not retry in lockstep, small enough that the hold stays predictable.
READ_BACKOFF_S = 2.0
READ_BACKOFF_MAX_S = 30.0
READ_BACKOFF_JITTER = 0.25


class LockedBackoff(sqlite3.OperationalError):
    """A read refused without touching router.db: an earlier read found it locked and the hold has not run out."""


class ReadBackoff:
    """Per db path: how many reads in a row found it locked, and until when reads are refused. Thread-safe."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._lock = threading.Lock()
        self._held: dict[str, dict[str, Any]] = {}
        self.skipped = 0            # reads refused since start (stats)

    def held(self, key: str) -> float | None:
        """Seconds left of the hold on `key`, or None: read it."""
        with self._lock:
            e = self._held.get(key)
            if e is None:
                return None
            left = e["until"] - self.clock()
            if left <= 0:
                return None
            self.skipped += 1
            return left

    def failed(self, key: str) -> float:
        """One more locked read of `key`: start (or lengthen) its hold; returns the hold in seconds."""
        with self._lock:
            e = self._held.setdefault(key, {"locked": 0})
            e["locked"] += 1
            hold = min(READ_BACKOFF_S * 2 ** (e["locked"] - 1), READ_BACKOFF_MAX_S)
            hold *= random.uniform(1 - READ_BACKOFF_JITTER, 1 + READ_BACKOFF_JITTER)
            e["until"], e["hold"] = self.clock() + hold, hold
            return hold

    def ok(self, key: str) -> None:
        with self._lock:
            self._held.pop(key, None)

    def view(self) -> dict[str, Any] | None:
        """{locked: reads in a row that found the db locked, skipped: reads refused since start, retry_in_s} for the
        hold in force (the longest, should several dbs be held), or None when no db is held."""
        with self._lock:
            now = self.clock()
            live = [(e["until"] - now, e) for e in self._held.values() if e["until"] > now]
            if not live:
                return None
            left, e = max(live, key=lambda x: x[0])
            return {"locked": e["locked"], "skipped": self.skipped, "retry_in_s": round(left, 1)}

    def reset(self) -> None:
        with self._lock:
            self._held.clear()
            self.skipped = 0


READ_BACKOFF = ReadBackoff()


def _is_locked(exc: BaseException) -> bool:
    m = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in m or "busy" in m)


class _Reader(sqlite3.Connection):
    """reader()'s connection: a statement that finds the db locked starts the path's hold, a statement that ran clears
    it. Only execute() is watched (every in-process reader goes through it); a cursor made by hand is not."""

    _backoff_key = ""

    def execute(self, *args, **kwargs):      # type: ignore[override]
        try:
            cur = super().execute(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            if self._backoff_key and _is_locked(exc):
                hold = READ_BACKOFF.failed(self._backoff_key)
                logger.warning("router.db read found the database locked (%s); reads skipped for %.1f s",
                               str(exc)[:80], hold)
            raise
        if self._backoff_key:
            READ_BACKOFF.ok(self._backoff_key)
        return cur


def reader(path: Path | str, timeout: float) -> sqlite3.Connection:
    """A read-only connection to an EXISTING router.db that is safe next to this process's own writer (see above).
    Raises sqlite3.OperationalError when the file is missing (mode=rw never creates it) or unreadable, and
    LockedBackoff (a subclass) without opening the file while an earlier locked read's hold is in force (#187)."""
    resolved = Path(path).resolve()
    key = str(resolved)
    left = READ_BACKOFF.held(key)
    if left is not None:
        raise LockedBackoff(f"router.db read skipped: an earlier read found the database locked; next read in {left:.1f} s")
    # Path.as_uri() percent-encodes '#', '?' and '%' (a string-built 'file:' URI would read them as a fragment / query)
    c = sqlite3.connect(resolved.as_uri() + "?mode=rw", uri=True, timeout=timeout, factory=_Reader)
    try:
        c.execute("PRAGMA query_only=ON")
    except BaseException:
        c.close()
        raise
    c._backoff_key = key        # only now: the PRAGMA reads nothing, so it succeeds on a locked db and proves no read
    return c


_lock = threading.Lock()
_stats: dict[str, Any] = {}
_last_log = [0.0]
_suppressed = [0]


def _reset() -> None:
    """Tests: back to a process that has seen no route-log error and holds no read backoff."""
    with _lock:
        _stats.clear()
        _stats.update(count=0, lost=0, recovered=0, last_error_type=None, last_error_at=None, last_op=None)
        _last_log[0] = 0.0
        _suppressed[0] = 0
    READ_BACKOFF.reset()


_reset()


def note_error(op: str, exc: BaseException, *, final: bool) -> None:
    """One failed write attempt of `op` (log_route, log_execution, log_outcome). final: no retry follows (the write is
    lost for log_route; re-raised to its caller for the others). Logs at most once per LOG_EVERY_S, type and message only
    (sqlite messages carry no path or row data)."""
    now = time.time()
    with _lock:
        _stats["count"] += 1
        _stats["lost"] += 1 if final else 0
        _stats["last_error_type"] = type(exc).__name__
        _stats["last_error_at"] = round(now, 3)
        _stats["last_op"] = op
        if now - _last_log[0] < LOG_EVERY_S:
            _suppressed[0] += 1
            return
        _last_log[0], suppressed, _suppressed[0] = now, _suppressed[0], 0
        total = _stats["count"]
    logger.warning("router.db %s failed (%s: %s; %s)%s; %d route-log errors since start", op, type(exc).__name__,
                   str(exc)[:120], "given up" if final else "retrying",
                   f"; {suppressed} more not logged" if suppressed else "", total)


def note_recovered(op: str) -> None:
    """The retry of `op` after a failed attempt succeeded."""
    with _lock:
        _stats["recovered"] += 1


def stats() -> dict[str, Any]:
    """{count: failed attempts, lost: writes given up, recovered: retries that succeeded, last_error_type, last_error_at
    (epoch s), last_op} for this process since start, plus read_backoff (ReadBackoff.view: the hold in force on reads,
    or None)."""
    with _lock:
        out = dict(_stats)
    out["read_backoff"] = READ_BACKOFF.view()
    return out
