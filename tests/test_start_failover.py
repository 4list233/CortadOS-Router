"""#198: a backend that fails to START (an outage: no model turn began, nothing reached the client) is replaced once by
another lane the normal rules choose, and the failed lane cools down. A pin, a login or isolation refusal and any
failure after the start are never moved. Fakes only; no vendor CLI is opened."""
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from cortados_router import core
from cortados_router.provider import bridge, codex_bridge, cooldown, routing, timeouts
from cortados_router.provider import server as provider_server
from cortados_router.provider.server import ProviderServer, Registry
from tests.provider_fakes import setUpModule, tearDownModule  # noqa: F401  (FAKE_* reach the fake CLIs, #106)
from tests.test_codex_burst_limit import CLAUDE_ROUTE, CODEX_ROUTE, EASY, FAKE_CLAUDE, FAKE_CODEX, READ_TOOL, TOKEN
from tests.test_side_query_cache import classifier

OUTAGE = {"account/read": {"code": -32603, "message": "workspace routing discovery timed out"}}
RUN = "t20261204000000-aaaaaaaa"


class StartFailoverTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.mkdtemp()
        home = os.path.join(self.scratch, "codex-home")
        os.mkdir(home)
        Path(home, "config.toml").write_text('model = "gpt-test"\n')
        for p in (mock.patch.object(provider_server, "TURN_TIMEOUT_S", 10.0),
                  mock.patch.object(codex_bridge, "CODEX_SETTLE_S", 0.3)):
            p.start()
            self.addCleanup(p.stop)
        cooldown.reset()
        self.addCleanup(cooldown.reset)
        self.first, self.second = dict(CODEX_ROUTE), dict(CLAUDE_ROUTE)
        self.calls = []                                 # (routing body, keyword arguments) of every router call

        def router(body, client, **kw):
            self.calls.append((body, kw))
            return dict(self.first if len(self.calls) == 1 else self.second)
        self.reg = Registry(gateway_url="", token=TOKEN, claude_bin=[sys.executable, str(FAKE_CLAUDE)],
                            codex_bin=[sys.executable, str(FAKE_CODEX)], codex_home=home, router=router,
                            executed=lambda route: self.executed.append(route["route_id"]))
        self.executed, self.notes = [], []
        self.reg.route_note = lambda rid, note: self.notes.append((rid, note)) or True
        self.httpd = ProviderServer(("127.0.0.1", 0), self.reg)
        self.url = self.reg.gateway_url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.stop)

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for s in list(self.reg.sessions.values()):
            self.reg.drop(s)

    def failing(self, how=OUTAGE, **env):
        p = mock.patch.dict(os.environ, {"FAKE_CODEX_START_FAIL": json.dumps(how), **env})
        p.start()
        self.addCleanup(p.stop)

    def body(self, text="hi", **kw):
        return {"tools": [READ_TOOL], "messages": [{"role": "user", "content": text}], **kw}

    def send(self, body, headers=None, path="/v1/messages"):
        """(status, x-cortados-route, the body's text)"""
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"content-type": "application/json", "authorization": f"Bearer {TOKEN}",
                                              "user-agent": "claude-cli/2.1.336 (external, cli)", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.headers.get("x-cortados-route"), r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, None, e.read().decode()

    def settled(self, sessions):
        """No reservation or process is left but `sessions` held conversations."""
        end = time.time() + 8
        while time.time() < end and (len(self.reg._backends) != sessions or self.reg._opening):
            self.reg.admission_view()
            time.sleep(0.05)
        self.assertEqual((len(self.reg.sessions), self.reg._opening, len(self.reg._backends)), (sessions, 0, sessions))

    def account_b(self):
        return dict(CODEX_ROUTE, provider="codex-cli#b", account="b", config_dir=self.reg.codex_home, route_id="r-b",
                    route={"chosen": {"lane": "codex#b", "provider": "codex-cli#b", "model": "gpt-test"}})

    def assert_moved(self, cause, got):
        status, header, text = got
        self.assertEqual((status, header), (200, "claude-cli/claude-test band=R2 id=r-claude"), text)
        self.assertIn("echo:", text)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1][0].get(routing.AVOID_LANE_KEY), "codex")
        self.assertEqual(self.executed, ["r-claude"])                    # only the route that ran is recorded as run
        self.assertEqual({rid for rid, _ in self.notes}, {"r-codex", "r-claude"})
        for _, note in self.notes:
            self.assertIn(f"backend_start: {cause} on codex/gpt-test", note)
        self.assertTrue(cooldown.cooling("codex", "any-model"))          # the lane, not one model
        self.assertFalse(cooldown.cooling("claude", "claude-test"))

    def assert_not_moved(self, got, *, cooled, text=""):
        status, _, message = got
        self.assertEqual(status, 502, message)
        self.assertIn(text, message)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(bool(cooldown.entries()), cooled)
        self.settled(0)

    # --- an outage at the start moves the turn once
    def test_an_internal_error_moves_the_conversation_and_it_continues_there(self):
        self.failing()
        who = {"x-claude-code-session-id": "3f1c2d7e-0000-4000-8000-000000000001"}
        got = self.send(self.body(), who)
        self.assert_moved("internal_error", got)
        self.settled(1)
        held = list(self.reg.sessions)
        reply = json.loads(got[2])["content"]
        status, header, text = self.send(dict(self.body(), messages=[
            {"role": "user", "content": "hi"}, {"role": "assistant", "content": reply}, {"role": "user", "content": "more"}]), who)
        self.assertEqual((status, header), (200, "claude-cli/claude-test band=R2 id=r-claude"), text)
        self.assertEqual((len(self.calls), list(self.reg.sessions)), (2, held))      # the same conversation, not re-routed

    def test_a_start_timeout_moves_the_turn(self):
        self.failing({"account/read": "hang"})
        with mock.patch.object(codex_bridge, "HANDSHAKE_S", 1.0):
            self.assert_moved("timeout", self.send(self.body()))

    def test_a_backend_that_dies_in_its_start_moves_the_turn(self):
        self.failing({"account/read": "exit"})
        self.assert_moved("exited", self.send(self.body()))

    def test_a_one_shot_moves_and_leaves_nothing_behind(self):
        self.failing()
        self.assert_moved("internal_error", self.send({"messages": [{"role": "user", "content": "summarise"}]}))
        self.settled(0)

    def test_a_streamed_turn_gets_one_clean_stream(self):
        self.failing()
        got = self.send(self.body(stream=True))
        self.assert_moved("internal_error", got)
        self.assertEqual((got[2].count("event: message_start"), got[2].count("event: error")), (1, 0))

    def test_the_second_choice_keeps_the_requests_own_rules(self):
        self.failing()
        self.assert_moved("internal_error", self.send(self.body(), {
            provider_server.EXCLUDE_MODEL_HEADER: "claude-opus-5-5", routing.AVOID_MODEL_HEADER: "claude-sonnet-5",
            routing.BAND_HEADER: "R2-R3", provider_server.MIN_LEFT_HEADER: "5"}))
        first, second = self.calls[0][1], self.calls[1][1]
        for key in ("exclude_model", "avoid_model", "band_window", "min_left_pct"):
            self.assertIn(key, first)
            self.assertEqual(first[key], second.get(key))

    # --- never moved
    def test_a_login_or_isolation_refusal_is_not_an_outage(self):
        internal = {"code": -32603, "message": "workspace routing discovery timed out"}
        for name, how, env in (("no login", {}, {"FAKE_CODEX_ACCOUNT": "null"}),
                               ("another account type", {}, {"FAKE_CODEX_ACCOUNT": '{"type": "apiKey"}'}),
                               ("an MCP server started", {}, {"FAKE_CODEX_LEAK_MCP": "1"}),
                               ("a writable sandbox", {}, {"FAKE_CODEX_SANDBOX": "workspaceWrite"}),
                               ("another model", {}, {"FAKE_CODEX_MODEL": "gpt-other"}),
                               ("an unreadable config", {"config/read": internal}, {}),
                               ("a home Codex exits on", {"initialize": "exit"}, {}),
                               ("a refusal in the outage's words",
                                {"account/read": dict(internal, code=-32600)}, {})):
            with self.subTest(name), mock.patch.dict(os.environ, {"FAKE_CODEX_START_FAIL": json.dumps(how), **env}):
                self.calls.clear()
                self.assert_not_moved(self.send(self.body()), cooled=False)

    def test_a_process_this_host_cannot_launch_is_not_a_lane_outage(self):
        self.reg.codex_bin = os.path.join(self.scratch, "no-such-codex")
        self.assert_not_moved(self.send(self.body()), cooled=False, text="cannot start")

    def test_a_pin_gets_a_clear_error(self):
        self.first.update(pinned=True, band="pin")
        self.failing()
        got = self.send(self.body())
        self.assert_not_moved(got, cooled=True, text="pinned")
        self.assertIn("workspace routing discovery timed out", got[2])
        self.assertEqual([rid for rid, _ in self.notes], ["r-codex"])

    def test_a_failure_after_the_start_is_not_moved(self):
        for name, how, text in (("the turn failed", {}, "fail"),
                                ("turn/start refused", {"turn/start": OUTAGE["account/read"]}, "hi")):
            with self.subTest(name), mock.patch.dict(os.environ, {"FAKE_CODEX_START_FAIL": json.dumps(how)}):
                self.calls.clear()
                self.assert_not_moved(self.send(self.body(text)), cooled=False)

    # --- bounded
    def test_both_lanes_failing_is_one_error_after_two_attempts(self):
        self.failing()
        self.second = self.account_b()
        status, _, text = self.send(self.body())
        self.assertEqual((status, len(self.calls)), (502, 2), text)
        self.assertEqual(text.count("workspace routing discovery timed out"), 2)      # both causes
        self.assertTrue(cooldown.cooling("codex", "x") and cooldown.cooling("codex#b", "x"))
        self.assertIn(("r-b", "backend_start: internal_error on codex#b/gpt-test; not moved"), self.notes)
        self.assertEqual(self.executed, [])
        self.settled(0)

    def test_nothing_else_qualifying_names_the_cause(self):
        self.failing()
        for second in ({"error": "every route is spent"}, dict(CODEX_ROUTE, model="gpt-other", route_id="r-other")):
            with self.subTest(second.get("model")):
                self.calls.clear()
                self.second = second
                status, _, text = self.send(self.body())
                self.assertEqual((status, len(self.calls)), (502, 2), text)
                self.assertIn("no other lane", text)
                self.assertIn("workspace routing discovery timed out", text)
                self.settled(0)

    def test_a_child_side_query_gets_no_third_start(self):
        self.failing()
        self.first["side_query_fallback_allowed"] = self.second["side_query_fallback_allowed"] = True
        self.second.update(self.account_b())
        status, _, _ = self.send({"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "x"}]},
                                 {provider_server.RUN_ID_HEADER: RUN})
        self.assertEqual((status, len(self.calls)), (502, 2))

    def test_a_one_shot_whose_client_gave_up_is_not_moved(self):
        self.failing()
        with mock.patch.object(provider_server, "ONE_SHOT_WAIT_S", 0.0):
            self.assert_not_moved(self.send({"messages": [{"role": "user", "content": "x"}]}), cooled=True)

    def test_a_run_that_ended_during_the_start_is_no_outage(self):
        self.failing()
        real = codex_bridge.CodexSession._handshake

        def ended(s, *a):
            self.reg.release_run(RUN)
            return real(s, *a)
        with mock.patch.object(codex_bridge.CodexSession, "_handshake", ended):
            status, _, _ = self.send(self.body(), {provider_server.RUN_ID_HEADER: RUN})
        self.assertGreaterEqual(status, 400)
        self.assertEqual((len(self.calls), cooldown.entries()), (1, []))

    def test_parallel_requests_stay_off_the_lane_while_it_cools(self):
        starts, lock = [], threading.Lock()

        def router(body, client, **kw):                 # what routing does with the cool-down
            off = {lane for lane, _ in cooldown.avoid(object())} | {body.get(routing.AVOID_LANE_KEY)}
            return dict(CLAUDE_ROUTE if "codex" in off else CODEX_ROUTE)
        self.reg.router = router
        real = codex_bridge.CodexSession._handshake

        def counted(s, *a):
            with lock:
                starts.append(s)
            return real(s, *a)
        self.failing()
        got = []
        with mock.patch.object(codex_bridge.CodexSession, "_handshake", counted):
            got.append(self.send(self.body("first")))
            ts = [threading.Thread(target=lambda i=i: got.append(self.send(self.body(f"p{i}")))) for i in range(6)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        self.assertEqual([g[0] for g in got], [200] * 7)
        self.assertEqual(len(starts), 1)                                 # the outage was discovered once

    # --- #198 review, blocker 1: one attempt budget for the whole request
    def second_start(self, then):
        """Codex's first start meets an outage; its second start does `then` (None: starts). Returns the start count."""
        real, starts = codex_bridge.CodexSession._handshake, []

        def handshake(s, *a):
            starts.append(s)
            if len(starts) == 1:
                raise bridge.BackendUnavailable("internal_error", "synthetic start outage")
            if then is not None:
                raise then
            return real(s, *a)
        p = mock.patch.object(codex_bridge.CodexSession, "_handshake", handshake)
        p.start()
        self.addCleanup(p.stop)
        return starts

    def three_routes(self, **extra):
        """First Codex, then Codex account b, then Claude: a third router call would reach Claude."""
        def router(body, client, **kw):
            self.calls.append((body, kw))
            return dict({1: self.first, 2: self.account_b()}.get(len(self.calls), CLAUDE_ROUTE), **extra)
        self.reg.router = router

    def assert_no_third_attempt(self, starts):
        status, header, text = self.send({"messages": [{"role": "user", "content": "throttle: summarise"}]})
        self.assertGreaterEqual(status, 400, text)
        self.assertEqual((len(self.calls), len(starts)), (2, 2))
        self.assertNotIn("claude-cli", header or "")
        self.settled(0)

    def test_a_429_on_the_lane_moved_to_is_the_answer(self):
        # Reviewer reproduction (review198_adversarial2.py, burst): no third attempt.
        self.three_routes()
        self.assert_no_third_attempt(self.second_start(None))

    def test_a_429_after_the_app_servers_own_outage_is_the_answer(self):
        # Reviewer reproduction (review198_adversarial.py): the outage as the app-server itself reports it (the fake
        # reads FAKE_CODEX_START_FAIL when its process starts, so the first backend is started under it).
        self.three_routes()
        starts, real = [], codex_bridge.CodexSession.__init__

        def init(s, *a, **kw):
            starts.append(s)
            with mock.patch.dict(os.environ, {"FAKE_CODEX_START_FAIL": json.dumps(OUTAGE if len(starts) == 1 else {})}):
                return real(s, *a, **kw)
        with mock.patch.object(codex_bridge.CodexSession, "__init__", init):
            self.assert_no_third_attempt(starts)
        self.assertIn(("r-codex", "backend_start: internal_error on codex/gpt-test; moved to codex#b/gpt-test (route r-b)"),
                      self.notes)

    def test_a_login_refusal_on_the_lane_moved_to_stays_visible(self):
        # Reviewer reproduction (review198_adversarial2.py, login): a child's side query gets no third lane either.
        self.three_routes(side_query_fallback_allowed=True)
        starts = self.second_start(bridge.BridgeError("synthetic login refusal"))
        status, _, text = self.send({"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "x"}]},
                                    {provider_server.RUN_ID_HEADER: RUN})
        self.assertEqual((status, len(self.calls), len(starts)), (502, 2, 2), text)
        self.assertIn("synthetic login refusal", text)
        self.settled(0)

    def test_a_turn_failure_on_the_lane_moved_to_gets_no_side_query_fallback(self):
        self.three_routes(side_query_fallback_allowed=True)
        self.second_start(None)
        status, _, text = self.send({"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "fail"}]},
                                    {provider_server.RUN_ID_HEADER: RUN})
        self.assertGreaterEqual(status, 400, text)
        self.assertEqual(len(self.calls), 2)

    def test_a_safety_check_filtered_on_the_lane_moved_to_is_an_error_never_an_approval(self):
        self.three_routes()
        self.second_start(None)
        status, header, text = self.send(classifier(["filter-check: may ls run?"], claude_md=False),
                                         {provider_server.RUN_ID_HEADER: RUN})
        self.assertGreaterEqual(status, 500, text)
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("echo:", text)
        self.settled(0)

    def test_without_a_start_outage_the_burst_move_is_unchanged(self):
        status, header, text = self.send({"messages": [{"role": "user", "content": "throttle: summarise"}]})
        self.assertEqual((status, header), (200, "claude-cli/claude-test band=R2 id=r-claude"), text)
        self.assertEqual(len(self.calls), 2)

    # --- #198 review: the start-up is bounded as a whole
    def test_a_slow_start_moves_within_the_whole_start_bound(self):
        self.failing({"account/read": "hang"})
        with mock.patch.object(timeouts, "START_TOTAL_S", 1.5):
            began = time.monotonic()
            got = self.send(self.body())
        self.assertLess(time.monotonic() - began, 10)
        self.assert_moved("timeout", got)

    def test_a_one_shots_first_start_leaves_part_of_its_clients_wait_for_the_move(self):
        self.failing({"account/read": "hang"})
        with mock.patch.object(provider_server, "ONE_SHOT_WAIT_S", 6.0), \
                mock.patch.object(timeouts, "START_MIN_S", 0.5):
            began = time.monotonic()
            got = self.send({"messages": [{"role": "user", "content": "summarise"}]})
        self.assertLess(time.monotonic() - began, 6)
        self.assert_moved("timeout", got)
        self.assertEqual(timeouts.first_start_s(60.0), 20.0)            # a safety check's shortest wait: 40 s left
        self.assertEqual(timeouts.first_start_s(10_000.0), timeouts.START_TOTAL_S)

    def test_a_backend_that_starts_ends_the_lanes_cool_down(self):
        cooldown.note("codex", cooldown.LANE, "start")
        self.assertEqual(self.send(self.body())[0], 200)
        self.assertFalse(cooldown.cooling("codex", "gpt-test"))


class LaneProbeTests(unittest.TestCase):
    """#198 review, blocker 2: a lane's probe is its start-up's for as long as that runs; never two testers.
    Times are offsets from this process's monotonic clock, which `starting` reads."""

    def setUp(self):
        cooldown.reset()
        self.addCleanup(cooldown.reset)
        self.t0 = time.monotonic() - 60                                        # the lane failed a minute ago
        cooldown.note("codex", cooldown.LANE, "start", now=self.t0)
        self.tester = object()
        self.assertEqual(cooldown.avoid(self.tester, now=self.t0 + 60), [])    # the window is over: one probe
        cooldown.release(self.tester, ("codex", "gpt-test"))

    def others(self, after):
        return cooldown.avoid(object(), now=self.t0 + after)

    def test_the_reviewers_reproduction_admits_no_second_tester(self):
        cooldown.reset()
        cooldown.note("codex", cooldown.LANE, "start", now=0)
        a, b = object(), object()
        self.assertEqual(cooldown.avoid(a, now=60), [])
        cooldown.release(a, ("codex", "test"))
        self.assertEqual(cooldown.avoid(b, now=121), [("codex", cooldown.LANE)])

    def test_a_running_start_keeps_the_probe_however_long_it_takes(self):
        with mock.patch.object(cooldown, "START_PROBE_LEASE_S", 1.0):
            cooldown.reset()
            cooldown.note("codex", cooldown.LANE, "start", now=self.t0)
            cooldown.avoid(self.tester, now=self.t0 + 60)
            cooldown.release(self.tester, ("codex", "gpt-test"))
            with cooldown.starting("codex"):
                self.assertEqual(self.others(60 + 30), [("codex", cooldown.LANE)])    # the lease is long over
            self.assertEqual(self.others(60 + 30), [])                                # given back at its end

    def test_every_end_of_the_start_settles_the_probe(self):
        with self.assertRaises(RuntimeError), cooldown.starting("codex"):              # a refusal: given back
            raise RuntimeError("login refused")
        second = object()
        self.assertEqual(cooldown.avoid(second, now=self.t0 + 61), [])
        cooldown.release(second, ("codex", "gpt-test"))
        with self.assertRaises(bridge.BackendUnavailable), cooldown.starting("codex"):   # an outage: a new window
            cooldown.note("codex", cooldown.LANE, "start", now=self.t0 + 62)
            raise bridge.BackendUnavailable("timeout", "x")
        self.assertEqual(self.others(70), [("codex", cooldown.LANE)])
        with cooldown.starting("codex"):                                               # a start: the record goes
            self.assertTrue(cooldown.clear("codex", cooldown.LANE))
        self.assertEqual(self.others(70), [])

    def test_a_decision_that_never_starts_gives_its_probe_back(self):
        self.assertEqual(self.others(61), [("codex", cooldown.LANE)])
        cooldown.drop_claims()
        self.assertEqual(self.others(61), [])

    def test_a_start_whose_owner_died_is_outlived(self):
        with cooldown.starting("codex"):
            self.assertEqual(self.others(60 + cooldown.START_HOLD_S - 5), [("codex", cooldown.LANE)])
            self.assertEqual(cooldown.avoid(object(), now=time.monotonic() + max(cooldown.START_HOLD_S, cooldown.START_PROBE_LEASE_S) + 1), [])

    def test_another_requests_start_does_not_give_the_testers_probe_back(self):
        claims = dict(cooldown._thread_claims())
        cooldown._thread_claims().clear()                                       # a start on another request's thread
        with cooldown.starting("codex"):
            pass
        cooldown._thread_claims().update(claims)
        self.assertEqual(self.others(61), [("codex", cooldown.LANE)])


class LaneCooldownRoutingTests(unittest.TestCase):
    """The lane's cool-down in real routing: soft, every model of the lane, over by itself."""

    def setUp(self):
        keep = (core.STATE, core.lane_health, core.decide)
        self.addCleanup(lambda: (setattr(core, "STATE", keep[0]), setattr(core, "lane_health", keep[1]),
                                 setattr(core, "decide", keep[2])))
        core.STATE = Path(tempfile.mkdtemp(prefix="cortados-start-"))
        core.lane_health = lambda: {}
        core.decide = lambda text, ctx=None: {"answers": dict(EASY), "degraded": False, "engine": "s1-test", "engine_ms": 1}
        cooldown.reset()
        self.addCleanup(cooldown.reset)

    def choose(self, cid, model="cortados", **flags):
        routing.execution_routing._scores.clear()
        return routing.choose(core, {"model": model, "messages": [{"role": "user", "content": "rename a variable"}], **flags},
                              client=f"c-{cid}", conversation_id=cid, claude_bin="python3", codex_bin="python3")

    def lane(self, r):
        self.assertNotIn("error", r)
        return r["route"]["chosen"]["lane"]

    def test_every_model_of_the_lane_is_avoided_and_one_probe_returns(self):
        lane = self.lane(self.choose("free"))
        cooldown.note(lane, cooldown.LANE, "start")
        off = self.choose("off")
        self.assertNotEqual(self.lane(off), lane)
        with sqlite3.connect(core.STATE / "router.db") as db:
            [rules] = db.execute("SELECT hard_rules FROM routes WHERE turn_id=?", (off["route_id"],)).fetchone()
        self.assertIn("failed to start", rules)
        cooldown.reset()
        cooldown.note(lane, cooldown.LANE, "start", now=time.monotonic() - cooldown.START_BASE_S)   # the window just ended
        self.assertEqual([self.lane(self.choose(f"after-{i}")) == lane for i in range(3)], [True, False, False])
        self.assertTrue(cooldown.clear(lane, cooldown.LANE))
        self.assertEqual(self.lane(self.choose("clean")), lane)

    def test_the_retrys_lane_is_avoided_without_a_cool_down(self):
        lane = self.lane(self.choose("free"))
        self.assertNotEqual(self.lane(self.choose("retry", **{routing.AVOID_LANE_KEY: lane})), lane)

    def test_the_retry_keeps_off_the_services_other_accounts_while_another_service_qualifies(self):
        cheapest = [("codex-cli", "gpt-test"), ("codex-cli#b", "gpt-test"), ("claude-cli", "claude-test")]
        weak = set()                                    # routes whose model does not reach S1's band

        def select(core_, **kw):                        # the cheapest allowed, not excluded route
            cons = kw["constraints"]
            off = [list(x) for x in cons.get("excluded_routes") or []]
            for p, m in cheapest:
                if [p, m] in [list(x) for x in cons["allowed_routes"]] and [p, m] not in off:
                    chosen = {"lane": routing.provider_lane(p), "provider": p, "model": m,
                              "index": 10 if (p, m) in weak else 60}
                    return {"provider": p, "model": m, "band": "R1", "route_id": kw.get("route_id") or "r",
                            "route": {"chosen": chosen, "required_index": 50}}
            return {"router": "test", "error": "no route"}
        retry = {routing.AVOID_LANE_KEY: "codex"}
        for served, slow, want in ((cheapest, (), "claude-cli"),                      # another service qualifies
                                   (cheapest[:2], (), "codex-cli#b"),                 # Codex is the only service
                                   (cheapest, (cheapest[2],), "codex-cli#b")):        # Claude does not reach the band
            with self.subTest(want=want, served=len(served), weak=slow), \
                    mock.patch.object(routing, "served_routes", return_value=tuple(served)), \
                    mock.patch.object(routing.execution_routing, "select", select):
                weak.clear()
                weak.update(slow)
                self.assertEqual(self.choose("first")["provider"], "codex-cli")
                r = self.choose("retry", **retry)
                self.assertEqual(r["provider"], want)
                self.assertNotIn("exclude_relaxed", r)

    def test_the_only_lane_is_still_used_and_a_pin_still_runs(self):
        free = self.choose("free")
        lane = self.lane(free)
        cooldown.note(lane, cooldown.LANE, "start")
        with mock.patch.object(routing, "served_routes", return_value=((free["provider"], free["model"]),)):
            only = self.choose("only")
        self.assertEqual(self.lane(only), lane)
        self.assertIn("exclude_relaxed", only)
        pinned = self.choose("pin", model="sub/" + free["model"])
        self.assertEqual((self.lane(pinned), pinned["pinned"]), (lane, True))


if __name__ == "__main__":
    unittest.main()
