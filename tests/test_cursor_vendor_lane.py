import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cortados_router.provider.cursor_lane import CursorAdapter
from cortados_router.provider.vendor_sandbox import LaneError


class CursorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.state = self.home / "state"
        self.state.mkdir()
        self.patch = patch.dict(os.environ, {"CORTADOS_HOME": str(self.state)})
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.binary = self.home / "version" / "cursor-agent"
        self.binary.parent.mkdir()
        self.binary.write_text("#!/bin/bash\n")
        self.binary.chmod(0o700)
        self.link = self.home / "agent"
        self.link.symlink_to(self.binary)
        self.inventory = self.home / "inventory"
        self.inventory.write_text("nano - Nano\n")
        self.adapter = CursorAdapter(str(self.link), str(self.home), self.inventory)
        (self.home / ".cursor").mkdir()

    def assert_kind(self, kind, callable, *args):
        with self.assertRaises(LaneError) as cm:
            callable(*args)
        self.assertEqual(cm.exception.kind, kind)

    def test_unsafe_binary_and_files(self):
        for binary in (str(self.binary.parent / "(agent)"), str(self.binary.parent / "../agent")):
            self.assert_kind("binary-missing", CursorAdapter(binary, str(self.home)).preflight)
        config = self.home / ".cursor/cli-config.json"
        config.symlink_to(self.inventory)
        self.assert_kind("settings-refused", self.adapter.preflight)
        config.unlink()
        config.write_text(" " * (2 ** 20 + 1))
        self.assert_kind("settings-refused", self.adapter.preflight)
        config.write_text("{}")
        mcp = self.home / ".cursor/mcp.json"
        mcp.write_text('{"mcpServers":[]}')
        self.assert_kind("settings-refused", self.adapter.preflight)

    def test_realpath_version_directory_is_validated(self):
        unsafe = self.home / "(version)"
        unsafe.mkdir()
        binary = unsafe / "agent"
        binary.write_text("")
        binary.chmod(0o700)
        self.link.unlink()
        self.link.symlink_to(binary)
        self.assert_kind("binary-missing", CursorAdapter(str(self.link), str(self.home)).preflight)

    def test_file_reads_refuse_unreadable_and_nested_symlinks(self):
        from cortados_router import agy_isolation as iso
        config = self.home / ".cursor/cli-config.json"
        config.write_text("{}")
        with patch("os.open", side_effect=PermissionError("private")):
            self.assert_kind("settings-refused", self.adapter.preflight)
        config.unlink()
        self.inventory.write_text(" " * (iso.SETTINGS_MAX_BYTES + 1))
        self.assert_kind("settings-refused", self.adapter.models)
        env = self.state / "env"
        env.symlink_to(self.home / "missing")
        self.assert_kind("forbidden-env", self.adapter.env)

    def test_175_preflight_takes_the_turn_workdir(self):
        # #175 finding 3: the driver's before_start hook calls preflight(workdir=<the real turn dir>) on every adapter;
        # cursor has no dotenv walk, so the argument is accepted and changes nothing.
        self.adapter.preflight(workdir="/private/var/folders/ab/abcdef0123/T/cortados-vendor-1")
        self.assertEqual(self.adapter.binary, str(self.binary))

    def test_preflight_binary(self):
        self.adapter.preflight()
        self.assertEqual(self.adapter.binary, str(self.binary))
        for binary in (None, "agent", "/no-such-cursor"):
            self.assert_kind("binary-missing", CursorAdapter(binary, str(self.home)).preflight)

    def test_env(self):
        with patch.dict(os.environ, {"CURSOR_API_KEY": "secret", "CURSOR_OTHER": "secret",
                                    "GITHUB_TOKEN": "secret"}):
            env = self.adapter.env()
        self.assertFalse(any(k.startswith("CURSOR_") for k in env))
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertEqual(env["HOME"], str(self.home))
        for key in ("CURSOR_API_KEY", "CURSOR_API_ENDPOINT"):
            (self.state / "env").write_text(key + "=secret")
            self.assert_kind("forbidden-env", self.adapter.preflight)

    def test_config(self):
        config = self.home / ".cursor" / "cli-config.json"
        config.write_text('{"model":"private","approvalMode":"private"}')
        self.adapter.preflight()
        self.assertEqual(self.adapter.settings_keys, ("approvalMode", "model"))
        config.write_text("invalid")
        self.assert_kind("settings-refused", self.adapter.preflight)
        config.unlink()
        mcp = self.home / ".cursor" / "mcp.json"
        mcp.write_text('{"mcpServers":{"server":{}}}')
        self.assert_kind("settings-refused", self.adapter.preflight)
        mcp.write_text('{"mcpServers":{}}')
        self.adapter.preflight()

    def test_argv(self):
        argv = self.adapter.argv("--force evil", "nano", 5)
        self.assertEqual(argv[:-1], [str(self.binary), "-p", "--output-format", "json",
                                    "--mode", "ask", "--trust", "--sandbox", "disabled",
                                    "--model", "nano"])
        self.assertFalse(argv[-1].startswith("-"))
        forbidden = {"--force", "--yolo", "--approve-mcps", "--auto-review", "--api-key",
                     "-e", "--endpoint", "-H", "--resume", "--continue", "--worktree",
                     "--workspace", "--add-dir", "--plugin-dir"}
        self.assertFalse(forbidden.intersection(argv[:-1]))
        self.assert_kind("model-unavailable", self.adapter.argv, "x", "bad", 5)
        self.assert_kind("too-large", self.adapter.argv, "x" * 600001, "nano", 5)

    def test_spec(self):
        spec = self.adapter.sandbox_spec()
        self.assertFalse(spec.loopback)
        self.assertEqual(spec.exec_subpaths, (str(self.binary.parent),))
        self.assertNotIn("/bin/sh", spec.exec_literals)
        self.assertNotIn(str(self.home / ".gemini"), spec.read_subpaths)

    def success(self, **updates):
        obj = dict(type="result", subtype="success", is_error=False, result="ok",
                   session_id="ref", usage={"inputTokens": 4, "outputTokens": 2})
        obj.update(updates)
        return json.dumps(obj)

    def test_parse(self):
        output = self.adapter.parse_output(self.success(), "", 0)
        self.assertEqual(output.text, "ok")
        self.assertEqual(output.usage, {"input_tokens": 4, "output_tokens": 2})
        self.assertEqual(output.vendor_ref, "ref")
        for text in ("no json", "[]", self.success(result=None), self.success(usage={"inputTokens": True})):
            self.assert_kind("bad-output", self.adapter.parse_output, text, "", 0)
        self.assert_kind("vendor-error", self.adapter.parse_output, self.success(is_error=True), "", 0)
        self.assert_kind("vendor-error", self.adapter.parse_output, "", "", 1)

    def test_refusals(self):
        for message, kind in (("login keychain is locked", "not-signed-in"),
                              ("Not logged in", "not-signed-in"),
                              ("Please log in", "not-signed-in"),
                              ("Authentication required", "not-signed-in"),
                              ("run `agent login`", "not-signed-in"),
                              ("quota exceeded", "rate-limited"),
                              ("model xyz not available", "model-unavailable")):
            self.assert_kind(kind, self.adapter.parse_output, "", message, 1)

    def test_cleanup(self):
        workdir = "/tmp/cortados-vendor-owned"
        projects = self.home / ".cursor" / "projects"
        projects.mkdir()
        target = projects / workdir[1:].replace("/", "-")
        target.mkdir()
        other = projects / "other"
        other.mkdir()
        chats = self.home / ".cursor" / "chats"
        chats.mkdir()
        chat = chats / ("a" * 32)
        chat.mkdir()
        self.assertIn("cursor chat kept", self.adapter.cleanup(workdir, None))
        self.assertFalse(target.exists())
        self.assertTrue(other.exists())
        self.assertTrue(chat.exists())
        target.symlink_to(other)
        self.adapter.cleanup(workdir, None)
        self.assertTrue(target.is_symlink())
        self.assertTrue(other.exists())

    def test_cleanup_parent_symlink(self):
        external = self.home / "external"
        external.mkdir()
        target = external / "tmp-owned"
        target.mkdir()
        (self.home / ".cursor" / "projects").symlink_to(external)
        self.adapter.cleanup("/tmp/owned", None)
        self.assertTrue(target.exists())


