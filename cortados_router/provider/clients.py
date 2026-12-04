"""Scoped per-client tokens for the provider: a client holds a token that opens only the endpoints its scopes name.

The owner token (CORTADOS_PROVIDER_TOKEN) is untouched by this module: it is checked first, exactly as before, and keeps
every endpoint. A client token is a second, narrower credential for a reader that must not route or spend (the Claw3D
office adapter today; the bot gateway later, see shared-connections step 9). A leak of a client's host then exposes what
its scopes allow and nothing more.

Clients live in a JSON file (CORTADOS_PROVIDER_CLIENTS, default ~/.config/cortados/clients.json):
    {"version": 1, "clients": [{"name": "claw3d", "token_sha256": "<64 hex>", "scopes": ["office:read"]}]}
A `live:heartbeat` client is bound to ONE host: it may post heartbeats for that host only (403 for any other), so a leaked
heartbeat token can neither speak for another machine nor push real hosts off the board. The host is the entry's
`"host"` field ([a-z][a-z0-9-]{0,31}, the exec-host slug), else the client's own name when that is a valid host name
(a client named "studio" posts for "studio"); a heartbeat client with neither is refused like any bad entry. A `run:ended`
client is bound the same way (owner 2026-12-03): it ends only runs that ran on its host (docs/RUN-ENDED.md). `host` on a
client with neither scope is refused too (it would mean nothing). The owner token is never bound.
Only the SHA-256 of each token is stored, so the file is not a secret by itself; the token lives in the client's own
0600 token file. The file is re-read when its size or mtime changes, so adding or revoking a client needs no restart.
A file that does not parse, or names an unknown scope, loads NO clients (fail closed) and says why in the log: a typo
must never widen access, and a half-loaded file would be a silent partial fallback.

Per-task container credentials (#195, docs/CONTAINER-CREDENTIALS.md) are the second kind of scoped token: TaskCredentials
keeps them in their own machine-written file ($CORTADOS_HOME/task-credentials.json, hashes only), minted by the provider
for a container runner (owner token only), bound to one task, its run id and this provider's listener, expiring, and
revoked when the task ends. Their one scope, task:model, is in TASK_SCOPES, never SCOPES, so clients.json cannot grant it.

CLI (never prints a token):
    python3 -B -m cortados_router.provider.clients add <name> --scope office:read --token-file <path>
    python3 -B -m cortados_router.provider.clients add studio-s1 --scope live:heartbeat --host studio --token-file <path>
    python3 -B -m cortados_router.provider.clients remove <name>
    python3 -B -m cortados_router.provider.clients list
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cortados_router.compat import getenv

logger = logging.getLogger(__name__)

DEFAULT_CLIENTS_FILE = "~/.config/cortados/clients.json"
CLIENTS_ENV = "CORTADOS_PROVIDER_CLIENTS"
OFFICE_PATH = "/v1/cortados/office"
OFFICE_TREE_PATH = "/v1/cortados/office/tree"         # provider/live.py OFFICE_TREE_PATH (a test keeps the two equal)
OFFICE_SERVERS_PATH = "/v1/cortados/office/servers"   # provider/live.py OFFICE_SERVERS_PATH (a test keeps the two equal)
LIVE_PATH = "/v1/cortados/live"                       # provider/live.py LIVE_PATH (a test keeps the two equal)
LIVE_HEARTBEAT_PATH = "/v1/cortados/live/heartbeat"   # provider/live.py HEARTBEAT_PATH
LIVE_SESSION_PATH = "/v1/cortados/live/session"       # provider/live.py SESSION_PATH
RUN_ENDED_PATH = "/v1/cortados/runs/ended"            # provider/server.py RUN_ENDED_PATH (docs/RUN-ENDED.md)
# Scope -> the (method, path) pairs it opens. Exact paths only (no prefixes): a prefix would open whatever is added
# under it later. A new reader gets a new scope here, reviewed, never a wildcard.
SCOPES: dict[str, frozenset[tuple[str, str]]] = {
    # the Office view and its rooms (the orchestrator tree as Office metadata, live.office_tree; #77 E3): the Claw3D
    # bridge's one token never gains live:read's subscriptions, hosts and routing rows; and its server room (office
    # round 2, owner 2026-11-27: per host up/down, S1's health and latency, numbers only, live.office_servers)
    "office:read": frozenset({("GET", OFFICE_PATH), ("GET", OFFICE_TREE_PATH), ("GET", OFFICE_SERVERS_PATH)}),
    # the live snapshot (dashboard, pulse pane): read-only metadata, like the office view
    "live:read": frozenset({("GET", LIVE_PATH), ("GET", LIVE_SESSION_PATH)}),
    # one session's own tree only (the pulse pane): the endpoint always needs ?session=<tag> and lists no other session,
    # so this token can read a subtree only for a tag it already knows (docs/PULSE-PER-SESSION.md)
    "live:session": frozenset({("GET", LIVE_SESSION_PATH)}),
    # write-only: a host posting its job states (the Studio's S1 jobs) without holding the owner token, which routes
    "live:heartbeat": frozenset({("POST", LIVE_HEARTBEAT_PATH)}),
    # write-only: a host saying one of its child runs ended, so that run's backends are closed (docs/RUN-ENDED.md).
    # It opens nothing else; usually a second scope of the host's live:heartbeat client.
    "run:ended": frozenset({("POST", RUN_ENDED_PATH)}),
}
# A client name lands in log lines: short and plain, so it can never carry a token or a path.
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_HOST_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")        # live._HOST_RE / exec_hosts.HOST_NAME_RE
HEARTBEAT_SCOPE = "live:heartbeat"
HOST_SCOPES = (HEARTBEAT_SCOPE, "run:ended")          # a client with one of these speaks for ONE host
# Few clients exist (one today, two planned); a file listing more is not a reviewed list.
MAX_CLIENTS = 32
# 32 entries need under 8 KiB in the CLI's format; 64 KiB leaves ample formatting headroom while bounding auth reads.
MAX_CLIENTS_BYTES = 64 * 1024
# Same floor as the owner-token tooling (child_tasks.MIN_TOKEN_LEN is 8); minted tokens are 32 bytes of randomness.
MIN_TOKEN_LEN = 16


class ClientsError(ValueError):
    """The clients file is unusable; the message names the problem, never a token or hash."""


# ---- per-task container credentials (#195, docs/CONTAINER-CREDENTIALS.md) ----
# A container task's one credential: minted by the provider for the runner (owner token only), stored as a hash in
# TaskCredentials' own file (never clients.json, which cannot name these scopes: parse refuses an unknown scope), bound to
# its task, run and this provider's listener, expiring, revoked when the task ends.
TASK_CREDENTIALS_PATH = "/v1/cortados/task-credentials"
TASK_CREDENTIALS_REVOKE_PATH = "/v1/cortados/task-credentials/revoke"
BOUNDARY_CHECK_PATH = "/v1/cortados/boundary/check"   # provider/server.py BOUNDARY_CHECK_PATH
TASK_SCOPE = "task:model"
TASK_SCOPES: dict[str, frozenset[tuple[str, str]]] = {
    # what a Claude Code task needs from the provider: its model calls, the token estimate and its boundary hook
    TASK_SCOPE: frozenset({("POST", "/v1/messages"), ("POST", "/v1/messages/count_tokens"),
                           ("POST", BOUNDARY_CHECK_PATH)}),
}
TASK_CREDENTIALS_FILE = "task-credentials.json"      # in $CORTADOS_HOME (paths.state_dir())
TASK_TOKEN_PREFIX = "cxt_"
TASK_CREDENTIAL_MIN_TTL_S = 60
TASK_CREDENTIAL_MAX_TTL_S = 6 * 3600 + 600           # the provider's run bound (6 h) plus the runner's slack
MAX_TASK_CREDENTIALS = 256
MAX_TASK_CREDENTIALS_BYTES = 1024 * 1024             # 256 entries with every grant at its longest fit
# What the runner may authorise for one task, bound into its credential at mint time (owner token only) and imposed on
# every model request of the task (server.Handler._bind_task_headers): nothing of it is read from the request. The
# names are session.custom_headers'; no band, pick, workload, strict exclusion or quota floor is among them.
TASK_MODEL_RE = re.compile(r"sub/[A-Za-z0-9._/:\[\]-]{1,124}")      # an owner-named pin (child_tasks.pin_model)
_TAG = re.compile(r"[\x20-\x7e]{1,80}")
TASK_HEADERS: dict[str, re.Pattern] = {
    "x-cortados-local": re.compile(r"sensitive|prefer"),
    "x-cortados-avoid-model": re.compile(r"[A-Za-z0-9._/\[\]:,-]{1,1040}"),       # review_of / exclude_models
    "x-cortados-session": _TAG, "x-cortados-project": _TAG, "x-cortados-device": _TAG,
    "x-cortados-task-title": _TAG, "x-cortados-origin": _TAG,
    "x-cortados-reveal": re.compile("1"), "x-cortados-boundary-hook": re.compile("1"),
}
# Claims about the one client that sends the request: kept only when that request makes them AND they were authorised.
TASK_CLAIM_HEADERS = frozenset({"x-cortados-reveal", "x-cortados-boundary-hook"})
# A task's own model names: S1, or the bare Claude ids of Claude Code's side queries (band hints, routing.choose).
_TASK_ROUTED_MODEL_RE = re.compile(r"cortados|claude-[a-z0-9][a-z0-9.-]{0,100}(\[1m\])?")
# The /v1/messages fields a task's body keeps. Everything else is dropped: the provider's own routing flags (`_...`)
# and the fields that choose a price, place or beta on the API credit lane (speed, service_tier, inference_geo, betas).
TASK_BODY_FIELDS = frozenset({
    "model", "messages", "system", "tools", "tool_choice", "max_tokens", "stream", "thinking", "temperature", "top_p",
    "top_k", "stop_sequences", "metadata", "output_config", "output_format", "context_management", "cache_control"})
_TASK_ID_RE = re.compile(r"t\d{14}-[0-9a-f]{8}")       # child_tasks.TASK_ID_RE
_RUN_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")       # provider/server.py _RUN_ID_RE
_LISTENER_RE = re.compile(r"[A-Za-z0-9_.:\[\]-]{1,80}:\d{1,5}")


@dataclass(frozen=True)
class Client:
    name: str
    scopes: frozenset[str]
    host: str | None = None                         # the one host a HOST_SCOPES client may post for (see above)
    # set only on a per-task credential (TaskCredentials.match): what it is bound to
    task_id: str | None = None
    run_id: str | None = None
    listener: str | None = None
    expires_at: float | None = None
    # what the runner authorised for the task (TASK_MODEL_RE, TASK_HEADERS): an owner-named pin, header items
    model: str | None = None
    headers: tuple[tuple[str, str], ...] = ()

    def allows_model(self, model: Any) -> bool:
        """Whether a task credential's request may name `model`: a routed name, or exactly the pin bound at mint."""
        return isinstance(model, str) and (bool(_TASK_ROUTED_MODEL_RE.fullmatch(model))
                                           or (self.model is not None and model == self.model))

    def allows(self, method: str, path: str) -> bool:
        table = TASK_SCOPES if self.task_id else SCOPES
        return any((method, path) in table.get(s, ()) for s in self.scopes)


