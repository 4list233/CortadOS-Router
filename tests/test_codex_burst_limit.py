"""A Codex request-rate refusal (429), a capacity error or a silent stall must not hold a tool-less one-shot for the
CLI's own retry wait (measured 2026-12-03: 65 s, then 600 s per attempt, up to 29 minutes). The one-shot is served
once on the next route that qualifies for the same band, the refused model cools down for new routing (a routing
exclusion only, never a usage mark), running tool-using conversations are left to the CLI's retries, a pinned request is
not moved, and no verdict is ever invented. Fakes only: tests/fixtures/fake_codex_app_server.py plays the app-server,
tests/fixtures/fake_claude_cli.py the replacement route; no vendor CLI is opened."""
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from cortados_router import core, subagent_mcp
from cortados_router.provider import anthropic_wire, codex_bridge, cooldown, quota_move, routing, timeouts, safety_filter
from cortados_router.provider import server as provider_server
from cortados_router.provider.bridge import BridgeError, ThrottledTurn
from cortados_router.provider.server import ProviderServer, Registry
from tests.provider_fakes import setUpModule, tearDownModule  # noqa: F401  (FAKE_* reach the fake CLIs, #106)
from tests.test_side_query_cache import SHAPES, classifier, recorded

FAKE_CODEX = Path(__file__).with_name("fixtures") / "fake_codex_app_server.py"
FAKE_CLAUDE = Path(__file__).with_name("fixtures") / "fake_claude_cli.py"
TOKEN = "test-token"
READ_TOOL = {"name": "Read", "description": "Read a file", "input_schema": {
    "type": "object", "properties": {"file_path": {"type": "string"}}, "required": ["file_path"]}}
CODEX_ROUTE = {"provider": "codex-cli", "model": "gpt-test", "band": "R2", "route_id": "r-codex",
               "route": {"chosen": {"lane": "codex", "provider": "codex-cli", "model": "gpt-test"}}}
CLAUDE_ROUTE = {"provider": "claude-cli", "model": "claude-test", "band": "R2", "route_id": "r-claude",
                "route": {"chosen": {"lane": "claude", "provider": "claude-cli", "model": "claude-test"}}}
# The live notification shapes (provider.out, 2026-12-03), as codex_bridge sees `params["error"]`.
LIVE_429 = {"message": "Reconnecting... 2/5", "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 429}},
            "additionalDetails": "exceeded retry limit, last status: 429 Too Many Requests", "misalignment": None}
LIVE_CAPACITY = {"message": "Reconnecting... 2/5", "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": None}},
                 "additionalDetails": "Selected model is at capacity. Please try again later.", "misalignment": None}
LIVE_403 = {"message": "Reconnecting... 2/5", "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 403}},
            "additionalDetails": "unexpected status 403 Forbidden: Unknown error", "misalignment": None}
LIVE_TLS = {"message": "Reconnecting... 2/5", "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": None}},
            "additionalDetails": "stream disconnected before completion: IO error: received fatal alert: BadRecordMac"}
EASY = {"steps": 0, "ambiguity": 0, "blast_radius": 0, "context_size": 0, "novelty": 0, "parallelizability": 0,
        "outward": False, "needs_clarification": False, "diversity": False, "work_kind": "code", "urgency": "now", "parts": 0}


