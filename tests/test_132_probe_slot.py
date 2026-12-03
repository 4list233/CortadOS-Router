"""Concurrent skipped calls cannot release S1's single recovery probe."""
import unittest
import os
import socket
import subprocess
import sys
import threading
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
            self.clock.t += 14.9                                 # within its lease
            self.skipped()
            return GOOD

        self.assertFalse(self.ask(probe)["degraded"])
        self.assertEqual(self.breaker.state(), "closed")

    # --- the slot is a lease: no probe that fails to report can strand the breaker in half-open ---

    def due(self):
        """Tripped, and its cooldown over: the next call is the probe."""
        self.breaker.reset()
        self.trip()
        self.clock.t += 15

    def test_a_dying_or_cancelled_probe_releases_the_slot_and_cools_down_from_its_end(self):
        class Cancelled(BaseException):
            """As asyncio.CancelledError: not an Exception."""
        for name, ending, raised in (("dying", ["not an object"], AttributeError), ("exit", SystemExit(), SystemExit),
                                     ("cancelled", Cancelled(), Cancelled), ("interrupt", KeyboardInterrupt(), KeyboardInterrupt)):
            with self.subTest(name):
                self.due()

                def probe():
                    self.clock.t += 10
                    return ending
                with self.assertRaises(raised):
                    self.ask(probe)
                self.assertEqual(self.breaker.state(), "open")
                self.clock.t += 14.9
                self.skipped()
                self.clock.t += 0.1
                self.assertFalse(self.ask(GOOD)["degraded"])
                self.assertEqual(self.breaker.state(), "closed")

    def hang(self):
        """A probe in flight in its own thread, and a function that ends it with the given effect."""
        started, go, box = threading.Event(), threading.Event(), []

        def effect():
            started.set()
            go.wait(30)
            return box[0] if box else GOOD

        def run():
            try:
                core.decide_s1("hung")
            except BaseException:                                # a cancelled one
                pass
        self.effects = [effect]
        t = threading.Thread(target=run, daemon=True)

        def end(how=GOOD):
            box.append(how)
            go.set()
            t.join(30)
            self.assertFalse(t.is_alive())
        self.addCleanup(go.set)
        t.start()
        self.assertTrue(started.wait(30))
        return end

    def test_a_hung_probe_is_replaced_by_one_probe_after_the_deadline(self):
        self.due()
        end = self.hang()
        self.clock.t += 14.9
        self.skipped()
        self.clock.t += 0.1

        def second():
            self.skipped()                                       # one probe at a time holds for the new lease
            return GOOD
        self.assertFalse(self.ask(second)["degraded"])
        self.assertEqual(self.breaker.state(), "closed")
        end()

    def test_a_replaced_probe_ending_late_does_not_touch_the_new_probe(self):
        for late in (GOOD, socket.timeout("late"), ConnectionRefusedError(61, "refused"), KeyboardInterrupt()):
            with self.subTest(late=repr(late)[:40]):
                self.due()
                end = self.hang()
                self.clock.t += 15

                def second():
                    end(late)
                    self.assertEqual(self.breaker.state(), "half-open")
                    self.skipped()
                    return GOOD
                self.assertFalse(self.ask(second)["degraded"])
                self.assertEqual(self.breaker.state(), "closed")

    def test_a_replaced_probe_ending_late_does_not_change_the_new_probes_verdict(self):
        for late in (GOOD, socket.timeout("late"), KeyboardInterrupt()):
            for verdict, state in ((GOOD, "closed"), (socket.timeout("t"), "open")):
                with self.subTest(late=repr(late)[:40], state=state):
                    self.due()
                    end = self.hang()
                    self.clock.t += 15
                    self.ask(verdict)
                    self.clock.t += 10
                    end(late)
                    self.assertEqual(self.breaker.state(), state)
                    if state == "open":                          # nor restart its cooldown
                        self.clock.t += 5
                        self.assertFalse(self.ask(GOOD)["degraded"])

    def test_an_ordinary_call_failing_late_does_not_release_the_probe(self):
        self.breaker.reset()
        end = self.hang()                                        # admitted while closed: holds no lease
        self.trip()
        self.clock.t += 15

        def probe():
            end(ConnectionRefusedError(61, "refused"))
            self.assertEqual(self.breaker.state(), "half-open")
            self.skipped()
            return GOOD
        self.assertFalse(self.ask(probe)["degraded"])


if __name__ == "__main__":
    unittest.main()