def clients_path() -> Path:
    return Path(os.path.expanduser(getenv(CLIENTS_ENV) or DEFAULT_CLIENTS_FILE))


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse(raw: str) -> list[tuple[str, Client]]:
    """(token_sha256, Client) for every entry, or ClientsError for any bad entry (the whole file is refused)."""
    try:
        doc = json.loads(raw)
    except ValueError:
        raise ClientsError("the clients file is not JSON") from None
    if not isinstance(doc, dict) or doc.get("version") != 1 or not isinstance(doc.get("clients"), list):
        raise ClientsError('the clients file must be {"version": 1, "clients": [...]}')
    entries = doc["clients"]
    if len(entries) > MAX_CLIENTS:
        raise ClientsError(f"the clients file lists more than {MAX_CLIENTS} clients")
    out: list[tuple[str, Client]] = []
    names, digests = set(), set()
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            raise ClientsError(f"client #{i} is not an object")
        name, digest, scopes = e.get("name"), e.get("token_sha256"), e.get("scopes")
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise ClientsError(f"client #{i} has no valid name ([a-z0-9][a-z0-9_-]{{0,31}})")
        if not isinstance(digest, str) or not _SHA_RE.fullmatch(digest):
            raise ClientsError(f"client {name}: token_sha256 is not 64 lowercase hex characters")
        if not isinstance(scopes, list) or not scopes or not all(isinstance(s, str) for s in scopes):
            raise ClientsError(f"client {name}: scopes must be a non-empty list of names")
        unknown = sorted(set(scopes) - set(SCOPES))
        if unknown:
            # Refused, not skipped: a scope this provider does not know is a typo or a newer file, and guessing would
            # either drop access silently or grant something unreviewed.
            raise ClientsError(f"client {name}: unknown scope(s) {', '.join(unknown)} (known: {', '.join(sorted(SCOPES))})")
        host = e.get("host")
        bound = next((s for s in HOST_SCOPES if s in scopes), None)
        if bound:
            if host is None and _HOST_RE.fullmatch(name):
                host = name
            if not isinstance(host, str) or not _HOST_RE.fullmatch(host):
                raise ClientsError(f"client {name}: a {bound} client needs a host ([a-z][a-z0-9-]{{0,31}}), "
                                   "in its \"host\" field or as its name")
        elif host is not None:
            raise ClientsError(f"client {name}: \"host\" applies only to a {' or '.join(HOST_SCOPES)} client")
        if name in names or digest in digests:
            raise ClientsError(f"client {name}: duplicate name or token")
        names.add(name)
        digests.add(digest)
        out.append((digest, Client(name=name, scopes=frozenset(scopes), host=host)))
    return out


