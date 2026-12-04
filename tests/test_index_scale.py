"""Policy points retain their meaning across benchmark index normalizations."""
import copy
import unittest
from unittest.mock import patch

from cortados_router import core, index_scale
from tests.test_router import dec


class IndexScaleTests(unittest.TestCase):
    def test_legacy_scores_are_identity(self):
        self.assertEqual(index_scale.factor({}, "general"), 1.0)

    def test_factors_are_per_use_case(self):
        ms = {"policy_index_scale": {"general": .75, "code": .5}}
        self.assertEqual(index_scale.points(ms, 50), 37.5)
        self.assertEqual(index_scale.points(ms, 20, "code"), 10)

    def test_invalid_metadata_never_becomes_legacy(self):
        for value in (None, {}, {"general": 0}, {"general": -1},
                      {"general": True}, {"general": float("nan")},
                      {"general": float("inf")}, {"general": "0.75"},
                      {"general": 1, "code": 0}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                index_scale.factor({"policy_index_scale": value}, "general")

    def test_missing_use_case_is_rejected(self):
        with self.assertRaises(ValueError):
            index_scale.factor({"policy_index_scale": {"general": .75}}, "code")

    def test_build_anchor_matches_seed_and_tracks_each_scale(self):
        baseline = {"general": 52.8, "code": 47.9}
        ability = {"general": {"sonnet": 2.64}, "code": {"sonnet": 2.395}}
        cfg = {"family": "sonnet", "index": baseline}
        self.assertEqual(index_scale.calibrate(cfg, ability, {"general": 5, "code": 5}),
                         {"general": 1.0, "code": 1.0})
        self.assertEqual(index_scale.calibrate(cfg, ability, {"general": 10, "code": 5}),
                         {"general": .5, "code": 1.0})

    def test_reviews_preserve_vendor_class_gap_and_ties_under_rescale(self):
        from tests.test_router_reviews import SCORES, core as review_core, reviews
        new = copy.deepcopy(SCORES)
        new["policy_index_scale"] = {u: .5 for u in SCORES["models"][0]["index"]}
        for row in new["models"]:
            row["index"] = {k: v / 2 for k, v in row["index"].items()}
        for model in ("gpt-6-astra", "claude-sonnet-5", "claude-fable-5-1"):
            with self.subTest(model=model):
                with patch.object(review_core, "model_scores", return_value=SCORES):
                    old = reviews.plan(review_core, {"model": model}, "general", health={})
                with patch.object(review_core, "model_scores", return_value=new):
                    got = reviews.plan(review_core, {"model": model}, "general", health={})
                for role in ("samantha", "rachel"):
                    self.assertEqual(old["reviewers"][role]["model"], got["reviewers"][role]["model"])

    def test_unpriced_model_does_not_erase_cheap_priced_route(self):
        from tests.test_router import ScoredSelection
        ms = copy.deepcopy(ScoredSelection.MS)
        ms["policy_index_scale"] = {u: 1.0 for u in ("general", "code", "writing")}
        ms["models"] = [
            {"family": family, "index": {"general": general, "code": general, "writing": general},
             "price_1m_blended_usd": price, "ceiling": False,
             "reach": [{"lane": "cursor", "provider": "cursor-cli", "model": family, "pool": "other-models"}]}
            for family, general, price in (("unpriced", 60, None), ("cheap", 51, .2))]
        with patch.object(core, "model_scores", return_value=ms), patch.object(core, "lane_health", return_value={}):
            self.assertEqual(core.resolve(dec())["chosen"]["model"], "cheap")
            del ms["policy_index_scale"]
            # Fix 1 intentionally also closes the legacy unpriced fallback.
            self.assertEqual(core.resolve(dec())["chosen"]["model"], "cheap")

    def test_missing_anchor_refuses_build(self):
        with self.assertRaisesRegex(ValueError, "policy calibration.*absent.*general"):
            index_scale.calibrate({"family": "absent", "index": {"general": 50}},
                                  {"general": {"other": 2}}, {"general": 4})
        for value in (0, -1, True, float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                index_scale.calibrate({"family": "sonnet", "index": {"general": value}},
                                      {"general": {"sonnet": 2}}, {"general": 4})

    def test_rescaled_face_still_takes_cheap_model(self):
        from tests.test_router import ScoredSelection
        old = copy.deepcopy(ScoredSelection.MS)
        old["models"] = [m for m in old["models"] if m["family"] != "loc"]
        # The cheapest qualified face is mid, not the newly expensive big model.
        new = copy.deepcopy(old)
        new["policy_index_scale"] = {u: .5 for u in ("general", "code", "writing")}
        for row in new["models"]:
            row["index"] = {k: v / 2 for k, v in row["index"].items()}
        for row in new["reference_index"].values():
            row.update({k: v / 2 for k, v in row.items()})
        with patch.object(core, "lane_health", return_value={}):
            with patch.object(core, "model_scores", return_value=old):
                before = core.resolve(dec())["chosen"]["model"]
            with patch.object(core, "model_scores", return_value=new):
                after = core.resolve(dec())["chosen"]["model"]
        self.assertEqual(before, "mid")
        self.assertEqual(after, before)
