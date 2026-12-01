import importlib.util
import subprocess
import tempfile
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
        with self.assertRaisesRegex(ValueError, r"version '0\.163' is malformed.*0\.163\.0-0\.166\.0"):
            codex_cli_version.check("0.163", "app-server bridge")

    def test_check_bounds_and_escapes_untrusted_versions(self):
        for value in ("x" * 10000, "0.167.0\n\x1b[31m", "0.167.0)"):
            with self.subTest(value=value), self.assertRaises(ValueError) as caught:
                codex_cli_version.check(value, "app-server bridge")
            message = str(caught.exception)
            self.assertLess(len(message), 300)
            self.assertIn("0.163.0-0.166.0", message)
            self.assertIn("app-server bridge", message)

    def test_scarcity_loader_uses_by_path_fallback_without_package_import(self):
        root = Path(__file__).parents[1]
        script = r'''
import importlib.util, sys
from pathlib import Path
root = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("scarcity_by_path", root / "cortados_router" / "scarcity_codex.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert "cortados_router" not in sys.modules
assert module.check_cli_version.__module__ == "cortados_codex_cli_version"
assert module.version(">_ OpenAI Codex (v0.165.0)") == "0.165.0"
try:
    module.version(">_ OpenAI Codex (v0.167.0)")
except ValueError as exc:
    message = str(exc)
    assert "0.167.0" in message and "0.163.0-0.166.0" in message
else:
    raise AssertionError("unsupported version was accepted")
'''
        completed = subprocess.run(["/usr/bin/python3", "-I", "-c", script, str(root)],
                                   cwd=tempfile.gettempdir(), text=True, capture_output=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_by_path_load_works_without_package_import(self):
        path = Path(__file__).parents[1] / "cortados_router" / "codex_cli_version.py"
        spec = importlib.util.spec_from_file_location("standalone_codex_cli_version", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(module.supported("0.166.0"))


if __name__ == "__main__":
    unittest.main()
