"""Concurrent skipped calls cannot release S1's single recovery probe."""
import unittest
from cortados_router import core, s1_breaker
from tests.test_s1_breaker import BreakerBase
from tests.test_s1_retry import GOOD


class ProbeSlotTests(BreakerBase):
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
