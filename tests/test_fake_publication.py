"""#157: fixture readiness means a closed, complete file, not an open destination."""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from tests.test_child_tasks import DENIAL_FIXTURE, FAKE


class FakePublicationTests(unittest.TestCase):
    def test_child_argv_is_not_visible_during_serialization(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "fake-argv.json")
            dump = json.dump
            def paused_dump(value, stream, *args, **kwargs):
                # Deterministically observe the writer halfway through publication.
                self.assertFalse(os.path.exists(path), "fake readiness published before serialization completed")
                return dump(value, stream, *args, **kwargs)
            with mock.patch("os.getcwd", return_value=root), \
                 mock.patch.dict(os.environ, {"FAKE_CLAUDE_MODE": "ok"}, clear=True), \
                 mock.patch.object(sys, "stdin", io.StringIO("hello")), \
                 mock.patch.object(sys, "stdout", io.StringIO()), \
                 mock.patch.object(sys, "argv", ["fake"]), \
                 mock.patch.object(sys, "path", list(sys.path)), \
                 mock.patch("json.dump", side_effect=paused_dump):
                exec(compile(FAKE.format(py=sys.executable, fixture_dir=os.path.join(os.path.dirname(__file__), "fixtures"),
                                         fixture=str(DENIAL_FIXTURE)), "<fake>", "exec"), {})
            with open(path) as f:
                self.assertEqual(json.load(f)["prompt"], "hello")
