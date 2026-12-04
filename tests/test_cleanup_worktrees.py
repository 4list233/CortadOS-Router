"""scripts/cleanup_worktrees.py on throwaway git repositories only (#59). No network; the lsof probe is a fake."""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import cleanup_worktrees as cw  # noqa: E402

ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
OLD = time.time() - 30 * 86400
LATER = time.time() + 10 * 86400      # "now" for a check: every file made by the test is past the minimum age


class CleanupBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.dict(os.environ, ENV)
        patch.start()
        self.addCleanup(patch.stop)
        self.top = os.path.realpath(tmp.name)
        self.repo = os.path.join(self.top, "clone")
        self.origin = os.path.join(self.top, "origin.git")
        self.git(self.top, "init", "-q", "--bare", "-b", "main", self.origin)
        self.git(self.top, "clone", "-q", self.origin, self.repo)
        self.git(self.repo, "checkout", "-q", "-b", "main")
        self.write(self.repo, "a.txt", "a")
        self.write(self.repo, ".gitignore", "*.secret\n__pycache__/\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-q", "-m", "one")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.wt = self.add("wt")

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

    def write(self, base, name, text):
        path = os.path.join(base, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        Path(path).write_text(text)
        return path

    def add(self, name, *, parent=None):
        path = os.path.join(parent or self.top, name)
        self.git(self.repo, "worktree", "add", "-q", "-b", name, path, "origin/main")
        return path

    def head(self, path):
        return self.git(path, "rev-parse", "HEAD").strip()

    def check(self, path=None, cwds=(), now=LATER, **kw):
        result = cw.scan(self.repo, now=now, cwds=lambda: set(cwds), **kw)
        return {w.path: w for w in result.worktrees}[path or self.wt]

    def run_main(self, *args, cwds=(), now=LATER):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cw.main(["--repo", self.repo, *args], now=now, cwds=lambda: set(cwds))
        return code, out.getvalue(), err.getvalue()

    def apply(self, path=None, head=None, **kw):
        path = path or self.wt
        return self.run_main("--apply", "--worktree", path, "--expect-head", head or self.head(path), **kw)


class AssessTests(CleanupBase):
    def assertBlocked(self, code, **kw):
        w = self.check(**kw)
        self.assertFalse(w.candidate, w)
        self.assertIn(code, w.codes)

    def test_clean_merged_old_worktree_is_a_candidate(self):
        w = self.check()
        self.assertTrue(w.candidate, w.blockers)

    def test_regenerable_cache_does_not_block(self):
        self.write(self.wt, "__pycache__/x.pyc", "x")
        self.assertTrue(self.check().candidate)

    def test_untracked_file_blocks(self):
        self.write(self.wt, "notes.md", "data")
        self.assertBlocked("files")

    def test_modified_and_staged_file_block(self):
        self.write(self.wt, "a.txt", "changed")
        self.assertBlocked("files")
        self.git(self.wt, "add", "a.txt")
        self.assertBlocked("files")

    def test_ignored_data_blocks(self):
        self.write(self.wt, "k.secret", "data")
        self.assertBlocked("files")

    def test_hidden_tracked_file_blocks(self):
        self.git(self.wt, "update-index", "--assume-unchanged", "a.txt")
        self.assertBlocked("hidden_files")

    def test_unmerged_commit_blocks_even_when_pushed(self):
        self.git(self.wt, "commit", "-q", "--allow-empty", "-m", "two")
        self.assertBlocked("not_merged")
        self.git(self.wt, "push", "-q", "origin", "wt")
        self.assertBlocked("not_merged")

    def test_merged_only_into_the_local_main_blocks(self):
        self.git(self.wt, "commit", "-q", "--allow-empty", "-m", "two")
        self.git(self.repo, "merge", "-q", "--ff-only", "wt")
        self.assertBlocked("not_merged")

    def test_commit_only_the_reflog_reaches_blocks(self):
        self.git(self.wt, "commit", "-q", "--allow-empty", "-m", "lost")
        self.git(self.wt, "reset", "-q", "--hard", "HEAD~1")
        self.assertBlocked("reflog_only")

    def test_private_ref_blocks(self):
        self.git(self.wt, "update-ref", "refs/worktree/keep", "HEAD")
        self.assertBlocked("private_refs")

    def test_operation_in_progress_blocks(self):
        gitdir = self.git(self.wt, "rev-parse", "--absolute-git-dir").strip()
        os.mkdir(os.path.join(gitdir, "rebase-merge"))
        self.assertBlocked("operation")

    def test_locked_worktree_blocks(self):
        self.git(self.repo, "worktree", "lock", self.wt)
        self.assertBlocked("locked")

    def test_main_worktree_and_the_callers_own_are_protected(self):
        self.assertIn("main_worktree", self.check(self.repo).codes)
        self.assertIn("current_worktree", self.check(current=os.path.join(self.wt, "sub")).codes)

    def test_protected_root_blocks(self):
        held = os.path.join(self.top, "root", "held")
        os.makedirs(held)
        path = self.add("t1", parent=held)
        self.assertIn("runner_managed", self.check(path, root=os.path.join(self.top, "root")).codes)

    def test_indexed_worktree_outside_the_root_is_runner_managed(self):
        root = os.path.join(self.top, "root")
        os.makedirs(root)
        Path(root, "index.jsonl").write_text('{"path": "%s"}\n' % self.wt)
        self.assertIn("runner_managed", self.check(root=root).codes)

    def test_malformed_index_blocks_everything(self):
        root = os.path.join(self.top, "root")
        os.makedirs(root)
        for bad in ("{nope\n", "[]\n", '{"path": 3}\n'):
            Path(root, "index.jsonl").write_text(bad)
            with self.assertRaises(cw.CleanupError):
                cw.scan(self.repo, root=root, now=LATER, cwds=set)

    def test_recent_worktree_blocks(self):
        self.assertBlocked("recent", now=time.time())

    def test_process_inside_blocks_and_an_unavailable_probe_blocks(self):
        self.assertBlocked("in_use", cwds=[os.path.join(self.wt, "deep")])
        for probe in (lambda: None,):
            w = {w.path: w for w in cw.scan(self.repo, now=LATER, cwds=probe).worktrees}[self.wt]
            self.assertIn("in_use_unknown", w.codes)

    def test_missing_directory_is_reported_and_never_a_candidate(self):
        os.rename(self.wt, self.wt + "-moved")
        self.assertBlocked("missing")

    def test_nested_git_blocks(self):
        os.makedirs(os.path.join(self.wt, "__pycache__", ".git"))
        self.assertBlocked("files")

    def test_replacement_history_is_not_cleanup_evidence(self):
        self.git(self.wt, "commit", "-q", "--allow-empty", "-m", "unmerged")
        unmerged = self.head(self.wt)
        # Make origin/main appear to descend from the otherwise unmerged commit.
        tree = self.git(self.repo, "rev-parse", "origin/main^{tree}").strip()
        replacement = self.git(self.repo, "commit-tree", tree, "-p", unmerged, "-m", "fake main").strip()
        self.git(self.repo, "replace", self.head(self.repo), replacement)
        with self.assertRaises(cw.CleanupError):
            cw.scan(self.repo, now=LATER, cwds=set)
        self.assertTrue(os.path.isdir(self.wt))

    def test_grafted_history_is_not_cleanup_evidence(self):
        common = self.git(self.repo, "rev-parse", "--absolute-git-dir").strip()
        self.write(common, "info/grafts", self.head(self.repo) + "\n")
        with self.assertRaises(cw.CleanupError):
            cw.scan(self.repo, now=LATER, cwds=set)

    def test_no_origin_main_is_an_error(self):
        self.git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        with self.assertRaises(cw.CleanupError):
            cw.scan(self.repo, now=LATER, cwds=set)


class RunTests(CleanupBase):
    def test_dry_run_is_the_default_and_changes_nothing(self):
        self.write(self.repo, "scratch.log", "data")
        before = self.git(self.repo, "for-each-ref"), self.git(self.repo, "worktree", "list", "--porcelain")
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("DRY RUN", out)
        self.assertIn(self.wt, out)
        self.assertIn("scratch.log", out)
        self.assertTrue(os.path.isdir(self.wt))
        self.assertTrue(os.path.exists(os.path.join(self.repo, "scratch.log")))
        self.assertEqual(before, (self.git(self.repo, "for-each-ref"),
                                  self.git(self.repo, "worktree", "list", "--porcelain")))

    def test_apply_needs_an_exact_worktree_and_head(self):
        for args in (("--apply",), ("--apply", "--worktree", self.wt),
                     ("--worktree", self.wt, "--expect-head", "a" * 40), ("--apply", "--expect-head", "a" * 40)):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cw.main(["--repo", self.repo, *args])
        self.assertTrue(os.path.isdir(self.wt))

    def test_apply_removes_only_the_named_worktree_and_keeps_branches(self):
        other = self.add("other")
        code, out, err = self.apply()
        self.assertEqual(code, 0, out + err)
        self.assertFalse(os.path.exists(self.wt))
        self.assertTrue(os.path.isdir(other))
        self.assertIn("refs/heads/wt", self.git(self.repo, "for-each-ref"))

    def test_apply_refuses_a_wrong_head(self):
        self.assertEqual(self.apply(head="a" * 40)[0], 1)
        self.assertTrue(os.path.isdir(self.wt))

    def test_apply_refuses_a_path_that_is_not_a_worktree(self):
        self.assertEqual(self.apply(path=self.wt + "x", head="a" * 40)[0], 1)

    def test_apply_refuses_blocked_worktrees(self):
        self.write(self.wt, "notes.md", "data")
        self.assertEqual(self.apply()[0], 1)
        self.assertTrue(os.path.exists(os.path.join(self.wt, "notes.md")))

    def test_apply_refuses_the_main_worktree(self):
        self.assertEqual(self.apply(path=self.repo)[0], 1)
        self.assertTrue(os.path.isdir(self.repo))

    def test_apply_refuses_when_a_file_appears_between_the_checks(self):
        real, calls = cw.ws._snapshot, []

        def snapshot(path, *a, **kw):
            calls.append(path)
            if len(calls) == 2:
                self.write(self.wt, "late.secret", "data")
            return real(path, *a, **kw)
        with mock.patch.object(cw.ws, "_snapshot", snapshot):
            self.assertEqual(self.apply()[0], 1)
        self.assertTrue(os.path.exists(os.path.join(self.wt, "late.secret")))

    def test_apply_stops_when_the_fetch_fails(self):
        os.rename(self.origin, self.origin + "-gone")
        self.assertEqual(self.apply()[0], 2)
        self.assertTrue(os.path.isdir(self.wt))

    def test_apply_uses_the_fetched_main_not_a_stale_one(self):
        self.git(self.wt, "commit", "-q", "--allow-empty", "-m", "two")
        self.git(self.wt, "push", "-q", "origin", "wt:main")
        # GitHub's main is moved back while the local origin/main still names the merged commit
        self.git(self.origin, "update-ref", "refs/heads/main", self.head(self.wt) + "~1")
        self.assertEqual(self.apply()[0], 1)
        self.assertTrue(os.path.isdir(self.wt))

    def test_never_forces(self):
        src = Path(cw.__file__).read_text()
        for word in ('"--force"', '"-f"', "rmtree", "os.remove", "os.unlink", '"clean"', '"prune"', '["branch"'):
            self.assertNotIn(word, src)


if __name__ == "__main__":
    unittest.main()
