"""Principal-separated JSON unix sockets. Callbacks own all domain state.

Wire: one UTF-8 JSON object followed by LF, one response then close.
secret_set alone has a second LF-delimited JSON string containing the value.
No request/exception content is logged. Limits are §6/§7 budgets, not authority.
"""
import fcntl
import ipaddress
import json
import math
import os
import socket
import stat
import struct
import threading
import time

from . import paths

MAX_BYTES = 1024 * 1024  # §6 body budget; prevents unbounded client allocation.
TIMEOUT_S = 10  # §6 queue wait budget, also bounds a silent control client.


class SocketError(ValueError):
    """Fixed protocol refusal, never a copy of untrusted content."""


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SocketError("invalid_json")
        result[key] = value
    return result


def _finite(value):
    if type(value) is float and not math.isfinite(value):
        raise SocketError("invalid_json")
    if type(value) is str and any(0xD800 <= ord(c) <= 0xDFFF for c in value):
        raise SocketError("invalid_json")
    if isinstance(value, dict):
        for key, item in value.items():
            _finite(key)
            _finite(item)
    elif isinstance(value, list):
        for item in value:
            _finite(item)


def decode_json(payload, max_bytes=MAX_BYTES):
    """Strict bounded JSON: no duplicates, non-finite numbers or deep nesting."""
    try:
        if not isinstance(payload, bytes) or len(payload) > max_bytes:
            raise SocketError("request_too_large")
        # Depth pre-scan ignores escaped strings; avoids recursion before decoding.
        depth = 0
        quoted = escaped = False
        for c in payload.decode("utf-8"):
            if quoted:
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif c == '"':
                    quoted = False
            elif c == '"':
                quoted = True
            elif c in "[{":
                depth += 1
                if depth > 64:
                    raise SocketError("invalid_json")
            elif c in "]}":
                depth -= 1
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=_pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(SocketError("invalid_json")))
        _finite(value)
        return value
    except SocketError:
        raise
    except (ValueError, UnicodeError, RecursionError, TypeError):
        raise SocketError("invalid_json") from None


