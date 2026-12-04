"""Bounded MCP JSON HTTP with centralized, single-flight OAuth refresh.

No redirect is followed, even to the same origin. No caller headers cross this
boundary. OAuth interaction itself is an injected stage-3 owner-login service.
"""
import http.client
import json
import socket
import threading
import time

from ..manifest import validate_url, ManifestError
from ..sockets import decode_json, SocketError
from . import AdapterError, refuse_credentials, secret_parts

MAX_RESPONSE = 256 * 1024  # §6. Response allocation cap; oversized JSON is refused.
TIMEOUT_S = 120  # §6 upstream budget; bounds a hung upstream, not just connect.


class OAuthRefresh:
    """Shared per daemon, store.get/set(name); refresh(tokens)->new tokens."""
    def __init__(self, secrets, refresh):
        self.secrets, self.refresh = secrets, refresh
        self._locks = {}
        self._guard = threading.Lock()

    def _lock(self, server):
        with self._guard:
            return self._locks.setdefault(server, threading.Lock())

    def _get(self, server):
        try:
            value = self.secrets.get(server + "/oauth")
            if (type(value) is not dict or type(value.get("access_token")) is not str
                    or not value["access_token"]):
                raise ValueError()
            return dict(value)
        except Exception:
            raise AdapterError("not-signed-in:" + server) from None

    def access(self, server):
        with self._lock(server):
            return self._get(server)["access_token"]

    def stored_parts(self, server):
        """What of the stored record must never come back in a result: every credential leaf (access AND refresh
        token, id token, client secret). An unreadable record refuses like the call itself (`not-signed-in`)."""
        with self._lock(server):
            current = self._get(server)
        try:
            return secret_parts(json.dumps(current))
        except (TypeError, ValueError):
            raise AdapterError("not-signed-in:" + server) from None

    def renew(self, server, rejected_access):
        with self._lock(server):
            current = self._get(server)
            if current["access_token"] != rejected_access:
                return current["access_token"]
            try:
                fresh = self.refresh(dict(current))
                if (type(fresh) is not dict or type(fresh.get("access_token")) is not str
                        or not fresh["access_token"]):
                    raise ValueError()
                self.secrets.set(server + "/oauth", fresh)
                return fresh["access_token"]
            except Exception:
                raise AdapterError("oauth_refresh_failed") from None


class HTTPAdapter:
    def __init__(self, server, url, oauth, *, timeout_s=TIMEOUT_S,
                 allow_loopback_http=False):
        try:
            self.url = validate_url(url, allow_loopback_http=allow_loopback_http)
        except ManifestError:
            raise AdapterError("upstream_url_invalid") from None
        self.server, self.oauth, self.timeout_s = server, oauth, timeout_s
        self._lock = threading.Lock()
        self._closed = False
        self._session = None

    def _once(self, message, access):
        connection = None
        try:
            payload = json.dumps(message, allow_nan=False).encode("utf-8")
            if len(payload) > 1024 * 1024:
                raise AdapterError("request_too_large")
            deadline = time.monotonic() + self.timeout_s
            cls = http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
            connection = cls(self.url.hostname, self.url.port, timeout=self.timeout_s)
            headers = {"Authorization": "Bearer " + access, "Content-Type": "application/json",
                       "Accept": "application/json", "MCP-Protocol-Version": "2025-06-18"}
            if self._session:
                headers["Mcp-Session-Id"] = self._session
            connection.request("POST", self.url.path or "/", body=payload, headers=headers)
            response = connection.getresponse()
            if response.status == 401:
                return 401, None
            if 300 <= response.status < 400:
                raise AdapterError("upstream_redirect_refused")
            if not 200 <= response.status < 300:
                raise AdapterError("upstream_error")
            length = response.getheader("Content-Length")
            if length is not None and (not length.isdigit() or int(length) > MAX_RESPONSE):
                raise AdapterError("upstream_too_large")
            chunks, size = [], 0
            # read1 returns after one raw read; a drip-fed body cannot reset the
            # overall deadline indefinitely as response.read() could.
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AdapterError("upstream_timeout")
                stream_socket = connection.sock
                if stream_socket is None and response.fp is not None:
                    stream_socket = getattr(getattr(response.fp, "raw", None), "_sock", None)
                if stream_socket is not None:
                    stream_socket.settimeout(remaining)
                chunk = response.read1(min(16384, MAX_RESPONSE + 1 - size))
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_RESPONSE:
                    raise AdapterError("upstream_too_large")
                chunks.append(chunk)
            raw = b"".join(chunks)
            if response.status == 202 and not raw:
                return response.status, None
            result = decode_json(raw, MAX_RESPONSE)
            if type(result) is not dict:
                raise AdapterError("upstream_invalid_json")
            session = response.getheader("Mcp-Session-Id")
            if session:
                if len(session) > 256 or not session.isascii() or not session.isprintable():
                    raise AdapterError("upstream_invalid_session")
                self._session = session
            return response.status, result
        except AdapterError:
            raise
        except (TimeoutError, socket.timeout):
            raise AdapterError("upstream_timeout") from None
        except (SocketError, ValueError, UnicodeError):
            raise AdapterError("upstream_invalid_json") from None
        except Exception:
            raise AdapterError("upstream_unavailable") from None
        finally:
            if connection:
                connection.close()

    def request(self, message):
        """Forward one JSON-RPC message; 401 refresh and retry exactly once."""
        with self._lock:
            if self._closed:
                raise AdapterError("task_revoked")
            # Every credential this call saw, before and after a refresh: the upstream may echo either generation.
            parts = set(self.oauth.stored_parts(self.server))
            access = self.oauth.access(self.server)
            parts |= secret_parts(access)
            if self._closed:        # revoked while this call read the credential: nothing is sent
                raise AdapterError("task_revoked")
            status, result = self._once(message, access)
            if status == 401:
                access = self.oauth.renew(self.server, access)
                parts |= secret_parts(access) | self.oauth.stored_parts(self.server)
                if self._closed:
                    raise AdapterError("task_revoked")
                status, result = self._once(message, access)
                if status == 401:
                    raise AdapterError("not-signed-in:" + self.server)
            return refuse_credentials(result, frozenset(parts))

    def revoke(self):
        # Do not wait for the request lock: the one call already sent ends by its own deadline, every queued one refuses.
        self._closed = True
        self._session = None
