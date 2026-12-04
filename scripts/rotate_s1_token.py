#!/usr/bin/env python3
"""Rotate the S1 scorer token in every place THIS host reads it (#82). Dry run unless --apply --owner-present.

    scripts/rotate_s1_token.py studio|air|pro [--new-token-file F] [--old-token-file F] [--apply --owner-present]

Every place the token is read (PLACES below; `required` names the hosts where it must exist):
  com.cortados.s1-scorer.plist       the scorer itself (s1/serve.py); the Studio's current token
  com.cortados.s1-continuous.plist   the training supervisor's probes (s1/overnight.py)
  train-config.env                   sourced by s1/nightly.sh AFTER the plist's environment, so it wins when it sets it
  com.cortados.provider.plist        provider environment, where a host sets it there
  provider.env                       the provider's environment (cortados_router/core.py); the Air's current token
  env                                the router's shared env file ($CORTADOS_HOME/env)
  ~/.config/cortados/*gate-token     the local gates' own credential, normally DIFFERENT from the S1 token: changed only
                                     when the file holds the old S1 token, else reported and left alone

Nothing is changed unless all places pass: a missing required place, a place on a third token, an unreadable line, a
symlink, or the old token in a file not listed here refuses. A failed write restores the places already written. No
token is ever printed. launchd is never touched: the restarts are printed for the owner.
Runbook: docs/runbooks/S1-TOKEN-ROTATION.md. Exit: 0 ok, 1 write failed and restored, 2 refused.
"""
from __future__ import annotations

import argparse
import os
import plistlib
import re
import stat
import sys
from pathlib import Path
from typing import NamedTuple

KEYS = ("CORTADOS_S1_TOKEN", "WANGCAI_S1_TOKEN")          # compat.getenv still reads the legacy name
TOKEN = re.compile(r"\A[A-Za-z0-9_-]{32,256}\Z")          # 32 = local_gate's 128-bit hex floor; safe in env and plist
ENV_LINE = re.compile(r"""^([ \t]*(?:export[ \t]+)?(CORTADOS_S1_TOKEN|WANGCAI_S1_TOKEN)=)(["']?)([A-Za-z0-9._~+/=-]+)(\3[ \t]*\r?)$""")
NAMED = re.compile(r"\b(?:CORTADOS|WANGCAI)_S1_TOKEN\b")
SCAN_MAX = 1 << 20      # config files are far smaller; a larger file here is a log or database, not configuration


class Place(NamedTuple):
    path: str
    kind: str                      # plist | env | file
    required: tuple = ()


PLACES = (
    Place("Library/LaunchAgents/com.cortados.s1-scorer.plist", "plist", ("studio",)),
    Place("Library/LaunchAgents/com.cortados.s1-continuous.plist", "plist", ("studio",)),
    Place("cortados/train/data/train-config.env", "env", ("studio",)),
    Place("Library/LaunchAgents/com.cortados.provider.plist", "plist"),
    Place(".cortados/provider.env", "env", ("air",)),
    Place(".cortados/env", "env"),
)
GATE_DIR, GATE_GLOB = ".config/cortados", "*gate-token"
# required, but allowed not to set the key (then the plist's value applies)
KEY_OPTIONAL = ("cortados/train/data/train-config.env",)
AUTHORITY = {"studio": PLACES[0].path, "air": ".cortados/provider.env"}
RESTARTS = {"studio": "com.cortados.s1-scorer, then com.cortados.s1-continuous", "air": "com.cortados.provider",
            "pro": "com.cortados.local-gate if its token file changed"}


class Refused(Exception):
    pass


