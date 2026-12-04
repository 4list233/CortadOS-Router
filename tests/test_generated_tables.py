"""#80: the benchmark/tier refresh writes the machine-local generated-tables dir, never the checkout; the router reads the
refreshed copy when there is one, else the committed seed. No network: fetch_benchmarks.py is replaced by a stub in a
throwaway checkout, and the subscription CLIs are fakes on PATH."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cortados_router import paths  # noqa: E402

ENV_KEYS = ("CORTADOS_ROUTER_GENERATED", "CORTADOS_ROUTER_TABLES", "CORTADOS_HOME", "CORTADOS_HERMES_HOME")


def _clean_env(**over):
    env = {k: v for k, v in os.environ.items() if k not in ENV_KEYS}
    env.update(over)
    return env


class GeneratedDirTest(unittest.TestCase):
    def test_precedence(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, _clean_env(CORTADOS_HOME=d), clear=True):
                self.assertEqual(paths.generated_dir(), Path(d) / "tables")          # default: <state dir>/tables
            with mock.patch.dict(os.environ, _clean_env(CORTADOS_HOME=d, CORTADOS_ROUTER_TABLES=d + "/t"), clear=True):
                self.assertEqual(paths.generated_dir(), Path(d) / "t")                # explicit tables dir: one place
            with mock.patch.dict(os.environ, _clean_env(CORTADOS_HOME=d, CORTADOS_ROUTER_TABLES=d + "/t",
                                                        CORTADOS_ROUTER_GENERATED=d + "/g"), clear=True):
                self.assertEqual(paths.generated_dir(), Path(d) / "g")                # the explicit setting wins

    def test_tables_override_naming_the_checkout_never_dirties_it(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                os.environ, _clean_env(CORTADOS_HOME=d, CORTADOS_ROUTER_TABLES=str(paths.ROUTER_ROOT / "tables")), clear=True):
            self.assertEqual(paths.generated_dir(), Path(d) / "tables")

    def test_default_is_outside_the_checkout(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, _clean_env(CORTADOS_HOME=d), clear=True):
            self.assertNotIn(paths.ROUTER_ROOT, paths.generated_dir().parents)

    def test_generated_table_prefers_fresh_then_seed(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, _clean_env(CORTADOS_ROUTER_GENERATED=d), clear=True):
            seed = Path(d) / "seed"
            self.assertEqual(paths.generated_table("inventory/cursor.txt", seed=seed), seed / "inventory/cursor.txt")
            (Path(d) / "inventory").mkdir()
            (Path(d) / "inventory/cursor.txt").write_text("x - X\n")
            self.assertEqual(paths.generated_table("inventory/cursor.txt", seed=seed), Path(d) / "inventory/cursor.txt")

    def test_cli_prints_the_dir(self):
        with tempfile.TemporaryDirectory() as d:
            out = subprocess.run([sys.executable, "-B", "-m", "cortados_router.paths", "generated-dir"], cwd=ROOT,
                                 env=_clean_env(CORTADOS_HOME=d), capture_output=True, text=True, check=True).stdout
            self.assertEqual(out.strip(), str(Path(d) / "tables"))


class NewestWinsTest(unittest.TestCase):
    """A reviewed seed merged after the last refresh must not be shadowed by that older refresh; nor by a corrupt one."""

    def test_by_generated_stamp(self):
        rel = "model-scores.generated.json"
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, _clean_env(CORTADOS_ROUTER_GENERATED=d), clear=True):
            seed, fresh = Path(d) / "seed" / rel, Path(d) / rel
            seed.parent.mkdir()
            seed.write_text(json.dumps({"generated": "2026-12-01 10:00"}))
            for stamp, want in (("2026-11-30 10:00", seed), ("2026-12-01 10:00", fresh), ("2026-12-02 10:00", fresh)):
                fresh.write_text(json.dumps({"generated": stamp}))
                self.assertEqual(paths.generated_table(rel, seed=seed.parent), want, stamp)
            for text in ("{", "[]", "{}"):
                fresh.write_text(text)
                self.assertEqual(paths.generated_table(rel, seed=seed.parent), seed, text)


class RouterReadsFreshTablesTest(unittest.TestCase):
    def test_scarcity_prices_read_the_refreshed_scores(self):
        from cortados_router import standard_usage
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, _clean_env(CORTADOS_ROUTER_GENERATED=d), clear=True):
            (Path(d) / "model-scores.generated.json").write_text(json.dumps(
                {"generated": "2099-01-01 00:00", "models": [{"family": "only-fresh", "price_1m_blended_usd": 2.0}]}))
            self.assertEqual(standard_usage.load_prices(), {"only-fresh": 2.0})

    def test_model_scores_switch_to_the_refreshed_file_without_restart(self):
        from cortados_router import core
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, _clean_env(CORTADOS_ROUTER_GENERATED=d), clear=True):
            core._scores_cache = None
            seed = core.model_scores()
            self.assertEqual(core.scores_path(), core.TABLES / "model-scores.generated.json")
            self.assertIsInstance(seed, dict)
            (Path(d) / "model-scores.generated.json").write_text(json.dumps({"generated": "2099-01-01 00:00", "models": []}))
            self.assertEqual(core.scores_path(), Path(d) / "model-scores.generated.json")
            self.assertEqual(core.model_scores()["generated"], "2099-01-01 00:00")
        core._scores_cache = None

    def test_cursor_inventory_reads_the_refreshed_list(self):
        from cortados_router import core
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, _clean_env(CORTADOS_ROUTER_GENERATED=d), clear=True):
            (Path(d) / "inventory").mkdir()
            (Path(d) / "inventory/cursor.txt").write_text("only-fresh-model - Fresh\n")
            self.assertEqual(core._cursor_inventory(), {"only-fresh-model"})


def _exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


class RefreshLeavesCheckoutCleanTest(unittest.TestCase):
    """bin/refresh-tiers.sh end to end in a throwaway git checkout: afterwards `git status` is empty and every refreshed file
    is in the generated-tables dir (the Studio symptom of #80 was ten modified files under tables/)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "checkout"
        files = subprocess.run(["git", "ls-files", "-z", "--", "bin", "cortados_router", "tables"], cwd=ROOT,
                               capture_output=True, check=True).stdout.decode().split("\0")
        for rel in filter(None, files):
            src, dst = ROOT / rel, self.repo / rel
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        # This is an output-location test, not a freshness test. Its deliberately old
        # score seed cannot prove today's label references; use the pinned quality
        # cohort, whose evidence is present in that seed. Missing current reference
        # data still refuses in the build's dedicated regression tests.
        table_path = self.repo / "tables/routing-table.json"
        table = json.loads(table_path.read_text())
        table["tiering"]["band_references"] = table["tiering"].get(
            "quality_references", table["tiering"]["band_references"])
        table_path.write_text(json.dumps(table))
        # No network in tests: the stub "fetches" by copying the committed seed to where the real fetch writes.
        _exe(self.repo / "tables/benchmarks/fetch_benchmarks.py",
             "import shutil, sys\nfrom pathlib import Path\nHERE = Path(__file__).resolve().parent\n"
             "sys.path.insert(0, str(HERE.parents[1]))\nfrom cortados_router.paths import generated_dir\n"
             "out = generated_dir() / 'benchmarks' / 'scores.csv'\nout.parent.mkdir(parents=True, exist_ok=True)\n"
             "shutil.copy(HERE / 'scores.csv', out)\nprint('stub fetch ->', out)\n")
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(git + ["add", "-A"], cwd=self.repo, check=True)
        subprocess.run(git + ["commit", "-qm", "seed"], cwd=self.repo, check=True)
        self.home = self.tmp / "home"
        (self.home / ".cortados/usage-probe").mkdir(parents=True)
        (self.home / ".codex").mkdir()
        (self.home / ".codex/models_cache.json").write_text(json.dumps({"models": [{"slug": "gpt-6.1-sol"}]}))
        fake = self.tmp / "fakebin"
        fake.mkdir()
        _exe(fake / "cursor-agent", "#!/bin/bash\necho 'grok-5 - Grok 5'\necho 'auto - Auto'\n")
        _exe(fake / "ollama", "#!/bin/bash\nprintf 'NAME ID\\nqwen3-8b x\\n'\n")
        self.env = _clean_env(HOME=str(self.home), CORTADOS_HOME=str(self.home / ".cortados"),
                              PATH=f"{fake}:/usr/bin:/bin", CORTADOS_SCARCITY_REFRESH="off")

    def _status(self):
        return subprocess.run(["git", "status", "--porcelain"], cwd=self.repo, capture_output=True, text=True,
                              check=True).stdout

    def test_refresh_writes_only_the_generated_dir(self):
        r = subprocess.run(["/bin/bash", str(self.repo / "bin/refresh-tiers.sh")], cwd=self.tmp, env=self.env,
                           capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self._status(), "", "the refresh dirtied the checkout:\n" + self._status())
        gen = self.home / ".cortados/tables"
        for rel in paths.GENERATED_TABLES:
            if rel == "inventory/agy.txt":                     # no CORTADOS_AGY_BIN here: the committed seed is used (#144)
                self.assertFalse((gen / rel).exists())
                continue
            self.assertTrue((gen / rel).is_file(), f"{rel} was not refreshed into {gen}")
        self.assertEqual((gen / "inventory/cursor.txt").read_text(), "grok-5 - Grok 5\nauto - Auto\n")
        self.assertEqual((gen / "inventory/codex.txt").read_text().split(), ["gpt-6.1-sol"])
        self.assertIn("generated", json.loads((gen / "model-scores.generated.json").read_text()))
        self.assertIn("band changes:", r.stdout)
        # a second run (prev copies now come from the generated dir) stays clean too: a pull after any nightly succeeds
        r = subprocess.run(["/bin/bash", str(self.repo / "bin/refresh-tiers.sh")], cwd=self.tmp, env=self.env,
                           capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self._status(), "")

    def test_failed_inventory_sources_keep_the_previous_lists(self):
        gen = self.home / ".cortados/tables"
        (gen / "inventory").mkdir(parents=True)
        for name in ("codex", "ollama", "cursor"):
            (gen / f"inventory/{name}.txt").write_text("kept\n")
        (self.home / ".codex/models_cache.json").unlink()
        _exe(self.tmp / "fakebin/ollama", "#!/bin/bash\nexit 1\n")
        _exe(self.tmp / "fakebin/cursor-agent", "#!/bin/bash\necho 'partial-model - Partial'\nexit 1\n")
        subprocess.run(["/bin/bash", str(self.repo / "bin/refresh-inventory.sh")], cwd=self.tmp, env=self.env,
                       capture_output=True, text=True, timeout=60)
        for name in ("codex", "ollama", "cursor"):
            self.assertEqual((gen / f"inventory/{name}.txt").read_text(), "kept\n")
        self.assertEqual(self._status(), "")

    def test_failed_build_keeps_previous_tiers_and_checkout_clean(self):
        gen = self.tmp / "gen"
        (gen).mkdir()
        (gen / "tiers.generated.json").write_text('{"families": [], "marker": "previous"}')
        _exe(self.repo / "tables/benchmarks/build_tiers.py", "import sys\nsys.exit(3)\n")
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qam", "broken build"],
                       cwd=self.repo, check=True)
        r = subprocess.run(["/bin/bash", str(self.repo / "bin/refresh-tiers.sh")], cwd=self.tmp,
                           env=dict(self.env, CORTADOS_ROUTER_GENERATED=str(gen)), capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 1)
        self.assertIn("tier build failed: restored previous", r.stdout)
        self.assertEqual(json.loads((gen / "tiers.generated.json").read_text())["marker"], "previous")
        self.assertEqual(self._status(), "")


if __name__ == "__main__":
    unittest.main()
