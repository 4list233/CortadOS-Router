"""Real runner adapter plus fake Docker; no daemon, network or vendor invocation."""
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from cortados_router import container_capacity as capacity, container_images, container_runner as cr, exec_hosts
from tests.test_isolation import FakeDockerBase, block, TID


class RunnerTests(FakeDockerBase):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "tasks")
        self.wsroot = os.path.join(self.tmp, "work")
        self.d = os.path.join(self.root, TID)
        self.cwd = os.path.join(self.wsroot, "active", TID)
        os.makedirs(self.d)
        os.makedirs(self.cwd)
        self.host = exec_hosts.Host("air", {"root": self.wsroot,
            "router": os.path.dirname(os.path.dirname(__file__)),
            "container": {"enabled": True, "runtime": "docker-desktop", "docker": "/usr/local/bin/docker",
                          "vm_memory_mib": 8192, "vm_cpus": 7}})
        self.settings = os.path.join(self.d, "session-test.json")
        with open(self.settings, "w") as f:
            json.dump({"env": {"ANTHROPIC_AUTH_TOKEN": "test-provider-only", "ANTHROPIC_CUSTOM_HEADERS": "a: b\nc: d",
                              "GH_TOKEN": "must-not-enter"}}, f)
        with open(os.path.join(self.d, "meta.json"), "w") as f:
            json.dump({"host": "air", "isolation": "container"}, f)
        self.spec = {"argv": ["/host/bin/claude", "--settings", self.settings], "cwd": self.cwd,
                     "workspace": {"kind": "folder"}, "max_s": 1, "grace_s": 0.01}
        self.patch = mock.patch.object(cr, "host_for", return_value=self.host)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.set_state(images={cr.IMAGE: {"labels": {"cortados.pins": container_images.expected_label(cr.IMAGE)}}})

    def run_fake(self, **flag):
        result = {"exit_code": None, "cancelled": False}
        with tempfile.TemporaryFile() as prompt, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            cr.run(self.d, self.spec, {"pre": False, "term": False, **flag}, {"proc": None}, prompt, out, err, result)
        return result

    def test_success_launch_caps_env_and_release(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "host-secret"}):
            result = self.run_fake()
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(result["container_cleanup"]["released"])
        self.assertEqual(capacity.snapshot(self.root)["used"]["containers"], 0)
        run = next(a for a in self.calls() if a[0] == "run")
        self.assertEqual(run[run.index("--memory") + 1], run[run.index("--memory-swap") + 1])
        self.assertEqual(run[run.index("--network") + 1], "cortados-tasks")
        self.assertIn("--container-init", run)
        self.assertNotIn("/host/bin/claude", run)
        self.assertEqual(self.calls()[-2][0], "container")  # terminate confirms missing after stop
        with open(self.settings) as f:
            settings = json.load(f)
        self.assertNotIn("GH_TOKEN", settings["env"])
        self.assertEqual(settings["env"]["ANTHROPIC_CUSTOM_HEADERS"], "a: b\nc: d")
        self.assertFalse(os.path.exists(os.path.join(self.d, "session-container-env")))

    def test_timeout_stops_by_name_releases(self):
        self.set_state(images={cr.IMAGE: {"labels": {"cortados.pins": container_images.expected_label(cr.IMAGE)}}},
                       run_wait_s=2, stubborn=["cortados-" + TID])
        self.spec["max_s"] = 0.05
        result = self.run_fake()
        self.assertTrue(result["timed_out"])
        calls = [a[0] for a in self.calls()]
        self.assertLess(calls.index("stop"), calls.index("kill"))
        self.assertTrue(result["container_cleanup"]["released"])

    def test_cancel_before_admission_never_runs(self):
        result = self.run_fake(pre=True)
        self.assertTrue(result["cancelled"])
        self.assertFalse(any(a[0] == "run" for a in self.calls()))
        self.assertEqual(capacity.snapshot(self.root)["used"]["containers"], 0)

    def test_runtime_down_never_runs(self):
        self.set_state(down=True)
        with self.assertRaisesRegex(Exception, "container_runtime_unavailable"):
            self.run_fake()
        self.assertFalse(any(a[0] == "run" for a in self.calls()))

    def test_popen_failure_releases_only_after_name_is_confirmed_absent(self):
        import subprocess
        real = subprocess.Popen
        def launch(argv, **kw):
            if len(argv) > 1 and argv[1] == "run":
                raise OSError("fake exec failed")
            return real(argv, **kw)
        with mock.patch.object(cr.subprocess, "Popen", side_effect=launch):
            with self.assertRaises(OSError):
                self.run_fake()
        self.assertEqual(capacity.snapshot(self.root)["used"]["containers"], 0)

    def test_recovery_uses_real_fake_docker_and_retains_capacity_when_unknown(self):
        from cortados_router import child_tasks as ct
        name = "cortados-" + TID
        capacity.try_admit(self.root, TID, capacity.Request(128, 1), capacity.Budget(1024, 2))
        self.set_state(down=True, containers={name: {"State": {"Running": True}}})
        with mock.patch.object(ct, "_settle_workspace") as settle:
            self.assertIsNone(ct._recover(self.d, {"host": "air", "isolation": "container", "started_at": 0}))
            settle.assert_not_called()
        self.assertEqual(capacity.snapshot(self.root)["used"]["containers"], 1)
        self.assertTrue(os.path.exists(self.settings))
        self.set_state(containers={name: {"State": {"Running": True}}}, stubborn=[name])
        with mock.patch.object(ct, "_settle_workspace", return_value=None):
            result = ct._recover(self.d, {"host": "air", "isolation": "container", "started_at": 0})
        self.assertEqual(result["container_cleanup"]["termination"], "killed")
        self.assertEqual(capacity.snapshot(self.root)["used"]["containers"], 0)
        self.assertFalse(os.path.exists(self.settings))

    def test_disabled_host_with_no_reservations_never_opens_docker_in_daily_cleanup(self):
        self.host.container.enabled = False
        hosts = mock.Mock()
        hosts.local_entry.return_value = self.host
        with mock.patch.object(exec_hosts, "load", return_value=hosts), \
                mock.patch.object(cr.isolation, "_docker", side_effect=AssertionError("disabled host opened Docker")):
            self.assertEqual(cr.daily(self.root, 1), {"removed": [], "reclaimed": [], "pending": []})

    def test_daily_does_not_prune_a_live_runner_reservation(self):
        capacity.try_admit(self.root, TID, capacity.Request(128, 1), capacity.Budget(1024, 2))
        hosts = mock.Mock()
        hosts.local_entry.return_value = self.host
        with mock.patch.object(exec_hosts, "load", return_value=hosts), \
                mock.patch.object(cr.isolation, "prune", return_value=[]) as prune:
            cr.daily(self.root, 1)
        self.assertIn("cortados-" + TID, prune.call_args.kwargs["exclude"])

    def test_init_is_ancestry_marker_even_pid_one(self):
        from cortados_router import child_tasks as ct
        table = {23: (1, "mcp"), 1: (0, "python3 child_tasks.py --container-init " + self.d + " -- claude -p")}
        with mock.patch.object(ct, "ANCESTRY_SCOPE", "all"):
            self.assertEqual(ct._ancestor_run_dir(23, table), self.d)

    def test_recovery_unknown_cannot_publish_terminal_or_settle(self):
        from cortados_router import child_tasks as ct
        with mock.patch.object(cr, "cleanup", return_value={"termination": "error", "released": False}), \
                mock.patch.object(ct, "_settle_workspace") as settle:
            self.assertIsNone(ct._recover(self.d, {"host": "air", "isolation": "container", "started_at": 0}))
        settle.assert_not_called()


class HostAdmissionTests(unittest.TestCase):
    def test_one_guard_counts_host_and_container_tasks(self):
        from cortados_router import child_tasks as ct, task_admission
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, TID))
            host = exec_hosts.Host("air", {"max_concurrent_tasks": 1})
            state = mock.Mock(return_value=("running", {"isolation": "container"}, None))
            with self.assertRaisesRegex(ct.TaskError, "max_concurrent_tasks=1"):
                with task_admission.guard(host, root, None, ct.TASK_ID_RE, state, ct.TaskError):
                    self.fail("admitted over the same session cap")

    def test_cap_config_and_switch_fail_closed(self):
        for cap in (0, True, -1, "8"):
            with self.assertRaises(exec_hosts.HostError):
                exec_hosts.Host("air", {"max_concurrent_tasks": cap})
