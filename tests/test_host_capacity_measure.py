"""Pure parser/proposal fixtures: no host commands."""
import importlib.util
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location("capacity", Path(__file__).resolve().parents[1] / "scripts/host_capacity_measure.py")
capacity = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(capacity)


class HostCapacityTests(unittest.TestCase):
    def test_parsers(self):
        self.assertEqual(capacity.parse_hardware("17179869184\n8\n"), (16 * capacity.GIB, 8))
        self.assertEqual(capacity.parse_swap("vm.swapusage: total = 2048.00M  used = 1280.00M  free = 768.00M"), 1280 * 1024**2)
        self.assertEqual(capacity.parse_cwd("p12\nn/private/tmp/cortados-bridge-abc\n"), "/private/tmp/cortados-bridge-abc")
        rows = capacity.parse_ps(" PID RSS COMM\n 12 1024 claude\n13 2048 python3\n")
        self.assertEqual(rows, [(12, 1048576, "claude"), (13, 2097152, "python3")])

    def test_roles_and_proposal(self):
        rows = [(1, capacity.GIB, "claude"), (2, capacity.GIB, "codex"),
                (3, 123, "claude"), (4, 6 * capacity.GIB, "python3"), (5, 42, "other")]
        cwd = {1: "/private/tmp/cortados-bridge-x", 2: "/tmp/cortados-codex-x",
               3: "/tasks/active/x"}
        roles = capacity.classify(rows, cwd, "/tasks")
        self.assertEqual(roles["bridges"]["rss_bytes"], capacity.GIB)
        self.assertEqual(roles["children"]["count"], 1)
        self.assertEqual(roles["python"]["rss_bytes"], 6 * capacity.GIB)
        p = capacity.propose(16 * capacity.GIB, 8, roles)
        self.assertEqual(p["reserve_bytes"], 4 * capacity.GIB)
        self.assertEqual(p["vm_bytes"], 12 * capacity.GIB)
        self.assertEqual(p["vm_cpus"], 7)
        self.assertEqual(p["max_containers"]["stack_claude"], 8)
        self.assertEqual(capacity.propose(capacity.GIB, 1, roles)["vm_bytes"], 0)

    def test_invalid_readings_fail(self):
        for text in ("", "not a reading"):
            with self.assertRaises(ValueError):
                capacity.parse_hardware(text)
            with self.assertRaises(ValueError):
                capacity.parse_swap(text)
