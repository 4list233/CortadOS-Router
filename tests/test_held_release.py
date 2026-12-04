"""#100: the cleanup archives a held worktree that is provably published now, and frees its branch; every doubt keeps
it held. Real git on a throwaway origin, the module's pause seam patched (tests/test_workspaces.py fixtures)."""
import json
import os
import unittest
from unittest import mock

from cortados_router import child_tasks as ct
from cortados_router import workspaces as ws
from tests.test_child_tasks import ChildTaskBase
from tests.test_workspaces import TID, TID2, _Base, git


def free(path):
    return False


class HeldReleaseTests(_Base):
    def held(self, tid=TID):
        """A worktree on `feature` held for one transient untracked file, which is then gone."""
        rec = self.prepare(tid, repo=self.origin, branch="feature")
        extra = os.path.join(rec["path"], "transient.txt")
        with open(extra, "w") as f:
            f.write("x")
        rec = ws.settle(rec, self.root)
        self.assertEqual(rec["state"], "held", rec)
        ws.update_index(self.root, rec)
        os.unlink(os.path.join(rec["path"], "transient.txt"))
        return rec

    def state(self, tid=TID):
        return ws.read_index(self.root)[tid]["state"]

    def test_clean_published_held_worktree_is_archived_and_its_branch_freed(self):
        rec = self.held()
        report = ws.cleanup_archive(self.root, in_use=free)
        self.assertEqual((report["released"], report["errors"]), ([TID], []), report)
        done = ws.read_index(self.root)[TID]
        self.assertEqual((done["state"], done["path"]), ("archived", os.path.join(self.root, "archive", TID)))
        self.assertTrue(done["detached"], done)
        self.assertNotIn("held_paths", done)
        self.assertFalse(os.path.exists(rec["path"]))
        self.assertEqual(report["deleted"], [])                   # its three days start now
        again = self.prepare(TID2, repo="demo", branch="feature")
        self.assertEqual(git("rev-parse", "--abbrev-ref", "HEAD", cwd=again["path"]).strip(), "feature")

    def test_without_a_liveness_probe_nothing_held_is_touched(self):
        rec = self.held()
        self.assertEqual(ws.cleanup_archive(self.root)["released"], [])
        self.assertTrue(os.path.isdir(rec["path"]))

    def test_in_use_unknown_or_a_failing_probe_keeps_it_held(self):
        rec = self.held()

        def boom(path):
            raise OSError("ps")
        for probe in (lambda p: True, lambda p: None, boom):
            self.assertEqual(ws.cleanup_archive(self.root, in_use=probe)["released"], [])
            self.assertTrue(os.path.isdir(rec["path"]))

    def test_a_task_that_starts_using_it_during_the_assessment_keeps_it_held(self):
        rec = self.held()
        answers = iter([False, True])
        self.assertEqual(ws.cleanup_archive(self.root, in_use=lambda p: next(answers))["released"], [])
        self.assertEqual((self.state(), os.path.isdir(rec["path"])), ("held", True))

    def test_real_work_stays_held(self):
        rec = self.held()
        with open(os.path.join(rec["path"], "wip.txt"), "w") as f:
            f.write("wip")
        self.assertEqual(ws.cleanup_archive(self.root, in_use=free)["released"], [])
        git("add", ".", cwd=rec["path"])
        git("commit", "-q", "-m", "unpushed", cwd=rec["path"])
        self.assertEqual(ws.cleanup_archive(self.root, in_use=free)["released"], [])
        self.assertTrue(os.path.exists(os.path.join(rec["path"], "wip.txt")))
        git("push", "-q", "origin", "feature", cwd=rec["path"])
        self.assertEqual(ws.cleanup_archive(self.root, in_use=free)["released"], [TID])

    def test_an_in_progress_operation_stays_held(self):
        rec = self.held()
        gitdir = git("rev-parse", "--absolute-git-dir", cwd=rec["path"]).strip()
        os.mkdir(os.path.join(gitdir, "rebase-merge"))
        self.assertEqual(ws.cleanup_archive(self.root, in_use=free)["released"], [])
        self.assertEqual(self.state(), "held")

    def test_a_change_after_the_assessment_stays_held_without_a_false_record(self):
        rec = self.held()
        real = ws._quiet_assess

        def late(path, delays, deadline=None):
            out = real(path, delays, deadline=deadline)
            with open(os.path.join(path, "late.txt"), "w") as f:
                f.write("late")
            return out
        with mock.patch.object(ws, "_quiet_assess", late):
            report = ws.cleanup_archive(self.root, in_use=free)
        self.assertEqual(report["released"], [])
        now = ws.read_index(self.root)[TID]
        self.assertEqual((now["state"], now["path"]), ("held", rec["path"]))
        self.assertTrue(os.path.exists(os.path.join(rec["path"], "late.txt")))

    def test_an_unreaped_incident_is_never_released(self):
        # Batch B keeps the folder of a task whose child survived SIGKILL for inspection, also once it is published and
        # nothing uses it, and after the task's own record (with its unreaped.json) is pruned.
        rec = self.prepare(TID, repo=self.origin, branch="feature")
        d = os.path.join(self.tmp, "tasks", TID)
        os.makedirs(d)
        ct._write_json(os.path.join(d, ct.WORKSPACE_FILE), rec)
        ct._write_json(os.path.join(d, "cmd.json"), {"workspace_root": self.root})
        held = ct._settle_workspace(d, unreaped=True)
        self.assertEqual(held["state"], "held", held)
        self.assertEqual(ws.cleanup_archive(self.root, in_use=free)["released"], [])
        self.assertEqual((self.state(), os.path.isdir(held["path"])), ("held", True))

    def test_a_deferred_settle_of_an_unreaped_incident_is_held_not_archived(self):
        # cleanup.lock was busy when the runner settled: the next cleanup must keep the same hold, published or not.
        rec = self.prepare(TID, repo=self.origin)
        d = os.path.join(self.tmp, "tasks", TID)
        os.makedirs(d)
        ct._write_json(os.path.join(d, ct.WORKSPACE_FILE), rec)
        ct._write_json(os.path.join(d, "cmd.json"), {"workspace_root": self.root})
        with mock.patch.object(ws, "_cleanup_lock", side_effect=ws.CleanupBusyError("busy")):
            deferred = ct._settle_workspace(d, unreaped=True)
        self.assertEqual((deferred["state"], deferred["settle_deferred"]), ("active", True))
        self.assertEqual(ws.cleanup_archive(self.root, in_use=free)["settled"], [TID])
        done = ws.read_index(self.root)[TID]
        self.assertEqual((done["state"], done["reason_code"]), ("held", "writers_running"))
        self.assertTrue(done["unreaped"])
        self.assertTrue(os.path.isdir(os.path.join(self.root, "held", TID)))

    def test_a_record_naming_another_path_or_a_symlink_is_left_alone(self):
        rec = self.held()
        other = os.path.join(self.tmp, "elsewhere")
        os.rename(rec["path"], other)
        os.symlink(other, rec["path"])
        self.assertEqual(ws.cleanup_archive(self.root, in_use=free)["released"], [])
        self.assertTrue(os.path.islink(rec["path"]))
        ws.update_index(self.root, {**rec, "path": other})
        self.assertEqual(ws.cleanup_archive(self.root, in_use=free)["released"], [])
        self.assertTrue(os.path.isdir(other))


