"""#129 / #183: Pro catalog describes only the two intended Ollama models."""
import json
from pathlib import Path
import tempfile
import unittest

from cortados_router.provider import local_lane, local_switch
from tests.test_provider_local import LocalHarness, FakeOllama
import os


class ProCatalogTests(unittest.TestCase):
    def setUp(self):
        config = json.loads((Path(__file__).resolve().parents[1] /
                             "tables/resources.example.json").read_text())
        pro = next(n for n in config["nodes"] if n["id"] == "pro")
        # Replace deployment bindings only: never read a real token or contact a node.
        pro["ollama"].pop("base_url_env", None)
        pro["ollama"].pop("token_file_env", None)
        pro["ollama"]["base_url"] = "http://127.0.0.1:1"
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "resources.json")
        Path(self.path).write_text(json.dumps(config))

    def test_status_offers_only_served_pro_model(self):
        status = local_switch.view(self.path, call=lambda *args: {
            "backend": "ollama", "models_loaded": ["qwen4-35b-64k:latest"]})
        pro = next(n for n in status["nodes"] if n["node"] == "pro")
        self.assertEqual(pro["models"], ["qwen4-35b", "qwen-27b"])

    def test_ollama_only_aliases_and_tags_are_not_local_pins(self):
        for name in ("qwythos-9b", "qwen-abliterated", "phi-4",
                     "Huihui_Qwen_9b:latest", "Huihui_Qwen3.8:latest", "Phi_4:latest"):
            with self.subTest(name=name):
                self.assertIsNone(local_lane.find(name, self.path))


class ProCatalogPinErrors(LocalHarness):
    def setUp(self):
        super().setUp()
        config = json.loads((Path(__file__).resolve().parents[1] /
                             "tables/resources.example.json").read_text())
        block = next(n["ollama"] for n in config["nodes"] if n["id"] == "pro")
        block.pop("base_url_env")
        block.pop("token_file_env")
        block["base_url"] = f"http://127.0.0.1:{self.ollama.server_port}"
        Path(os.environ[local_lane.CONFIG_ENV]).write_text(json.dumps(config))

    def test_qwen4_pin_reaches_exact_tag_with_low_default(self):
        FakeOllama.tags = ["qwen4-35b-64k:latest", "Qwen27b_heretic:latest"]
        body = {"model": "sub/qwen4-35b", "max_tokens": 4096,
                "messages": [{"role": "user", "content": "hello"}]}
        self.assertEqual(self.post(body)["stop_reason"], "end_turn")
        sent = FakeOllama.seen[-1][1]
        self.assertEqual(sent["model"], "qwen4-35b-64k:latest")
        self.assertNotIn("thinking", sent)
        self.assertEqual(sent["output_config"]["effort"], "low")

    def test_removed_aliases_and_tags_return_clear_400_without_generation(self):
        for name in ("qwythos-9b", "qwen-abliterated", "phi-4",
                     "Huihui_Qwen_9b:latest", "Huihui_Qwen3.8:latest", "Phi_4:latest"):
            with self.subTest(name=name):
                code, message = self.error_of({
                    "model": "sub/" + name, "max_tokens": 20,
                    "messages": [{"role": "user", "content": "hi"}]})
                self.assertEqual(code, 400)
                self.assertIn("qwen-27b", message)
                self.assertIn(name, message)
        self.assertEqual(FakeOllama.seen, [])
