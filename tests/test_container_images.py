"""Offline image pin contract; never invokes Docker."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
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

    def test_cleanup_targets_only_this_run(self):
        text = (ROOT / "scripts/container_spike.sh").read_text()
        cleanup = text.split("cleanup() {", 1)[1].split("\n}", 1)[0]
        self.assertIn('run_label="cortados.spike.run=$run_id"', text)
        self.assertIn('docker ps -aq --filter "label=$run_label"', cleanup)
        self.assertIn('docker network ls -q --filter "label=$run_label"', cleanup)
        # Everything the spike creates carries the run label, so cleanup can find it.
        self.assertRegex(text, r'docker network create [^\n]*--label "\$run_label"')
        self.assertRegex(text, r'docker run [^\n]*--label "\$run_label"')
        self.assertIn("trap cleanup EXIT", text)
        self.assertNotIn("prune", text)

    def test_cleanup_reports_docker_failures(self):
        # Execute only the trap body against a shell function, never a Docker binary.
        source = (ROOT / "scripts/container_spike.sh").read_text()
        cleanup = "cleanup() {" + source.split("cleanup() {", 1)[1].split("\n}", 1)[0] + "\n}"
        fake = """
mine=1
net=1
docker() {
  printf '%s\\n' "$*" >> "$CALLS"
  case "$*" in
    "ps -aq --filter label=cortados.spike.run=mine")
      [ "$FAILURE" != enumerate ] || return 1
      [ "$mine" = 0 ] || printf 'mine-id\\n' ;;
    "rm -f mine-id")
      [ "$FAILURE" != remove ] || return 1
      [ "$FAILURE" = remaining ] || mine=0 ;;
    "network ls -q --filter label=cortados.spike.run=mine")
      [ "$FAILURE" != network_enumerate ] || return 1
      [ "$net" = 0 ] || printf 'mine-net\\n' ;;
    "network rm mine-net")
      [ "$FAILURE" != network ] || return 1
      net=0 ;;
    "ps -aq --filter label=cortados.spike=1")
      [ "$FAILURE" != final ] || return 1
      [ "$FAILURE" != other_run ] || printf 'other-id\\n'
      [ "$mine" = 0 ] || printf 'mine-id\\n' ;;
    "ps -a --filter label=cortados.spike=1")
      [ "$FAILURE" != other_run ] || printf 'other-id listed\\n' ;;
    *) return 99 ;;
  esac
}
"""
        command = "set -euo pipefail\n" + fake + cleanup + """
run_label=cortados.spike.run=mine
scratch=/synthetic
trap cleanup EXIT
exit "$BODY"
"""
        cases = [(failure, 0, 1) for failure in (
            "enumerate", "remove", "network_enumerate", "network", "remaining", "final", "other_run")]
        # A clean run passes; an earlier failure keeps its own status.
        cases += [("none", 0, 0), ("none", 7, 7), ("remove", 7, 7)]
        for failure, body, expected in cases:
            with self.subTest(failure=failure, body=body), tempfile.TemporaryDirectory() as directory:
                calls = Path(directory) / "calls"
                result = subprocess.run(
                    ["bash", "-c", command],
                    env={**os.environ, "FAILURE": failure, "BODY": str(body), "CALLS": str(calls)},
                    capture_output=True, text=True)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, expected, output)
                removals = [call for call in calls.read_text().splitlines()
                            if call.startswith(("rm", "kill", "network rm"))]
                # Another run's container is never removed, and one failed
                # step never skips the others.
                wanted = []
                if failure != "enumerate":
                    wanted.append("rm -f mine-id")
                if failure != "network_enumerate":
                    wanted.append("network rm mine-net")
                self.assertEqual(removals, wanted)
                if failure == "other_run":
                    self.assertIn("other-id listed", output)

    def test_spike_boot_time_is_comparable_across_processes(self):
        # Pilot attempt 1 "passed" with boot_seconds=-0.0002: system Python 3.9 on macOS
        # counts time.monotonic() from process start, so two processes cannot share it.
        text = (ROOT / "scripts/container_spike.sh").read_text()
        self.assertNotIn("time.monotonic()", text)
        check = next(line for line in text.splitlines() if '"boot_seconds=' in line)
        code = check.split("python3 -c '", 1)[1].split("'", 1)[0]
        for started, ok in ((time.time() - 1, True), (time.time() - 60, False),
                            (time.time() + 60, False)):
            with self.subTest(started=started):
                result = subprocess.run([sys.executable, "-c", code, str(started)],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)

    def test_spike_network_check_accepts_only_blocked_results(self):
        # Run the container-side check with a fake curl: only "cannot resolve",
        # "cannot connect" and "timed out" prove blocking, by name and by address.
        text = (ROOT / "scripts/container_spike.sh").read_text()
        block = text.split("# network-check begin\n", 1)[1].split("# network-check end", 1)[0]
        self.assertIn("https://example.com", block)
        self.assertIn("https://1.1.1.1", block)
        for status, ok in ((6, True), (7, True), (28, True), (0, False), (127, False), (60, False)):
            with self.subTest(status=status):
                result = subprocess.run(
                    ["bash", "-c", "set -eu\ncurl() { return %d; }\n%s" % (status, block)],
                    capture_output=True, text=True)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode == 0, ok, output)
                self.assertEqual("network-check=PASS" in output, ok, output)

    def test_spike_records_the_killed_state(self):
        text = (ROOT / "scripts/container_spike.sh").read_text()
        kill = text.index('docker kill "$name"')
        state = text.index("killed-state=PASS")
        self.assertLess(kill, state)
        self.assertLess(state, text.index('docker rm "$name"'))

    def test_spike_checks_can_fail_on_macos_bash(self):
        # Pilot attempt 3 printed ORPHAN=PASS with a container left: bash 3.2 (macOS)
        # does not apply set -e to a bare [[ ... ]], so such a check can never fail.
        for name in ("container_image.sh", "container_spike.sh"):
            text = (ROOT / "scripts" / name).read_text()
            self.assertEqual([line for line in text.splitlines()
                              if line.lstrip().startswith("[[") and line.rstrip().endswith("]]")],
                             [], name)

    def test_spike_never_saves_the_host_process_list(self):
        # Host command lines may hold private arguments; the scan reads them from a pipe.
        lines = (ROOT / "scripts/container_spike.sh").read_text().splitlines()
        scan = [line for line in lines if line.startswith("ps ")]
        self.assertEqual(len(scan), 1)
        self.assertIn("| python3 -c '", scan[0])
        self.assertNotIn("ps.txt", "\n".join(lines))
        code = scan[0].split("python3 -c '", 1)[1].split("'", 1)[0]
        for listing, ok in (("1 /sbin/launchd\n", True), ("", False),
                            ("1 /sbin/launchd\n7 sleep 100000\n", False)):
            with self.subTest(listing=listing):
                result = subprocess.run([sys.executable, "-c", code], input=listing,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, ok, result.stderr)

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