class BurstEndpointTests(unittest.TestCase):
    """The provider endpoint on a codex-cli route whose app-server is rate-limited, over HTTP, fakes only."""

    def setUp(self):
        self.scratch = tempfile.mkdtemp()
        self.argv_file = os.path.join(self.scratch, "codex-argv.json")
        self.claude_argv_file = os.path.join(self.scratch, "claude-argv.json")
        self.codex_home = os.path.join(self.scratch, "codex-home")
        os.mkdir(self.codex_home)
        Path(self.codex_home, "config.toml").write_text('model = "gpt-test"\n')
        os.environ["FAKE_CODEX_ARGV"] = self.argv_file
        os.environ["FAKE_CLAUDE_ARGV"] = self.claude_argv_file
        self.settle = codex_bridge.CODEX_SETTLE_S
        codex_bridge.CODEX_SETTLE_S = 0.3
        # A one-shot the bridge does not give up on would hold the request for TURN_TIMEOUT_S (30 min): the tests
        # that pin today's behaviour must fail in seconds, not minutes.
        for p in (mock.patch.object(provider_server, "TURN_TIMEOUT_S", 6.0),
                  mock.patch.object(codex_bridge, "CHECK_STALL_S", 1.0, create=True),
                  mock.patch.object(codex_bridge, "ONE_SHOT_STALL_S", 1.0)):
            p.start()
            self.addCleanup(p.stop)
        cooldown.reset()
        self.addCleanup(cooldown.reset)
        self.first, self.second = dict(CODEX_ROUTE), dict(CLAUDE_ROUTE)
        self.calls = []                                 # every router call's keyword arguments, in order

        def router(body, client, **kw):
            self.calls.append(kw)
            return dict(self.first if len(self.calls) == 1 else self.second)
        self.reg = Registry(gateway_url="", token=TOKEN, claude_bin=[sys.executable, str(FAKE_CLAUDE)],
                            codex_bin=[sys.executable, str(FAKE_CODEX)], codex_home=self.codex_home,
                            router=router, executed=lambda route: None)
        self.notes = []
        self.reg.route_note = lambda rid, note: self.notes.append((rid, note)) or True
        self.made = []                                  # every backend session the registry built
        new = self.reg._new

        def watched(*args, **kw):
            s = new(*args, **kw)
            self.made.append(s)
            return s
        self.reg._new = watched
        self.httpd = ProviderServer(("127.0.0.1", 0), self.reg)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.reg.gateway_url = self.url
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for s in list(self.reg.sessions.values()):
            self.reg.drop(s)
        codex_bridge.CODEX_SETTLE_S = self.settle
        for k in ("FAKE_CODEX_ARGV", "FAKE_CLAUDE_ARGV"):
            os.environ.pop(k, None)

    def request(self, body, headers=None):
        req = urllib.request.Request(self.url + "/v1/messages", data=json.dumps(body).encode(), method="POST",
                                     headers={"content-type": "application/json", "authorization": f"Bearer {TOKEN}",
                                              "user-agent": "claude-cli/2.1.336 (external, cli)", **(headers or {})})
        return urllib.request.urlopen(req, timeout=30)

    def raw(self, body, headers=None):
        with self.request(body, headers) as r:
            return r.headers.get("x-cortados-route"), json.loads(r.read())

    def error_of(self, body):
        try:
            with self.request(body) as r:
                self.fail(f"expected an HTTP error, got {r.status}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())["error"]["message"]

    def exited(self, s, within=8.0):
        """The backend process of `s` is gone (no leak), waited for briefly: close() gives it 5 s before SIGKILL."""
        deadline = time.time() + within
        while s.proc.poll() is None and time.time() < deadline:
            time.sleep(0.05)
        return s.proc.poll() is not None

    def one_shot(self, text):
        """An auto-mode safety check, in the shape Claude Code sends (docs/SIDE-QUERY-CACHE.md)."""
        return classifier([text], claude_md=False)

    def other(self, text):
        """Any other tool-less one-shot: a route_task subtask, a summary."""
        return {"messages": [{"role": "user", "content": text}]}

    def assert_served_elsewhere(self, kind, header, reply):
        codex, claude = self.made
        self.assertEqual(header, "claude-cli/claude-test band=R2 id=r-claude")        # the reply names the route that answered
        self.assertTrue(reply["content"][0]["text"].startswith("echo:"), reply)       # the replacement's own answer
        self.assertTrue(Path(self.claude_argv_file).exists())                          # the Claude CLI really ran
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1].get("exclude_route"), ("codex-cli", "gpt-test"))  # only the refused route
        self.assertEqual(self.calls[1].get("band_window"), ("R2", "R2"))               # the S1 band is kept
        self.assertTrue(codex._closed and claude._closed)                              # both backends closed
        self.assertTrue(self.exited(codex) and self.exited(claude))                    # and both processes gone
        self.assertEqual(self.reg.sessions, {})
        self.assertEqual([rid for rid, _ in self.notes], ["r-claude", "r-codex"])
        for _, note in self.notes:
            self.assertIn(f"codex_burst: {kind}", note)
            self.assertIn("gpt-test", note)

    def test_content_filter_replays_the_safety_check_on_claude(self):
        for text in ("filter-check: may ls run?", "mid-filter-check: may ls run?"):
            with self.subTest(text=text):
                self.calls.clear()
                self.made.clear()
                self.notes.clear()
                header, reply = self.raw(self.one_shot(text))
                self.assertIn("claude-cli", header)
                expected = anthropic_wire.one_shot_content(self.one_shot(text)["messages"])
                self.assertEqual(reply["content"][0]["text"], "echo: " + " ".join(b["text"] for b in expected))
                self.assertEqual(len(self.made), 2)
                self.assertTrue(self.calls[1].get("safety_claude"))
                self.assertTrue(any("safety_content_filter" in n for _, n in self.notes))
                self.assertFalse(any("usage limit" in n for _, n in self.notes))
                self.assertFalse(cooldown.entries())

    def test_content_filter_remembers_only_its_run_even_when_claude_is_unavailable(self):
        with mock.patch.object(safety_filter, "_runs", safety_filter.OrderedDict()):
            self.second = {"error": "unavailable"}
            with self.assertRaises(urllib.error.HTTPError):
                self.raw(self.one_shot("filter-check: may ls run?"),
                         {"x-cortados-run-id": "test-safety-run"})
            self.assertTrue(safety_filter.prefers_claude("test-safety-run"))
            self.assertFalse(safety_filter.prefers_claude("another-run"))
            self.assertEqual(len(self.calls), 2)

    def test_content_filter_does_not_override_a_pin(self):
        self.first = dict(CODEX_ROUTE, pinned=True)
        code, _ = self.error_of(self.one_shot("filter-check: may ls run?"))
        self.assertGreaterEqual(code, 500)
        self.assertEqual(len(self.calls), 1)

    def test_content_filter_claude_timeout_is_an_error_and_releases_admission(self):
        self.wait(2.0)
        with mock.patch.dict(os.environ, {"FAKE_CLAUDE_STALL": "1"}):
            code, message = self.error_of(self.one_shot("filter-check: may ls run?"))
        self.assertEqual(code, 529)
        self.assertIn("timed out", message)
        self.assertEqual(len(self.calls), 2)
        self.assert_released()

    def test_content_filter_diagnostics_are_metadata_only(self):
        with self.assertLogs("cortados_router.provider", level="WARNING") as logs:
            self.raw(self.one_shot("mid-filter-check: PRIVATE ACTION"))
        self.assertNotIn("PRIVATE ACTION", "\n".join(logs.output))
        self.assertNotIn("private filter diagnostic", "\n".join(logs.output))
        self.assertNotIn("PRIVATE ACTION", str(self.notes))

    def test_content_filter_on_other_requests_is_not_moved(self):
        code, _ = self.error_of(self.other("filter-check: ordinary request"))
        self.assertEqual(code, 502)
        self.assertEqual(len(self.made), 1)

    def test_content_filter_never_accepts_a_non_claude_replacement(self):
        self.second = dict(CODEX_ROUTE, model="gpt-other")
        code, _ = self.error_of(self.one_shot("filter-check: may ls run?"))
        self.assertGreaterEqual(code, 500)
        self.assertEqual(len(self.made), 1)
        self.assertTrue(any("safety_content_filter" in n for _, n in self.notes))

    def test_content_filter_claude_refusal_is_an_error(self):
        code, _ = self.error_of(self.one_shot("filter-check: please refuse"))
        self.assertGreaterEqual(code, 500)
        self.assertEqual(len(self.made), 2)

    def test_content_filter_claude_failure_is_an_error(self):
        code, _ = self.error_of(self.one_shot("filter-check: backend failure"))
        self.assertGreaterEqual(code, 500)
        self.assertLessEqual(len(self.made), 2)

    def test_burst_fallback_excludes_only_the_refused_account_route(self):
        self.first = dict(CODEX_ROUTE, provider="codex-cli#b", account="b", config_dir=self.codex_home,
                          route={"chosen": {"lane": "codex#b", "provider": "codex-cli#b", "model": "gpt-test"}})
        with self.assertLogs("cortados_router.provider", level="WARNING"):
            self.raw(self.one_shot("throttle: may ls run?"))
        self.assertEqual(self.calls[1].get("exclude_route"), ("codex-cli#b", "gpt-test"))
        self.assertNotIn("gpt-test", self.calls[1].get("exclude_model") or "")
        self.assertTrue(cooldown.cooling("codex#b", "gpt-test"))
        self.assertFalse(cooldown.cooling("codex", "gpt-test"))

    def test_a_429_on_a_one_shot_is_served_once_on_another_route(self):
        with self.assertLogs("cortados_router.provider", level="WARNING") as logs:
            header, reply = self.raw(self.one_shot("throttle: may `ls` run?"))
        self.assert_served_elsewhere("rate_limit", header, reply)
        self.assertTrue(any("codex_burst: rate_limit" in line for line in logs.output), logs.output)
        self.assertTrue(cooldown.cooling("codex", "gpt-test"))                        # new routing avoids the model
        self.assertFalse(cooldown.cooling("codex", "gpt-other"))                       # per model, not per lane

    def test_a_capacity_error_on_a_one_shot_is_served_once_on_another_route(self):
        header, reply = self.raw(self.one_shot("the model is at capacity: may `ls` run?"))
        self.assert_served_elsewhere("capacity", header, reply)
        self.assertTrue(cooldown.cooling("codex", "gpt-test"))

    def test_a_silent_stall_on_a_one_shot_is_served_once_on_another_route(self):
        t0 = time.time()
        header, reply = self.raw(self.one_shot("stall: may `ls` run?"))
        self.assertLess(time.time() - t0, 5.0)                                         # CHECK_STALL_S, not the turn timeout
        self.assert_served_elsewhere("stall", header, reply)
        self.assertTrue(cooldown.cooling("codex", "gpt-test"))          # the next check must not wait on it again
        [e] = cooldown.entries()
        self.assertEqual((e["kind"], e["strikes"]), ("stall", 1))
        self.assertLessEqual(e["left_s"], cooldown.STALL_BASE_S)         # the short first window: one slow answer is weak evidence

    def test_waiting_one_shots_are_given_up_early_once_the_model_cools(self):
        with mock.patch.object(codex_bridge, "CHECK_STALL_S", 30.0, create=True), \
                mock.patch.object(codex_bridge, "COOLING_STALL_S", 1.0):
            threading.Timer(1.5, cooldown.note, ("codex", "gpt-test", "rate_limit")).start()
            t0 = time.time()
            header, reply = self.raw(self.one_shot("stall: may `ls` run?"))
        self.assertLess(time.time() - t0, 5.5)                           # neither its own 30 s nor the turn timeout
        self.assert_served_elsewhere("stall", header, reply)
        [e] = cooldown.entries()
        self.assertEqual((e["kind"], e["strikes"]), ("rate_limit", 1))   # an early give-up adds no evidence

    def test_a_turn_begun_after_the_refusal_keeps_its_full_limit(self):
        cooldown.note("codex", "gpt-test", "rate_limit")
        with mock.patch.object(codex_bridge, "CHECK_STALL_S", 2.5, create=True), \
                mock.patch.object(codex_bridge, "COOLING_STALL_S", 0.2):
            t0 = time.time()
            self.raw(self.one_shot("stall: may `ls` run?"))
        self.assertGreaterEqual(time.time() - t0, 2.5)                   # the probe, or the last route left

    # --- other tool-less one-shots (#191): moved too, on longer limits
    def test_only_a_safety_check_gets_the_short_silence_limit(self):
        with mock.patch.object(codex_bridge, "CHECK_STALL_S", 0.5, create=True), \
                mock.patch.object(codex_bridge, "ONE_SHOT_STALL_S", 3.0):
            t0 = time.time()
            header, reply = self.raw(self.other("stall: summarise this"))
            self.assertGreaterEqual(time.time() - t0, 3.0)
            self.assert_served_elsewhere("stall", header, reply)
            self.calls.clear()
            cooldown.reset()
            t0 = time.time()
            self.raw(self.one_shot("stall: may `ls` run?"))
            self.assertLess(time.time() - t0, 3.0)

    def test_another_one_shot_is_not_given_up_early_when_the_model_cools(self):
        with mock.patch.object(codex_bridge, "ONE_SHOT_STALL_S", 3.0), \
                mock.patch.object(codex_bridge, "COOLING_STALL_S", 0.2):
            threading.Timer(0.7, cooldown.note, ("codex", "gpt-test", "rate_limit")).start()
            t0 = time.time()
            self.raw(self.other("stall: summarise this"))
        self.assertGreaterEqual(time.time() - t0, 3.0)

    def test_another_one_shot_is_still_moved_at_a_429_or_capacity_error(self):
        for kind, text in (("rate_limit", "throttle: summarise"), ("capacity", "at capacity: summarise")):
            with self.subTest(kind), mock.patch.object(codex_bridge, "ONE_SHOT_STALL_S", 30.0):
                for seen in (self.calls, self.made, self.notes):
                    seen.clear()
                cooldown.reset()
                self.assert_served_elsewhere(kind, *self.raw(self.other(text)))

    def test_a_replacement_on_codex_keeps_the_limit_of_its_request(self):
        self.second = dict(CODEX_ROUTE, model="gpt-other", route_id="r-other",
                           route={"chosen": {"lane": "codex", "provider": "codex-cli", "model": "gpt-other"}})
        with mock.patch.object(codex_bridge, "CHECK_STALL_S", 0.5, create=True), \
                mock.patch.object(codex_bridge, "ONE_SHOT_STALL_S", 4.0):
            t0 = time.time()
            self.error_of(self.one_shot("stall: may `ls` run?"))         # both models are silent
        self.assertLess(time.time() - t0, 4.0)
        self.assertEqual(len(self.made), 2)

    def test_the_replacement_keeps_the_clients_own_exclusions(self):
        header, reply = self.raw(self.one_shot("throttle: may `ls` run?"),
                                 headers={provider_server.EXCLUDE_MODEL_HEADER: "claude-opus-5-5",
                                          routing.AVOID_MODEL_HEADER: "claude-sonnet-5"})
        self.assert_served_elsewhere("rate_limit", header, reply)
        excluded = set((self.calls[1].get("exclude_model") or "").split(","))
        self.assertEqual(excluded, {"claude-opus-5-5"})
        self.assertEqual(self.calls[1].get("avoid_model"), "claude-sonnet-5")

    def test_a_pinned_one_shot_is_not_moved(self):
        self.first = dict(CODEX_ROUTE, band="pin", pinned=True)
        header, reply = self.raw(self.other("throttle recover: may `ls` run?"))
        self.assertEqual(header, "codex-cli/gpt-test band=pin id=r-codex")
        self.assertEqual(reply["content"][0]["text"], "echo: throttle recover: may `ls` run?")   # Codex's own answer
        self.assertEqual(len(self.calls), 1)                                           # never routed again
        self.assertFalse(Path(self.claude_argv_file).exists())
        self.assertEqual(len(self.made), 1)
        self.assertTrue(cooldown.cooling("codex", "gpt-test"))                        # the evidence still counts

    def test_a_tool_using_conversation_is_left_to_the_cli_retries(self):
        header, reply = self.raw({"tools": [READ_TOOL], "messages": [{"role": "user", "content": "throttle recover"}]})
        self.assertEqual(header, "codex-cli/gpt-test band=R2 id=r-codex")
        self.assertEqual(reply["content"], [{"type": "text", "text": "echo: throttle recover"}])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.made), 1)
        self.assertEqual(len(self.reg.sessions), 1)                                    # the conversation is untouched
        self.assertTrue(self.made[0].proc.poll() is None and not self.made[0]._closed)
        self.assertTrue(cooldown.cooling("codex", "gpt-test"))
        self.assertEqual(self.notes, [])

    def test_no_verdict_is_invented_when_no_other_route_qualifies(self):
        self.second = {"error": "every route is spent"}
        code, message = self.error_of(self.one_shot("throttle: may `ls` run?"))
        self.assertIn(code, (502, 529))
        self.assertNotIn("echo", message)
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(Path(self.claude_argv_file).exists())
        [codex] = self.made
        self.assertTrue(codex._closed and self.exited(codex))
        self.assertEqual(self.reg.sessions, {})

    def test_a_failed_replacement_is_an_error_never_a_verdict(self):
        self.second = dict(CLAUDE_ROUTE)
        with mock.patch.dict(os.environ, {"FAKE_CLAUDE_STALL": "1"}):                 # the replacement CLI hangs
            code, message = self.error_of(self.one_shot("throttle: may `ls` run?"))
        self.assertIn(code, (502, 529))
        self.assertNotIn("echo", message)
        codex, claude = self.made
        self.assertTrue(codex._closed and claude._closed and self.exited(codex) and self.exited(claude))

    def test_a_completed_codex_turn_ends_the_models_cool_down(self):
        cooldown.note("codex", "gpt-test", "rate_limit")
        self.raw({"tools": [READ_TOOL], "messages": [{"role": "user", "content": "hi"}]})
        self.assertFalse(cooldown.cooling("codex", "gpt-test"))

    # --- the client's own wait bounds a movable one-shot's replacement
    def wait(self, seconds, turn=30.0):
        for p in (mock.patch.object(provider_server, "client_wait_s", lambda tokens: seconds, create=True),
                  mock.patch.object(provider_server, "TURN_TIMEOUT_S", turn)):
            p.start()
            self.addCleanup(p.stop)

    def assert_released(self):
        for s in self.made:
            self.assertTrue(s._closed and self.exited(s))
        deadline = time.time() + 5                       # the request's own finally runs after its answer is sent
        while self.reg.admission_view()["resident"] and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual((self.reg.sessions, self.reg.admission_view()["resident"]), ({}, {}))

    def test_a_hung_replacement_is_stopped_at_the_clients_deadline(self):
        self.wait(3.0)
        t0 = time.time()
        with mock.patch.dict(os.environ, {"FAKE_CLAUDE_STALL": "1"}):
            code, message = self.error_of(self.one_shot("throttle: may `ls` run?"))
        took = time.time() - t0
        self.assertEqual(code, 529)
        self.assertIn("timed out", message)
        self.assertTrue(2.5 < took < 12.0, took)
        self.assertEqual(len(self.made), 2)
        self.assert_released()

    def test_a_replacement_that_answers_inside_the_clients_wait_is_returned(self):
        self.wait(10.0)
        header, reply = self.raw(self.one_shot("stall: may `ls` run?"))
        self.assert_served_elsewhere("stall", header, reply)
        self.assert_released()

    def test_no_replacement_starts_once_the_first_attempt_used_the_time_up(self):
        self.wait(0.5)                                                   # the stall limit is 1 s here
        code, message = self.error_of(self.one_shot("stall: may `ls` run?"))
        self.assertEqual((code, len(self.calls), len(self.made)), (529, 1, 1))       # nor routed
        self.assertIn("timed out", message)
        self.assert_released()

    def test_a_slow_reroute_is_not_waited_for_and_starts_nothing(self):
        self.wait(2.0)
        go = threading.Event()
        self.addCleanup(go.set)
        router = self.reg.router

        def slow(body, client, **kw):
            route = router(body, client, **kw)
            if len(self.calls) > 1:
                go.wait(15)
            return route
        self.reg.router = slow
        t0 = time.time()
        code, _ = self.error_of(self.one_shot("throttle: may `ls` run?"))
        self.assertLess(time.time() - t0, 10.0)
        self.assertEqual((code, len(self.made)), (529, 1))
        go.set()
        time.sleep(0.3)
        self.assertEqual(len(self.made), 1)                              # the late route starts nothing
        self.assert_released()

    def test_a_replacement_hung_in_its_start_up_is_stopped_too(self):
        self.wait(2.0)
        self.second = dict(CODEX_ROUTE, model="gpt-other", route_id="r-other",
                           route={"chosen": {"lane": "codex", "provider": "codex-cli", "model": "gpt-other"}})
        call, started = codex_bridge.CodexSession._call, []

        def hang(s, method, *args, **kw):
            if method == "thread/start" and self.made:
                started.append(s)
                with s._cv:
                    s._cv.wait_for(lambda: s._closed or s._exited is not None, timeout=20)
                raise BridgeError("exited")
            return call(s, method, *args, **kw)
        t0 = time.time()
        with mock.patch.object(codex_bridge.CodexSession, "_call", hang):
            code, _ = self.error_of(self.one_shot("throttle: may `ls` run?"))
        self.assertLess(time.time() - t0, 12.0)
        self.assertEqual((code, len(started)), (529, 1))
        self.assertTrue(self.exited(started[0]))
        self.assert_released()

    def test_a_child_side_query_gets_no_second_fallback_after_the_deadline(self):
        self.wait(3.0)
        self.first["side_query_fallback_allowed"] = True
        with mock.patch.dict(os.environ, {"FAKE_CLAUDE_STALL": "1"}):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.raw(dict(self.one_shot("throttle: may `ls` run?"), model="claude-opus-5-5"),
                         headers={provider_server.RUN_ID_HEADER: "t20261203000000-aaaaaaaa"})
        self.assertEqual((caught.exception.code, len(self.made)), (529, 2))
        self.assert_released()

    def test_a_movable_one_shot_is_bounded_by_its_own_clients_wait(self):
        seen, now = [], time.monotonic()
        handler = SimpleNamespace(server=SimpleNamespace(registry=self.reg), _arrived=now)
        check, other = self.one_shot("x"), self.other("x")
        for body, one_shot, pinned in ((check, True, False), (other, True, False), (check, True, True),
                                       (other, False, False)):
            session = SimpleNamespace(route=dict(CODEX_ROUTE, **({"pinned": True} if pinned else {})))
            with mock.patch.object(quota_move, "move", lambda *a, **kw: seen.append(kw)):
                provider_server.Handler._quota_fallback(handler, session, anthropic_wire.parse_request(body), body,
                                                        provider_server.ANTHROPIC, BridgeError("x"), pick=None,
                                                        floor=None, one_shot=one_shot, timeout=1000.0)
        self.assertEqual([kw["timeout"] for kw in seen], [1000.0] * 4)
        self.assertEqual([kw.get("until") for kw in seen], [now + 60.0, now + 300.0, None, None])


