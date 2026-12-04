"""Warn when the installed Codex CLI drifts (#53): outside the supported range, or beside a stale sidecar copy.

`codex-code-mode-host` is copied next to `codex` by hand (dynamic tools are served through it) and carries no version
string, so a reinstall that replaces only `codex` is not visible from the files alone. `record` stores the verified
pair's version and hashes; `check` compares against it and warns. Nothing is ever copied, installed or refused here:
the refusal of an unsupported version is codex_cli_version.check, at the app-server bridge and the /status parser.

    python3 -B -m cortados_router.codex_install_check check|record [--codex-bin PATH] [--record-file PATH]

`codex --version` is the only command run (no login, no quota). Exit: 0 no drift / recorded, 1 drift or refused.
The re-copy step: docs/PROVIDER-PLAN.md, "Codex CLI reinstall".
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from cortados_router import codex_cli_version
from cortados_router.compat import getenv
from cortados_router.provider.child_env import backend_env

SIDECAR = "codex-code-mode-host"
# `codex --version` prints and exits at once. Too small: a cold 250 MB binary reads as unreadable (a false warning);
# too large: a hung CLI only delays this warning, which runs on its own thread at provider start.
PROBE_TIMEOUT_S = 15.0
_VERSION = re.compile(r"\Acodex-cli (\S{1,40})\s*\Z")


def default_record() -> Path:
    return Path(getenv("CORTADOS_CODEX_INSTALL_RECORD") or Path.home() / ".config/cortados/codex-install.json").expanduser()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _version(binary: str) -> str:
    env = backend_env("codex")
    out = subprocess.run([binary, "--version"], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                         timeout=PROBE_TIMEOUT_S)
    m = _VERSION.match(out.stdout)
    return codex_cli_version.check(m.group(1) if m and out.returncode == 0 else None, "installed CLI")


def _resolve(codex_bin: str) -> str:
    found = shutil.which(codex_bin)
    if not found:
        raise FileNotFoundError(f"Codex CLI not found: {codex_bin}")
    return found


def _install(binary: str, version: str) -> dict:
    """The pair as installed. The sidecar sits beside the path the CLI is run by, as scarcity._codex_probe looks for it."""
    sidecar = Path(binary).with_name(SIDECAR)
    return {"version": version, "codex_sha256": _sha256(Path(binary)),
            "sidecar_sha256": _sha256(sidecar) if sidecar.is_file() else None}


def _load(path: Path) -> dict | None:
    """The recorded pair; None when there is no record. ValueError when it cannot be trusted."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ("version", "codex_sha256")) \
            or not isinstance(data.get("sidecar_sha256"), (str, type(None))) or "sidecar_sha256" not in data:
        raise ValueError("not a recorded install")
    return data


def warnings(codex_bin: str = "codex", record_file: Path | None = None) -> list[str]:
    """One line per drift; empty when the install is the recorded one and supported."""
    path = record_file or default_record()
    try:
        binary = _resolve(codex_bin)
    except FileNotFoundError as exc:
        return [str(exc)]
    out: list[str] = []
    version = "unknown"
    try:
        version = _version(binary)
    except ValueError as exc:                         # codex_cli_version.UnsupportedCodexVersion names the range
        out.append(str(exc))
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"Codex CLI version unreadable ({type(exc).__name__}): {binary}"]
    try:
        now = _install(binary, version)
    except OSError as exc:
        return [*out, f"Codex CLI install unreadable ({type(exc).__name__}): {binary}"]
    try:
        was = _load(path)
    except (OSError, ValueError) as exc:
        return [*out, f"Codex install record unreadable ({type(exc).__name__}): {path}; verify the pair and record it again"]
    if was is None:
        if now["sidecar_sha256"]:
            out.append(f"Codex install not recorded: verify that {SIDECAR} belongs to Codex {version}, then run "
                       "codex_install_check record")
        return out
    codex_changed = now["codex_sha256"] != was["codex_sha256"]
    sidecar_changed = now["sidecar_sha256"] != was["sidecar_sha256"]
    moved = f"Codex CLI {was['version']} -> {version}"
    if sidecar_changed and not now["sidecar_sha256"]:
        out.append(f"{moved}: {SIDECAR} is missing beside {binary}; re-copy it from the same release, then record")
    elif codex_changed and not sidecar_changed and now["sidecar_sha256"]:
        out.append(f"{moved}: codex was reinstalled but {SIDECAR} was not; re-copy it from the same release, then record")
    elif codex_changed:
        out.append(f"{moved}: install changed since it was recorded; verify the pair, then record")
    elif sidecar_changed:
        out.append(f"{moved}: {SIDECAR} changed since it was recorded; verify the pair, then record")
    return out


def record(codex_bin: str = "codex", record_file: Path | None = None) -> dict:
    """Store the verified pair (0600, atomic). Raises for an absent or unsupported CLI."""
    path = record_file or default_record()
    binary = _resolve(codex_bin)
    data = _install(binary, _version(binary))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink()
        raise
    return data


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Check or record the installed Codex CLI and its sidecar (#53).")
    ap.add_argument("command", choices=("check", "record"))
    ap.add_argument("--codex-bin", default=getenv("CORTADOS_PROVIDER_CODEX_BIN") or "codex")
    ap.add_argument("--record-file", type=Path, default=None)
    a = ap.parse_args(argv)
    if a.command == "record":
        try:
            print(f"recorded Codex CLI {record(a.codex_bin, a.record_file)['version']}")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"not recorded: {exc}")
            return 1
        return 0
    found = warnings(a.codex_bin, a.record_file)
    for line in found:
        print(f"WARNING: {line}")
    if not found:
        print("Codex CLI install: no drift")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
