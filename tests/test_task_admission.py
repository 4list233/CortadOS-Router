"""Host admission uses fake Claude and isolated host records only."""
import concurrent.futures
import json
import os
import threading
from unittest import mock

from tests.test_child_tasks import ChildTaskBase, ct


class HostAdmissionTests(ChildTaskBase):
    def cap(self, value=1):
        self.write_hosts({"default": "here", "hosts": {
            "here": {"root": self.ws_root, "max_concurrent_tasks": value}}})

    def test_cap_refuses_with_air_suggestion_and_releases_on_completion(self):
        self.cap()
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        tid = self.start()
        r, out = self.call("start_task", task="second", cwd=self.work)
        self.assertTrue(r.get("isError"), r)
        msg = r["content"][0]["text"]
        self.assertIn("max_concurrent_tasks=1", msg)
        self.assertIn("Air", msg)
        self.assertIn('host: "air"', msg)
        self.assertIn("refused", msg)
        ct.cancel(tid)
        os.environ["FAKE_CLAUDE_MODE"] = "ok"
        self.start()

    def test_simultaneous_starts_never_exceed_cap(self):
        self.cap()
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        barrier = threading.Barrier(4)
        def launch(_):
            barrier.wait(timeout=10)
            return self.call("start_task", task="parallel", cwd=self.work)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(launch, range(4)))
        self.assertEqual(sum(not r.get("isError", False) for r, _ in results), 1, results)
        self.assertEqual(sum(r.get("isError", False) for r, _ in results), 3, results)

    def test_remote_stubs_do_not_consume_local_capacity(self):
        self.cap()
        root = ct._private_root()
        _, fd = ct._new_stub(root, "air", {}, None)  # requester record only, not local work
        os.close(fd)
        self.start()

    def test_remote_host_counts_under_cross_process_concurrent_starts(self):
        self._air()
        # Only the host's config has the cap: the requester cannot estimate its load.
        path = os.path.join(self.air_home, "exec-hosts.json")
        with open(path) as f:
            cfg = json.load(f)
        cfg["hosts"]["air"]["max_concurrent_tasks"] = 1
        with open(path, "w") as f:
            json.dump(cfg, f)
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        barrier = threading.Barrier(3)
        def launch(_):
            barrier.wait(timeout=10)
            return self.call("start_task", task="remote", cwd=None)
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(launch, range(3)))
            successes = [out for r, out in results if not r.get("isError")]
            self.assertEqual(len(successes), 1, results)
            failures = [r["content"][0]["text"] for r, _ in results if r.get("isError")]
            self.assertEqual(len(failures), 2)
            self.assertTrue(all("max_concurrent_tasks=1" in msg and "start_failed" in msg for msg in failures),
                            failures)
        finally:
            for tid in os.listdir(ct._private_root()):
                if ct.TASK_ID_RE.fullmatch(tid):
                    ct.cancel(tid)

    def test_two_slots_and_null_are_not_a_hardcoded_one(self):
        self.cap(2)
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        self.start()
        self.start()
        r, _ = self.call("start_task", task="third", cwd=self.work)
        self.assertTrue(r.get("isError"), r)
        self.cap(None)
        self.start()

    def test_nested_default_is_configured_air_not_parent_host(self):
        self.write_hosts({"default": "air", "hosts": {
            "air": {"root": self.ws_root}, "here": {"root": self.ws_root}}})
        # A real task record supplies the caller/children guard, but no real nesting or vendor CLI runs.
        tid = self.start()
        caller = {"task_id": tid, "dir": ct.task_path(tid), "depth": 1,
                  "delegate": True, "host": "here"}
        with mock.patch.object(ct, "caller_identity", return_value=caller):
            r, out = self.call("start_task", task="nested", cwd=self.work)
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(out["host"], "air")

    def test_existing_remote_id_replay_is_not_refused_at_capacity(self):
        from cortados_router import task_admission
        self.cap()
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        tid = self.start()
        target = ct._resolve_host(None)
        # The guard must leave replay to the existing idempotency implementation.
        with task_admission.guard(target, ct._private_root(), tid, ct.TASK_ID_RE, ct._state, ct.TaskError):
            self.assertEqual(ct._duplicate_start(ct.task_path(tid), tid, target, 1, False)["task_id"], tid)

    def test_host_switch_off_refuses_and_on_resumes_without_killing_running_tasks(self):
        self.cap()
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        tid = self.start()
        off = ct.host_switch("off", "here")
        self.assertEqual(off["switch"], "off")
        self.assertEqual(ct.status(tid)["state"], "running")
        ct.cancel(tid)
        r, _ = self.call("start_task", task="off", cwd=self.work)
        self.assertTrue(r.get("isError"), r)
        self.assertIn("hosting is off", r["content"][0]["text"])
        self.assertIn("Available hosts", r["content"][0]["text"])
        self.assertEqual(ct.host_switch("status", "here")["switch"], "off")
        ct.host_switch("on", "here")
        self.start()

    def test_remote_host_switch_controls_executor_and_refusal_names_room(self):
        self._air()
        self.assertEqual(ct.host_switch("off", "air")["switch"], "off")
        r, _ = self.call("start_task", task="off remote", cwd=None)
        self.assertTrue(r.get("isError"), r)
        self.assertIn("hosting is off", r["content"][0]["text"])
        # The fixture executor knows only itself; never invent availability for requester-only hosts.
        self.assertIn("none confirmed", r["content"][0]["text"])
        self.assertEqual(ct.host_switch("on", "air")["switch"], "on")
        tid = self.start(cwd=None)
        ct.wait(tid, timeout_s=10)

    def test_refusal_names_a_configured_host_confirmed_on_with_room(self):
        self.write_hosts({"default": "here", "hosts": {
            "here": {"root": self.ws_root, "max_concurrent_tasks": 1},
            "air": {"root": self.ws_root}}})
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        self.start()
        r, _ = self.call("start_task", task="full", cwd=self.work)
        self.assertTrue(r.get("isError"), r)
        self.assertIn("Available hosts (on with room at this snapshot): air.", r["content"][0]["text"])

    def test_mcp_owner_switch_is_listed_and_dispatches(self):
        from tests.test_child_tasks import m
        tools = m.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self.cfg)["result"]["tools"]
        self.assertIn("host_switch", [t["name"] for t in tools])
        r, row = self.call("host_switch", state="off", host="here")
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(row["switch"], "off")

    def test_child_cannot_flip_owner_host_switch(self):
        caller = {"task_id": "t20261202000000-aaaaaaaa", "depth": 1, "delegate": True}
        with mock.patch.object(ct, "caller_identity", return_value=caller):
            with self.assertRaisesRegex(ct.TaskError, "owner"):
                ct.host_switch("off", "here")

    def test_hosting_disabled_config_is_default_until_owner_overrides(self):
        self.write_hosts({"default": "here", "hosts": {
            "here": {"root": self.ws_root, "hosting_enabled": False}}})
        self.assertEqual(ct.host_switch("status", "here")["switch"], "off")
        ct.host_switch("on", "here")
        self.assertEqual(ct.host_switch("status", "here")["switch"], "on")
        self.start()

    def test_launch_failure_does_not_leak_capacity(self):
        self.cap()
        with mock.patch.object(ct, "_prepare", side_effect=OSError("fake launch failure")):
            r, _ = self.call("start_task", task="fail", cwd=self.work)
        self.assertTrue(r.get("isError"), r)
        self.start()
