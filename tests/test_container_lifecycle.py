"""Stage 2b lifecycle contract: fake Docker only, private capacity state."""
import json
import os
import tempfile
import unittest
from unittest import mock

from cortados_router import child_tasks as ct, exec_hosts, isolation, container_capacity as capacity

TID = "t20261202000000-12345678"


class ContainerLifecycleTests(unittest.TestCase):
    def test_start_accepts_isolation_and_refuses_disabled_before_spawn(self):
        target = exec_hosts.Host("air", {"root": "/tmp/container-work", "hostnames": ["fake"]})
        with mock.patch.object(ct, "caller_identity", return_value=None), \
                mock.patch.object(ct, "_resolve_host", return_value=target), \
                mock.patch.object(target, "is_local", return_value=True), \
                mock.patch.object(ct.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(ct.TaskError, "container_disabled"):
                ct.start("offline test", isolation="container")
            spawn.assert_not_called()

    def test_unknown_isolation_refuses(self):
        with mock.patch.object(ct, "caller_identity", return_value=None):
            with self.assertRaisesRegex(ct.TaskError, "isolation"):
                ct.start("offline test", isolation="typo")

    def test_mcp_exposes_isolation(self):
        from cortados_router import subagent_mcp
        tool = next(t for t in subagent_mcp.CHILD_TOOLS if t["name"] == "start_task")
        self.assertEqual(tool["inputSchema"]["properties"]["isolation"]["enum"], ["host", "container"])

    def test_recovery_terminates_by_name_before_release(self):
        from cortados_router import container_runner
        with tempfile.TemporaryDirectory() as root:
            d = os.path.join(root, TID)
            os.mkdir(d)
            block = mock.Mock()
            host = mock.Mock(container=block)
            capacity.try_admit(root, TID, capacity.Request(128, 1), capacity.Budget(1024, 2))
            with mock.patch.object(container_runner, "host_for", return_value=host), \
                    mock.patch.object(isolation, "terminate", return_value="killed") as terminate, \
                    mock.patch.object(isolation, "exists", return_value=False):
                self.assertTrue(container_runner.cleanup(d, {"host": "air", "isolation": "container"}, 0)["released"])
                terminate.assert_called_once_with(isolation.container_name(TID), 0, block)
            self.assertEqual(capacity.snapshot(root)["used"]["containers"], 0)

    def test_recovery_before_admission_does_not_hold_host_slot_forever(self):
        from cortados_router import container_runner
        with tempfile.TemporaryDirectory() as root:
            d = os.path.join(root, TID)
            os.mkdir(d)
            with mock.patch.object(container_runner, "host_for", return_value=mock.Mock(container=mock.Mock())), \
                    mock.patch.object(isolation, "terminate", return_value="gone"), \
                    mock.patch.object(isolation, "exists", return_value=False):
                self.assertTrue(container_runner.cleanup(d, {"host": "air"}, 0)["released"])

    def test_a_live_container_keeps_its_file_reservation_without_a_child_record(self):
        # A container task has no child.json (no host process group): its reservation (#102) must still read as live.
        with tempfile.TemporaryDirectory() as root:
            d = os.path.join(root, TID)
            os.mkdir(d)
            with open(os.path.join(d, "meta.json"), "w") as f:
                json.dump({"isolation": "container", "host": "air"}, f)
            for alive in (True, None, False):
                with mock.patch.object(ct.container_runner, "alive", return_value=alive):
                    self.assertIs(ct._reservation_group_alive(d), alive)

    def test_unknown_docker_keeps_reservation(self):
        from cortados_router import container_runner
        with tempfile.TemporaryDirectory() as root:
            d = os.path.join(root, TID)
            os.mkdir(d)
            capacity.try_admit(root, TID, capacity.Request(128, 1), capacity.Budget(1024, 2))
            with mock.patch.object(container_runner, "host_for", return_value=mock.Mock(container=mock.Mock())), \
                    mock.patch.object(isolation, "terminate", return_value="error"), \
                    mock.patch.object(isolation, "exists", return_value=None):
                self.assertFalse(container_runner.cleanup(d, {"host": "air"}, 0)["released"])
            self.assertEqual(capacity.snapshot(root)["used"]["containers"], 1)
