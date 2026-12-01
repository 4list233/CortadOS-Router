import importlib.util
import unittest
from pathlib import Path

from cortados_router import codex_cli_version


class CodexCliVersion(unittest.TestCase):
    def test_parse_is_strict(self):
        self.assertEqual(codex_cli_version.parse("0.163.0"), (0, 163, 0))
        for value in ("0.163", "v0.163.0", "", None, "0.163.0-beta"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                codex_cli_version.parse(value)

    def test_supported_range_is_inclusive(self):
        for value in ("0.163.0", "0.164.0", "0.165.0", "0.166.0"):
            self.assertTrue(codex_cli_version.supported(value))
        for value in ("0.162.9", "0.166.1", "0.167.0"):
            self.assertFalse(codex_cli_version.supported(value))

    def test_check_refusal_names_version_range_and_component(self):
        with self.assertRaisesRegex(ValueError, r"0\.167\.0.*0\.163\.0-0\.166\.0.*app-server bridge"):
            codex_cli_version.check("0.167.0", "app-server bridge")
        with self.assertRaisesRegex(ValueError, r"malformed version '0\.163'\).*0\.163\.0-0\.166\.0"):
            codex_cli_version.check("0.163", "app-server bridge")

    def test_by_path_load_works_without_package_import(self):
        path = Path(__file__).parents[1] / "cortados_router" / "codex_cli_version.py"
        spec = importlib.util.spec_from_file_location("standalone_codex_cli_version", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(module.supported("0.166.0"))


if __name__ == "__main__":
    unittest.main()
