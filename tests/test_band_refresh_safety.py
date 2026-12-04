"""Regression gates for the reviewed band refresh."""
import unittest
import copy
import contextlib
import io
import json
import tempfile
from pathlib import Path
from unittest.mock import patch
from cortados_router import index_scale, core


class RefreshSafety(unittest.TestCase):
    def test_missing_anchor_keeps_both_previous_files(self):
        from tests.test_build_tiers import _load
        bt = _load("build_tiers")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "routing-table.json").write_text(json.dumps({"tiering": {
                "policy_index_anchor": {"family": "missing", "index": {"general": 50}}}}))
            (root / "use-cases.json").write_text('{"use_cases": {}, "shrink": 1}')
            outputs = [root / n for n in ("model-scores.generated.json", "tiers.generated.json")]
            for p in outputs:
                p.write_bytes(b"previous")
            with patch.object(bt, "ROUTER", root), patch.object(bt, "load_scores", return_value={}), \
                    patch.object(bt, "fit", return_value=({"other": 2}, {}, {}, {})), \
                    patch.object(bt, "generated_dir", return_value=root), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(bt.main([]), 1)
            self.assertIn("policy calibration refused: missing / general", err.getvalue())
            self.assertEqual([p.read_bytes() for p in outputs], [b"previous", b"previous"])

    def test_sole_unpriced_route_is_refused_even_without_execution(self):
        from tests.test_router import ScoredSelection, dec
        ms = copy.deepcopy(ScoredSelection.MS)
        ms["models"] = [ms["models"][0]]
        ms["models"][0]["price_1m_blended_usd"] = None
        with patch.object(core, "model_scores", return_value=ms), patch.object(core, "lane_health", return_value={}):
            for execution in (False, True):
                result = core.resolve(dec(), execution=execution)
                self.assertIsNone(result["chosen"])
                self.assertIn("model unpriced", result["skipped"][0]["why"])

    def test_frontier_excludes_pools_at_stop_line(self):
        from tests.test_standard_usage_live import SplitByRoom, core as tested_core
        case = SplitByRoom()
        case.setUp()
        try:
            case.state({"codex": 99, "claude": 30})
            candidates = tested_core.scored_candidates(tested_core.table(), "R3", "code", accounts_aware=True)
            weighed = tested_core.split_weighable_routes(candidates)
            self.assertTrue(weighed)
            self.assertNotIn("codex", {c["lane"] for c in weighed})
        finally:
            case.tearDown()
            case.doCleanups()

    def test_google_published_standard_prices(self):
        from tests.test_build_tiers import _load
        prices = _load("build_tiers").price_and_speed()
        for family, expected in (("neon", 6), ("carbon", 8), ("argon", 8), ("hydrogen", 3)):
            row = prices["gemini-4-" + family]
            self.assertEqual(row["price_1m_blended_3_to_1_usd"], expected)
            self.assertEqual(row["price_source"], "https://aistudio.google.com/docs/pricing")

    def test_multi_anchor_median_survives_one_outlier(self):
        cfg = {"models": {m: {"general": 50} for m in ("a", "b", "c")}}
        self.assertEqual(index_scale.calibrate(cfg, {"general": {"a": 1, "b": 2, "c": 2}}, {"general": 4}),
                         {"general": 1.0})

    def test_anchor_missing_use_case_refuses_explicitly(self):
        with self.assertRaisesRegex(ValueError, "policy calibration.*code"):
            index_scale.calibrate({"family": "sonnet", "index": {"general": 50, "code": 50}},
                                  {"general": {"sonnet": 2}}, {"general": 4})

    def test_face_preserves_all_baseline_admitted_models(self):
        ms = {"policy_index_scale": {"general": .75},
              "policy_face_cohort": [{"baseline": 50.2, "current": 36.7},
                                     {"baseline": 52.8, "current": 39.6}]}
        self.assertEqual(index_scale.face_floor(ms, 50), 36.7)
        self.assertEqual(index_scale.face_floor({}, 50), 50)

    def test_hard_bar_accepts_eligible_routes_only(self):
        t = {"selection": {"ceiling_by_score": True, "knots": [
            {"D": 3, "ref": "R1"}, {"D": 10, "ref": "best"}]}}
        ms = {"reference_index": {"R1": {"general": 40}}, "models": [
            {"index": {"general": 99}, "ceiling": True}]}
        self.assertEqual(core.required_index(t, ms, "general", 10, "R1", best_available=80), 80)
