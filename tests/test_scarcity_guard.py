"""#171: the suite never opens a vendor CLI.

claude / codex / cursor-agent / agy `/usage` probes read the owner's REAL subscriptions (AGENTS.md: never run them
unasked). scarcity.current() starts one in a background thread whenever the reading on disk is "due", and a throwaway
CORTADOS_HOME is always due, so before this guard `core.resolve` in tests/test_router.py and tests/test_provider_routing.py
opened the real CLIs unless the shell happened to set CORTADOS_SCARCITY_REFRESH=off ("claude/cursor reading failed … no
'% used' lines" after the run). Stubbing `cortados_router.scarcity` or `core.lane_health` never stopped it: core loads
scarcity.py by file path as a second module object (core._scarcity_module), and tests/test_router.py loads core itself by
file path, a third copy.

tests/__init__.py therefore (1) forces CORTADOS_SCARCITY_REFRESH=off for the whole suite and (2) replaces `pty.fork`, the
one PTY spawn every vendor probe goes through (scarcity.tui_capture) in EVERY copy of the module, with a guard that lets
only the suite's own fakes (under the temp dir, or the Python interpreter) run and refuses anything else with an
AssertionError. These tests pin both, and that the guard itself turns red when bypassed.
"""
import contextlib
import io
import os
import pty
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import tests
from cortados_router import core, scarcity
from cortados_router.provider import vendor_lanes_config

VENDOR_CLIS = {"claude", "codex", "cursor-agent", "agy"}


def dec(steps=0, ambiguity=0, blast=0, ctx=0, novelty=0, par=0, **kw):
    a = {"steps": steps, "ambiguity": ambiguity, "blast_radius": blast, "context_size": ctx, "novelty": novelty,
         "parallelizability": par, "outward": False, "work_kind": "conversation", "urgency": "now",
         "needs_clarification": False, "parts": 0, "diversity": False, **kw}
    return {"answers": a, "degraded": False, "engine": "test", "engine_ms": 1}


def throwaway_state(mod, folder):
    """Every path a sampler run of one scarcity module copy touches, pointed into `folder`."""
    state = Path(folder)
    return [mock.patch.object(mod, "STATE", state),
            mock.patch.object(mod, "CACHE", state / "scarcity.json"),
            mock.patch.object(mod, "HISTORY", state / "scarcity-history.jsonl"),
            mock.patch.object(mod, "PROBE_DIR", state / "usage-probe")]


class SuiteEnvironment(unittest.TestCase):
    def test_the_suite_forces_the_usage_refresh_off(self):
        # (a) set, not setdefault: the shell the suite was started from cannot turn it back on
        self.assertEqual(os.environ.get("CORTADOS_SCARCITY_REFRESH"), "off")

    def test_the_suite_points_the_vendor_lanes_config_at_a_throwaway_path(self):
        # The owner's real ~/.config/cortados/vendor-lanes.json switched the cursor lane on and failed five
        # test_provider_routing tests on the Air (seen while fixing #171); the suite must see no real config file.
        path = os.environ.get("CORTADOS_VENDOR_LANES_CONFIG")
        self.assertTrue(path, "CORTADOS_VENDOR_LANES_CONFIG is unset: the suite reads the owner's real vendor-lanes.json")
        self.assertFalse(os.path.exists(path))
        real = os.path.realpath(path)
        self.assertFalse(any(real.startswith(r + os.sep) for r in tests.FORBIDDEN_ROOTS))
        self.assertEqual({lane: (v["auto"], v["pins"], v["why"]) for lane, v in vendor_lanes_config.load().items()},
                         {lane: (False, False, "config-missing") for lane in vendor_lanes_config.PROVIDERS})


