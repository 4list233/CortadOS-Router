"""Current-model preference is conditional, never a quality or capacity bypass."""
import unittest
import copy
from unittest.mock import patch
from cortados_router import current_models, core


class CurrentModels(unittest.TestCase):
    def test_native_current_defaults_and_served_pins(self):
        from cortados_router.provider import routing, search_lane
        from tests.test_build_tiers import _load
        expected = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5",
                    "haiku": "claude-haiku-5-5", "fable": "claude-fable-5-2"}
        ways = _load("build_tiers").reach()
        served = routing.pinnable_models(core)
        for alias, model in expected.items():
            with self.subTest(model=model):
                self.assertEqual(routing.sub_pin({"model": "sub/" + alias}), model)
                self.assertIn(model, ways)
                self.assertIn(("claude-cli", model), served)
                self.assertEqual(routing.resolve_pin(core, model), model)
                self.assertEqual(core.lane_ceiling("claude", model), 1000000)
        self.assertEqual(search_lane.SEARCH_MODEL, expected["haiku"])
        self.assertEqual(routing.SIDE_QUERY_FALLBACKS[0], expected["sonnet"])

    def test_only_reviewed_successions_are_legacy(self):
        cfg = {"enabled": True, "successions": {"old": {"successor": "new", "reason": "release"}}}
        rows = [{"family": "old"}, {"family": "new"}, {"family": "unknown"}]
        self.assertEqual(current_models.legacy_routes(rows, cfg, [rows[1]]), [rows[0]])
        self.assertEqual(current_models.legacy_routes(rows, cfg, []), [])
        self.assertEqual(current_models.legacy_routes(rows, dict(cfg, enabled=False), [rows[1]]), [])

    def test_legacy_with_room_is_not_a_current_alternative(self):
        cfg = {"enabled": True, "successions": {"old": {"successor": "new", "reason": "release"}}}
        old = {"family": "old"}
        self.assertEqual(current_models.legacy_routes([old], cfg, [old]), [])

    def test_resolve_checks_current_quality_room_and_exclusions_before_suppressing(self):
        from tests.test_router import ScoredSelection, dec
        ms = copy.deepcopy(ScoredSelection.MS)
        ms["quality_reference_index"] = ms["reference_index"]
        table = copy.deepcopy(core.table())
        table["selection"]["current_models"] = {
            "enabled": True, "successions": {"mid": {"successor": "mid2", "reason": "fixture"}}}
        # Only the two mid models exist: legacy is cheaper, but current qualifies.
        ms["models"] = ms["models"][1:3]
        answers = dec(steps=3, ambiguity=2, novelty=1, work_kind="code")
        with patch.object(core, "table", return_value=table), \
                patch.object(core, "model_scores", return_value=ms), \
                patch.object(core, "lane_health", return_value={}), \
                patch.object(core, "split_weighable_routes", side_effect=lambda rows: rows):
            self.assertEqual(core.resolve(answers)["chosen"]["family"], "mid2")
            # Excluding the current model leaves the legacy reviewer/failure fallback.
            allowed = (("claude-cli", "mid"),)
            self.assertEqual(core.resolve(answers, allowed_routes=allowed)["chosen"]["family"], "mid")
            with patch.object(core, "split_weighable_routes", return_value=[]):
                self.assertEqual(core.resolve(answers)["chosen"]["family"], "mid")
            with patch.object(core, "split_weighable_routes", side_effect=RuntimeError("unavailable")):
                self.assertEqual(core.resolve(answers)["chosen"]["family"], "mid")

    def test_native_reach_requires_explicit_serving_gate(self):
        import json
        import tempfile
        from pathlib import Path
        from tests.test_build_tiers import _load
        bt = _load("build_tiers")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "inventory").mkdir()
            for name in ("codex.txt", "cursor.txt", "agy.txt"):
                (root / "inventory" / name).write_text("")
            (root / "routing-table.json").write_text(json.dumps({"tiering": {
                "native_claude_models": [{"model": "claude-opus-5-5", "enabled": True},
                                        {"model": "claude-fable-5-2", "enabled": False}]}}))
            with patch.object(bt, "ROUTER", root), \
                    patch.object(bt, "generated_table", side_effect=lambda rel, **kw: root / rel):
                ways = bt.reach()
            self.assertIn("claude-opus-5-5", ways)
            self.assertNotIn("claude-fable-5-2", ways)

    def test_current_published_prices_have_per_vendor_sources(self):
        from tests.test_build_tiers import _load
        prices = _load("build_tiers").price_and_speed()
        for family, price, source in [
                ("claude-fable-5-2", 16, "https://platform.claude.com/docs/en/about-claude/pricing"),
                ("claude-sonnet-5-5", 4, "https://platform.claude.com/docs/en/about-claude/pricing"),
                ("claude-haiku-5-5", .2, "https://platform.claude.com/docs/en/about-claude/pricing"),
                ("gpt-6-1-terra", 2, "https://developers.openai.com/api/docs/pricing"),
                ("gpt-6-2-sol", 4, "https://developers.openai.com/api/docs/pricing"),
                ("gpt-6-2-astra", 16, "https://developers.openai.com/api/docs/pricing")]:
            self.assertEqual(prices[family]["price_1m_blended_3_to_1_usd"], price)
            self.assertEqual(prices[family]["price_source"], source)

    def test_label_references_do_not_raise_task_quality(self):
        t = {"selection": {"ceiling_by_score": True, "knots": [
            {"D": 3, "ref": "R1"}, {"D": 9, "ref": "R3"}]}}
        ms = {"reference_index": {"R1": {"general": 70}, "R3": {"general": 95}},
              "quality_reference_index": {"R1": {"general": 20}, "R3": {"general": 60}},
              "models": [{"index": {"general": 100}, "ceiling": False}]}
        self.assertEqual(core.required_index(t, ms, "general", 3, "R1"), 20)
        self.assertEqual(core.required_index(t, ms, "general", 9, "R3"), 60)
