"""The numbers and records of backend admission (docs/BACKEND-ADMISSION.md). The owner of every decision is
server.Registry (reserve_opening, reserve_transient, rebuild's overlap), under its one lock; this module holds the
weights, the limits' parsing, one resident backend's record and the memory floor's sampled state. Stdlib only.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from cortados_router import hardware
from cortados_router.provider import run_procs

logger = logging.getLogger("cortados.provider")

MB = 1024 * 1024
# What one resident backend weighs, in MB of RSS (an upper bound: shared pages are counted in each). Measured on the Air
# on 2026-12-02 (docs/POSTMORTEM-AIR-OVERLOAD-2026-12-02.md section 4): Claude backend 244 + its MCP shim 11, Codex
# app-server 103. A search has no shim. A vendor CLI was not measured: the heaviest known weight.
WEIGHTS_MB = {"claude": 255, "codex": 103, "search": 244, "vendor": 255}
# One unit of CORTADOS_PROVIDER_MAX_SESSIONS in weight: the heaviest backend, so that no mix of conversations that the
# count admits is ever refused by the weight. Also what a backend not routed yet is reserved at.
SLOT_MB = max(WEIGHTS_MB.values())
DEFAULT_CAP = 128
# A parent waiting on a worker, the worker, the worker's subagent and one transient fit without retiring anything.
MIN_CAP = 4
# Slots outside the cap for child runs' tool-less side queries (the permission classifier, #166): one per task at the
# proposed Air task cap of 8. SIDE_WAIT_S: how long one waits for a slot when all are taken; a side query takes about
# 12 s with S1 at its worst hour, so one normally frees within it.
SIDE_LANE_SLOTS = 8
SIDE_WAIT_S = 15.0
SIDE_POLL_S = 0.1
# How long an admission waits for the helpers of what it retired after their root is gone: an MCP shim ends on its CLI's
# exit, in milliseconds on an idle host, and refusing over those would be a false 503. One that stays is refused.
HELPER_EXIT_S = 5.0
HELPER_POLL_S = 0.02
# Rebuilds that may run over a full cap at once (old and new backend resident together for one start and one close).
OVERLAP_MAX = 2
RETRY_AFTER_S = 15                  # a refused opening: about one turn or one close later there may be room
SAMPLE_MAX_AGE_S = 90.0             # four reaper ticks: an older memory sample says nothing about now
REASONS = ("capacity", "memory", "overlap", "side_lane")


def parse_cap(raw: str | None) -> int:
    try:
        n = int(raw) if raw else DEFAULT_CAP
    except ValueError:
        n = 0
    if n < MIN_CAP:
        raise ValueError(f"CORTADOS_PROVIDER_MAX_SESSIONS must be an integer of at least {MIN_CAP} (a parent, its "
                         f"worker, the worker's subagent and one transient backend); got {raw!r}")
    return n


def parse_floor(raw: str | None) -> int:
    try:
        n = int(raw) if raw else 0
    except ValueError:
        n = -1
    if n < 0:
        raise ValueError(f"CORTADOS_PROVIDER_MIN_FREE_MB must be an integer of 0 (off) or more; got {raw!r}")
    return n


class Backend:
    """One backend from before it starts until its process is gone. run_procs.track gives it its processes. Fields are
    changed under the registry's lock, except `attach`, which only adds.
    conversation: a held conversation's (else a transient: one-shot, search, vendor turn). opening: the registry's
    `_opening` still counts it. held: counted whether or not a process runs (a transient between reserve and release).
    registry: whose watcher looks under its processes, in a run or not (run_procs.track)."""

    def __init__(self, *, conversation: bool, opening: bool = False, held: bool = False, side: bool = False,
                 kind: str | None = None, registry: Any = None):
        self.registry = registry
        self.conversation, self.opening, self.held, self.side, self.kind = conversation, opening, held, side, kind
        self.procs: list[Any] = []
        self.trees: list[run_procs.Tracked] = []  # every process's tree, orphaned helpers included (track_process)
        self.replaced = False                           # an admission that waits for its exit stands for it meanwhile
        self.session: Any = None                        # a one-shot's session

    def attach(self, proc: Any, kind: str | None) -> None:
        if not any(p is proc for p in self.procs):
            self.procs.append(proc)
        if self.kind is None:
            self.kind = kind if kind in WEIGHTS_MB else "claude"

    def running(self) -> bool:
        # The root exiting is not proof its resident helpers exited, and the watcher's last look is not proof they still
        # run: each remembered helper is looked at again here (system calls only, never ps under admission's lock).
        return any(run_procs.running(p) for p in list(self.procs)) or any(e.alive() for e in list(self.trees))

    def wait_gone(self, end: float) -> None:
        """Until its helpers have followed their exited root, or monotonic `end`. A root that still runs is not waited
        for: close() already did."""
        while (not any(run_procs.running(p) for p in list(self.procs)) and self.running() and time.monotonic() < end):
            time.sleep(HELPER_POLL_S)

    def live(self) -> bool:
        return self.opening or self.held or self.running()

    def mb(self) -> int:
        return WEIGHTS_MB.get(self.kind or "", SLOT_MB)


def kind_of(provider: Any) -> str:
    """The weight class of a conversation's route provider (a base provider id, `codex-cli`, `claude-cli#b`, ...)."""
    return "codex" if str(provider or "").startswith("codex") else "claude"


