"""Current-model preference is conditional, never a quality or capacity bypass."""
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from cortados_router import current_models, core

ROOT = Path(__file__).resolve().parents[1]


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
                # #186 review: the published 1M window is unproven on the subscription; keep 200k.
                self.assertEqual(core.lane_ceiling("claude", model), 200000)
                self.assertEqual(core.lane_ceiling("claude", model + "[1m]"), 1000000)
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


class QualityCohortBest(unittest.TestCase):
    """Review of a4907e5 (finding HIGH): a new model must not raise the "best" knot above the pinned quality cohort."""
    T = {"tiering": {"quality_references": {"R3": ["mid-1"], "R4": ["top.1", "other-4"]}},
         "selection": {"ceiling_by_score": True, "knots": [{"D": 3, "ref": "R3"}, {"D": 9, "ref": "R4"},
                                                          {"D": 10, "ref": "best"}]}}
    MS = {"reference_index": {"R3": {"general": 50}, "R4": {"general": 70}},
          "quality_reference_index": {"R3": {"general": 50}, "R4": {"general": 70}},
          "models": [{"family": "newest", "index": {"general": 100}, "ceiling": True},
                     {"family": "top-1", "index": {"general": 80}, "ceiling": True},
                     {"family": "other-4", "index": {"general": 72}, "ceiling": True},
                     {"family": "mid-1", "index": {"general": 50}, "ceiling": False}]}

    def test_best_knot_is_the_best_cohort_model(self):
        self.assertEqual(core.required_index(self.T, self.MS, "general", 10, "R3"), 80)

    def test_available_best_is_capped_by_the_cohort_but_may_be_lower(self):
        self.assertEqual(core.required_index(self.T, self.MS, "general", 10, "R3", best_available=100), 80)
        self.assertEqual(core.required_index(self.T, self.MS, "general", 10, "R3", best_available=75), 75)

    def test_old_catalog_keeps_the_old_best(self):
        ms = {k: v for k, v in self.MS.items() if k != "quality_reference_index"}
        self.assertEqual(core.required_index(self.T, ms, "general", 10, "R3"), 100)

    def _broken(self):
        """Every way the setting can fail to name a catalog model."""
        for label, refs in (("missing", None), ("empty", {}), ("empty bands", {"R3": [], "R4": []}),
                            ("partial R4", {"R3": ["mid-1"], "R4": ["gone"]}),
                            ("no match", {"R4": ["gone"]}), ("null band", {"R4": None}), ("not a map", ["top-1"])):
            t = copy.deepcopy(self.T)
            if refs is None:
                del t["tiering"]["quality_references"]
            else:
                t["tiering"]["quality_references"] = refs
            yield label, t

    def test_unusable_cohort_keeps_a_safe_cap_and_warns_once(self):
        for label, t in self._broken():
            with self.subTest(label), patch.object(core, "_quality_cap_warned", False), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                for _ in range(3):
                    self.assertEqual(core.required_index(t, self.MS, "general", 10, "R3"), 70)
                self.assertEqual(core.required_index(t, self.MS, "general", 10, "R3", best_available=60), 60)
                self.assertEqual(err.getvalue().count("tiering.quality_references"), 1)
                if label == "partial R4":
                    self.assertIn("unmatched bands: R4", err.getvalue())

    def test_healthy_and_old_catalogs_do_not_warn(self):
        old = {k: v for k, v in self.MS.items() if k != "quality_reference_index"}
        with patch.object(core, "_quality_cap_warned", False), contextlib.redirect_stderr(io.StringIO()) as err:
            core.required_index(self.T, self.MS, "general", 10, "R3")
            for _, t in self._broken():
                self.assertEqual(core.required_index(t, old, "general", 10, "R3"), 100)
        self.assertEqual(err.getvalue(), "")

    def test_table_command_refuses_an_unusable_cohort(self):
        old = {k: v for k, v in self.MS.items() if k != "quality_reference_index"}
        real = json.loads((ROOT / "tables/routing-table.json").read_text())
        with tempfile.TemporaryDirectory() as tmp:
            table, gen = Path(tmp) / "routing-table.json", Path(tmp) / "gen"
            gen.mkdir()

            def run(refs, ms):
                real["tiering"].pop("quality_references", None)
                if refs is not None:
                    real["tiering"]["quality_references"] = refs
                table.write_text(json.dumps(real))
                (gen / "model-scores.generated.json").write_text(json.dumps(dict(ms, generated="2099-01-01 00:00")))
                return subprocess.run(
                    [sys.executable, "-B", str(ROOT / "cortados_router/core.py"), "table"], capture_output=True, text=True,
                    env=dict(os.environ, CORTADOS_HOME=tmp, CORTADOS_ROUTING_TABLE=str(table),
                             CORTADOS_ROUTER_GENERATED=str(gen), CORTADOS_SCARCITY_REFRESH="off"))

            for refs in (None, {}, {"R4": ["gone"]}, {"R3": ["mid-1"], "R4": ["gone"]}):
                with self.subTest(refs=refs):
                    r = run(refs, self.MS)
                    self.assertNotEqual(r.returncode, 0, r.stdout)
                    self.assertNotIn(" ok", r.stdout)
                    self.assertIn("add", r.stderr)
                    self.assertIn("tiering.quality_references", r.stderr)
                    self.assertNotIn("Traceback", r.stderr)
                    if refs and "R4" in refs:
                        self.assertIn("R4", r.stderr)
                    self.assertIn(" ok", run(refs, old).stdout)          # an old catalog does not use the setting
            self.assertIn(" ok", run(self.T["tiering"]["quality_references"], self.MS).stdout)


