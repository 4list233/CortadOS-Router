"""Socket boundary exam, fakes and local socketpairs only."""
import errno
import json
import os
import shutil
import socket
import stat
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from cortados_router.broker import paths
from cortados_router.broker.sockets import (SocketServer, SocketError, peer_uid,
    check_directory, decode_json, tailnet_ip, validate_request)


class SocketTests(unittest.TestCase):
    def exchange(self, payload, uid=20, kind="mint", lookup=None, delay=False):
        left, right = socket.socketpair()
        seen = []
        server = SocketServer("/unused/" + kind + ".sock", kind, 20, 30, 40,
            {op: lambda request: seen.append(request) or {"ok": True}
             for op in ("health", "pending", "mint", "secret_set")},
            peer_uid_fn=lookup or (lambda conn: uid), timeout_s=.08, max_bytes=256)
        thread = threading.Thread(target=server.handle_connection, args=(left,))
        # Queue bytes before the server can immediately refuse/close on uid.
        if payload:
            right.sendall(payload)
        if not delay:
            right.shutdown(socket.SHUT_WR)
        thread.start()
        try:
            if delay:
                time.sleep(.12)
            result = right.recv(4096)
        finally:
            right.close()
            thread.join(2)
            left.close()
        self.assertFalse(thread.is_alive())
        return json.loads(result), seen

    def test_health(self):
        result, seen = self.exchange(b'{"op":"health"}\n')
        self.assertTrue(result["ok"])
        self.assertEqual(len(seen), 1)

    def test_child_socket_boundary(self):
        for kind in ("mint", "owner"):
            for uid in (10, 30):
                result, seen = self.exchange(b'{"op":"health"}\n', uid=uid, kind=kind)
                self.assertEqual(result["reason"], "peer_uid_refused")
                self.assertFalse(seen)

    def test_closed_ops_and_fields(self):
        for kind, op in (("mint", "approve"), ("mint", "secret_set"), ("owner", "mint"),
                         ("owner", "health"), ("mint", "unknown")):
            result, seen = self.exchange(json.dumps({"op": op}).encode()+b"\n", kind=kind)
            self.assertFalse(result["ok"])
            self.assertFalse(seen)
        result, seen = self.exchange(b'{"op":"health","token":"CANARY"}\n')
        self.assertFalse(seen)
        self.assertNotIn("CANARY", str(result))

    def test_invalid_json_before_dispatch(self):
        for payload in (b'{"op":"health","op":"mint"}\n', b'{"op":',
                        b'\xff\n', b"["*70+b"0"+b"]"*70+b"\n",
                        b'{"op":"health"}\n{"op":"health"}\n', b"x"*300+b"\n",
                        b'{"op":"mint","expires_at":NaN}\n'):
            with self.subTest(payload=payload):
                result, seen = self.exchange(payload)
                self.assertFalse(result["ok"])
                self.assertFalse(seen)

    def test_slow_client(self):
        result, seen = self.exchange(b"{", delay=True)
        self.assertFalse(result["ok"])
        self.assertFalse(seen)

    def test_peer_lookup_failure(self):
        def broken(conn):
            raise OSError("CANARY")
        result, seen = self.exchange(b'{"op":"health"}\n', lookup=broken)
        self.assertEqual(result["reason"], "peer_uid_refused")
        self.assertNotIn("CANARY", str(result))
        self.assertFalse(seen)

    def test_real_peer_uid(self):
        a, b = socket.socketpair()
        try:
            self.assertEqual(peer_uid(a), os.getuid())
        finally:
            a.close()
            b.close()

    def test_socket_directory_access(self):
        # POSIX access simulation: only the broker may write; only the selected
        # socket's group may traverse. Separate groups cannot traverse each other.
        nodes = {"/": (0, 0, 0o755), "/run": (0, 0, 0o755),
                 "/run/mint": (30, 40, 0o750), "/run/owner": (30, 50, 0o750)}
        def lstat(path):
            uid, gid, mode = nodes[path]
            return types.SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=stat.S_IFDIR|mode)
        check_directory("/run/mint", 30, 40, lstat=lstat)
        check_directory("/run/owner", 30, 50, lstat=lstat)
        def can_traverse(path, uid, groups):
            for part in ("/run", path):
                owner, group, mode = nodes[part]
                shift = 6 if uid == owner else 3 if group in groups else 0
                if not ((mode >> shift) & 1):
                    return False
            return True
        self.assertTrue(can_traverse("/run/mint", 20, {40}))
        self.assertFalse(can_traverse("/run/owner", 20, {40}))
        self.assertFalse(can_traverse("/run/mint", 10, {50}))
        for mode in (0o770, 0o755, 0o700):
            nodes["/run/mint"] = (30, 40, mode)
            with self.assertRaises(SocketError):
                check_directory("/run/mint", 30, 40, lstat=lstat)

    def test_all_owner_operations_and_secret_frame(self):
        from cortados_router.broker.sockets import OWNER_SCHEMA, validate_request
        for op, (required, optional) in OWNER_SCHEMA.items():
            request = dict({"op":op}, **{name:"test-id" for name in required})
            self.assertEqual(validate_request(request, "owner"), request)
            with self.assertRaises(SocketError):
                validate_request(dict(request, unexpected="CANARY"), "owner")
        left, right = socket.socketpair()
        seen = []
        server = SocketServer("/unused/owner.sock", "owner", 20, 30, 50,
            {"secret_set":lambda request, secret:seen.append((request,secret)) or {"ok":True}},
            peer_uid_fn=lambda c:20)
        right.sendall(b'{"op":"secret_set","name":"service/key"}\n"SECRET_CANARY"\n')
        right.shutdown(socket.SHUT_WR)
        thread = threading.Thread(target=server.handle_connection,args=(left,))
        thread.start()
        response = right.recv(4096)
        right.close()
        thread.join(2)
        self.assertNotIn(b"SECRET_CANARY", response)
        self.assertEqual(seen, [({"op":"secret_set","name":"service/key"},"SECRET_CANARY")])

    def test_response_too_large_says_so(self):
        """F3: the owner learns why, not a generic handler failure."""
        server = SocketServer("/unused", "owner", 7, 0, 0, {"pending": lambda r: {"asks": "x" * 300}},
                                      peer_uid_fn=lambda c: 7, max_bytes=256)
        a, b = socket.socketpair()
        with a:
            a.sendall(b'{"op":"pending"}\n')
            server.handle_connection(b)
            self.assertEqual(json.loads(a.recv(4096)), {"ok": False, "reason": "response_too_large"})

    def test_handler_exception_is_fixed(self):
        left, right = socket.socketpair()
        def fail(request):
            raise RuntimeError("SECRET_CANARY")
        server = SocketServer("/unused/mint.sock", "mint", 20, 30, 40,
                              {"health":fail}, peer_uid_fn=lambda c:20)
        right.sendall(b'{"op":"health"}\n')
        right.shutdown(socket.SHUT_WR)
        thread = threading.Thread(target=server.handle_connection,args=(left,))
        thread.start()
        result = right.recv(4096)
        right.close()
        thread.join(2)
        self.assertEqual(json.loads(result)["reason"], "handler_failed")
        self.assertNotIn(b"SECRET_CANARY", result)

    def test_socket_directory_symlink_owner_group_and_parent(self):
        nodes = {"/": (0,0,stat.S_IFDIR|0o755),
                 "/run": (0,0,stat.S_IFDIR|0o755),
                 "/run/mint": (30,40,stat.S_IFDIR|0o750)}
        def lstat(path):
            uid,gid,mode = nodes[path]
            return types.SimpleNamespace(st_uid=uid,st_gid=gid,st_mode=mode)
        for node in ((30,40,stat.S_IFLNK|0o750),
                     (10,40,stat.S_IFDIR|0o750),
                     (30,50,stat.S_IFDIR|0o750)):
            nodes["/run/mint"] = node
            with self.assertRaises(SocketError):
                check_directory("/run/mint",30,40,lstat=lstat)
        nodes["/run/mint"] = (30,40,stat.S_IFDIR|0o750)
        nodes["/run"] = (0,0,stat.S_IFDIR|0o777)
        with self.assertRaises(SocketError):
            check_directory("/run/mint",30,40,lstat=lstat)

    def test_decode_redaction(self):
        with self.assertRaises(SocketError) as caught:
            decode_json(b'{"secret": "CANARY"')
        self.assertNotIn("CANARY", str(caught.exception))


