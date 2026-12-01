"""Driver contract: no CLI, sandbox or real vendor state."""
import importlib.util
import sys
import types
import unittest
from unittest.mock import Mock, patch

from cortados_router.provider import vendor_lane
from cortados_router.provider.vendor_sandbox import LaneError, RunResult


class Unsupported(Exception):
    pass


class ReplyFormatError(Exception):
    pass


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.bridge = types.ModuleType("cortados_router.provider.text_tools")
        self.bridge.Unsupported, self.bridge.ReplyFormatError = Unsupported, ReplyFormatError
        self.bridge.render_prompt = Mock(return_value="prompt")
        self.bridge.parse_reply = Mock(return_value=([{"type": "text", "text": "ok"}], "end_turn"))
        self.bridge.corrective_prompt = Mock(return_value="corrected")
        self.patch = patch.dict(sys.modules, {"cortados_router.provider.text_tools": self.bridge})
        self.patch.start()
        self.addCleanup(self.patch.stop)
        # Import uses the package attribute when another test imported the real bridge first.
        import cortados_router.provider as package
        self.attr = patch.object(package, "text_tools", self.bridge, create=True)
        self.attr.start()
        self.addCleanup(self.attr.stop)
        self.adapter = Mock()
        self.adapter.max_prompt_bytes = 100
        self.adapter.models.return_value = frozenset({"model"})
        self.output = types.SimpleNamespace(text="reply", usage={"input_tokens": 10, "output_tokens": 2})
        self.adapter.parse_output.return_value = self.output
        self.adapter.cleanup_argv.return_value = None
        self.runner = Mock(return_value=RunResult("out", "", 0, 1, "/fake/work"))
        self.body = {"messages": [{"role": "user", "content": "hi"}]}

    def complete(self, **kwargs):
        return vendor_lane.complete(self.body, self.adapter, "model", timeout_s=60, runner=self.runner, **kwargs)

    def test_adapter_and_runner_exceptions_are_private_lane_errors(self):
        for name in ("preflight", "models", "sandbox_spec", "env", "argv", "parse_output", "refusal_patterns", "runner"):
            with self.subTest(name=name):
                method = self.runner if name == "runner" else getattr(self.adapter, name)
                method.side_effect = RuntimeError("PRIVATE prompt /path")
                with self.assertLogs(vendor_lane.logger, level="WARNING") as logs:
                    with self.assertRaises(LaneError) as caught:
                        self.complete()
                self.assertEqual(caught.exception.kind, "vendor-error")
                self.assertNotIn("PRIVATE", str(logs.output))
                self.assertIn("RuntimeError", str(logs.output))
                method.side_effect = None

    def test_factory_passes_binary_and_restricts_models(self):
        module = types.ModuleType("cortados_router.provider.cursor_lane")
        module.CursorAdapter = Mock(return_value=self.adapter)
        with patch.dict(sys.modules, {"cortados_router.provider.cursor_lane": module}):
            adapter = vendor_lane.adapter_for("cursor", {"binary": "/fake/bin", "models": ["model"]})
            module.CursorAdapter.assert_called_once_with("/fake/bin")
            self.assertEqual(adapter.models(), frozenset({"model"}))
            restricted = vendor_lane.adapter_for("cursor", {"binary": "/fake/bin", "models": ["missing"]})
            with self.assertRaises(LaneError):
                restricted.models()

    def test_success_text(self):
        reply = self.complete()
        self.assertEqual(reply["content"], [{"type": "text", "text": "ok"}])
        self.assertTrue(reply["id"].startswith("msg_"))
        self.assertEqual(reply["usage"], {"input_tokens": 10, "output_tokens": 2})
        self.adapter.preflight.assert_called_once()
        self.adapter.cleanup.assert_called_once_with("/fake/work", self.output)

    def test_175_runner_rechecks_preflight_on_the_real_workdir(self):
        # #175 finding 3: the driver hands the runner adapter.preflight as its before_start hook, so agy's dotenv guard
        # covers the turn's own fresh directory, as agy_lane's contract says; the up-front preflight stays.
        self.complete()
        hook = self.runner.call_args.kwargs["before_start"]
        self.adapter.preflight.assert_called_once_with()
        hook("/real/work")
        self.adapter.preflight.assert_called_with(workdir="/real/work")
        self.assertEqual(self.adapter.preflight.call_count, 2)

    def test_175_cleanup_run_has_no_before_start(self):
        self.adapter.cleanup_argv.return_value = ["/fake/bin", "clean"]
        self.complete()
        self.assertEqual(self.runner.call_count, 2)
        self.assertNotIn("before_start", self.runner.call_args_list[1].kwargs)

    def test_success_tool_call(self):
        blocks = [{"type": "tool_use", "id": "toolu_fake", "name": "Read", "input": {"path": "x"}}]
        self.body.update(tools=[{"name": "Read"}], tool_choice={"type": "any"})
        self.bridge.parse_reply.return_value = blocks, "tool_use"
        reply = self.complete()
        self.assertEqual(reply["stop_reason"], "tool_use")
        self.bridge.parse_reply.assert_called_once_with("reply", self.body["tools"], self.body["tool_choice"])

    def test_corrective_retry_and_usage_sum(self):
        self.bridge.parse_reply.side_effect = [ReplyFormatError("format"), ([{"type": "text", "text": "ok"}], "end_turn")]
        reply = self.complete()
        self.assertEqual(reply["usage"], {"input_tokens": 20, "output_tokens": 4})
        self.assertEqual(self.runner.call_count, 2)
        self.assertEqual(self.adapter.cleanup.call_count, 2)
        self.assertEqual(self.adapter.argv.call_args_list[1].args[0], "corrected")

    def test_second_bad_reply_fails(self):
        self.bridge.parse_reply.side_effect = ReplyFormatError("format")
        with self.assertRaises(LaneError) as caught:
            self.complete()
        self.assertEqual(caught.exception.kind, "bad-output")
        self.assertEqual(self.adapter.cleanup.call_count, 2)

    def test_lane_error_passes_through(self):
        self.adapter.preflight.side_effect = LaneError("not-signed-in")
        with self.assertRaises(LaneError) as caught:
            self.complete()
        self.assertEqual(caught.exception.kind, "not-signed-in")
        self.runner.assert_not_called()

    def test_model_unavailable_never_runs(self):
        self.adapter.models.return_value = frozenset()
        with self.assertRaises(LaneError) as caught:
            self.complete()
        self.assertEqual(caught.exception.kind, "model-unavailable")
        self.runner.assert_not_called()

    def test_too_large_counts_utf8(self):
        self.bridge.render_prompt.return_value = "é" * 51
        with self.assertRaises(LaneError) as caught:
            self.complete()
        self.assertEqual(caught.exception.kind, "too-large")
        self.runner.assert_not_called()

    def test_unsupported(self):
        self.bridge.render_prompt.side_effect = Unsupported("image")
        with self.assertRaises(LaneError) as caught:
            self.complete()
        self.assertEqual(caught.exception.kind, "unsupported")
        self.runner.assert_not_called()

    def test_cleanup_when_output_parse_fails(self):
        self.adapter.parse_output.side_effect = LaneError("vendor-error")
        with self.assertRaises(LaneError):
            self.complete()
        self.adapter.cleanup.assert_called_once_with("/fake/work", None)

    def test_cleanup_when_reply_parser_crashes(self):
        self.bridge.parse_reply.side_effect = RuntimeError("fake")
        with self.assertRaises(LaneError) as caught:
            self.complete()
        self.assertEqual(caught.exception.kind, "vendor-error")
        self.adapter.cleanup.assert_called_once()

    def test_cleanup_error_never_hides_success(self):
        self.adapter.cleanup.side_effect = RuntimeError("fake")
        self.assertEqual(self.complete()["stop_reason"], "end_turn")

    def test_cleanup_argv_same_sandbox_short_timeout(self):
        self.adapter.cleanup_argv.return_value = ["/fake/bin", "clean"]
        self.complete()
        self.assertEqual(self.runner.call_count, 2)
        self.assertEqual(self.runner.call_args.args, (["/fake/bin", "clean"],))
        self.assertEqual(self.runner.call_args.kwargs["timeout_s"], 30)

    def test_cleanup_argv_error_ignored(self):
        self.adapter.cleanup_argv.return_value = ["/fake/bin", "clean"]
        self.runner.side_effect = [RunResult("out", "", 0, 1, "/fake/work"), LaneError("timeout")]
        self.assertEqual(self.complete()["stop_reason"], "end_turn")

    def test_corrective_prompt_size_rechecked(self):
        self.bridge.parse_reply.side_effect = ReplyFormatError("format")
        self.bridge.corrective_prompt.return_value = "x" * 101
        with self.assertRaises(LaneError) as caught:
            self.complete()
        self.assertEqual(caught.exception.kind, "too-large")
        self.assertEqual(self.runner.call_count, 1)


