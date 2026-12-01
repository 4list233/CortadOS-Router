"""Shared by the test modules that run the provider against the fake CLIs (tests/fixtures/fake_claude_cli.py,
fake_codex_app_server.py, the search lane's fake).

The provider starts every backend CLI on an allowlisted environment (cortados_router/provider/child_env.py, #106), so
the FAKE_* variables these fakes are configured by would no longer reach them. A module that imports setUpModule /
tearDownModule from here lets FAKE_* through, and nothing else: production code is unchanged, and the allowlist's own
tests (tests/test_child_env.py) do not import this.

Importing this module also keeps the owner's real `~/.config/cortados/vendor-lanes.json` out of the suite: the vendor
lane switches (cortados_router/provider/vendor_lanes_config.load) default to that file, and a host whose file turns a
lane on puts `cursor-cli` among the served providers, failing tests written against the lanes' off-by-default state
(seen 2026-12-01 on the Pro, #179 handback; the suite-wide fix is #171's tests/__init__.py). `setdefault`: a suite
started with its own CORTADOS_VENDOR_LANES_CONFIG (tests/__init__.py once #171 lands, or a test's own) is left alone.
"""
import os
import tempfile
from unittest import mock

from cortados_router.provider import child_env

os.environ.setdefault("CORTADOS_VENDOR_LANES_CONFIG",
                      os.path.join(tempfile.mkdtemp(prefix="cortados-test-vendor-lanes-"), "vendor-lanes.json"))

_patch = mock.patch.object(child_env, "BASE_PREFIXES", child_env.BASE_PREFIXES + ("FAKE_",))


def setUpModule():
    _patch.start()


def tearDownModule():
    _patch.stop()
