"""Allow-list CONNECT proxy for native-harness containers (docs/HYBRID-HARNESS.md §1 step 8).

Runs in its own container, attached to the run's internal network (where the task container is) and to an outside
network. It is the task's only way out. Standalone and stdlib only: native_harness passes this file's source to
`python3 -I -c` in the proxy container, so it must import nothing from the router package.

What it does: HTTP `CONNECT host:port` to a (host, port) on the pinned allow-list, then copies bytes both ways (TLS stays
end to end; the proxy never sees a URL, a header of the tunnelled traffic or a body). What it refuses:
- any method but CONNECT (405): it relays no plain HTTP request, so it can never follow a redirect; a redirect inside
  the tunnel is the client's business and needs a new CONNECT, which is checked again;
- a target that is not exactly an allow-listed name and port (403): no wildcards, case-insensitive, no trailing dot;
- an IP literal in any spelling (403): dotted, integer, hex, octal, short forms, IPv6, bracketed;
- userinfo, percent-encoding and anything outside letters, digits, dots and hyphens (403, `malformed`);
- an allowed name whose DNS answer holds ANY address that is not globally routable (403): loopback, private, link-local
  (the cloud metadata address), carrier-grade NAT, multicast, reserved, the Docker networks, the host machine. It then
  connects to the address it checked, never re-resolving (no rebinding window).
Refusals are logged as (event, host, port, reason) only.
"""
import argparse
import ipaddress
import json
import re
import select
import socket
import socketserver
import sys
import threading

MAX_HEAD = 8192            # a CONNECT head is one short line and a few headers
HEAD_TIMEOUT_S = 10        # a client that does not send its head in 10 s is dropped
CONNECT_TIMEOUT_S = 15
IDLE_TIMEOUT_S = 600       # a tunnel with no traffic either way for 10 min is closed
MAX_CLIENTS = 64           # the task makes a handful of connections; more is a fault, not load

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PORT = re.compile(r"[1-9][0-9]{0,4}")


class Refused(Exception):
    def __init__(self, reason, host="", port=0):
        super().__init__(reason)
        self.reason = reason
        self.host = host
        self.port = port


def _split(authority):
    """(host, port) of `host:port`, both validated for shape; Refused('malformed' | 'ip_literal') otherwise."""
    if not isinstance(authority, str) or len(authority) > 300:
        raise Refused("malformed")
    if authority.startswith("["):
        raise Refused("ip_literal")
    host, sep, port = authority.rpartition(":")
    if not sep or not _PORT.fullmatch(port) or int(port) > 65535:
        raise Refused("malformed")
    host = host.lower()
    if not host or len(host) > 253 or host.endswith("."):
        raise Refused("malformed")
    labels = host.split(".")
    if not all(_LABEL.fullmatch(label) for label in labels):
        if all(re.fullmatch(r"(0x[0-9a-f]*|[0-9a-f]+)", label or "x") for label in labels) and any(
                label[:1].isdigit() for label in labels):
            raise Refused("ip_literal")
        raise Refused("malformed")
    last = labels[-1]
    # A real name ends in an alphabetic top-level label; a numeric or hex last label is an address in some spelling
    # (127.1, 2130706433, 0x7f000001, 0177.0.0.1 all reach 127.0.0.1 through inet_aton).
    if last.isdigit() or re.fullmatch(r"0x[0-9a-f]*", last):
        raise Refused("ip_literal")
    return host, int(port)


def parse_allow(entries):
    """frozenset of (host, 443) from `host:443` strings. ValueError for anything else: other ports, IPs, wildcards,
    an empty list. Port 443 only: the vendors are reached over TLS and nothing else is needed."""
    out = set()
    for entry in entries:
        try:
            host, port = _split(entry)
        except Refused:
            raise ValueError(f"not an allow-list entry: {entry!r}") from None
        if port != 443:
            raise ValueError(f"only port 443 may be allowed: {entry!r}")
        out.add((host, port))
    if not out:
        raise ValueError("the allow-list is empty")
    return frozenset(out)


def check_target(authority, allow):
    """(host, port) when `authority` names an allow-listed target exactly; Refused otherwise."""
    host, port = _split(authority)
    if (host, port) in allow:
        return host, port
    if any(h == host for h, _p in allow):
        raise Refused("port_not_allowed", host, port)
    raise Refused("host_not_allowed", host, port)


def vet_addresses(addrs):
    """The addresses, when every one is globally routable; Refused('non_global_address') when any is not (one bad
    answer refuses the name: the client could be steered to it), Refused('no_address') for none."""
    if not addrs:
        raise Refused("no_address")
    out = []
    for a in addrs:
        try:
            ip = ipaddress.ip_address(a)
        except ValueError:
            raise Refused("non_global_address") from None
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise Refused("non_global_address")
        out.append(str(ip))
    return out