class ClientWaitTests(unittest.TestCase):
    def test_the_wait_follows_the_clients_formula(self):
        self.assertEqual([timeouts.client_wait_s(n) for n in (0, 50_000, 50_001, 100_000, 100_001, 350_000, 2_000_000)],
                         [60, 60, 70, 70, 80, 120, 120])

    def test_a_moved_safety_check_fits_the_clients_shortest_wait(self):
        # docs/CODEX-BURST-LIMIT.md "What the client waits": S1 for the request and for its re-route (3-4 s each), both
        # backends' starts (about 2 s together) and a replacement answer (5-15 s) inside 60 s.
        self.assertLessEqual(4 + 2 + codex_bridge.CHECK_STALL_S + 4 + 15, 60)
        self.assertGreaterEqual(codex_bridge.CHECK_STALL_S, 20)          # not so short that normal answers are cut
        self.assertLess(codex_bridge.COOLING_STALL_S, codex_bridge.CHECK_STALL_S)

    def test_another_moved_one_shot_fits_route_tasks_wait(self):
        self.assertEqual(timeouts.ONE_SHOT_WAIT_S, subagent_mcp.DEFAULT_TIMEOUT_S)
        # two S1 calls at their own limit, both backends' starts and the slowest long answer measured (131 s) fit
        self.assertLessEqual(15 + 2 + codex_bridge.ONE_SHOT_STALL_S + 15 + 131, timeouts.ONE_SHOT_WAIT_S)
        self.assertGreater(codex_bridge.ONE_SHOT_STALL_S, 71)            # the CLI's first visible 429 (63-71 s) comes first

    def test_a_safety_check_is_recognised_by_the_shape_claude_code_sends(self):
        for name in ("with_claude_md", "without_claude_md"):
            for shape in SHAPES[name]:
                self.assertTrue(anthropic_wire.parse_request(recorded(shape)).safety_check)
        for content in ("x", "<transcript> in a summary", [{"type": "text", "text": "<transcript>\n"},
                                                           {"type": "text", "text": "a"}, {"type": "text", "text": "b"}]):
            turn = anthropic_wire.parse_request({"messages": [{"role": "user", "content": content}]})
            self.assertFalse(turn.safety_check)


