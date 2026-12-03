"""The durable store of provider restart survival (#107 slice 1; contract: docs/RESTART-SURVIVAL-107.md, first section).

Owner of one rule set: what of a conversation is on disk, and when a write counts. server.Registry decides when to write
and what a surviving record means; this module only stores records, transactionally, in
`$CORTADOS_HOME/recovery/v1/state.sqlite`. It is opened only with CORTADOS_PROVIDER_RESTART_SURVIVAL=on; off, nothing here
runs: no lock, no read, no write.

- One process owns the store: `provider.lock` is flock'ed exclusively for the process's life. The descriptor is
  close-on-exec, so no backend can hold it after the provider dies.
- A record is metadata only (COLUMNS, and BINDING for its frozen route): digests, ids, paths of logins, counters. Never a
  prompt, reply, tool argument, credential or URL: a field that is not listed is not stored.
- One sqlite transaction per state change, synchronous=FULL (and fullfsync, which is what makes FULL true on macOS). Every
  failure is a RecoveryError with a fixed category; the message never carries sqlite's text.
- A corrupt, unknown-schema, missing or unsafe store is refused and left as it is, never replaced by an empty one.
  A single record that does not match its own digest, or whose lineage row (its rebuild budget) is missing or unusable,
  is kept and reported as `corrupt` (the server refuses its anchors). A lost budget is never taken for zero used: not
  when the store is opened (_load), nor when a record or a budget is written (_lineage).

Files go through the audited primitives of compaction/store.py (anchored directory fds, no symlink on any component, one
hard link, 0600); sqlite itself is given the canonical path those primitives walked.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import threading
import time
from typing import Any, Callable

try:
    import fcntl
except ImportError:                                     # Windows: no flock, so no singleton and no recovery (store_unsupported)
    fcntl = None

from cortados_router.compaction import store as files
from cortados_router.compat import getenv

logger = logging.getLogger("cortados.provider")

FLAG = "CORTADOS_PROVIDER_RESTART_SURVIVAL"
DIRS = ("recovery", "v1")
DB, NEW_DB, LOCK = "state.sqlite", "state.sqlite.new", "provider.lock"
SCHEMA_VERSION = 1
# The lock file says whether a database was ever created here: with it, a database that is gone is `store_missing`
# (someone removed it), not a first start.
INITIALISED = b"initialised\n"

COMMITTED, RUNNING_UNKNOWN, FAILED_UNKNOWN = "COMMITTED", "RUNNING_UNKNOWN", "FAILED_UNKNOWN"
STATES = (COMMITTED, RUNNING_UNKNOWN, FAILED_UNKNOWN)

# name -> sqlite type, in table order. `digest` (row_digest) is over every other column.
COLUMNS: dict[str, str] = {
    "id": "TEXT PRIMARY KEY NOT NULL", "schema": "INTEGER NOT NULL", "wire": "TEXT NOT NULL", "client": "TEXT",
    "scope": "TEXT NOT NULL", "anchor": "TEXT NOT NULL", "length": "INTEGER NOT NULL", "prev_anchor": "TEXT",
    "prev_input": "TEXT", "binding": "TEXT NOT NULL", "codex_login": "TEXT", "min_left_pct": "REAL",
    "lineage": "TEXT NOT NULL", "run_id": "TEXT", "run_since": "REAL", "route_logged": "INTEGER NOT NULL",
    "was_local": "INTEGER NOT NULL", "state": "TEXT NOT NULL", "created_at": "REAL NOT NULL",
    "updated_at": "REAL NOT NULL", "closed_at": "REAL", "digest": "TEXT NOT NULL"}
_TYPES = {"TEXT": (str,), "INTEGER": (int,), "REAL": (float, int)}
_TABLES = {
    "conversation": "CREATE TABLE conversation (" + ", ".join(f"{k} {v}" for k, v in COLUMNS.items()) + ")",
    "lineage": "CREATE TABLE lineage (id TEXT PRIMARY KEY NOT NULL, used INTEGER NOT NULL CHECK (used >= 0), "
               "pending INTEGER NOT NULL CHECK (pending >= 0))"}
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")

# The frozen route: key -> the types it may hold. Anything else of a route (S1's answers, the decision, hard rules, a
# sensitive mark) is not stored. `chosen` is the executing candidate, as the quota floor and the lane label read it;
# `exclude_relaxed` the review exclusion the route was chosen under.
_STR, _NUM, _FLAG = (str,), (int, float), (bool,)
BINDING: dict[str, tuple] = {
    "provider": _STR, "model": _STR, "account": _STR, "config_dir": _STR, "codex_home": _STR, "context_length": _NUM,
    "route_id": _STR, "band": _STR, "degraded": _FLAG, "pinned": _FLAG, "min_left_pct": _NUM,
    "asked_band_window": _STR, "asked_pick_text": _STR}
BINDING_NESTED: dict[str, dict[str, tuple]] = {
    "chosen": {"lane": _STR, "provider": _STR, "model": _STR, "account": _STR, "config_dir": _STR, "pool": _STR,
               "family": _STR},
    "exclude_relaxed": {"model": _STR, "reason": _STR}}


class RecoveryError(Exception):
    """The store could not do what was asked; `code` is the fixed category (the only thing ever logged)."""

    def __init__(self, code: str):
        super().__init__(f"recovery store: {code}")
        self.code = code


def enabled() -> bool:
    """The flag. Anything but on / off (or unset / empty) is an error: a typo must not silently mean off."""
    v = (getenv(FLAG) or "off").strip().lower()
    if v not in ("on", "off"):
        raise ValueError(f"{FLAG} must be on or off")
    return v == "on"


def row_digest(row: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps([row.get(k) for k in COLUMNS if k != "digest"]).encode()).hexdigest()


def _fits(v: Any, types: tuple) -> bool:
    return isinstance(v, types) and (bool in types or not isinstance(v, bool))


def binding_of(route: dict[str, Any] | None, fixed_model: str | None) -> str:
    """The stored form of a conversation's route: the allowlisted fields only. Without a route (a fixed-model endpoint)
    the model alone, which must still be the endpoint's when it is used again (route_of)."""
    if route is None:
        return json.dumps({"fixed_model": fixed_model}, sort_keys=True)
    out: dict[str, Any] = {k: route[k] for k, t in BINDING.items() if route.get(k) is not None and _fits(route[k], t)}
    for name, src in (("chosen", (route.get("route") or {}).get("chosen")), ("exclude_relaxed", route.get("exclude_relaxed"))):
        if isinstance(src, dict):
            kept = {k: src[k] for k, t in BINDING_NESTED[name].items() if src.get(k) is not None and _fits(src[k], t)}
            if kept:
                out[name] = kept
    if not out.get("provider") or not out.get("model"):
        raise RecoveryError("binding_incomplete")       # a route that could not be rebuilt is never recorded as if it could
    return json.dumps(out, sort_keys=True)