def _read_clients(p: Path) -> str:
    """Bound both the initial size and the read: a file can grow after stat (fail closed in either case)."""
    if p.stat().st_size > MAX_CLIENTS_BYTES:
        raise ClientsError("the clients file exceeds the 64 KiB limit")
    with p.open("rb") as f:
        raw = f.read(MAX_CLIENTS_BYTES + 1)
    if len(raw) > MAX_CLIENTS_BYTES:
        raise ClientsError("the clients file exceeds the 64 KiB limit")
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        raise ClientsError("the clients file is not UTF-8") from None


class ClientTokens:
    """The loaded clients, re-read when the file changes. `match(token)` -> the Client the token belongs to, or None.
    A missing file means no clients (the ordinary state of a provider without readers); a bad file means no clients
    AND an error log line on every change of the file, never a partial load."""

    def __init__(self, path: Path | None = None, owner_token: str | None = None):
        self._path = path
        self._owner_digest = token_digest(owner_token) if owner_token else None
        self._lock = threading.Lock()
        self._sig: tuple | None = None
        self._entries: list[tuple[str, Client]] = []
        self.error: str | None = None

    @property
    def path(self) -> Path:
        return self._path or clients_path()

    def _refresh_locked(self) -> None:
        p = self.path
        try:
            st = p.stat()
            sig = (str(p), st.st_mtime_ns, st.st_size, st.st_ino)
        except FileNotFoundError:
            sig = (str(p), None)
        except OSError as exc:
            sig = (str(p), "stat", type(exc).__name__)
        if sig == self._sig:
            return
        self._sig = sig
        self._entries, self.error = [], None
        if sig[1] is None:
            return
        try:
            entries = parse(_read_clients(p))
            if self._owner_digest and any(d == self._owner_digest for d, _ in entries):
                # A client entry holding the owner token would make the owner a scoped client on paper; refuse the file.
                raise ClientsError("a client's token is the owner token")
        except (OSError, ClientsError) as exc:
            self.error = str(exc) if isinstance(exc, ClientsError) else f"cannot read the clients file ({type(exc).__name__})"
            logger.error("provider clients: %s; NO scoped client token is accepted until it is fixed", self.error)
            return
        self._entries = entries
        logger.info("provider clients: %d loaded (%s)", len(entries), ", ".join(c.name for _, c in entries) or "none")
        bindings = [f"{c.name} -> {c.host}" for _, c in entries if c.host]
        if bindings:
            # Which host each bound client may post for (names only, never a token or digest): a heartbeat refused
            # with 403, or a host card that never fills, is read against this line.
            logger.info("provider clients: heartbeat bindings: %s", ", ".join(bindings))

    def match(self, token: str) -> Client | None:
        if not token or len(token) < MIN_TOKEN_LEN:
            return None
        digest = token_digest(token)
        with self._lock:
            self._refresh_locked()
            entries = list(self._entries)
        found = None
        for d, c in entries:                        # every entry compared, constant time per entry
            if hmac.compare_digest(d, digest):
                found = c
        return found


