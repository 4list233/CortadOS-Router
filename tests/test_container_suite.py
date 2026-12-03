import os
import shutil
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
            'if [ "$1" = image ]; then\n'
            '  printf "fixture-pins sha256:%064d\\n" 0\n'
            '  exit 0\n'
            'fi\n'
            "printf '%s\\n' \"$@\" > \"$FAKE_DOCKER_LOG\"\n"
            f"exit {exit_code}\n"
        )
        fake.chmod(0o755)
        return fake, log

    def _run(self, fake, log, *args):
        env = os.environ.copy()
        env["CORTADOS_DOCKER_BIN"] = str(fake)
        env["FAKE_DOCKER_LOG"] = str(log)
        root = self._pinned_checkout(Path(fake).parent)
        return subprocess.run(
            [str(root / "scripts/container_suite.sh"), "--image", "test-image", *args],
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
            self.assertIn("PATH=/opt/cortados/node/bin:/usr/bin:/bin", argv)
            self.assertIn("CORTADOS_HOME=/tmp/cortados-home", argv)
            self.assertNotIn("OPENAI_API_KEY", "\\n".join(argv))
            self.assertNotIn("ANTHROPIC_API_KEY", "\\n".join(argv))
            self.assertIn("CORTADOS_TASKS_DIR=/tmp/cortados-tasks", argv)
            self.assertIn("CORTADOS_SCARCITY_REFRESH=off", argv)
            self.assertIn("CORTADOS_VENDOR_LANES_CONFIG=/nonexistent", argv)
            self.assertEqual(argv[-4:-1], ["sha256:" + "0" * 64, "-eu", "-c"])
            self.assertEqual(argv[argv.index("--pull") + 1], "never")
            self.assertTrue(argv[-1].endswith("exec python3 -B -m unittest discover -s tests -t /workspace"))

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

    def _pinned_checkout(self, directory):
        """Tiny stage-1 API fixture; no merge or changes to the real checkout."""
        root = Path(directory) / "checkout"
        (root / "scripts").mkdir(parents=True, exist_ok=True)
        shutil.copy2(SCRIPT, root / "scripts/container_suite.sh")
        package = root / "cortados_router"
        package.mkdir(exist_ok=True)
        (package / "__init__.py").write_text("")
        (package / "container_images.py").write_text(
            "def expected_label(image):\n"
            "    assert image == 'cortados-task'\n"
            "    return 'fixture-pins'\n"
            "def load_table():\n"
            "    return {'images': {'cortados-task': {'base': {'digest': "
            "'sha256:' + 'a' * 64}}}}\n"
        )
        return root

    def test_custom_image_cannot_bypass_pins_or_trigger_implicit_pull(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._pinned_checkout(directory)
            fake, log = self._fake_docker(directory)
            fake.write_text(
                '#!/bin/sh\n'
                'printf "%s\\n" "$@" >> "$FAKE_DOCKER_LOG"\n'
                'if [ "$1" = image ]; then printf "wrong-pins\\n"; fi\n'
            )
            env = dict(os.environ, CORTADOS_DOCKER_BIN=str(fake), FAKE_DOCKER_LOG=str(log))
            result = subprocess.run([str(root / "scripts/container_suite.sh"), "--image", "custom:tag"],
                                    cwd=directory, env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("pins mismatch", result.stderr)
            self.assertNotIn("run", log.read_text().splitlines())

    def test_pending_stage1_base_refuses_before_docker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._pinned_checkout(directory)
            module = root / "cortados_router/container_images.py"
            module.write_text(module.read_text().replace("'sha256:' + 'a' * 64", "'pending-first-build'"))
            fake, log = self._fake_docker(directory)
            env = dict(os.environ, CORTADOS_DOCKER_BIN=str(fake), FAKE_DOCKER_LOG=str(log))
            result = subprocess.run([str(root / "scripts/container_suite.sh")], cwd=directory,
                                    env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("digest pending", result.stderr)
            self.assertFalse(log.exists())

    def test_missing_stage1_fails_closed_before_docker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._pinned_checkout(directory)
            (root / "cortados_router/container_images.py").unlink()
            fake, log = self._fake_docker(directory)
            env = dict(os.environ, CORTADOS_DOCKER_BIN=str(fake), FAKE_DOCKER_LOG=str(log))
            result = subprocess.run([str(root / "scripts/container_suite.sh")], cwd=directory,
                                    env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Pinned image contract unavailable", result.stderr)
            self.assertFalse(log.exists())

    def test_pins_match_but_invalid_image_id_still_refuses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._pinned_checkout(directory)
            fake, log = self._fake_docker(directory)
            fake.write_text('#!/bin/sh\nprintf "fixture-pins not-an-image-id\\n"\n')
            env = dict(os.environ, CORTADOS_DOCKER_BIN=str(fake), FAKE_DOCKER_LOG=str(log))
            result = subprocess.run([str(root / "scripts/container_suite.sh")], cwd=directory,
                                    env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("invalid image ID", result.stderr)
            self.assertFalse(log.exists())

    def test_bootstrap_creates_private_state_and_preserves_discovery_command(self):
        with tempfile.TemporaryDirectory() as directory:
            fake, log = self._fake_docker(directory)
            self.assertEqual(self._run(fake, log).returncode, 0)
            command = log.read_text().splitlines()[-1]
            binary = Path(directory) / "python3"
            binary.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$BOOTSTRAP_LOG"\n')
            binary.chmod(0o755)
            home, state, tasks = [str(Path(directory) / name) for name in ("home", "state", "tasks")]
            output = Path(directory) / "bootstrap"
            env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"],
                       HOME=home, CORTADOS_HOME=state, CORTADOS_TASKS_DIR=tasks,
                       BOOTSTRAP_LOG=str(output))
            result = subprocess.run(["/bin/sh", "-eu", "-c", command], env=env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(all(Path(p).is_dir() for p in (home, state, tasks)))
            self.assertEqual(output.read_text().splitlines(),
                             ["-B", "-m", "unittest", "discover", "-s", "tests", "-t", "/workspace"])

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
