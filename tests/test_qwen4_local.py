"""#183: committed example is a runnable local catalog, with no live configuration."""
import json
import os
import random
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from cortados_router.provider import local_lane, routing, sensitive_notice, server
from cortados_router import local_backend, local_gate
from tests import test_local_gate, test_provider_local, test_provider_local_auto
from tests.test_provider_local import FakeOllama
from tests.provider_fakes import setUpModule, tearDownModule  # noqa: F401  (FAKE_* reach the fake CLIs, #106)

QWEN4, HERETIC = "qwen4-35b-64k:latest", "Qwen27b_heretic:latest"


def qwen4_config(directory, base_url, **ollama):
    """The committed example's Pro models on a fake node, at the path the local harnesses already point the provider to."""
    config = json.loads((Path(__file__).resolve().parents[1] / "tables/resources.example.json").read_text())
    block = config["nodes"][-1]["ollama"]
    for key in ("token_file_env", "base_url_env", "sensitive"):
        block.pop(key)
    block.update(base_url=base_url, **ollama)
    path = Path(directory) / "resources.json"
    path.write_text(json.dumps(config))
    return str(path)


class Qwen4CatalogTests(unittest.TestCase):
    def test_example_pins_auto_and_sensitive(self):
        config = json.loads((Path(__file__).resolve().parents[1] / "tables/resources.example.json").read_text())
        block = config["nodes"][-1]["ollama"]
        block.pop("token_file_env")
        block.pop("base_url_env")
        block["base_url"] = "http://127.0.0.1:11435"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "resources.json"
            path.write_text(json.dumps(config))
            with patch.dict(os.environ, {local_lane.CONFIG_ENV: str(path)}):
                # routing.choose_pinned strips sub/ before local_lane.find.
                pin = "sub/qwen4-35b"
                node, model = local_lane.find(pin.removeprefix("sub/"))
                self.assertEqual(model["id"], "qwen4-35b-64k:latest")
                self.assertEqual(node["auto_route"]["model"], model)
                self.assertEqual(node["auto_route"]["bands"], ["R0"])
                self.assertEqual(node["sensitive"]["model"]["id"], "Qwen27b_heretic:latest")
                self.assertFalse(node["index_route"])
                self.assertEqual(model["context_length"], 65536)
                for asked, expected in [("low", "low"), ("medium", "low"), ("high", "high"), ("xhigh", "xhigh")]:
                    body = local_lane._node_body({"max_tokens": 20, "output_config": {"effort": asked}}, model)
                    self.assertNotIn("thinking", body)
                    self.assertEqual(body["output_config"]["effort"], expected)
                default = local_lane._node_body({"max_tokens": 4096}, model)
                self.assertNotIn("thinking", default)
                self.assertEqual(default["output_config"], {"effort": "low"})
                off = local_lane._node_body({"thinking": {"type": "disabled"}}, model)
                self.assertEqual(off["thinking"], {"type": "disabled"})
                heretic = local_lane._node_body({}, node["sensitive"]["model"])
                self.assertEqual(heretic["thinking"], {"type": "disabled"})
                body = local_lane._node_body({"thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}}, model)
                self.assertEqual(body["thinking"]["type"], "adaptive")
                self.assertEqual(body["output_config"]["effort"], "high")
        backend = local_backend.check({"backend": "ollama", "upstream": "http://127.0.0.1:11434"})
        self.assertEqual(backend["backend"], "ollama")
        self.assertIsNone(backend["governor"])


# What Claude Code sends: 32000 max_tokens, adaptive thinking and an effort meant for the cloud model it asked for.
CLAUDE_CODE = {"max_tokens": 32000, "thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}}


def code_text(chars):
    """Tool output of a given size, shaped like the source files Claude Code reads."""
    line = "    def read_value(self, key: str) -> int:\n        return self.values.get(key, 0)  # the default\n"
    return (line * (chars // len(line) + 1))[:chars]


def tool_request(chars, **extra):
    return {"model": QWEN4, "max_tokens": 32000, "system": "You are a coding agent.",
            "tools": [{"name": "Read", "description": "Read a file",
                       "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}}],
            "messages": [{"role": "user", "content": "read the file"},
                         {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read",
                                                            "input": {"path": "a.py"}}]},
                         {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                                       "content": code_text(chars)}]}], **extra}


class ContextCeilingTests(test_local_gate.GateHarness):
    """Fix 1: Ollama's /v1/messages silently drops old messages over num_ctx, so the gate refuses them first."""
    CONTEXT = 65536

    def setUp(self):
        super().setUp()
        FakeOllama.tags = [QWEN4, HERETIC]
        self.gate.backend = local_backend.check({"backend": "ollama", "ollama": {"models": {
            QWEN4: {"context_tokens": self.CONTEXT}, HERETIC: {"context_tokens": 65536}}}})

    def send(self, body):
        code, raw = self.call("/v1/messages", body, {"authorization": "Bearer " + test_local_gate.TOKEN})
        return code, json.loads(raw)

    def test_over_context_prompt_is_the_never_fits_413_and_reaches_nothing(self):
        for chars in (300_000, 1_000_000):
            code, got = self.send(tool_request(chars))
            self.assertEqual((code, got["error"]["type"]), (413, "request_too_large"))
            self.assertTrue(got["error"]["message"].startswith(local_lane.GATE_TOO_LARGE))   # the provider reroutes it
        self.assertEqual(FakeOllama.seen, [])

    def test_typical_120k_character_tool_request_is_served_with_max_tokens_lowered(self):
        code, _ = self.send(tool_request(120_000))
        self.assertEqual(code, 200)
        sent = FakeOllama.seen[0][1]
        self.assertLess(sent["max_tokens"], 32000)
        self.assertGreaterEqual(sent["max_tokens"], local_backend.MIN_ANSWER_TOKENS)
        self.assertEqual(sent, {**tool_request(120_000), "max_tokens": sent["max_tokens"]})   # nothing else changes

    def test_request_with_room_is_relayed_unchanged(self):
        for body in (tool_request(51_000), tool_request(1_000, max_tokens=20)):
            FakeOllama.seen.clear()
            self.assertEqual(self.send(body)[0], 200)
            self.assertEqual(FakeOllama.seen[0][1], body)

    def test_less_than_the_minimum_answer_room_is_refused_whatever_max_tokens_asks(self):
        size = local_backend.estimate_tokens(tool_request(60_000))
        self.gate.backend["contexts"][QWEN4] = size + local_backend.MIN_ANSWER_TOKENS
        self.assertEqual(self.send(tool_request(60_000))[0], 200)
        self.assertEqual(FakeOllama.seen[0][1]["max_tokens"], local_backend.MIN_ANSWER_TOKENS)
        self.gate.backend["contexts"][QWEN4] -= 1
        self.assertEqual(self.send(tool_request(60_000))[0], 413)
        self.assertEqual(self.send(tool_request(60_000, max_tokens=20))[0], 413)

    def test_the_limit_is_configuration(self):
        self.assertEqual(self.send(tool_request(250_000))[0], 413)
        self.gate.backend = local_backend.check({"backend": "ollama", "ollama": {"models": {
            QWEN4: {"context_tokens": 131072}}}})
        self.assertEqual(self.send(tool_request(250_000))[0], 200)

    def test_a_model_without_a_configured_limit_is_refused_once_limits_are_configured(self):
        self.assertEqual(self.send({**tool_request(10), "model": "phi:latest"})[0], 404)
        self.assertEqual(FakeOllama.seen, [])

    def test_tag_spelling_is_ollamas(self):
        self.assertEqual(self.send({**tool_request(1_000_000), "model": "QWEN4-35b-64k"})[0], 413)

    def test_dense_text_counts_for_more_than_prose(self):
        def tokens(text):
            return local_backend.estimate_tokens({"messages": [{"role": "user", "content": text}]})
        self.assertGreaterEqual(tokens("7" * 50_000), 50_000)                   # Qwen: one token per digit
        self.assertGreaterEqual(tokens("中" * 50_000), 50_000)
        self.assertGreater(tokens("3fA9" * 12_500), 1.5 * tokens("word " * 10_000))

    # Review round 4, finding 1: adverse input. The expected limits come from the worst case of a byte-level BPE
    # tokenizer (Qwen's): its base vocabulary has a token per byte value and merges only join tokens, so a string never
    # takes more tokens than its UTF-8 bytes. The texts below are all non-ASCII, so that worst case is exactly
    # len(text.encode()); the test never asks the estimator what to expect.
    @staticmethod
    def adverse_texts():
        rnd = random.Random(183)
        return {
            "U+10FFFF": "\U0010ffff" * 40_000,                     # the review's example: 4 bytes each
            "4-byte just over the room": "\U0010ffff" * 15_500,  # 62,000 bytes > 65,536 - 4,096; old estimate ~21K
            "emoji ZWJ": "\U0001F468‍\U0001F469‍\U0001F467" * 3_000,
            "CJK": "".join(chr(rnd.randrange(0x4E00, 0x9FFF)) for _ in range(25_000)),
            "binary-looking": "".join(chr(rnd.randrange(0x80, 0x800)) for _ in range(40_000)),
            "astral random": "".join(chr(rnd.randrange(0x10000, 0x10FFFF)) for _ in range(20_000)),
            "small emoji": "\U0001F600" * 3_000,
        }

    def test_adverse_text_is_never_admitted_past_its_worst_case(self):
        served = refused = 0
        for name, text in self.adverse_texts().items():
            with self.subTest(name):
                worst = len(text.encode("utf-8"))
                body = {"model": QWEN4, "max_tokens": 32000, "messages": [{"role": "user", "content": text}]}
                FakeOllama.seen.clear()
                code, got = self.send(body)
                if worst > self.CONTEXT - local_backend.MIN_ANSWER_TOKENS:
                    self.assertEqual((code, got["error"]["type"]), (413, "request_too_large"))
                    self.assertEqual(FakeOllama.seen, [])
                    refused += 1
                else:
                    self.assertEqual(code, 200)
                    sent = FakeOllama.seen[0][1]
                    self.assertLessEqual(worst + sent["max_tokens"], self.CONTEXT)    # no silent truncation
                    self.assertGreaterEqual(sent["max_tokens"], local_backend.MIN_ANSWER_TOKENS)
                    served += 1
        self.assertGreater(served, 0)
        self.assertGreater(refused, 0)

    def test_the_reviews_example_is_refused(self):
        body = {"model": QWEN4, "max_tokens": 32000, "messages": [{"role": "user", "content": "\U0010ffff" * 40_000}]}
        self.assertEqual(self.send(body)[0], 413)
        self.assertEqual(FakeOllama.seen, [])

    def test_ordinary_text_keeps_its_room(self):
        # ASCII prose and code are counted as before (3 bytes a token, already 15-45% high): no room is lost.
        prose = ("The router scores each request, then picks the cheapest capable route. " * 2_000)[:140_000]

        def tokens(text):                       # the text's own share, the request's structure taken off
            body = {"messages": [{"role": "user", "content": text}]}
            return local_backend.estimate_tokens(body) - local_backend.estimate_tokens({**body, "messages": [
                {"role": "user", "content": ""}]})
        for text in (prose, code_text(140_000)):
            self.assertLessEqual(tokens(text), -(-len(text) // 3))
        # Typographic punctuation in English costs only its own bytes: an em dash 3 tokens, not 1.
        dashed = prose.replace(". ", "\u2014 ", 50)
        self.assertLessEqual(tokens(dashed), -(-len(prose) // 3) + 3 * 50)
        self.assertEqual(self.send({**tool_request(140_000), "max_tokens": 4096})[0], 200)

    # Review round 5, finding 2: letter-dense ASCII. Each generator below was measured with Qwen4-35B-A3B's own
    # tokenizer.json (byte-level BPE, its pre-tokenizer pattern; 180 KB samples from these generators, seed 183):
    # bytes per real token. The expectations come from those measured counts, never from the estimator.
    MEASURED_BYTES_PER_TOKEN = {
        "lower-case letters, no spaces": 1.89,
        "random 5-letter words": 2.11,
        "random 5-letter words, one per line": 1.57,
        "random mixed-case letters": 1.54,
        "random CamelCase": 1.61,
        "base64": 1.36,
        "UTF-16 text read as bytes": 1.00,
    }

    @staticmethod
    def dense_text(kind, size):
        import base64
        import string
        rnd = random.Random(183)
        low = string.ascii_lowercase

        def words(sep):
            return sep.join("".join(rnd.choice(low) for _ in range(5)) for _ in range(size // 6 + 1))[:size]
        return {
            "lower-case letters, no spaces": lambda: "".join(rnd.choice(low) for _ in range(size)),
            "random 5-letter words": lambda: words(" "),
            "random 5-letter words, one per line": lambda: words("\n"),
            "random mixed-case letters": lambda: "".join(rnd.choice(string.ascii_letters) for _ in range(size)),
            "random CamelCase": lambda: "".join(rnd.choice(string.ascii_uppercase) + "".join(
                rnd.choice(low) for _ in range(4)) for _ in range(size // 5 + 1))[:size],
            "base64": lambda: base64.b64encode(rnd.randbytes(size)).decode()[:size],
            "UTF-16 text read as bytes": lambda: "".join("\x00" + c for c in code_text(size // 2))[:size],
        }[kind]()

    def test_the_reviews_letter_dense_cases_are_refused(self):
        # 180,000 bytes of random lower case without spaces, and of random 5-letter words: measured at about 95K and
        # 85K real tokens, far over the 65,536-token context. Before the fix both were estimated at 60,524 and served.
        for kind in ("lower-case letters, no spaces", "random 5-letter words"):
            with self.subTest(kind):
                text = self.dense_text(kind, 180_000)
                self.assertEqual(len(text), 180_000)
                FakeOllama.seen.clear()
                code, got = self.send({"model": QWEN4, "max_tokens": 32000,
                                       "messages": [{"role": "user", "content": text}]})
                self.assertEqual((code, got["error"]["type"]), (413, "request_too_large"))
                self.assertEqual(FakeOllama.seen, [])

    def test_letter_dense_text_is_never_admitted_past_its_measured_cost(self):
        room = self.CONTEXT - local_backend.MIN_ANSWER_TOKENS
        served = refused = 0
        for kind, rate in self.MEASURED_BYTES_PER_TOKEN.items():
            for size in (20_000, 60_000, 90_000, 115_000, 130_000, 150_000):
                with self.subTest(kind=kind, size=size):
                    text = self.dense_text(kind, size)
                    real = len(text) / rate                     # the measured cost of this text
                    FakeOllama.seen.clear()
                    code, got = self.send({"model": QWEN4, "max_tokens": 32000,
                                           "messages": [{"role": "user", "content": text}]})
                    if real > room:
                        self.assertEqual(code, 413, kind)
                        self.assertEqual(FakeOllama.seen, [])
                    if code == 200:
                        sent = FakeOllama.seen[0][1]
                        self.assertLessEqual(real + sent["max_tokens"], self.CONTEXT)    # no silent truncation
                        served += 1
                    else:
                        self.assertEqual(code, 413)
                        refused += 1
        self.assertGreater(served, 0)
        self.assertGreater(refused, 0)

    def test_mixed_ascii_and_non_ascii_is_held_to_the_byte_bound(self):
        # Review round 5, finding 6 (a): 2 KB of CJK inside ASCII. The ASCII is digits, which Qwen's pre-tokenizer
        # always splits one per token, so the true worst case of the whole text is known exactly: one token per digit
        # plus one per non-ASCII byte. Interleaved and in one block, under and over the room.
        cjk = "".join(chr(0x4E00 + (i * 7919) % 20000) for i in range(683))       # 2,049 bytes
        room = self.CONTEXT - local_backend.MIN_ANSWER_TOKENS
        for digits in (55_000, 60_000):
            ascii_part = "".join(str(i % 10) for i in range(digits))
            for name, text in (("block", ascii_part[:30_000] + cjk + ascii_part[30_000:]),
                               ("interleaved", "".join(a + b for a, b in zip(ascii_part, cjk)) + ascii_part[683:])):
                with self.subTest(digits=digits, layout=name):
                    worst = digits + len(cjk.encode("utf-8"))
                    FakeOllama.seen.clear()
                    code, got = self.send({"model": QWEN4, "max_tokens": 32000,
                                           "messages": [{"role": "user", "content": text}]})
                    if worst > room:
                        self.assertEqual((code, got["error"]["type"]), (413, "request_too_large"))
                        self.assertEqual(FakeOllama.seen, [])
                    else:
                        self.assertEqual(code, 200)
                        self.assertLessEqual(worst + FakeOllama.seen[0][1]["max_tokens"], self.CONTEXT)

    def test_unsupported_content_is_the_400_even_for_a_model_without_a_limit(self):
        # Review round 5, finding 7: a content refusal is answered before the context ceiling is looked at, so content
        # the model cannot read is the 400 `unsupported` whatever the tag (an unknown one would be the 404). Today only
        # a vllm-mlx node checks content and only an Ollama node has the ceiling, so the check is made to refuse here.
        with patch.object(local_gate.GateHandler, "_content", lambda handler, body: ("an image", None)):
            for model in ("phi:latest", QWEN4):
                with self.subTest(model=model):
                    code, got = self.send({**tool_request(10), "model": model})
                    self.assertEqual((code, got["error"]["type"]), (400, "invalid_request_error"))
                    self.assertTrue(got["error"]["message"].startswith(local_gate.UNSUPPORTED_MESSAGE))
        self.assertEqual(FakeOllama.seen, [])

    def test_bad_limits_refuse_to_start(self):
        for section in ([], {}, {"models": {}}, {"models": {QWEN4: {}}}, {"models": {QWEN4: {"context_tokens": True}}},
                        {"models": {QWEN4: {"context_tokens": 4096}}}, {"models": {QWEN4: 65536}},
                        {"models": {QWEN4: {"context_tokens": 65536, "num_ctx": 1}}}):
            with self.subTest(section), self.assertRaises(local_backend.BackendConfigError):
                local_backend.check({"backend": "ollama", "ollama": section})


class FailClosedContextTests(test_local_gate.GateHarness):
    """#183 review: an Ollama gate with no configured context limit for a model refuses that model's requests (Ollama
    would truncate an oversized prompt silently); health checks (GET /api/tags) keep working; vllm-mlx is unchanged."""

    def setUp(self):
        super().setUp()
        FakeOllama.tags = [QWEN4, HERETIC]

    def send(self, body):
        code, raw = self.call("/v1/messages", body, {"authorization": "Bearer " + test_local_gate.TOKEN})
        return code, json.loads(raw)

    def tags(self):
        return self.call("/api/tags", headers={"authorization": "Bearer " + test_local_gate.TOKEN})

    def test_no_section_refuses_every_model_request_naming_the_setting(self):
        self.gate.backend = local_backend.check({"backend": "ollama"})
        for model in (QWEN4, HERETIC):
            code, got = self.send({**tool_request(10), "model": model})
            self.assertEqual((code, got["error"]["type"]), (404, "not_found_error"))
            self.assertIn("ollama.models", got["error"]["message"])
            self.assertIn("context_tokens", got["error"]["message"])
        self.assertEqual(FakeOllama.seen, [])
        code, raw = self.tags()
        self.assertEqual(code, 200)
        self.assertIn(QWEN4, raw)

    def test_no_config_file_is_the_same_as_no_section(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {}, clear=False):
            os.environ.pop(local_backend.CONFIG_ENV, None)
            with patch.object(local_backend, "DEFAULT_CONFIG", os.path.join(d, "absent.json")):
                self.gate.backend = local_backend.load()
        self.assertEqual(self.send(tool_request(10))[0], 404)
        self.assertEqual(FakeOllama.seen, [])
        self.assertEqual(self.tags()[0], 200)

    def test_section_without_the_requested_model_refuses_only_that_model(self):
        self.gate.backend = local_backend.check({"backend": "ollama", "ollama": {"models": {
            QWEN4: {"context_tokens": 65536}}}})
        code, got = self.send({**tool_request(10), "model": HERETIC})
        self.assertEqual((code, got["error"]["type"]), (404, "not_found_error"))
        self.assertIn("context_tokens", got["error"]["message"])
        self.assertEqual(FakeOllama.seen, [])
        self.assertEqual(self.send(tool_request(10))[0], 200)                  # the configured model is still served
        self.assertEqual(FakeOllama.seen[0][1], tool_request(10))
        self.assertEqual(self.tags()[0], 200)

    def test_startup_warning_only_when_an_ollama_node_has_no_section(self):
        self.assertIsNotNone(local_backend.missing_contexts_warning(local_backend.check({"backend": "ollama"})))
        self.assertIsNone(local_backend.missing_contexts_warning(local_backend.check(
            {"backend": "ollama", "ollama": {"models": {QWEN4: {"context_tokens": 65536}}}})))
        for other in ({"backend": "vllm-mlx", "contexts": None}, {"backend": "strata"}):
            self.assertIsNone(local_backend.missing_contexts_warning(other))

    def test_gate_logs_the_warning_at_startup(self):
        class Stub:
            def __init__(self, *a, **kw):
                pass

            def serve_forever(self):
                raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "local-backend.json")
            Path(cfg).write_text(json.dumps({"backend": "ollama"}))
            argv = ["--listen", "127.0.0.1", "--token-file", test_local_gate.token_file(d), "--no-studio-gate",
                    "--backend-config", cfg]
            with patch.object(test_local_gate.local_gate, "GateServer", Stub), \
                    self.assertLogs(test_local_gate.local_gate.logger, "WARNING") as logs:
                self.assertEqual(test_local_gate.local_gate.main(argv), 0)
        self.assertTrue(any(local_backend.MISSING_CONTEXT in line for line in logs.output))

    def test_vllm_mlx_is_not_checked_here(self):
        cfg = {"backend": "vllm-mlx", "contexts": None}
        self.assertEqual(local_backend.fit_context(cfg, b"{}", {"model": "anything"}), (b"{}", None))


class SensitiveNeverQwen4Tests(test_provider_local_auto.AutoLocalBase):
    """Fix 2: Heretic missing from the node, Qwen4 available, an R0 request auto_route would take."""

    def setUp(self):
        super().setUp()
        keywords = Path(self.dir) / "keywords.txt"
        keywords.write_text("zebrafish\n")
        os.environ[local_lane.CONFIG_ENV] = qwen4_config(
            self.dir, "http://127.0.0.1:9", index_route=True,
            sensitive={"model": "qwen-27b", "keywords_file": str(keywords), "refusal_fallback": True})
        self.tags = {QWEN4}

    def test_sensitive_request_goes_to_the_cloud_with_the_notice(self):
        for text, local in (("list the files", "sensitive"), ("list the zebrafish files", None),
                            ("list the zebrafish files", "prefer")):
            with self.subTest(text=text, local=local):
                r = self.choose(test_provider_local_auto.body(text), local=local)
                self.assertS1Route(r)
                self.assertIn(sensitive_notice.ROUTE_KEY, r)

    def test_ordinary_request_still_runs_on_qwen4(self):
        self.assertEqual(self.choose()["model"], QWEN4)


class LowThinkingTests(test_provider_local.LocalHarness):
    """Fix 3, through the provider to the (fake) node, in the shape Claude Code really sends."""

    def setUp(self):
        super().setUp()
        FakeOllama.tags = [QWEN4, HERETIC]
        qwen4_config(self.scratch, f"http://127.0.0.1:{self.ollama.server_port}")
        select = patch.object(routing.execution_routing, "select", lambda core_, **kw: json.loads(json.dumps(
            test_provider_local_auto.S1_ROUTE)))
        select.start()
        self.addCleanup(select.stop)
        routing._auto_down.clear()

    def sent(self, model, **extra):
        self.post({"model": model, "messages": [{"role": "user", "content": "hi"}], **CLAUDE_CODE, **extra})
        return FakeOllama.seen[-1][1]

    def test_automatic_turn_runs_at_low_whatever_the_client_asked(self):
        for extra in ({}, {"thinking": {"type": "enabled", "budget_tokens": 8000}}, {"output_config": {"effort": "xhigh"}}):
            got = self.sent("cortados", **extra)
            self.assertEqual(got["model"], QWEN4)
            self.assertNotIn("thinking", got)                       # "enabled" is always high on Ollama
            self.assertEqual(got["output_config"], {"effort": "low"})

    def test_automatic_turn_with_thinking_disabled_stays_off(self):
        self.assertEqual(self.sent("cortados", thinking={"type": "disabled"})["thinking"], {"type": "disabled"})

    def test_later_sensitive_turn_keeps_qwen4_but_removes_shell(self):
        from cortados_router.provider import effect_boundary
        self.reg.local_recheck = lambda body, route: (True, "admitted")
        first = {"model": "cortados", "max_tokens": 4096,
                 "tools": [{"name": name, "input_schema": {"type": "object"}}
                           for name in ("Read", "Bash")],
                 "messages": [{"role": "user", "content": "list files"}]}
        FakeOllama.reply = [{"type": "tool_use", "id": "toolu_read", "name": "Read",
                             "input": {"file_path": "/tmp/example.txt"}}], "tool_use"
        headers = {effect_boundary.HOOK_HEADER: "1"}
        got = self.post(first, headers=headers)
        self.assertIn("Bash", [t["name"] for t in FakeOllama.seen[-1][1]["tools"]])
        follow = {**first, "messages": first["messages"] + [
            {"role": "assistant", "content": got["content"]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": got["content"][0]["id"],
                                          "content": "continue privately"}]}]}
        FakeOllama.reply = [{"type": "text", "text": "done"}], "end_turn"
        self.post(follow, headers={**headers, "x-cortados-local": "sensitive"})
        sent = FakeOllama.seen[-1][1]
        self.assertEqual(sent["model"], QWEN4)
        self.assertEqual([t["name"] for t in sent["tools"]], ["Read"])
        self.assertEqual(len(self.reg.sessions), 1)
        # An admission failure must not move this newly sensitive history to cloud.
        import urllib.error
        self.reg.local_recheck = lambda body, route: (False, "scorer unavailable")
        follow["messages"] += [{"role": "assistant", "content": [{"type": "text", "text": "done"}]},
                               {"role": "user", "content": "continue"}]
        count = len(FakeOllama.seen)
        with patch.object(self.reg, "router", side_effect=AssertionError("must not reroute")) as router:
            with self.assertRaises(urllib.error.HTTPError) as refused:
                self.post(follow, headers={**headers, "x-cortados-local": "sensitive"})
            self.assertEqual(refused.exception.code, 400)
            router.assert_not_called()
        self.assertEqual(len(FakeOllama.seen), count)

    def three_turns(self):
        """Review round 4, finding 2: an ordinary local conversation (turn 1), a sensitive-marked turn 2, then the
        unmarked turn 3's body and headers."""
        from cortados_router.provider import effect_boundary
        self.reg.local_recheck = lambda body, route: (True, "admitted")
        headers = {effect_boundary.HOOK_HEADER: "1"}
        first = {"model": "cortados", "max_tokens": 4096,
                 "tools": [{"name": name, "input_schema": {"type": "object"}} for name in ("Read", "Bash")],
                 "messages": [{"role": "user", "content": "list files"}]}
        FakeOllama.reply = [{"type": "tool_use", "id": "toolu_read", "name": "Read",
                             "input": {"file_path": "/tmp/example.txt"}}], "tool_use"
        got = self.post(first, headers=headers)
        self.assertIn("Bash", [t["name"] for t in FakeOllama.seen[-1][1]["tools"]])
        second = {**first, "messages": first["messages"] + [
            {"role": "assistant", "content": got["content"]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": got["content"][0]["id"],
                                          "content": "now the private part"}]}]}
        FakeOllama.reply = [{"type": "text", "text": "two"}], "end_turn"
        got = self.post(second, headers={**headers, "x-cortados-local": "sensitive"})
        self.assertEqual([t["name"] for t in FakeOllama.seen[-1][1]["tools"]], ["Read"])
        third = {**second, "messages": second["messages"] + [
            {"role": "assistant", "content": got["content"]}, {"role": "user", "content": "continue"}]}
        self.assertEqual(len(self.reg.sessions), 1)
        return third, headers                                       # no x-cortados-local on turn 3

    def test_unmarked_turn_after_a_sensitive_one_is_never_rerouted(self):
        import urllib.error
        third, headers = self.three_turns()
        self.reg.local_recheck = lambda body, route: (False, "scorer unavailable")
        count = len(FakeOllama.seen)
        with patch.object(self.reg, "router", side_effect=AssertionError("must not reroute")) as router:
            with self.assertRaises(urllib.error.HTTPError) as refused:
                self.post(third, headers=headers)
            self.assertEqual(refused.exception.code, 400)
            router.assert_not_called()
        self.assertEqual(len(FakeOllama.seen), count)               # nothing reached the node either
        self.assertEqual(len(self.reg.sessions), 1)                 # the local binding and its history are kept

    def test_unmarked_turn_after_a_sensitive_one_keeps_the_sensitive_profile(self):
        third, headers = self.three_turns()
        FakeOllama.reply = [{"type": "text", "text": "three"}], "end_turn"
        self.post(third, headers=headers)
        sent = FakeOllama.seen[-1][1]
        self.assertEqual(sent["model"], QWEN4)
        self.assertEqual([t["name"] for t in sent["tools"]], ["Read"])   # still no shell

    def test_pin_keeps_the_clients_choice(self):
        got = self.sent("sub/qwen4-35b")
        self.assertEqual((got["thinking"], got["output_config"]), ({"type": "adaptive"}, {"effort": "high"}))


class ConversationTaintTests(test_provider_local.LocalHarness):
    """Review round 5: once any turn of a local conversation is marked sensitive, no later path takes its history off
    the machine (findings 1, 6 b-d). Every cloud backend factory is a tripwire."""
    KEYWORD = "zebrafish"

    def setUp(self):
        super().setUp()
        FakeOllama.tags = [QWEN4, HERETIC]
        keywords = Path(self.scratch) / "keywords.txt"
        keywords.write_text(self.KEYWORD + "\n")
        self.sensitive = {"model": "qwen-27b", "keywords_file": str(keywords)}
        self.configure(heretic=True)
        select = patch.object(routing.execution_routing, "select", lambda core_, **kw: json.loads(json.dumps(
            test_provider_local_auto.S1_ROUTE)))                        # S1 would pick a cloud model (codex-cli)
        select.start()
        self.addCleanup(select.stop)
        routing._auto_down.clear()
        self.reg.local_recheck = lambda body, route: (True, "admitted")
        self.cloud = []

        def tripwire(name):
            def factory(*a, **kw):
                self.cloud.append(name)
                raise AssertionError(f"a cloud backend ({name}) was opened")
            return factory
        self.reg._factories = {name: tripwire(name) for name in server.SESSION_FACTORIES}

    def configure(self, heretic):
        """The Pro's two models; with `heretic`, a sensitive section naming Heretic (its keyword list included)."""
        qwen4_config(self.scratch, f"http://127.0.0.1:{self.ollama.server_port}",
                     **({"sensitive": self.sensitive} if heretic else {}))

    HOOKED = {"x-cortados-boundary-hook": "1", "X-Claude-Code-Session-Id": "5c0e6c1e-taint"}   # as Claude Code sends

    def opener(self):
        return {"model": "cortados", "max_tokens": 4096,
                "tools": [{"name": name, "input_schema": {"type": "object"}} for name in ("Read", "Bash")],
                "messages": [{"role": "user", "content": "list files"}]}

    def turn(self, body, reply, user, headers=None, status=200):
        """The next request of the conversation: `body`'s messages, the model's `reply` and the person's `user`
        content. Returns (status, answer or error) and the request."""
        nxt = {**body, "messages": body["messages"] + [{"role": "assistant", "content": reply},
                                                       {"role": "user", "content": user}]}
        return self.status_of(nxt, headers), nxt

    def status_of(self, body, headers=None):
        import urllib.error
        try:
            return 200, self.post(body, headers={**self.HOOKED, **(headers or {})})
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def marked_conversation(self, mark):
        """Turn 1 ordinary (Qwen4, auto_route, shell offered), turn 2 marked by `mark` ("flag": the header; "keyword":
        the node's keyword list). Returns turn 2's request and its reply content."""
        FakeOllama.reply = [{"type": "tool_use", "id": "toolu_read", "name": "Read",
                             "input": {"file_path": "/tmp/example.txt"}}], "tool_use"
        first = self.opener()
        code, got = self.status_of(first)
        self.assertEqual(code, 200, got)
        self.assertEqual(FakeOllama.seen[-1][1]["model"], QWEN4)
        self.assertIn("Bash", [t["name"] for t in FakeOllama.seen[-1][1]["tools"]])
        result = {"type": "tool_result", "tool_use_id": got["content"][0]["id"], "content": "notes"}
        FakeOllama.reply = [{"type": "text", "text": "two"}], "end_turn"
        if mark == "flag":
            (code, got2), second = self.turn(first, got["content"], [result], {"x-cortados-local": "sensitive"})
        else:
            (code, got2), second = self.turn(first, got["content"], [
                result, {"type": "text", "text": f"now the {self.KEYWORD} part"}])
        self.assertEqual(code, 200, got2)
        self.assertEqual([t["name"] for t in FakeOllama.seen[-1][1]["tools"]], ["Read"])
        self.assertEqual(len(self.reg.sessions), 1)
        return second, got2["content"]

    def session(self):
        (s,) = self.reg.sessions.values()
        return s

    def test_a_keyword_mark_taints_the_conversation(self):
        # Finding 6 (b): the mark came from the keyword list, not a header; turn 3 has neither.
        second, reply = self.marked_conversation("keyword")
        self.assertEqual(self.session().route.get(routing.SENSITIVE_TAINT_KEY), "keyword")
        FakeOllama.reply = [{"type": "text", "text": "three"}], "end_turn"
        (code, got), _ = self.turn(second, reply, "continue")
        self.assertEqual(code, 200, got)
        sent = FakeOllama.seen[-1][1]
        self.assertEqual((sent["model"], [t["name"] for t in sent["tools"]]), (QWEN4, ["Read"]))   # no shell
        self.assertEqual(self.cloud, [])

    def test_the_taint_survives_a_rebuild(self):
        # Finding 6 (c): the client compacts the history (Registry.rebuild); the rebuilt conversation keeps the mark.
        second, reply = self.marked_conversation("flag")
        old = self.session()
        third = {**second, "messages": second["messages"] + [{"role": "assistant", "content": reply},
                                                             {"role": "user", "content": "continue"}]}
        compacted = {**third, "messages": [{"role": "user", "content": "Summary."}] + third["messages"][-2:]}
        FakeOllama.reply = [{"type": "text", "text": "three"}], "end_turn"
        code, got = self.status_of(compacted)
        self.assertEqual(code, 200, got)
        self.assertIsNot(self.session(), old)                           # rebuilt
        self.assertEqual(self.session().route.get(routing.SENSITIVE_TAINT_KEY), "flag")
        sent = FakeOllama.seen[-1][1]
        self.assertEqual((sent["model"], [t["name"] for t in sent["tools"]]), (QWEN4, ["Read"]))
        self.assertEqual(self.cloud, [])

    def fork(self):
        """Turn 3: unmarked, in another band window (x-cortados-band: R2), which forks the conversation."""
        second, reply = self.marked_conversation("flag")
        count = len(FakeOllama.seen)
        FakeOllama.reply = [{"type": "text", "text": "three"}], "end_turn"
        (code, got), _ = self.turn(second, reply, "continue", {routing.BAND_HEADER: "R2"})
        return code, got, count

    def test_a_fork_with_no_local_model_for_it_is_refused_never_cloud(self):
        # Finding 1 / 6 (d): no sensitive model on the node, so the marked history has nowhere local to go.
        self.configure(heretic=False)
        code, got, count = self.fork()
        self.assertEqual(code, 400, got)
        self.assertIn("marked sensitive", got["error"]["message"])
        self.assertEqual(self.cloud, [])                                 # no cloud backend was ever opened
        self.assertEqual(len(FakeOllama.seen), count)                   # nor anything sent locally
        self.assertEqual(len(self.reg.sessions), 1)                     # the original conversation is untouched

    def test_a_fork_goes_to_the_sensitive_model_and_keeps_the_mark(self):
        code, got, count = self.fork()
        self.assertEqual(code, 200, got)
        self.assertEqual(self.cloud, [])
        sent = FakeOllama.seen[-1][1]
        self.assertEqual(len(FakeOllama.seen), count + 1)
        self.assertEqual(sent["model"], HERETIC)                         # the node's sensitive model
        self.assertNotIn("Bash", [t["name"] for t in sent.get("tools") or []])
        forked = [s for s in self.reg.sessions.values() if s.route.get(server.ASKED_WINDOW_KEY)]
        self.assertEqual(len(forked), 1)
        self.assertEqual(forked[0].route.get(routing.SENSITIVE_TAINT_KEY), "flag")


class PickLocalTaintTests(test_provider_local.LocalHarness):
    """Finding 3 / 6 (e): a `cortados@local:<model>` route pick whose turn 2 is marked sensitive keeps read-and-plan
    for every later turn: no shell and no delegation (start_task / route_task run on cloud models)."""
    MODEL = "cortados@local:qwen-27b"
    HOOKED = {"x-cortados-boundary-hook": "1", "X-Claude-Code-Session-Id": "6a1d0c3e-local-taint"}

    def setUp(self):
        super().setUp()
        self.reg.local_recheck = lambda b, route: (_ for _ in ()).throw(AssertionError("a pick is not rescored"))
        self.selects = []

        def select(core_, **kw):
            self.selects.append(kw)
            return {"router": "x", "error": "no cloud route in this test"}
        select_patch = patch.object(routing.execution_routing, "select", select)
        select_patch.start()
        self.addCleanup(select_patch.stop)

    def post_turn(self, body, headers=None):
        return self.post(body, headers={**self.HOOKED, **(headers or {})})

    def offered(self):
        return {t["name"] for t in FakeOllama.seen[-1][1].get("tools") or []}

    def test_a_later_unmarked_turn_has_no_shell_and_no_delegation(self):
        from cortados_router.provider import effect_boundary
        forbidden = {"Bash"} | set(effect_boundary.DELEGATION_TOOLS)
        names = ["Read", "Grep", "Bash"] + sorted(effect_boundary.DELEGATION_TOOLS)
        first = {"model": self.MODEL, "max_tokens": 256, "system": "You are Claude Code.",
                 "tools": [{"name": n, "description": n, "input_schema": {"type": "object", "properties": {}}}
                           for n in names],
                 "messages": [{"role": "user", "content": "plan the release"}]}
        FakeOllama.reply = [{"type": "tool_use", "id": "toolu_node_own", "name": "Read",
                             "input": {"file_path": "/tmp/notes.md"}}], "tool_use"
        got = self.post_turn(first)
        self.assertTrue(forbidden <= self.offered())                    # turn 1: the orchestrator profile
        second = {**first, "messages": first["messages"] + [
            {"role": "assistant", "content": got["content"]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": got["content"][0]["id"],
                                          "content": "notes"}]}]}
        FakeOllama.reply = [{"type": "text", "text": "two"}], "end_turn"
        got = self.post_turn(second, {"x-cortados-local": "sensitive"})
        self.assertEqual(self.offered() & forbidden, set())             # turn 2, marked
        third = {**second, "messages": second["messages"] + [{"role": "assistant", "content": got["content"]},
                                                             {"role": "user", "content": "now start the tasks"}]}
        FakeOllama.reply = [{"type": "text", "text": "three"}], "end_turn"
        self.post_turn(third)                                           # turn 3: no header, no keyword
        self.assertEqual(self.offered() & forbidden, set())
        self.assertEqual(len(self.reg.sessions), 1)
        self.assertEqual(self.selects, [])                              # never routed to a cloud model either


if __name__ == "__main__":
    unittest.main()
