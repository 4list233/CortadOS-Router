"""Concurrent skipped calls cannot release S1's single recovery probe."""
import unittest
import os
import subprocess
import sys
from cortados_router import core, s1_breaker
from tests.test_s1_breaker import BreakerBase
from tests.test_s1_retry import GOOD


class ConfigurationTests(unittest.TestCase):
    def test_existing_warning_override_is_preserved(self):
        result = subprocess.run(
            [sys.executable, "-B", "-c",
             "from cortados_router.s1_breaker import WARN_PCT; print(WARN_PCT)"],
            env={**os.environ, "CORTADOS_S1_DEGRADED_WARN_PCT": "42"},
            capture_output=True, text=True, check=True)
        self.assertEqual(float(result.stdout), 42)


class ProbeSlotTests(BreakerBase):
    def test_failed_probe_cooldown_starts_after_its_wait(self):
        import socket
        self.trip()
        self.clock.t += 15

        def slow_failure():
            self.clock.t += 15
            return socket.timeout("timed out")

        self.assertTrue(self.ask(slow_failure)["degraded"])
        self.skipped()


    def test_skipped_call_does_not_release_an_inflight_probe(self):
        self.trip()
        self.clock.t += 15

        def probe():
            self.skipped()
            self.clock.t += 16
            self.skipped()
            return GOOD

        self.assertFalse(self.ask(probe)["degraded"])
        self.assertEqual(self.breaker.state(), "closed")


if __name__ == "__main__":
    unittest.main()