def route_of(binding: str, fixed_model: str | None) -> dict[str, Any] | None:
    """The route a stored binding rebuilds on (None: the endpoint's own fixed model). RecoveryError when it is malformed
    or names a fixed model this endpoint does not run."""
    try:
        b = json.loads(binding)
    except ValueError:
        raise RecoveryError("record_corrupt") from None
    if not isinstance(b, dict):
        raise RecoveryError("record_corrupt")
    if set(b) == {"fixed_model"}:
        if b["fixed_model"] != fixed_model:
            raise RecoveryError("binding_unavailable")
        return None
    nested = {k: b.pop(k) for k in list(b) if k in BINDING_NESTED}
    ok = all(k in BINDING and _fits(v, BINDING[k]) for k, v in b.items()) and b.get("provider") and b.get("model")
    for name, d in nested.items():
        ok = ok and isinstance(d, dict) and all(k in BINDING_NESTED[name] and _fits(v, BINDING_NESTED[name][k])
                                                for k, v in d.items())
    if not ok:
        raise RecoveryError("record_corrupt")
    if "chosen" in nested:
        b["route"] = {"chosen": nested["chosen"]}
    if "exclude_relaxed" in nested:
        b["exclude_relaxed"] = nested["exclude_relaxed"]
    for k in ("account", "config_dir"):                 # read as "named by the route": absent means the default login
        b.setdefault(k, None)
    return b


