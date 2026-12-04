"""tables/benchmarks/build_tiers.py and fetch_benchmarks.py: the name matching and carry-forward rules of the 2026-12-04
band refresh (docs/MODEL-BANDS-REFRESH-20261204.md). No network: the fetchers are never called; inventories and
scores are temporary files under a throwaway CORTADOS_ROUTER_GENERATED."""
from __future__ import annotations

import contextlib
import csv
import datetime
import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", str(ROOT / "tables/benchmarks" / f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FamilyAliasTest(unittest.TestCase):
    """One model under two spellings is one family: its scores and its reach meet."""

    @classmethod
    def setUpClass(cls):
        cls.bt = _load("build_tiers")

    def test_cursor_vendor_version_tier_names_join_the_benchmark_family(self):
        f = self.bt.family
        self.assertEqual(f("claude-4.6-sonnet-medium"), f("claude-sonnet-4-6_high"))
        self.assertEqual(f("claude-4.6-opus-high"), "claude-opus-4-6")
        self.assertEqual(f("claude-4.5-opus-high"), f("claude-opus-4-5-20251101_32K"))
        self.assertEqual(f("claude-4.5-sonnet"), f("Claude Sonnet 4.5 (20250929)"))
        self.assertEqual(f("claude-4-sonnet"), f("claude-sonnet-4-20250514"))

    def test_extra_high_is_an_effort_of_gpt_5_5(self):
        self.assertEqual(self.bt.family("gpt-5.5-extra-high"), self.bt.family("gpt-5.5_xhigh"))

    def test_dated_deepseek_snapshot_is_one_family(self):
        f = self.bt.family
        self.assertEqual(f("deepseek-v41-flash-1017-high"), "deepseek-v4-1-flash")      # Cursor's id
        self.assertEqual(f("deepseek-v4.1-flash-1017_max"), "deepseek-v4-1-flash")      # Epoch
        self.assertEqual(f("DeepSeek-V4.1-Flash-20261017 (Max)"), "deepseek-v4-1-flash")  # LMArena

    def test_gemini_4_names_from_every_source_meet(self):
        f = self.bt.family
        for name in ("gemini-4-neon_xhigh", "Gemini 4 Neon (xHigh)", "Gemini 4 Neon (High)", "gemini-4-neon-medium"):
            self.assertEqual(f(name), "gemini-4-neon", name)
        self.assertNotEqual(f("gemini-4-argon-high"), f("gemini-4-carbon-high"))

    def test_aliases_are_renames_only(self):
        aliases = self.bt.FAMILY_ALIASES
        self.assertTrue(aliases)
        for src, dst in aliases.items():
            self.assertNotIn(dst, aliases, f"{src} -> {dst}: an alias target must be canonical, not another alias")
            self.assertEqual(self.bt.family(dst), dst)

    def test_table_doc_keys_are_not_aliases(self):
        table = json.loads((ROOT / "tables/routing-table.json").read_text())
        self.assertIn("_doc", table["tiering"]["family_aliases"])
        self.assertNotIn("_doc", self.bt.FAMILY_ALIASES)