class RoundSixDirectories(unittest.TestCase):
    """4.3: one socket per directory, one group per directory, checked at start and while serving."""

    def test_production_layout_is_accepted(self):
        """macOS: /var is root's symlink and /private/var/run is 0775 root:daemon. Nothing else may be loose."""
        ifdir, iflnk = stat.S_IFDIR, stat.S_IFLNK
        for kind, spec in paths.SOCKETS.items():
            good = {"/": (0, 0, ifdir | 0o755), "/private": (0, 0, ifdir | 0o755), "/private/var": (0, 0, ifdir | 0o755),
                    "/var": (0, 0, iflnk | 0o755), "/var/run": (0, 1, ifdir | 0o775), spec.directory: (30, 40, ifdir | 0o750)}

            def check(change=(), entries=()):
                nodes = dict(good, **dict(change))

                def lstat(path):
                    uid, gid, mode = nodes[path]
                    return types.SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=mode)
                check_directory(spec.directory, 30, 40, entry=spec.name, lstat=lstat, listdir=lambda _p: list(entries))
            with self.subTest(kind):
                check()
                check(entries=[spec.name])
                for bad in ({"/var": (501, 0, iflnk | 0o755)}, {"/var/run": (0, 20, ifdir | 0o775)},
                            {"/var/run": (0, 1, ifdir | 0o777)}, {"/var/run": (501, 1, ifdir | 0o775)},
                            {"/private/var": (0, 1, ifdir | 0o775)}, {"/var/run": (0, 1, iflnk | 0o775)}):
                    with self.subTest(bad), self.assertRaises(SocketError) as caught:
                        check(bad)
                    self.assertEqual(str(caught.exception), "socket_dir_invalid:" + spec.directory)
                for entries in (["other.sock"], [spec.name, "other.sock"], [spec.name, "file"]):
                    with self.subTest(entries), self.assertRaises(SocketError):
                        check(entries=entries)

    def test_principals_reach_only_their_own_directories(self):
        groups = {"cortadosrunner": {"cortadosmint"}, "cortadosadmin": {"cortadosadmin"}, "owner": {"cortadossubmit"},
                  "cortadosbroker": {"cortadosbroker", "cortadosghread"}, "task": set()}
        reach = {who: {kind for kind, s in paths.SOCKETS.items() if s.owner == who or s.group in mine}
                 for who, mine in groups.items()}
        self.assertEqual(reach, {"cortadosrunner": {"mint", "start"}, "cortadosadmin": {"owner"},
                                 "owner": {"start", "gh_read"}, "task": set(),
                                 "cortadosbroker": {"mint", "owner", "gh_read", "checkpoint"}})

    def live(self, *names):
        """Servers on one real 0750 directory inside a throwaway temp dir."""
        root = os.path.realpath(tempfile.mkdtemp(prefix="cb-"))
        self.addCleanup(shutil.rmtree, root, True)
        directory = os.path.join(root, "d")
        os.mkdir(directory)
        os.chmod(directory, 0o750)
        gid = os.stat(directory).st_gid
        made = [SocketServer(os.path.join(directory, n), "mint", os.getuid(), os.getuid(), gid,
                             {"health": lambda r: {"ok": True}}) for n in names]
        for server in made:
            self.addCleanup(server.close)
        return made

    def ask(self, path):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
            c.settimeout(5)
            c.connect(path)
            c.sendall(b'{"op":"health"}\n')
            return json.loads(c.recv(4096))

    def test_two_sockets_never_share_a_directory(self):
        first, second = self.live("mint.sock", "owner.sock")
        first.bind()
        with self.assertRaisesRegex(SocketError, "socket_dir_invalid:"):
            second.bind()

    def test_bind_needs_no_group_membership(self):
        """The broker is in neither client group, so it may not chown to one; the directory's group is inherited."""
        server, = self.live("mint.sock")
        with mock.patch("cortados_router.broker.sockets.os.chown", side_effect=PermissionError(errno.EPERM, "x")):
            server.bind()
        self.assertEqual(stat.S_IMODE(os.lstat(server.path).st_mode), 0o660)

    def test_rebinds_after_a_crash_but_never_over_a_live_daemon(self):
        server, = self.live("mint.sock")
        server.bind()
        again = SocketServer(server.path, "mint", os.getuid(), os.getuid(), server.group_gid,
                             {"health": lambda r: {"ok": 2}})
        self.addCleanup(again.close)
        with self.assertRaisesRegex(SocketError, "socket_bind_failed"):
            again.bind()
        self.assertTrue(os.path.exists(server.path))
        # a crash: the kernel closes every descriptor and the socket file stays behind
        server.listener.close()
        os.close(server._dir_fd)
        server.listener = server._dir_fd = server._inode = None
        self.assertTrue(os.path.exists(server.path))
        again.bind()
        thread = threading.Thread(target=again.serve_forever)
        thread.start()
        try:
            self.assertEqual(self.ask(again.path), {"ok": 2})
        finally:
            again.close()
            thread.join(5)
        self.assertFalse(os.path.exists(server.path))

    def test_a_planted_file_is_not_taken_for_a_stale_socket(self):
        server, = self.live("mint.sock")
        with open(server.path, "w") as f:
            f.write("keep")
        with self.assertRaises(SocketError):
            server.bind()
        with open(server.path) as f:
            self.assertEqual(f.read(), "keep")

    def test_entry_appearing_while_serving_stops_the_listener(self):
        server, = self.live("mint.sock")
        server.bind()
        errors = []

        def run():
            try:
                server.serve_forever()
            except SocketError as exc:
                errors.append(str(exc))
        thread = threading.Thread(target=run)
        thread.start()
        try:
            self.assertEqual(self.ask(server.path), {"ok": True})
            with open(os.path.join(os.path.dirname(server.path), "planted"), "w"):
                pass
            thread.join(5)
            self.assertFalse(thread.is_alive())
        finally:
            server.close()
            thread.join(5)
        self.assertEqual(errors, ["socket_dir_invalid:" + os.path.dirname(server.path)])
        with self.assertRaises(OSError):
            self.ask(server.path)

    def test_production_sockets_are_refused_under_unittest(self):
        for spec in paths.SOCKETS.values():
            for prefix in ("", "/private"):
                path = prefix + spec.directory + "/" + spec.name
                server = SocketServer(path, "mint", 1, 1, 1, {}, directory_check=lambda *a, **k: None)
                with self.subTest(path), self.assertRaises(paths.PathsError):
                    server.bind()


