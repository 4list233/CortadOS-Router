"""Private stdio MCP process per task; no ambient environment or shell."""
import json
import os
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time

from ..manifest import validate_manifest, secret_name, ManifestError
from ..sockets import decode_json, SocketError
from . import AdapterError, GITHUB_TOKEN, refuse_credentials, secret_parts
from .gate import Gate

MAX_RESPONSE = 256 * 1024  # §6 result cap; bounds even a newline-free child.
TIMEOUT_S = 120  # §6 whole request deadline.
KILL_GRACE_S = 5  # §7.2 lets the server close files, then kills its whole group.


def check_command(path, broker_uid, *, lstat=os.lstat):
    """Absolute, nonsymlink executable, root/broker-owned, no writable ancestors."""
    try:
        if not os.path.isabs(path) or os.path.normpath(path) != path:
            raise ValueError()
        item = lstat(path)
        if (not stat.S_ISREG(item.st_mode) or stat.S_ISLNK(item.st_mode) or
                item.st_uid not in (0, broker_uid) or item.st_mode & 0o022 or
                not item.st_mode & 0o111):
            raise ValueError()
        parent = os.path.dirname(path)
        while parent != "/":
            item = lstat(parent)
            if (not stat.S_ISDIR(item.st_mode) or item.st_uid not in (0, broker_uid)
                    or item.st_mode & 0o022):
                # A root-owned sticky temp ancestor is safe for a separately
                # owned 0700 test/working directory; other writable dirs refuse.
                if not (stat.S_ISDIR(item.st_mode) and item.st_uid == 0
                        and item.st_mode & stat.S_ISVTX):
                    raise ValueError()
            parent = os.path.dirname(parent)
    except (OSError, ValueError):
        raise AdapterError("stdio_command_invalid") from None


class StdioAdapter:
    def __init__(self, config, secrets, *, broker_home, tmp_root, broker_uid=None,
                 timeout_s=TIMEOUT_S, kill_grace_s=KILL_GRACE_S):
        self._lock = threading.Lock()
        self._cleanup_lock = threading.Lock()
        self._cleaned = False
        self._gate = Gate()
        self.fence = self._gate.close
        self.timeout_s, self.kill_grace_s = timeout_s, kill_grace_s
        self.process = None
        self.cwd = None
        self._parts = frozenset()

        def secret(reference):
            value = secrets.get(secret_name(reference))
            if type(value) is not str or GITHUB_TOKEN.search(value):    # 7.3: no server is given a GitHub token
                raise ValueError()
            self._parts |= secret_parts(value)
            return value
        broker_uid = os.getuid() if broker_uid is None else broker_uid
        # Reuse manifest authority for env/file names, literals and argv.
        try:
            entry = dict({"kind": "other"}, **dict(config, name="stdio", adapter="mcp_stdio", tools=[]))
            validate_manifest({"version":2, "servers":[entry]})
            check_command(config["command"], broker_uid)
            self.cwd = tempfile.mkdtemp(prefix="mcp-", dir=tmp_root)
            os.chmod(self.cwd, 0o700)
            env = {"PATH":"/usr/bin:/bin", "HOME":broker_home, "LANG":"C.UTF-8", "TMPDIR":self.cwd}
            for name, reference in config.get("env", {}).items():
                env[name] = secret(reference)
                if "\x00" in env[name]:
                    raise ValueError()
            for name, reference in config.get("files", {}).items():
                value = secret(reference)
                fd = os.open(os.path.join(self.cwd, name),
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(value.encode("utf-8"))
            self.process = subprocess.Popen([config["command"]] + config.get("args", []),
                cwd=self.cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, start_new_session=True, bufsize=0)
            os.set_blocking(self.process.stdin.fileno(), False)
            os.set_blocking(self.process.stdout.fileno(), False)
        except Exception:
            if self.process:
                self._kill()
            if self.cwd:
                shutil.rmtree(self.cwd)
            raise AdapterError("stdio_start_failed") from None

    def _kill(self):
        with self._cleanup_lock:
            if self._cleaned:
                return
            self._kill_process()
            self._cleaned = True

    def _kill_process(self):
        if self.process is None:
            return
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            self.process.wait(timeout=self.kill_grace_s)
        except subprocess.TimeoutExpired:
            pass
        # Kill group even when leader already exited: grandchildren may survive.
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait()
        for stream in (self.process.stdin, self.process.stdout):
            if stream:
                stream.close()

    def _exchange(self, message):
        raw = json.dumps(message, allow_nan=False).encode("utf-8") + b"\n"
        if len(raw) > 1024 * 1024:
            raise AdapterError("request_too_large")
        deadline = time.monotonic() + self.timeout_s
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdin, selectors.EVENT_WRITE)
            sent = 0
            while sent < len(raw):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise AdapterError("upstream_timeout")
                try:
                    sent += self._gate.step(lambda: os.write(self.process.stdin.fileno(), raw[sent:]))
                except BlockingIOError:
                    continue
            selector.unregister(self.process.stdin)
            if "id" not in message:  # JSON-RPC notification: no response.
                return None
            selector.register(self.process.stdout, selectors.EVENT_READ)
            data = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise AdapterError("upstream_timeout")
                try:
                    # Under the gate too: after a revocation closed the pipe, its number may be another task's.
                    chunk = self._gate.step(lambda: os.read(self.process.stdout.fileno(),
                                                            min(16384, MAX_RESPONSE + 1 - len(data))))
                except BlockingIOError:
                    continue
                if not chunk:
                    raise AdapterError("upstream_closed")
                data.extend(chunk)
                if len(data) > MAX_RESPONSE:
                    raise AdapterError("upstream_too_large")
                while b"\n" in data:
                    line, _, rest = data.partition(b"\n")
                    result = decode_json(bytes(line), MAX_RESPONSE)
                    if type(result) is not dict:
                        raise AdapterError("upstream_invalid_json")
                    if "id" in result:
                        if result["id"] != message["id"] or rest:
                            raise AdapterError("upstream_invalid_response")
                        return result
                    # Notifications are ignored, but never extend the deadline.
                    data = bytearray(rest)

    def request(self, message):
        with self._lock:
            self._gate.step()
            try:
                result = self._exchange(message)
            except Exception as exc:
                reason = str(exc) if isinstance(exc, AdapterError) else "upstream_error"
                self._gate.close()
                self._kill()
                shutil.rmtree(self.cwd, ignore_errors=True)
                raise AdapterError(reason) from None
        return refuse_credentials(result, self._parts)

    def revoke(self):
        # Do not wait for the request lock: revoke must interrupt a hung child.
        self._gate.close()
        self._kill()
        if self.cwd and os.path.exists(self.cwd):
            try:
                shutil.rmtree(self.cwd)
            except FileNotFoundError:
                pass
