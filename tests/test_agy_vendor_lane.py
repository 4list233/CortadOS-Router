"""Fake-only contract tests for the stateless agy adapter."""
import json
import tempfile
import unittest
from pathlib import Path
from cortados_router.provider.agy_lane import AgyAdapter
from cortados_router.provider.vendor_sandbox import LaneError


class AgyVendorLane(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        p = self.home / ".gemini/antigravity-cli/settings.json"
        p.parent.mkdir(parents=True)
        p.write_text('{"trustedWorkspaces":[]}')
        self.binary = self.home / "bin/agy"
        self.binary.parent.mkdir()
        self.binary.write_text('#!/bin/sh\n[ "$1" = --version ] && echo 1.5.22\nexit 0\n')   # answers the version gate
        self.binary.chmod(0o755)
        from cortados_router import agy_isolation as iso
        iso._VERSION_CACHE.clear()
        self.addCleanup(iso._VERSION_CACHE.clear)
        self.inventory = self.home / "inventory"
        self.inventory.write_text("gemini-pro\tGemini Pro\ngemini-pro-orchestrator-high\tOrchestrator\n")
        self.a = AgyAdapter(str(self.binary), home=self.home, inventory_path=self.inventory,
                            cortados_home=self.home / "state")

    def test_malformed_swarm_fails_closed_even_after_prepare(self):
        from unittest.mock import patch
        p = self.home / ".gemini/config/config.json"
        p.parent.mkdir(parents=True)
        for data in ([], {"plugins": []}, {"plugins": {"swarm": None}}):
            p.write_text(json.dumps(data))
            with patch("cortados_router.agy_isolation.prepare"):
                with self.assertRaises(LaneError) as caught:
                    self.a.preflight(workdir=self.home)
            self.assertEqual(caught.exception.kind, "settings-refused")

    def test_unsafe_files_and_binary(self):
        p = self.home / ".gemini/config/projects/default-cli-project.json"
        p.parent.mkdir(parents=True)
        p.symlink_to(self.inventory)
        with self.assertRaises(LaneError) as caught:
            self.a.preflight(workdir=self.home)
        self.assertEqual(caught.exception.kind, "settings-refused")
        self.a.binary = str(self.binary.parent / "(agy)")
        with self.assertRaises(LaneError) as caught:
            self.a.preflight(workdir=self.home)
        self.assertEqual(caught.exception.kind, "binary-missing")

    def test_env_and_inventory_reads_are_bounded(self):
        from cortados_router import agy_isolation as iso
        self.a.cortados_home.mkdir()
        env = self.a.cortados_home / "env"
        env.symlink_to(self.home / "missing")
        with self.assertRaises(LaneError) as caught:
            self.a.env()
        self.assertEqual(caught.exception.kind, "settings-refused")
        self.inventory.write_text(" " * (iso.SETTINGS_MAX_BYTES + 1))
        with self.assertRaises(LaneError) as caught:
            self.a.models()
        self.assertEqual(caught.exception.kind, "settings-refused")

    def test_preflight_and_spec(self):
        self.a.preflight(workdir=self.home)
        s = self.a.sandbox_spec()
        self.assertNotIn(str(self.binary.parent), s.write_subpaths)
        self.assertTrue(s.loopback)
        self.assertEqual(s.exec_literals, ("/usr/bin/security", "/bin/sh"))
        self.assertEqual(self.a.env()["HOME"], str(self.home))

    def test_unsupported_agy_version_is_refused(self):
        self.binary.write_text('#!/bin/sh\n[ "$1" = --version ] && echo 9.9.9\nexit 0\n')
        with self.assertRaisesRegex(LaneError, "agy version") as caught:
            self.a.preflight(workdir=self.home)
        self.assertEqual(caught.exception.kind, "settings-refused")

    def test_swarm_refused(self):
        p = self.home / ".gemini/config/config.json"
        p.parent.mkdir(parents=True)
        p.write_text('{"plugins":{"swarm":{"enabled":true}}}')
        with self.assertRaisesRegex(LaneError, "agy swarm is on"):
            self.a.preflight(workdir=self.home)

    def test_model_ids_exclude_orchestrators(self):
        self.assertEqual(self.a.models(), frozenset({"gemini-pro"}))

    def test_argv_is_one_turn_and_dash_prompt_is_value(self):
        args = self.a.argv("--continue", "gemini-pro", 12, json_schema={"type":"object"})
        self.assertEqual(args[:2], [str(self.binary), "--print=--continue"])
        self.assertEqual(args[args.index("--mode")+1], "plan")
        self.assertEqual(args[args.index("--json-schema")+1], '{"type":"object"}')
        for flag in ("acp", "remote-control", "mic-serve", "mcp", "plugin", "plugins", "update", "install",
                     "--dangerously-skip-permissions", "--remote-agent", "--conversation", "-r", "--resume",
                     "--continue", "-c", "--project", "--new-project", "--prompt-interactive"):
            self.assertNotIn(flag, args)

    def test_prompt_byte_cap(self):
        with self.assertRaises(LaneError) as cm:
            self.a.argv("é"*90001, "gemini-pro", 1)
        self.assertEqual(cm.exception.kind, "too-large")

    def test_success(self):
        out = self.a.parse_output(json.dumps({"status":"SUCCESS", "response":"ok", "num_turns":2,
            "conversation_id":"f8a6d886-206f-4c75-a01f-37a008be6db4",
            "usage":{"input_tokens":12,"output_tokens":3,"thinking_tokens":4}}), "", 0)
        self.assertEqual(out.text, "ok")
        self.assertEqual(out.usage, {"input_tokens":12,"output_tokens":3})
        self.assertEqual(self.a.cleanup_argv(out), [str(self.binary), "conversations", "clean", "--yes", out.vendor_ref])
        self.assertIn("agy multiple turns", self.a.cleanup("", out))

    def test_bad_output_and_errors(self):
        for stdout, stderr, code, kind in [
            ("bad", "", 0, "bad-output"), ("{}", "", 0, "vendor-error"),
            ('{"status":"SUCCESS","response":1}', "", 0, "bad-output"),
            ("", "quota exceeded", 1, "rate-limited"),
            ("", "Please sign in", 1, "not-signed-in"),
            ("", "private secret", 1, "vendor-error")]:
            with self.subTest(kind=kind), self.assertRaises(LaneError) as cm:
                self.a.parse_output(stdout, stderr, code)
            self.assertEqual(cm.exception.kind, kind)
            self.assertNotIn("private secret", str(cm.exception))

    def test_cleanup_refuses_untrusted_id(self):
        from cortados_router.provider.vendor_sandbox import LaneOutput
        self.assertIsNone(self.a.cleanup_argv(LaneOutput("", {}, "../other")))
        self.assertEqual(self.a.cleanup("", None), ["agy conversation kept"])

    def test_dotenv_and_shared_env_refused(self):
        (self.home / ".env").write_text("GEMINI_API_KEY=secret")
        with self.assertRaises(LaneError) as cm:
            self.a.preflight(workdir=self.home)
        self.assertEqual(cm.exception.kind, "forbidden-env")

    def test_missing_settings_and_binary_map_fixed_errors(self):
        (self.home / ".gemini/antigravity-cli/settings.json").unlink()
        with self.assertRaises(LaneError) as cm:
            self.a.preflight(workdir=self.home)
        self.assertEqual(cm.exception.kind, "settings-refused")
        self.a.binary = "agy"
        with self.assertRaises(LaneError) as cm:
            self.a.preflight(workdir=self.home)
        self.assertEqual(cm.exception.kind, "binary-missing")

    def test_shared_env_file_ban(self):
        self.a.cortados_home.mkdir()
        (self.a.cortados_home / "env").write_text("GOOGLE_API_KEY=private")
        with self.assertRaises(LaneError) as cm:
            self.a.preflight(workdir=self.home)
        self.assertEqual(cm.exception.kind, "forbidden-env")

    def test_writable_binary_install_refused(self):
        p = self.home / ".gemini/agy"
        p.write_text("#!/bin/sh\n")
        p.chmod(0o755)
        self.a.binary = str(p)
        with self.assertRaises(LaneError):
            self.a.sandbox_spec()

    def test_old_inventory_format(self):
        self.inventory.write_text("gemini-pro      Gemini Pro\n")
        self.assertEqual(self.a.models(), frozenset({"gemini-pro"}))

    def test_token_types_fail_closed(self):
        for usage in ({"input_tokens": True}, {"output_tokens": -1}, []):
            with self.subTest(usage=usage), self.assertRaises(LaneError) as cm:
                self.a.parse_output(json.dumps({"status":"SUCCESS", "response":"ok", "usage":usage}), "", 0)
            self.assertEqual(cm.exception.kind, "bad-output")

    def test_refusal_patterns(self):
        for text in ("Authentication required", "Please visit the URL to log in", "Please sign in"):
            self.assertTrue(any(p.search(text) and k == "not-signed-in" for p,k in self.a.refusal_patterns()))


# ---- Review R2 (fix round 2) ----
from cortados_router.provider.vendor_sandbox import LaneOutput

UUID = "f8a6d886-206f-4c75-a01f-37a008be6db4"
MENTIONS = ("Authentication required. 429 Too Many Requests: unknown model behind the rate-limit middleware; "
            "quota exceeded; Please sign in; Please visit the URL to log in")


class AgyR2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = Path(self.tmp.name)
        binary = home / "bin/agy"
        binary.parent.mkdir()
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        self.binary = str(binary)
        self.a = AgyAdapter(self.binary, home=home, inventory_path=home / "inv", cortados_home=home / "state")

    def kind(self, *args):
        with self.assertRaises(LaneError) as cm:
            self.a.parse_output(*args)
        return cm.exception.kind

    def test_finding1_answer_mentioning_failures_is_success(self):
        out = self.a.parse_output(json.dumps({"status": "SUCCESS", "response": MENTIONS}), "", 0)
        self.assertEqual(out.text, MENTIONS)

    def test_finding1_failed_turn_never_classified_from_response(self):
        self.assertEqual(self.kind(json.dumps({"status": "ERROR", "response": "quota rate limit"}), "", 1),
                         "vendor-error")
        self.assertEqual(self.kind(json.dumps({"status": "ERROR", "response": MENTIONS}), "", 0), "vendor-error")
        self.assertEqual(self.kind(json.dumps({"status": "RATE_LIMITED", "response": "fine"}), "", 1),
                         "rate-limited")
        self.assertEqual(self.kind("", "quota exceeded", 1), "rate-limited")
        self.assertEqual(self.kind("Authentication required. Please visit the URL to log in:", "", 1),
                         "not-signed-in")

    def test_finding8_conversation_id_from_top_level_json_only(self):
        failed = json.dumps({"conversation_id": UUID, "status": "ERROR"})
        self.assertEqual(self.a.cleanup_argv(None, stdout=failed),
                         [self.binary, "conversations", "clean", "--yes", UUID])
        for stdout in (json.dumps({"status": "ERROR", "response": '{"conversation_id": "%s"}' % UUID}),
                       "conversation_id: " + UUID, json.dumps([{"conversation_id": UUID}]),
                       json.dumps({"conversation_id": UUID.upper()}), "", None):
            with self.subTest(stdout=stdout):
                self.assertIsNone(self.a.cleanup_argv(None, stdout=stdout))

    def test_finding8_parsed_output_still_wins(self):
        self.assertEqual(self.a.cleanup_argv(LaneOutput("", {}, UUID))[-1], UUID)