class RerouteThreadTests(unittest.TestCase):
    def test_a_reroute_given_up_on_ends_with_its_s1_call(self):
        with socket.create_server(("127.0.0.1", 0)) as s1:               # takes the connection and never answers
            end = time.monotonic() + 0.5

            def left():
                if time.monotonic() >= end:
                    raise quota_move.QuotaUnavailable("late")
                return end - time.monotonic()
            with mock.patch.object(core, "S1_URL", f"http://127.0.0.1:{s1.getsockname()[1]}"), \
                    mock.patch.object(core, "S1_TIMEOUT_S", 5.0):
                with self.assertRaises(quota_move.QuotaUnavailable):
                    quota_move._bounded(lambda: core.decide_s1("x"), left)
                for t in [t for t in threading.enumerate() if t.name == "cortados-reroute"]:
                    t.join(1.0)
                    self.assertFalse(t.is_alive())


class AccountMoveTests(unittest.TestCase):
    def test_same_model_on_another_account_is_a_valid_burst_replacement(self):
        import contextlib
        old = SimpleNamespace(route=CODEX_ROUTE, history=[], close=mock.Mock())
        replacement_route = dict(CODEX_ROUTE, provider="codex-cli#b",
                                 route={"chosen": {"lane": "codex#b", "provider": "codex-cli#b",
                                                    "model": "gpt-test"}})
        new = SimpleNamespace(lock=threading.Lock(), close=mock.Mock(), rebuild_budget=None,
                              send_user=mock.Mock(), run_turn=mock.Mock(return_value="answer"))
        reg = SimpleNamespace(moving=lambda *a, **kw: contextlib.nullcontext(None),
                              _new=mock.Mock(return_value=new))
        choose = mock.Mock(return_value=replacement_route)
        body = {"messages": [{"role": "user", "content": "hello"}]}
        turn = anthropic_wire.parse_request(body)
        with mock.patch.object(quota_move, "_record_burst"):
            got = quota_move.move(reg, old, turn, body, provider_server.ANTHROPIC,
                                  codex_bridge.CodexThrottled("rate_limit", "gpt-test"), choose=choose,
                                  timeout=10, one_shot=True)
        self.assertEqual(got, (new, "answer"))
        new.lock.release()
        choose.assert_called_once_with(exclude_route=("codex-cli", "gpt-test"), band="R2")