class TaskCredentialError(ValueError):
    """A mint/revoke input or the store is unusable; the message never holds a token or hash."""


class TaskCredentialFull(TaskCredentialError):
    """MAX_TASK_CREDENTIALS live credentials exist already."""


class TaskCredentialStoreError(TaskCredentialError):
    """The store file is unusable (not the request): nothing is accepted, minted or revoked until it is fixed."""


def _grants_ok(model: Any, headers: Any) -> bool:
    """Whether (model, headers) is a grant the runner may bind: absent, or inside TASK_MODEL_RE / TASK_HEADERS."""
    return ((model is None or isinstance(model, str) and bool(TASK_MODEL_RE.fullmatch(model)))
            and isinstance(headers, dict)
            and all(k in TASK_HEADERS and isinstance(v, str) and TASK_HEADERS[k].fullmatch(v)
                    for k, v in headers.items()))


def _parse_task_store(raw: bytes, owner_digest: str | None) -> list[dict]:
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise TaskCredentialStoreError("the task credentials file is not JSON") from None
    if not isinstance(doc, dict) or doc.get("version") != 1 or not isinstance(doc.get("credentials"), list):
        raise TaskCredentialStoreError('the task credentials file must be {"version": 1, "credentials": [...]}')
    out, seen = [], set()
    for e in doc["credentials"]:
        if not (isinstance(e, dict) and isinstance(e.get("task_id"), str) and _TASK_ID_RE.fullmatch(e["task_id"])
                and isinstance(e.get("run_id"), str) and _RUN_ID_RE.fullmatch(e["run_id"])
                and isinstance(e.get("listener"), str) and _LISTENER_RE.fullmatch(e["listener"])
                and isinstance(e.get("token_sha256"), str) and _SHA_RE.fullmatch(e["token_sha256"])
                and e.get("scopes") == [TASK_SCOPE]
                and _grants_ok(e.get("model"), e.get("headers", {}))
                and all(isinstance(e.get(k), (int, float)) and not isinstance(e.get(k), bool)
                        for k in ("created_at", "expires_at"))):
            raise TaskCredentialStoreError("a task credential entry is malformed")
        if e["task_id"] in seen or e["token_sha256"] in seen:
            raise TaskCredentialStoreError("a task or token appears twice")
        if owner_digest and hmac.compare_digest(e["token_sha256"], owner_digest):
            raise TaskCredentialStoreError("a task credential is the owner token")
        seen.update((e["task_id"], e["token_sha256"]))
        out.append(e)
    if len(out) > MAX_TASK_CREDENTIALS:
        raise TaskCredentialStoreError(f"the task credentials file lists more than {MAX_TASK_CREDENTIALS} entries")
    return out


