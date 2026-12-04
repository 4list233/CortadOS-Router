"""Run ended (docs/RUN-ENDED.md): a finished run's backends are closed, on signal or by the reaper, and the host's
sender delivers the signal durably. Fakes only: fake CLIs, a fake provider, throwaway homes."""
import fcntl
import http.server
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

os.environ.setdefault("CORTADOS_HOME", tempfile.mkdtemp())
os.environ.setdefault("CORTADOS_SCARCITY_REFRESH", "off")

from cortados_router import child_tasks as ct
from cortados_router import live_heartbeat, run_ended
from cortados_router.provider import clients, live, run_procs, search_lane, server, vendor_sandbox
from cortados_router.provider.bridge import BridgeError
from tests import test_child_tasks as tct
from tests import test_provider as tp
from tests.provider_fakes import setUpModule  # noqa: F401  (lets FAKE_* through to the fake CLIs)

RUN, OTHER, WORKER = "t20261202000000-aaaaaaaa", "t20261202000000-bbbbbbbb", "t20261202000000-cccccccc"
TOKEN = tp.TOKEN
ENDED_TOKEN, BEAT_TOKEN, OFFICE_TOKEN = "run-ended-token-000001", "heartbeat-token-000001", "office-token-00000001"
READ = {"name": "Read", "description": "read", "input_schema": {"type": "object"}}

# A backend that ignores SIGTERM, reads nothing, and has a child in its own session that ignores it too.
STUBBORN = """import os, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
g = subprocess.Popen([sys.executable, "-c", "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);"
                      "print(1,flush=True);time.sleep(120)"], start_new_session=True, stdout=subprocess.PIPE,
                     stdin=subprocess.DEVNULL)
g.stdout.readline()
t = os.path.join(%(dir)r, "pids-%%d" %% os.getpid())
open(t + ".tmp", "w").write("%%d %%d" %% (os.getpid(), g.pid)); os.rename(t + ".tmp", t)
time.sleep(120)
"""


def alive(pid):
    r = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(r) and not r.startswith("Z")