class ThrottleKindTests(unittest.TestCase):
    def test_the_live_shapes_are_classified(self):
        self.assertEqual(codex_bridge.throttle_kind(LIVE_429), "rate_limit")
        self.assertEqual(codex_bridge.throttle_kind(LIVE_CAPACITY), "capacity")
        self.assertEqual(codex_bridge.throttle_kind({"additionalDetails": "exceeded retry limit, last status: 429 Too Many Requests"}),
                         "rate_limit")
        for other in (LIVE_403, LIVE_TLS, {"message": "x", "codexErrorInfo": "usageLimitExceeded"},
                      {"message": "request timed out"}, {}, None, "429"):
            self.assertIsNone(codex_bridge.throttle_kind(other), other)

    def test_the_failure_is_categorised_for_the_record(self):
        diag = provider_server.failure_diagnostic(codex_bridge.CodexThrottled("rate_limit", "gpt-test"))
        self.assertTrue(diag.startswith("codex_throttled: "), diag)
        self.assertNotIn("gpt-test", diag)                                             # fixed text, never the model
        diag = provider_server.failure_diagnostic(codex_bridge.CodexThrottled("stall", "gpt-test"))
        self.assertTrue(diag.startswith("backend_timeout: "), diag)
        exc = codex_bridge.CodexThrottled("capacity", "gpt-test")
        self.assertIsInstance(exc, ThrottledTurn)
        self.assertIsInstance(exc, BridgeError)
        self.assertEqual((exc.kind, exc.model), ("capacity", "gpt-test"))


