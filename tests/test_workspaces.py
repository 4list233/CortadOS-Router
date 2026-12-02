"""workspaces: repo clone + worktree, archive/held classification, index.jsonl, and the archive cleanup's limits —
against a real git on a throwaway bare 'origin' in a temp dir (git is on every macOS; nothing leaves the temp dir)."""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cortados_router import workspaces as ws  # noqa: E402
from tests.git_isolation import isolate_git  # noqa: E402

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@x", "GIT_TERMINAL_PROMPT": "0", "HOME": tempfile.gettempdir()}
IDENTITY = {k: GIT_ENV[k] for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
                                    "HOME")}
TID = "t20261108120000-0000000a"
TID2 = "t20261108120100-0000000b"


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=GIT_ENV).stdout


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # The module's own git calls run with os.environ: no global, system or XDG git config and no inherited GIT_*
        # variable may reach the fixture (a user's core.hooksPath or init.templateDir would run hooks that write files
        # into the test worktrees, a global ignore file would make them "ignored content", #119). Hooks a test
        # installs in the clone's .git/hooks still apply, which is what the no-hook tests rely on.
        isolate_git(self)
        GIT_ENV.clear()
        GIT_ENV.update(os.environ, **IDENTITY)
        # The pauses between quiescence assessments are the module's own seam (ws._sleep), never the shared
        # time.sleep that subprocess polling also uses; no test waits for them in real time.
        self.sleeps = []
        quiet = mock.patch.object(ws, "_sleep", self.sleeps.append)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.root = os.path.join(self.tmp, "CortadOS")
        os.mkdir(self.root)
        self.origin = os.path.join(self.tmp, "origin", "demo.git")
        os.makedirs(os.path.dirname(self.origin))
        git("-c", "init.defaultBranch=main", "init", "-q", "--bare", self.origin)
        seed = os.path.join(self.tmp, "seed")
        git("clone", "-q", self.origin, seed)
        with open(os.path.join(seed, "README.md"), "w") as f:
            f.write("demo\n")
        git("add", ".", cwd=seed)
        git("commit", "-q", "-m", "init", cwd=seed)
        git("push", "-q", "origin", "HEAD:main", cwd=seed)
        git("checkout", "-q", "-b", "feature", cwd=seed)
        with open(os.path.join(seed, "f.txt"), "w") as f:
            f.write("f\n")
        git("add", ".", cwd=seed)
        git("commit", "-q", "-m", "feature", cwd=seed)
        git("push", "-q", "origin", "feature", cwd=seed)
        git("symbolic-ref", "HEAD", "refs/heads/main", cwd=self.origin)
        shutil.rmtree(seed)

    def prepare(self, tid=TID, repo=None, branch=None):
        return ws.prepare(ws.workspace_spec(tid, repo, branch), self.root)

    def case_insensitive(self):
        probe = os.path.join(self.tmp, "CaseProbe10")
        os.makedirs(probe, exist_ok=True)
        return os.path.exists(os.path.join(self.tmp, "caseprobe10"))


class ParseTests(unittest.TestCase):
    def test_parse_repo(self):
        self.assertEqual(ws.parse_repo("https://github.com/4list233/CortadOS-Router.git"),
                         ("https://github.com/4list233/CortadOS-Router.git", "CortadOS-Router"))
        self.assertEqual(ws.parse_repo("git@github.com:4list233/CortadOS-Router.git")[1], "CortadOS-Router")
        self.assertEqual(ws.parse_repo("/Users/x/origin/demo.git"), ("/Users/x/origin/demo.git", "demo"))
        self.assertEqual(ws.parse_repo("CortadOS-Router"), (None, "CortadOS-Router"))
        for bad in ("", "  ", "-rf", "https://x/.hidden.git", "https://x/a b", 7, "name with space"):
            with self.assertRaises(ws.WorkspaceError, msg=bad):
                ws.parse_repo(bad)

    def test_github_shorthand(self):
        # 2026-11-29: a sub-orchestrator passed `4list233/CortadOS-Router` (gh's owner/name form); it means GitHub.
        gh = ("https://github.com/4list233/CortadOS-Router.git", "CortadOS-Router")
        self.assertEqual(ws.parse_repo("4list233/CortadOS-Router"), gh)
        self.assertEqual(ws.parse_repo("4list233/CortadOS-Router.git"), gh)
        # paths stay paths; more than one slash is not the shorthand
        self.assertEqual(ws.parse_repo("./x/demo"), ("./x/demo", "demo"))
        self.assertEqual(ws.parse_repo("~/x/demo"), ("~/x/demo", "demo"))
        self.assertEqual(ws.parse_repo("a/b/demo"), ("a/b/demo", "demo"))
        with self.assertRaises(ws.WorkspaceError):
            ws.parse_repo("owner/.hidden")

    def test_same_remote(self):
        url = "https://github.com/4list233/CortadOS-Router.git"
        for have in (url, url[:-4], url[:-4] + "/", "git@github.com:4list233/CortadOS-Router.git",
                     "ssh://git@github.com/4list233/CortadOS-Router", "https://github.com/4list233/cortados-router.git"):
            self.assertTrue(ws.same_remote(have, url), have)
        for have in ("https://github.com/4list233/Other.git", "https://github.com/other/CortadOS-Router.git",
                     "https://github.com.evil.example/4list233/CortadOS-Router.git", "/x/CortadOS-Router.git"):
            self.assertFalse(ws.same_remote(have, url), have)
        self.assertFalse(ws.same_remote("/x/demo.git", "/y/demo.git"))

    def test_check_branch(self):
        for ok in ("main", "feature/x-1", "task/t20261108120000-0000000a", "v1.2"):
            self.assertEqual(ws.check_branch(ok), ok)
        for bad in ("", "-x", "a..b", "a@{1}", "x/", "x.lock", "a//b", "has space", "a~b", None, "x" * 200):
            with self.assertRaises(ws.WorkspaceError, msg=bad):
                ws.check_branch(bad)

    def test_spec_rules(self):
        self.assertEqual(ws.workspace_spec(TID)["kind"], "folder")
        with self.assertRaises(ws.WorkspaceError):
            ws.workspace_spec(TID, None, "main")                 # branch needs repo
        with self.assertRaises(ws.WorkspaceError):
            ws.workspace_spec("../x", "demo")


