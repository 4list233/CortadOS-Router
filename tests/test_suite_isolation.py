"""#88: the suite defaults must not depend on a configured owner's machine.

Config-specific tests may patch these defaults with files in their own temporary
directories. These assertions run outside those patches.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import tests
from cortados_router import paths


class SuiteIsolationTests(unittest.TestCase):
    def assert_throwaway(self, raw):
        self.assertTrue(raw, "suite must override the machine-local path")
        path = Path(raw).resolve()
        self.assertTrue(path.is_relative_to(Path(tempfile.gettempdir()).resolve()), str(path))
        return path

    def test_tables_are_a_clean_throwaway_copy(self):
        table_dir = self.assert_throwaway(os.environ.get("CORTADOS_ROUTER_TABLES"))
        self.assertEqual(paths.tables_dir().resolve(), table_dir)
        for name in ("accounts.json", "resources.json", "s1-endpoints.json",
                     "sensitive-keywords.txt", "benchmarks/raw"):
            with self.subTest(name=name):
                self.assertFalse((table_dir / name).exists())
        for name in ("routing-table.json", "budgets.json", "tiers.generated.json",
                     "model-scores.generated.json", "accounts.example.json"):
            with self.subTest(shipped=name):
                self.assertEqual((table_dir / name).read_bytes(),
                                 (paths.ROUTER_ROOT / "tables" / name).read_bytes())

    def test_vendor_lanes_config_is_missing(self):
        path = self.assert_throwaway(os.environ.get("CORTADOS_VENDOR_LANES_CONFIG"))
        self.assertFalse(path.exists())

    def test_private_config_defaults_are_missing(self):
        for name in (
            "CORTADOS_API_CREDIT_CONFIG",
            "CORTADOS_EXEC_HOSTS_FILE", "CORTADOS_PROVIDER_CLIENTS",
            "CORTADOS_BOT_TOKEN_FILE", "CORTADOS_PROVIDER_TOKEN_FILE",
            "CORTADOS_PROVIDER_URL_FILE", "CORTADOS_CONNECTORS_MCP_CONFIG",
            "CORTADOS_OFFICE_SALT_FILE", "CORTADOS_HEARTBEAT_CONFIG",
            "CORTADOS_LOCAL_GATE_TOKEN_FILE",
        ):
            with self.subTest(env=name):
                self.assertFalse(self.assert_throwaway(os.environ.get(name)).exists())

    def test_backend_is_an_unconfigured_ollama_fixture(self):
        path = self.assert_throwaway(os.environ.get("CORTADOS_LOCAL_BACKEND_CONFIG"))
        self.assertEqual(json.loads(path.read_text()), {"backend": "ollama"})

    def test_optional_table_overrides_cannot_select_live_files(self):
        # Missing *explicit* S1/resources files are errors, not default-off.
        # Empty new names also shadow compat.getenv's legacy WANGCAI_ aliases.
        for name in ("CORTADOS_S1_ENDPOINTS", "CORTADOS_S1_ENDPOINT",
                     "CORTADOS_S1_URL", "CORTADOS_LOCAL_RESOURCES_CONFIG",
                     "CORTADOS_ROUTING_TABLE"):
            with self.subTest(env=name):
                self.assertEqual(os.environ.get(name), "")

    def test_existing_suite_safety_switches_remain_set(self):
        self.assertEqual(os.environ.get("CORTADOS_SCARCITY_REFRESH"), "off")
        self.assertEqual(os.environ.get("CORTADOS_TRANSCRIPTS"), "0")
        self.assert_throwaway(os.environ.get("CORTADOS_TASKS_DIR"))
        self.assert_throwaway(os.environ.get("CORTADOS_LOCAL_GATE_EPOCH_FILE"))
        self.assertFalse(any(n.startswith("CORTADOS_ANTHROPIC_API_KEY") for n in os.environ))


class SuiteTempRootTests(unittest.TestCase):
    """#188: the suite leaves nothing in the machine's $TMPDIR. Every temp path a test (or a process a test starts)
    makes without an explicit `dir=` lands under ONE suite root, created by tests/__init__.py and removed when the suite
    process exits. The Air's $TMPDIR held 1.14 M entries from 293 mkdtemp calls with no cleanup
    (docs/POSTMORTEM-AIR-OVERLOAD-2026-12-02.md §4)."""

    def test_every_mkdtemp_lands_in_the_suite_root(self):
        root = tests.SUITE_TMP_ROOT
        self.assertTrue(os.path.isdir(root), root)
        self.assertFalse(os.path.islink(root))
        # directly under the machine's temp dir as the suite found it, named by the suite's own prefix
        self.assertEqual(os.path.dirname(root), tests.HOST_TMP)
        self.assertTrue(os.path.basename(root).startswith(tests.SUITE_TMP_PREFIX), root)
        self.assertEqual(tempfile.gettempdir(), root)
        self.assertEqual(os.environ.get("TMPDIR"), root)
        d = tempfile.mkdtemp()
        self.assertEqual(os.path.dirname(d), root)
        with tempfile.NamedTemporaryFile() as f:
            self.assertEqual(os.path.dirname(f.name), root)
        # the module-level fixtures of tests/__init__.py are inside it too
        for name in ("CORTADOS_ROUTER_TABLES", "CORTADOS_TASKS_DIR", "CORTADOS_LOCAL_GATE_EPOCH_FILE",
                     "CORTADOS_API_CREDIT_CONFIG", "CORTADOS_VENDOR_LANES_CONFIG"):
            with self.subTest(env=name):
                self.assertTrue(Path(os.environ[name]).resolve().is_relative_to(Path(root).resolve()),
                                os.environ[name])

    def test_a_short_root_name_keeps_socket_paths_within_macos_limits(self):
        # sun_path is 104 bytes on macOS: the root adds one short segment (prefix + mkdtemp's 8 chars + '/') to
        # whatever the host's $TMPDIR already costs, so a test's unix socket under a temp dir is not pushed over it.
        self.assertLessEqual(len(os.path.basename(tests.SUITE_TMP_ROOT)) + 1, 12)
        self.assertLessEqual(len(tests.SUITE_TMP_PREFIX), 3)

    def test_child_processes_inherit_the_suite_root(self):
        out = subprocess.run([sys.executable, "-c", "import tempfile; print(tempfile.gettempdir())"],
                             capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), tests.SUITE_TMP_ROOT)

    def test_cleanup_removes_only_a_root_this_suite_could_have_made(self):
        host = tempfile.mkdtemp()                      # stands in for the machine's temp dir
        ours = tempfile.mkdtemp(prefix=tests.SUITE_TMP_PREFIX, dir=host)
        Path(ours, "nested", "deep").mkdir(parents=True)
        Path(ours, "nested", "deep", "f").write_text("x")
        stranger = tempfile.mkdtemp(prefix="other-", dir=host)      # another prefix: not ours
        elsewhere = tempfile.mkdtemp(prefix=tests.SUITE_TMP_PREFIX)  # our prefix, but not under `host`
        link = os.path.join(host, tests.SUITE_TMP_PREFIX + "link")   # our prefix, a symlink to elsewhere
        os.symlink(elsewhere, link)
        self.assertTrue(tests.remove_tmp_root(ours, host_tmp=host))
        self.assertFalse(os.path.exists(ours))
        for bad in (stranger, elsewhere, link):
            with self.subTest(path=bad):
                self.assertFalse(tests.remove_tmp_root(bad, host_tmp=host))
                self.assertTrue(os.path.lexists(bad))
        self.assertTrue(os.path.isdir(elsewhere))      # the symlink's target was never followed
        self.assertFalse(tests.remove_tmp_root(os.path.join(host, "missing"), host_tmp=host))   # never raises
        self.assertTrue(tests.SUITE_TMP_CLEANUP_REGISTERED)
