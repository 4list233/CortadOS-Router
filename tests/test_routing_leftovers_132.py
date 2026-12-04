"""#132 leftovers: repeated S1 timeouts skip S1, no invented times, executed model names, and the expiring-soon credit
in the routing table. Fakes only: no scorer, no network, no vendor CLI."""
import json
from pathlib import Path
import shutil
import socket
import time
import unittest
from unittest import mock

from cortados_router import core, execution_routing
from cortados_router.provider import tasks
from tests import test_tasks as tt


class SaturatedScorerTests(unittest.TestCase):
    def test_a_scorer_that_keeps_timing_out_is_not_asked_every_time(self):
        for attr in ("S1_BREAKER",):                          # a fresh breaker, restored after the test
            if hasattr(core, attr):
                p = mock.patch.object(core, attr, type(core.S1_BREAKER)())
                p.start()
                self.addCleanup(p.stop)
        asked = []

        def slow(*a, **k):
            asked.append(1)
            raise socket.timeout("timed out")
        with mock.patch.object(core.urllib.request, "urlopen", slow):
            for _ in range(8):
                self.assertTrue(core.decide_s1("x")["degraded"])
        self.assertLess(len(asked), 8)


class ReportingTests(unittest.TestCase):
    def test_bare_execution_record_is_the_executed_model(self):
        d = tt.home()
        self.addCleanup(shutil.rmtree, d, True)
        tt.insert(d, turn_id="bare", ts=tt.NOW, actual_model="claude-opus-5-5")
        tt.insert(d, turn_id="full", ts=tt.NOW - 1, actual_model="claude-cli#b/claude-opus-5-5")
        tt.insert(d, turn_id="trail", ts=tt.NOW - 2, actual_model="claude-cli/")
        v = {t["task_id"]: t for t in tasks.collect(d, now=tt.NOW)["tasks"]}
        self.assertEqual((v["bare"]["executed_provider"], v["bare"]["executed_model"]), (None, "claude-opus-5-5"))
        self.assertEqual((v["full"]["executed_provider"], v["full"]["executed_model"]), ("claude-cli#b", "claude-opus-5-5"))
        self.assertEqual((v["trail"]["executed_provider"], v["trail"]["executed_model"]), (None, None))

    def test_usage_summary_never_reports_an_unmeasured_turn_as_zero(self):
        d = tt.home()
        self.addCleanup(shutil.rmtree, d, True)
        tt.insert(d, turn_id="zero", ts=tt.NOW, turn_ms=0)
        tt.insert(d, turn_id="open", ts=tt.NOW - 1, turn_ms=None)
        tt.insert(d, turn_id="done", ts=tt.NOW - 2, turn_ms=12)
        with mock.patch.object(core, "STATE", d):
            self.assertEqual([r["turn_ms"] for r in core.usage_summary()["recent"]], [None, None, 12])

    def test_a_scorer_that_returns_nothing_has_a_measured_wait(self):
        # execution_routing invented engine_ms 0 for a scorer that gave no decision, however long it took
        fake = mock.MagicMock()
        fake.decide.side_effect = lambda *a, **k: time.sleep(0.05)
        fake.S1_CURRENT.exists.return_value = False
        fake.table.return_value = {"candidates": {}}
        fake.model_scores.return_value = None
        fake.resolve.return_value = {"hard_rules": [], "chosen": None, "band": "R1"}
        got = execution_routing.select(fake, prompt="x", credential_resolver=lambda *a: True, log=False)
        self.assertTrue(got["decision"]["degraded"])
        self.assertGreaterEqual(got["decision"]["engine_ms"], 50)


class ExpiringSoonTableTests(unittest.TestCase):
    def test_value_and_reason_live_in_the_table(self):
        t = json.loads(Path(core.TABLE_PATH).read_text())
        self.assertEqual(t["selection"]["expiring_soon_points"], 250)
        self.assertIn("250", t["selection"]["_expiring_soon"])
        self.assertNotIn('"expiring_soon_points", 250', Path(core.__file__).read_text())

    def test_a_table_without_a_usable_value_is_rejected_at_load(self):
        t = json.loads(Path(core.TABLE_PATH).read_text())
        for bad in (None, "250", True, -1, float("nan")):
            t["selection"]["expiring_soon_points"] = bad
            with self.assertRaisesRegex(ValueError, "expiring_soon_points"):
                core.validate_table(t)
        del t["selection"]["expiring_soon_points"]
        with self.assertRaisesRegex(ValueError, "expiring_soon_points"):
            core.validate_table(t)


if __name__ == "__main__":
    unittest.main()
