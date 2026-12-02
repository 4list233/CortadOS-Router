"""#53: Codex CLI / sidecar drift is warned about. Fake executables under a temp dir only."""
from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cortados_router import codex_install_check as check
from cortados_router.provider import server


class DriftTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bin = self.dir / "codex"
        self.sidecar = self.dir / "codex-code-mode-host"
        self.record = self.dir / "conf" / "codex-install.json"
        self.codex("0.163.0")
        self.sidecar.write_text("host-a")

    def codex(self, version, body=""):
        self.bin.write_text(f"#!/bin/sh\n{body}\necho 'codex-cli {version}'\n")
        self.bin.chmod(0o755)

    def warnings(self):
        return check.warnings(str(self.bin), self.record)

    def test_recorded_install_is_quiet_until_codex_is_reinstalled(self):
        check.record(str(self.bin), self.record)
        self.assertEqual(self.warnings(), [])
        self.assertEqual(self.record.stat().st_mode & 0o777, 0o600)
        self.codex("0.164.0")
        (text,) = self.warnings()
        for part in ("0.163.0", "0.164.0", "codex-code-mode-host", "re-copy"):
            self.assertIn(part, text)

    def test_same_version_rebuild_with_old_sidecar_warns(self):
        check.record(str(self.bin), self.record)
        self.codex("0.163.0", "# rebuilt")
        self.assertIn("re-copy", self.warnings()[0])

    def test_sidecar_changed_missing_or_unrecorded_warns(self):
        self.assertIn("not recorded", self.warnings()[0])
        check.record(str(self.bin), self.record)
        self.sidecar.write_text("host-b")
        self.assertIn("changed", self.warnings()[0])
        self.sidecar.unlink()
        self.assertIn("missing", self.warnings()[0])

    def test_both_changed_asks_for_verify_and_record(self):
        check.record(str(self.bin), self.record)
        self.codex("0.164.0")
        self.sidecar.write_text("host-b")
        self.assertIn("record", self.warnings()[0])

    def test_unsupported_unreadable_and_absent(self):
        self.codex("0.167.0")
        self.assertIn("0.163.0-0.166.0", " ".join(self.warnings()))
        with self.assertRaises(ValueError):
            check.record(str(self.bin), self.record)
        self.assertFalse(self.record.exists())
        self.codex("banana")
        self.assertTrue(self.warnings())
        self.assertIn("not found", check.warnings(str(self.dir / "nope"), self.record)[0])

    def test_layout_without_a_sidecar_is_quiet(self):
        self.sidecar.unlink()
        self.assertEqual(self.warnings(), [])

    def test_corrupt_record_warns(self):
        self.record.parent.mkdir()
        for text in ("{", "[]", '{"version": 3}'):
            self.record.write_text(text)
            self.assertIn("unreadable", self.warnings()[0])

    def test_version_probe_has_the_codex_child_environment(self):
        out = self.dir / "env"
        self.codex("0.163.0", f"env > '{out}'")
        with mock.patch.dict(os.environ, {"CORTADOS_PROVIDER_TOKEN": "secret-x", "OPENAI_API_KEY": "secret-y"}):
            self.warnings()
        self.assertNotIn("secret-", out.read_text())

    def test_hung_version_command_is_bounded(self):
        self.codex("0.163.0", "exec sleep 30")
        with mock.patch.object(check, "PROBE_TIMEOUT_S", 0.2):
            self.assertIn("TimeoutExpired", self.warnings()[0])

    def test_cli_exit_codes(self):
        args = ["--codex-bin", str(self.bin), "--record-file", str(self.record)]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check.main(["check", *args]), 1)
            self.assertEqual(check.main(["record", *args]), 0)
            self.assertEqual(check.main(["check", *args]), 0)


class ProviderStartTests(unittest.TestCase):
    def test_each_drift_is_one_warning(self):
        with mock.patch.object(check, "warnings", return_value=["drift one"]), \
                self.assertLogs(server.__name__, "WARNING") as logs:
            server.warn_codex_drift("codex")
        self.assertIn("drift one", logs.output[0])

    def test_check_failure_never_stops_the_provider(self):
        with mock.patch.object(check, "warnings", side_effect=RuntimeError("x")), \
                self.assertLogs(server.__name__, "WARNING"):
            server.warn_codex_drift("codex")

    def test_serve_starts_the_check(self):
        with mock.patch.object(server, "warn_codex_drift") as warn, mock.patch.object(server, "Registry") as reg, \
                mock.patch.object(server, "ProviderServer"), mock.patch.object(server, "install_log_sanitizer"), \
                mock.patch.object(server.compaction_store, "STORE"):
            reg.return_value.sessions = {}
            server.serve("127.0.0.1", 0, "t", claude_bin="c", codex_bin="/x/codex", codex_home=None, fixed_model="m")
            for t in server.threading.enumerate():
                if t.name == "cortados-codex-drift":
                    t.join(5)
        warn.assert_called_once_with("/x/codex")


if __name__ == "__main__":
    unittest.main()