def until(cond, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return bool(cond())


class ProviderBase(tp.EndpointHarness):
    def setUp(self):
        super().setUp()
        self.bg = []
        self.addCleanup(shutil.rmtree, self.scratch, True)
        self.addCleanup(lambda: [t.join(20) for t in self.bg])
        self.reg.ended_runs = lambda: set()
        cf = Path(self.scratch) / "clients.json"
        cf.write_text(json.dumps({"version": 1, "clients": [
            {"name": "ender", "token_sha256": clients.token_digest(ENDED_TOKEN), "scopes": ["run:ended"]},
            {"name": "studio", "token_sha256": clients.token_digest(BEAT_TOKEN), "scopes": ["live:heartbeat"]},
            {"name": "claw3d", "token_sha256": clients.token_digest(OFFICE_TOKEN), "scopes": ["office:read"]}]}))
        self.reg.clients = clients.ClientTokens(path=cf, owner_token=TOKEN)
        self.reg.live = live.HeartbeatBoard()                           # no bindings file shared between tests
        self.ran_on("ender", RUN)                                       # the client's own name is its host

    def ran_on(self, host, *runs):
        """`host`'s heartbeat reports these runs as its own."""
        now = time.time()
        hb, bad = live.validate_heartbeat({"host": host, "jobs": [], "tasks": {"items": [
            {"task_id": r, "state": "running", "started_at": now - 60} for r in runs]}}, now)
        self.assertIsNone(bad)
        self.reg.live.post(hb, now)

    def request(self, method, path, token=TOKEN, body=None, raw=None, headers=None):
        h = {"content-type": "application/json", **(headers or {})}
        if token:
            h["authorization"] = "Bearer " + token
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.status, r.read().decode(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), e.headers

    def end(self, run=RUN, token=ENDED_TOKEN):
        code, raw, _ = self.request("POST", server.RUN_ENDED_PATH, token, {"run_id": run})
        self.assertEqual(code, 200, raw)
        return json.loads(raw)

    def ask(self, run, conv, text="hello", tools=True, history=()):
        body = {"model": "cortados", "messages": [*history, {"role": "user", "content": text}]}
        if tools:
            body["tools"] = [READ]
        h = {"X-Claude-Code-Session-Id": conv, "User-Agent": "claude-cli/2.1.304 (external, cli)"}
        if run:
            h["x-cortados-run-id"] = run
        return self.request("POST", "/v1/messages", TOKEN, body, headers=h)

    def ask_bg(self, *a, **kw):
        out = []

        def go():
            try:
                out.append(self.ask(*a, **kw))
            except OSError as exc:
                out.append(exc)
        t = threading.Thread(target=go, daemon=True)
        t.start()
        self.bg.append(t)
        return t, out

    def of_run(self, run):
        return [s for s in self.reg.sessions.values() if getattr(s, "run_id", None) == run]

    def stubborn(self):
        p = Path(self.scratch) / "stubborn.py"
        p.write_text(STUBBORN % {"dir": self.scratch})
        return [sys.executable, str(p)]

    def stubborn_pids(self, n=1):
        files = lambda: [f for f in os.listdir(self.scratch) if f.startswith("pids-") and not f.endswith(".tmp")]  # noqa: E731
        self.assertTrue(until(lambda: len(files()) >= n), files())
        pids = [int(x) for f in files() for x in (Path(self.scratch) / f).read_text().split()]
        self.addCleanup(lambda: [os.kill(p, signal.SIGKILL) for p in pids if alive(p)])
        return pids


class ReleaseTests(ProviderBase):
    def test_every_backend_of_the_run_is_gone_and_no_other(self):
        self.assertEqual(self.ask(RUN, "idle")[0], 200)
        self.assertIn("tool_use", self.ask(RUN, "waiting", "use tool")[1])
        self.assertEqual(self.ask(OTHER, "other")[0], 200)
        self.assertIn("tool_use", self.ask(WORKER, "worker", "use tool")[1])   # a worker of the ended run: its own id
        self.assertEqual(self.ask(None, "owner")[0], 200)
        fake, self.reg.claude_bin = self.reg.claude_bin, self.stubborn()
        busy, _ = self.ask_bg(RUN, "in-turn")
        once, _ = self.ask_bg(RUN, "one-shot", tools=False)
        pids = self.stubborn_pids(2)
        self.reg.claude_bin = fake
        self.assertTrue(until(lambda: len(self.of_run(RUN)) == 3))
        mine = [s.proc for s in self.of_run(RUN)]
        shims = [p for s in self.of_run(RUN) for p in run_procs.descendants(s.proc.pid)]
        self.assertTrue(shims)
        kept = [s for s in self.reg.sessions.values() if getattr(s, "run_id", None) != RUN]
        t0 = time.monotonic()
        out = self.end()
        self.assertLess(time.monotonic() - t0, 2)                       # the handler does not do the teardown
        self.assertEqual((out["ok"], out["repeat"], out["closed"]), (True, False, 3))
        self.assertGreaterEqual(out["processes"], 4)
        self.assertEqual(self.of_run(RUN), [])
        self.assertTrue(until(lambda: all(p.poll() is not None for p in mine)))
        self.assertTrue(until(lambda: not any(alive(p) for p in pids + shims)), pids)
        for t in (busy, once):
            t.join(20)
            self.assertFalse(t.is_alive())
        self.assertTrue(until(lambda: not self.reg.releasing()))
        self.assertEqual(sorted(s.id for s in self.reg.sessions.values()), sorted(s.id for s in kept))
        self.assertTrue(all(s.proc.poll() is None for s in kept))
        self.assertEqual(len(kept), 3)
        self.assertEqual(self.reg._opening, 0)
        self.assertEqual(self.reg.tombstones, {})                       # an ended run is not a failed conversation
        self.assertEqual(len([c for c in self.reg.closed if c[1] == "run_ended"]), 2)
        self.assertEqual([c for c in self.reg.closed if c[1] != "run_ended"], [])   # each accounted once

    def test_a_duplicate_and_an_unknown_run_are_no_ops(self):
        self.ask(OTHER, "other")
        zero = {"ok": True, "repeat": False, "closed": 0, "processes": 0, "recoverable": 0}
        self.assertEqual(self.end(), zero)
        self.assertEqual(self.end(), {**zero, "repeat": True})
        self.assertEqual(len(self.reg.sessions), 1)

    def test_an_opening_in_flight_is_killed_and_never_published(self):
        route = {"provider": "codex-cli", "model": "gpt-test", "band": "R2", "route_id": "r1"}
        self.reg.router = lambda body, client, **kw: dict(route)
        self.reg.codex_bin, self.reg.codex_home = self.stubborn(), self.scratch
        t, out = self.ask_bg(RUN, "opening")                            # the handshake never answers
        pids = self.stubborn_pids()
        self.assertEqual(self.reg._opening, 1)
        self.assertEqual(self.reg.sessions, {})
        self.end()
        self.assertTrue(until(lambda: not any(alive(p) for p in pids)))
        t.join(20)
        self.assertFalse(t.is_alive())
        self.assertEqual((self.reg.sessions, self.reg._opening), ({}, 0))

    def test_a_run_that_ends_between_start_and_publish_leaves_nothing(self):
        real, made = self.reg._new, []

        def slow(*a, **kw):
            s = real(*a, **kw)
            made.append(s)
            self.reg.release_run(RUN)
            return s
        with mock.patch.object(self.reg, "_new", slow):
            code, raw, h = self.ask(RUN, "late-open")
        self.assertEqual((code, h.get("x-should-retry")), (400, "false"), raw)
        self.assertTrue(until(lambda: made[0].proc.poll() is not None))
        self.assertEqual((self.reg.sessions, self.reg._opening), ({}, 0))
        self.assertTrue(until(lambda: not os.path.exists(made[0].dir)))   # closed, not only killed

    def test_a_rebuild_that_outlives_its_run_leaves_nothing(self):
        history = [{"role": "user", "content": "hello"}]
        _, raw, _ = self.ask(RUN, "conv")
        history.append({"role": "assistant", "content": json.loads(raw)["content"]})
        (s,) = self.of_run(RUN)
        s.last_used = time.time() - 10 ** 6
        self.reg.reap(server.IDLE_S)
        real = self.reg._new

        def slow(*a, **kw):
            new = real(*a, **kw)
            self.reg.release_run(RUN)
            return new
        with mock.patch.object(self.reg, "_new", slow):
            code, raw, h = self.ask(RUN, "conv", "back", history=history)
        self.assertEqual((code, h.get("x-should-retry")), (400, "false"), raw)
        self.assertEqual((self.reg.sessions, self.reg._opening, self.reg.recoverable, self.reg._rebuilding),
                         ({}, 0, {}, {}))

    def test_a_search_process_of_the_run_ends(self):
        out = []

        def search():
            with run_procs.scope(self.reg, RUN):
                try:
                    search_lane._run_cli(self.stubborn(), cwd=self.scratch, env=dict(os.environ), timeout=60)
                except search_lane.SearchFailed as exc:
                    out.append(exc)
        t = threading.Thread(target=search, daemon=True)
        t.start()
        pids = self.stubborn_pids()
        self.end()
        self.assertTrue(until(lambda: not any(alive(p) for p in pids)))
        t.join(10)
        self.assertFalse(t.is_alive())

    def test_a_process_started_after_the_end_is_killed_at_once(self):
        self.end()
        p = subprocess.Popen(self.stubborn(), stdin=subprocess.DEVNULL)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        with run_procs.scope(self.reg, RUN):
            run_procs.track(p)
        self.assertTrue(until(lambda: p.poll() is not None))

    # --- helpers that outlive their CLI (review P1-1)
    def crashed_cli(self):
        """A tracked CLI of RUN whose helper left its session; (root Popen, helper pid), the root still running."""
        p = subprocess.Popen(self.stubborn(), stdin=subprocess.DEVNULL)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        with run_procs.scope(self.reg, RUN):
            run_procs.track(p)
        pids = self.stubborn_pids()
        (helper,) = [x for x in pids if x != p.pid]
        self.assertTrue(until(lambda: helper in self.reg.tracked_helpers(RUN)))   # seen while the root lives
        return p, helper

    def test_a_helper_whose_cli_crashed_first_still_ends_with_the_run(self):
        p, helper = self.crashed_cli()
        p.kill()
        p.wait()
        other = subprocess.Popen(["/bin/sleep", "0"])                   # another track() call prunes finished entries
        other.wait()
        with run_procs.scope(self.reg, OTHER):
            run_procs.track(other)
        self.reg.reap(server.IDLE_S)
        self.assertTrue(alive(helper))
        self.assertEqual(self.end()["processes"], 1)
        self.assertTrue(until(lambda: not alive(helper)))
        self.assertTrue(until(lambda: not self.reg.releasing()))

    def test_a_conversation_whose_cli_crashed_leaves_no_helper(self):
        self.reg.claude_bin = self.stubborn()
        busy, _ = self.ask_bg(RUN, "crash")
        root, helper = self.stubborn_pids()
        self.assertTrue(until(lambda: helper in self.reg.tracked_helpers(RUN)))
        os.kill(root, signal.SIGKILL)
        busy.join(20)
        self.assertEqual(self.of_run(RUN), [])                          # _backend_exited / fail removed it long ago
        self.end()
        self.assertTrue(until(lambda: not alive(helper)))

    def test_a_remembered_pid_that_is_another_process_now_is_never_signalled(self):
        p, helper = self.crashed_cli()
        p.kill()
        p.wait()
        bystander = subprocess.Popen(["/bin/sleep", "60"])
        self.addCleanup(lambda: (bystander.kill(), bystander.wait()))
        (entry,) = self.reg._run_procs[RUN]
        with entry.lock:
            entry.seen[bystander.pid] = "Thu Jan  1 00:00:00 1970"      # the pid was reused since
        self.end()
        self.assertTrue(until(lambda: not alive(helper) and not self.reg.releasing()))
        self.assertIsNone(bystander.poll())

    def test_the_watch_ends_and_forgets_when_nothing_is_left(self):
        p = subprocess.Popen(["/bin/sleep", "0.5"])
        with run_procs.scope(self.reg, RUN):
            run_procs.track(p)
        self.assertTrue(until(lambda: self.reg._run_procs == {}))       # no track() call needed to forget it
        self.assertTrue(until(lambda: not self.reg._watching))

    def test_vendor_processes_are_tracked(self):
        self.assertIn("run_procs.track(proc)", Path(vendor_sandbox.__file__).read_text())

    def test_a_late_request_is_refused_before_routing_and_leaves_nothing(self):
        calls = []
        self.reg.router = lambda body, client, **kw: calls.append(1) or {"error": "x"}
        self.end()
        for kw in ({}, {"tools": False}):
            code, raw, h = self.ask(RUN, "late", **kw)
            self.assertEqual((code, h.get("x-should-retry")), (400, "false"))
            self.assertIn("ended", json.loads(raw)["error"]["message"])
            self.assertNotIn("already failed", raw)
        code, raw, h = self.request("POST", "/v1/responses", TOKEN, {"model": "cortados", "input": "x"},
                                    headers={"x-cortados-run-id": RUN})
        self.assertEqual((code, h.get("x-should-retry")), (400, "false"))
        self.assertEqual((calls, self.reg.sessions, self.reg._opening), ([], {}, 0))

    def test_reaped_records_of_the_run_are_dropped_and_not_rebuilt(self):
        for run in (RUN, OTHER):
            self.ask(run, "conv-" + run)
        for s in list(self.reg.sessions.values()):
            s.last_used = time.time() - 10 ** 6
        self.reg.reap(server.IDLE_S)
        self.assertEqual(len(self.reg.recoverable), 2)
        self.assertEqual(self.end()["recoverable"], 1)
        self.assertEqual([r.run_id for r in self.reg.recoverable.values()], [OTHER])

    def test_local_and_api_bindings_of_the_run_are_dropped(self):
        turn = server.wire.parse_request({"messages": [{"role": "user", "content": "x"}]})
        route = {"provider": server.routing.API_PROVIDER, "model": "m", "route_id": "r"}
        with run_procs.scope(self.reg, RUN):
            s = self.reg.new(turn, keep=True, route=route)
        self.assertEqual((s.run_id, type(s).__name__), (RUN, "ApiSession"))
        self.assertEqual(self.end()["closed"], 1)
        self.assertEqual(self.reg.sessions, {})

    def test_rebind_local_carries_the_run_and_refuses_an_ended_one(self):
        turn = server.wire.parse_request({"messages": [{"role": "user", "content": "x"}]})
        route = {"provider": server.local_lane.LANE_PREFIX + "studio", "model": "m", "route_id": "r",
                 "local": {"model": {"id": "m"}}}

        def old():
            o = types.SimpleNamespace(id="old", history=[], run_id=RUN, run_since=5.0, lock=threading.Lock(),
                                      close=mock.Mock())
            self.reg.sessions["old"] = o
            return o
        new = self.reg.rebind_local(old(), turn, route)
        self.assertEqual((new.run_id, new.run_since), (RUN, 5.0))
        self.end()
        with self.assertRaises(BridgeError):
            self.reg.rebind_local(old(), turn, route)
        self.assertEqual([s for s in self.reg.sessions if s != "old"], [])
        self.reg.sessions.clear()

    def test_the_run_is_on_the_session_from_construction(self):
        seen, real = [], self.reg._publish
        with mock.patch.object(self.reg, "_publish", lambda s: (seen.append(getattr(s, "run_id", None)), real(s))):
            self.ask(RUN, "c")
        self.assertEqual(seen, [RUN])

    # --- teardown robustness
    def fake(self, sid, close, run=RUN):
        s = types.SimpleNamespace(id=sid, run_id=run, lock=threading.Lock(), last_used=time.time(), history=[],
                                  awaiting_tool_result=True, close=close)
        self.reg.sessions[sid] = s
        return s

    def test_a_hung_close_stalls_no_other_and_the_lock_is_free(self):
        gate, closed = threading.Event(), []
        self.addCleanup(gate.set)
        self.fake("hung", gate.wait)
        for i in range(20):
            self.fake(f"s{i}", lambda i=i: (time.sleep(0.2), closed.append(i)))
        self.reg.release_run(RUN)
        self.assertTrue(until(lambda: len(closed) == 20, 5), closed)
        self.assertTrue(self.reg._lock.acquire(timeout=1))
        self.reg._lock.release()
        self.assertTrue(until(lambda: len(self.reg.releasing()) == 1))   # reported, not forgotten
        with self.assertLogs("cortados.provider", "WARNING") as logs:
            self.reg.reap(server.IDLE_S)
        self.assertTrue(any("still closing" in x for x in logs.output), logs.output)
        gate.set()
        self.assertTrue(until(lambda: not self.reg.releasing()))

    def test_a_close_that_raises_is_retried_by_the_tick_until_gone(self):
        tries = []

        def close():
            tries.append(1)
            if len(tries) < 3:
                raise OSError("nope")
        self.fake("bad", close)
        with self.assertLogs("cortados.provider", "WARNING"):
            self.reg.release_run(RUN)
            self.assertTrue(until(lambda: len(tries) == 1))
            self.assertTrue(until(lambda: self.reg.reap(server.IDLE_S) or not self.reg.releasing()))
        self.assertEqual(len(tries), 3)

    # --- the reaper
    def test_the_tick_releases_a_locally_ended_run_awaiting_or_in_turn(self):
        self.ask(RUN, "waiting", "use tool")
        self.fake("in-turn", lambda: None).lock.acquire()
        self.ask(OTHER, "other", "use tool")
        (kept,) = self.of_run(OTHER)
        self.reg.ended_runs = lambda: {RUN}
        self.reg.reap(server.IDLE_S)
        self.assertEqual(list(self.reg.sessions.values()), [kept])
        self.assertEqual(self.ask(RUN, "again")[0], 400)
        self.assertLessEqual(server.REAP_TICK_S, 30)                    # with the kill grace, well within 60 s

    def test_the_tick_kills_a_locally_ended_runs_opening(self):
        p = subprocess.Popen(self.stubborn(), stdin=subprocess.DEVNULL)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        with run_procs.scope(self.reg, RUN):
            run_procs.track(p)
        self.stubborn_pids()
        self.reg.ended_runs = lambda: {RUN}
        self.reg.reap(server.IDLE_S)
        self.assertTrue(until(lambda: p.poll() is not None))

    def test_the_reaper_survives_a_failing_pass(self):
        reg = types.SimpleNamespace(calls=0)

        def reap(idle):
            reg.calls += 1
            raise RuntimeError("boom")
        reg.reap = reap
        stop = threading.Event()
        with self.assertLogs("cortados.provider", "ERROR"):
            t = threading.Thread(target=server.reap_loop, args=(reg, stop, 0.01), daemon=True)
            t.start()
            self.assertTrue(until(lambda: reg.calls >= 2))
            stop.set()
            t.join(5)

    def test_ended_memory_is_bounded_and_expires(self):
        with mock.patch.object(server, "ENDED_RUNS_MAX", 3):
            for i in range(5):
                self.reg.release_run(f"run-{i:08d}")
            self.assertEqual([self.reg.run_is_ended(f"run-{i:08d}") for i in range(5)], [False] * 2 + [True] * 3)
        now = time.time()
        with mock.patch.object(server.time, "time", lambda: now + server.CHILD_RUN_MAX_S + 1):
            self.assertFalse(self.reg.run_is_ended("run-00000004"))

    def test_backstops_are_unchanged(self):
        self.assertGreaterEqual(server.CHILD_RUN_MAX_S, ct.SUB_ORCHESTRATOR_MAX_S_DEFAULT)


class EndpointTests(ProviderBase):
    def test_scope_matrix(self):
        body = {"run_id": RUN}
        for tok, want in ((TOKEN, 200), (ENDED_TOKEN, 200), (BEAT_TOKEN, 403), (OFFICE_TOKEN, 403), (None, 401),
                          ("unknown-token-00000000", 401)):
            self.assertEqual(self.request("POST", server.RUN_ENDED_PATH, tok, body)[0], want, tok)
        for m, p in (("POST", "/v1/messages"), ("POST", "/v1/responses"), ("POST", "/bridge/call"),
                     ("POST", clients.LIVE_HEARTBEAT_PATH), ("POST", "/v1/cortados/local/switch"),
                     ("POST", server.RUN_ENDED_PATH + "/x"), ("GET", server.RUN_ENDED_PATH),
                     ("GET", "/v1/cortados/runs/" + RUN), ("GET", "/v1/cortados/live"), ("GET", "/v1/cortados/office"),
                     ("GET", "/v1/models"), ("GET", "/resources"), ("DELETE", server.RUN_ENDED_PATH)):
            self.assertEqual(self.request(m, p, ENDED_TOKEN, {} if m == "POST" else None)[0], 403, (m, p))

    def test_malformed_bodies_end_nothing(self):
        self.ask(RUN, "c")
        for raw in (b"", b"{", b"[]", b"{}", b'{"run_id": 5}', b'{"run_id": "short"}', b'{"run_id": "../../../etc"}',
                    json.dumps({"run_id": RUN, "all": True}).encode(), json.dumps({"run_id": RUN + "\n"}).encode()):
            code, text, _ = self.request("POST", server.RUN_ENDED_PATH, ENDED_TOKEN, raw=raw)
            self.assertEqual(code, 400, raw)
            self.assertNotIn("etc", text)
        self.assertEqual(self.request("POST", server.RUN_ENDED_PATH, ENDED_TOKEN, raw=b" " * 2000)[0], 413)
        self.assertEqual(len(self.of_run(RUN)), 1)
        self.assertEqual(server.endpoint_id(server.RUN_ENDED_PATH), "run_ended")


class HostBindingTests(ProviderBase):
    """Owner decision 2026-12-03: a run:ended client ends only the runs that ran on its own host."""

    def setUp(self):
        super().setUp()
        cf = Path(self.scratch) / "bound.json"
        cf.write_text(json.dumps({"version": 1, "clients": [
            {"name": "beat", "token_sha256": clients.token_digest(ENDED_TOKEN), "host": "studio",
             "scopes": ["live:heartbeat", "run:ended"]}]}))
        self.reg.clients = clients.ClientTokens(path=cf, owner_token=TOKEN)

    def post(self, run, token=ENDED_TOKEN):
        code, raw, headers = self.request("POST", server.RUN_ENDED_PATH, token, {"run_id": run})
        return code, raw, headers.get("x-should-retry")

    def refused(self, run, retry):
        with self.assertLogs("cortados.provider", "INFO") as logs:
            code, raw, hint = self.post(run)
        self.assertEqual((code, hint), (403, retry), raw)
        self.assertIn("permission_error", raw)
        self.assertTrue(any("run ended: refused" in m and "beat" in m and "studio" in m for m in logs.output),
                        logs.output)
        self.assertFalse(self.reg.run_is_ended(run))

    def log(self, *events):
        home = tempfile.mkdtemp(dir=self.scratch)
        Path(home, "child-tasks.jsonl").write_text("".join(json.dumps(
            {"ts": time.time(), "event": "started", "task_id": t, "host": h}) + "\n" for t, h in events))
        e = mock.patch.dict(os.environ, {"CORTADOS_HOME": home})
        e.start()
        self.addCleanup(e.stop)

    def stub(self, tid, text):
        d = os.path.join(os.environ["CORTADOS_TASKS_DIR"], tid)
        os.makedirs(d, mode=0o700)
        self.addCleanup(shutil.rmtree, d, True)
        Path(d, "remote.json").write_text(text)

    def test_another_hosts_run_is_refused_and_untouched(self):
        self.ran_on("air", OTHER)
        self.ran_on("studio", WORKER)
        self.ask(OTHER, "c")
        self.refused(OTHER, None)
        self.assertEqual(len(self.of_run(OTHER)), 1)
        self.assertEqual(self.ask(OTHER, "c2")[0], 200)                 # its later requests still run
        self.assertEqual(self.end(WORKER)["repeat"], False)             # the host's own run
        self.assertEqual(self.end(WORKER)["repeat"], True)

    def test_a_run_with_no_recorded_host_is_refused_for_now(self):
        self.ask(OTHER, "c")
        self.refused(OTHER, "true")                                     # e.g. it ended before its first heartbeat
        self.assertEqual(len(self.of_run(OTHER)), 1)
        self.ran_on("studio", OTHER)
        self.assertEqual(self.end(OTHER)["closed"], 1)

    def test_the_providers_own_task_log_decides_before_a_heartbeat(self):
        self.log((OTHER, "air"), (WORKER, "studio"))
        self.ran_on("studio", OTHER)                                    # a claim on a run of the provider's own log
        self.refused(OTHER, None)
        self.assertEqual(self.post(WORKER)[0], 200)

    def test_two_hosts_in_the_providers_own_records_refuse(self):
        self.log((OTHER, "air"), (OTHER, "studio"))
        self.refused(OTHER, None)

    def test_the_providers_own_remote_stub_is_a_record(self):
        self.stub(OTHER, json.dumps({"host": "air", "created_at": time.time()}))
        self.ran_on("studio", OTHER)
        self.refused(OTHER, None)
        self.stub(WORKER, json.dumps({"host": "studio", "created_at": time.time()}))
        self.assertEqual(self.post(WORKER)[0], 200)

    def test_an_unreadable_record_refuses_for_now(self):
        self.stub(OTHER, "{")
        self.ran_on("studio", OTHER, RUN)
        self.refused(OTHER, "true")
        with mock.patch.object(server.office, "read_child_events", side_effect=OSError("x")):
            self.refused(RUN, "true")

    def test_a_device_header_is_no_record(self):
        """The header is the client's word (RunRecords: it never authorizes anything)."""
        body = {"model": "cortados", "tools": [READ], "messages": [{"role": "user", "content": "hi"}]}
        self.assertEqual(self.request("POST", "/v1/messages", TOKEN, body, headers={
            "x-cortados-run-id": OTHER, "x-cortados-device": "studio", "X-Claude-Code-Session-Id": "c",
            "User-Agent": "claude-cli/2.1.304 (external, cli)"})[0], 200)
        self.refused(OTHER, "true")

    def test_the_owner_token_ends_any_run(self):
        self.ran_on("air", OTHER)
        self.assertEqual(self.post(OTHER, TOKEN)[0], 200)
        self.assertEqual(self.post("some-unknown-run", TOKEN)[0], 200)


class FakeProvider:
    """Answers POST runs/ended from `codes` (the last repeats) and records (path, bearer, body)."""

    def __init__(self, *codes):
        self.codes, self.got, self.refusal_headers = list(codes), [], {}
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                outer.got.append((self.path, self.headers.get("authorization"), body.decode()))
                code = outer.codes.pop(0) if len(outer.codes) > 1 else outer.codes[0]
                self.send_response(code)
                if code in (301, 302, 307):
                    self.send_header("location", "/stolen")
                for k, v in (outer.refusal_headers if code == 403 else {}).items():
                    self.send_header(k, v)
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_GET = do_POST

            def log_message(self, *a):
                pass
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def runs(self):
        return [json.loads(b)["run_id"] for p, _, b in self.got if p == server.RUN_ENDED_PATH]


class SenderBase(tct.ChildTaskBase):
    SECRET = "run-ended-secret-token-0001"

    def setUp(self):
        super().setUp()
        run_ended.reset_backoff()
        self.addCleanup(run_ended.reset_backoff)
        e = mock.patch.dict(os.environ, {"CORTADOS_RUN_ENDED_RETRY_S": "0"})   # the runner does not linger
        e.start()
        self.addCleanup(e.stop)
        m = mock.patch.object(run_ended, "RETRY_MIN_S", 0)
        m.start()
        self.addCleanup(m.stop)

    def provider(self, *codes, token=True):
        fp = FakeProvider(*(codes or (200,)))
        self.addCleanup(fp.close)
        self.configure(fp.url, token)
        return fp

    def configure(self, url, token=True):
        run_ended.reset_backoff()
        tok = os.path.join(self.tmp, "beat-token")
        if token:
            fd = os.open(tok, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.write(fd, self.SECRET.encode())
            os.close(fd)
        cfg = os.path.join(self.tmp, "heartbeat.json")
        Path(cfg).write_text(json.dumps({"version": 1, "host": "here", "provider_url": url, "token_file": tok}))
        os.environ["CORTADOS_HEARTBEAT_CONFIG"] = cfg               # inside setUp's mock.patch.dict: restored

    def finish(self, tid, timeout=40):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            _, w = self.call("wait_task", task_id=tid, timeout_s=10)
            if w and w["state"] != "running":
                return w
        self.fail("task did not end")

    def dir(self, tid):
        return os.path.join(os.environ["CORTADOS_TASKS_DIR"], tid)

    def result(self, tid):
        return json.loads(Path(self.dir(tid), "result.json").read_text())

    def crashed(self, tail="eeeeeeee", pgid=None):
        """A task dir whose runner died: child.json recorded, no result, lock free."""
        root = os.environ["CORTADOS_TASKS_DIR"]
        os.makedirs(root, mode=0o700, exist_ok=True)
        tid = time.strftime("t%Y%m%d%H%M%S-") + tail
        d = os.path.join(root, tid)
        os.mkdir(d, 0o700)
        if pgid is None:
            p = subprocess.Popen(["/usr/bin/true"], start_new_session=True)
            p.wait()
            pgid = p.pid
        Path(d, "child.json").write_text(json.dumps({"pgid": pgid, "pid": pgid, "start": "gone"}))
        Path(d, "runner.lock").touch(0o600)
        Path(d, "meta.json").write_text(json.dumps({"task_id": tid, "started_at": time.time() - 600}))
        Path(d, "stdout.log").touch()
        Path(d, "stderr.log").touch()
        return tid, d


class SenderTests(SenderBase):
    def test_a_finished_run_is_reported_once_and_the_token_stays_out_of_the_child(self):
        fp = self.provider()
        tid = self.start()
        w = self.finish(tid)
        self.assertEqual(w["run_ended"], "sent")
        self.assertEqual(self.result(tid)["run_ended"], "sent")
        self.assertEqual(fp.runs(), [tid])
        self.assertEqual(fp.got[0][1], "Bearer " + self.SECRET)         # the scoped token, not the owner's
        self.assertEqual(json.loads(fp.got[0][2]), {"run_id": tid})
        seen = [Path(self.work, "fake-argv.json").read_text(), json.dumps(w)]
        for top in (self.dir(tid), os.environ["CORTADOS_HOME"]):
            seen += [Path(b, f).read_text(errors="replace") for b, _, fs in os.walk(top) for f in fs]
        for text in seen:
            self.assertNotIn(self.SECRET, text)

    def test_every_ending_is_reported(self):
        fp = self.provider()
        os.environ["FAKE_CLAUDE_MODE"] = "fail"
        ids = [self.start()]
        self.assertEqual(self.finish(ids[0])["state"], "failed")
        os.environ["FAKE_CLAUDE_MODE"] = "stubborn"
        ids.append(self.start())
        gp = Path(self.work, "grandchild.pid")
        self.assertTrue(until(gp.exists))
        self.assertEqual(fp.runs(), ids[:1])                            # nothing while it is alive
        self.call("cancel_task", task_id=ids[1])
        self.assertEqual(self.finish(ids[1])["state"], "cancelled")
        self.assertFalse(alive(int(gp.read_text())))
        os.environ.update({ct.MAX_S_ENV: "1", "FAKE_CLAUDE_MODE": "sleep"})
        ids.append(self.start())
        self.assertTrue(self.finish(ids[2])["timed_out"])
        self.assertEqual(fp.runs(), ids)

    def test_a_down_provider_never_fails_the_task_and_is_delivered_later(self):
        self.configure("http://127.0.0.1:9")
        tid = self.start()
        w = self.finish(tid)
        self.assertEqual((w["state"], w["run_ended"], self.result(tid)["run_ended"]), ("succeeded", "owed", "owed"))
        fp = self.provider()
        self.assertEqual(self.finish(tid)["run_ended"], "sent")         # any status read delivers it
        self.finish(tid)
        self.assertEqual(fp.runs(), [tid])                              # and only once

    def test_a_listing_delivers_an_owed_signal(self):
        self.configure("http://127.0.0.1:9")
        tid = self.start()
        self.finish(tid)
        fp = self.provider()
        self.call("list_tasks")
        self.assertEqual(fp.runs(), [tid])

    def test_the_runner_itself_retries_a_transient_failure(self):
        fp = self.provider(503, 200)
        os.environ["CORTADOS_RUN_ENDED_RETRY_S"] = "30"
        tid = self.start()
        self.assertTrue(until(lambda: len(fp.got) >= 2, 30))            # nobody asked for its status
        self.assertTrue(until(lambda: run_ended.state(self.dir(tid)) == "sent"))
        self.assertEqual(self.result(tid)["run_ended"], "owed")         # the record of the first attempt

    def test_terminal_answers_are_said_and_not_retried(self):
        for code, word in ((404, "unsupported"), (403, "refused"), (401, "refused"), (400, "rejected"), (302, "rejected")):
            with self.subTest(code=code):
                fp = self.provider(code)
                tid = self.start()
                w = self.finish(tid)
                self.assertEqual((w["state"], w["run_ended"]), ("succeeded", word))
                self.finish(tid)
                self.assertEqual([p for p, _, _ in fp.got], [server.RUN_ENDED_PATH])   # no redirect followed

    def test_a_host_the_provider_has_not_recorded_yet_is_retried(self):
        fp = self.provider(403, 200)
        fp.refusal_headers = {"x-should-retry": "true"}
        tid = self.start()
        self.finish(tid)
        self.finish(tid)
        self.assertEqual(run_ended.state(self.dir(tid)), "sent")
        self.assertEqual(fp.runs(), [tid, tid])

    def test_no_token_or_config_is_harmless_and_said(self):
        self.assertEqual(self.finish(self.start())["run_ended"], "no_token")   # no heartbeat config at all
        fp = self.provider(token=False)
        self.assertEqual(self.finish(self.start())["run_ended"], "no_token")
        Path(self.tmp, "beat-token").write_text(self.SECRET)
        os.chmod(os.path.join(self.tmp, "beat-token"), 0o644)           # readable by others: not used
        self.assertEqual(self.finish(self.start())["run_ended"], "no_token")
        self.assertEqual(fp.got, [])

    def test_the_owner_token_is_never_sent(self):
        fp = self.provider(403)
        self.finish(self.start())
        self.assertEqual(len(fp.got), 1)
        self.assertNotIn(self.cfg["token"], json.dumps(fp.got))

    def test_login_mode_and_a_never_started_task_send_nothing(self):
        fp = self.provider()
        d = os.path.join(self.tmp, "dirs", "t20261202000000-dddddddd")
        os.makedirs(d)
        self.assertEqual(run_ended.begin(d, lane="login", alive=lambda: False), "not_routed")
        self.assertEqual(run_ended.begin(d, lane=None, alive=lambda: False), "not_started")
        self.assertEqual(fp.got, [])

    def test_recover_signals_a_crashed_runner(self):
        fp = self.provider()
        tid, d = self.crashed()
        w = ct.status(tid)
        self.assertEqual((w["state"], w["run_ended"], fp.runs()), ("failed", "sent", [tid]))
        self.assertIn(self.result(tid)["run_ended"], ("owed", "sent"))

    def test_the_heartbeat_flush_delivers_owed_and_crashed_without_any_status_call(self):
        fp = self.provider()
        tid, d = self.crashed()
        tid2, d2 = self.crashed("ffffffff")
        Path(d2, "result.json").write_text("{}")
        run_ended._write(d2, {"state": "owed", "first_at": time.time(), "attempts": 1})
        _, d3 = self.crashed("99999999")
        Path(d3, "result.json").write_text("{}")                        # from before this feature: left alone
        self.assertEqual(ct.flush_run_ended(), {"sent": 2})
        self.assertEqual(sorted(fp.runs()), sorted([tid, tid2]))
        self.assertEqual(ct.flush_run_ended(), {})
        self.assertTrue(os.path.exists(os.path.join(d, "result.json")))   # recovered (review P1-2)

    def live_child(self, start=None):
        p = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
        threading.Thread(target=p.wait, daemon=True).start()             # reaped at once, as launchd reaps an orphan
        self.addCleanup(lambda: p.poll() is None and p.kill())
        tid, d = self.crashed("abcdef01", pgid=p.pid)
        Path(d, "child.json").write_text(json.dumps({"pgid": p.pid, "pid": p.pid,
                                                     "start": start or ct._proc_start(p.pid)}))
        return p, tid, d

    def test_the_flush_stops_a_dead_runners_live_group_and_only_then_signals(self):
        fp = self.provider()                                            # review P1-2
        p, tid, d = self.live_child()
        order, real = [], run_ended._post
        with mock.patch.object(run_ended, "_post", lambda r: order.append(p.poll()) or real(r)):
            self.assertEqual(ct.flush_run_ended(), {"sent": 1})
        self.assertEqual(fp.runs(), [tid])
        self.assertEqual(order, [-signal.SIGTERM])                      # gone before the post
        self.assertEqual(self.result(tid)["child_cleanup"], "child group stopped")

    def test_the_flush_sends_nothing_when_the_group_cannot_be_stopped(self):
        fp = self.provider()
        p, tid, d = self.live_child()
        with mock.patch.object(ct, "_stop_recorded_child", return_value="start time unknown (ps failed)"), \
                mock.patch.object(ct, "RUN_ENDED_GONE_WAIT_S", 0.2):
            self.assertEqual(ct.flush_run_ended(), {"still_running": 1})
        self.assertEqual(fp.got, [])
        p.kill()
        self.assertTrue(until(lambda: p.poll() is not None))
        self.assertEqual(ct.flush_run_ended(), {"sent": 1})
        self.assertEqual(fp.runs(), [tid])

    def test_a_group_id_reused_by_another_process_counts_as_gone(self):
        fp = self.provider()
        p, tid, d = self.live_child(start="Thu Jan  1 00:00:00 1970")
        self.assertEqual(ct.flush_run_ended(), {"sent": 1})
        self.assertIsNone(p.poll())                                     # and that process is left alone

    def test_the_flush_leaves_a_live_runner_and_its_child_alone(self):
        fp = self.provider()
        p, tid, d = self.live_child()
        with open(os.path.join(d, "runner.lock"), "r+") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.assertEqual(ct.flush_run_ended(), {})
        self.assertEqual((fp.got, p.poll(), os.path.exists(os.path.join(d, "result.json"))), ([], None, False))

    def test_nothing_is_sent_while_the_group_is_not_known_gone(self):
        fp = self.provider()
        _, d = self.crashed()
        for a in (True, None):
            self.assertEqual(run_ended.begin(d, lane=None, alive=lambda a=a: a), "still_running")
            self.assertEqual(run_ended.retry(d, alive=lambda a=a: a), "still_running")
        self.assertEqual(fp.got, [])

    def test_a_lost_first_marker_is_recovered_from_the_result(self):
        self.configure("http://127.0.0.1:9")                            # review P2-3
        tid = self.start()
        self.finish(tid)
        os.unlink(os.path.join(self.dir(tid), run_ended.FILE))          # as if its write had failed (ENOSPC)
        self.assertEqual(self.result(tid)["run_ended"], "owed")
        fp = self.provider()
        self.assertEqual(ct.flush_run_ended(), {"sent": 1})
        self.assertEqual(ct.flush_run_ended(), {})
        self.assertEqual(self.finish(tid)["run_ended"], "sent")
        self.assertEqual(fp.runs(), [tid])

    def test_a_marker_that_cannot_be_written_still_posts_and_stays_owed(self):
        fp = self.provider(503, 200)
        tid, d = self.crashed()
        with mock.patch.object(run_ended, "_write", side_effect=OSError("full")):
            w = ct.status(tid)                                          # _recover begins; nothing can be recorded
        self.assertEqual((w["run_ended"], self.result(tid)["run_ended"]), ("owed", "owed"))
        run_ended.reset_backoff()
        self.assertEqual(ct.flush_run_ended(), {"sent": 1})
        self.assertEqual(fp.runs(), [tid, tid])

    def test_a_finished_task_from_before_this_feature_is_never_signalled(self):
        fp = self.provider()
        tid, d = self.crashed()
        Path(d, "result.json").write_text(json.dumps({"exit_code": 0, "ended_at": time.time()}))
        ct.status(tid)
        ct.flush_run_ended()
        self.call("list_tasks")
        self.assertEqual(fp.got, [])

    def test_a_record_the_child_wrote_does_not_suppress_the_signal(self):
        fp = self.provider()
        tid, d = self.crashed()
        run_ended._write(d, {"state": "sent", "first_at": 1, "attempts": 1})
        self.assertEqual(run_ended.begin(d, lane=None, alive=lambda: False), "owed")
        self.assertEqual(run_ended.retry(d, alive=lambda: False), "sent")
        self.assertEqual(fp.runs(), [tid])

    def test_a_fifo_or_link_in_place_of_the_record_blocks_nothing(self):
        fp = self.provider()
        _, d = self.crashed()
        p = os.path.join(d, run_ended.FILE)
        os.mkfifo(p)
        self.assertIsNone(run_ended.state(d))
        os.unlink(p)
        Path(d, "elsewhere").write_text('{"state": "sent"}')
        os.symlink(os.path.join(d, "elsewhere"), p)
        self.assertIsNone(run_ended.state(d))
        self.assertEqual(ct.flush_run_ended(), {"sent": 1})
        self.assertEqual((len(fp.got), os.path.islink(p)), (1, False))

    def test_an_owed_signal_expires(self):
        self.configure("http://127.0.0.1:9")
        _, d = self.crashed()
        run_ended._write(d, {"state": "owed", "first_at": time.time() - run_ended.GIVE_UP_S - 1, "attempts": 1})
        self.assertEqual(run_ended.retry(d, alive=lambda: False), "expired")

    def test_a_provider_that_never_answers_costs_one_short_timeout(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(5)
        self.addCleanup(s.close)
        self.configure(f"http://127.0.0.1:{s.getsockname()[1]}")
        dirs = [self.crashed(f"{i:08x}")[1] for i in range(5)]
        with mock.patch.object(run_ended, "POST_TIMEOUT_S", 0.3):
            t0 = time.monotonic()
            for d in dirs:
                run_ended.begin(d, lane=None, alive=lambda: False)
                run_ended.retry(d, alive=lambda: False)
            self.assertLess(time.monotonic() - t0, 1.2)                 # one failure backs the others off

    def test_a_remote_stub_sends_nothing_here(self):
        fp = self.provider()
        root = os.environ["CORTADOS_TASKS_DIR"]
        os.makedirs(root, mode=0o700, exist_ok=True)
        os.mkdir(os.path.join(root, time.strftime("t%Y%m%d%H%M%S-77777777")), 0o700)
        self.assertEqual(ct.flush_run_ended(), {})
        self.assertEqual(fp.got, [])


if __name__ == "__main__":
    unittest.main()