def peer_uid(conn):
    """Read kernel credentials, failing closed on unsupported platforms."""
    if hasattr(socket, "LOCAL_PEERCRED") or os.uname().sysname == "Darwin":
        # Darwin xucred: uint32 version; uid_t uid; short ngroups; gid_t[16].
        data = conn.getsockopt(getattr(socket, "SOL_LOCAL", 0),
                               getattr(socket, "LOCAL_PEERCRED", 1), 76)
        if len(data) < 12:
            raise SocketError("peer_uid_refused")
        version, uid = struct.unpack_from("=II", data)
        if version != 0:
            raise SocketError("peer_uid_refused")
        return uid
    if hasattr(socket, "SO_PEERCRED"):
        _, uid, _ = struct.unpack("3i", conn.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        return uid
    raise SocketError("peer_uid_refused")


_RUN = ("/var/run", "/private/var/run")


def _safe_ancestor(path, item, owner_uid):
    if not stat.S_ISDIR(item.st_mode) or item.st_uid not in (0, owner_uid):
        return False
    if path in _RUN and item.st_uid == 0 and item.st_gid in (0, 1):
        return not item.st_mode & 0o002     # macOS ships it 0775 root:daemon; only root is in that group
    return not item.st_mode & 0o022


def check_directory(path, owner_uid, group_gid, *, entry=None, lstat=os.lstat, listdir=os.listdir):
    """Exact 0750 leaf holding nothing but the socket `entry`, and safe ancestors; no symlink but macOS's own /var.

    Provisioning owns directories; this function never creates or chmods them.
    Inject lstat and listdir for permission-aware filesystem tests.
    """
    try:
        if not os.path.isabs(path) or os.path.normpath(path) != path:
            raise ValueError()
        leaf = lstat(path)
        if (not stat.S_ISDIR(leaf.st_mode) or leaf.st_uid != owner_uid or leaf.st_gid != group_gid
                or stat.S_IMODE(leaf.st_mode) != 0o750):
            raise ValueError()
        if entry is not None and set(listdir(path)) - {entry}:
            raise ValueError()
        parent = os.path.dirname(path)
        while True:
            item = lstat(parent)
            if parent == "/var" and stat.S_ISLNK(item.st_mode) and item.st_uid == 0:
                parent = "/private/var"
                continue
            if not _safe_ancestor(parent, item, owner_uid):
                raise ValueError()
            if parent == "/":
                break
            parent = os.path.dirname(parent)
    except (OSError, KeyError, ValueError):
        raise SocketError("socket_dir_invalid:" + str(path)) from None


_TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def tailnet_ip(value):
    """`value` when it is exactly one canonical tailnet address literal (§6.4), else None. Nothing is resolved."""
    try:
        address = ipaddress.ip_address(value) if type(value) is str and "%" not in value else None
    except ValueError:
        return None
    if address is None or str(address) != value or not any(address in net for net in _TAILNET):
        return None
    return value


# Each entry is (required fields, optional fields). No caller-supplied schema.
MINT_SCHEMA = {
    "mint": ({"task_id", "tier", "servers", "expires_at", "origin", "listener"}, {"peer_ip"}),
    "revoke": ({"task_id"}, set()), "summary": ({"task_id"}, set()),
    "health": (set(), set()),
}
OWNER_SCHEMA = {
    "pending": (set(), {"after"}), "approve": ({"ask_id"}, {"class"}),
    "deny": ({"ask_id"}, {"reason"}), "secret_set": ({"name"}, set()),
    "secret_list": (set(), set()), "secret_remove": ({"name"}, {"force"}),
    "login_start": ({"server"}, set()), "login_finish": (set(), set()),
    "start_approve": ({"task_id"}, set()), "start_deny": ({"task_id"}, set()),
    "status": (set(), set()), "audit_verify": (set(), set()), "rule_accept": ({"rule_id"}, set()),
    "rule_list": (set(), {"after"}), "rule_remove": ({"rule_id"}, set()),
}


GH_READ_SCHEMA = {op: (fields | {"repo"}, set()) for op, fields in {
    "get_issue": {"number"}, "get_pr": {"number"},
    "list_issues": {"state", "per_page", "page"},
    "list_prs": {"state", "per_page", "page"},
    "list_runs": {"per_page", "page"}, "get_file": {"path", "ref"},
    "search_code": {"query"},
}.items()}


def validate_request(request, kind):
    """Validate envelope and field types before any callback."""
    schema = {"mint": MINT_SCHEMA, "owner": OWNER_SCHEMA, "gh_read": GH_READ_SCHEMA}.get(kind)
    if not isinstance(request, dict) or schema is None:
        raise SocketError("request_invalid")
    op = request.get("op")
    if type(op) is not str or op not in schema:
        raise SocketError("unknown_op")
    required, optional = schema[op]
    if request.keys() - required - optional - {"op"}:
        raise SocketError("unknown_field")
    if required - request.keys():
        raise SocketError("request_invalid")
    for key, value in request.items():
        if key == "servers":
            valid = (type(value) is list and bool(value) and
                     all(type(v) is str and bool(v) for v in value) and len(set(value)) == len(value))
        elif key == "expires_at":
            valid = type(value) in (int, float) and math.isfinite(value) and value > 0
        elif key in ("number", "per_page", "page", "after"):
            valid = type(value) is int and value > 0
        elif key == "force":
            valid = type(value) is bool
        elif key == "origin":
            valid = type(value) is str and bool(value)
        elif key == "listener":
            valid = value in ("relay", "tailnet")
        elif key == "peer_ip":
            continue    # below, with its own reason
        else:
            valid = type(value) is str and bool(value) and len(value) <= 1024
        if not valid:
            raise SocketError("request_invalid")
    if op == "mint":    # §4.2: a tailnet token is bound to one peer address, a relay token to none
        peer = request.get("peer_ip")
        if (tailnet_ip(peer) is None) if request["listener"] == "tailnet" else ("peer_ip" in request):
            raise SocketError("peer_ip_invalid")
    return request


class SocketServer:
    """One listener, one principal. handlers map closed op -> callback(request).

    secret_set callback(request, secret=value) receives its second-frame value.
    Handlers are trusted and must return a JSON-compatible response.
    """
    def __init__(self, path, socket_kind, peer_uid, owner_uid, group_gid, handlers,
                 *, peer_uid_fn=peer_uid, timeout_s=TIMEOUT_S, max_bytes=MAX_BYTES,
                 directory_check=check_directory):
        if socket_kind not in ("mint", "owner", "gh_read"):
            raise SocketError("request_invalid")
        self.path, self.kind = path, socket_kind
        self.allowed_uid, self.owner_uid, self.group_gid = peer_uid, owner_uid, group_gid
        self.handlers = dict(handlers)
        self.peer_uid_fn, self.timeout_s, self.max_bytes = peer_uid_fn, timeout_s, max_bytes
        self.directory_check = directory_check
        self.listener = None
        self._inode = None
        self._dir_fd = None     # holds the directory's lock while this daemon serves
        self._stop = threading.Event()
        # §7.3 four executor slots; control sockets do not admit unbounded threads.
        self._slots = threading.BoundedSemaphore(4)

    def _check_directory(self):
        directory, entry = os.path.split(self.path)
        self.directory_check(directory, self.owner_uid, self.group_gid, entry=entry)

    def bind(self):
        paths.check(self.path)
        self._check_directory()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dir_fd = None
        try:
            # The kernel drops this lock when its holder dies, so a socket file found under it is a crashed daemon's
            # and may be replaced; a live daemon's never is.
            dir_fd = os.open(os.path.dirname(self.path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                stale = os.lstat(self.path)
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISSOCK(stale.st_mode) or stale.st_uid != self.owner_uid:
                    raise OSError("not our socket")
                os.unlink(self.path)
            listener.bind(self.path)
            made = os.lstat(self.path)
            if (made.st_uid, made.st_gid) != (self.owner_uid, self.group_gid):  # BSD inherits the directory's group
                os.chown(self.path, self.owner_uid, self.group_gid)
            os.chmod(self.path, 0o660)
            listener.listen(4)
            listener.settimeout(.2)
            self.listener, self._dir_fd, self._inode = listener, dir_fd, made.st_ino
        except OSError:
            listener.close()
            if dir_fd is not None:
                os.close(dir_fd)
            raise SocketError("socket_bind_failed") from None
        return self

    def _read(self, conn):
        deadline = time.monotonic() + self.timeout_s
        data = bytearray()
        # secret_set is the sole two-frame operation. Read all bytes currently
        # delivered and reject extra frames; clients must not pipeline requests.
        while b"\n" not in data:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SocketError("request_timeout")
            conn.settimeout(remaining)
            chunk = conn.recv(min(4096, self.max_bytes + 1 - len(data)))
            if not chunk:
                raise SocketError("request_incomplete")
            data.extend(chunk)
            if len(data) > self.max_bytes:
                raise SocketError("request_too_large")
        first, rest = bytes(data).split(b"\n", 1)
        request = validate_request(decode_json(first, self.max_bytes), self.kind)
        if request["op"] == "secret_set":
            while b"\n" not in rest:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SocketError("request_timeout")
                conn.settimeout(remaining)
                chunk = conn.recv(min(4096, self.max_bytes + 1 - len(rest)))
                if not chunk:
                    raise SocketError("request_incomplete")
                rest += chunk
                if len(rest) > self.max_bytes:
                    raise SocketError("request_too_large")
            secret, extra = rest.split(b"\n", 1)
            value = decode_json(secret, self.max_bytes)
            if extra or type(value) is not str:
                raise SocketError("request_invalid")
            return request, value
        if rest.strip():
            raise SocketError("request_invalid")
        return request, None

    def handle_connection(self, conn):
        try:
            try:
                uid = self.peer_uid_fn(conn)
                if type(uid) is not int or uid != self.allowed_uid:
                    raise SocketError("peer_uid_refused")
            except Exception:
                raise SocketError("peer_uid_refused") from None
            request, secret = self._read(conn)
            handler = self.handlers.get(request["op"])
            if handler is None:
                raise SocketError("op_unavailable")
            try:
                response = (handler(request, secret=secret) if request["op"] == "secret_set"
                            else handler(request))
                wire = json.dumps(response, allow_nan=False).encode("utf-8")
            except Exception:
                raise SocketError("handler_failed") from None
            if len(wire) > self.max_bytes:
                raise SocketError("response_too_large")
        except (socket.timeout, TimeoutError):
            wire = b'{"ok":false,"reason":"request_timeout"}'
        except SocketError as exc:
            wire = json.dumps({"ok": False, "reason": str(exc)}).encode()
        except Exception:
            wire = b'{"ok":false,"reason":"request_invalid"}'
        try:
            conn.settimeout(self.timeout_s)
            conn.sendall(wire + b"\n")
        except OSError:
            pass  # Disconnected client; no sensitive diagnostic is emitted.
        finally:
            conn.close()

    def serve_forever(self):
        if self.listener is None:
            self.bind()
        while not self._stop.is_set():
            conn = None
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                pass
            except OSError:
                if self._stop.is_set():
                    break
                raise SocketError("socket_accept_failed") from None
            try:
                self._check_directory()     # §4.3: before anything a client sent is read
            except SocketError:
                if conn is not None:
                    conn.close()
                if self._stop.is_set():
                    break
                self.close()
                raise
            if conn is None:
                continue
            if not self._slots.acquire(False):
                conn.close()
                continue
            def worker(client):
                try:
                    self.handle_connection(client)
                finally:
                    self._slots.release()
            threading.Thread(target=worker, args=(conn,), daemon=True).start()

    def close(self):
        self._stop.set()
        if self.listener:
            self.listener.close()
        inode, self._inode = self._inode, None
        if inode is not None:
            try:
                if os.lstat(self.path).st_ino == inode:
                    os.unlink(self.path)
            except OSError:
                pass
        dir_fd, self._dir_fd = self._dir_fd, None       # last: the lock covers the unlink
        if dir_fd is not None:
            os.close(dir_fd)
