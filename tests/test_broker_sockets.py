"""Socket boundary exam, fakes and local socketpairs only."""
import json
import os
import socket
import stat
import threading
import time
import types
import unittest
from cortados_router.broker.sockets import (SocketServer, SocketError, peer_uid,
    check_directory, decode_json)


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
