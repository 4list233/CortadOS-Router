"""Host admission uses fake Claude and isolated host records only."""
import concurrent.futures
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
        ct._new_stub(root, "air", {}, None)  # requester record only, not local work
        self.start()

    def test_launch_failure_does_not_leak_capacity(self):
        self.cap()
        with mock.patch.object(ct, "_prepare", side_effect=OSError("fake launch failure")):
            r, _ = self.call("start_task", task="fail", cwd=self.work)
        self.assertTrue(r.get("isError"), r)
        self.start()
