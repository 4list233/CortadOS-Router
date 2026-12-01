"""#88: the suite defaults must not depend on a configured owner's machine.

Config-specific tests may patch these defaults with files in their own temporary
directories. These assertions run outside those patches.
"""
import json
import os
from pathlib import Path
import tempfile
import unittest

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
