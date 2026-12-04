"""GitHub reads only through the owner-login executor's unix socket."""
import json
import socket
import time

from .. import paths
from ..sockets import check_directory, decode_json
from ..gh_read_executor import OP_FIELDS, validate_request, ExecutorError
from . import AdapterError, refuse_credentials
from . import gate as gates

MAX_RESPONSE = 256 * 1024


class GitHubAdapter:
    def __init__(self, socket_path, *, owner_uid, group_gid, timeout_s=30,
                 request_fn=None):
        self.socket_path, self.owner_uid, self.group_gid = socket_path, owner_uid, group_gid
        self.timeout_s = timeout_s
        self.request_fn = request_fn or self._request
        self._gate = gates.Gate()
        self.fence = self._gate.close

    def _request(self, path, request):
        import os
        import stat
        paths.check(path)
        check_directory(os.path.dirname(path), self.owner_uid, self.group_gid, entry=os.path.basename(path))
        item = os.lstat(path)
        if (not stat.S_ISSOCK(item.st_mode) or item.st_uid != self.owner_uid
                or item.st_gid != self.group_gid or stat.S_IMODE(item.st_mode) != 0o660):
            raise AdapterError("gh_read_socket_invalid")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            deadline = time.monotonic() + self.timeout_s
            gates.connect(self._gate, conn, path, deadline)
            gates.send_all(self._gate, conn, json.dumps(request, allow_nan=False).encode() + b"\n", deadline)
            conn.shutdown(socket.SHUT_WR)
            chunks, size = [], 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AdapterError("upstream_timeout")
                conn.settimeout(remaining)
                chunk = conn.recv(min(16384, MAX_RESPONSE + 1 - size))
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_RESPONSE:
                    raise AdapterError("upstream_too_large")
                chunks.append(chunk)
            return decode_json(b"".join(chunks), MAX_RESPONSE)

    def call(self, tool, arguments):
        self._gate.step()
        try:
            if type(arguments) is not dict or "op" in arguments:
                raise AdapterError("gh_read_request_invalid")
            request = dict(arguments, op=tool)
            validate_request(request, [request.get("repo")])
            response = self.request_fn(self.socket_path, request)
            if type(response) is not dict:
                raise AdapterError("gh_read_error")
            if response.get("ok") is not True:
                # Never propagate arbitrary executor text, even with a canary.
                reason = response.get("reason")
                known = {"peer_uid_refused", "gh_read_not_found", "gh_read_auth_unavailable",
                         "gh_read_rate_limited", "gh_read_error", "gh_read_too_large",
                         "credential_pattern_in_output", "gh_read_config_invalid",
                         "gh_read_repo_not_allowed","gh_read_request_invalid", "gh_read_busy",
                         "gh_read_timeout", "gh_read_invalid_json", "gh_read_binary_invalid"}
                raise AdapterError(reason if type(reason) is str and reason in known else "gh_read_error")
            return refuse_credentials(response.get("result"))
        except AdapterError:
            raise
        except ExecutorError as exc:        # our own check of the request: a fixed reason, nothing was sent
            raise AdapterError(str(exc)) from None
        except Exception:
            raise AdapterError("gh_read_unavailable") from None

    def request(self, message):
        """Minimal MCP-shaped read-only facade; no write or outward methods."""
        method = message.get("method")
        if method == "tools/list":
            properties = {
                "repo": {"type":"string"}, "number": {"type":"integer", "minimum":1, "maximum":10**9},
                "state": {"type":"string", "enum":["open", "closed", "all"]},
                "per_page": {"type":"integer", "minimum":1, "maximum":100},
                "page": {"type":"integer", "minimum":1, "maximum":10},
                "path": {"type":"string", "maxLength":512},
                "ref": {"type":"string", "maxLength":200},
                "query": {"type":"string", "maxLength":256},
            }
            tools = []
            for op, fields in sorted(OP_FIELDS.items()):
                names = fields | {"repo"}
                tools.append({"name":op, "description":"GitHub read", "inputSchema":{
                    "type":"object", "properties":{key:properties[key] for key in sorted(names)},
                    "required":sorted(names), "additionalProperties":False}})
            return {"jsonrpc":"2.0", "id":message.get("id"), "result":{"tools":tools}}
        if method == "tools/call":
            params = message.get("params", {})
            return {"jsonrpc":"2.0", "id":message.get("id"),
                    "result":{"content":[{"type":"text", "text":json.dumps(
                        self.call(params.get("name"), params.get("arguments", {})),
                        ensure_ascii=True)}]}}
        if method == "initialize":
            return {"jsonrpc":"2.0", "id":message.get("id"), "result":{
                "protocolVersion":"2025-06-18", "capabilities":{"tools":{}},
                "serverInfo":{"name":"github", "version":"1"}}}
        if method == "ping":
            return {"jsonrpc":"2.0", "id":message.get("id"), "result":{}}
        if method == "notifications/initialized":
            return None
        raise AdapterError("method_refused")

    def revoke(self):
        self._gate.close()
