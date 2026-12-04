"""MCP -> real detached runner -> fake Docker -> final status/export, with a fake provider for the task credential."""
import http.server
import json
import os
import secrets
import threading
import time

from cortados_router import child_tasks as ct, container_images, container_capacity as capacity
from tests.test_child_tasks import ChildTaskBase, _load


class ContainerChildIntegrationTests(ChildTaskBase):
    def setUp(self):
        super().setUp()
        self.docker_state = os.path.join(self.tmp, "docker.json")
        self.docker_log = os.path.join(self.tmp, "docker.log")
        os.environ.update(FAKE_DOCKER_STATE=self.docker_state, FAKE_DOCKER_LOG=self.docker_log)
        # A random owner token (the router checkout, mounted read-only, cannot contain it) and a fake provider on
        # loopback that answers only the credential mint/revoke (#195): never an external service or paid provider.
        self.owner = "owner-" + secrets.token_urlsafe(24)
        with open(self.cfg["token_file"], "w") as f:
            f.write(self.owner)
        self.cfg["token"] = self.owner
        self.provider_calls = []
        self.cfg["url"] = self.fake_provider()
        os.environ["FAKE_DOCKER_HANDOFF"] = os.path.join(self.tmp, "handoff.json")
        self.host = {"root": self.ws_root, "router": str(ct.REPO_ROOT), "max_concurrent_tasks": 8,
                     "container": {"enabled": True, "runtime": "docker-desktop", "docker": "/usr/local/bin/docker",
                                   "vm_memory_mib": 8192, "vm_cpus": 7}}
        self.write_hosts({"default": "here", "hosts": {"here": self.host}})
        self.set_docker()

    def fake_provider(self):
        calls, minted = self.provider_calls, "cxt_" + secrets.token_urlsafe(32)
        self.minted = minted

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
                calls.append((self.path, self.headers.get("authorization"), body))
                answer = ({"ok": True, "revoked": True} if self.path.endswith("/revoke")
                          else {"token": minted, "expires_at": time.time() + 600})
                raw = json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}"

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

    def test_owner_token_never_reaches_the_container_and_the_credential_is_revoked(self):
        r, started = self.call("start_task", task="offline fake", isolation="container")
        self.assertFalse(r.get("isError"), r)
        out = self.finish(started["task_id"])
        self.assertEqual(out["state"], "succeeded", out)
        with open(os.environ["FAKE_DOCKER_HANDOFF"]) as f:
            snap = json.load(f)
        blob = json.dumps([snap["argv"], snap["env_file"], snap["rw"]])
        self.assertNotIn(self.owner, blob)
        self.assertIn(self.minted, blob)                          # the task's own credential, in its settings
        for mount in snap["ro"]:
            for top, _dirs, names in os.walk(mount):
                for n in names:
                    p = os.path.join(top, n)
                    if os.path.isfile(p) and not os.path.islink(p) and os.path.getsize(p) <= (4 << 20):
                        with open(p, "rb") as f:
                            self.assertNotIn(self.owner.encode(), f.read(), p)
        paths = [c[0] for c in self.provider_calls]
        self.assertEqual(paths, ["/v1/cortados/task-credentials", "/v1/cortados/task-credentials/revoke"])
        self.assertTrue(all(c[1] == "Bearer " + self.owner for c in self.provider_calls))
        self.assertEqual(self.provider_calls[0][2]["task_id"], started["task_id"])
        result = _load(os.path.join(ct.tasks_dir(), started["task_id"], "result.json"))
        self.assertEqual(result["credential_revoke"], "revoked")
        d = os.path.join(ct.tasks_dir(), started["task_id"])
        for top, _dirs, names in os.walk(d):              # nothing left behind holding either token
            for n in names:
                with open(os.path.join(top, n), "rb") as f:
                    data = f.read()
                self.assertNotIn(self.minted.encode(), data, n)
                self.assertNotIn(self.owner.encode(), data, n)

    def test_the_launch_choices_reach_the_credential(self):
        r, started = self.call("start_task", task="offline fake", isolation="container", local="sensitive",
                               exclude_models=["gpt-6.1-sol"])
        self.assertFalse(r.get("isError"), r)
        self.finish(started["task_id"])
        body = self.provider_calls[0][2]
        self.assertNotIn("model", body)                           # routed by S1: no pin to authorise
        self.assertEqual({k: body["headers"].get(k) for k in ("x-cortados-local", "x-cortados-avoid-model",
                                                              "x-cortados-boundary-hook")},
                         {"x-cortados-local": "sensitive", "x-cortados-avoid-model": "gpt-6.1-sol",
                          "x-cortados-boundary-hook": "1"})
