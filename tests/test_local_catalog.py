"""#129: the shipped Pro catalog must describe the single served MLX model."""
import json
from pathlib import Path
import tempfile
import unittest

from cortados_router.provider import local_lane, local_switch, routing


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
            "backend": "vllm-mlx", "models_loaded": ["Qwen27b_heretic:latest"]})
        pro = next(n for n in status["nodes"] if n["node"] == "pro")
        self.assertEqual(pro["models"], ["qwen-27b"])

    def test_ollama_only_aliases_and_tags_are_not_local_pins(self):
        for name in ("qwythos-9b", "qwen-abliterated", "phi-4",
                     "Huihui_Qwen_9b:latest", "Huihui_Qwen3.8:latest", "Phi_4:latest"):
            with self.subTest(name=name):
                self.assertIsNone(local_lane.find(name, self.path))
