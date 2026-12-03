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
        def leaves(value, prefix=()):
            for key, item in value.items():
                if isinstance(item, dict):
                    yield from leaves(item, prefix + (key,))
                else:
                    yield prefix + (key,)
        for path in leaves(entry):
            changed = copy.deepcopy(entry)
            parent = changed
            for key in path[:-1]:
                parent = parent[key]
            parent[path[-1]] = "different"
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
        for section in ("base", "claude", "node", "packages", "user"):
            altered = copy.deepcopy(good)
            altered["images"]["cortados-task"][section]["unexpected"] = 1
            bad.append(altered)
        for section, field, value in (
            ("base", "digest", "sha256:bad"),
            ("node", "version", "20.1.1"),
            ("user", "uid", True),
            ("packages", "git", "latest"),
            ("claude", "fingerprint", "bad"),
        ):
            altered = copy.deepcopy(good)
            altered["images"]["cortados-task"][section][field] = value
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

    def test_cleanup_sweeps_all_spike_labels(self):
        text = (ROOT / "scripts/container_spike.sh").read_text()
        cleanup = text.split("cleanup() {", 1)[1].split("\n}", 1)[0]
        self.assertIn('docker ps -aq --filter label=cortados.spike=1', cleanup)
        self.assertIn('while IFS= read -r id; do', cleanup)
        self.assertIn('docker rm -f "$id"', cleanup)
        self.assertIn('docker network rm "$network"', cleanup)
        self.assertIn('docker ps -a --filter label=cortados.spike=1', cleanup)
        self.assertIn('trap cleanup EXIT', text)

    def test_cleanup_reports_docker_failures(self):
        # Execute only the trap body against a shell function, never a Docker binary.
        source = (ROOT / "scripts/container_spike.sh").read_text()
        cleanup = "cleanup() {" + source.split("cleanup() {", 1)[1].split("\n}", 1)[0] + "\n}"
        for failure in ("enumerate", "remove", "network", "remaining"):
            fake = """
docker() {
  case "$*" in
    "ps -aq --filter label=cortados.spike=1")
      [ "$FAILURE" != enumerate ] || return 1
      printf 'fake-id\\n' ;;
    "rm -f fake-id") [ "$FAILURE" != remove ] ;;
    "network rm fake-network") [ "$FAILURE" != network ] ;;
    "ps -a --filter label=cortados.spike=1") return 0 ;;
    *) return 99 ;;
  esac
}
"""
            command = "set -euo pipefail\n" + fake + cleanup + """
network=fake-network
scratch=/synthetic
trap cleanup EXIT
true
"""
            import os
            with self.subTest(failure=failure):
                result = subprocess.run(["bash", "-c", command],
                                        env={**os.environ, "FAILURE": failure},
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_scripts_and_dockerfile(self):
        for name in ("container_image.sh", "container_spike.sh"):
            script = ROOT / "scripts" / name
            subprocess.run(["bash", "-n", str(script)], check=True)
            import re
            for source in re.findall(r"python3(?: -B)? -c '([^']+)'", script.read_text()):
                compile(source, name + "-python", "exec")
        text = (ROOT / "integrations/container/Dockerfile").read_text()
        self.assertNotRegex(text, r"\bgh\b")
        self.assertRegex(text, r"(?m)^USER ")
        self.assertNotIn("--privileged", text)
        # The shell embeds small Python snippets; compile them without executing a build.
        import re
        for source in re.findall(r"python3 -c '([^']+)'", text):
            compile(source, "Dockerfile-python", "exec")
