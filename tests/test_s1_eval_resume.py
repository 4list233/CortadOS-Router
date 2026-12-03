"""A trained S1 candidate's evaluation finishes over several nights (#74, 2026-12-03): the band pass is remembered per distinct
answer set, scored rows survive a kill, the live scorer is not asked to grade itself, and a quota cooldown does not cover the
night window while a candidate waits. Fakes only: no MLX, no model, no real ~/.cortados."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

S1 = Path(__file__).resolve().parents[1] / "s1"
sys.path.insert(0, str(S1))

import common  # noqa: E402
import evaluate as ev  # noqa: E402
import overnight as night  # noqa: E402
from common import QUESTIONS  # noqa: E402
from student import N_OPTIONS, decode, readout  # noqa: E402


class FakeScorer:
    """Scores like student.Scorer (readout over raw logits at self.T), with logits derived from the request."""
    def __init__(self, *_, **__):
        self.T, self.calls, self.last_logits = {}, 0, {}

    def score(self, request, unit_kind="interactive"):
        self.calls += 1
        self.last_logits = {q: [((len(request) * 7 + i * 13 + n) % 11) / 3 for n in range(N_OPTIONS[q])]
                            for i, q in enumerate(QUESTIONS)}
        out = {q: readout(q, z, self.T) for q, z in self.last_logits.items()}
        return {"answers": {q: decode(q, d) for q, (d, _) in out.items()},
                "probs": {q: [round(x, 4) for x in p] for q, (_, p) in out.items()},
                "confidence": {q: max(round(x, 4) for x in p) for q, (_, p) in out.items()}, "ms": 5}


class ResumableEvaluation(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        (self.tmp / "ad").mkdir()
        (self.tmp / "ad/adapters.safetensors").write_bytes(b"weights-1")

    def open(self, scorer):
        with redirect_stdout(io.StringIO()):
            return ev.resumable(scorer, "base", str(self.tmp / "ad"), self.tmp / "cache")

    def test_a_restarted_evaluation_rescored_nothing_and_reads_the_same_values(self):
        first = self.open(FakeScorer())
        reqs = ["a", "some request", "another one with a separator"]
        for r in reqs:
            first.score(r)
        inner = FakeScorer()
        again = self.open(inner)
        again.T = {q: 1.7 for q in QUESTIONS}          # refitted temperatures must not cost a model pass
        direct = FakeScorer(); direct.T = dict(again.T)
        for r in reqs:
            self.assertEqual(again.score(r)["probs"], direct.score(r)["probs"])
            self.assertEqual(again.score(r)["answers"], direct.score(r)["answers"])
        self.assertEqual(inner.calls, 0)
        again.score("a new holdout row")
        self.assertEqual(inner.calls, 1, "only rows added since are scored")

    def test_another_adapter_or_unit_kind_is_scored_again(self):
        self.open(FakeScorer()).score("x")
        s = FakeScorer(); self.open(s).score("x", "background")
        self.assertEqual(s.calls, 1)
        (self.tmp / "ad/adapters.safetensors").write_bytes(b"weights-2")
        s = FakeScorer(); self.open(s).score("x")
        self.assertEqual(s.calls, 1)

    def test_no_request_text_is_stored(self):
        self.open(FakeScorer()).score("private words here")
        stored = "".join(p.read_text() for p in (self.tmp / "cache").rglob("*") if p.is_file())
        self.assertIn("logits", stored)
        self.assertNotIn("private", stored)

    def test_without_weights_the_scorer_is_used_as_is(self):
        s = FakeScorer()
        self.assertIs(ev.resumable(s, "base", str(self.tmp / "none"), self.tmp / "cache"), s)

    def evaluate(self, pointer):
        ok = {"n": 0, "band_accuracy": 1.0, "under_routed": 0.0, "over_routed": 0.0, "outward_recall": 1.0}
        graded = []

        def grade(predict, rows, rows_out=None):
            graded.append(predict)
            return dict(ok)
        p = self.tmp / "current.json"
        if pointer:
            p.write_text(json.dumps({"base": "b", "adapter": str(self.tmp / "ad"), "temperatures": {}}))
        with mock.patch.object(ev, "Scorer", FakeScorer), mock.patch.object(ev, "fit_temperatures", return_value={}), \
             mock.patch.object(ev, "grade", grade), mock.patch.object(ev, "outcome_holdout", return_value=[]), \
             mock.patch.object(ev, "read_jsonl", return_value=[]), mock.patch.object(ev, "read_labels", return_value=[]), \
             mock.patch.object(ev, "DATA", self.tmp), \
             mock.patch.dict(os.environ, {"CORTADOS_S1_SERVE_POINTER": str(p)}), \
             mock.patch.object(sys, "argv", ["evaluate.py", "--base", "b", "--adapter", str(self.tmp / "cand"), "--out",
                                             str(self.tmp / "out"), "--baseline"]), redirect_stdout(io.StringIO()):
            self.assertEqual(ev.main(), 0)
        return [g.__name__ for g in graded], json.loads((self.tmp / "out/report.json").read_text())

    def test_the_live_scorer_is_graded_only_without_a_promoted_model(self):
        names, report = self.evaluate(pointer=True)
        self.assertNotIn("incumbent", names)
        self.assertNotIn("incumbent", report)
        self.assertEqual(report["evaluation_status"], "ok")
        self.assertIsNotNone(report["bar"])

    def test_the_first_model_is_still_compared_with_the_live_scorer(self):
        names, report = self.evaluate(pointer=False)
        self.assertIn("incumbent", names)
        self.assertEqual(report["bar"], report["incumbent"])


class BandMemory(unittest.TestCase):
    def answers(self, **kw):
        return {**{q: 0 for q in QUESTIONS}, "outward": False, "work_kind": "other", **kw}

    def test_one_resolve_per_distinct_answer_set_and_the_same_band(self):
        a, b = self.answers(), self.answers(**{common.core.FEATURES[0]: 2, "outward": True})
        want = [common.core.resolve({"answers": x, "degraded": False, "engine": "t", "engine_ms": 0})["band"] for x in (a, b)]
        with mock.patch.object(common, "_band_memo", {}), \
             mock.patch.object(common.core, "resolve", wraps=common.core.resolve) as resolve:
            self.assertEqual([common.band_of(x) for x in (a, b, dict(a), dict(b))], want * 2)
        self.assertEqual(resolve.call_count, 2)

    def test_a_reloaded_table_forgets_the_bands(self):
        with mock.patch.object(common.core, "resolve", return_value={"band": "R1"}) as resolve:
            for t in ({"v": 1}, {"v": 2}):
                with mock.patch.object(common.core, "table", return_value=t):
                    common.band_of(self.answers()); common.band_of(self.answers())
        self.assertEqual(resolve.call_count, 2)


class PendingCandidateCooldown(unittest.TestCase):
    W = dict(window_raw="01:00-07:00", switch_raw="1")

    def test_a_cycle_begun_before_the_window_does_not_cool_down_through_it(self):
        self.assertEqual(night.pending_delay(18000, False, datetime(2026, 12, 3, 2, 15), **self.W)[0], 0.0)   # the real case

    def test_a_cycle_that_had_the_window_keeps_its_cooldown(self):
        self.assertEqual(night.pending_delay(18000, True, datetime(2026, 12, 3, 2, 15), **self.W), (18000, None))

    def test_an_evening_cooldown_ends_at_the_window_start(self):
        d, note = night.pending_delay(18000, False, datetime(2026, 12, 2, 22, 0), **self.W)
        self.assertEqual(d, 3 * 3600 + 1)
        self.assertIn("a candidate waits for evaluation", note)
        self.assertEqual(night.pending_delay(18000, False, datetime(2026, 12, 2, 8, 0), **self.W), (18000, None))

    def cycle(self, pending, wall):
        env = {"CORTADOS_S1_TRAIN_ONLY_IN_WINDOW": "1", "CORTADOS_S1_NIGHT_WINDOW": "01:00-07:00", "CORTADOS_S1_BASELINE_S": "1.0"}
        cmd = [sys.executable, "-c", "import os; open(os.environ['CORTADOS_S1_CYCLE_RESULT'], 'w').write('quota')"]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env), redirect_stdout(io.StringIO()):
            g = night.Guard(latency=lambda: 1.0, memory=lambda: 100.0, budget_s=1, min_free_gb=8, interval_s=0, max_pause_s=1800,
                            signaller=lambda pid, s: None, log=lambda m: None, alerter=lambda n, d: None, wall=lambda: wall,
                            night_window=night.parse_night_window("01:00-07:00"), night_budget_s=6.0)
            marker = Path(tmp) / "pending-candidate"
            if pending:
                marker.write_text("x")
            sleeps = []
            night.run_continuous(cmd, g, result_file=Path(tmp) / "r", idle_s=900, quota_s=18000, sleep=sleeps.append, cycles=1,
                                 poll_s=0, pending=marker)
            return sleeps[-1]

    def test_run_continuous_uses_it_only_while_a_candidate_waits(self):
        self.assertEqual(self.cycle(True, datetime(2026, 12, 2, 22, 0)), 3 * 3600 + 1)
        self.assertEqual(self.cycle(False, datetime(2026, 12, 2, 22, 0)), 18000)
        self.assertEqual(self.cycle(True, datetime(2026, 12, 3, 3, 0)), 18000, "this cycle could train: the cooldown stands")


if __name__ == "__main__":
    unittest.main()