class RoundSixRequests(unittest.TestCase):
    def test_mint_names_the_listener_and_the_peer(self):
        base = {"op": "mint", "task_id": "t", "tier": "owner-unattended", "servers": ["a"], "expires_at": 9,
                "origin": "x", "listener": "relay"}
        validate_request(base, "mint")
        validate_request(dict(base, listener="tailnet", peer_ip="100.101.102.103"), "mint")
        validate_request(dict(base, listener="tailnet", peer_ip="fd7a:115c:a1e0::1"), "mint")
        for change, reason in (({"listener": "loopback"}, "request_invalid"), ({"listener": "tailnet"}, "peer_ip_invalid"),
                               ({"peer_ip": "100.101.102.103"}, "peer_ip_invalid"),
                               ({"listener": "tailnet", "peer_ip": "192.168.1.5"}, "peer_ip_invalid"),
                               ({"token": "CANARY"}, "unknown_field")):
            with self.subTest(change), self.assertRaises(SocketError) as caught:
                validate_request(dict(base, **change), "mint")
            self.assertEqual(str(caught.exception), reason)
        del base["listener"]
        with self.assertRaises(SocketError):
            validate_request(base, "mint")

    def test_tailnet_addresses(self):
        for good in ("100.64.0.0", "100.127.255.255", "fd7a:115c:a1e0::1"):
            self.assertEqual(tailnet_ip(good), good)
        for bad in ("100.63.255.255", "100.128.0.0", "0.0.0.0", "::", "[::]", "", "localhost", "air.tail1234.ts.net",
                    "127.0.0.1", "fe80::1", "8.8.8.8", "::ffff:100.64.0.1", "fd7a:115c:a1e0::1%en0", "100.64.0.1/32",
                    "FD7A:115C:A1E0::1", " 100.64.0.1", None, 1681915904):
            with self.subTest(bad):
                self.assertIsNone(tailnet_ip(bad))

    def test_no_secret_release(self):
        """8.5, the socket part: no operation that could return a stored value exists on any socket."""
        for kind in ("mint", "owner", "gh_read"):
            for op in ("secret_get", "env_release", "secret_export", "secret_show"):
                with self.subTest(kind=kind, op=op), self.assertRaises(SocketError) as caught:
                    validate_request({"op": op, "name": "fake/key"}, kind)
                self.assertEqual(str(caught.exception), "unknown_op")
        self.assertEqual(validate_request({"op": "audit_verify"}, "owner"), {"op": "audit_verify"})
