"""#50: the shell scripts cortados-routed-subagents runs to give an isolated routed subagent its own git worktree,
taken from hooks/register.ts as they are and run on a throwaway repository with real git."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.git_isolation import isolate_git

REGISTER = Path(__file__).resolve().parent.parent / "integrations/claude-mod/cortados-routed-subagents/hooks/register.ts"
NAME = "0123456789abcdef"


def script(name):
    m = re.search(r"export const %s = String\.raw`(.*?)`" % name, REGISTER.read_text(encoding="utf-8"), re.S)
    if m is None:
        raise AssertionError("%s not found in register.ts" % name)
    return m.group(1)


class WorktreeScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        isolate_git(self)
        self.env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                    "GIT_COMMITTER_EMAIL": "t@x"}
        self.repo = os.path.join(self.tmp, "repo with space")
        os.mkdir(self.repo)
        self.git("init", "-q")
        with open(os.path.join(self.repo, "a.txt"), "w") as f:
            f.write("a\n")
        with open(os.path.join(self.repo, ".gitignore"), "w") as f:
            f.write("ignored/\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "a")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def sh(self, text, *args, cwd=None):
        return subprocess.run(["sh", "-c", text, "sh", *args], cwd=cwd or self.repo, env=self.env, capture_output=True,
                              text=True)

    def setup_wt(self, cwd=None):
        r = self.sh(script("WT_SETUP_SH"), NAME, cwd=cwd)
        self.assertEqual(r.returncode, 0, r.stderr)
        path, branch, base = r.stdout.splitlines()
        return path, branch, base

    def finish(self, path, branch, base):
        return self.sh(script("WT_FINISH_SH"), path, branch, base)

    def test_a_worktree_at_head_on_its_own_branch_even_from_a_subfolder_with_the_owners_changes_untouched(self):
        sub = os.path.join(self.repo, "sub")
        os.mkdir(sub)
        with open(os.path.join(self.repo, "a.txt"), "w") as f:
            f.write("dirty\n")
        path, branch, base = self.setup_wt(cwd=sub)
        self.assertEqual(path, os.path.join(self.repo, ".claude", "worktrees", "routed-" + NAME))
        self.assertEqual((branch, base), ("worktree-routed-" + NAME, self.git("rev-parse", "HEAD")))
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=path), branch)
        with open(os.path.join(path, "a.txt")) as f:
            self.assertEqual(f.read(), "a\n")
        with open(os.path.join(self.repo, "a.txt")) as f:
            self.assertEqual(f.read(), "dirty\n")

    def test_an_unchanged_worktree_is_removed_with_its_branch(self):
        path, branch, base = self.setup_wt()
        r = self.finish(path, branch, base)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "removed"), r.stderr)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.git("branch", "--list", branch), "")

    def test_any_change_commit_untracked_or_ignored_file_keeps_it(self):
        def edit(p):
            with open(os.path.join(p, "a.txt"), "w") as f:
                f.write("b\n")

        def untracked(p):
            open(os.path.join(p, "n.txt"), "w").close()

        def ignored(p):
            os.mkdir(os.path.join(p, "ignored"))
            open(os.path.join(p, "ignored", "x"), "w").close()

        def commit(p):
            self.git("commit", "-q", "--allow-empty", "-m", "c", cwd=p)

        def switched(p):
            self.git("checkout", "-q", "--detach", cwd=p)
        for change in (edit, untracked, ignored, commit, switched):
            with self.subTest(change=change.__name__):
                path, branch, base = self.setup_wt()
                change(path)
                r = self.finish(path, branch, base)
                self.assertEqual((r.returncode, r.stdout.strip()), (0, "kept"), r.stderr)
                self.assertTrue(os.path.isdir(path))
                self.git("worktree", "remove", "--force", path)
                self.git("branch", "-D", branch)

    def test_not_a_repository_fails_and_makes_nothing(self):
        plain = os.path.join(self.tmp, "plain")
        os.mkdir(plain)
        r = self.sh(script("WT_SETUP_SH"), NAME, cwd=plain)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(os.listdir(plain), [])

    def test_a_bad_name_a_taken_name_and_a_symlinked_folder_are_refused(self):
        self.assertNotEqual(self.sh(script("WT_SETUP_SH"), "../x").returncode, 0)
        self.setup_wt()
        self.assertNotEqual(self.sh(script("WT_SETUP_SH"), NAME).returncode, 0)
        other = os.path.join(self.tmp, "other")
        os.mkdir(other)
        shutil.move(os.path.join(self.repo, ".claude"), os.path.join(self.tmp, "moved"))
        os.symlink(other, os.path.join(self.repo, ".claude"))
        self.assertNotEqual(self.sh(script("WT_SETUP_SH"), "fedcba9876543210").returncode, 0)
        self.assertEqual(os.listdir(other), [])

    def test_inherited_git_variables_do_not_redirect_it(self):
        self.env["GIT_DIR"] = os.path.join(self.tmp, "nowhere")
        path, _, _ = self.setup_wt()
        self.assertTrue(os.path.isdir(path))


if __name__ == "__main__":
    unittest.main()