class TaskCredentials:
    """The provider's per-task credentials ($CORTADOS_HOME/task-credentials.json, 0600). Only hashes are stored; the
    file survives a provider restart (a running task keeps working) and every write prunes expired entries. A file that
    does not parse accepts NO task credential and refuses mint/revoke (fail closed, logged), never a partial load.
    Writes hold a flock on a sibling lock file (another provider process may share the home) and replace atomically."""

    def __init__(self, path: Path | str | None = None, owner_token: str | None = None):
        self._path = Path(path) if path is not None else None
        self._owner_digest = token_digest(owner_token) if owner_token else None
        self._lock = threading.Lock()
        self._sig: tuple | None = None
        self._entries: list[dict] = []
        self.error: str | None = None

    @property
    def path(self) -> Path:
        if self._path is not None:
            return self._path
        from cortados_router import paths
        return paths.state_dir() / TASK_CREDENTIALS_FILE

    def _read(self) -> list[dict]:
        p = self.path
        try:
            fd = os.open(str(p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return []
        with os.fdopen(fd, "rb") as f:
            raw = f.read(MAX_TASK_CREDENTIALS_BYTES + 1)
        if len(raw) > MAX_TASK_CREDENTIALS_BYTES:
            raise TaskCredentialStoreError("the task credentials file is too large")
        return _parse_task_store(raw, self._owner_digest)

    def _refresh_locked(self) -> None:
        p = self.path
        try:
            st = p.stat()
            sig = (str(p), st.st_mtime_ns, st.st_size, st.st_ino)
        except FileNotFoundError:
            sig = (str(p), None)
        except OSError as exc:
            sig = (str(p), "stat", type(exc).__name__)
        if sig == self._sig:
            return
        self._sig, self._entries, self.error = sig, [], None
        try:
            self._entries = self._read()
        except (OSError, TaskCredentialError) as exc:
            self.error = str(exc) if isinstance(exc, TaskCredentialError) else f"unreadable ({type(exc).__name__})"
            logger.error("task credentials: %s; NO task credential is accepted until it is fixed", self.error)

    def match(self, token: str, listener: str, now: float | None = None) -> Client | None:
        """The bound Client of a live credential minted on `listener`, or None (forged, expired, revoked, another
        listener, a bad store). Only TASK_TOKEN_PREFIX tokens are looked up."""
        if not isinstance(token, str) or not token.startswith(TASK_TOKEN_PREFIX) or len(token) < MIN_TOKEN_LEN:
            return None
        digest = token_digest(token)
        with self._lock:
            self._refresh_locked()
            entries = list(self._entries)
        now = time.time() if now is None else now
        found = None
        for e in entries:                               # every entry compared, constant time per entry
            if hmac.compare_digest(e["token_sha256"], digest):
                found = e
        if found is None or now >= found["expires_at"] or found["listener"] != listener:
            return None
        return Client(name="task-" + found["task_id"], scopes=frozenset(found["scopes"]), task_id=found["task_id"],
                      run_id=found["run_id"], listener=found["listener"], expires_at=found["expires_at"],
                      model=found.get("model"), headers=tuple(found.get("headers", {}).items()))

    def run_ids(self) -> set[str]:
        with self._lock:
            self._refresh_locked()
            return {e["run_id"] for e in self._entries}

    def _update(self, change) -> Any:
        """Read, change and replace the file under both locks. `change(live entries) -> (new entries, answer)`."""
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            fd = os.open(str(p.with_name(p.name + ".lock")), os.O_RDWR | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                now = time.time()
                entries = [e for e in self._read() if e["expires_at"] > now]
                entries, answer = change(entries, now)
                text = json.dumps({"version": 1, "credentials": entries}, indent=1) + "\n"
                tmp = p.with_name(p.name + f".tmp{os.getpid()}.{threading.get_ident()}")
                wfd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    with os.fdopen(wfd, "w", encoding="utf-8") as f:
                        f.write(text)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, p)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                self._sig = None                        # the next match re-reads what was just written
                return answer

    def mint(self, task_id: str, run_id: str, listener: str, ttl_s: int, model: str | None = None,
             headers: dict[str, str] | None = None) -> tuple[str, float]:
        """A new credential for `task_id` (replacing any it had): (token, expires_at). The token is returned once and
        never stored. `model` / `headers`: what the runner authorises for the task (TASK_MODEL_RE, TASK_HEADERS)."""
        headers = {} if headers is None else headers
        if not _grants_ok(model, headers):
            raise TaskCredentialError("model or headers is not something a task may be granted")
        if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
            raise TaskCredentialError("task_id is not a task id")
        if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
            raise TaskCredentialError("run_id is not a run id")
        if not isinstance(listener, str) or not _LISTENER_RE.fullmatch(listener):
            raise TaskCredentialError("listener is not host:port")
        if (not isinstance(ttl_s, int) or isinstance(ttl_s, bool)
                or not TASK_CREDENTIAL_MIN_TTL_S <= ttl_s <= TASK_CREDENTIAL_MAX_TTL_S):
            raise TaskCredentialError(f"ttl_s must be an integer in [{TASK_CREDENTIAL_MIN_TTL_S}, "
                                      f"{TASK_CREDENTIAL_MAX_TTL_S}]")
        token = TASK_TOKEN_PREFIX + secrets.token_urlsafe(32)

        def change(entries, now):
            kept = [e for e in entries if e["task_id"] != task_id]
            if len(kept) >= MAX_TASK_CREDENTIALS:
                raise TaskCredentialFull(f"{MAX_TASK_CREDENTIALS} task credentials are live already")
            exp = now + ttl_s
            kept.append({"task_id": task_id, "run_id": run_id, "listener": listener,
                         "token_sha256": token_digest(token), "scopes": [TASK_SCOPE], "created_at": now,
                         "expires_at": exp, **({"model": model} if model else {}),
                         **({"headers": headers} if headers else {})})
            return kept, exp
        return token, self._update(change)

    def revoke(self, task_id: str) -> bool:
        if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
            raise TaskCredentialError("task_id is not a task id")
        return self._update(lambda entries, now: ([e for e in entries if e["task_id"] != task_id],
                                                  any(e["task_id"] == task_id for e in entries)))

    def revoke_run(self, run_id: str) -> int:
        if run_id not in self.run_ids():
            return 0                                    # nothing to write: the common case of a run without one
        return self._update(lambda entries, now: ([e for e in entries if e["run_id"] != run_id],
                                                  sum(e["run_id"] == run_id for e in entries)))


# ------------------------------------------------------------------ CLI
def _load_doc(p: Path) -> dict:
    if not p.exists():
        return {"version": 1, "clients": []}
    raw = _read_clients(p)
    parse(raw)                                      # refuse to edit a file the provider would refuse
    return json.loads(raw)


def _write_private(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp{os.getpid()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, p)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Manage the provider's scoped client tokens (never prints a token).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="mint a token into --token-file (0600, must not exist) and register its hash")
    a.add_argument("name")
    a.add_argument("--scope", action="append", required=True, choices=sorted(SCOPES))
    a.add_argument("--token-file", required=True)
    a.add_argument("--host", help=f"the host a {' or '.join(HOST_SCOPES)} client posts for (default: its name)")
    r = sub.add_parser("remove", help="revoke a client")
    r.add_argument("name")
    sub.add_parser("list", help="client names and scopes")
    args = ap.parse_args(argv)
    p = clients_path()
    try:
        # Lock the stable sibling, not clients.json: replacement changes that file's inode.
        # Keep load, candidate validation and replacement in one critical section to preserve revocations.
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(p.with_name(p.name + ".lock")), os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return _locked_main(args, p)
    except (OSError, ClientsError) as exc:
        print(f"clients: {p}: {exc}", file=sys.stderr)
        return 1


def _locked_main(args, p: Path) -> int:
    doc = _load_doc(p)
    if args.cmd == "list":
        for e in doc["clients"]:
            print(f"{e['name']}: {', '.join(e['scopes'])}" + (f" (host {e['host']})" if e.get("host") else ""))
        return 0
    if args.cmd == "remove":
        kept = [e for e in doc["clients"] if e["name"] != args.name]
        if len(kept) == len(doc["clients"]):
            print(f"clients: no client named {args.name}", file=sys.stderr)
            return 1
        doc["clients"] = kept
        candidate = json.dumps(doc, indent=1) + "\n"
        parse(candidate)
        _write_private(p, candidate)
        print(f"clients: removed {args.name}")
        return 0
    if not _NAME_RE.fullmatch(args.name) or any(e["name"] == args.name for e in doc["clients"]):
        print(f"clients: {args.name!r} is not a valid new client name", file=sys.stderr)
        return 1
    if len(doc["clients"]) >= MAX_CLIENTS:
        raise ClientsError(f"cannot add more than {MAX_CLIENTS} clients")
    token = secrets.token_urlsafe(32)
    entry = {"name": args.name, "token_sha256": token_digest(token), "scopes": sorted(set(args.scope))}
    if args.host is not None:
        entry["host"] = args.host
    doc["clients"].append(entry)
    candidate = json.dumps(doc, indent=1) + "\n"
    parse(candidate)                                # reject the full candidate BEFORE creating the token file
    tf = Path(os.path.expanduser(args.token_file))
    tf.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(tf), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)   # never overwrite a live token file
    except FileExistsError:
        print(f"clients: {tf} already exists; remove it first", file=sys.stderr)
        return 1
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    _write_private(p, candidate)
    print(f"clients: added {args.name} ({', '.join(sorted(set(args.scope)))}); token written to {tf}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
