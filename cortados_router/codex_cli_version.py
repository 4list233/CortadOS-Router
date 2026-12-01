"""The single supported Codex CLI version range.

The dynamic-tools app-server API was exercised live on 0.163.0 only.  The
/status parser has real captures for 0.163.0, 0.164.0, and 0.166.0, and keeps
its strict per-line layout rules: a version inside this range whose screen
layout changes still fails loudly rather than being silently accepted.
"""
from __future__ import annotations

import re

SUPPORTED_MIN = "0.163.0"
SUPPORTED_MAX = "0.166.0"
_VERSION = re.compile(r"\A(\d+)\.(\d+)\.(\d+)\Z")


class UnsupportedCodexVersion(ValueError):
    """The installed Codex CLI is absent, malformed, or outside the range."""


def parse(text: str) -> tuple[int, int, int]:
    if not isinstance(text, str):
        raise ValueError("version is not a string")
    match = _VERSION.fullmatch(text)
    if not match:
        raise ValueError("version is malformed")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


_MIN = parse(SUPPORTED_MIN)
_MAX = parse(SUPPORTED_MAX)


def supported(version: str) -> bool:
    try:
        value = parse(version)
    except ValueError:
        return False
    return _MIN <= value <= _MAX


def check(version: str | None, component: str) -> str:
    if version is None:
        raise UnsupportedCodexVersion(
            f"Codex CLI reports no version; supported range {SUPPORTED_MIN}-{SUPPORTED_MAX} ({component}); "
            "install a supported Codex CLI, or verify the new version and widen the range in "
            "cortados_router/codex_cli_version.py"
        )
    try:
        value = parse(version)
    except ValueError:
        raise UnsupportedCodexVersion(
            f"Codex CLI reports a malformed version {version!r}; supported range {SUPPORTED_MIN}-{SUPPORTED_MAX} "
            f"({component}); install a supported Codex CLI, or verify the new version and widen the range in "
            "cortados_router/codex_cli_version.py"
        ) from None
    if not (_MIN <= value <= _MAX):
        raise UnsupportedCodexVersion(
            f"Codex CLI v{version} is outside the supported range {SUPPORTED_MIN}-{SUPPORTED_MAX} ({component}); "
            "install a supported Codex CLI, or verify the new version and widen the range in "
            "cortados_router/codex_cli_version.py"
        )
    return version