class SafetyFilterMemoryTests(unittest.TestCase):
    def test_memory_is_bounded_expires_and_does_not_refresh_on_read(self):
        with mock.patch.object(safety_filter, "_runs", safety_filter.OrderedDict()), \
                mock.patch.object(safety_filter, "MAX_RUNS", 2), \
                mock.patch.object(safety_filter.time, "monotonic", return_value=0) as now:
            for run in ("a", "b", "c"):
                safety_filter.prefers_claude(run, remember=True)
            self.assertFalse(safety_filter.prefers_claude("a"))
            self.assertTrue(safety_filter.prefers_claude("b"))
            now.return_value = safety_filter.TTL_S
            self.assertFalse(safety_filter.prefers_claude("b"))
            self.assertEqual(len(safety_filter._runs), 0)

    def test_only_exact_structured_filter_on_checks_qualifies(self):
        for error in ({}, {"message": "possible cybersecurity risk"},
                      {"codexErrorInfo": "usageLimitExceeded"},
                      {"codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 403}}},
                      {"codexErrorInfo": "contentFilter extra"}):
            safety_filter.check(error, safety_check=True)
        safety_filter.check({"codexErrorInfo": "contentFilter"}, safety_check=False)
        with self.assertRaises(safety_filter.SafetyContentFilter):
            safety_filter.check({"codexErrorInfo": "contentFilter"}, safety_check=True)


class CooldownTests(unittest.TestCase):
    def setUp(self):
        cooldown.reset()
        self.addCleanup(cooldown.reset)

    def test_a_note_starts_a_cool_down_for_that_model_only(self):
        window = cooldown.note("codex", "gpt-6-astra", "rate_limit", now=1000.0)
        self.assertEqual(window, cooldown.BASE_S)
        self.assertTrue(cooldown.cooling("codex", "gpt-6-astra", now=1000.0 + cooldown.BASE_S - 1))
        self.assertFalse(cooldown.cooling("codex", "gpt-6-astra", now=1000.0 + cooldown.BASE_S))
        self.assertFalse(cooldown.cooling("codex", "gpt-5.6-luna", now=1000.0))
        self.assertFalse(cooldown.cooling("codex#b", "gpt-6-astra", now=1000.0))
        self.assertEqual(cooldown.models(now=1000.0), ["gpt-6-astra"])
        self.assertEqual(cooldown.models(now=1000.0 + cooldown.BASE_S), [])

    def test_repeated_refusals_lengthen_the_cool_down_up_to_the_cap(self):
        windows, t = [], 1000.0
        for _ in range(6):
            windows.append(cooldown.note("codex", "m", "rate_limit", now=t))
            t += windows[-1]                            # refused again as soon as it is tried again
        self.assertEqual(windows, [120.0, 240.0, 480.0, 600.0, 600.0, 600.0])
        self.assertEqual(cooldown.MAX_S, 600.0)       # the vendor's own retry cadence, never longer

    def test_a_refusal_long_after_the_last_starts_over(self):
        cooldown.note("codex", "m", "rate_limit", now=1000.0)
        cooldown.note("codex", "m", "rate_limit", now=1000.0 + cooldown.BASE_S)
        self.assertEqual(cooldown.note("codex", "m", "rate_limit", now=1000.0 + cooldown.BASE_S + cooldown.MEMORY_S + 300),
                         cooldown.BASE_S)

    def test_a_completed_turn_clears_the_record(self):
        cooldown.note("codex", "m", "rate_limit", now=1000.0)
        cooldown.note("codex", "m", "rate_limit", now=1200.0)
        self.assertTrue(cooldown.clear("codex", "m"))
        self.assertFalse(cooldown.cooling("codex", "m", now=1201.0))
        self.assertFalse(cooldown.clear("codex", "m"))
        self.assertEqual(cooldown.note("codex", "m", "capacity", now=1300.0), cooldown.BASE_S)   # strikes reset too

    def test_a_stall_cools_for_a_shorter_first_window_and_lengthens_if_it_repeats(self):
        windows, t = [], 1000.0
        for _ in range(6):
            windows.append(cooldown.note("codex", "m", "stall", now=t))
            t += windows[-1]
        self.assertEqual(windows, [60.0, 120.0, 240.0, 480.0, 600.0, 600.0])

    def test_one_herd_of_refusals_is_one_strike(self):
        for i in range(5):
            cooldown.note("codex", "m", "stall", now=1000.0 + i)
        [e] = cooldown.entries(now=1000.0)
        self.assertEqual((e["strikes"], e["left_s"]), (1, 60.0))
        cooldown.note("codex", "m", "rate_limit", now=1010.0)            # harder evidence lengthens the same strike
        cooldown.note("codex", "m", "stall", now=1011.0)                 # and weaker evidence never shortens it
        [e] = cooldown.entries(now=1010.0)
        self.assertEqual((e["kind"], e["strikes"], e["left_s"]), ("rate_limit", 1, 120.0))

    def test_only_a_turn_begun_after_the_refusal_clears_it(self):
        cooldown.note("codex", "m", "stall", now=1000.0)
        self.assertFalse(cooldown.clear("codex", "m", since=990.0))      # admitted before the throttle: says nothing
        self.assertTrue(cooldown.cooling("codex", "m", now=1001.0))
        self.assertTrue(cooldown.clear("codex", "m", since=1001.0))
        self.assertFalse(cooldown.cooling("codex", "m", now=1001.0))

    def test_after_the_window_one_probe_at_a_time_returns(self):
        cooldown.note("codex", "m", "stall", now=1000.0)
        first, second = object(), object()
        self.assertEqual(cooldown.avoid(first, now=1030.0), [("codex", "m")])       # cooling: nobody
        self.assertEqual(cooldown.avoid(first, now=1060.0), [])          # over: one caller probes
        self.assertEqual(cooldown.avoid(second, now=1060.0), [("codex", "m")])      # the rest stay off it
        cooldown.release(first, None)                                    # it was routed elsewhere: the probe is free
        self.assertEqual(cooldown.avoid(second, now=1061.0), [])
        cooldown.release(second, ("codex", "m"))                         # it took the model: the probe stays out
        self.assertEqual(cooldown.avoid(first, now=1062.0), [("codex", "m")])
        self.assertEqual(cooldown.avoid(first, now=1061.0 + cooldown.PROBE_LEASE_S), [])   # a lost probe is replaced
        cooldown.clear("codex", "m")
        self.assertEqual(cooldown.avoid(second, now=1130.0), [])         # a clean probe lets everyone back

    def test_a_failed_probe_cools_the_model_for_longer(self):
        cooldown.note("codex", "m", "stall", now=1000.0)
        probe = object()
        self.assertEqual(cooldown.avoid(probe, now=1060.0), [])
        cooldown.release(probe, ("codex", "m"))
        self.assertEqual(cooldown.note("codex", "m", "stall", now=1085.0), 120.0)
        self.assertEqual(cooldown.avoid(object(), now=1200.0), [("codex", "m")])
        self.assertEqual(cooldown.avoid(object(), now=1205.0), [])

    def test_an_unused_record_is_forgotten(self):
        cooldown.note("codex", "m", "stall", now=1000.0)
        self.assertEqual(cooldown.avoid(object(), now=1000.0 + cooldown.MEMORY_S + 1), [])
        self.assertEqual(cooldown.avoid(object(), now=1000.0 + cooldown.MEMORY_S + 1), [])

    def test_concurrent_callers_get_one_probe(self):
        cooldown.note("codex", "m", "stall", now=1000.0)
        got, gate = [], threading.Barrier(8)

        def ask():
            gate.wait()
            got.append(cooldown.avoid(object(), now=1060.0))
        ts = [threading.Thread(target=ask) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted(got), [[]] + [[("codex", "m")]] * 7)

    def test_entries_describe_the_state_for_the_record(self):
        cooldown.note("codex", "m", "capacity", now=1000.0)
        [e] = cooldown.entries(now=1000.0)
        self.assertEqual((e["lane"], e["model"], e["kind"], e["strikes"]), ("codex", "m", "capacity", 1))
        self.assertEqual(e["left_s"], cooldown.BASE_S)


class CooldownRoutingTests(unittest.TestCase):
    """The cool-down is a routing exclusion of the soft kind (routing._choose's avoidance, #95): avoided while another
    route clears the band, relaxed and recorded when none does, never a refusal, never a usage mark."""

    def setUp(self):
        self._keep = (core.STATE, core.lane_health, core.decide)
        core.STATE = Path(tempfile.mkdtemp(prefix="cortados-codex-burst-"))     # never the live router.db
        core.lane_health = lambda: {}
        core.decide = lambda text, ctx=None: {"answers": dict(EASY), "degraded": False, "engine": "s1-test", "engine_ms": 1}
        routing.execution_routing._scores.clear()
        cooldown.reset()
        self.addCleanup(cooldown.reset)

    def tearDown(self):
        core.STATE, core.lane_health, core.decide = self._keep

    def choose(self, conversation_id, **kw):
        body = {"model": "cortados", "messages": [{"role": "user", "content": "rename a variable"}]}
        return routing.choose(core, body, client="claude-cli", conversation_id=conversation_id, claude_bin="python3",
                              codex_bin="python3", **kw)

    def hard_rules(self, r):
        with sqlite3.connect(core.STATE / "router.db") as db:
            row = db.execute("SELECT hard_rules, exclude_relaxed FROM routes WHERE turn_id=?", (r["route_id"],)).fetchone()
        return json.loads(row[0]), (json.loads(row[1]) if row[1] else None)

    def test_remembered_safety_check_uses_normal_claude_selection(self):
        with mock.patch.object(safety_filter, "_runs", safety_filter.OrderedDict()):
            safety_filter.prefers_claude("run-a", remember=True)
            r = routing.choose(core, classifier(["may ls run?"]), run_id="run-a",
                               client="claude-cli", conversation_id="safety", claude_bin="python3", codex_bin="python3")
            self.assertNotIn("error", r)
            self.assertEqual(r["provider"].split("#")[0], "claude-cli")
            self.assertFalse(r.get("pinned"))
            self.assertTrue(r.get("side_query_fallback_allowed"))
            self.assertGreaterEqual(r["band"], routing.child_model_band(core, "claude-sonnet-5", side_query=True))
            rules, _ = self.hard_rules(r)
            self.assertTrue(any("safety_content_filter" in rule for rule in rules))
            with mock.patch.object(routing, "_choose", return_value={}) as choose:
                self.choose("ordinary", run_id="run-a")
                self.assertNotIn("safety_claude", choose.call_args.kwargs)
                routing.choose(core, classifier(["may ls run?"]), run_id="run-b",
                               client="claude-cli", conversation_id="other-run")
                self.assertNotIn("safety_claude", choose.call_args.kwargs)

    def test_remembered_safety_check_does_not_rearm_a_retry(self):
        with mock.patch.object(safety_filter, "_runs", safety_filter.OrderedDict()):
            safety_filter.prefers_claude("run-a", remember=True)
            for flags in ({}, {"side_query_fallback": True}, {"safety_claude": True}):
                with self.subTest(flags=flags):
                    r = routing.choose(core, classifier(["may ls run?"]), run_id="run-a",
                                       client="claude-cli", conversation_id="retry",
                                       claude_bin="python3", codex_bin="python3", **flags)
                    self.assertNotIn("error", r)
                    self.assertEqual(r["provider"].split("#")[0], "claude-cli")
                    self.assertEqual(r.get("side_query_fallback_allowed"), not flags)

    def test_safety_filter_has_no_codex_or_haiku_escape(self):
        with mock.patch.object(routing, "served_routes", return_value=(
                ("codex-cli", "gpt-5.4"), ("claude-cli", "claude-haiku-4-5"))):
            r = routing.choose(core, classifier(["may ls run?"]), safety_claude=True,
                               client="claude-cli", conversation_id="empty", claude_bin="python3", codex_bin="python3")
            self.assertIn("error", r)

    def test_a_cooling_model_is_avoided_while_another_route_qualifies(self):
        free = self.choose("free")
        self.assertNotIn("error", free)
        lane = free["route"]["chosen"]["lane"]
        cooldown.note(lane, free["model"], "rate_limit")
        routing.execution_routing._scores.clear()
        kept_off = self.choose("kept-off")
        self.assertNotIn("error", kept_off)
        self.assertNotEqual(routing.model_key(kept_off["model"]), routing.model_key(free["model"]))
        self.assertNotIn("exclude_relaxed", kept_off)
        rules, relaxed = self.hard_rules(kept_off)
        self.assertTrue(any("cooling down" in rule and free["model"] in rule for rule in rules), rules)
        self.assertIsNone(relaxed)

    def test_when_every_qualifying_route_is_cooling_the_least_bad_one_is_taken_and_recorded(self):
        free = self.choose("free")
        self.assertNotIn("error", free)
        lane, model = free["route"]["chosen"]["lane"], free["model"]
        cooldown.note(lane, model, "rate_limit")
        routing.execution_routing._scores.clear()
        with mock.patch.object(routing, "served_routes", return_value=((free["provider"], model),)):
            r = self.choose("only-one")
        self.assertNotIn("error", r)                                                   # never a refusal
        self.assertEqual(routing.model_key(r["model"]), routing.model_key(model))
        self.assertEqual(r["exclude_relaxed"]["avoided"], [model])
        self.assertIn(r["exclude_relaxed"]["reason"], ("no other route available", "no other route clears the band"))
        _, relaxed = self.hard_rules(r)
        self.assertEqual(relaxed, r["exclude_relaxed"])

    def test_a_pin_to_a_cooling_model_still_runs(self):
        served = sorted(m for p, m in routing.served_routes(core) if p == "codex-cli")
        self.assertTrue(served)
        cooldown.note("codex", served[0], "rate_limit")
        body = {"model": f"sub/{served[0]}", "messages": [{"role": "user", "content": "x"}]}
        r = routing.choose(core, body, client="claude-cli", conversation_id="pin", claude_bin="python3", codex_bin="python3")
        self.assertNotIn("error", r)
        self.assertEqual((r["model"], r["pinned"]), (served[0], True))

    def test_when_the_window_ends_one_request_returns_and_the_rest_stay_off(self):
        free = self.choose("free")
        lane, model = free["route"]["chosen"]["lane"], free["model"]
        cooldown.note(lane, model, "stall", now=time.monotonic() - cooldown.STALL_BASE_S)      # the window just ended
        got = []
        for i in range(3):
            routing.execution_routing._scores.clear()
            got.append(self.choose(f"after-{i}"))
        self.assertEqual([routing.model_key(r["model"]) == routing.model_key(model) for r in got], [True, False, False])
        cooldown.clear(lane, model)
        routing.execution_routing._scores.clear()
        self.assertEqual(self.choose("clean")["model"], model)

    def test_a_request_routed_elsewhere_gives_its_probe_back(self):
        free = self.choose("free")
        lane, model = free["route"]["chosen"]["lane"], free["model"]
        cooldown.note(lane, model, "stall", now=time.monotonic() - cooldown.STALL_BASE_S)
        routing.execution_routing._scores.clear()
        self.assertNotEqual(self.choose("elsewhere", exclude_model=model)["model"], model)
        with mock.patch.object(routing.execution_routing, "select", side_effect=RuntimeError("boom")), \
                self.assertRaises(RuntimeError):
            self.choose("failed")
        routing.execution_routing._scores.clear()
        self.assertEqual(self.choose("probe")["model"], model)

    def test_the_cool_down_marks_no_usage(self):
        from cortados_router import scarcity
        with mock.patch.object(scarcity, "_write_cache", side_effect=AssertionError("a cool-down must not touch the usage cache")):
            cooldown.note("codex", "gpt-6.1-sol", "rate_limit")
            self.assertTrue(cooldown.cooling("codex", "gpt-6.1-sol"))


if __name__ == "__main__":
    unittest.main()
