"""Owner-login executor: fixed command, never a real gh."""
import os
import stat
import tempfile
import types
import unittest
from cortados_router.broker.gh_read_executor import Executor, ExecutorError, validate_request


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.binary = os.path.join(self.temp.name, "fake-gh")
        with open(self.binary, "w") as stream:
            stream.write("#!/bin/sh\nexit 99\n")
        os.chmod(self.binary, 0o700)
        self.calls = []
        self.executor = Executor({"gh_path": self.binary, "allowed_repos": ["test/repo"]},
            owner_uid=os.getuid(), broker_uid=123, owner_home=self.temp.name,
            run=self.run_fake)

    def run_fake(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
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
            self.assertEqual(self.executor.execute(request, peer=123), {"ok":True})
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

    def test_output_refusals_and_no_secret_exception(self):
        for output in (b'{"secret":"ghp_CANARY"}', b'{"x":"github_pat_CANARY"}',
                       b'not-json-CANARY', b"x"*(1024*1024+1)):
            self.executor.run = lambda *a, **k: output
            with self.subTest(size=len(output)), self.assertRaises(ExecutorError) as caught:
                self.executor.execute({"op":"get_issue","repo":"test/repo","number":1}, peer=123)
            self.assertNotIn("CANARY", str(caught.exception))
