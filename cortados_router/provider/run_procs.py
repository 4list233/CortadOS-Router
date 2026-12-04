"""Which run a backend process belongs to, and ending a whole process tree (docs/RUN-ENDED.md).

The handler serves a request inside scope(registry, run_id); every backend Popen site calls track(proc) right after the
start, so an opening, a one-shot, a search or a vendor process that is in no registry can still be ended with its run.
Outside a scope a backend's process tree is still watched for its admission record (docs/BACKEND-ADMISSION.md), but
belongs to no run. Stdlib only.
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import logging
import os
import signal
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Iterator

logger = logging.getLogger(__name__)

PS = "/bin/ps"
PS_TIMEOUT_S = 5.0
TERM_GRACE_S = 2.0           # SIGTERM to SIGKILL
KILL_GRACE_S = 5.0           # after SIGKILL: what is still there is reported and retried by the reaper tick
_POLL_S = 0.1
_current = threading.local()


@contextlib.contextmanager
def scope(registry: Any, run_id: str | None) -> Iterator[None]:
    """Requests of `run_id` on this thread: the processes they start are that run's."""
    before = getattr(_current, "value", None)
    _current.value = (registry, run_id) if run_id else None
    try:
        yield
    finally:
        _current.value = before


def current(registry: Any) -> str | None:
    """The run this thread serves for `registry`, or None."""
    value = getattr(_current, "value", None)
    return value[1] if value is not None and value[0] is registry else None


@contextlib.contextmanager
def holding(backend: Any) -> Iterator[None]:
    """The processes this thread starts are those of `backend` (admission.Backend, docs/BACKEND-ADMISSION.md)."""
    before = getattr(_current, "backend", None)
    _current.backend = backend
    try:
        yield
    finally:
        _current.backend = before


def held_backend() -> Any:
    return getattr(_current, "backend", None)


def track(proc: Any, kind: str | None = None) -> None:
    """A backend process was started on this thread. One of a run that already ended is ended at once; its starter then
    sees it exit, as after any crash. `kind`: its admission weight class (admission.WEIGHTS_MB)."""
    backend = held_backend()
    if backend is not None:
        backend.attach(proc, kind)
    value = getattr(_current, "value", None)
    if value is not None:
        value[0].track_process(value[1], proc)
    elif getattr(backend, "registry", None) is not None:
        backend.registry.track_process(None, proc)      # no run: watched for admission only, never ended with a run


def running(proc: Any) -> bool:
    """Whether a Popen still runs. A stand-in without a real poll() never counts."""
    try:
        return proc.poll() is None
    except Exception:
        return False


def _table() -> dict[int, tuple[int, str]] | None:
    """pid -> (parent pid, start time) of every live process, zombies left out; None when ps failed. The start time
    (ps lstart) with the pid names one process: a reused pid has another."""
    try:
        r = subprocess.run([PS, "-Ao", "pid=,ppid=,stat=,lstart="], capture_output=True, text=True, timeout=PS_TIMEOUT_S,
                           env={"PATH": "/bin:/usr/bin", "LC_ALL": "C", "TZ": "UTC"})   # as _start_time writes it
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    out: dict[int, tuple[int, str]] = {}
    for line in r.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[0].isdigit() and parts[1].isdigit() and not parts[2].startswith("Z"):
            out[int(parts[0])] = (int(parts[1]), parts[3].strip())
    return out


# proc_pidinfo(pid, PROC_PIDTBSDINFO) fills a 136-byte struct proc_bsdinfo, pbi_start_tvsec at 120 (<sys/proc_info.h>).
_PIDTBSDINFO, _BSDINFO_SIZE, _BSDINFO_START = 3, 136, 120
try:
    _pidinfo = ctypes.CDLL(None, use_errno=True).proc_pidinfo if sys.platform == "darwin" else None
except (OSError, AttributeError):
    _pidinfo = None
if _pidinfo is not None:
    _pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    _pidinfo.restype = ctypes.c_int


def _start_time(pid: int) -> str | None:
    """The start time _table() gives `pid`, by one system call; "" when there is no such process (a zombie is none), None
    when it cannot be told (another user's process, another OS)."""
    if _pidinfo is None:
        return None
    buf = ctypes.create_string_buffer(_BSDINFO_SIZE)
    ctypes.set_errno(0)
    if _pidinfo(pid, _PIDTBSDINFO, 0, buf, _BSDINFO_SIZE) != _BSDINFO_SIZE:
        return "" if ctypes.get_errno() == errno.ESRCH else None
    return time.asctime(time.gmtime(struct.unpack_from("=Q", buf, _BSDINFO_START)[0]))


