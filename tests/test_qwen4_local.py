"""#183: committed example is a runnable local catalog, with no live configuration."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from cortados_router.provider import local_lane
from cortados_router import local_backend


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