class HeldInUseTests(ChildTaskBase):
    """child_tasks.held_in_use: False only when no live task and no process works in the folder."""

    def setUp(self):
        super().setUp()
        self.folder = os.path.join(self.ws_root, "held", "t20261108120000-0000000a")
        os.makedirs(self.folder)
        p = mock.patch.object(ct, "_process_cwds", lambda: {"/"})
        p.start()
        self.addCleanup(p.stop)

    def test_free(self):
        self.assertIs(ct.held_in_use(self.folder), False)

    def test_a_running_task_with_that_cwd_holds_it_until_it_ends(self):
        sub = os.path.join(self.folder, "pkg")
        os.mkdir(sub)
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        tid = self.start(cwd=sub)
        self.assertTrue(ct.held_in_use(self.folder))
        self.call("cancel_task", task_id=tid)
        self.call("wait_task", task_id=tid, timeout_s=30)
        self.assertIs(ct.held_in_use(self.folder), False)

    def test_a_process_in_it_holds_it_and_an_unreadable_process_list_is_unknown(self):
        with mock.patch.object(ct, "_process_cwds", lambda: {os.path.join(self.folder, "x")}):
            self.assertTrue(ct.held_in_use(self.folder))
        with mock.patch.object(ct, "_process_cwds", lambda: None):
            self.assertIsNone(ct.held_in_use(self.folder))

    def test_a_live_task_with_an_unreadable_record_is_unknown(self):
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        tid = self.start()
        with open(os.path.join(ct.task_path(tid), "meta.json")) as f:
            good = f.read()
        with open(os.path.join(ct.task_path(tid), "meta.json"), "w") as f:
            f.write("{")
        self.assertIsNone(ct.held_in_use(self.folder))
        with open(os.path.join(ct.task_path(tid), "meta.json"), "w") as f:
            f.write(good)
        self.assertEqual(json.loads(good)["task_id"], tid)
        self.call("cancel_task", task_id=tid)

    def test_the_task_record_follows_a_release(self):
        d = os.path.join(self.tmp, "tasks", "t20261108120000-0000000a")
        os.makedirs(d)
        held = {"task_id": os.path.basename(d), "state": "held", "path": self.folder}
        ct._write_json(os.path.join(d, ct.WORKSPACE_FILE), held)
        ct._write_json(os.path.join(d, "cmd.json"), {"workspace_root": self.ws_root})
        self.assertEqual(ct._workspace_record(d, held["task_id"])["state"], "held")
        ws.update_index(self.ws_root, {**held, "state": "archived", "path": "/a"})
        self.assertEqual(ct._workspace_record(d, held["task_id"])["state"], "archived")


if __name__ == "__main__":
    unittest.main()