def system_resolver(host, port):
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen = []
    for info in infos:
        addr = info[4][0]
        if addr not in seen:
            seen.append(addr)
    return seen


def system_connector(addr, port, timeout):
    return socket.create_connection((addr, port), timeout=timeout)


def _log_stderr(event):
    sys.stderr.write(json.dumps(event, sort_keys=True) + "\n")
    sys.stderr.flush()


class _Handler(socketserver.BaseRequestHandler):
    def _reply(self, code, text):
        try:
            self.request.sendall(f"HTTP/1.1 {code} {text}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                                 .encode("ascii"))
        except OSError:
            pass

    def _refuse(self, code, text, reason, host="", port=0):
        self.server.log({"event": "refused", "host": host, "port": port, "reason": reason})
        self._reply(code, text)

    def _read_head(self):
        sock = self.request
        sock.settimeout(HEAD_TIMEOUT_S)
        head = b""
        while b"\r\n\r\n" not in head:
            if len(head) > MAX_HEAD:
                return None
            chunk = sock.recv(4096)
            if not chunk:
                return b""
            head += chunk
        if head.index(b"\r\n\r\n") > MAX_HEAD:
            return None
        return head

    def handle(self):
        if not self.server.slots.acquire(blocking=False):
            self._refuse(503, "Busy", "too_many_clients")
            return
        try:
            self._handle()
        finally:
            self.server.slots.release()

    def _handle(self):
        try:
            head = self._read_head()
        except OSError:
            return
        if head is None:
            self._refuse(431, "Request Header Fields Too Large", "head_too_large")
            return
        if not head:
            return
        line = head.split(b"\r\n", 1)[0]
        try:
            text = line.decode("ascii")
        except UnicodeDecodeError:
            self._refuse(400, "Bad Request", "malformed")
            return
        parts = text.split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            self._refuse(400, "Bad Request", "malformed")
            return
        method, authority, _version = parts
        if method != "CONNECT":
            self._refuse(405, "Method Not Allowed", "method_not_allowed")
            return
        try:
            host, port = check_target(authority, self.server.allow)
            addrs = vet_addresses(self.server.resolver(host, port))
        except Refused as r:
            self._refuse(403, "Forbidden", r.reason, r.host, r.port)
            return
        except OSError:
            self._refuse(502, "Bad Gateway", "resolve_failed", host, port)
            return
        upstream = None
        for addr in addrs:
            try:
                upstream = self.server.connector(addr, port, CONNECT_TIMEOUT_S)
                break
            except OSError:
                continue
        if upstream is None:
            self._refuse(502, "Bad Gateway", "connect_failed", host, port)
            return
        with upstream:
            self.server.log({"event": "tunnel", "host": host, "port": port, "reason": ""})
            self._reply_ok()
            self._splice(self.request, upstream)

    def _reply_ok(self):
        self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")

    @staticmethod
    def _splice(a, b):
        a.settimeout(None)
        b.settimeout(None)
        socks = [a, b]
        while True:
            ready, _w, _x = select.select(socks, [], [], IDLE_TIMEOUT_S)
            if not ready:
                return
            for s in ready:
                try:
                    data = s.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                try:
                    (b if s is a else a).sendall(data)
                except OSError:
                    return


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(listen, allow, resolver=None, connector=None, log=None):
    """A ready (bound, not yet serving) proxy. `resolver(host, port) -> [addr]`, `connector(addr, port, timeout) ->
    socket` and `log(event_dict)` are seams for tests; production uses the system's."""
    server = _Server(listen, _Handler)
    server.allow = frozenset(allow)
    server.resolver = resolver or system_resolver
    server.connector = connector or system_connector
    server.log = log or _log_stderr
    server.slots = threading.BoundedSemaphore(MAX_CLIENTS)
    return server


def main(argv=None):
    ap = argparse.ArgumentParser(prog="egress_proxy", description=__doc__.split("\n\n")[0])
    ap.add_argument("--listen", required=True, help="host:port to listen on")
    ap.add_argument("--allow", action="append", required=True, help="host:443 (repeatable)")
    args = ap.parse_args(argv)
    host, _, port = args.listen.rpartition(":")
    try:
        allow = parse_allow(args.allow)
    except ValueError as exc:
        ap.error(str(exc))
    server = make_server((host, int(port)), allow)
    _log_stderr({"event": "ready", "host": "", "port": server.server_address[1], "reason": ""})
    print("egress-proxy ready", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
