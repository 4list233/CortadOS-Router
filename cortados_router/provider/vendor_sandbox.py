"""Stateless vendor lanes (cursor-agent, agy): the macOS Seatbelt profile and one sandboxed process per backend turn.

Contract: docs/STATELESS-VENDOR-LANES.md "Build contract" (2). This file starts as the shared types the lane adapters
import (LaneError, SandboxSpec, RunResult); build_profile and run are filled in by the sandbox worker.
Stdlib only.
"""
from __future__ import annotations

from dataclasses import dataclass, field

# kind -> retryable (the conversation re-routes to another lane for this turn). All are retryable for the turn; the
# kind is metadata for the views and logs. Messages are fixed words, never vendor output or prompt text.
LANE_ERROR_KINDS: dict[str, bool] = {
    "not-signed-in": True,
    "timeout": True,
    "exec-failed": True,
    "bad-output": True,
    "model-unavailable": True,
    "rate-limited": True,
    "vendor-error": True,
    "too-large": True,
    "unsupported": True,
    "binary-missing": True,
    "settings-refused": True,
    "forbidden-env": True,
    "sandbox-unavailable": True,
}


class LaneError(Exception):
    """A vendor lane could not serve this turn. `kind` is one of LANE_ERROR_KINDS; `retryable` says the turn may be
    re-routed to another lane. The message is fixed words only (never vendor output, prompt text or paths that may be
    private)."""

    def __init__(self, kind: str, message: str = "") -> None:
        if kind not in LANE_ERROR_KINDS:
            raise ValueError(f"unknown lane error kind: {kind!r}")
        self.kind = kind
        self.retryable = LANE_ERROR_KINDS[kind]
        super().__init__(message or kind)


@dataclass(frozen=True)
class SandboxSpec:
    """What one lane's Seatbelt profile allows beyond the per-turn workdir. Every path is absolute."""
    binary: str
    exec_literals: tuple[str, ...] = ()
    exec_subpaths: tuple[str, ...] = ()
    read_literals: tuple[str, ...] = ()
    read_subpaths: tuple[str, ...] = ()
    write_subpaths: tuple[str, ...] = ()
    loopback: bool = False


@dataclass
class LaneOutput:
    text: str
    usage: dict
    vendor_ref: str | None


@dataclass
class RunResult:
    stdout: str
    stderr: str
    exit_code: int
    elapsed_s: float
    workdir: str = ""
    notes: list[str] = field(default_factory=list)
