"""The allow-list CONNECT proxy of native-harness runs (docs/HYBRID-HARNESS.md §1 step 8). Local sockets only: the
resolver and the upstream connector are fakes, nothing leaves this machine."""
import socket
import threading
import unittest

from cortados_router import egress_proxy as ep

ALLOW = ep.parse_allow(["api2.cursor.sh:443", "agentn.global.api5.cursor.sh:443"])
GLOBAL_IP = "104.18.19.125"


class TestParseAllow(unittest.TestCase):
    def test_entries(self):
        self.assertEqual(ALLOW, frozenset({("api2.cursor.sh", 443), ("agentn.global.api5.cursor.sh", 443)}))

    def test_bad_entries_refused(self):
        for bad in (["api2.cursor.sh"], ["api2.cursor.sh:80"], ["1.2.3.4:443"], ["*.cursor.sh:443"],
                    ["api2.cursor.sh.:443"], [""], ["a b:443"], ["[::1]:443"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ep.parse_allow(bad)

    def test_empty_list_refused(self):
        with self.assertRaises(ValueError):
            ep.parse_allow([])


class TestCheckTarget(unittest.TestCase):
    def refused(self, authority, reason):
        with self.assertRaises(ep.Refused) as cm:
            ep.check_target(authority, ALLOW)
        self.assertEqual(cm.exception.reason, reason, authority)

    def test_allowed(self):
        self.assertEqual(ep.check_target("api2.cursor.sh:443", ALLOW), ("api2.cursor.sh", 443))
        self.assertEqual(ep.check_target("API2.Cursor.SH:443", ALLOW), ("api2.cursor.sh", 443))

    def test_other_hosts(self):
        for a in ("example.com:443", "github.com:443", "api.github.com:443", "host.docker.internal:443",
                  "api2.cursor.sh.evil.com:443", "evilapi2.cursor.sh:443", "cursor.sh:443", "localhost:443",
                  "api3.cursor.sh:443"):
            self.refused(a, "host_not_allowed")

    def test_other_ports(self):
        for a in ("api2.cursor.sh:80", "api2.cursor.sh:8443", "api2.cursor.sh:22", "api2.cursor.sh:0",
                  "api2.cursor.sh:65536", "api2.cursor.sh:0443", "api2.cursor.sh:+443"):
            self.refused(a, "port_not_allowed" if a.endswith((":80", ":8443", ":22")) else "malformed")

    def test_ip_literals(self):
        for a in ("104.18.19.125:443", "127.0.0.1:443", "2130706433:443", "0x7f000001:443", "0177.0.0.1:443",
                  "127.1:443", "[::1]:443", "[::ffff:127.0.0.1]:443", "[2606:4700::1]:443", "169.254.169.254:443",
                  "0:443", "10.77.0.1:443"):
            self.refused(a, "ip_literal")

    def test_malformed(self):
        for a in ("api2.cursor.sh", "api2.cursor.sh:", ":443", "user@api2.cursor.sh:443", "api2%2ecursor.sh:443",
                  "api2.cursor.sh.:443", "api2.cursor.sh:443/x", "http://api2.cursor.sh:443", "api2..cursor.sh:443",
                  "api2.cursor.sh\x00.x:443", "api2.cursor.sh :443", "a" * 300 + ":443", "-a.cursor.sh:443",
                  "api2_cursor.sh:443"):
            self.refused(a, "malformed")


class TestVetAddresses(unittest.TestCase):
    def test_global_ok(self):
        self.assertEqual(ep.vet_addresses([GLOBAL_IP]), [GLOBAL_IP])

    def test_inward_refused(self):
        for addrs in (["127.0.0.1"], ["10.77.0.2"], ["192.168.65.254"], ["172.17.0.1"], ["169.254.169.254"],
                      ["100.64.0.1"], ["::1"], ["fe80::1"], ["fd00::1"], ["0.0.0.0"], ["224.0.0.1"],
                      [GLOBAL_IP, "127.0.0.1"], ["::ffff:127.0.0.1"], []):
            with self.subTest(addrs=addrs), self.assertRaises(ep.Refused) as cm:
                ep.vet_addresses(addrs)
            self.assertEqual(cm.exception.reason, "non_global_address" if addrs else "no_address")


class _Echo:
    """A local upstream: echoes what it gets, so a tunnel can be seen working end to end."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            def serve(c=c):
                with c:
                    while True:
                        d = c.recv(4096)
                        if not d:
                            return
                        c.sendall(d)
            threading.Thread(target=serve, daemon=True).start()

    def close(self):
        self.sock.close()


class TestProxyServer(unittest.TestCase):
    def setUp(self):
        self.echo = _Echo()
        self.addCleanup(self.echo.close)
        self.answers = {"api2.cursor.sh": [GLOBAL_IP]}
        self.resolved = []
        self.connected = []
        self.refusals = []

        def resolver(host, port):
            self.resolved.append((host, port))
            return list(self.answers.get(host, []))

        def connector(addr, port, timeout):
            self.connected.append((addr, port))
            return socket.create_connection(("127.0.0.1", self.echo.port), timeout=timeout)

        self.server = ep.make_server(("127.0.0.1", 0), ALLOW, resolver=resolver, connector=connector,
                                     log=lambda event: self.refusals.append(event))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def request(self, raw: bytes):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall(raw)
        head = b""
        while b"\r\n\r\n" not in head:
            d = s.recv(4096)
            if not d:
                break
            head += d
        return s, head

    def status(self, raw: bytes) -> int:
        s, head = self.request(raw)
        s.close()
        return int(head.split(b" ")[1]) if head else 0

    def test_tunnel_to_allowed_host(self):
        s, head = self.request(b"CONNECT api2.cursor.sh:443 HTTP/1.1\r\nHost: api2.cursor.sh:443\r\n\r\n")
        with s:
            self.assertTrue(head.startswith(b"HTTP/1.1 200"), head)
            s.sendall(b"tls-bytes")
            self.assertEqual(s.recv(100), b"tls-bytes")
        self.assertEqual(self.connected, [(GLOBAL_IP, 443)])     # the checked address, never a re-resolution

    def test_refusals(self):
        cases = [
            (b"CONNECT example.com:443 HTTP/1.1\r\n\r\n", 403),
            (b"CONNECT github.com:443 HTTP/1.1\r\n\r\n", 403),
            (b"CONNECT host.docker.internal:8432 HTTP/1.1\r\n\r\n", 403),
            (b"CONNECT api2.cursor.sh:80 HTTP/1.1\r\n\r\n", 403),
            (b"CONNECT 104.18.19.125:443 HTTP/1.1\r\n\r\n", 403),
            (b"CONNECT [::1]:443 HTTP/1.1\r\n\r\n", 403),
            (b"GET http://api2.cursor.sh/ HTTP/1.1\r\nHost: api2.cursor.sh\r\n\r\n", 405),
            (b"GET http://example.com/redirect HTTP/1.1\r\n\r\n", 405),
            (b"POST / HTTP/1.1\r\nHost: api2.cursor.sh\r\n\r\n", 405),
            (b"CONNECT api2.cursor.sh:443\r\n\r\n", 400),
            (b"garbage\r\n\r\n", 400),
        ]
        for raw, code in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.status(raw), code)
        self.assertEqual(self.connected, [])
        self.assertTrue(all(set(e) <= {"event", "host", "port", "reason"} for e in self.refusals))

    def test_dns_pointing_inward_refused(self):
        for answer in (["127.0.0.1"], ["192.168.65.254"], ["10.77.0.2"], [GLOBAL_IP, "172.17.0.1"], ["::1"], []):
            self.answers["api2.cursor.sh"] = answer
            with self.subTest(answer=answer):
                self.assertEqual(self.status(b"CONNECT api2.cursor.sh:443 HTTP/1.1\r\n\r\n"), 403)
        self.assertEqual(self.connected, [])

    def test_oversized_head_refused(self):
        raw = b"CONNECT api2.cursor.sh:443 HTTP/1.1\r\n" + b"X: " + b"a" * 20000 + b"\r\n\r\n"
        self.assertIn(self.status(raw), (400, 431))
        self.assertEqual(self.connected, [])

    def test_refusal_log_has_no_request_text(self):
        self.status(b"CONNECT example.com:443 HTTP/1.1\r\nAuthorization: secret-value\r\n\r\n")
        self.assertTrue(self.refusals)
        self.assertNotIn("secret-value", repr(self.refusals))

    def test_upstream_failure_is_502(self):
        def failing(addr, port, timeout):
            raise OSError("unreachable")
        self.server.connector = failing
        self.assertEqual(self.status(b"CONNECT api2.cursor.sh:443 HTTP/1.1\r\n\r\n"), 502)


class TestMain(unittest.TestCase):
    def test_requires_allow_list(self):
        with self.assertRaises(SystemExit):
            ep.main(["--listen", "127.0.0.1:0"])

    def test_no_learn_mode(self):
        with self.assertRaises(SystemExit):
            ep.main(["--listen", "127.0.0.1:0", "--allow", "api2.cursor.sh:443", "--learn"])

    def test_standalone_source(self):
        # The proxy runs as `python3 -I -c <source>` in a container: it may import only the standard library.
        import ast
        with open(ep.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
            a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertFalse({m for m in mods if m and m.split(".")[0] == "cortados_router"})


if __name__ == "__main__":
    unittest.main()