def same_process(pid: int, start: str) -> bool:
    """Whether the process remembered as (pid, start) still runs: no process is started, so it is cheap enough for a
    caller holding a lock. What cannot be told counts as running (the watcher's next look tells)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass                                            # there, but not ours to signal
    now = _start_time(pid)
    return now is None or now == start


def _below(roots: list[int], table: dict[int, tuple[int, str]]) -> dict[int, str]:
    """pid -> start time of every descendant of `roots` (helpers that left the process group included)."""
    kids: dict[int, list[int]] = {}
    for pid, (parent, _) in table.items():
        kids.setdefault(parent, []).append(pid)
    out: dict[int, str] = {}
    stack = list(roots)
    while stack:
        for pid in kids.get(stack.pop(), []):
            if pid not in out and pid not in roots:
                out[pid] = table[pid][1]
                stack.append(pid)
    return out


def descendants(root: int) -> list[int]:
    return sorted(_below([root], _table() or {}))


class Tracked:
    """One backend process and every descendant ever seen under it (pid -> start time). Remembered while the root lives,
    so a helper that left the root's session is still found, and only as that very process, after the root crashed."""

    def __init__(self, proc: Any):
        self.proc = proc
        self.born = time.monotonic()
        self.lock = threading.Lock()
        self.seen: dict[int, str] = {}

    def observe(self, table: dict[int, tuple[int, str]]) -> None:
        """Take in a _table() taken AFTER this entry existed. The root counts only if it still runs now, after the table:
        it was not reaped before the table then, so its pid in it is its own."""
        pid = getattr(self.proc, "pid", None)           # never 0 or 1: everything on the machine is under those
        root = [pid] if isinstance(pid, int) and pid > 1 and running(self.proc) else []
        with self.lock:
            self.seen = {pid: st for pid, st in self.seen.items() if pid in table and table[pid][1] == st}
            self.seen.update(_below(root + list(self.seen), table))

    def left(self) -> int:
        """Processes still there, by the last observation."""
        with self.lock:
            n = len(self.seen)
        return n + (1 if running(self.proc) else 0)

    def alive(self) -> bool:
        """Whether anything of it runs NOW: the remembered helpers are looked at again, so one that exited (or whose pid
        is another process's) since the last observation does not count. Helpers never observed are not seen."""
        return running(self.proc) or any(same_process(pid, start) for pid, start in self.helpers().items())

    def helpers(self) -> dict[int, str]:
        with self.lock:
            return dict(self.seen)


def observe(entries: list) -> None:
    """One ps look for all `entries`; a failed one changes nothing (what was remembered stays remembered)."""
    table = _table()
    if table is not None:
        for e in entries:
            e.observe(table)


def _signal(entries: list, sig: int) -> None:
    """Roots through their Popen (never a reaped, reused pid). Helpers only as the process remembered: looked up again
    right here, and none when that look fails (retried by the next advance)."""
    table = _table()
    for e in entries:
        with contextlib.suppress(Exception):
            e.proc.send_signal(sig)
        for pid, start in e.helpers().items():
            if table is not None and pid in table and table[pid][1] == start:
                with contextlib.suppress(OSError):
                    os.kill(pid, sig)


def stop_trees(entries: list, term_grace_s: float | None = None, kill_grace_s: float | None = None) -> int:
    """End every process tree of `entries` (Tracked): SIGTERM, then SIGKILL for what is left. Returns how many processes
    are still there at the end (0: all gone). One ps per look for all trees together, so many cost what one does."""
    if not any(e.left() for e in entries):
        return 0
    observe(entries)
    _signal(entries, signal.SIGTERM)
    for sig, grace in ((signal.SIGKILL, TERM_GRACE_S if term_grace_s is None else term_grace_s),
                       (None, KILL_GRACE_S if kill_grace_s is None else kill_grace_s)):
        end = time.monotonic() + grace
        while True:
            observe(entries)                                # helpers started meanwhile included
            left = sum(e.left() for e in entries)
            if not left:
                return 0
            if time.monotonic() >= end:
                break
            time.sleep(_POLL_S)
        if sig is not None:
            _signal(entries, sig)
    return left


# How often a registry looks under its tracked backends: often while one is young (CLIs start their helpers first), then
# rarely. A helper started and orphaned between two looks is the one case not found.
WATCH_YOUNG_S, WATCH_FAST_S, WATCH_SLOW_S = 15.0, 0.5, 5.0


def watch_delay(entries: list) -> float:
    now = time.monotonic()
    return WATCH_FAST_S if any(now - e.born < WATCH_YOUNG_S for e in entries) else WATCH_SLOW_S