class LongPromptPrice(unittest.TestCase):
    """Review of a4907e5 (LOW): Haiku 5.5 bills prompts over 100k input tokens at five times the rate."""

    def test_published_haiku_long_prompt_tier(self):
        from tests.test_build_tiers import _load
        p = _load("build_tiers").price_and_speed()["claude-haiku-5-5"]
        self.assertEqual(p["price_1m_blended_3_to_1_usd"], .2)
        self.assertEqual(p["price_1m_blended_long_usd"], 1.0)
        self.assertEqual(p["price_long_above_input_tokens"], 100000)

    def test_route_price_follows_prompt_length(self):
        c = {"price": .2, "price_long": 1.0, "price_long_above": 100000}
        self.assertEqual(core.prompt_price(c, 100000), .2)
        self.assertEqual(core.prompt_price(c, 100001), 1.0)
        self.assertEqual(core.prompt_price({"price": 4}, 900000), 4)


class RollbackAliases(unittest.TestCase):
    """Review of a4907e5 (LOW): sub/sonnet, sub/haiku and sub/fable keep working with the previous tables."""

    def test_short_name_falls_back_to_previous_served_id(self):
        from cortados_router.provider import routing
        old = {("claude-cli", "claude-sonnet-5"), ("claude-cli", "claude-haiku-4-5-20251001"),
               ("claude-cli", "claude-fable-5-1"), ("claude-cli", "claude-opus-5-5")}
        for alias, prev in (("sonnet", "claude-sonnet-5"), ("haiku", "claude-haiku-4-5-20251001"),
                            ("fable", "claude-fable-5-1"), ("opus", "claude-opus-5-5")):
            with self.subTest(alias=alias):
                self.assertEqual(routing.served_alias(routing.SUB_ALIASES[alias], old), prev)
        new = old | {("claude-cli", m) for m in routing.SUB_ALIASES.values()}
        for m in routing.SUB_ALIASES.values():
            self.assertEqual(routing.served_alias(m, new), m)
        # Only the alias targets fall back; any other unserved id stays as named and is refused by the caller.
        self.assertEqual(routing.served_alias("claude-sonnet-5-5-x", old), "claude-sonnet-5-5-x")