def read_private(path: Path, forbidden: int = 0o022) -> bytes:
    """A regular file of ours, no symlink, none of the `forbidden` mode bits set."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise Refused(f"{path}: cannot open ({type(exc).__name__}; a symlink is refused)") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise Refused(f"{path}: not a regular file owned by this user")
        if st.st_mode & forbidden:
            raise Refused(f"{path}: mode {oct(st.st_mode & 0o777)} is too open")
        data = f.read(SCAN_MAX + 1)
    if len(data) > SCAN_MAX:
        raise Refused(f"{path}: larger than {SCAN_MAX} bytes")
    return data


def write_private(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Replace atomically: a reader sees the old file or the new one."""
    tmp = path.with_name(f".{path.name}.rotate-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            os.fchmod(f.fileno(), mode)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise


def load_token(path: Path) -> str:
    try:
        token = read_private(path, 0o077).decode("ascii").strip()
    except UnicodeDecodeError:
        raise Refused(f"{path}: not a token") from None
    return token


def text_of(data: bytes, path: Path) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused(f"{path}: not UTF-8") from None


def values(kind: str, data: bytes, path: Path) -> list[str]:
    """The S1 token values the place holds."""
    if kind == "plist":
        env = load_plist(data, path).get("EnvironmentVariables") or {}
        return [str(env[k]) for k in KEYS if k in env]
    if kind == "file":
        return [text_of(data, path).strip()]
    found: dict[str, str] = {}
    for n, line in enumerate(text_of(data, path).split("\n"), 1):
        if line.lstrip().startswith("#") or not NAMED.search(line):
            continue
        m = ENV_LINE.match(line)
        if not m or m.group(2) in found:
            raise Refused(f"{path}: line {n} is not one plain assignment of the token")
        found[m.group(2)] = m.group(4)
    return list(found.values())


def load_plist(data: bytes, path: Path) -> dict:
    try:
        doc = plistlib.loads(data)
    except Exception as exc:                      # plistlib raises parser-specific types; the text may hold the token
        raise Refused(f"{path}: unreadable plist ({type(exc).__name__})") from None
    if not isinstance(doc, dict):
        raise Refused(f"{path}: not a plist dictionary")
    return doc


def replaced(kind: str, data: bytes, path: Path, old: str, new: str) -> bytes:
    if kind == "plist":
        doc = load_plist(data, path)
        for k in KEYS:
            if doc["EnvironmentVariables"].get(k) == old:
                doc["EnvironmentVariables"][k] = new
        return plistlib.dumps(doc, fmt=plistlib.FMT_BINARY if data.startswith(b"bplist") else plistlib.FMT_XML,
                              sort_keys=False)
    if kind == "file":
        return data.replace(old.encode(), new.encode())
    return "\n".join(ENV_LINE.sub(lambda m: m.group(1) + m.group(3) + (new if m.group(4) == old else m.group(4))
                                  + m.group(5), line) for line in text_of(data, path).split("\n")).encode()


def unlisted(home: Path, listed: set[Path], old: str) -> tuple[list[Path], list[Path]]:
    """(files that still hold the old token and are not listed, backups that hold it). Small config files only."""
    live, backups = [], []
    for folder in ("Library/LaunchAgents", ".config/cortados", ".cortados"):
        base = home / folder
        for p in sorted(base.iterdir()) if base.is_dir() else ():
            if p in listed or not p.is_file() or p.stat().st_size > SCAN_MAX:
                continue
            try:
                data = p.read_bytes()
                if data.startswith(b"bplist"):
                    data = plistlib.dumps(plistlib.loads(data))
            except Exception as exc:
                raise Refused(f"{p}: cannot be scanned ({type(exc).__name__})") from None
            if old.encode() in data:
                (backups if ".bak" in p.name else live).append(p)
    return live, backups


def plan(host: str, home: Path, old: str | None, new: str | None, say) -> list[tuple[Path, bytes, bytes]]:
    """[(path, bytes now, bytes after)] for the places to change. Refused when any place is not provably covered."""
    if old is None:
        if host not in AUTHORITY:
            raise Refused(f"{host} has no place that always holds the S1 token: give --old-token-file")
        source = home / AUTHORITY[host]
        kind = next(p.kind for p in PLACES if p.path == AUTHORITY[host])
        held = values(kind, read_private(source), source)
        if not held:
            raise Refused(f"{source}: sets no S1 token")
        old = held[0]
        if new is not None and old == new:
            raise Refused("the current token is already the new one: give --old-token-file to finish a partial rotation")
    if not TOKEN.match(old):
        raise Refused("the old token is not a plausible token (32-256 of A-Z a-z 0-9 _ -)")
    if new is not None and (not TOKEN.match(new) or new == old):
        raise Refused("the new token must be 32-256 of A-Z a-z 0-9 _ - and differ from the old one")
    gate_dir = home / GATE_DIR
    # local-gate-token is listed even when absent, so the dry run shows that it was looked for
    names = sorted({"local-gate-token", *(p.name for p in gate_dir.glob(GATE_GLOB))})
    places = [*PLACES, *(Place(f"{GATE_DIR}/{n}", "file") for n in names)]
    changes, problems = [], []
    for place in places:
        path = home / place.path
        need = host in place.required
        if not os.path.lexists(path):
            say(f"  {'MISSING' if need else 'absent '}  {path}")
            if need:
                problems.append(f"{path}: required on {host} and missing")
            continue
        try:
            data = read_private(path, 0o077 if place.kind == "file" else 0o022)
            held = values(place.kind, data, path)
        except Refused as exc:
            problems.append(str(exc))
            continue
        if not held:
            say(f"  no token {path}")
            if need and place.path not in KEY_OPTIONAL:
                problems.append(f"{path}: required on {host} and sets no S1 token")
            continue
        strange = [v for v in held if v not in (old, new)]
        if strange and place.kind == "file":
            say(f"  own token (left alone)  {path}")
        elif strange:
            problems.append(f"{path}: holds a different S1 token")
        elif old in held:
            say(f"  change   {path}")
            changes.append((path, data, replaced(place.kind, data, path, old, new) if new else data))
        else:
            say(f"  already new  {path}")
    live, backups = unlisted(home, {home / p.path for p in places}, old)
    problems += [f"{p}: holds the old token but is not a listed place" for p in live]
    for p in backups:
        say(f"  backup still holds the old token (useless after rotation, not changed)  {p}")
    if problems:
        raise Refused("; ".join(problems))
    return changes


def apply(changes: list[tuple[Path, bytes, bytes]]) -> None:
    done: list[tuple[Path, bytes, bytes, int]] = []
    try:
        for path, before, after in changes:
            mode = stat.S_IMODE(path.stat().st_mode)
            if read_private(path) != before:
                raise OSError(f"{path} changed while the rotation ran")
            write_private(path, after)
            done.append((path, before, after, mode))
    except (OSError, Refused) as exc:
        kept = []
        for path, before, after, mode in reversed(done):
            try:
                if read_private(path) != after:
                    raise OSError("edited since")
                write_private(path, before, mode)
            except (OSError, Refused) as err:
                kept.append(f"{path} ({type(err).__name__})")
        raise RuntimeError(f"{exc}" + (f"; NOT RESTORED: {', '.join(kept)}" if kept else "; every place restored")) from None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Rotate the S1 scorer token on this host (dry run by default).")
    ap.add_argument("host", choices=("studio", "air", "pro"))
    ap.add_argument("--new-token-file", type=Path)
    ap.add_argument("--old-token-file", type=Path)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--owner-present", action="store_true", help="the owner is here (#82); required by --apply")
    ap.add_argument("--home", type=Path, default=Path.home())
    a = ap.parse_args(argv)
    try:
        if a.apply and not (a.owner_present and a.new_token_file):
            raise Refused("--apply needs --owner-present and --new-token-file")
        new = load_token(a.new_token_file) if a.new_token_file else None
        old = load_token(a.old_token_file) if a.old_token_file else None
        print(f"S1 token places on {a.host}:")
        changes = plan(a.host, a.home, old, new, print)
    except Refused as exc:
        print(f"REFUSED (nothing changed): {exc}", file=sys.stderr)
        return 2
    if not a.apply:
        print(f"dry run: {len(changes)} place(s) would change; nothing was written")
        return 0
    try:
        apply(changes)
    except RuntimeError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"{len(changes)} place(s) changed. Restart now (owner): {RESTARTS[a.host]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