def _check_row(row: dict[str, Any]) -> str | None:
    """None, `keys` (the columns it is matched by are unusable: the whole store is corrupt) or `record`."""
    for k in ("anchor", "scope"):
        if not isinstance(row[k], str) or not _DIGEST_RE.fullmatch(row[k]):
            return "keys"
    for k in ("prev_anchor", "prev_input"):
        if row[k] is not None and (not isinstance(row[k], str) or not _DIGEST_RE.fullmatch(row[k])):
            return "keys"
    for k, decl in COLUMNS.items():
        v, words = row[k], decl.split(" ", 1)
        if v is None:
            if "NOT NULL" in decl:
                return "record"
        elif not isinstance(v, _TYPES[words[0]]):
            return "record"
    if row["schema"] != SCHEMA_VERSION or row["state"] not in STATES or row["digest"] != row_digest(row):
        return "record"
    return None


def _lineage_ok(r: Any) -> bool:
    return all(isinstance(r[k], int) and r[k] >= 0 for k in ("used", "pending"))


def _expiry_base(row: dict[str, Any], run_max_s: float, ttl_s: float) -> float:
    """The instant the recovery TTL is counted from: the idle close, else the last write. For a run's conversation
    never so late that it outlives the run's own maximum time."""
    base = row["closed_at"] if row["closed_at"] is not None else row["updated_at"]
    if row["run_id"] and row["run_since"] is not None:
        base = min(base, row["run_since"] + run_max_s - ttl_s)
    return base


