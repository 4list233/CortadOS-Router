"""MCP -> real detached runner -> fake Docker -> final status/export."""
import json
import os
import time

from cortados_router import child_tasks as ct, container_images, container_capacity as capacity
from tests.test_child_tasks import ChildTaskBase, _load


class ContainerChildIntegrationTests(ChildTaskBase):
    def setUp(self):
        super().setUp()
        self.docker_state = os.path.join(self.tmp, "docker.json")
        self.docker_log = os.path.join(self.tmp, "docker.log")
        os.environ.update(FAKE_DOCKER_STATE=self.docker_state, FAKE_DOCKER_LOG=self.docker_log)
        self.cfg["url"] = "http://127.0.0.1:9"  # never an external service or paid provider
        self.host = {"root": self.ws_root, "router": str(ct.REPO_ROOT), "max_concurrent_tasks": 8,
                     "container": {"enabled": True, "runtime": "docker-desktop", "docker": "/usr/local/bin/docker",
                                   "vm_memory_mib": 8192, "vm_cpus": 7}}
        self.write_hosts({"default": "here", "hosts": {"here": self.host}})
        self.set_docker()

    def set_docker(self, **extra):
        with open(self.docker_state, "w") as f:
            json.dump({"images": {"cortados-task": {"labels": {
                "cortados.pins": container_images.expected_label("cortados-task")}}},
                "run_result": "offline fake container finished", **extra}, f)

    def finish(self, tid):
        until = time.monotonic() + 15
        while time.monotonic() < until:
            out = ct.status(tid)
            if out["state"] != "running":
                return out
            time.sleep(0.05)
        self.fail("container runner did not finish")

    def test_mcp_launch_final_status_capacity_and_export(self):
        r, started = self.call("start_task", task="offline fake", isolation="container")
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(started["launch"], "container")
        tid = started["task_id"]
        out = self.finish(tid)
        self.assertEqual(out["state"], "succeeded", out)
        self.assertEqual(out["isolation"], "container")
        self.assertEqual(out["container"]["request"]["key"], "claude")
        self.assertEqual(capacity.snapshot(ct.tasks_dir())["used"]["containers"], 0)
        result = _load(os.path.join(ct.tasks_dir(), tid, "result.json"))
        self.assertTrue(result["export"]["ok"], result)
        self.assertEqual(result["workspace"]["state"], "archived")
        with open(os.path.join(os.environ["CORTADOS_HOME"], "exports", "task-runs.jsonl")) as f:
            export = json.loads(f.readlines()[-1])
        self.assertEqual(export["launch"], "container")
        self.assertEqual(export["container"]["request"]["key"], "claude")
        import io
        evidence = io.StringIO()
        self.assertEqual(ct.watch([tid], timeout_s=2, interval_s=0.05, out=evidence), 0)
        self.assertEqual(json.loads(evidence.getvalue())["state"], "succeeded")

    def test_mcp_midrun_cancel_ends_container_and_releases_host_slot(self):
        self.set_docker(run_wait_s=20)
        r, started = self.call("start_task", task="offline cancelled fake", isolation="container")
        self.assertFalse(r.get("isError"), r)
        tid = started["task_id"]
        until = time.monotonic() + 10
        while time.monotonic() < until:
            if os.path.exists(self.docker_log):
                with open(self.docker_log) as f:
                    if any(json.loads(line)[0] == "run" for line in f):
                        break
            time.sleep(0.05)
        cancelled = ct.cancel(tid)
        self.assertIn(cancelled["state"], ("running", "cancelling", "cancelled"))
        out = self.finish(tid)
        self.assertEqual(out["state"], "cancelled", out)
        self.assertEqual(capacity.snapshot(ct.tasks_dir())["used"]["containers"], 0)
        import io
        self.assertEqual(ct.watch([tid], timeout_s=2, interval_s=0.05, out=io.StringIO()), 1)

    def test_mcp_timeout_has_own_deadline_and_frees_reservation(self):
        self.set_docker(run_wait_s=20)
        os.environ[ct.MAX_S_ENV] = "1"
        r, started = self.call("start_task", task="offline timeout", isolation="container")
        self.assertFalse(r.get("isError"), r)
        out = self.finish(started["task_id"])
        self.assertEqual(out["state"], "failed", out)
        result = _load(os.path.join(ct.tasks_dir(), started["task_id"], "result.json"))
        self.assertTrue(result["timed_out"], result)
        self.assertEqual(capacity.snapshot(ct.tasks_dir())["used"]["containers"], 0)

    def test_a_plain_start_never_uses_a_container_unless_the_host_enables_it(self):
        block = self.host["container"]
        unset = {k: v for k, v in block.items() if k != "enabled"}
        for name, change in (("no block", {}), ("enabled not set", {"container": unset}),
                             ("disabled", {"container": {**block, "enabled": False}}),
                             ("invalid", {"container": {**block, "enabled": "yes"}})):
            with self.subTest(name):
                host = {**{k: v for k, v in self.host.items() if k != "container"}, **change,
                        "isolation_default": "container"}       # even a host that asks for containers by default
                self.write_hosts({"default": "here", "hosts": {"here": host}})
                r, started = self.call("start_task", task="offline fake")
                self.assertFalse(r.get("isError"), r)
                self.assertEqual((started["isolation"], started["launch"]), ("host", "spawn"))
                self.finish(started["task_id"])
                self.assertFalse(os.path.exists(self.docker_log))

    def test_explicit_container_never_falls_back_when_disabled(self):
        self.host["container"]["enabled"] = False
        self.write_hosts({"default": "here", "hosts": {"here": self.host}})
        r, started = self.call("start_task", task="offline fake", isolation="container")
        self.assertTrue(r.get("isError"), r)
        self.assertIn("container_disabled", r["content"][0]["text"])
        self.assertFalse(os.path.exists(self.docker_log))