@unittest.skipUnless(importlib.util.find_spec("cortados_router.provider.text_tools"), "text_tools not merged yet")
class IntegratedBridgeTests(unittest.TestCase):
    def test_real_reply_grammar(self):
        from cortados_router.provider import text_tools
        blocks, stop = text_tools.parse_reply('{"text":"ok","tool_calls":[]}', [], None)
        self.assertEqual(stop, "end_turn")
        self.assertEqual(blocks, [{"type": "text", "text": "ok"}])


# ---- Review R2 (fix round 2) ----
class DriverR2Tests(unittest.TestCase):
    def setUp(self):
        from cortados_router.provider import text_tools
        self.tt = text_tools
        self.adapter = Mock()
        self.adapter.max_prompt_bytes = 10_000
        self.adapter.models.return_value = frozenset({"model"})
        self.output = types.SimpleNamespace(text='{"text":"ok","tool_calls":[]}',
                                            usage={"input_tokens": 1, "output_tokens": 1})
        self.adapter.parse_output.return_value = self.output
        self.adapter.cleanup_argv.return_value = None
        self.body = {"messages": [{"role": "user", "content": "hi"}]}
        self.now = [1000.0]
        self.clock = types.SimpleNamespace(monotonic=lambda: self.now[0])

    def complete(self, runner, timeout_s=100):
        with patch.object(vendor_lane, "time", self.clock, create=True):
            return vendor_lane.complete(self.body, self.adapter, "model", timeout_s=timeout_s, runner=runner)

    def test_finding5_size_check_on_unencodable_prompt_is_unsupported(self):
        with patch.object(self.tt, "render_prompt", return_value="a\ud800"):
            with self.assertRaises(LaneError) as cm:
                self.complete(Mock())
        self.assertEqual(cm.exception.kind, "unsupported")

    def test_finding7_retry_gets_only_the_remaining_time(self):
        def run(argv, **kw):
            self.now[0] += 40
            return RunResult("out", "", 0, 40, "/fake/work")
        runner = Mock(side_effect=run)
        bad = types.SimpleNamespace(text="not json", usage={})
        self.adapter.parse_output.side_effect = [bad, self.output]
        self.complete(runner)
        first, second = (c.kwargs["timeout_s"] for c in runner.call_args_list)
        self.assertEqual(first, 100)
        self.assertLessEqual(second, 60)
        self.assertLessEqual(self.adapter.argv.call_args_list[1].args[2], 60)

    def test_finding7_retry_skipped_when_under_30s_left(self):
        def run(argv, **kw):
            self.now[0] += 80
            return RunResult("out", "", 0, 80, "/fake/work")
        runner = Mock(side_effect=run)
        self.output.text = "not json"
        with self.assertRaises(LaneError) as cm:
            self.complete(runner)
        self.assertEqual(cm.exception.kind, "bad-output")
        self.assertEqual(runner.call_count, 1)

    def test_finding8_failed_run_still_cleaned(self):
        err = LaneError("timeout")
        err.workdir = "/fake/work"
        with self.assertRaises(LaneError):
            self.complete(Mock(side_effect=err))
        self.adapter.cleanup.assert_called_once_with("/fake/work", None)

    def test_finding8_failed_parse_cleans_from_stdout(self):
        self.adapter.parse_output.side_effect = LaneError("vendor-error")
        self.adapter.cleanup_argv.return_value = ["/fake/bin", "clean"]
        runner = Mock(return_value=RunResult('{"conversation_id":"x"}', "", 1, 1, "/fake/work"))
        with self.assertRaises(LaneError):
            self.complete(runner)
        self.adapter.cleanup_argv.assert_called_once_with(None, stdout='{"conversation_id":"x"}')
        self.assertEqual(runner.call_count, 2)