class Store:
    """The open store. Every method is one transaction or raises RecoveryError having changed nothing that counts.
    Thread-safe; a leaf lock (no other lock is taken under it)."""

    def __init__(self):
        self._lock = threading.RLock()
        self._db: sqlite3.Connection | None = None
        self._dir_fd = self._lock_fd = None
        self._frozen = False
        # Changes that must not be forgotten though their own write failed (id -> function of the cursor): an ended
        # conversation, an intent write whose outcome is unknown. Applied first in the next transaction.
        self._owed: dict[str, Callable[[sqlite3.Connection], None]] = {}
        # What the previous process left, after expiry and charging, oldest first: (row, corrupt, expiry base).
        self.survivors: list[tuple[dict[str, Any], bool, float]] = []
        self.budgets: dict[str, int] = {}               # lineage id -> rebuilds used, for the survivors

    # ------------------------------------------------------------------ open
    @classmethod
    def open(cls, *, ttl_s: float, max_records: int, run_max_s: float) -> "Store":
        """Lock, verify and load the store (created on the first start), or RecoveryError with everything released."""
        s = cls()
        s.ttl_s, s.max_records, s.run_max_s = ttl_s, max_records, run_max_s
        try:
            s._open()
        except RecoveryError as exc:
            logger.error("recovery store refused: %s", exc.code)
            s.close()
            raise
        except OSError as exc:
            logger.error("recovery store refused: store_unsafe (%s)", type(exc).__name__)
            s.close()
            raise RecoveryError("store_unsafe") from None
        except sqlite3.DatabaseError as exc:
            logger.error("recovery store refused: store_corrupt (%s)", type(exc).__name__)
            s.close()
            raise RecoveryError("store_corrupt") from None
        except BaseException:
            s.close()
            raise
        return s

    def _open(self) -> None:
        if fcntl is None:
            raise RecoveryError("store_unsupported")
        self._check_dirs()
        self._dir_fd = files.open_store_dir(*DIRS, create=True)
        self._check_file(LOCK)
        self._lock_fd = files.open_store_file(LOCK, self._dir_fd, os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RecoveryError("store_locked") from None
        here = os.fstat(self._lock_fd)
        named = os.stat(LOCK, dir_fd=self._dir_fd, follow_symlinks=False)
        if (here.st_ino, here.st_dev) != (named.st_ino, named.st_dev):
            raise RecoveryError("store_unsafe")         # replaced under us: another process could hold the new one
        marked = os.pread(self._lock_fd, len(INITIALISED), 0) == INITIALISED
        for extra in ("-journal", "-wal", "-shm"):
            self._check_file(DB + extra)
        if not self._check_file(DB):
            if marked:
                raise RecoveryError("store_missing")
            self._create()
        st = os.stat(DB, dir_fd=self._dir_fd, follow_symlinks=False)
        if st.st_size == 0:
            raise RecoveryError("store_corrupt")        # sqlite would take an empty file for a new database
        self._db = self._connect(DB)
        self._verify()
        if not marked:
            os.pwrite(self._lock_fd, INITIALISED, 0)
            os.fsync(self._lock_fd)
        self._load()

    @staticmethod
    def _check_dirs() -> None:
        """The home may not be another user's nor writable by others (its `recovery` could be swapped), and an existing
        store directory must already be private: open_store_dir would quietly tighten a loose one, and what was in it
        meanwhile is not to be trusted."""
        fd = files.open_store_dir(create=True)
        try:
            st = os.fstat(fd)
            if st.st_uid != os.getuid() or st.st_mode & 0o022:
                raise RecoveryError("store_unsafe")
            rel = ""
            for part in DIRS:
                rel = os.path.join(rel, part)
                try:
                    st = os.stat(rel, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    return
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
                    raise RecoveryError("store_unsafe")
        finally:
            os.close(fd)

    def _check_file(self, name: str) -> bool:
        """Whether `name` exists in the store; RecoveryError when it is not a private file of ours with one name.
        By stat, before sqlite opens it: closing a descriptor on an open database would drop sqlite's own locks."""
        try:
            st = os.stat(name, dir_fd=self._dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1
                or stat.S_IMODE(st.st_mode) != 0o600):
            raise RecoveryError("store_unsafe")
        return True

    def _path(self, name: str) -> str:
        return os.sep + os.path.join(*files._home_components(), *DIRS, name)

    def _connect(self, name: str) -> sqlite3.Connection:
        path = self._path(name)
        ours = os.stat(name, dir_fd=self._dir_fd, follow_symlinks=False)
        db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        try:
            st = os.stat(path, follow_symlinks=False)
            if (st.st_ino, st.st_dev) != (ours.st_ino, ours.st_dev):
                raise RecoveryError("store_unsafe")
            db.row_factory = sqlite3.Row
            db.text_factory = lambda b: b.decode("utf-8", "replace")     # bad text is a corrupt record, not an exception
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA fullfsync=ON")
        except BaseException:
            db.close()
            raise
        return db

    def _create(self) -> None:
        """A complete, synced database appears under its name at once, or not at all."""
        with contextlib.suppress(FileNotFoundError):    # a start that died before the rename: never a store anyone used
            self._check_file(NEW_DB)
            os.unlink(NEW_DB, dir_fd=self._dir_fd)
        os.close(files.open_store_file(NEW_DB, self._dir_fd, os.O_RDWR | os.O_CREAT | os.O_EXCL))
        db = self._connect(NEW_DB)
        try:
            db.execute("BEGIN IMMEDIATE")
            for ddl in _TABLES.values():
                db.execute(ddl)
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            db.execute("COMMIT")
        finally:
            db.close()
        os.rename(NEW_DB, DB, src_dir_fd=self._dir_fd, dst_dir_fd=self._dir_fd)
        os.fsync(self._dir_fd)

    def _verify(self) -> None:
        if [r[0] for r in self._db.execute("PRAGMA integrity_check")] != ["ok"]:
            raise RecoveryError("store_corrupt")
        if self._db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise RecoveryError("store_schema")
        found = {r[0]: r[1] for r in self._db.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL")}
        if found != _TABLES:
            raise RecoveryError("store_schema")

    def _load(self) -> None:
        """Charge what a crash left pending, expire, bound, and read what remains."""
        rows, now = [], time.time()
        budgets = {r["id"]: r["used"] for r in self._db.execute("SELECT * FROM lineage") if _lineage_ok(r)}
        for r in self._db.execute("SELECT * FROM conversation"):
            row = dict(r)
            bad = _check_row(row)
            if bad == "keys":
                raise RecoveryError("store_corrupt")
            if bad:
                logger.error("recovery store: a record is corrupt; its conversation is refused")
            # A corrupt record has no expiry that can be trusted: it counts as new, so only the count bounds it.
            lost = not bad and row["lineage"] not in budgets
            if lost:
                logger.error("recovery store: a record's lineage is missing or corrupt; its conversation is refused")
            rows.append((row, bool(bad) or lost, now if bad else _expiry_base(row, self.run_max_s, self.ttl_s)))
        rows.sort(key=lambda x: x[2])
        keep = [x for x in rows if now - x[2] <= self.ttl_s][-self.max_records:]
        kept = {x[0]["id"] for x in keep}

        def change(db):
            # Only a usable one: sqlite arithmetic on a corrupt value would turn it into a small, believable number.
            db.execute("UPDATE lineage SET used = used + pending, pending = 0 WHERE pending > 0 "
                       "AND typeof(used) = 'integer' AND typeof(pending) = 'integer'")
            db.executemany("DELETE FROM conversation WHERE id = ?", [(x[0]["id"],) for x in rows if x[0]["id"] not in kept])
            db.execute("DELETE FROM lineage WHERE id NOT IN (SELECT lineage FROM conversation)")
        self._txn(change)
        self.survivors = keep
        self.budgets = {r["id"]: r["used"] for r in self._db.execute("SELECT * FROM lineage") if _lineage_ok(r)}

    # ------------------------------------------------------------------ transactions
    def _txn(self, change: Callable[[sqlite3.Connection], None]) -> None:
        with self._lock:
            if self._frozen or self._db is None:
                raise RecoveryError("store_closed")
            try:
                self._db.execute("BEGIN IMMEDIATE")
                for owed in list(self._owed.values()):
                    owed(self._db)
                change(self._db)
                self._db.execute("COMMIT")
            except (sqlite3.Error, RecoveryError) as exc:
                if self._db.in_transaction:
                    with contextlib.suppress(sqlite3.Error):     # the failure being reported is the first one
                        self._db.execute("ROLLBACK")
                if isinstance(exc, RecoveryError):
                    raise
                logger.error("recovery store write failed: %s", type(exc).__name__)
                raise RecoveryError("write_failed") from None
            self._owed.clear()

    def owe(self, rid: str, change: Callable[[sqlite3.Connection], None]) -> None:
        with self._lock:
            self._owed[rid] = change

    @staticmethod
    def _put(db, rec: dict[str, Any]) -> None:
        row = {**rec, "schema": SCHEMA_VERSION}
        row["digest"] = row_digest(row)
        db.execute(f"INSERT OR REPLACE INTO conversation ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})",
                   [row[k] for k in COLUMNS])

    @staticmethod
    def _lineage(db, lineage: str) -> bool:
        """Whether the lineage has its row. RecoveryError record_corrupt when the row is unusable, or missing though a
        conversation refers to it: its accounting is lost, and nothing may be written in its place."""
        row = db.execute("SELECT * FROM lineage WHERE id = ?", (lineage,)).fetchone()
        if row is not None:
            if not _lineage_ok(row):
                raise RecoveryError("record_corrupt")
            return True
        if db.execute("SELECT 1 FROM conversation WHERE lineage = ? LIMIT 1", (lineage,)).fetchone():
            raise RecoveryError("record_corrupt")
        return False

    @classmethod
    def _budget(cls, db, lineage: str, used: int, pending: int) -> None:
        cls._lineage(db, lineage)
        db.execute("INSERT OR REPLACE INTO lineage (id, used, pending) VALUES (?, ?, ?)", (lineage, used, pending))

    @classmethod
    def _put_with_lineage(cls, db, rec: dict[str, Any], used: int, pending: int) -> None:
        if not cls._lineage(db, rec["lineage"]):
            cls._budget(db, rec["lineage"], used, pending)
        cls._put(db, rec)

    def put(self, rec: dict[str, Any], *, used: int = 0, pending: int = 0) -> None:
        """One conversation's whole record. Its lineage row is made with it (`used`, `pending`) if it has none yet."""
        self._txn(lambda db: self._put_with_lineage(db, rec, used, pending))

    def put_later(self, rec: dict[str, Any], *, used: int = 0, pending: int = 0) -> None:
        """Owe the record (the outcome of its last write is unknown, and this is what is true), and try to pay at once."""
        self._owe_unless_corrupt(rec["id"], lambda db: self._put_with_lineage(db, rec, used, pending))
        self.settle()

    def _owe_unless_corrupt(self, rid: str, change: Callable[[sqlite3.Connection], None]) -> None:
        """Owe a change that is given up when its lineage turns out corrupt: it cannot become true later, and one that
        raised would fail every other transaction. The damaged row stays as it is (it is refused)."""
        def guarded(db):
            try:
                change(db)
            except RecoveryError as exc:                # raised before anything was written (_lineage)
                logger.error("recovery store: an owed change was given up: %s", exc.code)
        self.owe(rid, guarded)

    def settle(self) -> None:
        """Write what is owed, if it can be written now; what cannot stays owed."""
        with self._lock:
            if self._owed and not self._frozen:
                with contextlib.suppress(RecoveryError):     # logged by _txn; still owed
                    self._txn(lambda db: None)

    def budget(self, lineage: str, used: int, pending: int) -> None:
        self._txn(lambda db: self._budget(db, lineage, used, pending))

    def budget_later(self, lineage: str, used: int, pending: int) -> None:
        self._owe_unless_corrupt("lineage:" + lineage, lambda db: self._budget(db, lineage, used, pending))

    def publish(self, rec: dict[str, Any], used: int, pending: int, replaces: str | None) -> None:
        """A rebuilt conversation: its record, its lineage's rebuild turned from pending to used and the record it
        replaces gone, in one transaction."""
        def change(db):
            if replaces is not None:
                db.execute("DELETE FROM conversation WHERE id = ?", (replaces,))
            self._budget(db, rec["lineage"], used, pending)
            self._put(db, rec)
        self._txn(change)

    def _change_ended(self, rid: str, failed: bool) -> Callable[[sqlite3.Connection], None]:
        def change(db):
            row = db.execute("SELECT * FROM conversation WHERE id = ?", (rid,)).fetchone()
            if row is None:
                return
            if failed or row["state"] != COMMITTED:     # a turn was dispatched: its outcome stays refused
                self._put(db, {**dict(row), "state": FAILED_UNKNOWN, "updated_at": time.time()})
            else:
                db.execute("DELETE FROM conversation WHERE id = ?", (rid,))
        return change

    def end(self, rid: str, *, failed: bool = False) -> None:
        """The conversation ended in this process: FAILED_UNKNOWN when a turn of it was dispatched and not committed
        (`failed`, or the record says so), else its record goes. The conversation ends whatever the disk says, so a
        failed write is owed instead of raised; a RUNNING_UNKNOWN record left by it is refused all the same."""
        change = self._change_ended(rid, failed)
        try:
            self._txn(change)
        except RecoveryError as exc:
            if exc.code != "store_closed":              # closed or frozen: the process is stopping, the record stands
                logger.error("recovery store: an ended conversation was not recorded (%s); owed", exc.code)
                self.owe(rid, change)

    def prune(self, live: set, now: float | None = None) -> None:
        """Delete the records of conversations not in `live` that are past the recovery TTL, and the oldest beyond
        max_records; then lineages nothing refers to."""
        now = time.time() if now is None else now

        def change(db):
            rest = []
            for r in db.execute("SELECT * FROM conversation").fetchall():
                row = dict(r)
                if row["id"] not in live:
                    rest.append((now if _check_row(row) else _expiry_base(row, self.run_max_s, self.ttl_s), row["id"]))
            rest.sort()
            stale = {rid for base, rid in rest if now - base > self.ttl_s}
            left = [rid for _, rid in rest if rid not in stale]
            stale |= set(left[:max(0, len(left) - self.max_records)])
            db.executemany("DELETE FROM conversation WHERE id = ?", [(rid,) for rid in stale])
            # A lineage a live conversation holds but has no record yet (its first turn) is one write from its row: its
            # budget is written whole from memory (budget, publish), so dropping the idle row loses nothing.
            db.execute("DELETE FROM lineage WHERE pending = 0 AND id NOT IN (SELECT lineage FROM conversation)")
        self._txn(change)

    # ------------------------------------------------------------------ stop
    def freeze(self) -> None:
        """No write from here on (RecoveryError store_closed): what is recorded is what the next start finds."""
        with self._lock:
            self.settle()
            self._frozen = True

    def close(self) -> None:
        """Close the database, then release the lock, last."""
        with self._lock:
            self._frozen = True
            if self._db is not None:
                self._db.close()
                self._db = None
            for name in ("_lock_fd", "_dir_fd"):
                fd = getattr(self, name)
                if fd is not None:
                    setattr(self, name, None)
                    os.close(fd)
