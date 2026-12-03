"""Owner-uid, fixed GET executor using only the owner's existing gh login.

Never reads a credential, calls gh auth, accepts argv, or forwards stderr.
"""
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import threading
import time
from urllib.parse import urlencode, quote

from .sockets import SocketError, SocketServer, decode_json

MAX_OUTPUT = 1024 * 1024  # §7.3: executor cap; adapter has the smaller MCP cap.
TIMEOUT_S = 30  # §7.3: prevents a stuck login/network from holding a slot.
REPO = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}\Z")
CREDENTIAL = re.compile(rb"(?:gh[opusr]_|github_pat_)", re.I)
OP_FIELDS = {
    "get_issue": {"number"}, "get_pr": {"number"},
    "list_issues": {"state", "per_page", "page"},
    "list_prs": {"state", "per_page", "page"},
    "get_file": {"path", "ref"}, "search_code": {"query"},
    "list_runs": {"per_page", "page"},
}


class ExecutorError(ValueError):
    """Fixed reason only."""


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def validate_request(request, allowed_repos):
    """Return the fixed API path; refuse every unknown key before spawn."""
    if type(request) is not dict or type(request.get("op")) is not str:
        raise ExecutorError("gh_read_request_invalid")
    op = request["op"]
    if op not in OP_FIELDS or set(request) != OP_FIELDS[op] | {"op", "repo"}:
        raise ExecutorError("gh_read_request_invalid")
    repo = request["repo"]
    if (type(repo) is not str or not REPO.fullmatch(repo) or
            repo.split("/")[1] in (".", "..") or repo not in allowed_repos):
        raise ExecutorError("gh_read_repo_not_allowed")
    base = "/repos/" + repo
    if "number" in request:
        if not _integer(request["number"], 1, 10**9):
            raise ExecutorError("gh_read_request_invalid")
        return base + ("/issues/" if op == "get_issue" else "/pulls/") + str(request["number"])
    if op == "get_file":
        path, ref = request["path"], request["ref"]
        if (type(path) is not str or not 1 <= len(path) <= 512 or
                any(not re.fullmatch(r"[A-Za-z0-9._-]+", p) or p in (".", "..")
                    for p in path.split("/")) or type(ref) is not str or
                not re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", ref) or ".." in ref):
            raise ExecutorError("gh_read_request_invalid")
        return base + "/contents/" + quote(path, safe="/") + "?" + urlencode({"ref":ref})
    if op == "search_code":
        query = request["query"]
        # Disallow query qualifiers/operators, which could override repo scoping.
        # The executor, not the task, owns the repo qualifier.
        if (type(query) is not str or not 1 <= len(query) <= 256 or
                any(ord(c) < 32 for c in query) or ":" in query or
                '"' in query or "\\" in query or
                re.search(r"\b(?:OR|NOT)\b", query, re.I)):
            raise ExecutorError("gh_read_request_invalid")
        return "/search/code?" + urlencode({"q":query + " repo:" + repo})
    if (not _integer(request["per_page"], 1, 100)
            or not _integer(request["page"], 1, 10)):
        raise ExecutorError("gh_read_request_invalid")
    params = {}
    if "state" in request:
        if request["state"] not in ("open", "closed", "all"):
            raise ExecutorError("gh_read_request_invalid")
        params["state"] = request["state"]
    params.update(per_page=request["per_page"], page=request["page"])
    suffix = {"list_issues":"/issues", "list_prs":"/pulls", "list_runs":"/actions/runs"}[op]
    return base + suffix + "?" + urlencode(params)


def check_gh_path(path, owner_uid, *, lstat=os.lstat):
    """Refuse symlinks (including ancestors), replaceable or writable binaries."""
    try:
        if type(path) is not str or not os.path.isabs(path) or os.path.normpath(path) != path:
            raise ValueError()
        info = lstat(path)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, owner_uid)
                or info.st_mode & 0o022 or not info.st_mode & 0o111):
            raise ValueError()
        parent = os.path.dirname(path)
        while parent != "/":
            info = lstat(parent)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, owner_uid):
                raise ValueError()
            if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
                raise ValueError()
            parent = os.path.dirname(parent)
    except (OSError, ValueError):
        raise ExecutorError("gh_read_binary_invalid") from None


def _failure(stderr):
    lowered = stderr.lower()
    if b"http 404" in lowered:
        return "gh_read_not_found"
    if any(pattern in lowered for pattern in (b"http 401", b"not logged into",
                                              b"not logged in", b"authentication")):
        return "gh_read_auth_unavailable"
    if any(pattern in lowered for pattern in (b"rate limit", b"http 429")):
        return "gh_read_rate_limited"
    return "gh_read_error"


def run_bounded(argv, *, env, timeout_s=TIMEOUT_S, max_bytes=MAX_OUTPUT):
    """Spawn fixed argv with bounded stdout; no stderr body is ever retained."""
    process = None
    try:
        process = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
            start_new_session=True)
        deadline = time.monotonic() + timeout_s
        result, errors = bytearray(), bytearray()
        os.set_blocking(process.stdout.fileno(), False)
        os.set_blocking(process.stderr.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, "out")
            selector.register(process.stderr, selectors.EVENT_READ, "err")
            while selector.get_map():
                remaining = deadline - time.monotonic()
                events = selector.select(max(0, remaining))
                if remaining <= 0 or not events:
                    raise ExecutorError("gh_read_timeout")
                for key, _ in events:
                    try:
                        chunk = os.read(key.fd, 16384)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    if key.data == "out":
                        result.extend(chunk)
                        if len(result) > max_bytes:
                            raise ExecutorError("gh_read_too_large")
                    else:
                        # Keep only a tiny diagnostic prefix in memory for fixed
                        # status classification. Never log or return these bytes.
                        errors.extend(chunk[:max(0, 4096 - len(errors))])
        code = process.wait(timeout=max(.001, deadline - time.monotonic()))
        if code != 0:
            raise ExecutorError(_failure(bytes(errors)))
        return bytes(result)
    except ExecutorError:
        raise
    except subprocess.TimeoutExpired:
        raise ExecutorError("gh_read_timeout") from None
    except Exception:
        raise ExecutorError("gh_read_error") from None
    finally:
        if process:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            process.stdout.close()
            process.stderr.close()


