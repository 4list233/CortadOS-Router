"""Fake upstream adapter exam; no external network or credentials."""
import concurrent.futures
import http.server
import json
import os
import socket
import tempfile
import threading
import time
import unittest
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
        for behavior in (redirect, huge, invalid, hung):
            adapter = HTTPAdapter("mail", self.serve(behavior), OAuthRefresh(Store(), lambda x:x),
                                  allow_loopback_http=True, timeout_s=.05)
            with self.subTest(behavior=behavior.__name__), self.assertRaises(AdapterError) as caught:
                adapter.request({"method":"ping"})
            self.assertNotIn("CANARY", str(caught.exception))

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
            script = os.path.join(root,"fake")
            with open(script,"w") as out:
                out.write("#!/usr/bin/python3\nimport json,os,sys\n"
                    "for line in sys.stdin:\n"
                    " r=json.loads(line)\n"
                    " if r.get('id') is not None:\n"
                    "  print(json.dumps({'id':r['id'],'result':{'env':sorted(os.environ),"
                    "'mode':oct(os.stat(os.getcwd()).st_mode&511),'file':open('secret').read()}}),flush=True)\n")
            os.chmod(script,0o700)
            class Secrets:
                def get(self,name):
                    return {"key":"VALUE_CANARY", "file":"FILE_CANARY"}[name]
            adapter = StdioAdapter({"command":script,"args":[],
                "env":{"API_KEY":"@secret:key"},"files":{"secret":"@secret:file"}},
                Secrets(), broker_home=root, tmp_root=root, broker_uid=os.getuid())
            cwd = adapter.cwd
            result = adapter.request({"id":1,"method":"ping"})["result"]
            self.assertEqual(set(result["env"]), {"HOME","PATH","LANG","TMPDIR","API_KEY"})
            self.assertEqual(result["mode"], "0o700")
            self.assertEqual(result["file"], "FILE_CANARY")
            self.assertEqual(os.stat(os.path.join(cwd,"secret")).st_mode&511,0o600)
            self.assertNotIn("VALUE_CANARY", repr(adapter.process.args))
            adapter.revoke()
            self.assertFalse(os.path.exists(cwd))
            self.assertIsNotNone(adapter.process.poll())

    def test_github_only_socket(self):
        seen = []
        adapter = GitHubAdapter("/unused/gh-read.sock", owner_uid=10, group_gid=20,
            request_fn=lambda path,request:seen.append((path,request)) or {"ok":True,"result":{}})
        self.assertEqual(adapter.call("get_issue",{"repo":"test/repo","number":1}), {})
        self.assertEqual(seen[0][0],"/unused/gh-read.sock")
        with self.assertRaises(AdapterError):
            adapter.call("delete_issue",{"repo":"test/repo","number":1})
