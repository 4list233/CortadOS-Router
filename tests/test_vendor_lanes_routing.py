"""Stateless lane switches and routing; no vendor processes."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cortados_router.provider import routing


class VendorConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "lanes.json"
        self.env = patch.dict(os.environ, {"CORTADOS_VENDOR_LANES_CONFIG": str(self.path)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def config(self):
        from cortados_router.provider import vendor_lanes_config
        return vendor_lanes_config

    def test_missing_off(self):
        self.assertFalse(self.config().state()["cursor"]["auto"])

    def test_valid_switch(self):
        self.path.write_text(json.dumps({"cursor": {"auto": True, "pins": True, "binary": "/fake/cursor"}}))
        self.assertTrue(self.config().load()["cursor"]["auto"])

    def test_invalid_fails_closed(self):
        for value in ["{", '{"cursor":{"auto":true,"binary":"relative"}}',
                      '{"cursor":{"auto":true,"binary":"/fake","unknown":true}}']:
            self.path.write_text(value)
            self.assertFalse(self.config().state()["cursor"]["auto"])

    def test_default_served_unchanged(self):
        from cortados_router import core
        self.assertEqual({p for p, _ in routing.served_routes(core)}, {"claude-cli", "codex-cli"})