# ---- Review R2 (fix round 2) ----
MENTIONS = ("Authentication required. 429 Too Many Requests: unknown model behind the rate-limit middleware; "
            "quota exceeded; Please log in; not logged in; model x not available; run agent login")


class CursorR2Tests(unittest.TestCase):
    def setUp(self):
        self.adapter = CursorAdapter("/x")

    def result(self, **updates):
        obj = dict(type="result", subtype="success", is_error=False, result=MENTIONS,
                   session_id="ref", usage={"inputTokens": 4, "outputTokens": 2})
        obj.update(updates)
        return json.dumps(obj)

    def kind(self, *args):
        with self.assertRaises(LaneError) as cm:
            self.adapter.parse_output(*args)
        return cm.exception.kind

    def test_finding1_answer_mentioning_failures_is_success(self):
        self.assertEqual(self.adapter.parse_output(self.result(), "", 0).text, MENTIONS)

    def test_finding1_failed_turn_never_classified_from_result(self):
        self.assertEqual(self.kind(self.result(is_error=True, subtype="error"), "", 0), "vendor-error")
        self.assertEqual(self.kind(self.result(is_error=True, subtype="error"), "", 1), "vendor-error")

    def test_finding1_classified_from_stderr_or_error_fields(self):
        self.assertEqual(self.kind("", "Error: 429 Too Many Requests", 1), "rate-limited")
        self.assertEqual(self.kind(self.result(is_error=True, subtype="error", result="",
                                               error="rate limit exceeded"), "", 1), "rate-limited")
        self.assertEqual(self.kind("", "unknown model foo", 1), "model-unavailable")
        self.assertEqual(self.kind("", "Error: Not logged in", 1), "not-signed-in")
        self.assertEqual(self.kind("Error: Your macOS login keychain is locked.", "", 1), "not-signed-in")