class RefreshNeverSpawns(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="cortados-test-scarcity-guard-")
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for mod in (scarcity, core._scarcity_module()):
            for p in throwaway_state(mod, self.folder):
                self.stack.enter_context(p)
        self.assertFalse(scarcity._refreshing.is_set(), "a refresh from an earlier test is still running")

    def wait_refresh(self, mod, timeout_s=90.0):
        deadline = time.time() + timeout_s
        while mod._refreshing.is_set() and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(mod._refreshing.is_set(), "the background refresh did not finish")

    def test_core_resolve_on_a_fresh_home_schedules_no_refresh(self):
        # The trigger of #171 as the suite's environment has it: a scored decision on a fresh (always "due") home.
        # Red before tests/__init__.py forced the switch off, whenever the shell did not set it.
        sc = core._scarcity_module()
        with mock.patch.object(sc, "sample") as sampler, mock.patch.object(core, "lane_health", lambda **kw: {}), \
             mock.patch.object(core, "STATE", Path(self.folder) / "core-state"):
            core.resolve(dec(steps=3, ambiguity=2, novelty=1, work_kind="code"))
            core.resolve(dec())
            time.sleep(0.3)
        sampler.assert_not_called()
        self.assertFalse(sc._refreshing.is_set())

    def test_current_on_a_fresh_home_without_the_switch_reaches_no_vendor_cli(self):
        # (b) Even with the switch removed, the real sampler path (sample -> _sample_locked -> _claude/_codex/_cursor ->
        # tui_capture) ends at the guard: no PTY is forked, no vendor CLI is started, and each PTY lane is recorded as
        # a failed try naming the isolation rule instead of a reading.
        real_popen = subprocess.Popen
        popened, forked = [], []

        def spy_popen(args, *a, **k):
            popened.append(os.path.basename(str(args[0] if isinstance(args, (list, tuple)) else args)))
            return real_popen(args, *a, **k)

        def spy_fork():
            forked.append(True)
            raise AssertionError("the real pty.fork must never be reached from a vendor probe")

        quiet = {"local": lambda: {"source": "test", "windows": [], "scarcity": 0.0},
                 "anthropic-api": lambda: {"source": "test", "windows": []}}
        before = len(tests.VENDOR_SPAWN_REFUSED)
        env = dict(os.environ)
        env.pop("CORTADOS_SCARCITY_REFRESH", None)
        env.pop("CORTADOS_AGY_BIN", None)
        env.pop("CORTADOS_LOCAL_RESOURCES_CONFIG", None)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(subprocess, "Popen", spy_popen), \
             mock.patch.object(tests, "_real_pty_fork", spy_fork), mock.patch.dict(scarcity.SAMPLERS, quiet), \
             mock.patch.object(scarcity, "claude_lanes", lambda: [("claude", None)]), \
             mock.patch.object(scarcity, "_plans", lambda: {}), mock.patch.object(scarcity, "_learn_unit_costs", lambda: None), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(scarcity.current()["lanes"], {})      # the fresh home: due, and the refresh is scheduled
            self.wait_refresh(scarcity)
        self.assertEqual(forked, [])
        self.assertFalse(set(popened) & VENDOR_CLIS, popened)
        refused = tests.VENDOR_SPAWN_REFUSED[before:]
        self.assertIn("claude", refused)
        self.assertIn("cursor-agent", refused)
        self.assertFalse({os.path.basename(r) for r in refused} - VENDOR_CLIS, refused)
        on_disk = scarcity.current(refresh=False)["lanes"]
        for lane in ("claude", "cursor"):
            self.assertIn("test isolation", on_disk[lane]["error"], on_disk[lane])
            self.assertIsNone(on_disk[lane].get("fetched_at"))
        self.assertIn("reading failed", err.getvalue())     # the failed try is said, as every sampler failure is

    def test_the_guard_turns_red_when_the_seam_is_bypassed(self):
        # (c) A planted vendor spawn, in the package module AND in core's file-path copy, is refused by name; so is a
        # pty.fork from anywhere but tui_capture. The suite's own fakes stay allowed.
        self.assertIs(pty.fork, tests._guarded_pty_fork)
        for mod in (scarcity, core._scarcity_module()):
            before = len(tests.VENDOR_SPAWN_REFUSED)
            with self.assertRaisesRegex(AssertionError, "test isolation"):
                mod.tui_capture(["claude", "--strict-mcp-config"], "/usage", "never", {}, boot_s=1)
            self.assertEqual(tests.VENDOR_SPAWN_REFUSED[before:], ["claude"])
        with self.assertRaisesRegex(AssertionError, "test isolation"):
            pty.fork()
        self.assertTrue(tests._is_test_fake(sys.executable))
        self.assertTrue(tests._is_test_fake(os.path.join(self.folder, "bin", "agy")))
        self.assertTrue(tests._is_test_fake(os.path.join(tempfile.mkdtemp(dir="/tmp"), "fake-cli")))
        for real_cli in ("claude", "cursor-agent", "/opt/homebrew/bin/codex", os.path.expanduser("~/.local/bin/agy"),
                         "/Applications/ChatGPT.app/Contents/Resources/codex/bin/codex"):
            self.assertFalse(tests._is_test_fake(real_cli), real_cli)


if __name__ == "__main__":
    unittest.main()