class PrepareTests(_Base):
    def test_folder(self):
        rec = self.prepare()
        self.assertEqual((rec["kind"], rec["state"]), ("folder", "active"))
        self.assertTrue(os.path.isdir(os.path.join(self.root, "active", TID)))
        for sub in ws.SUBDIRS:
            self.assertTrue(os.path.isdir(os.path.join(self.root, sub)))
        with self.assertRaises(ws.WorkspaceError):
            self.prepare()                                        # already exists

    def test_root_must_exist(self):
        with self.assertRaises(ws.WorkspaceError) as cm:
            ws.prepare(ws.workspace_spec(TID), os.path.join(self.tmp, "nope"))
        self.assertIn("does not exist on this execution host", str(cm.exception))

    def test_repo_clones_once_and_each_task_gets_its_own_task_branch(self):
        rec = self.prepare(repo=self.origin)
        repo_dir = os.path.join(self.root, "repos", "demo")
        self.assertEqual(rec["repo_dir"], repo_dir)
        self.assertEqual(rec["branch"], "task/" + TID)
        path = os.path.join(self.root, "active", TID)
        self.assertEqual(rec["path"], path)
        self.assertEqual(git("rev-parse", "--abbrev-ref", "HEAD", cwd=path).strip(), "task/" + TID)
        self.assertTrue(os.path.exists(os.path.join(path, "README.md")))
        self.assertFalse(os.path.exists(os.path.join(path, "f.txt")))      # from main, not feature
        marker = os.path.join(repo_dir, "marker")
        open(marker, "w").close()
        rec2 = self.prepare(TID2, repo="demo")                     # by name: no URL, no re-clone
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(rec2["branch"], "task/" + TID2)
        self.assertEqual(rec2["url"], self.origin)
        listed = git("worktree", "list", "--porcelain", cwd=repo_dir)
        self.assertIn(path, listed)
        self.assertIn(rec2["path"], listed)

    def test_concurrent_first_tasks_share_one_clone_safely(self):
        barrier = threading.Barrier(2)
        records, errors = [], []

        def run(tid):
            try:
                barrier.wait()
                records.append(self.prepare(tid, repo=self.origin))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(tid,)) for tid in (TID, TID2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual({rec["task_id"] for rec in records}, {TID, TID2})
        self.assertTrue(all(os.path.isdir(rec["path"]) for rec in records))

    def test_named_branches(self):
        rec = self.prepare(repo=self.origin, branch="feature")     # exists on origin: checked out from it
        self.assertTrue(os.path.exists(os.path.join(rec["path"], "f.txt")))
        with self.assertRaises(ws.WorkspaceError) as cm:
            self.prepare(TID2, repo="demo", branch="feature")       # checked out by the first task
        self.assertIn("checked out by another worktree", str(cm.exception))
        self.assertIn(rec["path"], str(cm.exception))
        rec2 = self.prepare(TID2, repo="demo", branch="brand-new")  # not on origin: a new branch from origin/HEAD
        self.assertEqual(git("rev-parse", "--abbrev-ref", "HEAD", cwd=rec2["path"]).strip(), "brand-new")
        self.assertFalse(os.path.exists(os.path.join(rec2["path"], "f.txt")))

    def test_existing_local_branch_is_preserved_and_divergence_is_refused(self):
        first = self.prepare(repo=self.origin, branch="feature")
        with open(os.path.join(first["path"], "local.txt"), "w") as f:
            f.write("unpublished\n")
        git("add", ".", cwd=first["path"])
        git("commit", "-q", "-m", "local only", cwd=first["path"])
        local_head = git("rev-parse", "HEAD", cwd=first["path"]).strip()
        git("worktree", "remove", "--force", first["path"], cwd=first["repo_dir"])

        preserved = self.prepare(TID2, repo="demo", branch="feature")
        self.assertEqual(git("rev-parse", "HEAD", cwd=preserved["path"]).strip(), local_head)
        self.assertTrue(os.path.exists(os.path.join(preserved["path"], "local.txt")))
        git("worktree", "remove", "--force", preserved["path"], cwd=preserved["repo_dir"])

        seed = os.path.join(self.tmp, "remote-change")
        git("clone", "-q", self.origin, seed)
        git("checkout", "-q", "feature", cwd=seed)
        with open(os.path.join(seed, "remote.txt"), "w") as f:
            f.write("remote\n")
        git("add", ".", cwd=seed)
        git("commit", "-q", "-m", "remote only", cwd=seed)
        git("push", "-q", "origin", "feature", cwd=seed)
        with self.assertRaises(ws.WorkspaceError) as cm:
            self.prepare("t20261108120200-0000000c", repo="demo", branch="feature")
        self.assertIn("diverged", str(cm.exception))

    def test_name_without_clone_and_url_mismatch_are_refused(self):
        with self.assertRaises(ws.WorkspaceError) as cm:
            self.prepare(repo="demo")
        self.assertIn("no clone named 'demo'", str(cm.exception))
        self.prepare(repo=self.origin)
        with self.assertRaises(ws.WorkspaceError) as cm:
            self.prepare(TID2, repo="/elsewhere/demo.git")
        self.assertIn("is a clone of", str(cm.exception))

    def test_github_shorthand_uses_an_existing_clone_of_that_repo(self):
        # The 2026-11-29 refusal: repos/demo is a clone of https://github.com/owner/demo.git and the task named it
        # `owner/demo`. The clone's origin is faked to read as that GitHub URL; every other git call is real (fetches
        # go to the local origin, no network).
        self.prepare(repo=self.origin)
        real = ws._git

        def fake_git(args, *a, **kw):
            if list(args[:3]) == ["remote", "get-url", "origin"]:
                return "https://github.com/owner/demo.git\n"
            return real(args, *a, **kw)

        with mock.patch.object(ws, "_git", fake_git):
            rec = self.prepare(TID2, repo="owner/demo", branch="feature")
            self.assertEqual((rec["kind"], rec["branch"], rec["url"]),
                             ("repo", "feature", "https://github.com/owner/demo.git"))
            with self.assertRaises(ws.WorkspaceError) as cm:
                self.prepare("t20261108120200-0000000c", repo="someone-else/demo")
            self.assertIn("is a clone of", str(cm.exception))


class SettleTests(_Base):
    def test_pushed_classification_and_moves(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        self.assertEqual(ws.pushed(rec["path"]), (True, "pushed"))
        # untracked file: held
        with open(os.path.join(rec["path"], "scratch.txt"), "w") as f:
            f.write("x")
        ok, why = ws.pushed(rec["path"])
        self.assertFalse(ok)
        self.assertIn("uncommitted or untracked", why)
        # committed but not pushed: held
        git("add", ".", cwd=rec["path"])
        git("commit", "-q", "-m", "wip", cwd=rec["path"])
        ok, why = ws.pushed(rec["path"])
        self.assertFalse(ok)
        self.assertIn("not on any remote", why)
        settled = ws.settle(rec, self.root)
        self.assertEqual(settled["state"], "held")
        held = os.path.join(self.root, "held", TID)
        self.assertEqual(settled["path"], held)
        self.assertTrue(os.path.isdir(held))
        self.assertFalse(os.path.exists(rec["path"]))
        self.assertIn(held, git("worktree", "list", "--porcelain", cwd=rec["repo_dir"]))   # still a valid worktree
        self.assertEqual(ws.settle(settled, self.root), settled)                           # idempotent
        # pushed: archived
        rec2 = self.prepare(TID2, repo="demo")
        with open(os.path.join(rec2["path"], "a.txt"), "w") as f:
            f.write("a")
        git("add", ".", cwd=rec2["path"])
        git("commit", "-q", "-m", "a", cwd=rec2["path"])
        git("push", "-q", "origin", "HEAD", cwd=rec2["path"])
        settled2 = ws.settle(rec2, self.root)
        self.assertEqual(settled2["state"], "archived")
        self.assertEqual(settled2["path"], os.path.join(self.root, "archive", TID2))
        self.assertEqual(settled2["reason"], "pushed")

    def test_folder_is_archived_and_a_missing_folder_is_recorded(self):
        rec = self.prepare()
        settled = ws.settle(rec, self.root)
        self.assertEqual((settled["state"], settled["reason"]), ("archived", "no repository"))
        shutil.rmtree(settled["path"])
        gone = ws.settle({**rec}, self.root)
        self.assertEqual(gone["state"], "missing")

    def test_plain_folder_with_nested_git_entry_is_held_at_settle_and_cleanup(self):
        rec = self.prepare()
        nested = os.path.join(rec["path"], "nested")
        os.makedirs(os.path.join(nested, ".git"))
        settled = ws.settle(rec, self.root)
        self.assertEqual(settled["state"], "held")
        self.assertIn("nested .git", settled["reason"])

        path = self.prepare(TID2)["path"]
        archived = ws.settle({"task_id": TID2, "kind": "folder", "path": path, "state": "active"}, self.root)
        archived["settled_at"] = 0
        ws.update_index(self.root, archived)
        os.makedirs(os.path.join(archived["path"], "late", ".git"))
        report = ws.cleanup_archive(self.root, now=ws.ARCHIVE_AGE_S + 1)
        self.assertEqual(report["deleted"], [])
        self.assertEqual(ws.read_index(self.root)[TID2]["state"], "held")
        self.assertTrue(os.path.isdir(os.path.join(self.root, "held", TID2, "late", ".git")))

    def test_ignored_files_are_unpublished_work(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        with open(os.path.join(rec["path"], ".gitignore"), "w") as f:
            f.write("private.dat\n")
        git("add", ".gitignore", cwd=rec["path"])
        git("commit", "-q", "-m", "ignore private data", cwd=rec["path"])
        git("push", "-q", "origin", "feature", cwd=rec["path"])
        with open(os.path.join(rec["path"], "private.dat"), "w") as f:
            f.write("must survive\n")
        settled = ws.settle(rec, self.root)
        self.assertEqual(settled["state"], "held")
        self.assertTrue(os.path.exists(os.path.join(settled["path"], "private.dat")))

    def test_skip_worktree_cannot_hide_unpublished_bytes(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        git("update-index", "--skip-worktree", "f.txt", cwd=rec["path"])
        with open(os.path.join(rec["path"], "f.txt"), "w") as f:
            f.write("private replacement\n")
        ok, why = ws.pushed(rec["path"])
        self.assertFalse(ok)
        self.assertIn("skip-worktree", why)

    def test_deleted_remote_branch_is_not_proof_of_publication(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        git("update-ref", "-d", "refs/heads/feature", cwd=self.origin)
        ok, why = ws.pushed(rec["path"])
        self.assertFalse(ok)
        self.assertIn("not on any remote", why)

    def test_a_blocked_tasks_folder_is_held_with_reason_code_blocked_unless_pushed(self):
        """#166 stage C (docs/proposals/166-BLOCKED-STATE.md §4.4): the folder of a task that ended `blocked` settles as
        every other does, pushed -> archive/, else held/ with the path-free reason code `blocked` (kept for a resume by
        hand; the original reason stays in the text). Every task that is not blocked settles exactly as before."""
        rec = self.prepare(repo=self.origin, branch="feature")       # clean and pushed: archived as ever
        settled = ws.settle(rec, self.root, blocked=True)
        self.assertEqual((settled["state"], settled["reason"], settled["reason_code"]), ("archived", "pushed", "pushed"))
        rec = self.prepare(TID2, repo=self.origin)                   # partial work: held, with the code blocked
        with open(os.path.join(rec["path"], "wip.txt"), "w") as f:
            f.write("partial\n")
        settled = ws.settle(rec, self.root, blocked=True)
        self.assertEqual((settled["state"], settled["reason_code"]), ("held", "blocked"))
        self.assertIn("blocked", settled["reason"])
        self.assertIn("untracked", settled["reason"])                 # the reason it would have been held for anyway
        self.assertIn("wip.txt", settled["held_paths"])
        self.assertTrue(os.path.exists(os.path.join(self.root, "held", TID2, "wip.txt")))
        tid3, tid4 = "t20261108120200-0000000c", "t20261108120300-0000000d"
        folder = self.prepare(tid3)                                   # a plain folder of a blocked task: held too
        settled = ws.settle(folder, self.root, blocked=True)
        self.assertEqual((settled["state"], settled["reason_code"]), ("held", "blocked"))
        self.assertEqual(ws.reason_code(ws._Reason("blocked", "x")), "blocked")
        folder = self.prepare(tid4)                                   # not blocked: unchanged
        settled = ws.settle(folder, self.root)
        self.assertEqual((settled["state"], settled["reason_code"]), ("archived", "no_repository"))

    def test_index_has_one_line_per_task(self):
        rec = self.prepare()
        ws.update_index(self.root, rec)
        ws.update_index(self.root, ws.settle(rec, self.root))
        ws.update_index(self.root, {"task_id": TID2, "state": "active"})
        with open(ws.index_path(self.root)) as f:
            lines = [json.loads(line) for line in f]
        self.assertEqual([x["task_id"] for x in lines], [TID, TID2])
        self.assertEqual(lines[0]["state"], "archived")
        self.assertEqual(ws.read_index(self.root)[TID]["state"], "archived")
        with self.assertRaises(ws.WorkspaceError):
            ws.update_index(self.root, {"state": "x"})


class SettleLeftoverTests(_Base):
    """2026-11-13: pushed worktrees were held for an empty ignored directory a test left behind, and the reason named no
    path. Regenerable caches and empty ignored directories no longer hold; owner data still does, and the record says
    which paths held it."""

    def pushed_worktree(self, ignore=("__pycache__/", "*.pyc", ".pytest_cache/", "data/")):
        rec = self.prepare(repo=self.origin, branch="feature")
        with open(os.path.join(rec["path"], ".gitignore"), "w") as f:
            f.write("\n".join(ignore) + "\n")
        git("add", ".gitignore", cwd=rec["path"])
        git("commit", "-q", "-m", "ignore", cwd=rec["path"])
        git("push", "-q", "origin", "feature", cwd=rec["path"])
        return rec

    def write(self, rec, rel, text="x"):
        full = os.path.join(rec["path"], rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)
        return full

    def test_ignored_caches_and_empty_ignored_dirs_archive_and_detach(self):
        rec = self.pushed_worktree()
        self.write(rec, "pkg/__pycache__/m.cpython-39.pyc")
        self.write(rec, ".pytest_cache/v/cache/lastfailed", "{}")
        self.write(rec, "stray.pyc")
        os.makedirs(os.path.join(rec["path"], "data", "outcome", "journals"))     # the 2026-11-13 leftover
        self.assertEqual(ws.assess(rec["path"]), (True, "pushed", []))
        settled = ws.settle(rec, self.root)
        self.assertEqual((settled["state"], settled["reason"], settled["reason_code"]), ("archived", "pushed", "pushed"),
                         settled)
        self.assertEqual(self.sleeps, [2.0])               # one pause: two clean assessments, identical snapshots
        self.assertTrue(settled.get("detached"), settled)
        self.assertNotIn("held_paths", settled)
        git("rev-parse", "--verify", "HEAD", cwd=settled["path"])
        self.assertNotEqual(subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=settled["path"],
                                           env=GIT_ENV).returncode, 0)                 # HEAD detached: branch free

    def test_untracked_file_not_ignored_holds_and_names_the_path(self):
        rec = self.pushed_worktree()
        self.write(rec, "notes.txt")
        settled = ws.settle(rec, self.root)
        self.assertEqual(settled["state"], "held")
        self.assertEqual(settled["held_paths"], ["notes.txt"])
        self.assertIn("notes.txt", settled["reason"])
        self.assertIn("uncommitted or untracked", settled["reason"])
        self.assertEqual(ws.read_index(self.root).get(TID), None)          # settle() itself does not write the index
        ws.update_index(self.root, settled)
        self.assertEqual(ws.read_index(self.root)[TID]["held_paths"], ["notes.txt"])

    def test_a_cache_name_that_git_does_not_ignore_still_holds(self):
        rec = self.pushed_worktree(ignore=("data/",))
        self.write(rec, "pkg/__pycache__/m.pyc")
        settled = ws.settle(rec, self.root)
        self.assertEqual(settled["state"], "held")
        self.assertEqual(settled["held_paths"], ["pkg/__pycache__/m.pyc"])

    def test_ignored_owner_data_holds(self):
        rec = self.pushed_worktree()
        self.write(rec, "data/outcome/train.jsonl", "{}\n")
        self.write(rec, "data/__pycache__/x.pyc")
        settled = ws.settle(rec, self.root)
        self.assertEqual(settled["state"], "held")
        self.assertEqual(settled["held_paths"], ["data/outcome/train.jsonl"])
        self.assertTrue(os.path.exists(os.path.join(settled["path"], "data", "outcome", "train.jsonl")))

    def test_nested_git_holds_inside_an_ignored_dir_and_inside_a_cache(self):
        for nested in ("data/clone/.git/HEAD", "__pycache__/odd/.git"):
            with self.subTest(nested=nested):
                self.tearDown()
                self.setUp()
                rec = self.pushed_worktree()
                self.write(rec, nested)
                settled = ws.settle(rec, self.root)
                self.assertEqual(settled["state"], "held")
                self.assertEqual(len(settled["held_paths"]), 1)
                self.assertTrue(settled["held_paths"][0].endswith(".git"), settled["held_paths"])

    def test_untracked_nested_repository_holds(self):
        rec = self.pushed_worktree()
        sub = os.path.join(rec["path"], "sub")
        git("init", "-q", sub)
        self.write(rec, "sub/x.txt")
        settled = ws.settle(rec, self.root)
        self.assertEqual(settled["state"], "held")
        self.assertEqual(settled["held_paths"], ["sub/"])

    def test_unpushed_commit_holds_without_paths_and_without_rechecks(self):
        rec = self.pushed_worktree()
        self.write(rec, "local.txt")
        git("add", ".", cwd=rec["path"])
        git("commit", "-q", "-m", "local only", cwd=rec["path"])
        settled = ws.settle(rec, self.root)
        self.assertEqual(self.sleeps, [])
        self.assertEqual((settled["state"], settled["reason_code"]), ("held", "unpushed_commits"))
        self.assertIn("not on any remote", settled["reason"])
        self.assertNotIn("held_paths", settled)

    def test_a_stragglers_temp_file_does_not_decide_the_outcome(self):
        rec = self.pushed_worktree()
        tmp = self.write(rec, "suite.log")
        sleeps = []

        def sleep(s):                       # the straggler finishes and removes its file during the first pause
            sleeps.append(s)
            if os.path.exists(tmp):
                os.remove(tmp)
        with mock.patch.object(ws, "_sleep", sleep):
            settled = ws.settle(rec, self.root, recheck_delays=(2.0, 5.0))
        self.assertEqual(sleeps, [2.0, 5.0])              # clean after the first pause, proven quiet after the second
        self.assertEqual(settled["state"], "archived", settled)
        self.assertEqual(settled["settle_rechecks"], 2)
        self.assertNotIn("held_paths", settled)

    def test_a_file_that_stays_holds_after_every_recheck(self):
        rec = self.pushed_worktree()
        self.write(rec, "keep.txt")
        settled = ws.settle(rec, self.root, recheck_delays=(2.0, 5.0))
        self.assertEqual(self.sleeps, [2.0, 5.0])
        self.assertEqual((settled["state"], settled["held_paths"], settled["settle_rechecks"]),
                         ("held", ["keep.txt"], 2))

    def test_held_paths_are_bounded(self):
        rec = self.pushed_worktree()
        for i in range(ws.HELD_PATHS_MAX + 7):
            self.write(rec, f"many/f{i:03d}.txt")
        ok, reason, paths = ws.assess(rec["path"])
        self.assertFalse(ok)
        self.assertEqual(len(paths), ws.HELD_PATHS_MAX)
        self.assertTrue(reason.startswith(f"{ws.HELD_PATHS_MAX + 7} uncommitted or untracked"), reason)
        self.assertIn("(+", reason)

    def test_a_reference_transaction_hook_does_not_dirty_the_assessed_worktree(self):
        rec = self.pushed_worktree()
        hook = os.path.join(rec["repo_dir"], ".git", "hooks", "reference-transaction")
        os.makedirs(os.path.dirname(hook), exist_ok=True)
        with open(hook, "w") as f:
            f.write('#!/bin/sh\necho ran > "$(git rev-parse --show-toplevel)/hook.txt"\n')
        os.chmod(hook, 0o755)
        git("push", "-q", "origin", "HEAD:refs/heads/other", cwd=rec["path"])    # so the fetch has a ref to update
        git("update-ref", "-d", "refs/remotes/origin/other", cwd=rec["path"])    # (the push's own hook run wrote one)
        os.remove(os.path.join(rec["path"], "hook.txt"))
        self.assertEqual(ws.assess(rec["path"]), (True, "pushed", []))
        self.assertFalse(os.path.exists(os.path.join(rec["path"], "hook.txt")))


class GitMetadataCaseTests(_Base):
    """Review P1: macOS is case-insensitive, so .GIT (or .Git, or a name with HFS-ignorable code points) is git
    metadata there. An unpushed nested repository under an ignored cache with its .git spelled .GIT was archived and
    then deleted with its commit."""

    def pushed_worktree(self):
        return SettleLeftoverTests.pushed_worktree(self)

    def test_is_git_meta(self):
        for name in (".git", ".GIT", ".Git", ".g\u200cit", "\ufeff.GiT"):
            self.assertTrue(ws._is_git_meta(name), repr(name))
        for name in ("git", ".gitignore", "x.git", ".git2", ".gi"):
            self.assertFalse(ws._is_git_meta(name), repr(name))

    def nested_upper_repo(self, top):
        nested = os.path.join(top, "__pycache__", "nested")
        os.makedirs(nested)
        git("init", "-q", nested)
        with open(os.path.join(nested, "work.txt"), "w") as f:
            f.write("unpushed\n")
        git("add", ".", cwd=nested)
        git("commit", "-q", "-m", "only here", cwd=nested)
        os.rename(os.path.join(nested, ".git"), os.path.join(nested, ".tmp-git"))
        os.rename(os.path.join(nested, ".tmp-git"), os.path.join(nested, ".GIT"))
        return nested

    def test_settle_holds_a_nested_repo_spelled_dot_GIT_inside_an_ignored_cache(self):
        rec = self.pushed_worktree()
        self.nested_upper_repo(rec["path"])
        settled = ws.settle(rec, self.root)
        self.assertEqual((settled["state"], settled["reason_code"]), ("held", "unpushed_files"), settled)
        self.assertEqual(settled["held_paths"], ["__pycache__/nested/.GIT"])

    def test_a_dot_Git_file_in_an_ignored_cache_holds(self):
        rec = self.pushed_worktree()
        os.makedirs(os.path.join(rec["path"], "__pycache__", "sub"))
        with open(os.path.join(rec["path"], "__pycache__", "sub", ".Git"), "w") as f:
            f.write("gitdir: /elsewhere\n")                 # a worktree's or submodule's .git FILE
        self.assertEqual(ws.settle(rec, self.root)["state"], "held")

    def test_cleanup_holds_an_archive_that_gained_a_dot_GIT_repo_and_deletes_nothing(self):
        rec = ws.settle(self.prepare(TID, repo=self.origin), self.root)
        self.assertEqual(rec["state"], "archived")
        ws.update_index(self.root, {**rec, "settled_at": time.time() - ws.ARCHIVE_AGE_S - 60})
        self.nested_upper_repo(rec["path"])
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        held = os.path.join(self.root, "held", TID)
        self.assertTrue(os.path.isdir(os.path.join(held, "__pycache__", "nested", ".GIT")))
        self.assertEqual(ws.read_index(self.root)[TID]["state"], "held")

    def test_plain_folder_guards_are_case_insensitive_at_settle_and_cleanup(self):
        rec = self.prepare()
        os.makedirs(os.path.join(rec["path"], "x", ".GIT"))
        settled = ws.settle(rec, self.root)
        self.assertEqual((settled["state"], settled["reason_code"]), ("held", "nested_git"))
        rec2 = ws.settle(self.prepare(TID2), self.root)
        self.assertEqual(rec2["state"], "archived")
        ws.update_index(self.root, {**rec2, "settled_at": time.time() - ws.ARCHIVE_AGE_S - 60})
        os.makedirs(os.path.join(rec2["path"], "y", ".Git"))
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertTrue(os.path.isdir(os.path.join(self.root, "held", TID2, "y", ".Git")))


class LateWriterTests(_Base):
    """Review P1: a file written after the last assessment was archived (settle) or deleted (cleanup). Archiving and
    deleting now need writer quiescence: the task's process group gone, two clean assessments a pause apart bracketed
    by identical snapshots, compared again under the lock right before the move, the detach and the deletion. The
    late writes come from injected hooks, never from real sleeps."""

    def pushed_worktree(self, tid=TID):
        return self.prepare(tid, repo=self.origin, branch="feature")

    def write(self, path, rel, text="late\n"):
        with open(os.path.join(path, rel), "w") as f:
            f.write(text)

    def assess_then(self, after_call, action):
        """Patch ws.assess so `action` runs right after its `after_call`-th call returns (a write after it looked)."""
        real, calls = ws.assess, []

        def assess(path, deadline=None):
            out = real(path, deadline)
            calls.append(path)
            if len(calls) == after_call:
                action(path)
            return out
        return mock.patch.object(ws, "assess", assess)

    def test_writers_still_running_hold_without_assessing(self):
        probes = (lambda: True, lambda: None, mock.Mock(side_effect=RuntimeError("ps failed")))
        for tid, probe in zip((TID, TID2, "t20261108120200-0000000c"), probes):
            with self.subTest(tid=tid):
                rec = self.prepare(tid, repo=self.origin)
                with mock.patch.object(ws, "assess") as assess:
                    settled = ws.settle(rec, self.root, writers_alive=probe)
                assess.assert_not_called()
                self.assertEqual((settled["state"], settled["reason_code"]), ("held", "writers_running"))

    def test_writers_gone_archives(self):
        settled = ws.settle(self.pushed_worktree(), self.root, writers_alive=lambda: False)
        self.assertEqual((settled["state"], settled["detached"]), ("archived", True))

    def test_a_file_written_during_the_pause_holds(self):
        rec = self.pushed_worktree()
        with mock.patch.object(ws, "_sleep", lambda s: self.write(rec["path"], "late.txt")):
            settled = ws.settle(rec, self.root)
        self.assertEqual((settled["state"], settled["held_paths"]), ("held", ["late.txt"]))
        self.assertTrue(os.path.exists(os.path.join(settled["path"], "late.txt")))

    def test_a_tree_that_keeps_changing_is_never_archived(self):
        rec = self.pushed_worktree()
        readme = os.path.join(rec["path"], "README.md")
        real, n = ws.assess, [0]

        def assess(path, deadline=None):         # a tracked file's mtime moves on every look: content clean, never quiet
            out = real(path, deadline)
            n[0] += 1
            os.utime(readme, ns=(n[0] * 10 ** 9, n[0] * 10 ** 9))
            return out
        with mock.patch.object(ws, "assess", assess):
            settled = ws.settle(rec, self.root, recheck_delays=(2.0, 5.0))
        self.assertEqual((settled["state"], settled["reason_code"]), ("held", "not_quiescent"), settled)
        self.assertEqual(n[0], 3)
        self.assertTrue(self.attached(settled["path"]))

    def test_a_write_after_the_second_assessment_holds(self):
        rec = self.pushed_worktree()
        with self.assess_then(2, lambda p: self.write(p, "late.txt")):
            settled = ws.settle(rec, self.root, recheck_delays=(2.0, 5.0))
        self.assertEqual((settled["state"], settled["held_paths"]), ("held", ["late.txt"]))

    def test_a_write_under_the_lock_before_the_move_holds(self):
        rec = self.pushed_worktree()
        probes = []

        def probe():                              # the second probe runs under cleanup.lock, just before the move
            probes.append(1)
            if len(probes) == 2:
                self.write(rec["path"], "late.txt")
            return False
        settled = ws.settle(rec, self.root, writers_alive=probe)
        self.assertEqual(len(probes), 2)
        self.assertEqual((settled["state"], settled["reason_code"]), ("held", "not_quiescent"), settled)
        self.assertTrue(os.path.exists(os.path.join(self.root, "held", TID, "late.txt")))
        self.assertTrue(self.attached(settled["path"]))

    def test_a_write_after_the_move_before_the_detach_moves_on_to_held(self):
        rec = self.pushed_worktree()
        real = ws._repair_worktree

        def repair(path, repo_dir):              # runs after the rename into archive/, before HEAD is detached
            real(path, repo_dir)
            if "/archive/" in path:
                self.write(path, "late.txt")
        with mock.patch.object(ws, "_repair_worktree", repair):
            settled = ws.settle(rec, self.root)
        held = os.path.join(self.root, "held", TID)
        self.assertEqual((settled["state"], settled["path"], settled["reason_code"]), ("held", held, "not_quiescent"))
        self.assertFalse(settled.get("detached"))
        self.assertTrue(self.attached(held))
        self.assertFalse(os.path.exists(os.path.join(self.root, "archive", TID)))
        self.assertTrue(os.path.exists(os.path.join(held, "late.txt")))
        self.assertIn(held, git("worktree", "list", "--porcelain", cwd=rec["repo_dir"]))

    def attached(self, path):
        return subprocess.run(["git", "symbolic-ref", "--quiet", "HEAD"], cwd=path, capture_output=True,
                              env=GIT_ENV).returncode == 0

    def old_archive(self):
        rec = ws.settle(self.prepare(TID, repo=self.origin), self.root)
        self.assertEqual(rec["state"], "archived")
        ws.update_index(self.root, {**rec, "settled_at": time.time() - ws.ARCHIVE_AGE_S - 60})
        self.sleeps.clear()
        return rec["path"]

    def test_cleanup_pauses_between_two_assessments_before_deleting(self):
        path = self.old_archive()
        self.assertEqual(ws.cleanup_archive(self.root)["deleted"], [TID])
        self.assertEqual(self.sleeps, [ws.CLEANUP_QUIESCE_S])
        self.assertFalse(os.path.exists(path))

    def test_cleanup_holds_a_file_written_after_its_last_assessment(self):
        self.old_archive()
        with self.assess_then(2, lambda p: self.write(p, "late.txt")):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertTrue(os.path.exists(os.path.join(self.root, "held", TID, "late.txt")))
        self.assertEqual(ws.read_index(self.root)[TID]["reason_code"], "not_quiescent")

    def test_cleanup_holds_a_file_written_during_its_pause(self):
        path = self.old_archive()
        with mock.patch.object(ws, "_sleep", lambda s: self.write(path, "late.txt")):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertEqual(ws.read_index(self.root)[TID]["held_paths"], ["late.txt"])

    def test_cleanup_holds_a_file_written_after_the_final_assessment_immediately_before_deletion(self):
        path = self.old_archive()
        real = ws._AdminDir

        def admin(*a, **kw):                     # resolved after the assessments, before the final snapshot
            out = real(*a, **kw)
            self.write(path, "late.txt")
            return out
        with mock.patch.object(ws, "_AdminDir", admin):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertEqual(report["errors"], [])
        self.assertTrue(os.path.exists(os.path.join(self.root, "held", TID, "late.txt")))
        rec = ws.read_index(self.root)[TID]
        self.assertEqual((rec["state"], rec["reason_code"]), ("held", "not_quiescent"))
        self.assertIn("immediately before deletion", rec["reason"])

    def test_cleanup_with_no_time_for_the_pause_keeps_the_entry_untouched(self):
        path = self.old_archive()
        with mock.patch.object(ws, "CLEANUP_QUIESCE_S", 10 ** 6):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertTrue(os.path.isdir(path))
        self.assertEqual(ws.read_index(self.root)[TID]["state"], "archived")
        self.assertTrue(report["timed_out"])

    def test_sleep_seam_is_the_modules_own(self):
        self.assertEqual(ws._sleep, self.sleeps.append)     # patched here; time.sleep (subprocess polling) is not
        self.assertNotEqual(time.sleep, self.sleeps.append)


class BranchReleaseTests(_Base):
    """Issue #92: an archived worktree frees its branch; a held one keeps it; a legacy attached archive is freed only
    when that provably loses nothing."""

    def head(self, path):
        return git("rev-parse", "HEAD", cwd=path).strip()

    def attached(self, path):
        return subprocess.run(["git", "symbolic-ref", "--quiet", "HEAD"], cwd=path, capture_output=True,
                              env=GIT_ENV).returncode == 0

    def archive_feature(self, tid=TID):
        rec = self.prepare(tid, repo=self.origin, branch="feature")
        commit = self.head(rec["path"])
        settled = ws.settle(rec, self.root)
        self.assertEqual(settled["state"], "archived")
        return settled, commit

    def test_archive_detaches_at_same_commit_and_branch_is_reusable(self):
        settled, commit = self.archive_feature()
        self.assertTrue(settled.get("detached"))
        self.assertNotIn("detach_error", settled)
        self.assertFalse(self.attached(settled["path"]))
        self.assertEqual(self.head(settled["path"]), commit)
        self.assertTrue(os.path.exists(os.path.join(settled["path"], "f.txt")))
        rec2 = self.prepare(TID2, repo="demo", branch="feature")
        self.assertEqual(git("rev-parse", "--abbrev-ref", "HEAD", cwd=rec2["path"]).strip(), "feature")
        self.assertEqual(self.head(rec2["path"]), commit)
        self.assertNotIn("freed_from_archive", rec2)

    def test_held_worktree_keeps_branch_and_refusal_names_it(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        with open(os.path.join(rec["path"], "wip.txt"), "w") as f:
            f.write("unpushed\n")
        settled = ws.settle(rec, self.root)
        self.assertEqual(settled["state"], "held")
        self.assertTrue(self.attached(settled["path"]))
        self.assertNotIn("detached", settled)
        with self.assertRaises(ws.WorkspaceError) as cm:
            self.prepare(TID2, repo="demo", branch="feature")
        msg = str(cm.exception)
        self.assertIn("held worktree with unpushed work", msg)
        self.assertIn(settled["path"], msg)
        self.assertTrue(os.path.exists(os.path.join(settled["path"], "wip.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "active", TID2)))

    def test_failed_detach_is_recorded_and_loses_nothing(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        commit = self.head(rec["path"])
        gitdir = git("rev-parse", "--absolute-git-dir", cwd=rec["path"]).strip()
        lock = os.path.join(gitdir, "HEAD.lock")              # makes git refuse to rewrite HEAD
        open(lock, "w").close()
        settled = ws.settle(rec, self.root)
        self.assertEqual(settled["state"], "archived")
        self.assertEqual(settled["path"], os.path.join(self.root, "archive", TID))
        self.assertIn("could not detach HEAD", settled["detach_error"])
        self.assertNotIn("detached", settled)
        self.assertTrue(self.attached(settled["path"]))
        self.assertEqual(self.head(settled["path"]), commit)
        ws.update_index(self.root, settled)
        self.assertIn("detach_error", ws.read_index(self.root)[TID])
        # still locked: the start-time release fails too, and the refusal says why
        with self.assertRaises(ws.WorkspaceError) as cm:
            self.prepare(TID2, repo="demo", branch="feature")
        self.assertIn("was not detached", str(cm.exception))
        os.unlink(lock)
        rec2 = self.prepare(TID2, repo="demo", branch="feature")
        self.assertEqual(rec2["freed_from_archive"], settled["path"])

    def legacy(self):
        """An archive entry from before #92: settled, then re-attached to its branch."""
        settled, commit = self.archive_feature()
        git("checkout", "-q", "feature", cwd=settled["path"])
        self.assertTrue(self.attached(settled["path"]))
        return settled["path"], commit

    def test_legacy_clean_archive_at_remote_tip_is_detached_on_start(self):
        path, commit = self.legacy()
        rec2 = self.prepare(TID2, repo="demo", branch="feature")
        self.assertEqual(rec2["freed_from_archive"], path)
        self.assertFalse(self.attached(path))
        self.assertEqual(self.head(path), commit)
        self.assertEqual(git("rev-parse", "--abbrev-ref", "HEAD", cwd=rec2["path"]).strip(), "feature")

    def test_legacy_dirty_archive_is_refused_and_untouched(self):
        path, _ = self.legacy()
        with open(os.path.join(path, "late.txt"), "w") as f:
            f.write("late\n")
        with self.assertRaises(ws.WorkspaceError) as cm:
            self.prepare(TID2, repo="demo", branch="feature")
        self.assertIn("checked out by another worktree", str(cm.exception))
        self.assertIn("untracked", str(cm.exception))
        self.assertTrue(self.attached(path))
        self.assertTrue(os.path.exists(os.path.join(path, "late.txt")))

    def test_legacy_archive_ahead_of_remote_is_refused_and_untouched(self):
        path, commit = self.legacy()
        with open(os.path.join(path, "local.txt"), "w") as f:
            f.write("local\n")
        git("add", ".", cwd=path)
        git("commit", "-q", "-m", "local only", cwd=path)
        ahead = self.head(path)
        with self.assertRaises(ws.WorkspaceError) as cm:
            self.prepare(TID2, repo="demo", branch="feature")
        self.assertIn("is not the tip of origin/feature", str(cm.exception))
        self.assertTrue(self.attached(path))
        self.assertEqual(self.head(path), ahead)

    def install_hooks(self):
        """post-checkout and reference-transaction hooks (shared by every worktree of the clone) that create a file in
        whatever worktree they run in: unpublished data if they ever ran in an archived worktree."""
        hooks = os.path.join(self.root, "repos", "demo", ".git", "hooks")
        os.makedirs(hooks, exist_ok=True)
        for name in ("post-checkout", "reference-transaction"):
            hook = os.path.join(hooks, name)
            with open(hook, "w") as f:
                f.write(f"#!/bin/sh\necho ran > \"$(git rev-parse --show-toplevel)/hook-{name}.txt\"\n")
            os.chmod(hook, 0o755)
        return [f"hook-{name}.txt" for name in ("post-checkout", "reference-transaction")]

    def test_settle_detach_runs_no_hook(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        files = self.install_hooks()
        settled = ws.settle(rec, self.root)
        self.assertTrue(settled.get("detached"), settled)
        self.assertFalse(self.attached(settled["path"]))
        for name in files:
            self.assertFalse(os.path.exists(os.path.join(settled["path"], name)), name)
        self.assertEqual(ws.pushed(settled["path"]), (True, "pushed"))

    def test_legacy_release_runs_no_hook_and_cleanup_deletes_nothing_unpublished(self):
        path, commit = self.legacy()
        files = self.install_hooks()
        rec2 = self.prepare(TID2, repo="demo", branch="feature")
        self.assertEqual(rec2["freed_from_archive"], path)
        self.assertFalse(self.attached(path))
        self.assertEqual(self.head(path), commit)
        for name in files:
            self.assertFalse(os.path.exists(os.path.join(path, name)), name)
        # the old archive is still provably published, so cleanup may delete it; nothing unpublished goes with it
        self.assertEqual(ws.pushed(path), (True, "pushed"))
        ws.update_index(self.root, {"task_id": TID, "kind": "repo", "path": path, "repo_dir": rec2["repo_dir"],
                                    "state": "archived", "settled_at": 0})
        report = ws.cleanup_archive(self.root, now=ws.ARCHIVE_AGE_S + 1)
        self.assertEqual(report["deleted"], [TID])

    def hold_cleanup_lock(self):
        """What a cleanup in its reassess-through-delete section holds; released by closing the descriptor."""
        lock = os.open(os.path.join(self.root, "cleanup.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        return lock

    def test_legacy_release_waits_for_the_cleanup_lock(self):
        """#93: the wait is bounded, and a lock that frees within the bound lets the start proceed."""
        path, _ = self.legacy()
        lock = self.hold_cleanup_lock()
        out = []
        thread = threading.Thread(target=lambda: out.append(self.prepare(TID2, repo="demo", branch="feature")))
        with mock.patch.object(ws, "CLEANUP_LOCK_WAIT_S", 20):
            try:
                thread.start()
                thread.join(1.5)
                self.assertTrue(thread.is_alive(), "start released the archive while cleanup held its lock")
                self.assertTrue(self.attached(path))
            finally:
                os.close(lock)
                thread.join(30)
        self.assertEqual(out[0]["freed_from_archive"], path)
        self.assertFalse(self.attached(path))

    def test_legacy_release_is_refused_when_the_cleanup_lock_stays_held(self):
        """#93: a cleanup that holds its lock past CLEANUP_LOCK_WAIT_S refuses the start with a retryable reason; the
        start never proceeds without the lock and leaves the archive exactly as it was."""
        path, commit = self.legacy()
        lock = self.hold_cleanup_lock()
        try:
            with mock.patch.object(ws, "CLEANUP_LOCK_WAIT_S", 0.5):
                t0 = time.monotonic()
                with self.assertRaises(ws.WorkspaceError) as cm:
                    self.prepare(TID2, repo="demo", branch="feature")
                waited = time.monotonic() - t0
        finally:
            os.close(lock)
        msg = str(cm.exception)
        self.assertIn("archive cleanup is running; retry in a minute", msg)
        self.assertIn("'feature'", msg)
        self.assertIn(path, msg)
        self.assertGreaterEqual(waited, 0.5)
        self.assertLess(waited, 10, "the start kept waiting after the limit")
        self.assertTrue(self.attached(path))
        self.assertEqual(self.head(path), commit)
        self.assertFalse(os.path.lexists(os.path.join(self.root, "active", TID2)))
        # the refusal is retryable: with the lock free, the same start succeeds (and left no lock of its own behind)
        rec2 = self.prepare(TID2, repo="demo", branch="feature")
        self.assertEqual(rec2["freed_from_archive"], path)
        self.assertFalse(self.attached(path))

    def test_cleanup_lock_poll_never_takes_the_lock_after_giving_up(self):
        lock = self.hold_cleanup_lock()
        try:
            with self.assertRaises(ws.CleanupBusyError):
                with ws._cleanup_lock(self.root, timeout=0.2):
                    self.fail("entered the locked section while another holder had cleanup.lock")
        finally:
            os.close(lock)
        with ws._cleanup_lock(self.root, timeout=0.2):      # free now: acquired at once
            with self.assertRaises(ws.CleanupBusyError):    # and held by us: a second bounded taker is refused
                with ws._cleanup_lock(self.root, timeout=0.2):
                    pass

    def test_narrowed_refspec_and_force_moved_remote_is_refused(self):
        path, commit = self.legacy()
        repo_dir = os.path.join(self.root, "repos", "demo")
        git("config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main", cwd=repo_dir)
        main = git("rev-parse", "refs/heads/main", cwd=self.origin).strip()
        git("update-ref", "refs/heads/feature", main, cwd=self.origin)     # force-moved: commit is now unpublished
        self.assertEqual(git("rev-parse", "refs/remotes/origin/feature", cwd=repo_dir).strip(), commit)  # stale
        with self.assertRaises(ws.WorkspaceError) as cm:
            self.prepare(TID2, repo="demo", branch="feature")
        self.assertIn("is not the tip of origin/feature", str(cm.exception))
        self.assertTrue(self.attached(path))
        self.assertEqual(self.head(path), commit)

    def test_failed_fetch_refuses_release(self):
        path, _ = self.legacy()
        real_git = ws._git

        def failing_fetch(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            if args[:2] == ["fetch", "--prune"] and "+refs/heads/*:refs/remotes/origin/*" in args:
                raise ws.WorkspaceError("simulated network failure")
            return real_git(args, cwd=cwd, timeout=timeout, **kw)

        with mock.patch.object(ws, "_git", side_effect=failing_fetch):
            with self.assertRaises(ws.WorkspaceError) as cm:
                self.prepare(TID2, repo="demo", branch="feature")
        self.assertIn("not proven current", str(cm.exception))
        self.assertTrue(self.attached(path))

    def test_archive_symlinked_to_active_is_refused(self):
        rec = self.prepare(repo=self.origin, branch="feature")       # still running in active/
        archive = os.path.join(self.root, "archive")
        os.rmdir(archive)
        os.symlink(os.path.join(self.root, "active"), archive)
        with self.assertRaises(ws.WorkspaceError) as cm:
            self.prepare(TID2, repo="demo", branch="feature")
        self.assertIn("symlink", str(cm.exception))
        self.assertTrue(self.attached(rec["path"]))
        self.assertFalse(os.path.exists(os.path.join(self.root, "active", TID2)))

    def test_archive_entry_replaced_during_assessment_is_not_detached(self):
        path, _ = self.legacy()
        aside = os.path.join(self.tmp, "aside")
        real_git = ws._git

        def swap_after_status(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            out = real_git(args, cwd=cwd, timeout=timeout, **kw)
            if "status" in args[:2] and cwd == path and not os.path.exists(aside):
                os.rename(path, aside)
                shutil.copytree(aside, path, symlinks=True)        # same name, same content, another directory
            return out

        with mock.patch.object(ws, "_git", side_effect=swap_after_status):
            with self.assertRaises(ws.WorkspaceError) as cm:
                self.prepare(TID2, repo="demo", branch="feature")
        self.assertIn("changed while it was being assessed", str(cm.exception))
        self.assertTrue(self.attached(path))

    def test_active_worktree_keeps_original_refusal(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        with self.assertRaises(ws.WorkspaceError) as cm:
            self.prepare(TID2, repo="demo", branch="feature")
        self.assertIn("wait for that task", str(cm.exception))
        self.assertTrue(self.attached(rec["path"]))


class CleanupTests(_Base):
    def archived(self, tid, age_s, kind="folder"):
        """An archive/<tid> entry with an index record settled age_s ago."""
        if kind == "repo":
            rec = ws.settle(self.prepare(tid, repo=self.origin), self.root)
            self.assertEqual(rec["state"], "archived")
        else:
            rec = ws.settle(self.prepare(tid), self.root)
        rec["settled_at"] = time.time() - age_s
        ws.update_index(self.root, rec)
        return rec["path"]

    def test_deletes_only_old_recorded_archive_entries(self):
        week = ws.ARCHIVE_AGE_S
        old = self.archived(TID, week + 60, kind="repo")
        young = self.archived(TID2, week - 60)
        arch = os.path.join(self.root, "archive")
        unrecorded = os.path.join(arch, "t20261108120200-0000000c")
        os.mkdir(unrecorded)
        stray = os.path.join(arch, "notes")
        os.mkdir(stray)
        plain = os.path.join(arch, "t20261108120300-0000000d")
        open(plain, "w").close()                                  # a file, not a directory
        # held/, repos/, services/: never visited, however old their records say they are
        held_dir = os.path.join(self.root, "held", "t20261108120400-0000000e")
        os.mkdir(held_dir)
        ws.update_index(self.root, {"task_id": "t20261108120400-0000000e", "state": "held", "settled_at": 0, "path": held_dir})
        services = os.path.join(self.root, "services", "context-engine")
        os.makedirs(services)
        # a symlink in archive/ named like a task id, pointing at the held dir, with an old archive record: refused
        link = os.path.join(arch, "t20261108120500-0000000f")
        os.symlink(held_dir, link)
        ws.update_index(self.root, {"task_id": "t20261108120500-0000000f", "state": "archived", "settled_at": 0, "path": link})
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [TID])
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.isdir(young))
        self.assertEqual(report["kept"], 1)
        self.assertTrue(os.path.isdir(unrecorded))
        self.assertTrue(os.path.isdir(stray))
        self.assertTrue(os.path.exists(plain))
        self.assertTrue(os.path.isdir(held_dir))
        self.assertTrue(os.path.islink(link))
        self.assertTrue(os.path.isdir(services))
        self.assertTrue(os.path.isdir(os.path.join(self.root, "repos", "demo")))
        refused = " ".join(report["refused"])
        for needle in ("no archive record", "not a task id", "not a directory", "symlink"):
            self.assertIn(needle, refused)
        self.assertEqual(report["errors"], [])
        self.assertEqual(ws.read_index(self.root)[TID]["state"], "deleted")
        self.assertNotIn(old, git("worktree", "list", "--porcelain", cwd=os.path.join(self.root, "repos", "demo")))
        # a second run finds nothing more to delete
        self.assertEqual(ws.cleanup_archive(self.root)["deleted"], [])

    def test_max_deletions_bounds_one_call(self):
        week = ws.ARCHIVE_AGE_S
        for tid in (TID, TID2, "t20261108120200-0000000c"):
            self.archived(tid, week + 60)
        report = ws.cleanup_archive(self.root, max_deletions=2)
        self.assertEqual(len(report["deleted"]), 2)
        self.assertEqual(report["kept"], 1)
        self.assertEqual(len(ws.cleanup_archive(self.root)["deleted"]), 1)

    def test_cleanup_time_budget_counts_held_reassessments(self):
        for tid in (TID, TID2):
            path = self.archived(tid, ws.ARCHIVE_AGE_S + 60)
            os.makedirs(os.path.join(path, ".git"))
        with mock.patch.object(ws.time, "monotonic", side_effect=[0, 0, 2]):
            report = ws.cleanup_archive(self.root, max_seconds=1)
        self.assertEqual(len([r for r in ws.read_index(self.root).values() if r["state"] == "held"]), 1)
        self.assertEqual(report["kept"], 2)

    def hanging_fetch_git(self):
        """A git whose `fetch` never returns (exec sleep: the subprocess timeout kills the sleep itself, so no orphan
        keeps the captured pipes open); every other command is the real git. A fetch arrives as
        `-c gc.auto=0 -c maintenance.auto=false fetch ...` (#93 round 4), so the subcommand is the first non -c word."""
        script = os.path.join(self.tmp, "git-hanging-fetch")
        with open(script, "w") as f:
            f.write('#!/bin/sh\nsub=; skip=; for a in "$@"; do\n'
                    '  if [ -n "$skip" ]; then skip=; elif [ "$a" = -c ]; then skip=1; else sub=$a; break; fi\n'
                    'done\nif [ "$sub" = fetch ]; then exec sleep 60; fi\nexec git "$@"\n')
        os.chmod(script, 0o755)
        return script

    def test_hung_fetch_in_cleanup_times_out_within_the_budget_and_keeps_the_entry(self):
        """#93: the run budget is each git call's timeout too. A hung fetch ends at the budget, the entry it was
        assessing is neither deleted nor moved to held/, later entries are kept, and the run returns in time."""
        first = self.archived(TID, ws.ARCHIVE_AGE_S + 60, kind="repo")
        second = self.archived(TID2, ws.ARCHIVE_AGE_S + 60, kind="repo")
        before = {tid: ws.read_index(self.root)[tid] for tid in (TID, TID2)}
        timeouts, real_git = [], ws._git

        def recording_git(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            if args[0] == "fetch":
                timeouts.append(timeout)
            return real_git(args, cwd=cwd, timeout=timeout, **kw)

        budget = 2
        with mock.patch.object(ws, "GIT", self.hanging_fetch_git()), \
                mock.patch.object(ws, "_git", side_effect=recording_git):
            t0 = time.monotonic()
            report = ws.cleanup_archive(self.root, max_seconds=budget)
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, budget + 5, "cleanup held its lock past the budget")
        self.assertEqual(len(timeouts), 1)                   # the second entry was not even started
        self.assertGreater(timeouts[0], 0)
        self.assertLessEqual(timeouts[0], budget)            # min(FETCH_TIMEOUT_S, time left), not the 300 s cap
        self.assertEqual(report["deleted"], [])
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["kept"], 2)
        self.assertEqual(len(report["timed_out"]), 1)
        self.assertIn(TID, report["timed_out"][0])
        self.assertIn("did not finish within", report["timed_out"][0])
        for path in (first, second):
            self.assertTrue(os.path.isdir(path))
            self.assertTrue(os.path.exists(os.path.join(path, "README.md")))
        self.assertEqual(os.listdir(os.path.join(self.root, "held")), [])
        self.assertEqual({tid: ws.read_index(self.root)[tid] for tid in (TID, TID2)}, before)
        # with a working git the same entries are deleted by the next run
        self.assertEqual(ws.cleanup_archive(self.root)["deleted"], [TID, TID2])

    def test_no_budget_left_skips_the_git_call_instead_of_starting_it(self):
        with self.assertRaises(ws.GitTimeoutError):
            ws._within(time.monotonic() - 1, ws.FETCH_TIMEOUT_S)
        self.assertEqual(ws._within(None, 7), 7)
        self.assertLessEqual(ws._within(time.monotonic() + 1, ws.FETCH_TIMEOUT_S), 1)
        self.assertEqual(ws._within(time.monotonic() + 1000, 7), 7)

    def test_settle_holds_a_worktree_whose_assessment_timed_out(self):
        rec = self.prepare(TID, repo=self.origin)
        real_git = ws._git

        def timing_out_fetch(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            if args[0] == "fetch":
                raise ws.GitTimeoutError("git fetch did not finish within 300 s")
            return real_git(args, cwd=cwd, timeout=timeout, **kw)

        with mock.patch.object(ws, "_git", side_effect=timing_out_fetch):
            self.assertEqual(ws.pushed(rec["path"])[0], None)
            settled = ws.settle(rec, self.root)
        self.assertEqual(settled["state"], "held")          # unknown is held at settle, never archived
        self.assertIn("in time", settled["reason"])

    def test_archive_dir_itself_must_be_real(self):
        ws.ensure_root(self.root)
        arch = os.path.join(self.root, "archive")
        shutil.rmtree(arch)
        os.symlink(os.path.join(self.root, "held"), arch)
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertTrue(report["errors"])

    def test_changed_archived_worktree_is_moved_to_held_before_cleanup(self):
        path = self.archived(TID, ws.ARCHIVE_AGE_S + 60, kind="repo")
        with open(os.path.join(path, "late.txt"), "w") as f:
            f.write("created after archival\n")
        report = ws.cleanup_archive(self.root)
        held = os.path.join(self.root, "held", TID)
        self.assertEqual(report["deleted"], [])
        self.assertTrue(os.path.exists(os.path.join(held, "late.txt")))
        self.assertEqual(ws.read_index(self.root)[TID]["state"], "held")

    def test_archive_ancestor_swap_cannot_delete_held_workspace(self):
        archived = self.archived(TID, ws.ARCHIVE_AGE_S + 60)
        held = os.path.join(self.root, "held", TID)
        shutil.copytree(archived, held)
        replacement = os.path.join(self.tmp, "original-archive")
        archive = os.path.join(self.root, "archive")
        real_islink = os.path.islink
        real_stat = os.stat
        entry_checks = 0
        swapped = False

        def swap_archive():
            nonlocal swapped
            if not swapped:
                swapped = True
                os.rename(archive, replacement)
                os.symlink(os.path.join(self.root, "held"), archive)

        def islink_then_swap(target):
            nonlocal entry_checks
            result = real_islink(target)
            if target == archived:
                entry_checks += 1
                if entry_checks == 2:  # old implementation: after validation, immediately before rmtree
                    swap_archive()
            return result

        def stat_then_swap(target, *args, **kwargs):
            result = real_stat(target, *args, **kwargs)
            if target == archived and kwargs.get("follow_symlinks") is False:
                swap_archive()  # descriptor implementation: after opening the entry, at its identity check
            return result

        with mock.patch.object(ws.os.path, "islink", side_effect=islink_then_swap), \
                mock.patch.object(ws.os, "stat", side_effect=stat_then_swap):
            report = ws.cleanup_archive(self.root)
        self.assertTrue(swapped)
        # archive/ now points at held/, so the path-identity checks before the quarantine rename (and after it) no
        # longer find the opened entry at its path: refused, nothing deleted anywhere.
        self.assertEqual(report["deleted"], [])
        self.assertIn("refusing deletion", " ".join(report["errors"]))
        self.assertTrue(os.path.isdir(os.path.join(replacement, TID)))
        self.assertTrue(os.path.isdir(held))
        self.assertFalse(os.path.islink(held))

    def unpushed_commit_in_archive(self, tid):
        """An old archived repo entry that has since gained a commit on its detached HEAD (unpublished work the
        reassessment must hold). Returns (path, sha)."""
        path = self.archived(tid, ws.ARCHIVE_AGE_S + 60, kind="repo")
        with open(os.path.join(path, "late.txt"), "w") as f:
            f.write("unpublished\n")
        git("add", ".", cwd=path)
        git("commit", "-q", "-m", "unpublished", cwd=path)
        return path, git("rev-parse", "HEAD", cwd=path).strip()

    def exhaust_budget_after_reassessment(self, budget):
        """Patches for one cleanup run: time.monotonic jumps past `budget` the moment assess() returns, so the entry it
        assessed is handled with no budget left (the reviewer's reproduction of the held-worktree data loss)."""
        real_monotonic, real_assess, offset = time.monotonic, ws.assess, [0.0]

        def pushed_then_exhaust(path, deadline=None):
            result = real_assess(path, deadline=deadline)
            offset[0] = budget + 1
            return result

        return (mock.patch.object(ws.time, "monotonic", side_effect=lambda: real_monotonic() + offset[0]),
                mock.patch.object(ws, "assess", side_effect=pushed_then_exhaust))

    def assert_valid_held_worktree(self, held, sha, repo_dir):
        """held is a working worktree of repo_dir at sha, and sha survives an aggressive gc of the clone."""
        self.assertEqual(git("rev-parse", "HEAD", cwd=held).strip(), sha)
        git("status", "--porcelain", cwd=held)
        self.assertIn(f"worktree {held}\n", git("worktree", "list", "--porcelain", cwd=repo_dir))
        self.assertNotIn("prunable", git("worktree", "list", "--porcelain", cwd=repo_dir))
        git("reflog", "expire", "--expire=now", "--all", cwd=repo_dir)
        git("gc", "-q", "--prune=now", cwd=repo_dir)
        git("cat-file", "-e", sha + "^{commit}", cwd=repo_dir)
        self.assertEqual(git("rev-parse", "HEAD", cwd=held).strip(), sha)

    def test_held_move_with_no_budget_left_still_repairs_the_registry_so_a_later_prune_cannot_break_it(self):
        """#93 review (data loss): reassessment finds unpublished work just before the deadline. The move to held/
        must still repair the clone's registry; otherwise a later cleanup's `git worktree prune` deletes the held
        worktree's admin dir (index, detached HEAD, reflog) and its unpublished commit becomes garbage."""
        first, sha = self.unpushed_commit_in_archive(TID)
        self.archived(TID2, ws.ARCHIVE_AGE_S + 60, kind="repo")      # clean: deleted (and pruned) by the second run
        repo_dir = ws.read_index(self.root)[TID]["repo_dir"]
        clock, pushed = self.exhaust_budget_after_reassessment(budget=30)
        with clock, pushed:
            report = ws.cleanup_archive(self.root, max_seconds=30)
        held = os.path.join(self.root, "held", TID)
        self.assertEqual(report["deleted"], [])
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["kept"], 2)                            # TID held, TID2 not started (budget gone)
        self.assertEqual(ws.read_index(self.root)[TID]["state"], "held")
        self.assertTrue(os.path.isdir(held))
        self.assertFalse(os.path.exists(first))
        listing = git("worktree", "list", "--porcelain", cwd=repo_dir)
        self.assertIn(f"worktree {held}\n", listing)                 # registry repaired despite the exhausted budget
        self.assertNotIn(f"worktree {first}\n", listing)
        second = ws.cleanup_archive(self.root)                        # deletes TID2 and prunes the clone's registry
        self.assertEqual(second["deleted"], [TID2])
        self.assertEqual(second["errors"], [])
        self.assert_valid_held_worktree(held, sha, repo_dir)
        self.assertTrue(os.path.exists(os.path.join(held, "late.txt")))

    def admin_dir(self, worktree):
        with open(os.path.join(worktree, ".git")) as f:
            return f.read().split("gitdir: ", 1)[1].strip()

    def age_and_gc(self, repo_dir, admin):
        """What an auto-gc does to worktree metadata a year old: `git gc` runs `git worktree prune` with
        gc.worktreePruneExpire (default 3 months), dropping entries whose path is missing; then everything
        unreachable goes."""
        old = time.time() - 365 * 24 * 3600
        for leaf in ("index", "gitdir", "HEAD"):
            if os.path.exists(os.path.join(admin, leaf)):
                os.utime(os.path.join(admin, leaf), (old, old))
        git("reflog", "expire", "--expire=now", "--all", cwd=repo_dir)
        git("gc", "-q", "--prune=now", cwd=repo_dir)

    def clean_archive(self, tid):
        return self.archived(tid, ws.ARCHIVE_AGE_S + 60, kind="repo")

    def test_repair_that_wrote_the_registry_then_timed_out_keeps_the_entry_held(self):
        """#93 review finding 1: a repair can time out after it has written the registry. The old rollback renamed the
        worktree back to archive/ under a registry naming held/, and the next prune deleted its admin dir. Now there
        is no rollback: it stays in held/ (never deleted), the failure is recorded and reported, and it survives
        later cleanups and an aggressive gc."""
        first, sha = self.unpushed_commit_in_archive(TID)
        repo_dir = ws.read_index(self.root)[TID]["repo_dir"]
        real_git = ws._git

        def repair_then_timeout(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            out = real_git(args, cwd=cwd, timeout=timeout, **kw)
            if args[:2] == ["worktree", "repair"]:
                raise ws.GitTimeoutError("git worktree did not finish within 60 s")
            return out

        with mock.patch.object(ws, "_git", side_effect=repair_then_timeout):
            report = ws.cleanup_archive(self.root)
        held = os.path.join(self.root, "held", TID)
        self.assertEqual(report["deleted"], [])
        self.assertEqual(len(report["errors"]), 1)
        self.assertIn(TID, report["errors"][0])
        self.assertIn("repair", report["errors"][0])
        self.assertFalse(os.path.exists(first))
        rec = ws.read_index(self.root)[TID]
        self.assertEqual((rec["state"], rec["path"]), ("held", held))
        self.assertIn("repair_error", rec)
        # a later cleanup deletes another entry of the same clone, then gc runs: the held worktree is intact
        self.clean_archive(TID2)
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [TID2])
        self.assertEqual(report["errors"], [])
        self.assertNotIn("repair_error", ws.read_index(self.root)[TID])     # registry right: the record is cleared
        self.age_and_gc(repo_dir, self.admin_dir(held))
        self.assert_valid_held_worktree(held, sha, repo_dir)

    def test_failed_repair_leaves_a_stale_entry_that_survives_and_is_repaired_later(self):
        """A held move whose repair fails outright keeps the worktree in held/ with a stale registry entry. Nothing
        prunes it: not the deletion of another entry, not gc on year-old metadata. The next cleanup repairs it."""
        first, sha = self.unpushed_commit_in_archive(TID)
        self.clean_archive(TID2)
        repo_dir = ws.read_index(self.root)[TID]["repo_dir"]
        real_git = ws._git

        def failing_repair(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            if args[:2] == ["worktree", "repair"]:
                raise ws.WorkspaceError("git worktree failed (exit 1): simulated")
            return real_git(args, cwd=cwd, timeout=timeout, **kw)

        with mock.patch.object(ws, "_git", side_effect=failing_repair):
            report = ws.cleanup_archive(self.root)
        held = os.path.join(self.root, "held", TID)
        self.assertEqual(report["deleted"], [TID2])
        self.assertEqual(len(report["errors"]), 1)
        self.assertIn("repair", report["errors"][0])
        self.assertEqual(ws.read_index(self.root)[TID]["state"], "held")
        self.assertIn("repair_error", ws.read_index(self.root)[TID])
        self.assertIn(f"worktree {first}\n", git("worktree", "list", "--porcelain", cwd=repo_dir))   # stale, kept
        self.age_and_gc(repo_dir, self.admin_dir(held))
        self.assertTrue(os.path.isdir(self.admin_dir(held)))
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["repaired"], [held])
        self.assertEqual(report["errors"], [])
        self.assertNotIn("repair_error", ws.read_index(self.root)[TID])
        self.assert_valid_held_worktree(held, sha, repo_dir)

    def test_clones_are_protected_from_gc_pruning_worktree_metadata(self):
        """#93 review finding 2: the auto-gc a fetch can start runs `git worktree prune` with gc.worktreePruneExpire
        (3 months) and drops a moved, unrepaired worktree's admin dir. Every managed clone sets it to never: on
        clone, and on prepare (before the fetch) for a clone that lacks it."""
        rec = self.prepare(TID, repo=self.origin)
        repo_dir = rec["repo_dir"]
        self.assertEqual(git("config", "--local", "--get", "gc.worktreePruneExpire", cwd=repo_dir).strip(), "never")
        git("config", "--local", "--unset", "gc.worktreePruneExpire", cwd=repo_dir)
        calls, real_git = [], ws._git

        def recording_git(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            calls.append(list(args))
            return real_git(args, cwd=cwd, timeout=timeout, **kw)

        with mock.patch.object(ws, "_git", side_effect=recording_git):
            self.prepare(TID2, repo="demo")
        self.assertEqual(git("config", "--local", "--get", "gc.worktreePruneExpire", cwd=repo_dir).strip(), "never")
        fetches = [i for i, c in enumerate(calls) if c[0] == "fetch"]
        config = [i for i, c in enumerate(calls) if c[:2] == ["config", "--local"]]
        self.assertTrue(fetches and config and config[0] < fetches[0])
        # aged metadata of a worktree moved without a repair survives gc; without the setting the same gc drops it
        with open(os.path.join(rec["path"], "w.txt"), "w") as f:
            f.write("unpublished\n")
        git("add", ".", cwd=rec["path"])
        git("commit", "-q", "-m", "w", cwd=rec["path"])
        sha = git("rev-parse", "HEAD", cwd=rec["path"]).strip()
        held = os.path.join(self.root, "held", TID)
        os.rename(rec["path"], held)
        admin = self.admin_dir(held)
        self.age_and_gc(repo_dir, admin)
        self.assertTrue(os.path.isdir(admin))
        git("cat-file", "-e", sha + "^{commit}", cwd=repo_dir)
        git("config", "--local", "--unset", "gc.worktreePruneExpire", cwd=repo_dir)
        self.age_and_gc(repo_dir, admin)
        self.assertFalse(os.path.isdir(admin))           # the reproduction: default gc deletes it

    def test_cleanup_protects_every_clone_and_never_runs_worktree_prune(self):
        """No code path runs `git worktree prune` (or gc): a git wrapper logs every invocation over a full lifecycle
        (prepare, settle to archive and held, cleanup deleting one and holding one), and the source never names it."""
        log = os.path.join(self.tmp, "git.log")
        wrapper = os.path.join(self.tmp, "git-logging")
        with open(wrapper, "w") as f:
            f.write(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nexec git "$@"\n')
        os.chmod(wrapper, 0o755)
        with mock.patch.object(ws, "GIT", wrapper):
            self.unpushed_commit_in_archive(TID)
            self.clean_archive(TID2)
            rec = self.prepare("t20261108120200-0000000c", repo="demo")
            with open(os.path.join(rec["path"], "x.txt"), "w") as f:
                f.write("x")
            self.assertEqual(ws.settle(rec, self.root)["state"], "held")
            git("config", "--local", "--unset", "gc.worktreePruneExpire", cwd=rec["repo_dir"])
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [TID2])
        self.assertEqual(report["errors"], [])
        self.assertEqual(git("config", "--local", "--get", "gc.worktreePruneExpire", cwd=rec["repo_dir"]).strip(),
                         "never")
        with open(log) as f:
            lines = f.read().splitlines()
        self.assertTrue(any(line.startswith("worktree repair") for line in lines))
        self.assertFalse([line for line in lines if "worktree prune" in line or line.split()[:1] == ["gc"]])
        with open(ws.__file__) as f:
            source = f.read()
        self.assertNotIn('"worktree", "prune"', source)
        self.assertNotIn("'worktree', 'prune'", source)
        self.assertNotIn('["gc"', source)

    def test_deletion_removes_only_its_own_admin_dir(self):
        """The deleted worktree's admin dir goes; a stale entry of another worktree (moved, unrepaired) stays."""
        path = self.clean_archive(TID)
        repo_dir = ws.read_index(self.root)[TID]["repo_dir"]
        admin = self.admin_dir(path)
        other = self.prepare(TID2, repo="demo")
        other_admin = self.admin_dir(other["path"])
        with mock.patch.object(ws, "repair_registry", return_value={"repaired": [], "errors": [], "skipped": []}):
            os.rename(other["path"], os.path.join(self.tmp, "elsewhere"))           # stale: path missing
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [TID])
        self.assertFalse(os.path.exists(admin))
        self.assertTrue(os.path.isdir(other_admin))
        self.assertIn("prunable", git("worktree", "list", "--porcelain", cwd=repo_dir))

    def test_archive_whose_admin_dir_names_another_path_is_not_deleted(self):
        path = self.clean_archive(TID)
        admin = self.admin_dir(path)
        with open(os.path.join(admin, "gitdir"), "w") as f:
            f.write(os.path.join(self.tmp, "somewhere-else", ".git") + "\n")
        with mock.patch.object(ws, "repair_registry", return_value={"repaired": [], "errors": [], "skipped": []}):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertIn("left alone", report["errors"][0])
        self.assertTrue(os.path.isdir(path))
        self.assertTrue(os.path.isdir(admin))
        # the normal run repairs the entry first, then deletes it
        report = ws.cleanup_archive(self.root)
        self.assertEqual((report["repaired"], report["deleted"], report["errors"]), ([path], [TID], []))
        self.assertFalse(os.path.exists(admin))

    def test_move_between_cleanup_scan_and_deletion_cannot_lose_the_moved_worktree(self):
        """#93 review finding 3: cleanup lists the registry, a settle renames a worktree, cleanup prunes: the moved
        worktree lost its admin dir. Now nothing prunes: a bare rename (what the unlocked settle did) after the
        cleanup's listing leaves its admin dir in place, and the next run repairs the registry entry."""
        self.clean_archive(TID)
        rec = self.prepare(TID2, repo="demo")
        repo_dir = rec["repo_dir"]
        with open(os.path.join(rec["path"], "w.txt"), "w") as f:
            f.write("unpublished\n")
        git("add", ".", cwd=rec["path"])
        git("commit", "-q", "-m", "w", cwd=rec["path"])
        sha = git("rev-parse", "HEAD", cwd=rec["path"]).strip()
        held = os.path.join(self.root, "held", TID2)
        real_git, moved = ws._git, []

        def settle_move():          # what an unlocked settle did: rename, registry not yet repaired
            if not moved:
                os.rename(rec["path"], held)
                moved.append(held)

        def move_before_prune(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            if args[:2] == ["worktree", "prune"]:
                settle_move()        # the reviewer's interleave: after the cleanup listed the registry
            return real_git(args, cwd=cwd, timeout=timeout, **kw)

        with mock.patch.object(ws, "_git", side_effect=move_before_prune):
            report = ws.cleanup_archive(self.root)
        settle_move()                # no prune exists any more: the move simply lands after the run
        self.assertEqual(report["deleted"], [TID])
        self.assertTrue(os.path.isdir(self.admin_dir(held)))
        self.age_and_gc(repo_dir, self.admin_dir(held))
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["repaired"], [held])
        self.assert_valid_held_worktree(held, sha, repo_dir)

    def test_settle_waits_for_the_cleanup_lock_and_defers_when_it_stays_held(self):
        """#93 finding 3: settle()'s move takes cleanup.lock (bounded). Busy: the folder stays in active/, marked
        settle_deferred, and the next cleanup settles it with a correct registry."""
        rec = self.prepare(TID, repo=self.origin)
        with open(os.path.join(rec["path"], "w.txt"), "w") as f:
            f.write("unpublished\n")
        fd = os.open(os.path.join(self.root, "cleanup.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            t0 = time.monotonic()
            out = ws.settle(rec, self.root, lock_wait=0.3)
            self.assertLess(time.monotonic() - t0, 10)
        finally:
            os.close(fd)
        self.assertEqual(out["state"], "active")
        self.assertTrue(out["settle_deferred"])
        self.assertIn("cleanup", out["error"])
        self.assertTrue(os.path.isdir(rec["path"]))
        ws.update_index(self.root, out)
        report = ws.cleanup_archive(self.root)
        held = os.path.join(self.root, "held", TID)
        self.assertEqual(report["settled"], [TID])
        self.assertEqual(report["errors"], [])
        done = ws.read_index(self.root)[TID]
        self.assertEqual((done["state"], done["path"]), ("held", held))
        self.assertNotIn("settle_deferred", done)
        self.assertIn(f"worktree {held}\n", git("worktree", "list", "--porcelain", cwd=rec["repo_dir"]))
        self.assertTrue(os.path.exists(os.path.join(held, "w.txt")))
        # the runner's own retry with its stale record finds the settled one instead of calling it missing
        self.assertEqual(ws.settle(out, self.root)["state"], "held")

    def test_settle_with_a_failed_repair_records_it_and_cleanup_repairs_it(self):
        rec = self.prepare(TID, repo=self.origin)
        real_git = ws._git

        def failing_repair(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            if args[:2] == ["worktree", "repair"]:
                raise ws.GitTimeoutError("git worktree did not finish within 60 s")
            return real_git(args, cwd=cwd, timeout=timeout, **kw)

        with mock.patch.object(ws, "_git", side_effect=failing_repair):
            out = ws.settle(rec, self.root)
        self.assertEqual(out["state"], "archived")
        self.assertIn("repair_error", out)
        ws.update_index(self.root, out)
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["repaired"], [out["path"]])
        self.assertNotIn("repair_error", ws.read_index(self.root)[TID])
        self.assertIn(f"worktree {out['path']}\n", git("worktree", "list", "--porcelain", cwd=rec["repo_dir"]))

    def test_start_repairs_its_clone_registry_when_cleanup_is_idle(self):
        rec = self.prepare(TID, repo=self.origin)
        moved = os.path.join(self.root, "held", TID)
        os.rename(rec["path"], moved)
        self.prepare(TID2, repo="demo")
        self.assertIn(f"worktree {moved}\n", git("worktree", "list", "--porcelain", cwd=rec["repo_dir"]))

    def test_record_without_settled_time_or_wrong_state_is_kept(self):
        path = self.archived(TID, ws.ARCHIVE_AGE_S + 60)
        ws.update_index(self.root, {"task_id": TID, "state": "held", "settled_at": 0, "path": path})
        self.assertEqual(ws.cleanup_archive(self.root)["deleted"], [])
        ws.update_index(self.root, {"task_id": TID, "state": "archived", "path": path})
        self.assertEqual(ws.cleanup_archive(self.root)["deleted"], [])
        self.assertTrue(os.path.isdir(path))



TID3 = "t20261108120300-0000000d"


class RegistryOwnershipTests(_Base):
    """#93 round 3: a repair or a deletion never takes an admin dir from the worktree that validly owns it, and the
    registry prepass is bounded (deadline, order, backoff)."""
    archived = CleanupTests.archived
    admin_dir = CleanupTests.admin_dir

    def impostor(self, b_commit):
        """The reviewer's reproduction: archived A (old, clean) whose .git file is a copy of active B's. B optionally
        has an unpublished commit on its HEAD. Returns (a_path, b_path, b_admin, b_head, repo_dir)."""
        a = self.archived(TID, ws.ARCHIVE_AGE_S + 60, kind="repo")
        b = self.prepare(TID2, repo="demo")["path"]
        if b_commit:
            with open(os.path.join(b, "b.txt"), "w") as f:
                f.write("only in B\n")
            git("add", ".", cwd=b)
            git("commit", "-q", "-m", "b", cwd=b)
        shutil.copyfile(os.path.join(b, ".git"), os.path.join(a, ".git"))
        return a, b, self.admin_dir(b), git("rev-parse", "HEAD", cwd=b).strip(), ws.read_index(self.root)[TID]["repo_dir"]

    def assert_b_intact(self, b, b_admin, b_head, repo_dir):
        self.assertTrue(os.path.isdir(b_admin))
        with open(os.path.join(b_admin, "gitdir")) as f:
            self.assertEqual(os.path.normpath(f.read().strip()), os.path.join(b, ".git"))     # backlink untouched
        git("reflog", "expire", "--expire=now", "--all", cwd=repo_dir)
        git("gc", "-q", "--prune=now", cwd=repo_dir)
        git("status", "--porcelain", cwd=b)                                                   # still a valid repo
        self.assertEqual(git("rev-parse", "HEAD", cwd=b).strip(), b_head)
        git("cat-file", "-e", b_head + "^{commit}", cwd=repo_dir)
        self.assertIn(f"worktree {b}\n", git("worktree", "list", "--porcelain", cwd=repo_dir))

    def test_impostor_with_unpublished_owner_is_held_and_never_takes_the_admin_dir(self):
        a, b, b_admin, b_head, repo_dir = self.impostor(b_commit=True)
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertEqual(report["repaired"], [])
        conflicts = [e for e in report["errors"] if b in e and "belongs to" in e]
        self.assertTrue(conflicts, report["errors"])           # loud, naming both paths
        rec = ws.read_index(self.root)[TID]
        self.assertIn(rec["state"], ("archived", "held"))
        self.assertTrue(os.path.isdir(rec["path"]))            # A's files are kept, wherever they are
        self.assertTrue(any(rec["path"] in e for e in conflicts), (rec["path"], conflicts))
        self.assertTrue(rec.get("registry_conflict") or rec.get("repair_error"))
        self.assert_b_intact(b, b_admin, b_head, repo_dir)
        ws.cleanup_archive(self.root)                          # and again: a second run neither steals nor deletes
        self.assert_b_intact(b, b_admin, b_head, repo_dir)

    def test_impostor_of_a_clean_owner_is_not_deleted_and_the_owner_keeps_its_admin_dir(self):
        a, b, b_admin, b_head, repo_dir = self.impostor(b_commit=False)
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertEqual(report["repaired"], [])
        self.assertTrue(any("belongs to" in e and a in e and b in e for e in report["errors"]), report["errors"])
        self.assertIn("registry_conflict", ws.read_index(self.root)[TID])
        self.assertTrue(os.path.isdir(a))
        self.assert_b_intact(b, b_admin, b_head, repo_dir)

    def test_deletion_refuses_an_admin_dir_another_worktree_names_even_when_its_backlink_was_stolen(self):
        """The state a wrong repair used to leave: B's admin dir backlink rewritten to A. A's deletion must not take B's
        admin dir, because B's .git file still names it."""
        a, b, b_admin, b_head, repo_dir = self.impostor(b_commit=False)
        with open(os.path.join(b_admin, "gitdir"), "w") as f:
            f.write(os.path.join(a, ".git") + "\n")
        with mock.patch.object(ws, "repair_registry", return_value={"repaired": [], "errors": [], "skipped": []}):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertTrue(any("also named by" in e and b in e for e in report["errors"]), report["errors"])
        self.assertTrue(os.path.isdir(a))
        self.assertTrue(os.path.isdir(b_admin))
        with open(os.path.join(b_admin, "gitdir"), "w") as f:          # the owner fixes the backlink by hand
            f.write(os.path.join(b, ".git") + "\n")
        self.assert_b_intact(b, b_admin, b_head, repo_dir)

    # --- round 11: ownership and identity checks compare paths as the filesystem resolves them ---------------------

    def alias_of(self, admin):
        """`admin` named through .GIT/Worktrees/, which git opens as .git/worktrees/ on a case-insensitive filesystem."""
        if not self.case_insensitive():
            self.skipTest("the temp filesystem is case-sensitive: git would not open .GIT/Worktrees/ as .git/worktrees/")
        variant = admin.replace(os.sep + os.path.join(".git", "worktrees") + os.sep,
                                os.sep + os.path.join(".GIT", "Worktrees") + os.sep)
        self.assertNotEqual(variant, admin)
        self.assertTrue(ws._same_dir(variant, admin))
        return variant

    def test_deletion_refuses_an_admin_dir_another_worktree_names_through_a_case_variant(self):
        """Review of round 10 (gpt-6.1-sol), P2, the reviewer's reproduction in real git: archived A names active B's
        admin dir through .GIT/Worktrees/, the stolen backlink names A, B has dirty work and its registry repair is
        backing off. _other_referrer compared the alias with B's canonical .git/worktrees/<id> by spelling, found no
        other referrer, and the cleanup deleted A and B's admin dir (`git status` in B then exits 128)."""
        a, b, b_admin, b_head, repo_dir = self.impostor(b_commit=False)
        variant = self.alias_of(b_admin)
        with open(os.path.join(a, ".git"), "w") as f:
            f.write(f"gitdir: {variant}\n")
        with open(os.path.join(b_admin, "gitdir"), "w") as f:
            f.write(os.path.join(a, ".git") + "\n")
        ws.update_index(self.root, {"task_id": TID2, "path": b, "state": "active", "kind": "repo", "repo_dir": repo_dir,
                                    "repair_failures": 1, "repair_next_at": time.time() + 3600})
        with open(os.path.join(b, "README.md"), "a") as f:
            f.write("unpublished work in B\n")
        self.assertEqual(ws._other_referrer(variant, a, repo_dir, self.root), b)
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertTrue(any("also named by" in e and b in e for e in report["errors"]), report["errors"])
        self.assertTrue(os.path.isdir(a))
        self.assertTrue(os.path.isdir(b_admin))
        self.assertIn("unpublished work in B", git("diff", cwd=b))                  # B is still a working repo
        with open(os.path.join(b_admin, "gitdir"), "w") as f:                      # the owner fixes the backlink
            f.write(os.path.join(b, ".git") + "\n")
        git("checkout", "-q", "--", "README.md", cwd=b)
        self.assert_b_intact(b, b_admin, b_head, repo_dir)

    def test_impostor_naming_the_owners_admin_dir_through_a_case_variant_is_not_repaired_over_it(self):
        """The duplicate-owner check (_valid_owner) compared the impostor's alias with the owner's canonical admin path
        by spelling: B did not count as the owner, so A's repair rewrote B's backlink to A."""
        a, b, b_admin, b_head, repo_dir = self.impostor(b_commit=True)
        variant = self.alias_of(b_admin)
        with open(os.path.join(a, ".git"), "w") as f:
            f.write(f"gitdir: {variant}\n")
        self.assertEqual(ws._valid_owner(variant, a), b)
        report = ws.cleanup_archive(self.root)
        self.assertEqual((report["deleted"], report["repaired"]), ([], []))
        self.assertTrue(any("belongs to" in e and b in e for e in report["errors"]), report["errors"])
        rec = ws.read_index(self.root)[TID]
        self.assertIn(rec["state"], ("archived", "held"))
        self.assertTrue(os.path.isdir(rec["path"]))            # A's files are kept, wherever they are
        self.assert_b_intact(b, b_admin, b_head, repo_dir)

    def test_a_backlink_naming_the_worktree_through_a_case_variant_is_its_own(self):
        """The other direction: a backlink naming B through a case variant of its path names B itself, not another
        owner, and a deletion's backlink check accepts it the same way."""
        b = self.prepare(TID2, repo=self.origin)["path"]
        b_admin = self.admin_dir(b)
        if not self.case_insensitive():
            self.skipTest("the temp filesystem is case-sensitive")
        alias = os.path.join(self.root, "ACTIVE", TID2, ".GIT")
        self.assertTrue(ws._same_file(alias, os.path.join(b, ".git")))
        with open(os.path.join(b_admin, "gitdir"), "w") as f:
            f.write(alias + "\n")
        self.assertIsNone(ws._valid_owner(b_admin, b))
        self.assertTrue(ws._registry_names(b, b_admin))
        self.assertFalse(ws._same_file(os.path.join(self.root, "active", TID2, "README.md"),
                                        os.path.join(b, ".git")))

    def test_repair_whose_backlink_target_is_gone_still_repairs(self):
        """Only a valid owner blocks a repair: a backlink naming a missing path (an ordinary unrepaired move) is fixed."""
        rec = self.prepare(TID, repo=self.origin)
        held = os.path.join(self.root, "held", TID)
        os.rename(rec["path"], held)
        out = ws.repair_registry(self.root)
        self.assertEqual((out["repaired"], out["errors"]), ([held], []))

    def stale_held(self, rec):
        """A prepared repo worktree moved to held/ without a repair, recorded there in the index."""
        tid = rec["task_id"]
        held = os.path.join(self.root, "held", tid)
        os.makedirs(os.path.dirname(held), exist_ok=True)
        os.rename(rec["path"], held)
        ws.update_index(self.root, {**rec, "state": "held", "path": held, "settled_at": time.time()})
        return held

    def test_slow_repair_cannot_starve_deferred_settles_or_other_entries_forever(self):
        recs = [self.prepare(t, repo=self.origin) for t in (TID, TID2, TID3)]    # each start repairs: move after
        deferred = recs[2]
        with open(os.path.join(deferred["path"], "w.txt"), "w") as f:
            f.write("unpublished\n")
        slow, other = self.stale_held(recs[0]), self.stale_held(recs[1])
        ws.update_index(self.root, {**deferred, "settle_deferred": True, "error": "not settled yet"})
        budget = 30
        real_git, real_monotonic, offset, repairs = ws._git, time.monotonic, [0.0], []

        def slow_git(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            if args[:2] == ["worktree", "repair"]:
                repairs.append(args[-1])
                if args[-1] == slow:                # hangs for its whole fixed cap, which eats the run's budget
                    offset[0] += budget + 1
                    raise ws.GitTimeoutError("git worktree did not finish within 60 s")
            return real_git(args, cwd=cwd, timeout=timeout, **kw)

        with mock.patch.object(ws, "_git", side_effect=slow_git), \
                mock.patch.object(ws.time, "monotonic", side_effect=lambda: real_monotonic() + offset[0]):
            report = ws.cleanup_archive(self.root, max_seconds=budget)
        self.assertEqual(report["settled"], [TID3])                    # deferred settle ran before the prepass
        self.assertEqual(ws.read_index(self.root)[TID3]["state"], "held")
        self.assertEqual(repairs.count(slow), 1)                        # once per run, then the deadline
        self.assertNotIn(other, repairs)
        self.assertTrue(any(TID2 in t and "no budget" in t for t in report["timed_out"]), report["timed_out"])
        rec = ws.read_index(self.root)[TID]
        self.assertEqual(rec["repair_failures"], 1)
        self.assertGreater(rec["repair_next_at"], time.time() + ws.REPAIR_BACKOFF_BASE_S - 60)
        # next run: the failing entry is backing off, so the other one is repaired, not starved
        repairs.clear()
        offset[0] = 0.0
        with mock.patch.object(ws, "_git", side_effect=slow_git):
            report = ws.cleanup_archive(self.root, max_seconds=budget)
        self.assertEqual(repairs, [other])
        self.assertEqual(report["repaired"], [other])
        self.assertTrue(any(TID in t and "backing off" in t for t in report["timed_out"]), report["timed_out"])
        # once the backoff is over it is retried; success clears every repair field
        ws.update_index(self.root, {**ws.read_index(self.root)[TID], "repair_next_at": time.time() - 1})
        report = ws.cleanup_archive(self.root, max_seconds=budget)
        self.assertEqual(report["repaired"], [slow])
        rec = ws.read_index(self.root)[TID]
        for k in ("repair_failures", "repair_next_at", "repair_error", "registry_conflict"):
            self.assertNotIn(k, rec)

    def test_duplicate_registry_entry_survives_the_fetch_path_because_no_auto_gc_runs(self):
        """#93 round 4, P1: A's .git names B's admin dir and B's backlink was rewritten to A. That is a duplicate entry,
        which gc's `git worktree prune` drops even with gc.worktreePruneExpire=never; a fetch ends with an auto
        maintenance/gc. Managed clones run no automatic gc, so B's admin dir and unpublished commit survive."""
        a, b, b_admin, b_head, repo_dir = self.impostor(b_commit=True)
        with open(os.path.join(b_admin, "gitdir"), "w") as f:
            f.write(os.path.join(a, ".git") + "\n")
        dry = subprocess.run(["git", "worktree", "prune", "--dry-run", "--verbose", "--expire", "never"], cwd=repo_dir,
                             capture_output=True, text=True, env=GIT_ENV)
        self.assertIn("duplicate entry", dry.stdout + dry.stderr)     # what a gc in this clone would drop
        # make an auto gc due (several packs, limit 1) and synchronous, as a clone without protection would run it
        for key in ("gc.auto", "maintenance.auto"):
            subprocess.run(["git", "config", "--local", "--unset", key], cwd=repo_dir, env=GIT_ENV)
        git("config", "--local", "gc.autoPackLimit", "1", cwd=repo_dir)
        git("config", "--local", "gc.autoDetach", "false", cwd=repo_dir)
        for i in range(3):                                     # one extra pack each
            sha = subprocess.run(["git", "hash-object", "-w", "--stdin"], input=f"blob {i} {time.time()}",
                                 cwd=repo_dir, check=True, capture_output=True, text=True, env=GIT_ENV).stdout
            subprocess.run(["git", "pack-objects", "-q", os.path.join(repo_dir, ".git", "objects", "pack", "pack")],
                           input=sha, cwd=repo_dir, check=True, capture_output=True, text=True, env=GIT_ENV)
        seed = os.path.join(self.tmp, "seed2")
        git("clone", "-q", "-b", "main", self.origin, seed)
        with open(os.path.join(seed, "new.txt"), "w") as f:
            f.write("new\n")
        git("add", ".", cwd=seed)
        git("commit", "-q", "-m", "new", cwd=seed)
        git("push", "-q", "origin", "HEAD:main", cwd=seed)
        calls, real_git = [], ws._git

        def recording_git(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            calls.append(list(args))
            return real_git(args, cwd=cwd, timeout=timeout, **kw)

        log = os.path.join(self.tmp, "git.log")
        wrapper = os.path.join(self.tmp, "git-logging")
        with open(wrapper, "w") as f:
            f.write(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nexec git "$@"\n')
        os.chmod(wrapper, 0o755)
        with mock.patch.object(ws, "_git", side_effect=recording_git), mock.patch.object(ws, "GIT", wrapper):
            started = self.prepare(TID3, repo="demo")          # protect, registry prepass, fetch
        self.assertTrue(any(c[0] == "fetch" for c in calls))
        with open(log) as f:
            fetches = [line for line in f.read().splitlines() if " fetch " in f" {line} "]
        self.assertTrue(fetches)
        for line in fetches:
            self.assertTrue(line.startswith("-c gc.auto=0 -c maintenance.auto=false -c core.hooksPath=/dev/null fetch"),
                            line)
        for key, value in (("gc.auto", "0"), ("gc.autoDetach", "false"), ("maintenance.auto", "false"),
                           ("gc.worktreePruneExpire", "never")):
            self.assertEqual(git("config", "--local", "--get", key, cwd=repo_dir).strip(), value)
        self.assertTrue(os.path.isdir(b_admin))
        git("cat-file", "-e", b_head + "^{commit}", cwd=repo_dir)
        self.assertEqual(git("rev-parse", "HEAD", cwd=b).strip(), b_head)
        conflict = [e for e in started.get("registry_errors", []) if "belongs to" in e]
        self.assertTrue(conflict, started)
        self.assertIn("git gc", conflict[0])                   # the error says what not to run until it is fixed

    def test_repair_bookkeeping_never_erases_a_concurrent_runner_write(self):
        """#93 round 4, P2-a: the runner writes settle_deferred while repair_registry clears stale repair fields; the
        repair's write is a merge under index.lock, so the runner's field survives whatever the interleaving."""
        rec = self.prepare(TID, repo=self.origin)
        ws.update_index(self.root, {**rec, "repair_error": "stale"})
        real_read, calls, runner = ws.read_index, [0], []

        def runner_write():
            ws.update_index(self.root, {**rec, "repair_error": "stale", "settle_deferred": True,
                                        "error": "not settled yet"})

        def interleaving_read(root):
            calls[0] += 1
            out = real_read(root)
            if calls[0] == 2 and not runner:                   # the repair's re-read of the record, then the runner
                t = threading.Thread(target=runner_write)
                runner.append(t)
                t.start()
                t.join(0.5)                                    # done here unless index.lock blocks it
            return out

        with mock.patch.object(ws, "read_index", side_effect=interleaving_read):
            ws.repair_registry(self.root)
        runner[0].join(10)
        self.assertFalse(runner[0].is_alive())
        self.assertTrue(ws.read_index(self.root)[TID].get("settle_deferred"))

    def test_settle_with_a_registry_conflict_never_detaches_the_owner_head(self):
        """#93 round 4, P2-b: active A's .git names clean active B's admin dir. Settling A moves it and records the
        conflict, but runs nothing through A's .git: B keeps its branch."""
        a = self.prepare(TID, repo=self.origin)
        b = self.prepare(TID2, repo="demo")["path"]
        shutil.copyfile(os.path.join(b, ".git"), os.path.join(a["path"], ".git"))
        b_branch = git("symbolic-ref", "HEAD", cwd=b).strip()
        b_head = git("rev-parse", "HEAD", cwd=b).strip()
        settled = ws.settle(a, self.root)
        self.assertEqual(settled["state"], "archived")
        self.assertIs(settled["detached"], False)
        self.assertIn("belongs to", settled["registry_conflict"])
        self.assertIn("detach_error", settled)
        self.assertEqual(git("symbolic-ref", "HEAD", cwd=b).strip(), b_branch)
        self.assertEqual(git("rev-parse", "HEAD", cwd=b).strip(), b_head)

    def test_backoff_grows_and_is_capped(self):
        self.assertEqual(ws._repair_backoff(1), ws.REPAIR_BACKOFF_BASE_S)
        self.assertEqual(ws._repair_backoff(2), 2 * ws.REPAIR_BACKOFF_BASE_S)
        self.assertEqual(ws._repair_backoff(50), ws.REPAIR_BACKOFF_MAX_S)


class QuarantineAndGitStateTests(_Base):
    """Re-review of held-settle-fix (gpt-6.1-sol, FAIL): (1) a write after the cleanup's final snapshot, at
    _remove_tree_fd entry, was deleted, and so was a .GIT created there in a plain folder; (2) an empty commit after the
    last assessment changed no file, so it was archived, detached and later deleted; (3) the snapshot's entry cap
    counted retained entries, so a huge cache tree bypassed it. Every late action comes from an injected hook."""

    def head(self, path):
        return git("rev-parse", "HEAD", cwd=path).strip()

    def attached(self, path):
        return subprocess.run(["git", "symbolic-ref", "--quiet", "HEAD"], cwd=path, capture_output=True,
                              env=GIT_ENV).returncode == 0

    def write(self, path, rel, text="late\n"):
        full = os.path.join(path, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)

    def assess_then(self, after_call, action):
        real, calls = ws.assess, []

        def assess(path, deadline=None):
            out = real(path, deadline)
            calls.append(path)
            if len(calls) == after_call:
                action(path)
            return out
        return mock.patch.object(ws, "assess", assess)

    def old_archive(self, tid=TID, kind="repo"):
        rec = ws.settle(self.prepare(tid, repo=self.origin) if kind == "repo" else self.prepare(tid), self.root)
        self.assertEqual(rec["state"], "archived", rec)
        ws.update_index(self.root, {**rec, "settled_at": time.time() - ws.ARCHIVE_AGE_S - 60})
        self.sleeps.clear()
        return rec

    def archive_names(self):
        return sorted(os.listdir(os.path.join(self.root, "archive")))

    def remove_tree_hook(self, action):
        """Patch _remove_tree_fd so `action` runs at its first (top-level) entry, before anything is unlinked."""
        real, calls = ws._remove_tree_fd, []

        def remove(fd):
            if not calls:
                calls.append(fd)
                action()
            return real(fd)
        return mock.patch.object(ws, "_remove_tree_fd", remove), calls

    # --- P1 #1: quarantine ------------------------------------------------------------------------------------------

    def test_a_path_writer_at_remove_tree_entry_cannot_write_into_the_tree_being_deleted(self):
        rec = self.old_archive()
        failed = []

        def late_write():
            try:
                with open(os.path.join(rec["path"], "late.txt"), "w") as f:      # no makedirs: a plain path write
                    f.write("late\n")
            except FileNotFoundError as exc:      # archive/<tid> is already renamed to .deleting-*: nothing written
                failed.append(exc)
        patch, calls = self.remove_tree_hook(late_write)
        with patch:
            report = ws.cleanup_archive(self.root)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(failed), 1)
        self.assertEqual(report["deleted"], [TID])
        self.assertEqual(self.archive_names(), [])

    def test_a_writer_that_recreates_the_path_at_remove_tree_entry_is_held_and_nothing_is_lost(self):
        rec = self.old_archive()
        patch, calls = self.remove_tree_hook(lambda: self.write(rec["path"], "notes/late.txt"))
        with patch:
            report = ws.cleanup_archive(self.root)
        self.assertEqual(len(calls), 1)
        self.assertEqual(report["deleted"], [TID])               # the worktree, proven published, is gone
        self.assertEqual(report["errors"], [])
        held = os.path.join(self.root, "held", TID)
        with open(os.path.join(held, "notes", "late.txt")) as f:  # the late write is kept in held/
            self.assertEqual(f.read(), "late\n")
        self.assertEqual(self.archive_names(), [])
        idx = ws.read_index(self.root)[TID]
        self.assertEqual((idx["state"], idx["path"], idx["kind"], idx["reason_code"]),
                         ("held", held, "folder", "not_quiescent"))

    def test_a_write_in_quarantine_before_deletion_holds_with_the_registry_repaired(self):
        rec = self.old_archive()
        with mock.patch.object(ws, "_after_quarantine", lambda q: self.write(q, "late.txt")):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertEqual(report["errors"], [])
        held = os.path.join(self.root, "held", TID)
        self.assertTrue(os.path.isfile(os.path.join(held, "late.txt")))
        self.assertEqual(self.archive_names(), [])
        idx = ws.read_index(self.root)[TID]
        self.assertEqual((idx["state"], idx["reason_code"]), ("held", "not_quiescent"))
        self.assertIn("in quarantine", idx["reason"])
        self.assertIn(f"worktree {held}\n", git("worktree", "list", "--porcelain", cwd=rec["repo_dir"]))
        git("status", "--porcelain", cwd=held)

    def test_a_commit_in_quarantine_holds(self):
        rec = self.old_archive()
        with mock.patch.object(ws, "_after_quarantine",
                               lambda q: git("commit", "-q", "--allow-empty", "-m", "late", cwd=q)):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        held = os.path.join(self.root, "held", TID)
        self.assertEqual(git("log", "-1", "--format=%s", cwd=held).strip(), "late")
        self.assertEqual(ws.read_index(self.root)[TID]["state"], "held")

    def test_dot_GIT_in_a_plain_folder_at_remove_tree_entry_or_in_quarantine_is_caught(self):
        for hook in ("remove_tree", "quarantine"):
            with self.subTest(hook=hook):
                self.tearDown_dirs()
                rec = self.old_archive(kind="folder")
                held = os.path.join(self.root, "held", TID)
                if hook == "remove_tree":
                    patch, _ = self.remove_tree_hook(lambda: os.makedirs(os.path.join(rec["path"], ".GIT")))
                else:
                    patch = mock.patch.object(ws, "_after_quarantine",
                                              lambda q: os.makedirs(os.path.join(q, "sub", ".GIT")))
                with patch:
                    report = ws.cleanup_archive(self.root)
                self.assertEqual(report["errors"], [])
                self.assertEqual(self.archive_names(), [])
                self.assertEqual(ws.read_index(self.root)[TID]["state"], "held")
                if hook == "remove_tree":                  # recreated by path after the deletion: held, not deleted
                    self.assertEqual(report["deleted"], [TID])
                    self.assertTrue(os.path.isdir(os.path.join(held, ".GIT")))
                else:                                      # inside the quarantined folder: the folder is held
                    self.assertEqual(report["deleted"], [])
                    self.assertTrue(os.path.isdir(os.path.join(held, "sub", ".GIT")))

    def tearDown_dirs(self):
        for sub in ("archive", "held", "active"):
            shutil.rmtree(os.path.join(self.root, sub), ignore_errors=True)
        try:
            os.unlink(ws.index_path(self.root))
        except FileNotFoundError:
            pass

    def test_a_crash_leftover_is_reassessed_and_deleted_only_when_clean(self):
        rec = self.old_archive()
        admin = git("rev-parse", "--absolute-git-dir", cwd=rec["path"]).strip()

        def crash(fd):
            raise OSError("simulated crash mid-deletion")
        with mock.patch.object(ws, "_remove_tree_fd", crash):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertIn("simulated crash", " ".join(report["errors"]))
        [left] = self.archive_names()
        self.assertTrue(left.startswith(".deleting-" + TID + "-"), left)
        self.assertEqual(ws.read_index(self.root)[TID]["state"], "archived")
        # the next run re-assesses the leftover in full (two assessments, a pause) before deleting it
        self.sleeps.clear()
        assessed = []
        real = ws.assess
        with mock.patch.object(ws, "assess", lambda p, deadline=None: assessed.append(p) or real(p, deadline)):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [TID], report)
        self.assertEqual(report["errors"], [])
        self.assertEqual(assessed, [os.path.join(self.root, "archive", left)] * 2)
        self.assertEqual(self.sleeps, [ws.CLEANUP_QUIESCE_S])
        self.assertEqual(self.archive_names(), [])
        self.assertFalse(os.path.exists(admin))
        self.assertEqual(ws.read_index(self.root)[TID]["state"], "deleted")

    def leftover(self, tid=TID):
        rec = self.old_archive(tid)
        q = ".deleting-%s-%s" % (tid, "ab" * 8)
        os.rename(rec["path"], os.path.join(self.root, "archive", q))
        return rec, os.path.join(self.root, "archive", q)

    def test_a_crash_leftover_with_unpublished_work_is_held_never_deleted(self):
        for case in ("untracked", "partly_deleted", "commit"):
            with self.subTest(case=case):
                self.tearDown_dirs()
                shutil.rmtree(os.path.join(self.root, "repos"), ignore_errors=True)
                rec, q = self.leftover()
                if case == "untracked":
                    self.write(q, "notes.txt")
                elif case == "partly_deleted":
                    os.unlink(os.path.join(q, "README.md"))
                else:
                    git("commit", "-q", "--allow-empty", "-m", "unpublished", cwd=q)
                report = ws.cleanup_archive(self.root)
                self.assertEqual(report["deleted"], [])
                held = os.path.join(self.root, "held", TID)
                self.assertTrue(os.path.isdir(held))
                self.assertEqual(self.archive_names(), [])
                idx = ws.read_index(self.root)[TID]
                self.assertEqual((idx["state"], idx["path"]), ("held", held))
                self.assertIn(f"worktree {held}\n", git("worktree", "list", "--porcelain", cwd=rec["repo_dir"]))

    def test_a_leftover_without_an_archive_record_is_refused_and_untouched(self):
        rec, q = self.leftover()
        ws.update_index(self.root, {**rec, "state": "held"})
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertIn("no archive record", " ".join(report["refused"]))
        self.assertTrue(os.path.isfile(os.path.join(q, "README.md")))
        os.rename(q, os.path.join(self.root, "archive", ".deleting-not-a-task"))
        report = ws.cleanup_archive(self.root)
        self.assertIn("not a task id", " ".join(report["refused"]))

    def test_no_time_to_reassess_in_quarantine_renames_it_back_untouched(self):
        rec = self.old_archive()
        real_monotonic, offset = time.monotonic, [0.0]
        with mock.patch.object(ws, "_after_quarantine", lambda q: offset.__setitem__(0, 10 ** 6)), \
                mock.patch.object(ws.time, "monotonic", side_effect=lambda: real_monotonic() + offset[0]):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        self.assertIn("renamed back", " ".join(report["timed_out"]))
        self.assertEqual(self.archive_names(), [TID])
        self.assertTrue(os.path.isfile(os.path.join(rec["path"], "README.md")))
        self.assertEqual(ws.read_index(self.root)[TID]["state"], "archived")

    # --- P1 #2: git state -------------------------------------------------------------------------------------------

    def test_an_empty_commit_after_the_second_assessment_is_held_never_archived(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        # One pause (two assessments): the snapshot's git state is the only thing that can catch the commit.
        with self.assess_then(2, lambda p: git("commit", "-q", "--allow-empty", "-m", "late", cwd=p)):
            settled = ws.settle(rec, self.root, recheck_delays=(2.0,))
        held = os.path.join(self.root, "held", TID)
        self.assertEqual((settled["state"], settled["path"], settled["reason_code"]), ("held", held, "not_quiescent"),
                         settled)
        self.assertTrue(self.attached(held))
        self.assertEqual(git("log", "-1", "--format=%s", cwd=held).strip(), "late")
        self.assertEqual(self.archive_names(), [])

    def test_an_empty_commit_after_the_cleanups_second_assessment_is_held(self):
        rec = self.old_archive()
        with self.assess_then(2, lambda p: git("commit", "-q", "--allow-empty", "-m", "late", cwd=p)):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        held = os.path.join(self.root, "held", TID)
        self.assertEqual(git("log", "-1", "--format=%s", cwd=held).strip(), "late")

    def test_a_staged_change_or_private_ref_after_the_assessment_is_held(self):
        """What a late writer in this worktree changes and the deletion would lose: its index, its private refs."""
        actions = {
            "private_ref": lambda p: git("update-ref", "refs/worktree/late", "HEAD", cwd=p),
            "staged": lambda p: git("update-index", "--chmod=+x", "README.md", cwd=p),
        }
        for i, (what, action) in enumerate(sorted(actions.items())):
            tid = "t2026110812%02d00-000000%02x" % (i, 0xa0 + i)
            with self.subTest(what=what):
                rec = self.prepare(tid, repo=self.origin)
                with self._after_nth_assess_of(rec["path"], 2, action):     # snapshot-only, as above
                    settled = ws.settle(rec, self.root, recheck_delays=(2.0,))
                self.assertEqual((settled["state"], settled["reason_code"]), ("held", "not_quiescent"), settled)
                self.assertTrue(self.attached(settled["path"]))

    def test_shared_refs_and_the_stash_after_the_assessment_do_not_hold(self):
        """Review 3, P2 #3 (#102): a branch, a tag or a stash is the clone's, shared by every worktree, and survives
        this worktree's deletion: it is no change in this worktree, and the work is archived. The ref survives."""
        clone = os.path.join(self.root, "repos", "demo")
        actions = {
            "branch": (lambda p: git("branch", "late-branch", cwd=p),
                       lambda: git("rev-parse", "--verify", "refs/heads/late-branch", cwd=clone)),
            "tag": (lambda p: git("tag", "late-tag", cwd=p), lambda: git("rev-parse", "--verify", "late-tag", cwd=clone)),
            "stash": (lambda p: (self.write(clone, "README.md", "changed\n"),
                                 git("stash", "push", "-q", "-m", "late-stash-tag", cwd=clone)),
                      lambda: self.assertIn("late-stash-tag", git("stash", "list", cwd=clone))),
        }
        for i, (what, (action, survives)) in enumerate(sorted(actions.items())):
            tid = "t2026110812%02d00-000000%02x" % (i, 0xb0 + i)
            with self.subTest(what=what):
                rec = self.prepare(tid, repo=self.origin)
                with self._after_nth_assess_of(rec["path"], 2, action):
                    settled = ws.settle(rec, self.root, recheck_delays=(2.0,))
                self.assertEqual((settled["state"], settled.get("detached")), ("archived", True), settled)
                survives()

    def test_a_sibling_stash_during_the_assessment_does_not_hold_and_survives(self):
        """Review 3, P2 #3: a stash created in a sibling worktree while this task is assessed held it as
        not_quiescent. Settle archives it, the cleanup deletes it later, and the stash is still there."""
        other = self.prepare(TID2, repo=self.origin)
        rec = self.prepare(repo=self.origin, branch="feature")

        def stash(_p):
            self.write(other["path"], "README.md", "sibling's change\n")
            git("stash", "push", "-q", "-m", "sibling-stash-tag", cwd=other["path"])
        with self._after_nth_assess_of(rec["path"], 1, stash):
            settled = ws.settle(rec, self.root, recheck_delays=(2.0,))
        self.assertEqual((settled["state"], settled.get("detached")), ("archived", True), settled)
        ws.update_index(self.root, {**settled, "settled_at": time.time() - ws.ARCHIVE_AGE_S - 60})
        clone = os.path.join(self.root, "repos", "demo")
        def stash_again(_p):
            self.write(other["path"], "README.md", "again\n")
            git("stash", "push", "-q", "-m", "second-stash-tag", cwd=other["path"])
        with self._after_nth_assess_of(settled["path"], 1, stash_again):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [TID], report)
        stashes = git("stash", "list", cwd=clone)
        self.assertIn("sibling-stash-tag", stashes)
        self.assertIn("second-stash-tag", stashes)

    # --- Review 3, P1 #2: worktree-private refs ----------------------------------------------------------------------

    def unpublished_private_ref(self, path, ref="refs/worktree/private"):
        """The reviewer's reproduction: an unpublished commit referenced only by a per-worktree ref; HEAD published,
        tree clean."""
        sha = git("commit-tree", "-p", "HEAD", "-m", "private", "HEAD^{tree}", cwd=path).strip()
        git("update-ref", ref, sha, cwd=path)
        return sha

    def test_an_unpublished_worktree_private_ref_is_held_at_settle(self):
        for i, ref in enumerate(("refs/worktree/private", "refs/bisect/bad", "refs/rewritten/x")):
            tid = "t2026110813%02d00-000000%02x" % (i, 0xc0 + i)
            with self.subTest(ref=ref):
                rec = self.prepare(tid, repo=self.origin, branch="feature" if not i else None)
                sha = self.unpublished_private_ref(rec["path"], ref)
                settled = ws.settle(rec, self.root)
                held = os.path.join(self.root, "held", tid)
                self.assertEqual((settled["state"], settled["path"], settled["reason_code"]),
                                 ("held", held, "unpushed_private_refs"), settled)
                self.assertIn(ref, settled["reason"])
                self.assertEqual(git("rev-parse", ref, cwd=held).strip(), sha)
                self.assertEqual(self.archive_names(), [])

    def test_an_unpublished_pseudoref_or_unparseable_private_ref_is_held(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        sha = git("commit-tree", "-p", "HEAD", "-m", "merging", "HEAD^{tree}", cwd=rec["path"]).strip()
        gitdir = git("rev-parse", "--absolute-git-dir", cwd=rec["path"]).strip()
        with open(os.path.join(gitdir, "MERGE_HEAD"), "w") as f:
            f.write(sha + "\n")
        self.assertEqual(ws.assess(rec["path"])[1].code, "unpushed_operation_state")   # review 8: a merge in progress
        os.remove(os.path.join(gitdir, "MERGE_HEAD"))
        os.makedirs(os.path.join(gitdir, "refs", "worktree"), exist_ok=True)
        with open(os.path.join(gitdir, "refs", "worktree", "broken"), "w") as f:
            f.write("not an object id\n")
        ok, reason, _ = ws.assess(rec["path"])         # git itself may refuse the broken ref first: held either way
        self.assertEqual(ok, False)
        self.assertIn(reason.code, ("unpushed_private_refs", "assess_failed"))
        settled = ws.settle(rec, self.root)
        self.assertEqual(settled["state"], "held", settled)
        self.assertTrue(os.path.isfile(os.path.join(settled["path"], ".git")))

    def test_published_private_refs_do_not_hold(self):
        """#102: a private ref at a published commit (a bisect over pushed history) loses nothing."""
        rec = self.prepare(repo=self.origin, branch="feature")
        git("update-ref", "refs/bisect/good", "HEAD~1", cwd=rec["path"])
        git("update-ref", "refs/worktree/mark", "HEAD", cwd=rec["path"])
        settled = ws.settle(rec, self.root)
        self.assertEqual((settled["state"], settled.get("detached")), ("archived", True), settled)

    def test_an_unpublished_worktree_private_ref_is_held_by_the_cleanup(self):
        rec = self.old_archive()
        sha = self.unpublished_private_ref(rec["path"])
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        held = os.path.join(self.root, "held", TID)
        idx = ws.read_index(self.root)[TID]
        self.assertEqual((idx["state"], idx["reason_code"]), ("held", "unpushed_private_refs"), idx)
        self.assertEqual(git("rev-parse", "refs/worktree/private", cwd=held).strip(), sha)
        clone = os.path.join(self.root, "repos", "demo")
        self.assertEqual(git("cat-file", "-t", sha, cwd=clone).strip(), "commit")

    def test_an_unpublished_private_ref_made_in_quarantine_is_held(self):
        rec = self.old_archive()
        with mock.patch.object(ws, "_after_quarantine", lambda p: self.unpublished_private_ref(p)):
            report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [])
        held = os.path.join(self.root, "held", TID)
        self.assertTrue(git("rev-parse", "refs/worktree/private", cwd=held).strip())

    def _after_nth_assess_of(self, path, n, action):
        real, calls = ws.assess, []

        def assess(p, deadline=None):
            out = real(p, deadline)
            if p == path:
                calls.append(p)
                if len(calls) == n:
                    action(p)
            return out
        return mock.patch.object(ws, "assess", assess)

    def test_another_worktrees_commits_do_not_hold_this_one(self):
        """#102: tasks share a clone. Another task committing on its own branch during this settle is not a change
        in this worktree; neither are our own fetches (remote-tracking refs) nor tags the remote gained."""
        other = self.prepare(TID2, repo=self.origin)
        seed = os.path.join(self.tmp, "tagger")
        git("clone", "-q", self.origin, seed)
        git("tag", "v-remote", cwd=seed)
        git("push", "-q", "origin", "v-remote", cwd=seed)
        rec = self.prepare(repo=self.origin, branch="feature")
        with self._after_nth_assess_of(rec["path"], 1,
                                       lambda p: git("commit", "-q", "--allow-empty", "-m", "other", cwd=other["path"])):
            settled = ws.settle(rec, self.root)
        self.assertEqual((settled["state"], settled.get("detached")), ("archived", True), settled)

    def test_another_worktree_settling_during_the_assessment_does_not_hold_this_one(self):
        """#102: the other task's detach changes only its own HEAD and the clone's shared refs, never this worktree's."""
        other = self.prepare(TID2, repo=self.origin)
        git("commit", "-q", "--allow-empty", "-m", "other's local work", cwd=other["path"])
        rec = self.prepare(repo=self.origin, branch="feature")
        with self._after_nth_assess_of(rec["path"], 1, lambda p: git("checkout", "-q", "--detach", cwd=other["path"])):
            settled = ws.settle(rec, self.root, recheck_delays=(2.0,))
        self.assertEqual((settled["state"], settled.get("detached")), ("archived", True), settled)

    def test_detach_goes_to_the_assessed_sha(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        sha = self.head(rec["path"])
        settled = ws.settle(rec, self.root)
        self.assertEqual((settled["state"], settled["detached_at"]), ("archived", sha))
        self.assertEqual(self.head(settled["path"]), sha)
        self.assertFalse(self.attached(settled["path"]))
        # _detach_head refuses any other commit than the one it is given, and leaves HEAD attached
        rec2 = self.prepare(TID2, repo="demo")
        self.assertIn("HEAD moved", ws._detach_head(rec2["path"], expect=sha if sha != self.head(rec2["path"])
                                                    else "0" * 40))
        self.assertTrue(self.attached(rec2["path"]))

    def test_a_commit_during_the_remote_recheck_is_held_not_detached(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        sha = self.head(rec["path"])
        real = ws._published_at

        def published(path, s, deadline=None):
            self.assertEqual(s, sha)
            git("commit", "-q", "--allow-empty", "-m", "late", cwd=path)
            return real(path, s, deadline)
        with mock.patch.object(ws, "_published_at", published):
            settled = ws.settle(rec, self.root)
        held = os.path.join(self.root, "held", TID)
        self.assertEqual((settled["state"], settled["path"], settled["reason_code"]), ("held", held, "not_quiescent"))
        self.assertTrue(self.attached(held))
        self.assertEqual(git("log", "-1", "--format=%s", cwd=held).strip(), "late")

    def test_assessed_sha_gone_from_the_remote_at_detach_is_held(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        with mock.patch.object(ws, "_published_at", lambda p, s, deadline=None: f"{s[:12]} is no longer on any remote"):
            settled = ws.settle(rec, self.root)
        self.assertEqual((settled["state"], settled["reason_code"]), ("held", "not_published"), settled)
        self.assertTrue(self.attached(settled["path"]))
        # and the real re-check: an unpublished sha is reported
        git("commit", "-q", "--allow-empty", "-m", "local", cwd=settled["path"])
        self.assertIn("no longer on any remote", ws._published_at(settled["path"], self.head(settled["path"])))

    # --- P2 #3: scanned-entry cap -----------------------------------------------------------------------------------

    def test_the_snapshot_cap_counts_every_scanned_entry_and_holds(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        git("config", "core.excludesFile", os.path.join(self.tmp, "excludes"), cwd=rec["path"])
        with open(os.path.join(self.tmp, "excludes"), "w") as f:
            f.write("__pycache__/\n")
        for i in range(60):
            self.write(rec["path"], f"__pycache__/m{i}.pyc", "")
        self.assertEqual(ws.assess(rec["path"])[0], True)          # caches only: published
        files, _ = ws._snapshot(rec["path"])
        self.assertLess(len(files), 10)                            # the cache files are not retained ...
        with mock.patch.object(ws, "SNAPSHOT_MAX", 50):
            with self.assertRaises(ws.WorkspaceError):             # ... but they are counted
                ws._snapshot(rec["path"])
            self.assertTrue(ws._contains_git_entry(rec["path"]))   # a plain-folder scan past the cap holds too
            settled = ws.settle(rec, self.root)
        self.assertEqual((settled["state"], settled["reason_code"]), ("held", "not_quiescent"), settled)
        self.assertIn("more than 50 entries", settled["reason"])

    def test_the_snapshot_checks_its_deadline_inside_the_walk(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        with self.assertRaises(ws.GitTimeoutError):
            ws._snapshot(rec["path"], deadline=time.monotonic() - 1)
        with self.assertRaises(ws.GitTimeoutError):
            ws._ignored_blocker(rec["path"], "", deadline=time.monotonic() - 1)

    # --- #102 must not return ---------------------------------------------------------------------------------------

    def test_clean_and_pushed_still_archives_and_cleanup_deletes_it_leaving_nothing(self):
        rec = self.old_archive()
        admin_dirs = os.listdir(os.path.join(rec["repo_dir"], ".git", "worktrees"))
        self.assertEqual(len(admin_dirs), 1)
        report = ws.cleanup_archive(self.root)
        self.assertEqual((report["deleted"], report["errors"], report["timed_out"]), ([TID], [], []))
        self.assertEqual(self.archive_names(), [])                 # no .deleting-* left behind
        self.assertEqual(os.listdir(os.path.join(self.root, "held")), [])
        self.assertFalse(os.path.exists(os.path.join(rec["repo_dir"], ".git", "worktrees", admin_dirs[0])))
        self.assertEqual(ws.read_index(self.root)[TID]["state"], "deleted")
        folder = self.old_archive(TID2, kind="folder")
        self.assertEqual(ws.cleanup_archive(self.root)["deleted"], [TID2])
        self.assertFalse(os.path.exists(folder["path"]))


class OperationStateAndRecoveryTests(_Base):
    """Review 4 of held-settle-fix (gpt-6.1-sol): (1) a stopped merge or rebase --autostash keeps the only copy of the
    task's tracked changes in its own git dir with a clean tree and a published HEAD; it was archived and deleted. (2)
    Commits only ORIG_HEAD or the worktree's reflog reached (after a reset, an amend, a rebase) were lost with the
    worktree; they now get recovery refs in the clone, and a failure to write one holds. Real git throughout."""

    def setUp(self):
        super().setUp()
        # A published branch `side` from main whose f.txt conflicts with feature's (both add it).
        seed = os.path.join(self.tmp, "side-seed")
        git("clone", "-q", self.origin, seed)
        git("checkout", "-q", "-b", "side", "origin/main", cwd=seed)
        with open(os.path.join(seed, "f.txt"), "w") as f:
            f.write("side\n")
        git("add", ".", cwd=seed)
        git("commit", "-q", "-m", "side", cwd=seed)
        git("push", "-q", "origin", "side", cwd=seed)
        shutil.rmtree(seed)

    def run_git(self, *args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=GIT_ENV)

    def gitdir(self, path):
        return git("rev-parse", "--absolute-git-dir", cwd=path).strip()

    def head(self, path):
        return git("rev-parse", "HEAD", cwd=path).strip()

    def commit(self, path, name, text="x\n"):
        with open(os.path.join(path, name), "w") as f:
            f.write(text)
        git("add", name, cwd=path)
        git("commit", "-q", "-m", name, cwd=path)
        return self.head(path)

    def dirty(self, path):
        with open(os.path.join(path, "README.md"), "a") as f:
            f.write("task's tracked change\n")

    def clean(self, path):
        self.assertEqual(git("status", "--porcelain", "--untracked-files=all", cwd=path), "")

    def recovery(self, tid=TID):
        clone = os.path.join(self.root, "repos", "demo")
        out = git("for-each-ref", "--format=%(refname) %(objectname)", ws.RECOVERY_REF_PREFIX, cwd=clone)
        refs = dict(line.split() for line in out.splitlines())
        return {r: o for r, o in refs.items() if (ws._recovery_ref_parts(r) or (None, None))[1] == tid}

    def reachable(self, sha, ref):
        clone = os.path.join(self.root, "repos", "demo")
        return self.run_git("merge-base", "--is-ancestor", sha, ref, cwd=clone).returncode == 0

    def age(self, rec):
        ws.update_index(self.root, {**rec, "settled_at": time.time() - ws.ARCHIVE_AGE_S - 60})

    # --- (1) autostash and stopped operations hold -----------------------------------------------------------------

    def merge_autostash(self, path):
        """The reviewer's reproduction: unpublished tracked changes, then a merge with --autostash stopped by
        --no-commit (-s ours: the tree stays clean). HEAD and MERGE_HEAD are published; the change is only in the
        autostash."""
        self.dirty(path)
        git("merge", "--no-commit", "--no-ff", "--autostash", "-s", "ours", "origin/side", cwd=path)
        self.clean(path)
        self.assertTrue(os.path.isfile(os.path.join(self.gitdir(path), "MERGE_AUTOSTASH")))

    def test_a_merge_autostash_stopped_with_no_commit_holds_at_settle(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        self.merge_autostash(rec["path"])
        ok, reason, _ = ws.assess(rec["path"])
        self.assertEqual((ok, reason.code), (False, "unpushed_autostash"), reason)
        settled = ws.settle(rec, self.root)
        held = os.path.join(self.root, "held", TID)
        self.assertEqual((settled["state"], settled["path"], settled["reason_code"]),
                         ("held", held, "unpushed_autostash"), settled)
        with open(os.path.join(self.gitdir(held), "MERGE_AUTOSTASH")) as f:
            stash = f.read().strip()
        self.assertIn("task's tracked change", git("show", stash + ":README.md", cwd=held))

    def test_a_merge_autostash_made_in_an_archived_worktree_holds_at_cleanup(self):
        rec = ws.settle(self.prepare(repo=self.origin, branch="feature"), self.root)
        self.assertEqual(rec["state"], "archived", rec)
        self.age(rec)
        self.merge_autostash(rec["path"])
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [], report)
        idx = ws.read_index(self.root)[TID]
        self.assertEqual((idx["state"], idx["reason_code"]), ("held", "unpushed_autostash"), idx)
        self.assertTrue(os.path.isfile(os.path.join(self.gitdir(idx["path"]), "MERGE_AUTOSTASH")))

    def test_a_rebase_autostash_stopped_on_a_conflict_holds_with_either_backend(self):
        for i, backend in enumerate(("--merge", "--apply")):
            tid = "t2026110814%02d00-000000%02x" % (i, 0xd0 + i)
            with self.subTest(backend=backend):
                rec = self.prepare(tid, repo=self.origin, branch="feature" if not i else None)
                if i:                                          # task/<tid> from main, with feature's commit on it
                    git("merge", "-q", "--ff-only", "origin/feature", cwd=rec["path"])
                    git("push", "-q", "origin", "HEAD:refs/heads/task/" + tid, cwd=rec["path"])
                self.dirty(rec["path"])
                stopped = self.run_git("rebase", backend, "--autostash", "origin/side", cwd=rec["path"])
                self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)    # f.txt conflicts
                git("reset", "-q", "--hard", cwd=rec["path"])  # conflict gone, the rebase still stopped
                self.clean(rec["path"])
                state = "rebase-merge" if backend == "--merge" else "rebase-apply"
                autostash = os.path.join(self.gitdir(rec["path"]), state, "autostash")
                self.assertTrue(os.path.isfile(autostash))
                ok, reason, _ = ws.assess(rec["path"])
                self.assertEqual((ok, reason.code), (False, "unpushed_autostash"), reason)
                self.assertIn(state + "/autostash", reason)
                settled = ws.settle(rec, self.root)
                self.assertEqual((settled["state"], settled["reason_code"]), ("held", "unpushed_autostash"), settled)
                self.assertTrue(os.path.isfile(os.path.join(self.gitdir(settled["path"]), state, "autostash")))

    # --- review 8: any in-progress operation holds; its state is never parsed -----------------------------------

    def assert_operation_holds(self, rec, *names):
        ok, reason, _ = ws.assess(rec["path"])
        self.assertEqual((ok, reason.code), (False, "unpushed_operation_state"), reason)
        for name in names:
            self.assertIn(name, reason)
        settled = ws.settle(rec, self.root)
        self.assertEqual((settled["state"], settled["reason_code"]), ("held", "unpushed_operation_state"), settled)
        self.assertEqual(os.listdir(os.path.join(self.root, "archive")), [])
        return settled

    def test_round_7_pending_reset_before_label_mid_rebase_holds(self):
        """Round 7's reproduction under real git: an unpublished commit L named only by a pending `reset <L>` before a
        later `label <L>` in a stopped rebase's todo. The parser took <L> for a label and archived; now any rebase holds."""
        rec = self.prepare(repo=self.origin, branch="feature")
        path = rec["path"]
        local = self.commit(path, "local.txt")
        git("reset", "-q", "--hard", "origin/feature", cwd=path)
        short = local[:7]
        todo = os.path.join(self.tmp, "round7-todo")
        with open(todo, "w") as f:
            f.write(f"break\nreset {short}\nlabel {short}\nreset onto\n")
        stopped = subprocess.run(["git", "rebase", "-i", "origin/feature"], cwd=path, capture_output=True, text=True,
                                 env={**GIT_ENV, "GIT_SEQUENCE_EDITOR": f"cp {todo}"})
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)     # stopped at `break`
        self.clean(path)
        self.assertEqual(self.head(path), git("rev-parse", "origin/feature", cwd=path).strip())
        with open(os.path.join(self.gitdir(path), "rebase-merge", "git-rebase-todo")) as f:
            pending = f.read()
        self.assertRegex(pending, r"(?m)^reset %s" % short, pending)
        self.assertRegex(pending, r"(?m)^label %s" % short, pending)
        self.assertEqual(self.run_git("merge-base", "--is-ancestor", local, "origin/feature", cwd=path).returncode, 1)
        settled = self.assert_operation_holds(rec, "rebase-merge")
        self.assertEqual(git("cat-file", "-t", local, cwd=settled["path"]).strip(), "commit")

    def test_a_merge_in_progress_holds_even_when_everything_it_names_is_published(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        git("merge", "--no-commit", "--no-ff", "-s", "ours", "origin/side", cwd=rec["path"])
        self.clean(rec["path"])
        self.assert_operation_holds(rec, "MERGE_HEAD")

    def test_a_conflicted_merge_resolved_but_not_committed_holds_and_names_auto_merge(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        stopped = self.run_git("merge", "origin/side", cwd=rec["path"])
        self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)    # f.txt conflicts
        git("checkout", "HEAD", "--", "f.txt", cwd=rec["path"])                      # resolved as ours, not committed
        self.clean(rec["path"])
        auto = os.path.exists(os.path.join(self.gitdir(rec["path"]), "AUTO_MERGE"))
        self.assert_operation_holds(rec, "MERGE_HEAD", *(["AUTO_MERGE"] if auto else []))

    def test_auto_merge_alone_does_not_hold(self):
        """AUTO_MERGE without an operation does not hold (review 9 kept this): git 2.50 leaves a stale one after a
        rebase that completed without a conflict, and it names only a tree in the clone's shared object store."""
        rec = self.prepare(repo=self.origin, branch="feature")
        tree = git("rev-parse", "HEAD^{tree}", cwd=rec["path"]).strip()
        with open(os.path.join(self.gitdir(rec["path"]), "auto_merge"), "w") as f:      # any case
            f.write(tree + "\n")
        self.assertEqual(ws.assess(rec["path"])[:2], (True, "pushed"))

    def test_a_stopped_cherry_pick_holds(self):
        """A single pick (CHERRY_PICK_HEAD) and a sequence (sequencer/), published commits or not."""
        rec = self.prepare(repo=self.origin, branch="feature")
        stopped = self.run_git("cherry-pick", "origin/side", cwd=rec["path"])
        self.assertNotEqual(stopped.returncode, 0)
        git("checkout", "HEAD", "--", "f.txt", cwd=rec["path"])
        self.clean(rec["path"])
        self.assert_operation_holds(rec, "CHERRY_PICK_HEAD")
        tid = "t20261114170000-000000b1"
        rec = self.prepare(tid, repo=self.origin)
        path = rec["path"]
        local = self.commit(path, "local.txt")
        git("reset", "-q", "--hard", "origin/feature", cwd=path)
        stopped = self.run_git("cherry-pick", "origin/side", local, cwd=path)
        self.assertNotEqual(stopped.returncode, 0)
        git("reset", "-q", "--hard", cwd=path)
        self.clean(path)
        self.assertTrue(os.path.isdir(os.path.join(self.gitdir(path), "sequencer")))
        ok, reason, _ = ws.assess(path)
        self.assertEqual((ok, reason.code), (False, "unpushed_operation_state"), reason)
        self.assertIn("sequencer", reason)

    def test_a_bisect_in_progress_holds(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        git("bisect", "start", "HEAD", "HEAD~1", cwd=rec["path"])
        self.clean(rec["path"])
        self.assert_operation_holds(rec, "BISECT_LOG")

    def test_a_stopped_rebase_of_published_commits_holds(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        stopped = self.run_git("rebase", "origin/side", cwd=rec["path"])
        self.assertNotEqual(stopped.returncode, 0)
        git("reset", "-q", "--hard", cwd=rec["path"])
        self.clean(rec["path"])
        self.assert_operation_holds(rec, "rebase-merge")

    def stopped_am(self, path):
        """A real `git am` of a mailed patch that fails to apply and leaves its state in rebase-apply/; the patch's
        content (UNPUBLISHED-MAIL-CONTENT) exists nowhere but that state. The tree is reset clean, HEAD is published."""
        patch = git("format-patch", "-1", "--stdout", "origin/side", cwd=path)
        patch = patch.replace("+side\n", "+UNPUBLISHED-MAIL-CONTENT\n")
        self.assertIn("UNPUBLISHED-MAIL-CONTENT", patch)
        stopped = subprocess.run(["git", "am"], cwd=path, input=patch, capture_output=True, text=True, env=GIT_ENV)
        self.assertNotEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)  # f.txt exists on feature
        git("reset", "-q", "--hard", "HEAD", cwd=path)
        self.clean(path)
        state = os.path.join(self.gitdir(path), "rebase-apply")
        self.assertTrue(os.path.isdir(state))
        return state

    def assert_patch_kept(self, settled):
        held = settled["path"]
        found = []
        for directory, _, files in os.walk(self.gitdir(held)):
            for name in files:
                with open(os.path.join(directory, name), "rb") as f:
                    if b"UNPUBLISHED-MAIL-CONTENT" in f.read():
                        found.append(name)
        self.assertTrue(found, "the stopped am's patch is gone")

    def test_a_stopped_am_holds_outright(self):
        """A real stopped `git am` (review 8's reviewer: the old test synthesized rebase-apply/)."""
        rec = self.prepare(repo=self.origin, branch="feature")
        self.stopped_am(rec["path"])
        settled = self.assert_operation_holds(rec, "rebase-apply")
        self.assert_patch_kept(settled)

    def test_a_stopped_am_state_dir_in_another_case_holds_on_a_case_insensitive_filesystem(self):
        """Review 8 of held-settle-fix (gpt-6.1-sol), P1: on macOS's usual case-insensitive filesystem git reads
        Rebase-Apply/ as rebase-apply/; the case-sensitive name check archived the worktree and cleanup deleted the
        unpublished patch. Real git; the reviewer's reproduction."""
        probe = os.path.join(self.tmp, "CaseProbe")
        os.makedirs(probe)
        if not os.path.exists(os.path.join(self.tmp, "caseprobe")):
            self.skipTest("the temp filesystem is case-sensitive: git would not read Rebase-Apply/ as an am in "
                          "progress here (the casefold scan is covered by test_operation_state_names_match_any_case)")
        rec = self.prepare(repo=self.origin, branch="feature")
        state = self.stopped_am(rec["path"])
        os.rename(state, os.path.join(os.path.dirname(state), "Rebase-Apply"))
        self.assertIn("Rebase-Apply", os.listdir(os.path.dirname(state)))
        self.assertNotIn("rebase-apply", os.listdir(os.path.dirname(state)))
        status = git("status", cwd=rec["path"])
        self.assertIn("am session", status)             # git itself still sees the stopped am
        settled = self.assert_operation_holds(rec, "Rebase-Apply")
        self.assert_patch_kept(settled)
        listed = [name for name, _ in ws._op_state_files(self.gitdir(settled["path"]))]
        self.assertIn("Rebase-Apply/", listed)          # the late-writer snapshot walks it too

    def test_a_finished_or_aborted_operation_leaves_a_clean_pushed_worktree_that_archives(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        self.assertEqual(ws.assess(rec["path"])[:2], (True, "pushed"))
        git("merge", "--no-commit", "--no-ff", "-s", "ours", "origin/side", cwd=rec["path"])
        git("merge", "--abort", cwd=rec["path"])
        git("bisect", "start", "HEAD", "HEAD~1", cwd=rec["path"])
        git("bisect", "reset", cwd=rec["path"])
        settled = ws.settle(rec, self.root)
        self.assertEqual((settled["state"], settled["reason_code"]), ("archived", "pushed"), settled)

    def test_operation_state_names_match_any_case(self):
        """Review 9: the git-dir scan and the snapshot walker match operation state names case-insensitively (a
        case-insensitive filesystem resolves any case to git's own name). Runs on any filesystem: a plain directory."""
        gitdir = os.path.join(self.tmp, "fake-gitdir")
        os.makedirs(os.path.join(gitdir, "Rebase-Apply"))
        with open(os.path.join(gitdir, "Rebase-Apply", "patch"), "w") as f:
            f.write("unpublished\n")
        for name in ("Merge_Head", "bisect_log", "auto_merge", "Notes_Merge_Partial", "orig_head", "HEAD", "config"):
            with open(os.path.join(gitdir, name), "w") as f:
                f.write("x\n")
        os.makedirs(os.path.join(gitdir, "SEQUENCER"))
        self.assertEqual(sorted(ws._operation_state(gitdir), key=str.casefold),
                         sorted(["Rebase-Apply", "Merge_Head", "bisect_log", "auto_merge", "Notes_Merge_Partial",
                                 "SEQUENCER"], key=str.casefold))
        listed = {name for name, _ in ws._op_state_files(gitdir)}
        for name in ("Rebase-Apply/", "Rebase-Apply/patch", "Merge_Head", "bisect_log", "auto_merge",
                     "Notes_Merge_Partial", "orig_head", "SEQUENCER/"):
            self.assertIn(name, listed)
        self.assertNotIn("HEAD", listed)
        self.assertNotIn("config", listed)
        for name in os.listdir(gitdir):
            path = os.path.join(gitdir, name)
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
        self.assertEqual(ws._operation_state(gitdir), [])

    def test_operation_state_that_cannot_be_read_still_holds(self):
        """Presence alone counts: a directory or a mode-0 file in a state file's place holds as an operation, and a
        git dir that cannot be listed holds as unreadable (no operation can be ruled out)."""
        rec = self.prepare(repo=self.origin, branch="feature")
        gitdir = self.gitdir(rec["path"])
        for rel in ("BISECT_LOG", "sequencer/todo", "rebase-merge/done", "MERGE_HEAD"):
            with self.subTest(rel=rel):
                os.makedirs(os.path.join(gitdir, rel))
                ok, reason, _ = ws.assess(rec["path"])
                self.assertEqual((ok, reason.code), (False, "unpushed_operation_state"), reason)
                self.assertIn(rel.split("/")[0], reason)
                shutil.rmtree(os.path.join(gitdir, rel.split("/")[0]))
        if os.geteuid() != 0:
            os.makedirs(os.path.join(gitdir, "sequencer"))
            todo = os.path.join(gitdir, "sequencer", "todo")
            with open(todo, "w") as f:
                f.write("pick " + self.head(rec["path"]) + " published\n")
            os.chmod(todo, 0)                               # unlinkable at cleanup: the dir is writable
            ok, reason, _ = ws.assess(rec["path"])
            self.assertEqual((ok, reason.code), (False, "unpushed_operation_state"), reason)
            os.chmod(todo, 0o600)
            shutil.rmtree(os.path.join(gitdir, "sequencer"))
        self.assertEqual(ws.assess(rec["path"])[0], True)
        real = os.listdir

        def listdir(p="."):
            if isinstance(p, str) and os.path.realpath(p) == os.path.realpath(gitdir):
                raise PermissionError(13, "Permission denied", p)
            return real(p)
        with mock.patch.object(ws.os, "listdir", listdir):
            ok, reason, _ = ws.assess(rec["path"])
        self.assertEqual((ok, reason.code), (False, "unreadable_git_state"), reason)
        self.assertIn("cannot be listed", reason)

    def test_autostash_and_reflog_written_after_the_assessment_are_in_the_snapshot(self):
        """Neither changes a working-tree file, HEAD or the index; the snapshot sees them anyway."""
        def autostash(path):
            sha = git("commit-tree", "-p", "HEAD", "-m", "stash", "HEAD^{tree}", cwd=path).strip()
            with open(os.path.join(self.gitdir(path), "MERGE_AUTOSTASH"), "w") as f:
                f.write(sha + "\n")

        def reflog(path):
            sha = git("commit-tree", "-p", "HEAD", "-m", "gone", "HEAD^{tree}", cwd=path).strip()
            head = self.head(path)
            with open(os.path.join(self.gitdir(path), "logs", "HEAD"), "a") as f:
                f.write(f"{head} {sha} t <t@x> 1 +0000\treset: moving to x\n{sha} {head} t <t@x> 1 +0000\tback\n")
        for i, late in enumerate((autostash, reflog)):
            tid = "t2026110815%02d00-000000%02x" % (i, 0xe0 + i)
            with self.subTest(late=late.__name__):
                rec = self.prepare(tid, repo=self.origin, branch="feature" if not i else None)
                real = ws._published_at

                def published(path, s, deadline=None, late=late):
                    late(path)
                    return real(path, s, deadline)
                with mock.patch.object(ws, "_published_at", published):
                    settled = ws.settle(rec, self.root)
                self.assertEqual((settled["state"], settled["reason_code"]), ("held", "not_quiescent"), settled)

    # --- (2) recovery refs for ORIG_HEAD and the worktree's reflog -------------------------------------------------

    def test_reset_amend_and_rebase_leave_recovery_refs_that_outlive_the_cleanup(self):
        cases = {}
        # reset: two local commits reset away; ORIG_HEAD names the newer, which keeps both
        tid = "t20261108160000-000000f0"
        rec = self.prepare(tid, repo=self.origin, branch="feature")
        older = self.commit(rec["path"], "l1.txt")
        newer = self.commit(rec["path"], "l2.txt")
        git("reset", "-q", "--hard", "origin/feature", cwd=rec["path"])
        cases[tid] = (rec, [older, newer], {"orig-head": newer})
        # amend: the pre-amend commit is only in the reflog (amend writes no ORIG_HEAD); the amended one is pushed
        tid = "t20261108160100-000000f1"
        rec = self.prepare(tid, repo=self.origin)
        before = self.commit(rec["path"], "a.txt", "first\n")
        with open(os.path.join(rec["path"], "a.txt"), "w") as f:
            f.write("amended\n")
        git("commit", "-q", "-a", "--amend", "-m", "amended", cwd=rec["path"])
        git("push", "-q", "origin", "HEAD:refs/heads/task/" + tid, cwd=rec["path"])
        cases[tid] = (rec, [before], {"reflog-1": before})
        # rebase: a local commit rebased onto a new main and pushed; ORIG_HEAD names the pre-rebase one
        tid = "t20261108160200-000000f2"
        rec = self.prepare(tid, repo=self.origin)
        pre = self.commit(rec["path"], "r.txt")
        seed = os.path.join(self.tmp, "main-seed")
        git("clone", "-q", self.origin, seed)
        self.commit(seed, "upstream.txt")
        git("push", "-q", "origin", "HEAD:main", cwd=seed)
        git("fetch", "-q", "origin", cwd=rec["path"])
        git("rebase", "-q", "origin/main", cwd=rec["path"])
        git("push", "-q", "origin", "HEAD:refs/heads/task/" + tid, cwd=rec["path"])
        cases[tid] = (rec, [pre], {"orig-head": pre})

        for tid, (rec, lost, want) in sorted(cases.items()):
            with self.subTest(tid=tid):
                settled = ws.settle(rec, self.root)
                self.assertEqual((settled["state"], settled.get("detached"), settled["recovery_refs"]),
                                 ("archived", True, len(want)), settled)
                refs = self.recovery(tid)
                day = time.strftime("%Y%m%d", time.gmtime())
                self.assertEqual(refs, {f"{ws.RECOVERY_REF_PREFIX}{day}/{tid}/{k}": v for k, v in want.items()})
                self.age(settled)
        report = ws.cleanup_archive(self.root)
        self.assertEqual((sorted(report["deleted"]), report["errors"]), (sorted(cases), []), report)
        clone = os.path.join(self.root, "repos", "demo")
        git("-c", "gc.pruneExpire=now", "gc", "-q", "--prune=now", cwd=clone)   # only refs keep objects now
        for tid, (rec, lost, want) in cases.items():
            idx = ws.read_index(self.root)[tid]
            self.assertEqual((idx["state"], idx["recovery_refs"]), ("deleted", len(want)), idx)
            self.assertFalse(os.path.exists(rec["path"]))
            for sha in lost:
                self.assertTrue(any(self.reachable(sha, ref) for ref in self.recovery(tid)), (tid, sha))

    def test_clean_pushed_work_needs_no_recovery_ref(self):
        rec = ws.settle(self.prepare(repo=self.origin, branch="feature"), self.root)
        self.assertEqual((rec["state"], rec["recovery_refs"]), ("archived", 0), rec)
        self.assertEqual(self.recovery(), {})

    # --- round 10 audit: every git-defined name matches the way the filesystem resolves it ------------------------

    def test_a_reflog_dir_in_another_case_keeps_its_recovery_ref_through_the_cleanup(self):
        """Review of round 9 (gpt-6.1-sol), P1, the reviewer's reproduction in real git: _op_state_files listed
        Logs/HEAD, the reflog reader kept only "logs/", so a commit only HEAD's reflog reached got no recovery ref and
        the cleanup deleted it."""
        if not self.case_insensitive():
            self.skipTest("the temp filesystem is case-sensitive: git would not write HEAD's reflog into Logs/ here "
                          "(the casefold reader is covered by test_the_reflog_reader_matches_logs_in_any_case)")
        rec = self.prepare(repo=self.origin, branch="feature")
        path = rec["path"]
        published = self.head(path)
        git("checkout", "-q", "--detach", cwd=path)
        secret = self.commit(path, "secret.txt", "only the reflog has me\n")
        git("reset", "-q", "--hard", published, cwd=path)
        git("reset", "-q", "--hard", published, cwd=path)        # ORIG_HEAD is the published commit now
        gitdir = self.gitdir(path)
        with open(os.path.join(gitdir, "ORIG_HEAD")) as f:
            self.assertEqual(f.read().strip(), published)
        os.rename(os.path.join(gitdir, "logs"), os.path.join(gitdir, "Logs"))
        self.assertIn("Logs", os.listdir(gitdir))
        self.assertIn(secret, git("reflog", "--format=%H", "HEAD", cwd=path))   # git still reads it
        settled = ws.settle(rec, self.root)
        self.assertEqual((settled["state"], settled["recovery_refs"]), ("archived", 1), settled)
        day = time.strftime("%Y%m%d", time.gmtime())
        self.assertEqual(self.recovery(), {f"{ws.RECOVERY_REF_PREFIX}{day}/{TID}/reflog-1": secret})
        self.age(settled)
        report = ws.cleanup_archive(self.root)
        self.assertEqual((report["deleted"], report["errors"]), ([TID], []), report)
        clone = os.path.join(self.root, "repos", "demo")
        git("-c", "gc.pruneExpire=now", "gc", "-q", "--prune=now", cwd=clone)
        self.assertEqual(git("cat-file", "-t", secret, cwd=clone).strip(), "commit")
        self.assertTrue(any(self.reachable(secret, ref) for ref in self.recovery()))

    def test_the_reflog_reader_matches_logs_in_any_case(self):
        """Any filesystem: a plain directory standing in for the git dir. A case variant of logs/ is read, and a
        non-directory in its place, in any case, holds (its reflogs are unknown)."""
        rec = self.prepare(repo=self.origin, branch="feature")
        sha = self.head(rec["path"])
        gitdir = os.path.join(self.tmp, "fake-gitdir")
        os.makedirs(os.path.join(gitdir, "LoGs", "refs", "heads"))
        line = f"{'0' * 40} {sha} t <t@x> 1 +0000\tcommit\n"
        for rel in (("LoGs", "HEAD"), ("LoGs", "refs", "heads", "x")):
            with open(os.path.join(gitdir, *rel), "w") as f:
                f.write(line)
        orig, logged = ws._recovery_candidates(rec["path"], gitdir)
        self.assertEqual((orig, logged), (None, [sha, sha]))
        shutil.rmtree(os.path.join(gitdir, "LoGs"))
        with open(os.path.join(gitdir, "LOGS"), "w") as f:
            f.write("not a directory\n")
        with self.assertRaises(ws.StateUnreadableError) as cm:
            ws._recovery_candidates(rec["path"], gitdir)
        self.assertIn("LOGS/ is not a directory", str(cm.exception))

    def test_the_snapshot_leaves_out_the_worktrees_own_dot_git_in_any_case_and_nothing_else(self):
        """_snapshot leaves out the worktree's own top-level .git (`git worktree repair` rewrites it after a move). A
        case variant that IS that entry (case-insensitive filesystem) is left out too; one beside a distinct .git
        (case-sensitive filesystem) is a separate entry and stays in."""
        rec = self.prepare(repo=self.origin, branch="feature")
        path = rec["path"]
        if self.case_insensitive():
            os.rename(os.path.join(path, ".git"), os.path.join(path, ".GIT"))
            self.assertIn(".GIT", os.listdir(path))
            self.assertTrue(ws._is_own_dotgit(path, ".GIT"))
            files = {e[0] for e in ws._snapshot(path, git=False)[0]}
            self.assertNotIn(".GIT", files)
            self.assertEqual(ws._snapshot(path)[1]["head"], self.head(path))   # git still opens it
        else:
            os.makedirs(os.path.join(path, ".GIT"))
            self.assertFalse(ws._is_own_dotgit(path, ".GIT"))
            files = {e[0] for e in ws._snapshot(path, git=False)[0]}
            self.assertIn(".GIT", files)
        self.assertNotIn(".git", files)

    def test_an_admin_dir_named_through_a_case_variant_of_dot_git_worktrees_is_found_and_deleted(self):
        """_clone_of_admin (registry repair) and _AdminDir (cleanup) compared .git/worktrees exactly; a worktree whose
        .git file names <clone>/.GIT/Worktrees/<id>, which git opens on a case-insensitive filesystem, was skipped by
        the repair and its archive was never deleted. Now matched when the filesystem resolves it to the clone's own
        .git/worktrees, and only then."""
        clone = os.path.join(self.root, "repos", "demo")
        foreign = os.path.join(self.tmp, "repos", "demo", ".GIT", "Worktrees", "x")
        self.assertIsNone(ws._clone_of_admin(foreign, self.root))           # not under <root>/repos: never
        if not self.case_insensitive():
            self.skipTest("the temp filesystem is case-sensitive: git would not open .GIT/Worktrees/ as .git/worktrees/")
        settled = ws.settle(self.prepare(repo=self.origin, branch="feature"), self.root)
        self.assertEqual(settled["state"], "archived", settled)
        path = settled["path"]
        with open(os.path.join(path, ".git")) as f:
            admin = ws._parse_gitfile(f.read(), path)
        variant = os.path.join(clone, ".GIT", "Worktrees", os.path.basename(admin))
        with open(os.path.join(path, ".git"), "w") as f:
            f.write(f"gitdir: {variant}\n")
        self.assertEqual(git("rev-parse", "HEAD", cwd=path).strip(), self.head(path))     # git opens it
        self.assertEqual(ws._clone_of_admin(variant, self.root), clone)
        self.assertIsNone(ws._clone_of_admin(os.path.join(clone, ".GIT", "Elsewhere", "x"), self.root))
        self.age(settled)
        report = ws.cleanup_archive(self.root)
        self.assertEqual((report["deleted"], report["errors"]), ([TID], []), report)
        self.assertFalse(os.path.exists(path))
        self.assertFalse(os.path.exists(admin))

    def reset_away(self, path):
        lost = self.commit(path, "lost.txt")
        git("reset", "-q", "--hard", "HEAD~1", cwd=path)
        return lost

    def failing_update_ref(self):
        real = ws._git

        def fake(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            if "update-ref" in args and "--stdin" in args:
                raise ws.WorkspaceError("git update-ref failed (exit 128): cannot lock ref")
            return real(args, cwd=cwd, timeout=timeout, **kw)
        return mock.patch.object(ws, "_git", side_effect=fake)

    def test_a_recovery_ref_that_cannot_be_written_holds_at_settle(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        lost = self.reset_away(rec["path"])
        with self.failing_update_ref():
            settled = ws.settle(rec, self.root)
        held = os.path.join(self.root, "held", TID)
        self.assertEqual((settled["state"], settled["path"], settled["reason_code"]),
                         ("held", held, "recovery_refs_failed"), settled)
        self.assertNotIn("recovery_refs", settled)
        self.assertEqual(os.listdir(os.path.join(self.root, "archive")), [])
        self.assertIn(lost, git("reflog", "--format=%H", cwd=held))

    def test_an_archive_from_before_recovery_refs_gets_them_at_cleanup_or_is_held(self):
        """A worktree archived before this change (or written to since) gets its recovery refs before deletion; when
        they cannot be written it is held, never deleted."""
        for fail in (True, False):
            with self.subTest(fail=fail):
                tid = TID if fail else TID2
                rec = ws.settle(self.prepare(tid, repo=self.origin, branch="feature" if fail else None), self.root)
                self.assertEqual((rec["state"], rec["recovery_refs"]), ("archived", 0), rec)
                lost = self.reset_away(rec["path"])        # detached at a pushed commit: commit, reset back
                self.age(rec)
                if fail:
                    with self.failing_update_ref():
                        report = ws.cleanup_archive(self.root)
                    self.assertEqual(report["deleted"], [], report)
                    idx = ws.read_index(self.root)[tid]
                    self.assertEqual((idx["state"], idx["reason_code"]), ("held", "recovery_refs_failed"), idx)
                    self.assertIn(lost, git("reflog", "--format=%H", cwd=idx["path"]))
                    self.assertEqual(self.recovery(tid), {})
                else:
                    report = ws.cleanup_archive(self.root)
                    self.assertEqual(report["deleted"], [tid], report)
                    self.assertEqual(ws.read_index(self.root)[tid]["recovery_refs"], 1)
                    self.assertEqual(list(self.recovery(tid).values()), [lost])

    def test_preserving_twice_adds_nothing_and_a_bad_task_id_is_refused(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        lost = self.reset_away(rec["path"])
        self.assertEqual(ws.preserve_recovery_refs(rec["path"], TID), 1)
        self.assertEqual(ws.preserve_recovery_refs(rec["path"], TID), 1)
        self.assertEqual(list(self.recovery().values()), [lost])
        with self.assertRaises(ws.WorkspaceError):
            ws.preserve_recovery_refs(rec["path"], "../../heads/main")

    # --- review 5 (gpt-6.1-sol): unreadable state, short ids ---------------------------------------------------

    def only_orig_head(self, path):
        """An unpublished commit that ORIG_HEAD alone names (no reflog, no ref): the reviewer's reproduction."""
        sha = git("commit-tree", "-p", "HEAD", "-m", "only in ORIG_HEAD", "HEAD^{tree}", cwd=path).strip()
        orig = os.path.join(self.gitdir(path), "ORIG_HEAD")
        with open(orig, "w") as f:
            f.write(sha + "\n")
        return sha, orig

    def test_an_unreadable_or_malformed_orig_head_holds_and_is_never_taken_as_missing(self):
        """Review 5, P1 #2: _read_small() returned None for an unreadable ORIG_HEAD, so its only commit got no
        recovery ref (`recovery_refs=0`), the worktree was archived, and the cleanup deleted it."""
        def unreadable(orig):
            os.chmod(orig, 0)

        def malformed(orig):
            with open(orig, "w") as f:
                f.write("not an object id\n")

        def directory(orig):
            os.remove(orig)
            os.mkdir(orig)
        cases = [malformed, directory] + ([unreadable] if os.geteuid() != 0 else [])
        for i, spoil in enumerate(cases):
            tid = "t2026111416%02d00-000000%02x" % (i, 0xa0 + i)
            with self.subTest(spoil=spoil.__name__):
                rec = self.prepare(tid, repo=self.origin, branch="feature" if not i else None)
                sha, orig = self.only_orig_head(rec["path"])
                spoil(orig)
                ok, reason, _ = ws.assess(rec["path"])
                self.assertEqual((ok, reason.code), (False, "unreadable_git_state"), reason)
                with self.assertRaises(ws.StateUnreadableError):
                    ws.preserve_recovery_refs(rec["path"], tid)
                settled = ws.settle(rec, self.root)
                held = os.path.join(self.root, "held", tid)
                self.assertEqual((settled["state"], settled["path"], settled["reason_code"]),
                                 ("held", held, "unreadable_git_state"), settled)
                self.assertEqual(self.recovery(tid), {})
                self.assertEqual(git("cat-file", "-t", sha, cwd=held).strip(), "commit")

    def test_an_orig_head_made_unreadable_in_an_archived_worktree_holds_at_cleanup(self):
        if os.geteuid() == 0:
            self.skipTest("root reads a mode-0 file")
        rec = ws.settle(self.prepare(repo=self.origin, branch="feature"), self.root)
        self.assertEqual(rec["state"], "archived", rec)
        self.age(rec)
        sha, orig = self.only_orig_head(rec["path"])
        os.chmod(orig, 0)
        report = ws.cleanup_archive(self.root)
        self.assertEqual(report["deleted"], [], report)
        idx = ws.read_index(self.root)[TID]
        self.assertEqual((idx["state"], idx["reason_code"]), ("held", "unreadable_git_state"), idx)
        self.assertEqual(git("cat-file", "-t", sha, cwd=idx["path"]).strip(), "commit")


class RecoveryRefExpiryTests(_Base):
    """Owner decision 2026-11-14: recovery refs expire 30 days after creation; the daily cleanup deletes them, only
    under refs/cortados-recovery/, only at the value it read. Real git in a real clone; the clock is cleanup's `now`."""

    NOW = 1794614400.0                                # 2026-11-14 00:00:00 UTC

    def setUp(self):
        super().setUp()
        self.prepare(repo=self.origin, branch="feature")          # makes the clone repos/demo
        self.clone = os.path.join(self.root, "repos", "demo")
        self.main = git("rev-parse", "origin/main", cwd=self.clone).strip()
        self.other = git("commit-tree", "-p", self.main, "-m", "lost", self.main + "^{tree}", cwd=self.clone).strip()

    def refs(self, prefix="refs/"):
        out = git("for-each-ref", "--format=%(refname) %(objectname)", prefix, cwd=self.clone)
        return dict(line.split() for line in out.splitlines())

    def day(self, days_before):
        return time.strftime("%Y%m%d", time.gmtime(self.NOW - days_before * 86400))

    def put(self, ref, sha=None):
        git("update-ref", ref, sha or self.other, cwd=self.clone)
        return ref

    def test_the_retention_is_thirty_days_from_the_end_of_the_creation_day(self):
        self.assertEqual(ws.RECOVERY_REF_RETENTION_S, 30 * 24 * 3600)
        self.assertEqual(time.strftime("%Y-%m-%d %H:%M", time.gmtime(self.NOW)), "2026-11-14 00:00")
        self.assertTrue(ws.recovery_ref_expired("20261014", self.NOW))       # ended 2026-10-15 00:00: 30 days
        self.assertFalse(ws.recovery_ref_expired("20261014", self.NOW - 1))
        self.assertFalse(ws.recovery_ref_expired("20261015", self.NOW))

    def test_old_refs_are_deleted_new_and_undated_kept_and_nothing_else_touched(self):
        P = ws.RECOVERY_REF_PREFIX
        old = [self.put(f"{P}{self.day(31)}/{TID}/orig-head"), self.put(f"{P}{self.day(45)}/{TID2}/reflog-1")]
        new = [self.put(f"{P}{self.day(29)}/{TID}/reflog-1"), self.put(f"{P}{self.day(0)}/{TID2}/orig-head")]
        legacy = self.put(f"{P}{TID}/reflog-7")
        # outside the namespace or not one of its two layouts, all named like old recovery refs: never touched
        outside = [self.put(f"refs/cortados-recovery-old/{self.day(90)}/{TID}/orig-head"),
                   self.put(f"refs/heads/{self.day(90)}/{TID}/x"), self.put(f"refs/tags/{self.day(90)}"),
                   self.put(f"{P}notes/{self.day(90)}"), self.put(f"{P}{self.day(90)}/not-a-task/x")]
        before = self.refs()
        report = ws.cleanup_archive(self.root, now=self.NOW)
        self.assertEqual((report["recovery_refs_expired"], report["recovery_refs_dated"], report["errors"]),
                         (2, 1, []), report)
        self.assertNotIn(TID, json.dumps(report["recovery_refs_expired"]))       # a number, never names
        after = self.refs()
        for ref in old:
            self.assertNotIn(ref, after)
        for ref in new + outside:
            self.assertEqual(after.get(ref), before[ref], ref)
        # the undated ref is renamed to today's date at the same commit, never deleted
        self.assertNotIn(legacy, after)
        dated = f"{P}{self.day(0)}/{TID}/reflog-7"
        self.assertEqual(after.get(dated), self.other)
        self.assertEqual(set(after), set(before) - set(old) - {legacy} | {dated})
        # ...and kept until 30 days after that day, then deleted
        report = ws.cleanup_archive(self.root, now=self.NOW + 30 * 86400)
        self.assertEqual((report["recovery_refs_expired"], report["recovery_refs_dated"]), (1, 0), report)
        self.assertIn(dated, self.refs())
        report = ws.cleanup_archive(self.root, now=self.NOW + 31 * 86400)
        self.assertEqual(report["recovery_refs_expired"], 2, report)          # the 29-day-old one went too
        self.assertNotIn(dated, self.refs())
        self.assertEqual({r: o for r, o in self.refs().items() if r in outside}, {r: before[r] for r in outside})

    def test_an_expired_ref_that_moved_after_it_was_read_is_not_deleted(self):
        ref = self.put(f"{ws.RECOVERY_REF_PREFIX}{self.day(40)}/{TID}/orig-head")
        real = ws._git

        def racing(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            if "update-ref" in args and "-d" in args:
                self.assertEqual(args[-2:], [ref, self.other])               # the old value is always passed
                git("update-ref", ref, self.main, cwd=self.clone)             # a writer moves it in between
            return real(args, cwd=cwd, timeout=timeout, **kw)
        with mock.patch.object(ws, "_git", side_effect=racing):
            report = ws.cleanup_archive(self.root, now=self.NOW)
        self.assertEqual(report["recovery_refs_expired"], 0, report)
        self.assertEqual(len(report["errors"]), 1, report)
        self.assertIn("changed since read", report["errors"][0])
        self.assertEqual(self.refs(ws.RECOVERY_REF_PREFIX), {ref: self.main})

    def test_a_symbolic_recovery_ref_is_never_followed_and_is_reported(self):
        """Review 5, P1 #1: `update-ref -d` through an expired symbolic recovery ref deleted the branch it named (and
        the cleanup reported success); the undated-ref rename followed it the same way."""
        P = ws.RECOVERY_REF_PREFIX
        valuable, other = self.put("refs/heads/valuable"), self.put("refs/heads/valuable-2", self.main)
        expired_sym = f"{P}{self.day(40)}/{TID}/orig-head"
        legacy_sym = f"{P}{TID2}/reflog-1"
        git("symbolic-ref", expired_sym, valuable, cwd=self.clone)
        git("symbolic-ref", legacy_sym, other, cwd=self.clone)
        plain = self.put(f"{P}{self.day(40)}/{TID2}/orig-head")             # an ordinary expired ref still goes
        before = self.refs()
        report = ws.cleanup_archive(self.root, now=self.NOW)
        self.assertEqual((report["recovery_refs_expired"], report["recovery_refs_dated"]), (1, 0), report)
        self.assertEqual(len(report["errors"]), 1, report)
        self.assertIn("2 symbolic ref(s)", report["errors"][0])
        after = self.refs()
        self.assertEqual((after.get(valuable), after.get(other)), (before[valuable], before[other]))
        self.assertNotIn(plain, after)
        for sym, target in ((expired_sym, valuable), (legacy_sym, other)):
            self.assertEqual(git("symbolic-ref", sym, cwd=self.clone).strip(), target)
        done = ws.expire_recovery_refs(self.clone, self.NOW + 365 * 86400)
        self.assertEqual((done["expired"], done["dated"], done["symbolic"]), (0, 0, 2), done)
        self.assertEqual({r: self.refs().get(r) for r in (valuable, other)}, {valuable: before[valuable],
                                                                              other: before[other]})

    def test_expiry_writes_never_dereference(self):
        """Every update-ref the expiry runs passes --no-deref: a ref turned symbolic after it was listed is
        written as itself, never through to its target."""
        P = ws.RECOVERY_REF_PREFIX
        self.put(f"{P}{self.day(40)}/{TID}/orig-head")
        self.put(f"{P}{TID2}/reflog-1")
        seen, real = [], ws._git

        def spy(args, cwd=None, timeout=ws.GIT_TIMEOUT_S, **kw):
            if "update-ref" in args:
                seen.append(list(args))
            return real(args, cwd=cwd, timeout=timeout, **kw)
        with mock.patch.object(ws, "_git", side_effect=spy):
            done = ws.expire_recovery_refs(self.clone, self.NOW)
        self.assertEqual((done["expired"], done["dated"]), (1, 1), done)
        self.assertEqual(len(seen), 2)
        for args in seen:
            self.assertIn("--no-deref", args)

    def test_a_new_recovery_ref_is_dated_with_its_creation_day(self):
        path = os.path.join(self.root, "active", TID)
        git("commit", "-q", "--allow-empty", "-m", "lost", cwd=path)
        lost = git("rev-parse", "HEAD", cwd=path).strip()
        git("reset", "-q", "--hard", "HEAD~1", cwd=path)
        self.assertEqual(ws.preserve_recovery_refs(path, TID, now=self.NOW - 3 * 86400), 1)
        want = f"{ws.RECOVERY_REF_PREFIX}{self.day(3)}/{TID}/orig-head"
        self.assertEqual(self.refs(ws.RECOVERY_REF_PREFIX), {want: lost})
        self.assertEqual(ws.preserve_recovery_refs(path, TID, now=self.NOW), 1)    # idempotent across days


class GitIsolationTests(_Base):
    """#119: a machine's git setup (an XDG ignore file, config injected through inherited GIT_* variables) must not
    reach the fixture. Planted before the fixture runs, as a user's shell or a parent git would leave them."""

    def setUp(self):
        hostile = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, hostile, ignore_errors=True)
        os.makedirs(os.path.join(hostile, "git"))
        with open(os.path.join(hostile, "git", "ignore"), "w") as f:
            f.write("hook-*.txt\n")
        hooks = os.path.join(hostile, "hooks")
        os.mkdir(hooks)
        with open(os.path.join(hooks, "post-checkout"), "w") as f:
            f.write('#!/bin/sh\necho ran > "$(git rev-parse --show-toplevel)/hook-machine.txt"\n')
        os.chmod(os.path.join(hooks, "post-checkout"), 0o755)
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": hostile,
                                           "GIT_CONFIG_PARAMETERS": f"'core.hookspath'='{hooks}'"})
        env.start()
        self.addCleanup(env.stop)
        super().setUp()

    def test_a_pushed_worktree_archives_whatever_the_machine_git_setup(self):
        rec = self.prepare(repo=self.origin, branch="feature")
        self.assertFalse(os.path.exists(os.path.join(rec["path"], "hook-machine.txt")))
        settled = ws.settle(rec, self.root)
        self.assertEqual(settled["state"], "archived", settled)


if __name__ == "__main__":
    unittest.main()
