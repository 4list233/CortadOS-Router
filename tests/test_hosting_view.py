"""Hosting metadata reaches Live via a validated, freshness-bound host heartbeat."""
import unittest
from unittest import mock
from cortados_router import child_tasks, exec_hosts, live_heartbeat, task_admission
from cortados_router.provider import live


class HostingViewTests(unittest.TestCase):
    ROW = {"switch": "on", "max_concurrent_tasks": 1, "running": 0, "available": True}

    def test_heartbeat_builder_validator_and_live_host_projection(self):
        host = exec_hosts.Host("studio", {"max_concurrent_tasks": 1})
        hosts = exec_hosts.Hosts("studio", {"studio": host})
        cfg = {"host": "studio", "ttl_s": 900, "jobs": [], "tasks": False}
        with mock.patch.object(exec_hosts, "load", return_value=hosts), mock.patch.object(
                child_tasks, "host_switch", return_value={"host": "studio", **self.ROW}) as status:
            body = live_heartbeat.build(cfg, now=1000)
        status.assert_called_once_with("status", "studio")
        self.assertEqual(body["hosting"], self.ROW)
        hb, bad = live.validate_heartbeat(body, 1000)
        self.assertIsNone(bad)
        hb["received_at"] = 1000
        def view(now):
            return live.hosts_section(None, {"studio": hb}, names=["studio"],
                                      exec_hosts={"studio": []}, exec_default="studio",
                                      self_host=None, now=now)["items"][0]
        self.assertEqual(view(1001)["hosting"], self.ROW)
        self.assertIsNone(view(2000)["hosting"])

    def test_metadata_rejects_bad_switch_counts_and_claimed_availability(self):
        for extra in ({"switch": "yes"}, {"running": True}, {"running": -1},
                      {"max_concurrent_tasks": 0}, {"available": False}):
            row = {**self.ROW, **extra}
            self.assertIsNone(task_admission.clean(row))
            _, bad = live.validate_heartbeat({"host": "studio", "hosting": row}, 1000)
            self.assertEqual(bad, "hosting")
        _, bad = live.validate_heartbeat({"host": "studio", "hosting": {**self.ROW, "secret": "drop"}}, 1000)
        self.assertEqual(bad, "hosting")