def load_config(path, *, owner_uid):
    """Read a closed owner-written config; never follow a symlink or echo data."""
    fd = None
    try:
        if not os.path.isabs(path) or os.path.normpath(path) != path:
            raise ValueError()
        info = os.lstat(path)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid
                or info.st_mode & 0o022):
            raise ValueError()
        parent = os.path.dirname(path)
        while parent != "/":
            item = os.lstat(parent)
            if (not stat.S_ISDIR(item.st_mode) or item.st_uid not in (0, owner_uid)
                    or (item.st_mode & 0o022 and not
                        (item.st_uid == 0 and item.st_mode & stat.S_ISVTX))):
                raise ValueError()
            parent = os.path.dirname(parent)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        opened = os.fstat(fd)
        if (opened.st_ino, opened.st_dev) != (info.st_ino, info.st_dev):
            raise ValueError()
        with os.fdopen(fd, "rb") as stream:
            fd = None
            value = decode_json(stream.read(1024 * 1024 + 1))
        candidate = Executor(value, owner_uid=owner_uid, broker_uid=-1, owner_home="/")
        candidate._config()
        return candidate.config
    except Exception:
        raise ExecutorError("gh_read_config_invalid") from None
    finally:
        if fd is not None:
            os.close(fd)


class Executor:
    def __init__(self, config, *, owner_uid, broker_uid, owner_home, run=run_bounded):
        self.config = dict(config) if type(config) is dict else {}
        self.owner_uid, self.broker_uid, self.owner_home = owner_uid, broker_uid, owner_home
        self.run = run
        self._slots = threading.BoundedSemaphore(4)

    def _config(self):
        if (set(self.config) != {"gh_path", "allowed_repos"} or
                type(self.config["allowed_repos"]) is not list or
                any(type(repo) is not str or not REPO.fullmatch(repo)
                    for repo in self.config["allowed_repos"])):
            raise ExecutorError("gh_read_config_invalid")
        return self.config

    def socket_server(self, path, group_gid, **kwargs):
        """Build an unbound owner-uid listener accepting only the broker uid."""
        def dispatch(request):
            try:
                return {"ok": True, "result": self.execute(request, peer=self.broker_uid)}
            except ExecutorError as exc:
                return {"ok": False, "reason": str(exc)}
        return SocketServer(path, "gh_read", self.broker_uid, self.owner_uid,
                            group_gid, {op: dispatch for op in OP_FIELDS}, **kwargs)

    def execute(self, request, *, peer):
        """Kernel-authenticated broker peer only, JSON result or fixed refusal."""
        if type(peer) is not int or peer != self.broker_uid:
            raise ExecutorError("peer_uid_refused")
        if os.getuid() != self.owner_uid:
            raise ExecutorError("gh_read_owner_uid_refused")
        config = self._config()
        path = validate_request(request, config["allowed_repos"])
        check_gh_path(config["gh_path"], self.owner_uid)
        if not self._slots.acquire(False):
            raise ExecutorError("gh_read_busy")
        try:
            argv = [config["gh_path"], "api", "--method", "GET", "--hostname", "github.com",
                    "-H", "Accept: application/vnd.github+json",
                    "-H", "X-GitHub-Api-Version: 2022-11-28", path]
            env = {"HOME":self.owner_home, "PATH":"/usr/bin:/bin", "LANG":"C.UTF-8",
                   "NO_COLOR":"1", "GH_PROMPT_DISABLED":"1", "GH_NO_UPDATE_NOTIFIER":"1",
                   "GH_SPINNER_DISABLED":"1"}
            try:
                output = self.run(argv, env=env, timeout_s=TIMEOUT_S, max_bytes=MAX_OUTPUT)
                if type(output) is not bytes:
                    raise ExecutorError("gh_read_error")
                if len(output) > MAX_OUTPUT:
                    raise ExecutorError("gh_read_too_large")
                if CREDENTIAL.search(output):
                    raise ExecutorError("credential_pattern_in_output")
                result = decode_json(output, MAX_OUTPUT)
                # Also scan decoded output: JSON escapes must not hide credentials.
                if CREDENTIAL.search(json.dumps(result, ensure_ascii=False).encode("utf-8")):
                    raise ExecutorError("credential_pattern_in_output")
                if request["op"] == "search_code":
                    if (type(result) is not dict or type(result.get("items")) is not list
                            or any(type(item) is not dict or
                                   type(item.get("repository")) is not dict or
                                   item["repository"].get("full_name") != request["repo"]
                                   for item in result["items"])):
                        raise ExecutorError("gh_read_repo_not_allowed")
                return result
            except ExecutorError:
                raise
            except SocketError:
                raise ExecutorError("gh_read_invalid_json") from None
            except Exception:
                raise ExecutorError("gh_read_error") from None
        finally:
            self._slots.release()
