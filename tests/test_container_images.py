"""Offline image pin contract; never invokes Docker."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from cortados_router import container_images as images

ROOT = Path(__file__).resolve().parents[1]


class ContainerImagesTests(unittest.TestCase):
    def test_table_and_hash(self):
        table = images.load_table()
        entry = table["images"]["cortados-task"]
        self.assertEqual(images.expected_label("cortados-task"), images.pins_hash(entry))
        self.assertEqual(images.pins_hash(entry), images.pins_hash(dict(reversed(list(entry.items())))))
        for key in entry:
            changed = copy.deepcopy(entry)
            changed[key] = "different"
            self.assertNotEqual(images.pins_hash(entry), images.pins_hash(changed))

    def test_schema(self):
        good = images.load_table()
        bad = [None, [], {}, {**good, "extra": 1}, {**good, "version": True},
               {**good, "images": {}}, {**good, "images": {"other": {}}}]
        for field in good["images"]["cortados-task"]:
            altered = copy.deepcopy(good)
            altered["images"]["cortados-task"][field] = None
            bad.append(altered)
        altered = copy.deepcopy(good)
        altered["images"]["cortados-task"]["extra"] = "no"
        bad.append(altered)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "table.json"
            for value in bad:
                path.write_text(json.dumps(value))
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, "^invalid_container_images$"):
                    images.load_table(path)
            path.write_text("{broken")
            with self.assertRaisesRegex(ValueError, "^invalid_container_images$"):
                images.load_table(path)
            with self.assertRaisesRegex(ValueError, "^invalid_container_images$"):
                images.load_table(path.with_name("missing"))
        with self.assertRaisesRegex(ValueError, "^image_missing: unknown$"):
            images.expected_label("unknown")

    def test_scripts_and_dockerfile(self):
        for name in ("container_image.sh", "container_spike.sh"):
            subprocess.run(["bash", "-n", str(ROOT / "scripts" / name)], check=True)
        text = (ROOT / "integrations/container/Dockerfile").read_text()
        self.assertNotRegex(text, r"\bgh\b")
        self.assertRegex(text, r"(?m)^USER ")
        self.assertNotIn("--privileged", text)
