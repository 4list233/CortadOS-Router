"""Owner-login executor: fixed command, never a real gh."""
import os
import json
import stat
import tempfile
import types
import unittest
from cortados_router.broker.gh_read_executor import Executor, ExecutorError, validate_request


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.binary = os.path.join(os.path.realpath(self.temp.name), "fake-gh")
        with open(self.binary, "w") as stream:
            stream.write("#!/bin/sh\nexit 99\n")
        os.chmod(self.binary, 0o700)
        self.calls = []
        self.executor = Executor({"gh_path": self.binary, "allowed_repos": ["test/repo"]},
            owner_uid=os.getuid(), broker_uid=123, owner_home=self.temp.name,
            run=self.run_fake)

    def run_fake(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if "/search/code?" in argv[-1]:
            return b'{"ok":true,"items":[]}'
        return b'{"ok":true}'

    def test_fixed_get_ops(self):
        requests = [
            ({"op":"get_issue", "number":1}, "/repos/test/repo/issues/1"),
            ({"op":"get_pr", "number":2}, "/repos/test/repo/pulls/2"),
            ({"op":"list_issues", "state":"open", "per_page":20, "page":1},
             "/repos/test/repo/issues?state=open&per_page=20&page=1"),
            ({"op":"list_prs", "state":"closed", "per_page":10, "page":2},
             "/repos/test/repo/pulls?state=closed&per_page=10&page=2"),
            ({"op":"list_runs", "per_page":10, "page":2},
             "/repos/test/repo/actions/runs?per_page=10&page=2"),
            ({"op":"get_file", "path":"a/file.py", "ref":"main"},
             "/repos/test/repo/contents/a/file.py?ref=main"),
            ({"op":"search_code", "query":"hello world"},
             "/search/code?q=hello+world+repo%3Atest%2Frepo")]
        for request, path in requests:
            request["repo"] = "test/repo"
            result = self.executor.execute(request, peer=123)
            self.assertTrue(result["ok"])
            argv, kwargs = self.calls[-1]
            self.assertEqual(argv, [self.binary, "api", "--method", "GET",
                "--hostname", "github.com", "-H", "Accept: application/vnd.github+json",
                "-H", "X-GitHub-Api-Version: 2022-11-28", path])
            self.assertEqual(set(kwargs["env"]), {"HOME","PATH","LANG","NO_COLOR",
                "GH_PROMPT_DISABLED","GH_NO_UPDATE_NOTIFIER","GH_SPINNER_DISABLED"})

    def test_refuse_before_spawn(self):
        base = {"op":"get_issue", "repo":"test/repo", "number":1}
        cases = [dict(base, **{key:"CANARY"}) for key in
                 ("method","hostname","argv","fields","token")]
        cases += [dict(base, repo="other/repo"), dict(base, number=True),
                  dict(base, number=-1),
                  {"op":"get_file","repo":"test/repo","path":"a/../b","ref":"main"},
                  {"op":"get_file","repo":"test/repo","path":"a","ref":"../main"},
                  {"op":"search_code","repo":"test/repo","query":"x repo:foreign/repo"}]
        for request in cases:
            with self.subTest(request=request), self.assertRaises(ExecutorError) as caught:
                self.executor.execute(request, peer=123)
            self.assertNotIn("CANARY", str(caught.exception))
        with self.assertRaises(ExecutorError):
            self.executor.execute(base, peer=12)
        self.assertFalse(self.calls)

    def test_symlink_and_writable_binary(self):
        link = self.binary + "-link"
        os.symlink(self.binary, link)
        for path in (link, self.binary):
            self.executor.config["gh_path"] = path
            if path == self.binary:
                os.chmod(path, 0o720)
            with self.assertRaises(ExecutorError):
                self.executor.execute({"op":"get_issue","repo":"test/repo","number":1}, peer=123)
        self.assertFalse(self.calls)

    def test_escaped_credential_refused(self):
        self.executor.run = lambda *a, **k: b'{"secret":"gh\\u0070_CANARY"}'
        with self.assertRaisesRegex(ExecutorError, "credential_pattern_in_output"):
            self.executor.execute({"op":"get_issue","repo":"test/repo","number":1}, peer=123)

    def test_search_result_foreign_repo_refused(self):
        self.executor.run = lambda *a, **k: b'{"items":[{"repository":{"full_name":"foreign/repo"}}]}'
        with self.assertRaisesRegex(ExecutorError, "gh_read_repo_not_allowed"):
            self.executor.execute({"op":"search_code","repo":"test/repo","query":"hello"}, peer=123)

    def test_real_fake_process_bounded(self):
        import sys
        from cortados_router.broker.gh_read_executor import run_bounded
        def write(body):
            with open(self.binary,"w") as stream:
                stream.write("#!" + sys.executable + "\n" + body)
            os.chmod(self.binary,0o700)
        env = {"HOME":self.temp.name,"PATH":"/usr/bin:/bin","LANG":"C.UTF-8"}
        for body, reason in [
            ("import time\ntime.sleep(10)\n", "gh_read_timeout"),
            ("import sys\nsys.stdout.write('x'*2000)\n", "gh_read_too_large"),
            ("import sys\nsys.stderr.write('SECRET_CANARY');sys.exit(1)\n", "gh_read_error")]:
            write(body)
            with self.subTest(reason=reason), self.assertRaises(ExecutorError) as caught:
                run_bounded([self.binary],env=env,
                            timeout_s=.2 if reason == "gh_read_timeout" else 2,
                            max_bytes=1000)
            self.assertEqual(str(caught.exception),reason)
            self.assertNotIn("SECRET_CANARY",str(caught.exception))

    def test_executor_socket_boundary(self):
        import socket
        import threading
        server = self.executor.socket_server("/unused/gh-read.sock", 40,
                                             peer_uid_fn=lambda c:123)
        left,right = socket.socketpair()
        right.sendall(b'{"op":"get_issue","repo":"test/repo","number":1}\n')
        right.shutdown(socket.SHUT_WR)
        thread = threading.Thread(target=server.handle_connection,args=(left,))
        thread.start()
        response = json.loads(right.recv(4096))
        right.close()
        thread.join(2)
        self.assertTrue(response["ok"])
        self.assertEqual(response["result"],{"ok":True})

    def test_config_file_symlink_and_modes(self):
        from cortados_router.broker.gh_read_executor import load_config
        config_path = os.path.join(os.path.dirname(self.binary),"config.json")
        with open(config_path,"w") as out:
            json.dump({"gh_path":self.binary,"allowed_repos":["test/repo"]},out)
        os.chmod(config_path,0o600)
        self.assertEqual(load_config(config_path,owner_uid=os.getuid())["gh_path"],self.binary)
        os.symlink(config_path,config_path+"-link")
        with self.assertRaisesRegex(ExecutorError,"gh_read_config_invalid"):
            load_config(config_path+"-link",owner_uid=os.getuid())
        os.chmod(config_path,0o666)
        with self.assertRaisesRegex(ExecutorError,"gh_read_config_invalid"):
            load_config(config_path,owner_uid=os.getuid())

    def test_config_closed(self):
        for config in ({}, {"gh_path":self.binary,"allowed_repos":[],"token":"CANARY"}):
            self.executor.config = config
            with self.assertRaisesRegex(ExecutorError,"gh_read_config_invalid"):
                self.executor.execute({"op":"get_issue","repo":"test/repo","number":1},peer=123)

    def test_output_refusals_and_no_secret_exception(self):
        for output in (b'{"secret":"ghp_CANARY"}', b'{"x":"github_pat_CANARY"}',
                       b'not-json-CANARY', b"x"*(1024*1024+1)):
            self.executor.run = lambda *a, **k: output
            with self.subTest(size=len(output)), self.assertRaises(ExecutorError) as caught:
                self.executor.execute({"op":"get_issue","repo":"test/repo","number":1}, peer=123)
            self.assertNotIn("CANARY", str(caught.exception))
