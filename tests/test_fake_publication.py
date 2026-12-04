"""#157: fixture readiness means a closed, complete file, not an open destination."""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from tests.test_child_tasks import FAKE


class FakePublicationTests(unittest.TestCase):
    def test_readiness_reports_death_and_output_instead_of_waiting(self):
        from tests.fixtures.fake_output import wait_ready
        with tempfile.TemporaryDirectory() as root:
            log = os.path.join(root, "stderr")
            with open(log, "w") as stream:
                stream.write("startup exploded")
            with self.assertRaisesRegex(AssertionError, "startup exploded"):
                wait_ready(os.path.join(root, "absent"),
                           lambda: {"state": "failed", "stderr_log": log}, stop=self.fail, safety_s=60)

    def test_publication_wins_over_a_concurrent_exit(self):
        from tests.fixtures.fake_output import atomic_output, wait_ready
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "ready")
            def exited():
                with atomic_output(path) as stream:
                    stream.write("{}")
                return {"state": "succeeded"}
            wait_ready(path, exited, stop=self.fail, safety_s=60)

    def test_publication_wins_over_the_safety_bound(self):
        from tests.fixtures.fake_output import atomic_output, wait_ready
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "ready")
            def late():
                with atomic_output(path) as stream:
                    stream.write("{}")
                return {"state": "running"}
            wait_ready(path, late, stop=self.fail, safety_s=0)

    def test_child_argv_is_not_visible_during_serialization(self):
        from tests.fixtures.fake_output import READY_DIR_ENV, ready_path
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as ready:
            path = os.path.join(root, "fake-argv.json")
            dump = json.dump
            def paused_dump(value, stream, *args, **kwargs):
                # Deterministically observe the writer halfway through publication.
                target = ready_path("t-fake") if set(value) == {"pid"} else path
                self.assertFalse(os.path.exists(target), "fake readiness published before serialization completed")
                return dump(value, stream, *args, **kwargs)
            with mock.patch("os.getcwd", return_value=root), \
                 mock.patch.dict(os.environ, {"FAKE_CLAUDE_MODE": "ok", "CORTADOS_TASK_ID": "t-fake",
                                              READY_DIR_ENV: ready}, clear=True), \
                 mock.patch.object(sys, "stdin", io.StringIO("hello")), \
                 mock.patch.object(sys, "stdout", io.StringIO()), \
                 mock.patch.object(sys, "argv", ["fake"]), \
                 mock.patch.object(sys, "path", list(sys.path)), \
                 mock.patch("json.dump", side_effect=paused_dump):
                exec(compile(FAKE.format(py=sys.executable, fixture_dir=os.path.join(os.path.dirname(__file__), "fixtures")), "<fake>", "exec"), {})
            with open(path) as f:
                self.assertEqual(json.load(f)["prompt"], "hello")
            self.assertEqual(os.listdir(ready), ["fake-ready-t-fake.json"])
            # readiness in the workspace would be untracked work there, and a repo task's folder would be held
            self.assertEqual(os.listdir(root), ["fake-argv.json"])
