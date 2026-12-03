import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "container_suite.sh"


class ContainerSuiteLauncherTests(unittest.TestCase):
    def _fake_docker(self, directory, exit_code=0):
        log = Path(directory) / "docker-argv"
        fake = Path(directory) / "docker"
        fake.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$@\" > \"$FAKE_DOCKER_LOG\"\n"
            f"exit {exit_code}\n"
        )
        fake.chmod(0o755)
        return fake, log

    def _run(self, fake, log, *args):
        env = os.environ.copy()
        env["CORTADOS_DOCKER_BIN"] = str(fake)
        env["FAKE_DOCKER_LOG"] = str(log)
        return subprocess.run(
            [str(SCRIPT), "--image", "test-image", *args],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
        )

    def test_builds_isolated_suite_argv(self):
        with tempfile.TemporaryDirectory() as directory:
            fake, log = self._fake_docker(directory)
            result = self._run(fake, log)
            self.assertEqual(result.returncode, 0, result.stderr)
            argv = log.read_text().splitlines()
            self.assertEqual(argv[0], "run")
            self.assertIn("--rm", argv)
            self.assertIn("--read-only", argv)
            self.assertIn("--cap-drop", argv)
            self.assertIn("ALL", argv)
            self.assertIn("--security-opt", argv)
            self.assertIn("no-new-privileges", argv)
            self.assertIn("--network", argv)
            self.assertIn("none", argv)
            self.assertIn("--tmpfs", argv)
            self.assertTrue(any(item.startswith("/tmp:") for item in argv))
            self.assertIn("--memory", argv)
            self.assertIn("1536m", argv)
            self.assertIn("--cpus", argv)
            self.assertIn("1.5", argv)
            self.assertIn("--pids-limit", argv)
            self.assertIn("512", argv)
            self.assertTrue(any(item.startswith("--name=cortados-suite-") for item in argv))
            self.assertIn("PATH=/usr/bin:/bin", argv)
            self.assertIn("CORTADOS_HOME=/tmp/cortados-home", argv)
            self.assertNotIn("OPENAI_API_KEY", "\\n".join(argv))
            self.assertNotIn("ANTHROPIC_API_KEY", "\\n".join(argv))
            self.assertIn("CORTADOS_TASKS_DIR=/tmp/cortados-tasks", argv)
            self.assertIn("CORTADOS_SCARCITY_REFRESH=off", argv)
            self.assertIn("CORTADOS_VENDOR_LANES_CONFIG=/nonexistent", argv)
            self.assertEqual(argv[-9:], ["python3", "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "/workspace"])

    def test_tmp_allows_suite_fake_executables(self):
        with tempfile.TemporaryDirectory() as directory:
            fake, log = self._fake_docker(directory)
            result = self._run(fake, log)
            self.assertEqual(result.returncode, 0, result.stderr)
            argv = log.read_text().splitlines()
            mount = argv[argv.index("--tmpfs") + 1]
            self.assertNotIn("noexec", mount.split(","))
            self.assertIn("exec", mount.split(","))
            self.assertIn("mode=1777", mount.split(","))
            self.assertIn("TMPDIR=/tmp", argv)

    def test_stage1_node_is_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            fake, log = self._fake_docker(directory)
            self.assertEqual(self._run(fake, log).returncode, 0)
            self.assertIn("PATH=/opt/cortados/node/bin:/usr/bin:/bin", log.read_text().splitlines())

    def test_creates_home_and_test_state_before_running_suite(self):
        with tempfile.TemporaryDirectory() as directory:
            fake, log = self._fake_docker(directory)
            self.assertEqual(self._run(fake, log).returncode, 0)
            argv = log.read_text().splitlines()
            self.assertIn("--entrypoint", argv)
            command = argv[-1]
            self.assertIn('mkdir -p "$HOME" "$CORTADOS_HOME" "$CORTADOS_TASKS_DIR"', command)
            self.assertIn('exec python3 -B -m unittest discover -s tests -t /workspace', command)

    def test_no_shared_host_namespaces_or_ports(self):
        with tempfile.TemporaryDirectory() as directory:
            fake, log = self._fake_docker(directory)
            self.assertEqual(self._run(fake, log).returncode, 0)
            argv = log.read_text().splitlines()
            for forbidden in ("--pid=host", "--ipc=host", "--network=host", "--privileged",
                              "--publish", "-p", "--env-file", "/var/run/docker.sock"):
                self.assertNotIn(forbidden, argv)
            self.assertIn("--ipc=private", argv)
            self.assertTrue(any(a.endswith("dst=/workspace,readonly") for a in argv))

    def test_rejects_option_like_or_empty_image(self):
        with tempfile.TemporaryDirectory() as directory:
            fake, log = self._fake_docker(directory)
            for image in ("", "--privileged"):
                result = self._run(fake, log, "--image", image)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(log.exists())

    def test_docker_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            fake, log = self._fake_docker(directory, exit_code=17)
            result = self._run(fake, log)
            self.assertEqual(result.returncode, 17)
            self.assertIn("container suite failed", result.stderr)

    def test_rejects_invalid_resource_values_before_docker(self):
        with tempfile.TemporaryDirectory() as directory:
            fake, log = self._fake_docker(directory)
            result = self._run(fake, log, "--memory", "0m")
            self.assertEqual(result.returncode, 2)
            self.assertIn("memory", result.stderr)
            self.assertFalse(log.exists())


if __name__ == "__main__":
    unittest.main()
