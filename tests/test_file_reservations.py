"""#102: start_task's `files` reservation (two writers on one local file) and a resumed session's running tasks.
Fakes only (tests/test_child_tasks.py fixtures): no real child, no ssh, no provider."""
import json
import os
import threading
import unittest
from unittest import mock

from cortados_router import child_tasks as ct
from cortados_router import subagent_mcp as m
from tests.test_child_tasks import ChildTaskBase


class FileReservationTests(ChildTaskBase):
    def setUp(self):
        super().setUp()
        self.doc = os.path.join(self.work, "doc.md")
        with open(self.doc, "w") as f:
            f.write("x")
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"

    def refused(self, files, holder=None):
        r, _ = self.call("start_task", task="two", cwd=self.work, files=files)
        self.assertTrue(r.get("isError"), r)
        text = r["content"][0]["text"]
        if holder:
            self.assertIn(holder, text)
        return text

    def dirs(self):
        return sorted(n for n in os.listdir(ct.tasks_dir()) if ct.TASK_ID_RE.fullmatch(n))

    def test_an_overlapping_start_is_refused_before_anything_starts_and_names_the_holder(self):
        tid = self.start(files=[self.doc])
        before = self.dirs()
        self.assertIn(self.doc, self.refused([self.doc], tid))
        self.assertEqual(self.dirs(), before)
        _, st = self.call("task_status", task_id=tid)
        self.assertEqual(st["files"], [os.path.realpath(self.doc)])

    def test_a_folder_a_symlink_a_hard_link_and_another_spelling_overlap(self):
        tid = self.start(files=[self.doc])
        link, hard = os.path.join(self.tmp, "link.md"), os.path.join(self.tmp, "hard.md")
        os.symlink(self.doc, link)
        os.link(self.doc, hard)
        for other in (self.work, link, hard, os.path.join(self.work, "x", "..", "doc.md"),
                      os.path.join(self.work, "DOC.md")):
            with self.subTest(other=other):
                self.refused([other], tid)

    def test_a_reserved_folder_covers_a_file_not_made_yet_and_disjoint_files_start(self):
        tid = self.start(files=[self.work])
        self.refused([os.path.join(self.work, "new", "n.md")], tid)
        self.start(files=[os.path.join(self.tmp, "work-other.md")])       # a name prefix is not a parent

    def test_the_reservation_ends_with_the_task(self):
        tid = self.start(files=[self.doc])
        self.call("cancel_task", task_id=tid)
        self.call("wait_task", task_id=tid, timeout_s=30)
        self.start(files=[self.doc])

    def test_it_stays_while_the_ended_tasks_process_group_may_still_write(self):
        tid = self.start(files=[self.doc])
        self.call("cancel_task", task_id=tid)
        self.call("wait_task", task_id=tid, timeout_s=30)
        with mock.patch.object(ct, "_reservation_group_alive", lambda d: True):
            self.refused([self.doc], tid)

    def test_a_live_holder_with_an_unreadable_reservation_refuses(self):
        tid = self.start(files=[self.doc])
        with open(os.path.join(ct.task_path(tid), ct.FILES_RECORD), "w") as f:
            f.write("{")
        self.refused([os.path.join(self.tmp, "other.md")], tid)

    def test_a_failed_start_keeps_no_reservation(self):
        with mock.patch.object(ct, "_prepare", side_effect=ct.TaskError("no")):
            self.refused([self.doc])
        self.start(files=[self.doc])

    def test_concurrent_starts_give_one_holder(self):
        results, gate = [], threading.Barrier(4)

        def go():
            gate.wait()
            results.append(bool(self.call("start_task", task="t", cwd=self.work, files=[self.doc])[0].get("isError")))
        ts = [threading.Thread(target=go) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(sorted(results), [False, True, True, True])

    def test_bad_values_are_refused(self):
        for bad in ("doc.md", ["doc.md"], [""], [1], ["/a\0b"], [self.doc] * (ct.FILES_MAX + 1)):
            with self.subTest(bad=bad):
                self.refused(bad)

    def test_a_sub_orchestrators_worker_may_take_its_parents_file(self):
        parent = self.start(files=[self.doc])
        root = ct.tasks_dir()
        ct._check_reservations(root, [self.doc], exempt=parent)            # its own worker
        with self.assertRaises(ct.TaskError):
            ct._check_reservations(root, [self.doc], exempt=None)

    def test_the_execution_host_holds_the_reservation_of_a_remote_start(self):
        self._air()
        r, out = self.call("start_task", task="one", files=[self.doc], host="air")
        self.assertFalse(r.get("isError"), r)
        r, _ = self.call("start_task", task="two", files=[self.doc], host="air")
        self.assertTrue(r.get("isError"), r)
        self.assertIn(out["task_id"], r["content"][0]["text"])
        self.call("cancel_task", task_id=out["task_id"])

    def test_a_host_without_the_capability_is_refused_before_the_start_is_sent(self):
        sent = []

        def old(argv, stdin, timeout):
            sent.append(json.loads(stdin)["op"])
            return 1, b"", b"unexpected"
        self._air(transport=old)
        r, _ = self.call("start_task", task="one", files=[self.doc], host="air")
        self.assertTrue(r.get("isError"), r)
        self.assertNotIn("start", sent)


class SessionRecoveryTests(ChildTaskBase):
    SALT, SID = "0123456789abcdef0123456789abcdef", "11111111-2222-3333-4444-555555555555"

    def setUp(self):
        super().setUp()
        self.session(self.SID)

    def session(self, sid):
        path = os.path.join(self.tmp, "salt")
        with open(path, "w") as f:
            f.write(self.SALT)
        os.environ["CORTADOS_OFFICE_SALT_FILE"] = path
        os.environ["CLAUDE_CODE_SESSION_ID"] = sid

    def init(self):
        return m.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, self.cfg)["result"]

    def test_a_resumed_session_is_told_and_gets_one_watch_command_for_its_running_tasks_only(self):
        done = self.start()
        self.call("wait_task", task_id=done, timeout_s=30)
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        a, b = self.start(), self.start()
        self.session("99999999-2222-3333-4444-555555555555")
        other = self.start()
        self.assertNotIn(a, json.dumps(self.init()))
        self.session(self.SID)                                             # the first session resumes
        text = self.init()["instructions"]
        self.assertIn("list_tasks", text)
        self.assertIn("mine", text)
        _, out = self.call("list_tasks", mine=True)
        self.assertEqual({r["task_id"] for r in out["tasks"]}, {a, b})
        for tid in (a, b):
            self.assertIn(tid, out["watch_command"])
        for tid in (done, other):
            self.assertNotIn(tid, out["watch_command"])
        self.assertIn(" --watch ", out["watch_command"])

    def test_more_running_tasks_than_one_listing_are_all_found(self):
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        ids = {self.start() for _ in range(3)}
        with mock.patch.object(ct, "CHILDREN_LIST_BATCH", 2):
            rows = ct.session_tasks(m.origin_tag(self.SALT, self.SID))
        self.assertEqual({r["task_id"] for r in rows}, ids)

    def test_a_remote_task_is_found_and_an_unreachable_host_is_listed_not_dropped(self):
        self._air()
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        r, out = self.call("start_task", task="one", host="air")
        self.assertFalse(r.get("isError"), r)
        tid = out["task_id"]
        self.assertIn("list_tasks", self.init()["instructions"])
        _, lst = self.call("list_tasks", mine=True)
        self.assertEqual([(x["task_id"], x["state"]) for x in lst["tasks"]], [(tid, "running")])
        self.call("cancel_task", task_id=tid)
        with mock.patch.object(ct.exec_hosts, "TRANSPORT", lambda *a: (255, b"", b"no route")):
            _, lst = self.call("list_tasks", mine=True)
        self.assertEqual([x["state"] for x in lst["tasks"]], ["unknown"])
        self.assertIn(tid, lst["watch_command"])

    def test_nothing_running_gives_no_instructions(self):
        self.assertNotIn("instructions", self.init())

    def test_an_untagged_server_says_why_and_lists_no_other_sessions_tasks(self):
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        self.start()
        self.session("")
        self.assertNotIn("instructions", self.init())
        r, _ = self.call("list_tasks", mine=True)
        self.assertTrue(r.get("isError"), r)
        self.assertIn("session id", r["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
