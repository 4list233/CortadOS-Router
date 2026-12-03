#!/usr/bin/env python3
"""Air housekeeping (#52): rotate the provider log, send router.db to the Studio, name leftovers.

    scripts/air_housekeeping.py rotate-log [--log F] [--max-bytes N] [--keep N] [--apply]
    scripts/air_housekeeping.py sync-db --dest HOST:PATH [--source F] [--snapshot F] [--apply]
    scripts/air_housekeeping.py audit [--home DIR]                # read-only, never deletes

rotate-log and sync-db only say what they would do unless --apply. Schedules: integrations/launchd/
com.cortados.provider-log-rotate.plist and com.cortados.router-db-sync.plist; runbook docs/runbooks/AIR-HOUSEKEEPING.md.
Exit: 0 ok, 1 failed (audit: something is left over), 2 usage.
"""
from __future__ import annotations

import argparse
import fcntl
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

# The provider wrote 63 MB in about four weeks (Air, 2026-12-02). Smaller: an incident's lines rotate away within days;
# larger: grep on the live log slows. Five archives keep about two months at that rate.
LOG_MAX_BYTES = 20 * 1024 * 1024
LOG_KEEP = 5
# router.db is ~570 MB; a copy is seconds and the send minutes on the tailnet. Too small kills a healthy send; too large
# hides a stuck one behind the 15-minute schedule (launchd never overlaps runs of one job).
BACKUP_TIMEOUT_S = 120.0
SEND_TIMEOUT_S = 600.0
BACKUP_PAGES = 4096     # 16 MB a step: the source's read lock is held for milliseconds, so the provider's writes pass
DEST = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*:(?:~/|/)?[A-Za-z0-9_][A-Za-z0-9._/-]*\Z")
LEFTOVERS = (".cache/huggingface", ".venv-mlx", "cortados-router/.venv-mlx", "cortados/.venv-mlx")


def rotate_log(log: Path, max_bytes: int, keep: int, apply: bool) -> None:
    """Copy then truncate. launchd holds StandardOutPath open with O_APPEND, so a rename would leave the provider
    writing to the archive until a restart; after a truncate its next write lands at offset 0. Truncation happens only
    when the copy has caught up with the file, so a failure can repeat lines but not lose the log."""
    with os.fdopen(os.open(log, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK), "r+b") as src:
        st = os.fstat(src.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"{log} is not a regular file")
        if st.st_size < max_bytes:
            print(f"{log}: {st.st_size} bytes, under {max_bytes}: nothing to do")
            return
        if not apply:
            print(f"dry run: {log} ({st.st_size} bytes) would be rotated, keeping {keep}")
            return
        fcntl.flock(src, fcntl.LOCK_EX | fcntl.LOCK_NB)       # two rotations at once would each archive half
        tmp = Path(f"{log}.rotating")
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(out, "wb") as dst:
                os.fchmod(dst.fileno(), 0o600)
                copy_tail(src, dst)
                os.fsync(dst.fileno())
                # what arrived during the first copy, then the truncate, with nothing slow in between
                while True:
                    copy_tail(src, dst)
                    if os.fstat(src.fileno()).st_size == src.tell():
                        break
                for n in range(keep - 1, 0, -1):
                    if os.path.lexists(f"{log}.{n}"):
                        os.replace(f"{log}.{n}", f"{log}.{n + 1}")
                os.replace(tmp, f"{log}.1")
                copy_tail(src, dst)
                os.ftruncate(src.fileno(), 0)
        except BaseException:
            if tmp.exists():
                tmp.unlink()
            raise
    print(f"{log}: rotated")


def copy_tail(src, dst) -> None:
    for block in iter(lambda: src.read(1 << 20), b""):
        dst.write(block)
    dst.flush()


def snapshot_db(source: Path, snapshot: Path) -> None:
    """A consistent copy through SQLite's backup API (a file copy of a live rollback-journal db can be torn)."""
    if os.path.realpath(source) == os.path.realpath(snapshot):
        raise OSError("the snapshot path is the source")
    tmp = Path(f"{snapshot}.tmp")
    if os.path.lexists(tmp):
        tmp.unlink()
    os.close(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    deadline = time.monotonic() + BACKUP_TIMEOUT_S

    def progress(status, remaining, total):
        if time.monotonic() > deadline:      # a write by the provider restarts the copy; give up rather than spin
            raise TimeoutError(f"backup not finished in {BACKUP_TIMEOUT_S:.0f} s")
    try:
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as src, \
                closing(sqlite3.connect(tmp)) as dst:
            src.backup(dst, pages=BACKUP_PAGES, progress=progress, sleep=0.01)
            if dst.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise OSError("the snapshot fails quick_check")
        os.replace(tmp, snapshot)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise


def sync_db(source: Path, snapshot: Path, dest: str, apply: bool) -> None:
    if not apply:
        print(f"dry run: {source} would be snapshotted to {snapshot} and sent to the Studio")
        return
    with open(f"{snapshot}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        snapshot_db(source, snapshot)
        # no --inplace: rsync writes a temporary file there and renames it, so the nightly never reads half a database;
        # -t keeps the snapshot's time, which s1/nightly.sh's staleness check reads
        argv = ["/usr/bin/rsync", "-tpz", "--timeout=60", "-e", "ssh -o BatchMode=yes -o ConnectTimeout=10",
                str(snapshot), dest]
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=SEND_TIMEOUT_S)
        if done.returncode:
            raise OSError(f"rsync exit {done.returncode}: {(done.stderr or '').strip()[-200:]}")
    print("router.db snapshot sent")


def audit(home: Path) -> int:
    left = [home / rel for rel in LEFTOVERS if os.path.lexists(home / rel)]
    for path in left:
        print(f"leftover (the owner removes it): {path}")
    if not left:
        print("no leftover HF cache or MLX venv")
    return 1 if left else 0


def positive(text: str) -> int:
    n = int(text)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def destination(text: str) -> str:
    if not DEST.match(text) or ".." in text:
        raise argparse.ArgumentTypeError("must be HOST:PATH, plain characters only")
    return text


def parser() -> argparse.ArgumentParser:
    state = Path.home() / ".cortados"
    ap = argparse.ArgumentParser(description="Air housekeeping (#52)")
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("rotate-log")
    p.add_argument("--log", type=Path, default=state / "provider.out")
    p.add_argument("--max-bytes", type=positive, default=LOG_MAX_BYTES)
    p.add_argument("--keep", type=positive, default=LOG_KEEP)
    p.add_argument("--apply", action="store_true")
    p = sub.add_parser("sync-db")
    p.add_argument("--source", type=Path, default=state / "router.db")
    p.add_argument("--snapshot", type=Path, default=state / ".router-studio-snapshot.db")
    p.add_argument("--dest", type=destination, required=True)
    p.add_argument("--apply", action="store_true")
    p = sub.add_parser("audit")
    p.add_argument("--home", type=Path, default=Path.home())
    return ap


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    try:
        if a.command == "audit":
            return audit(a.home)
        if a.command == "rotate-log":
            rotate_log(a.log, a.max_bytes, a.keep, a.apply)
        else:
            sync_db(a.source, a.snapshot, a.dest, a.apply)
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"{a.command} FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
