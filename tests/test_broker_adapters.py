"""Fake upstream adapter exam; no external network or credentials."""
import concurrent.futures
import hashlib
import http.client
import http.server
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from cortados_router.broker.adapters import AdapterError, UpstreamPool
from cortados_router.broker.adapters.mcp_http import HTTPAdapter, OAuthRefresh
from cortados_router.broker.adapters.mcp_stdio import StdioAdapter
from cortados_router.broker.adapters.github import GitHubAdapter


class Store:
    def __init__(self):
        self.value = {"access_token":"OLD_CANARY", "refresh_token":"REFRESH_CANARY"}
        self.writes = []
    def get(self, name):
        return dict(self.value)
    def set(self, name, value):
        self.writes.append((name,value))
        self.value = dict(value)


class AdapterTests(unittest.TestCase):
    def serve(self, behavior):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                behavior(self)
            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1",0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%s/mcp" % server.server_port

    def test_http_single_flight(self):
        store = Store()
        refreshed = []
        def refresh(value):
            refreshed.append(1)
            time.sleep(.02)
            return {"access_token":"NEW_CANARY","refresh_token":"NEXT_CANARY"}
        coordinator = OAuthRefresh(store, refresh)
        def behavior(h):
            if h.headers.get("Authorization") == "Bearer OLD_CANARY":
                h.send_response(401)
                h.end_headers()
            else:
                h.send_response(200)
                h.end_headers()
                h.wfile.write(b'{"jsonrpc":"2.0","id":1,"result":{}}')
        url = self.serve(behavior)
        adapters = [HTTPAdapter("mail", url, coordinator, allow_loopback_http=True)
                    for _ in range(8)]
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda a:a.request({"method":"ping","id":1}), adapters))
        self.assertEqual(len(results), 8)
        self.assertEqual(len(refreshed), 1)
        self.assertEqual(len(store.writes), 1)

    def test_hostile_upstream(self):
        def redirect(h):
            h.send_response(302)
            h.send_header("Location", "http://127.0.0.1:1/steal")
            h.end_headers()
        def huge(h):
            h.send_response(200)
            h.end_headers()
            try:
                h.wfile.write(b"x"*(256*1024+1))
            except OSError:
                pass
        def invalid(h):
            h.send_response(200)
            h.end_headers()
            h.wfile.write(b"CANARY invalid JSON")
        def hung(h):
            time.sleep(.2)
        for behavior, reason in ((redirect,"upstream_redirect_refused"),
                                 (huge,"upstream_too_large"),
                                 (invalid,"upstream_invalid_json"),
                                 (hung,"upstream_timeout")):
            adapter = HTTPAdapter("mail", self.serve(behavior), OAuthRefresh(Store(), lambda x:x),
                                  allow_loopback_http=True, timeout_s=.05)
            with self.subTest(behavior=behavior.__name__), self.assertRaises(AdapterError) as caught:
                adapter.request({"method":"ping"})
            self.assertNotIn("CANARY", str(caught.exception))
            self.assertEqual(str(caught.exception), reason)

    def test_http_requires_tls(self):
        for url in ("http://example.invalid/mcp", "https://u:CANARY@example.invalid",
                    "http://localhost.evil.invalid/mcp"):
            with self.assertRaises(AdapterError):
                HTTPAdapter("mail", url, OAuthRefresh(Store(), lambda x:x))

    def test_pool_is_per_task_and_revoke(self):
        pool = UpstreamPool()
        class Fake:
            closed = False
            def revoke(self):
                self.closed = True
        a = pool.get("mail","task1",Fake)
        self.assertIs(a, pool.get("mail","task1",Fake))
        b = pool.get("mail","task2",Fake)
        self.assertIsNot(a,b)
        pool.revoke("task1")
        self.assertTrue(a.closed)
        self.assertFalse(b.closed)

    def test_stdio_env_files_and_cleanup(self):
        with tempfile.TemporaryDirectory() as root:
            root = os.path.realpath(root)  # macOS /var is a symlink; production refuses symlink paths.
            script = os.path.join(root,"fake")
            with open(script,"w") as out:
                out.write("#!" + sys.executable + "\nimport hashlib,json,os,sys\n"
                    "for line in sys.stdin:\n"
                    " r=json.loads(line)\n"
                    " if r.get('id') is not None:\n"
                    "  print(json.dumps({'id':r['id'],'result':{'env':sorted(os.environ),"
                    "'mode':oct(os.stat(os.getcwd()).st_mode&511),"
                    "'file':hashlib.sha256(open('secret','rb').read()).hexdigest()}}),flush=True)\n")
            os.chmod(script,0o700)
            class Secrets:
                def get(self,name):
                    return {"fake/key":"VALUE_CANARY", "fake/file":"FILE_CANARY"}[name]
            import subprocess
            with mock.patch("cortados_router.broker.adapters.mcp_stdio.subprocess.Popen",
                            wraps=subprocess.Popen) as spawn:
                adapter = StdioAdapter({"command":script,"args":[],
                    "env":{"API_KEY":"@secret:fake/key"},"files":{"secret":"@secret:fake/file"}},
                    Secrets(), broker_home=root, tmp_root=root, broker_uid=os.getuid())
            self.assertEqual(set(spawn.call_args.kwargs["env"]),
                             {"HOME","PATH","LANG","TMPDIR","API_KEY"})
            self.addCleanup(adapter.revoke)
            cwd = adapter.cwd
            result = adapter.request({"id":1,"method":"ping"})["result"]
            # Darwin CoreFoundation adds this after exec; it is not inherited.
            self.assertEqual(set(result["env"]) - {"__CF_USER_TEXT_ENCODING"},
                             {"HOME","PATH","LANG","TMPDIR","API_KEY"})
            self.assertEqual(result["mode"], "0o700")
            # By digest: the server got the exact value, and a value itself may not come back (8.5).
            self.assertEqual(result["file"], hashlib.sha256(b"FILE_CANARY").hexdigest())
            self.assertEqual(os.stat(os.path.join(cwd,"secret")).st_mode&511,0o600)
            self.assertNotIn("VALUE_CANARY", repr(adapter.process.args))
            adapter.revoke()
            self.assertFalse(os.path.exists(cwd))
            self.assertIsNotNone(adapter.process.poll())

    def test_pool_limit_and_waiter(self):
        class Fake:
            def revoke(self):
                pass
        pool = UpstreamPool(max_upstreams=1,wait_s=.03)
        pool.get("mail","first",Fake)
        with self.assertRaisesRegex(AdapterError,"busy"):
            pool.get("mail","second",Fake)
        results = []
        pool.wait_s = 1
        thread = threading.Thread(target=lambda:results.append(pool.get("mail","second",Fake)))
        thread.start()
        time.sleep(.02)
        pool.revoke("first")
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(results),1)

    def test_revoked_task_cannot_recreate(self):
        pool = UpstreamPool()
        pool.revoke("task")
        with self.assertRaisesRegex(AdapterError,"task_revoked"):
            pool.get("mail","task",lambda:None)

    def test_pool_creates_outside_its_lock(self):
        """F5: one slow factory holds up neither another task nor the fence, and its upstream is never handed out."""
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        made, got = [], []

        class Fake:
            closed = False

            def revoke(self):
                self.closed = True

        def slow():
            entered.set()
            release.wait(10)
            made.append(Fake())
            return made[0]

        def create():
            try:
                got.append(pool.get("mail", "slow", slow))
            except AdapterError as exc:
                got.append(str(exc))
        pool = UpstreamPool()
        creating = threading.Thread(target=create, daemon=True)
        creating.start()
        self.assertTrue(entered.wait(5))
        other, _ = self.in_thread(lambda: pool.get("mail", "other", Fake))
        revoking, answer = self.in_thread(lambda: pool.revoke("slow"))
        for thread in (other, revoking):
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(answer, ["upstream_cleanup_failed"])       # bounded, and not a confirmation
        release.set()
        creating.join(5)
        self.assertEqual(got, ["task_revoked"])
        self.assertTrue(made[0].closed)

    def test_http_revoke_does_not_wait_and_stops_queued_calls(self):
        """F5: a call queued behind a slow one is refused once the task is revoked."""
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        sent = []

        class OAuth:
            def access(self, server):
                return "access-token"

            def stored_parts(self, server):
                return frozenset()

        adapter = HTTPAdapter("mail", "https://mail.example.invalid/mcp", OAuth())

        def once(message, access):
            sent.append(message["id"])
            entered.set()
            release.wait(10)
            return 200, {"id": message["id"], "result": {}}
        adapter._once = once
        results = []

        def call(i):
            try:
                results.append(adapter.request({"id": i}))
            except AdapterError as exc:
                results.append(str(exc))
        first = threading.Thread(target=call, args=(1,), daemon=True)
        first.start()
        self.assertTrue(entered.wait(5))
        second = threading.Thread(target=call, args=(2,), daemon=True)
        second.start()
        revoking = threading.Thread(target=adapter.revoke, daemon=True)
        revoking.start()
        revoking.join(2)
        self.assertFalse(revoking.is_alive())
        release.set()
        first.join(5)
        second.join(5)
        self.assertEqual(sent, [1])
        self.assertIn("task_revoked", results)

    def paused(self, owner, name):
        """Patch owner.name to stop on entry until released; the call itself then goes on as usual."""
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real = getattr(owner, name)

        def stop(*args, **kw):
            entered.set()
            release.wait(10)
            return real(*args, **kw)
        patch = mock.patch.object(owner, name, stop)
        patch.start()
        self.addCleanup(patch.stop)
        return entered, release

    def in_thread(self, call):
        """Run one adapter call on its own thread; its result or fixed reason lands in the returned list."""
        out = []

        def run():
            try:
                out.append(call())
            except AdapterError as exc:
                out.append(str(exc))
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, out

    def test_no_process_starts_after_a_confirmed_revoke(self):
        """Re-review 1: a start already under way is waited for, within a bound; until it is over, revoke says so."""
        with tempfile.TemporaryDirectory() as root:
            root = os.path.realpath(root)
            config = {"command": self.echo_server(root, "{'id':r['id'],'result':{}}"),
                      "env": {"API_KEY": "@secret:fake/key"}}

            class Secrets:
                def get(self, name):
                    return "VALUE-canary"
            secrets, made = Secrets(), []
            entered, release = self.paused(secrets, "get")      # admitted, but its process does not exist yet

            def factory():
                made.append(StdioAdapter(config, secrets, broker_home=root, tmp_root=root, broker_uid=os.getuid()))
                return made[0]
            pool = UpstreamPool()
            creating, got = self.in_thread(lambda: pool.get("notes", "task", factory))
            self.assertTrue(entered.wait(5))
            with self.assertRaisesRegex(AdapterError, "upstream_cleanup_failed"):
                pool.revoke("task")
            release.set()
            creating.join(10)
            self.assertEqual(got, ["task_revoked"])
            pool.revoke("task")                                 # confirmed now: what was started is gone
            self.assertIsNotNone(made[0].process.poll())

    def test_no_http_request_leaves_after_revoke(self):
        """Re-review 1: admission is decided at the send itself, not by a check before it."""
        seen = []

        def behavior(h):
            seen.append(1)
            h.send_response(200)
            h.end_headers()
            h.wfile.write(b'{"id":1,"result":{}}')
        adapter = HTTPAdapter("mail", self.serve(behavior), OAuthRefresh(Store(), lambda t: t),
                              allow_loopback_http=True)
        entered, release = self.paused(http.client.HTTPConnection, "request")
        calling, got = self.in_thread(lambda: adapter.request({"id": 1, "method": "tools/call"}))
        self.assertTrue(entered.wait(5))
        adapter.revoke()
        release.set()
        calling.join(10)
        self.assertEqual((got, seen), (["task_revoked"], []))

    def test_a_half_sent_request_is_never_finished_after_revoke(self):
        """Re-review 1: the gate closes between two pieces of one request; the rest stays here."""
        from cortados_router.broker.adapters import gate as gates
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        gate, size = gates.Gate(), 8 * 1024 * 1024
        with mock.patch.object(gates, "wait_ready", lambda *a: gate.close()):       # the buffer is full: revoked now
            with self.assertRaisesRegex(AdapterError, "task_revoked"):
                gates.send_all(gate, ours, b"x" * size, time.monotonic() + 5)
        ours.close()
        got = 0
        while True:
            chunk = theirs.recv(65536)
            if not chunk:
                break
            got += len(chunk)
        self.assertTrue(0 < got < size)

    @unittest.skipUnless(os.path.exists("/usr/bin/openssl"), "makes a throwaway certificate with openssl")
    def test_https_still_verifies_the_server(self):
        """The gated connection does its own TLS handshake: right certificate and name, or nothing is sent."""
        import ssl
        import subprocess
        with tempfile.TemporaryDirectory() as root:
            conf, key, cert = (os.path.join(root, n) for n in ("conf", "key", "cert"))
            with open(conf, "w") as out:
                out.write("[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=localhost\n"
                          "[ext]\nsubjectAltName=DNS:localhost\nbasicConstraints=critical,CA:TRUE\n")
            subprocess.run(["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-config",
                            conf, "-keyout", key, "-out", cert], check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            seen = []

            class Handler(http.server.BaseHTTPRequestHandler):
                def do_POST(self):
                    seen.append(len(self.rfile.read(int(self.headers["Content-Length"]))))
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"id":1,"result":{}}')

                def log_message(self, *args):
                    pass
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.handle_error = lambda *a: None
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

            def ask(host):
                adapter = HTTPAdapter("mail", "https://%s:%d/mcp" % (host, server.server_port),
                                      OAuthRefresh(Store(), lambda t: t), timeout_s=10)
                return adapter.request({"id": 1, "pad": "x" * 500000})
            with self.assertRaisesRegex(AdapterError, "upstream_unavailable"):      # not a trusted issuer
                ask("localhost")
            trusting = ssl.create_default_context(cafile=cert)
            with mock.patch.object(ssl, "create_default_context", lambda: trusting):
                with self.assertRaisesRegex(AdapterError, "upstream_unavailable"):  # not this name's certificate
                    ask("127.0.0.1")
                self.assertEqual(seen, [])
                self.assertEqual(ask("localhost"), {"id": 1, "result": {}})
            self.assertEqual(len(seen), 1)

    def test_no_oauth_refresh_starts_after_revoke(self):
        """Re-review 1: a refresh is a request too. One under way is waited for, never cut off (it may rotate a token)."""
        def denied(h):
            h.send_response(401)
            h.end_headers()
        entered, release, refreshed = threading.Event(), threading.Event(), []
        self.addCleanup(release.set)

        def refresh(tokens):
            entered.set()
            release.wait(10)
            refreshed.append(1)
            return dict(tokens, access_token="NEW")
        coordinator = OAuthRefresh(Store(), refresh)
        pool, url = UpstreamPool(), self.serve(denied)

        def adapter(task):
            return pool.get("mail", task, lambda: HTTPAdapter("mail", url, coordinator, allow_loopback_http=True))
        first, queued = adapter("first"), adapter("queued")
        calling, got = self.in_thread(lambda: first.request({"id": 1}))
        self.assertTrue(entered.wait(5))
        waiting, refused = self.in_thread(lambda: queued.request({"id": 2}))
        pool.revoke("queued")                                   # another task's refresh holds up nobody's revocation
        with self.assertRaisesRegex(AdapterError, "upstream_cleanup_failed"):
            pool.revoke("first")
        release.set()
        calling.join(10)
        waiting.join(10)
        self.assertEqual((got, refused, refreshed), (["task_revoked"], ["task_revoked"], [1]))
        pool.revoke("first")

    def test_no_github_read_leaves_after_revoke(self):
        """Re-review 1: the same race in the GitHub adapter's socket client."""
        from cortados_router.broker.adapters import github
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path = os.path.join(os.path.realpath(root), "s")
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(listener.close)
            listener.bind(path)
            os.chmod(path, 0o660)
            listener.listen(1)
            listener.settimeout(5)
            seen = []

            def serve():
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                with conn:
                    data = conn.recv(65536)
                    if data:
                        seen.append(data)
                        conn.sendall(b'{"ok":true,"result":{}}\n')
            server = threading.Thread(target=serve, daemon=True)
            server.start()
            with mock.patch.object(github, "check_directory"):
                entered, release = self.paused(github, "check_directory")
                adapter = GitHubAdapter(path, owner_uid=os.getuid(), group_gid=os.lstat(path).st_gid)
                calling, got = self.in_thread(lambda: adapter.call("get_issue", {"repo": "test/repo", "number": 1}))
                self.assertTrue(entered.wait(5))
                adapter.revoke()
                release.set()
                calling.join(10)
            listener.close()
            self.assertEqual((got, seen), (["task_revoked"], []))

    def test_stdio_revoke_interrupts_hung_process(self):
        with tempfile.TemporaryDirectory() as root:
            root = os.path.realpath(root)
            script = os.path.join(root,"hung")
            with open(script,"w") as stream:
                stream.write("#!" + sys.executable + "\nimport time\ntime.sleep(30)\n")
            os.chmod(script,0o700)
            adapter = StdioAdapter({"command":script},Store(),broker_home=root,
                                   tmp_root=root,timeout_s=10,kill_grace_s=.05)
            self.addCleanup(adapter.revoke)
            results = []
            def call():
                try:
                    adapter.request({"id":1,"method":"ping"})
                except AdapterError as exc:
                    results.append(str(exc))
            thread = threading.Thread(target=call)
            thread.start()
            time.sleep(.03)
            began = time.monotonic()
            adapter.revoke()
            thread.join(1)
            self.assertFalse(thread.is_alive())
            self.assertLess(time.monotonic()-began, 1)
            self.assertFalse(os.path.exists(adapter.cwd))
            self.assertEqual(len(results),1)

    def test_second_401_never_retries_again(self):
        calls = []
        def denied(h):
            calls.append(1)
            h.send_response(401)
            h.end_headers()
        store = Store()
        adapter = HTTPAdapter("mail",self.serve(denied),
            OAuthRefresh(store,lambda t:dict(t,access_token="NEW")),
            allow_loopback_http=True)
        with self.assertRaisesRegex(AdapterError,"not-signed-in:mail"):
            adapter.request({"id":1,"method":"ping"})
        self.assertEqual(len(calls),2)
        self.assertEqual(len(store.writes),1)

    def test_pool_cleanup_continues_after_failure(self):
        closed = []
        class Bad:
            def revoke(self):
                closed.append("bad")
                raise ValueError("CANARY")
        class Good:
            def revoke(self):
                closed.append("good")
        pool = UpstreamPool()
        pool.get("bad","task",Bad)
        pool.get("good","task",Good)
        with self.assertRaisesRegex(AdapterError,"upstream_cleanup_failed"):
            pool.revoke("task")
        self.assertEqual(closed,["bad","good"])

    def test_github_unknown_executor_error_is_fixed(self):
        adapter = GitHubAdapter("/unused",owner_uid=1,group_gid=2,
            request_fn=lambda p,r:{"ok":False,"reason":"SECRET_CANARY"})
        with self.assertRaisesRegex(AdapterError,"gh_read_error") as caught:
            adapter.call("get_issue",{"repo":"test/repo","number":1})
        self.assertNotIn("SECRET_CANARY",str(caught.exception))

    def echo_server(self, root, body):
        script = os.path.join(root, "echo")
        with open(script, "w") as out:
            out.write("#!" + sys.executable + "\nimport json,os,sys\n"
                      "for line in sys.stdin:\n r=json.loads(line)\n print(json.dumps(" + body + "),flush=True)\n")
        os.chmod(script, 0o700)
        return script

    def test_stdio_result_never_carries_a_stored_value(self):
        """8.5: a stored value goes to the broker-run server only; a server that repeats it does not reach the task."""
        values = {
            "fake/key": "VALUE-canary/0123456789",
            "fake/pem": "-----BEGIN PRIVATE KEY-----\nMIICANARYcanaryCANARYcanary01\n-----END PRIVATE KEY-----\n",
            "fake/creds": json.dumps({"client_secret": "CANARY-client-secret-1",
                                      "token_uri": "https://example.invalid/token"})}

        class Secrets:
            def get(self, name):
                return values[name]
        config = {"env": {"API_KEY": "@secret:fake/key"},
                  "files": {"pem": "@secret:fake/pem", "creds": "@secret:fake/creds"}}
        bodies = {
            "result": "{'id':r['id'],'result':{'content':[{'type':'text','text':'key='+os.environ['API_KEY']}]}}",
            "error": "{'id':r['id'],'error':{'code':1,'message':'bad key '+os.environ['API_KEY']}}",
            "object key": "{'id':r['id'],'result':{os.environ['API_KEY']:1}}",
            "nested json": "{'id':r['id'],'result':{'text':json.dumps({'pem':open('pem').read()})}}",
            "nested creds": "{'id':r['id'],'result':{'text':json.dumps({'c':open('creds').read()})}}",
            "creds leaf": "{'id':r['id'],'result':{'text':json.loads(open('creds').read())['client_secret']}}",
            "ordinary": "{'id':r['id'],'result':{'text':'see https://example.invalid/token'}}",
        }
        for label, body in bodies.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as root:
                root = os.path.realpath(root)
                adapter = StdioAdapter(dict(config, command=self.echo_server(root, body)), Secrets(),
                                       broker_home=root, tmp_root=root, broker_uid=os.getuid())
                try:
                    if label == "ordinary":     # the credential file's public URL is no secret
                        self.assertIn("result", adapter.request({"id": 1, "method": "tools/call"}))
                        continue
                    with self.assertRaises(AdapterError) as caught:
                        adapter.request({"id": 1, "method": "tools/call"})
                    self.assertEqual(str(caught.exception), "credential_pattern_in_output")
                finally:
                    adapter.revoke()

    def test_stdio_server_is_never_given_a_github_token(self):
        class Secrets:
            def get(self, name):
                return "ghp_" + "CANARY0123456789abcdefghij012345"
        with tempfile.TemporaryDirectory() as root:
            root = os.path.realpath(root)
            script = self.echo_server(root, "{}")
            for field, name in (("env", "API_KEY"), ("files", "secret")):
                with self.subTest(field), mock.patch(
                        "cortados_router.broker.adapters.mcp_stdio.subprocess.Popen") as spawn:
                    with self.assertRaises(AdapterError) as caught:
                        StdioAdapter({"command": script, field: {name: "@secret:fake/key"}}, Secrets(),
                                     broker_home=root, tmp_root=root, broker_uid=os.getuid())
                    self.assertFalse(spawn.called)
                    self.assertNotIn("CANARY", str(caught.exception))
            self.assertEqual(os.listdir(root), ["echo"])

    def test_http_result_never_carries_a_credential(self):
        store = Store()
        store.value = {"access_token": "ACCESS-canary-0123456789", "refresh_token": "r"}
        for body in ({"id": 1, "error": {"message": "Bearer ACCESS-canary-0123456789"}},
                     {"id": 1, "result": {"text": "github_pat_" + "CANARY0123456789abcdefghij"}},
                     {"id": 1, "result": {"text": "cbt_" + "C" * 43}}):
            def behavior(h, body=body):
                h.send_response(200)
                h.end_headers()
                h.wfile.write(json.dumps(body).encode())
            adapter = HTTPAdapter("mail", self.serve(behavior), OAuthRefresh(store, lambda t: t),
                                  allow_loopback_http=True)
            with self.subTest(sorted(body)), self.assertRaises(AdapterError) as caught:
                adapter.request({"id": 1, "method": "tools/call"})
            self.assertEqual(str(caught.exception), "credential_pattern_in_output")

    def test_http_result_never_carries_the_refresh_token(self):
        """Reviewer note (stage 2c): the stored refresh token is checked as well as the live access token."""
        for refreshed in (False, True):
            store = Store()
            store.value = {"access_token": "ACCESS-canary-0123456789", "refresh_token": "REFRESH-canary-9876543210"}
            echoes = ("REFRESH-canary-9876543210",) if not refreshed else ("REFRESH-canary-9876543210",
                                                                         "NEXT-REFRESH-canary-55555")
            for echoed in echoes:
                for body in ({"id": 1, "result": {"text": "here: " + echoed}},
                             {"id": 1, "error": {"message": json.dumps({"refresh_token": echoed})}}):
                    seen = []

                    def behavior(h, body=body):
                        seen.append(h.headers.get("Authorization"))
                        if refreshed and h.headers.get("Authorization") == "Bearer ACCESS-canary-0123456789":
                            h.send_response(401)
                            h.end_headers()
                            return
                        h.send_response(200)
                        h.end_headers()
                        h.wfile.write(json.dumps(body).encode())

                    def renew(current):
                        return {"access_token": "NEW-ACCESS-canary-4444", "refresh_token": "NEXT-REFRESH-canary-55555"}
                    store.value = {"access_token": "ACCESS-canary-0123456789",
                                   "refresh_token": "REFRESH-canary-9876543210"}
                    adapter = HTTPAdapter("mail", self.serve(behavior), OAuthRefresh(store, renew),
                                          allow_loopback_http=True)
                    with self.subTest(refreshed=refreshed, echoed=echoed, body=sorted(body)), \
                            self.assertRaises(AdapterError) as caught:
                        adapter.request({"id": 1, "method": "tools/call"})
                    self.assertEqual(str(caught.exception), "credential_pattern_in_output")
                    self.assertNotIn("canary", str(caught.exception))

    def test_github_result_with_a_token_is_refused(self):
        adapter = GitHubAdapter("/unused", owner_uid=1, group_gid=2,
                                request_fn=lambda p, r: {"ok": True, "result": {"body": "ghp_" + "C" * 36}})
        with self.assertRaisesRegex(AdapterError, "credential_pattern_in_output"):
            adapter.call("get_issue", {"repo": "test/repo", "number": 1})

    def test_github_only_socket(self):
        seen = []
        adapter = GitHubAdapter("/unused/gh-read.sock", owner_uid=10, group_gid=20,
            request_fn=lambda path,request:seen.append((path,request)) or {"ok":True,"result":{}})
        self.assertEqual(adapter.call("get_issue",{"repo":"test/repo","number":1}), {})
        self.assertEqual(seen[0][0],"/unused/gh-read.sock")
        with self.assertRaises(AdapterError):
            adapter.call("delete_issue",{"repo":"test/repo","number":1})