class Totals:
    def __init__(self):
        self.conversations = self.mb = self.side = self.tool_waiting = self.opening = self.closing = 0
        self.resident: dict[str, dict[str, int]] = {}

    def add(self, kind: str, mb: int, *, side: bool = False) -> None:
        r = self.resident.setdefault(kind, {"count": 0, "mb": 0})
        r["count"] += 1
        r["mb"] += mb
        if side:
            self.side += 1                              # outside the cap: shown, never charged to it
        else:
            self.mb += mb


def read_available_bytes() -> int:
    """macOS available memory by hardware.py's reader; raises when it cannot be read (another OS, vm_stat failed)."""
    return hardware.parse_vm_stat(hardware.default_run([hardware.VM_STAT]))


class MemoryFloor:
    """The free-memory floor's last sample. sample() is called by the reaper thread only; low() never reads anything.
    No sample, a failed one or one past SAMPLE_MAX_AGE_S admits (fail open): the floor is the second line behind the cap,
    and a broken sensor must not stop the provider. Each change of state is logged once."""

    def __init__(self, floor_mb: int, reader: Callable[[], int] = read_available_bytes,
                 clock: Callable[[], float] = time.monotonic):
        self.floor_mb, self._reader, self._clock = floor_mb, reader, clock
        self._lock = threading.Lock()
        self._bytes: int | None = None
        self._at: float | None = None
        self._said = ""

    def sample(self) -> None:
        if not self.floor_mb:
            return
        try:
            got: int | None = int(self._reader())
            why = None
        except Exception as exc:
            got, why = None, type(exc).__name__
        with self._lock:
            self._bytes, self._at = got, self._clock()
        self._say(why)

    def _state(self) -> tuple[str, int | None]:
        if not self.floor_mb:
            return "off", None
        with self._lock:
            got, at = self._bytes, self._at
        if got is None or at is None or self._clock() - at > SAMPLE_MAX_AGE_S:
            return "unknown", None
        return ("low" if got < self.floor_mb * MB else "ok"), got // MB

    def _say(self, why: str | None = None) -> str:
        state, mb = self._state()
        with self._lock:
            changed, self._said = state != self._said, state
        if changed and state == "unknown":
            logger.warning("memory floor: no usable sample (%s); new backends are admitted, the cap still holds",
                           why or "none yet, or too old")
        elif changed and state == "low":
            logger.warning("memory floor: %d MB available, below %d MB; new backends are refused", mb, self.floor_mb)
        return state

    def low(self) -> bool:
        return self._say() == "low"

    def view(self) -> dict[str, Any]:
        state, mb = self._state()
        return {"state": state, "floor_mb": self.floor_mb, "available_mb": mb}