class AntigravityReachTest(unittest.TestCase):
    """agy lists every effort; the family's antigravity route is its -medium variant when there is one."""

    def setUp(self):
        self.gen = Path(tempfile.mkdtemp(prefix="bt-gen-"))
        self.addCleanup(shutil.rmtree, self.gen, True)
        inv = self.gen / "inventory"
        inv.mkdir()
        (inv / "agy.txt").write_text(
            "gemini-4-neon-high\tGemini 4 Neon (High)\n"
            "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n"
            "gemini-4-neon-medium\tGemini 4 Neon (Medium)\n"
            "gemini-4-neon-low\tGemini 4 Neon (Low)\n"
            "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
            "gemini-3.8-flash-high\tGemini 3.8 Flash (High)\n"
            "gemini-3.8-flash-medium\tGemini 3.8 Flash (Medium)\n"
            "gemini-9-solo-xhigh\tGemini 9 Solo (XHigh)\n"
            "gpt-oss-120b-medium\tGPT-OSS 120B (Medium)\n")
        (inv / "codex.txt").write_text("gpt-6.1-sol\ncodex-auto-review\n")
        (inv / "cursor.txt").write_text("auto - Auto\ngemini-4-neon-high - Gemini 4 Neon High\ngemini-4-neon-low - Gemini 4 Neon Low\n"
                                        "deepseek-v41-flash-1017-high - DeepSeek V4.1 Flash High\n"
                                        "claude-4.6-sonnet-medium - Claude Sonnet 4.6 1M\n")
        patcher = mock.patch.dict(os.environ, {"CORTADOS_ROUTER_GENERATED": str(self.gen)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bt = _load("build_tiers")

    def _agy(self, ways, fam):
        return [r["model"] for r in ways.get(fam, []) if r["lane"] == "antigravity"]

    def test_medium_wins_over_xhigh_listed_first(self):
        ways = self.bt.reach()
        self.assertEqual(self._agy(ways, "gemini-4-neon"), ["gemini-4-neon-medium"])

    def test_dotted_ids_find_their_medium(self):
        self.assertEqual(self._agy(self.bt.reach(), "gemini-3-8-flash"), ["gemini-3.8-flash-medium"])

    def test_no_medium_keeps_the_listed_variant(self):
        self.assertEqual(self._agy(self.bt.reach(), "gemini-9-solo"), ["gemini-9-solo-xhigh"])

    def test_pairings_and_pools(self):
        ways = self.bt.reach()
        self.assertEqual(self._agy(ways, "gemini-pro-orchestrator-neon"), ["gemini-pro-orchestrator-neon"])
        pools = {r["model"]: r["pool"] for rs in ways.values() for r in rs if r["lane"] == "antigravity"}
        self.assertEqual(pools["gemini-4-neon-medium"], "gemini")
        self.assertEqual(pools["gpt-oss-120b-medium"], "claude-gpt")

    def test_cursor_ids_reach_their_aliased_family(self):
        ways = self.bt.reach()
        self.assertEqual([r["model"] for r in ways["deepseek-v4-1-flash"] if r["lane"] == "cursor"], ["deepseek-v41-flash-1017-high"])
        self.assertEqual([r["model"] for r in ways["claude-sonnet-4-6"] if r["lane"] == "cursor"], ["claude-4.6-sonnet-medium"])
        self.assertEqual([r["model"] for r in ways["gemini-4-neon"] if r["lane"] == "cursor"], ["gemini-4-neon-high"])


class QualityReferencesTest(unittest.TestCase):
    """The build never falls back to the band labels for the task-quality cohort."""

    def _build(self, refs, reach=None):
        bt = _load("build_tiers")
        with tempfile.TemporaryDirectory() as tmp:
            tables, gen = Path(tmp) / "tables", Path(tmp) / "gen"
            shutil.copytree(ROOT / "tables", tables)
            gen.mkdir()
            table = json.loads((tables / "routing-table.json").read_text())
            cfg = table["tiering"]
            cfg["band_references"] = cfg.pop("quality_references")      # the committed scores know these models
            if refs is not None:
                cfg["quality_references"] = cfg["band_references"] if refs == "pinned" else refs
            (tables / "routing-table.json").write_text(json.dumps(table))
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(bt, "ROUTER", tables), \
                    mock.patch.dict(os.environ, {"CORTADOS_ROUTER_GENERATED": str(gen)}), \
                    mock.patch.object(bt, "reach", reach or bt.reach), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = bt.main(["--keep-sentiment"])
            return code, err.getvalue(), sorted(p.name for p in gen.iterdir())

    def test_pinned_cohort_builds(self):
        code, err, written = self._build("pinned")
        self.assertEqual(code, 0, err)
        self.assertIn("model-scores.generated.json", written)

    def test_missing_or_empty_setting_is_refused_before_any_write(self):
        for refs in (None, {}, {"R1": [], "R2": [], "R3": [], "R4": []}, {"R4": ["claude-fable-5-1"]}):
            with self.subTest(refs=refs):
                code, err, written = self._build(refs)
                self.assertEqual((code, written), (1, []))
                self.assertIn("tiering.quality_references", err)
                self.assertIn("add", err)

    def test_one_band_outside_the_catalog_is_refused_before_any_write(self):
        refs = json.loads((ROOT / "tables/routing-table.json").read_text())["tiering"]["quality_references"]
        refs["R4"] = ["missing-model"]
        code, err, written = self._build(refs)
        self.assertEqual((code, written), (1, []))
        self.assertIn("R4", err)

    def test_one_band_unreachable_is_refused_before_any_write(self):
        bt = _load("build_tiers")
        table = json.loads((ROOT / "tables/routing-table.json").read_text())
        r4 = {bt.family(m) for m in table["tiering"]["quality_references"]["R4"]}
        ways = {f: rows for f, rows in bt.reach().items() if f not in r4}
        code, err, written = self._build("pinned", lambda: ways)
        self.assertEqual((code, written), (1, []))
        self.assertIn("unmatched bands: R4", err)

    def test_cohort_outside_the_catalog_is_refused_before_any_write(self):
        reach = lambda: {"claude-opus-5-5": [{"lane": "claude", "provider": "claude-cli", "model": "claude-opus-5-5"}]}
        code, err, written = self._build("pinned", reach)
        self.assertEqual((code, written), (1, []))
        self.assertIn("tiering.quality_references", err)


class CarryForwardTest(unittest.TestCase):
    """A failed source, or a benchmark a source stopped listing, keeps its previous rows unchanged and dated."""

    @classmethod
    def setUpClass(cls):
        cls.fb = _load("fetch_benchmarks")

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="fb-prev-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.prev = self.dir / "scores.csv"
        rows = [
            ["livebench", "livebench_python", "code", "model-a", "71.0", "percent", "2026-10-13"],
            ["livebench", "livebench_python", "code", "model-b", "50.0", "percent", "2026-01-01"],   # older than the cap
            ["epoch_eci", "HLE", "reasoning", "model-a", "0.4", "epoch_performance_0_1", "2026-10-13"],
            ["epoch_eci", "GPQA diamond", "reasoning", "model-a", "0.8", "epoch_performance_0_1", "2026-10-13"],
        ]
        with self.prev.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(self.fb.SCORES_HEADER)
            w.writerows(rows)
        self.today = datetime.date(2026, 12, 4)

    def test_failed_source_keeps_previous_rows_within_age(self):
        previous = self.fb.previous_rows(self.prev)
        out = []
        self.assertEqual(self.fb.carry_forward("livebench", previous, out, today=self.today), 1)
        self.assertEqual(out, [["livebench", "livebench_python", "code", "model-a", "71.0", "percent", "2026-10-13"]])

    def test_unknown_source_carries_nothing(self):
        out = []
        self.assertEqual(self.fb.carry_forward("lmarena_text", self.fb.previous_rows(self.prev), out, today=self.today), 0)
        self.assertEqual(out, [])

    def test_vanished_benchmark_is_kept_and_present_one_is_not_duplicated(self):
        previous = self.fb.previous_rows(self.prev)
        fresh = [["epoch_eci", "GPQA diamond", "reasoning", "model-a", 0.85, "epoch_performance_0_1", "2026-12-04"]]
        carried = self.fb.carry_vanished_benchmarks("epoch_eci", previous, fresh, today=self.today)
        self.assertEqual(carried, {"HLE": 1})
        self.assertEqual([r[1] for r in fresh], ["GPQA diamond", "HLE"])
        self.assertEqual(fresh[1][6], "2026-10-13")

    def test_unreadable_or_foreign_previous_file_is_empty(self):
        self.assertEqual(self.fb.previous_rows(self.dir / "missing.csv"), {})
        bad = self.dir / "bad.csv"
        bad.write_text("a,b\n1,2\n")
        self.assertEqual(self.fb.previous_rows(bad), {})

    def test_main_carries_a_failed_source_and_writes_only_the_target(self):
        out_csv = self.dir / "gen" / "benchmarks" / "scores.csv"
        out_csv.parent.mkdir(parents=True)
        shutil.copy(self.prev, out_csv)

        def ok(rows):
            rows.append(["epoch_eci", "GPQA diamond", "reasoning", "model-a", 0.85, "epoch_performance_0_1", "2026-12-04"])
            return 1, "raw/epoch_eci.csv"

        def down(rows):
            raise self.fb.urllib.error.URLError("404")

        with mock.patch.object(self.fb, "SCORES_CSV", out_csv), mock.patch.object(self.fb, "TODAY", "2026-12-04"), \
                mock.patch.object(self.fb, "SOURCES", [("epoch_eci", ok), ("livebench", down)]), \
                mock.patch("builtins.print"):
            self.fb.main()
        with out_csv.open() as f:
            got = list(csv.reader(f))
        self.assertEqual(got[0], self.fb.SCORES_HEADER)
        self.assertEqual(sorted((r[0], r[1], r[6]) for r in got[1:]),
                         [("epoch_eci", "GPQA diamond", "2026-12-04"), ("epoch_eci", "HLE", "2026-10-13"),
                          ("livebench", "livebench_python", "2026-10-13")])


if __name__ == "__main__":
    unittest.main()
