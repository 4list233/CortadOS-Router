"""#107 slice 1: a provider restart between turns (docs/RESTART-SURVIVAL-107.md). Fake backends only; no vendor CLI and no
paid call. A "crash" in process abandons the server and the store exactly as a SIGKILL would (no record is written); the
real-process tests SIGKILL / SIGTERM their own tests/fixtures/restart_provider.py on a throwaway home and port."""
import contextlib
import fcntl
import json
import os
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

from cortados_router.provider import recovery, server
from cortados_router.provider.bridge import BridgeError
from cortados_router.provider.server import ProviderServer, Registry

TOKEN = "test-token"
FIXTURE = Path(__file__).with_name("fixtures") / "restart_provider.py"
READ = {"name": "Read", "description": "Read", "input_schema": {"type": "object", "properties": {}}}
READ_FN = {"type": "function", "name": "Read", "description": "Read", "parameters": {"type": "object", "properties": {}}}
HEADERS = {"X-Claude-Code-Session-Id": "8c0f6a52-restart", "User-Agent": "claude-cli/2.1.304 (external, cli)"}


class Backend:
    """A backend with no process: it answers "echo: <text>"; `world` (shared by a test) hooks and records it."""

    def __init__(self, world, kw):
        self.id, self.kw, self.world = uuid.uuid4().hex, kw, world
        self.history, self.lock, self.last_used, self.closed = [], threading.Lock(), time.time(), False

    def send_user(self, content, timeout):
        if self.world.on_send:
            self.world.on_send(self)
        self.text = content[-1].get("text", "")
        self.world.sent.append(self.text)

    def deliver(self, results, timeout=None):
        self.text = "result"
        self.world.sent.append(self.text)

    def run_turn(self, timeout):
        if self.world.on_run:
            self.world.on_run(self)
        if self.text.endswith("use tool"):
            return ([{"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex[:12], "name": "Read",
                      "input": {"file_path": "SECRET-ARGUMENT"}}], "tool_use", {})
        return [{"type": "text", "text": "echo: " + self.text}], "end_turn", {}

    def close(self):
        self.closed = True


class World(unittest.TestCase):
    """One provider "life" at a time over one throwaway home."""

    ROUTE = {"provider": "claude-cli", "model": "claude-test-model", "band": "R2", "context_length": 200000,
             "answers": {"secret": "SECRET-PROMPT"}, "decision": {"text": "SECRET-PROMPT"},
             "route": {"hard_rules": ["SECRET-PROMPT"], "chosen": {"lane": "claude", "pool": "weekly", "provider": "claude-cli",
                                                                   "model": "claude-test-model", "api_key": "SECRET-KEY"}}}

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.env(CORTADOS_HOME=self.home, CORTADOS_PROVIDER_RESTART_SURVIVAL="on")
        self.sent, self.backends, self.routed = [], [], []
        self.on_send = self.on_run = self.on_create = None
        self.httpd = None
        self.start()
        self.addCleanup(self.crash)

    def env(self, **kw):
        p = mock.patch.dict(os.environ, kw)
        p.start()
        self.addCleanup(p.stop)

    def start(self):
        def make(reg, **kw):
            if self.on_create:
                self.on_create()
            b = Backend(self, kw)
            self.backends.append(b)
            return b

        def router(body, client, **kw):
            self.routed.append(client)
            return {**self.ROUTE, "route_id": f"r{len(self.routed)}"}

        self.reg = Registry(gateway_url="", token=TOKEN, router=router, executed=lambda r: None, codex_home=self.home,
                            session_factories={"claude-cli": lambda reg, **kw: make(reg, **kw),
                                               "codex-cli": lambda reg, **kw: make(reg, **kw)})
        self.store = server.open_recovery()
        self.reg.attach_recovery(self.store)
        self.httpd = ProviderServer(("127.0.0.1", 0), self.reg)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def crash(self):
        """The process is gone: nothing is written on the way out; the OS drops the lock."""
        if self.httpd is None:
            return
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd = None
        if self.store is not None:
            self.store.close()

    def restart(self):
        self.crash()
        self.start()

    def post(self, messages, headers=None, token=TOKEN, stream=False, path="/v1/messages", tools=None, key="messages"):
        body = {"model": "cortados", "tools": [READ] if tools is None else tools, key: messages, "stream": stream}
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"content-type": "application/json", "authorization": f"Bearer {token}",
                                              **HEADERS, **(headers or {})})
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read().decode()
            return raw if stream else json.loads(raw)

    def refused(self, messages, **kw):
        """(status, message, x-should-retry) of a refused request."""
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.post(messages, **kw)
        e = cm.exception
        return e.code, json.loads(e.read())["error"]["message"], e.headers.get("x-should-retry")

    def terminal(self, code, messages, **kw):
        n, m = len(self.backends), len(self.routed)
        with self.assertLogs("cortados.provider", "WARNING") as logs:
            status, msg, retry = self.refused(messages, **kw)
        self.assertEqual((status, retry), (400, "false"), msg)
        self.assertTrue(any(f"rebuild=refused:{code}" in line for line in logs.output), logs.output)
        self.assertEqual((len(self.backends), len(self.routed)), (n, m))    # no backend, no fresh route
        return msg

    def converse(self, *texts, headers=None):
        history = []
        for t in texts:
            history.append({"role": "user", "content": t})
            history.append({"role": "assistant", "content": self.post(history, headers=headers)["content"]})
        return history

    def rows(self):
        db = sqlite3.connect(os.path.join(self.home, "recovery", "v1", "state.sqlite"))
        db.row_factory = sqlite3.Row
        with contextlib.closing(db):
            return [dict(r) for r in db.execute("SELECT * FROM conversation ORDER BY created_at")]

    def lineages(self):
        db = sqlite3.connect(os.path.join(self.home, "recovery", "v1", "state.sqlite"))
        with contextlib.closing(db):
            return list(db.execute("SELECT used, pending FROM lineage"))

    def sql(self, *stmts):
        db = sqlite3.connect(os.path.join(self.home, "recovery", "v1", "state.sqlite"))
        with contextlib.closing(db):
            for s in stmts:
                db.execute(s)
            db.commit()

    def failing_store(self, method):
        p = mock.patch.object(self.store, method, side_effect=recovery.RecoveryError("write_failed"))
        p.start()
        return p


def u(text):
    return {"role": "user", "content": text}


class CommitAndRestartTests(World):
    def test_committed_conversation_survives_restart_on_its_frozen_route(self):
        history = self.converse("hello", "second")
        (row,) = self.rows()
        self.assertEqual((row["state"], row["length"]), ("COMMITTED", 2))
        self.restart()
        r = self.post(history + [u("third")])
        self.assertTrue(r["content"][0]["text"].endswith("third"))
        self.assertEqual(len(self.routed), 1)                               # never re-scored
        self.assertEqual(self.backends[-1].kw["model"], "claude-test-model")
        (s,) = self.reg.sessions.values()
        self.assertEqual(s.route["route_id"], "r1")
        self.assertEqual(s.route["route"]["chosen"]["lane"], "claude")       # what the quota floor reads
        self.assertEqual(s.rebuild_budget.used, 1)
        (row,) = self.rows()                                                 # the old record was replaced
        self.assertEqual((row["id"], row["state"], row["length"]), (s.id, "COMMITTED", 3))
        history += [u("third"), {"role": "assistant", "content": r["content"]}]
        self.assertEqual(self.post(history + [u("4")])["content"][0]["text"], "echo: 4")
        self.assertEqual(len(self.backends), 2)

    def test_codex_conversation_survives_restart(self):
        self.ROUTE = {**World.ROUTE, "provider": "codex-cli", "model": "gpt-test"}
        history = self.converse("hello")
        home = os.path.realpath(self.home)
        self.assertEqual(self.backends[0].kw["codex_home"], home)
        self.restart()
        self.reg.codex_home = tempfile.gettempdir()                          # the default moved meanwhile
        self.post(history + [u("second")])
        self.assertEqual(self.backends[1].kw["codex_home"], home)            # the frozen login, not the new default

    def test_a_moved_codex_login_is_refused_not_replaced(self):
        self.ROUTE = {**World.ROUTE, "provider": "codex-cli", "model": "gpt-test"}
        login = os.path.join(self.home, "codex")
        os.mkdir(login)
        self.reg.codex_home = login
        history = self.converse("hello")
        os.rmdir(login)
        self.restart()
        self.terminal("binding_unavailable", history + [u("second")])

    def test_pending_tool_call_is_answered_after_restart(self):
        history = [u("please use tool")]
        use = self.post(history)["content"]
        self.restart()
        history += [{"role": "assistant", "content": use},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": use[0]["id"], "content": "ok"}]}]
        self.post(history)
        self.assertEqual(len(self.backends), 2)

    def test_first_recovered_turn_is_running_before_dispatch(self):
        history = self.converse("hello")
        self.restart()
        seen = []
        self.on_send = lambda b: seen.append([(r["id"], r["state"]) for r in self.rows()])
        self.post(history + [u("second")])
        self.assertEqual(seen, [[(self.backends[-1].id, "RUNNING_UNKNOWN")]])

    def test_a_crash_after_a_recovered_turn_started_is_inflight_unknown(self):
        history = self.converse("hello")
        self.restart()
        with mock.patch.object(Backend, "run_turn", side_effect=KeyboardInterrupt):   # this thread dies; nothing is written
            with mock.patch.object(threading, "excepthook"):
                with self.assertRaises(Exception):
                    self.post(history + [u("second")])
        self.restart()
        self.terminal("inflight_unknown", history + [u("second")])


class AnchorTests(World):
    def test_previous_anchor_with_same_input_is_lost_reply(self):
        history = self.converse("hello", "second")
        self.restart()
        msg = self.terminal("lost_reply", history[:2] + [u("second")])
        self.assertIn("start a new conversation", msg)
        self.assertTrue(self.post(history + [u("third")]))                   # its own anchor still recovers

    def test_previous_anchor_with_other_input_is_no_writer(self):
        history = self.converse("hello", "second")
        self.restart()
        self.terminal("no_writer", history[:2] + [u("another direction")])

    def test_running_anchor_is_inflight_unknown(self):
        history = self.converse("hello")
        self.sql("UPDATE conversation SET state='RUNNING_UNKNOWN', digest=''")
        self.crash()
        self.reseal()
        self.start()
        self.terminal("inflight_unknown", history + [u("second")])

    def reseal(self):
        """Give every edited row a valid digest, as the store itself would have written it."""
        for row in self.rows():
            self.sql(f"UPDATE conversation SET digest='{recovery.row_digest(row)}' WHERE id='{row['id']}'")

    def test_duplicate_durable_anchors_are_terminal(self):
        history = self.converse("hello")
        (row,) = self.rows()
        twin = {**row, "id": uuid.uuid4().hex}
        twin["digest"] = recovery.row_digest(twin)
        cols = ", ".join(twin)
        db = sqlite3.connect(os.path.join(self.home, "recovery", "v1", "state.sqlite"))
        with contextlib.closing(db):
            db.execute(f"INSERT INTO conversation ({cols}) VALUES ({', '.join('?' * len(twin))})", list(twin.values()))
            db.commit()
        self.restart()
        self.terminal("ambiguous_writer", history + [u("second")])

    def test_wrong_scope_gets_generic_refusal(self):
        history = self.converse("hello")
        self.restart()
        msg = self.terminal("no_writer", history + [u("x")], headers={"X-Claude-Code-Session-Id": "another"})
        self.assertIn("no live conversation of this client", msg)
        self.assertTrue(self.post(history + [u("mine")]))

    def test_wrong_bearer_fails_before_lookup(self):
        history = self.converse("hello")
        self.restart()
        with mock.patch.object(self.reg, "find", side_effect=AssertionError("looked up")):
            self.assertEqual(self.refused(history + [u("x")], token="nope")[0], 401)

    def test_a_request_in_another_band_window_never_continues_a_durable_record(self):
        history = self.converse("hello")
        self.restart()
        (rec,) = self.reg.recoverable.values()
        self.assertIsNone((rec.route or {}).get(server.ASKED_WINDOW_KEY))
        turn = server.anthropic_wire.parse_request({"tools": [READ], "messages": history + [u("x")]})
        with self.assertRaises(server.Fork):
            self.reg.find(turn, None, rec.scope, rec.wire_path, client=rec.client, window="R2")


class InProcessTests(World):
    def test_normal_continuation_and_retry_replay_with_flag_on(self):
        history = self.converse("hello", "second")
        again = self.post(history[:2] + [u("second")])                       # a lost response, retried in process
        self.assertEqual(again["content"], history[3]["content"])
        self.assertEqual((len(self.backends), self.sent), (1, ["hello", "second"]))
        self.post(history[:2] + [u("edited")])                               # a branch, as without the flag
        self.assertEqual(len(self.backends), 2)

    def test_identical_openings_are_not_refused(self):
        a, b = self.converse("same"), self.converse("same")
        self.assertEqual(len(self.backends), 2)
        self.restart()
        self.post([u("same")])                                               # an opening resent after a crash opens fresh
        self.assertEqual(len(self.routed), 3)
        self.assertEqual(a, b)

    def test_idle_expiry(self):
        history = self.converse("hello")
        (s,) = self.reg.sessions.values()
        s.last_used = time.time() - server.IDLE_S - 1
        self.reg.reap(server.IDLE_S)
        self.assertIsNotNone(self.rows()[0]["closed_at"])                    # reaped, recorded first
        self.restart()
        self.assertEqual(len(self.reg.recoverable), 1)
        self.crash()
        real = time.time
        with mock.patch.object(recovery.time, "time", lambda: real() + server.recover_ttl_s() + 5):
            self.start()
            self.assertEqual(self.reg.recoverable, {})
            self.assertEqual(self.rows(), [])
            self.terminal("no_writer", history + [u("late")])

    def test_a_run_past_its_own_deadline_is_not_recovered(self):
        history = self.converse("hello", headers={"x-cortados-run-id": "t20261202000000-aaaaaaaa"})
        (s,) = self.reg.sessions.values()
        s.run_since -= server.CHILD_RUN_MAX_S
        history += [u("2")]
        history += [{"role": "assistant", "content": self.post(history, headers={
            "x-cortados-run-id": "t20261202000000-aaaaaaaa"})["content"]}]
        self.restart()
        self.assertEqual(self.reg.recoverable, {})

    def test_a_dropped_conversation_leaves_no_record(self):
        self.converse("hello")
        (s,) = self.reg.sessions.values()
        self.reg.drop(s)
        self.assertEqual(self.rows(), [])

    def test_a_reap_whose_record_cannot_be_written_keeps_the_conversation(self):
        self.converse("hello")
        (s,) = self.reg.sessions.values()
        s.last_used = time.time() - server.IDLE_S - 1
        p = self.failing_store("put")
        with self.assertLogs("cortados.provider", "ERROR"):
            self.reg.reap(server.IDLE_S)
        p.stop()
        self.assertEqual(list(self.reg.sessions.values()), [s])
        self.assertFalse(s.closed)


class FailureTests(World):
    def test_dispatch_intent_write_failure_sends_nothing_and_keeps_committed(self):
        history = self.converse("hello")
        p = self.failing_store("put")
        status, _, _ = self.refused(history + [u("second")])
        p.stop()
        self.assertEqual((status, self.sent), (503, ["hello"]))
        self.assertEqual(self.rows()[0]["state"], "COMMITTED")
        self.post(history + [u("second")])                                   # the same backend still serves it
        self.assertEqual(len(self.backends), 1)

    def test_an_ambiguous_intent_write_is_restored_to_committed(self):
        history = self.converse("hello")
        real = self.store.put

        def written_then_failed(rec, **kw):
            real(rec, **kw)
            raise recovery.RecoveryError("write_failed")
        with mock.patch.object(self.store, "put", side_effect=written_then_failed):
            self.assertEqual(self.refused(history + [u("second")])[0], 503)
        self.assertEqual(self.sent, ["hello"])
        self.restart()
        self.post(history + [u("second")])                                   # nothing was sent: still committed

    def test_failed_dispatch_is_terminal(self):
        history = self.converse("hello")

        def boom(b):
            raise BridgeError("the headless CLI exited with code 1")
        self.on_send = boom
        self.assertEqual(self.refused(history + [u("second")])[0], 502)
        self.on_send = None
        self.assertTrue(self.backends[0].closed)
        self.assertEqual(self.rows()[0]["state"], "FAILED_UNKNOWN")
        self.assertEqual(self.refused(history + [u("second")])[0], 400)      # the tombstone, as today
        self.restart()
        self.terminal("inflight_unknown", history + [u("second")])

    def test_an_unexpected_error_after_dispatch_closes_the_backend(self):
        history = self.converse("hello")

        def bug(b):
            raise RuntimeError("bug")
        self.on_run = bug
        self.assertEqual(self.refused(history + [u("second")])[0], 502)
        self.on_run = None
        self.assertTrue(self.backends[0].closed)
        self.assertEqual(self.rows()[0]["state"], "FAILED_UNKNOWN")

    def test_commit_write_failure_exposes_no_reply(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                history = self.converse(f"hello {stream}")
                real, calls = self.store.put, []

                def second_fails(rec, **kw):
                    calls.append(rec["state"])
                    if rec["state"] == "COMMITTED":
                        raise recovery.RecoveryError("write_failed")
                    return real(rec, **kw)
                with mock.patch.object(self.store, "put", side_effect=second_fails):
                    if stream:
                        raw = self.post(history + [u("second")], stream=True)
                        self.assertIn("event: error", raw)
                        self.assertNotIn("echo: second", raw)
                        self.assertNotIn("content_block", raw)
                    else:
                        self.assertEqual(self.refused(history + [u("second")])[0], 502)
                self.assertEqual(calls, ["RUNNING_UNKNOWN", "COMMITTED"])
                self.assertTrue(self.backends[-1].closed)
                self.assertEqual(self.reg.sessions, {})
                self.assertEqual(self.rows()[-1]["state"], "FAILED_UNKNOWN")
                self.assertEqual(self.refused(history + [u("second")])[0], 400)

    def test_commit_write_failure_exposes_no_reply_on_responses(self):
        kw = dict(path="/v1/responses", key="input", tools=[READ_FN], headers={"session-id": "codex-restart"})
        for stream in (False, True):
            with self.subTest(stream=stream):
                history = [Process.user("responses", f"hello {stream}")]
                history += self.post(history, **kw)["output"] + [Process.user("responses", "second")]
                real, calls = self.store.put, []

                def second_fails(rec, **put):
                    calls.append(rec["state"])
                    if rec["state"] == "COMMITTED":
                        raise recovery.RecoveryError("write_failed")
                    return real(rec, **put)
                with mock.patch.object(self.store, "put", side_effect=second_fails):
                    if stream:
                        raw = self.post(history, stream=True, **kw)
                        self.assertIn("event: response.failed", raw)
                        for body in ("echo: second", "response.output_item", "response.completed", "output_text"):
                            self.assertNotIn(body, raw)
                    else:
                        with self.assertRaises(urllib.error.HTTPError) as cm:
                            self.post(history, **kw)
                        self.assertEqual(cm.exception.code, 502)
                        self.assertNotIn("echo: second", cm.exception.read().decode())
                self.assertEqual(calls, ["RUNNING_UNKNOWN", "COMMITTED"])
                self.assertTrue(self.backends[-1].closed)
                self.assertEqual(self.reg.sessions, {})
                self.assertEqual(self.rows()[-1]["state"], "FAILED_UNKNOWN")
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    self.post(history, **kw)
                self.assertEqual((cm.exception.code, cm.exception.headers.get("x-should-retry")), (400, "false"))

    def test_a_full_disk_exposes_no_reply_and_damages_no_record(self):
        """sqlite's own SQLITE_FULL, not a fake: the database may not grow any more."""
        history = self.converse("hello")
        db = self.store._db
        db.execute(f"PRAGMA max_page_count={db.execute('PRAGMA page_count').fetchone()[0]}")
        n = 0
        with self.assertLogs("cortados.provider", "ERROR") as logs:
            while True:
                n += 1
                self.assertLess(n, 200, "the database never filled up")
                try:
                    self.post([u(f"opening {n}")], headers={"X-Claude-Code-Session-Id": f"s{n}"})
                except urllib.error.HTTPError as exc:
                    self.assertEqual(exc.code, 502)
                    self.assertNotIn("echo:", exc.read().decode())
                    break
        self.assertTrue(any("write failed: OperationalError" in line for line in logs.output), logs.output)
        self.assertTrue(self.backends[-1].closed)
        self.assertEqual(len(self.rows()), n)                                # hello and the n-1 that were committed
        self.assertEqual({r["state"] for r in self.rows()}, {"COMMITTED"})
        db.execute("PRAGMA max_page_count=1000000")                          # space again
        self.restart()
        self.post(history + [u("second")])

    def test_a_database_another_process_holds_sends_nothing(self):
        history = self.converse("hello")
        self.store._db.execute("PRAGMA busy_timeout=200")
        other = sqlite3.connect(os.path.join(self.home, "recovery", "v1", "state.sqlite"), isolation_level=None,
                                check_same_thread=False)
        self.addCleanup(other.close)
        other.execute("BEGIN EXCLUSIVE")
        with self.assertLogs("cortados.provider", "ERROR") as logs:
            self.assertEqual(self.refused(history + [u("second")])[0], 503)
        self.assertTrue(any("write failed: OperationalError" in line for line in logs.output), logs.output)
        self.assertEqual(self.sent, ["hello"])
        other.execute("ROLLBACK")
        self.store._db.execute("PRAGMA busy_timeout=10000")
        other.execute("BEGIN EXCLUSIVE")                                     # held for a moment: waited out
        t = threading.Timer(0.3, other.execute, ("ROLLBACK",))
        t.start()
        r = self.post(history + [u("second")])
        t.join()
        history += [u("second"), {"role": "assistant", "content": r["content"]}]
        self.assertEqual((self.rows()[0]["state"], len(self.backends)), ("COMMITTED", 1))
        self.store._db.execute("PRAGMA busy_timeout=200")
        self.on_run = lambda b: other.execute("BEGIN EXCLUSIVE")             # between the dispatch and the commit
        status, msg, _ = self.refused(history + [u("third")])
        self.on_run = None
        self.assertEqual(status, 502, msg)
        self.assertNotIn("echo:", msg)
        other.execute("ROLLBACK")
        self.assertEqual(self.rows()[0]["state"], "RUNNING_UNKNOWN")         # the failure itself could not be written
        self.restart()
        self.terminal("inflight_unknown", history + [u("third")])

    def test_an_opening_whose_commit_fails_exposes_no_reply(self):
        p = self.failing_store("put")
        self.assertEqual(self.refused([u("hello")])[0], 502)
        p.stop()
        self.assertEqual((self.reg.sessions, self.rows()), ({}, []))
        self.assertTrue(self.backends[0].closed)

    def test_uncommitted_reply_is_not_replayed(self):
        history = self.converse("hello")
        real, at_commit, go = self.store.put, threading.Event(), threading.Event()

        def slow(rec, **kw):
            if rec["state"] == "COMMITTED":
                at_commit.set()
                go.wait(10)
                raise recovery.RecoveryError("write_failed")
            return real(rec, **kw)
        with mock.patch.object(self.store, "put", side_effect=slow):
            out = []
            t = threading.Thread(target=lambda: out.append(self.refused(history + [u("second")])[0]))
            t.start()
            self.assertTrue(at_commit.wait(10))
            try:
                # The reply is in memory but not durable: a retry is told to come back, never handed it.
                self.assertEqual(self.refused(history + [u("second")])[0], server.BUSY_STATUS)
            finally:
                go.set()
                t.join(10)
        self.assertEqual(out, [502])


class BudgetTests(World):
    def test_rebuild_budget_survives_restart(self):
        history = self.converse("hello")
        with mock.patch.object(server, "REBUILD_MAX", 2):
            for i in range(2):
                self.restart()
                history.append(u(str(i)))
                history.append({"role": "assistant", "content": self.post(history)["content"]})
            self.assertEqual(self.lineages(), [(2, 0)])
            self.restart()
            status, msg, retry = self.refused(history + [u("x")])
        self.assertEqual((status, retry), (400, "false"))
        self.assertIn("rebuild limit (2 rebuilds)", msg)

    def test_crash_pending_budget_is_charged(self):
        history = self.converse("hello")
        self.sql("UPDATE lineage SET pending=1")
        self.restart()
        self.assertEqual(self.lineages(), [(1, 0)])
        self.post(history + [u("x")])
        self.assertEqual(self.lineages(), [(2, 0)])

    def test_a_missing_lineage_is_corrupt_never_zero_used(self):
        history = self.converse("hello")
        for damage in ("DELETE FROM lineage", "UPDATE lineage SET used='x', pending=1", "UPDATE lineage SET pending=0.5"):
            with self.subTest(damage):
                self.sql("DELETE FROM lineage")
                for r in self.rows():
                    self.sql(f"INSERT INTO lineage VALUES ('{r['lineage']}', 5, 0)")
                self.crash()
                self.sql(damage)
                before = self.lineages()
                for _ in range(2):                                           # kept as it is, start after start
                    with self.assertLogs("cortados.provider", "ERROR") as logs:
                        self.start()
                    self.assertTrue(any("lineage" in line for line in logs.output), logs.output)
                    self.assertEqual(self.reg.recoverable, {})
                    self.terminal("recovery_corrupt", history + [u("x")])
                    self.assertEqual((len(self.rows()), self.lineages()), (1, before))
                    self.crash()
                self.start()

    def test_a_lineage_lost_while_running_refuses_its_rebuild(self):
        history = self.converse("hello")
        self.restart()
        self.sql("DELETE FROM lineage")
        for _ in range(2):
            status, msg, retry = self.refused(history + [u("x")])
            self.assertEqual((status, retry), (400, "false"), msg)
        self.assertEqual((len(self.backends), self.lineages(), self.sent), (1, [], ["hello"]))

    def test_a_lineage_lost_while_running_refuses_the_next_turn(self):
        history = self.converse("hello")
        for stream in (False, True):
            with self.subTest(stream=stream):
                self.sql("DELETE FROM lineage")
                if stream:
                    raw = self.post(history + [u("x")], stream=True)
                    self.assertIn("event: error", raw)
                    self.assertIn("invalid_request_error", raw)
                else:
                    status, msg, retry = self.refused(history + [u("x")])
                    self.assertEqual((status, retry), (400, "false"), msg)
                self.assertEqual((self.lineages(), self.sent), ([], ["hello"]))

    def test_an_owed_record_is_written_with_its_lineage(self):
        """A seeded conversation's first record can be an owed one: its write failed, so did its lineage's."""
        self.converse("hello")
        (s,) = self.reg.sessions.values()
        self.sql("DELETE FROM conversation", "DELETE FROM lineage")
        with mock.patch.object(self.store, "put", side_effect=recovery.RecoveryError("write_failed")):
            with self.assertRaises(recovery.RecoveryError):
                self.reg.record_dispatch(s)
        self.assertEqual((len(self.rows()), self.lineages()), (1, [(0, 0)]))

    def test_budget_is_reserved_before_the_backend_starts(self):
        history = self.converse("hello")
        self.restart()
        seen = []
        self.on_create = lambda: seen.append(self.lineages())
        self.post(history + [u("x")])
        self.assertEqual((seen, self.lineages()), ([[(0, 1)]], [(1, 0)]))

    def test_failed_start_releases_only_when_no_backend_started(self):
        history = self.converse("hello")
        self.restart()
        for text, used in (("cannot start 'claude' as the headless Claude CLI: gone", 0),
                           ("the headless CLI exited with code 1", 1)):
            with self.subTest(text=text):
                def boom():
                    raise BridgeError(text)
                self.on_create = boom
                self.assertEqual(self.refused(history + [u("x")])[0], 502)
                self.assertEqual(self.lineages(), [(used, 0)])
                (rec,) = self.reg.recoverable.values()
                self.assertEqual((rec.rebuild_budget.used, rec.rebuild_budget.pending), (used, 0))
        self.on_create = None
        self.post(history + [u("x")])                                        # the record itself was kept

    def test_publication_write_failure_closes_the_new_backend_and_charges_it(self):
        history = self.converse("hello")
        self.restart()
        p = self.failing_store("publish")
        self.assertEqual(self.refused(history + [u("x")])[0], 503)
        p.stop()
        self.assertTrue(self.backends[-1].closed)
        self.assertEqual(self.reg.sessions, {})
        (rec,) = self.reg.recoverable.values()
        self.assertEqual((rec.rebuild_budget.used, rec.rebuild_budget.pending), (1, 0))
        self.assertEqual(self.sent, ["hello"])

    def test_two_recoverers_start_one_backend(self):
        history = self.converse("hello")
        self.restart()
        barrier, out = threading.Barrier(2), []

        def go():
            barrier.wait()
            try:
                out.append(self.post(history + [u("x")])["content"])
            except urllib.error.HTTPError as exc:
                out.append(exc.code)
        ts = [threading.Thread(target=go) for _ in range(2)]
        [t.start() for t in ts]
        [t.join(20) for t in ts]
        self.assertEqual(len(self.backends), 2)                              # the original and ONE replacement
        self.assertEqual(len(self.sent), 2)                                  # one dispatch of the recovered turn
        self.assertTrue(any(isinstance(o, list) for o in out), out)


class StoreTests(World):
    def path(self, *p):
        return os.path.join(self.home, "recovery", "v1", *p)

    def open_fails(self, code):
        with self.assertLogs("cortados.provider", "ERROR") as logs:
            with self.assertRaises(recovery.RecoveryError) as cm:
                server.open_recovery()
        self.assertEqual(cm.exception.code, code)
        self.assertTrue(any(code in line for line in logs.output))

    def test_second_provider_cannot_acquire_store(self):
        self.open_fails("store_locked")
        self.crash()
        self.start()

    def test_flag_off_writes_nothing(self):
        history = self.converse("hello")
        self.crash()
        before = {p.name: p.read_bytes() for p in Path(self.path()).iterdir()}
        for value in ("off", ""):
            with mock.patch.dict(os.environ, {"CORTADOS_PROVIDER_RESTART_SURVIVAL": value}):
                with mock.patch.object(recovery.Store, "open", side_effect=AssertionError("opened")):
                    self.start()
                    self.assertIsNone(self.store)
                    self.terminal("no_writer", history + [u("x")])           # existing records are not read
                    self.converse("other")
                    self.crash()
        self.assertEqual({p.name: p.read_bytes() for p in Path(self.path()).iterdir()}, before)
        self.start()                                                         # ...and are there for a later flag-on start
        self.post(history + [u("x")])

    def test_flag_off_creates_no_directory(self):
        self.crash()
        shutil.rmtree(os.path.join(self.home, "recovery"))
        with mock.patch.dict(os.environ):
            del os.environ["CORTADOS_PROVIDER_RESTART_SURVIVAL"]
            self.start()
            self.converse("hello")
            self.crash()
        self.assertFalse(os.path.exists(os.path.join(self.home, "recovery")))

    def test_bad_flag_value_is_refused(self):
        with mock.patch.dict(os.environ, {"CORTADOS_PROVIDER_RESTART_SURVIVAL": "yes please"}):
            with self.assertRaises(ValueError):
                server.open_recovery()

    def test_corrupt_store_is_refused_and_kept(self):
        self.converse("hello")
        self.crash()
        for junk in (b"not a database at all, sorry" * 50, b""):
            Path(self.path("state.sqlite")).write_bytes(junk)
            self.open_fails("store_corrupt")
            self.assertEqual(Path(self.path("state.sqlite")).read_bytes(), junk)

    def test_unknown_schema_is_refused(self):
        self.crash()
        self.sql("PRAGMA user_version=99")
        self.open_fails("store_schema")

    def test_missing_database_is_not_recreated(self):
        self.crash()
        os.unlink(self.path("state.sqlite"))
        self.open_fails("store_missing")
        self.assertFalse(os.path.exists(self.path("state.sqlite")))

    def test_unsafe_store_is_refused(self):
        self.crash()
        db, lock, real = self.path("state.sqlite"), self.path("provider.lock"), os.path.join(self.home, "elsewhere")
        for p in (db, lock):
            os.chmod(p, 0o644)
            self.open_fails("store_unsafe")
            os.chmod(p, 0o600)
        for d in (self.path(), os.path.join(self.home, "recovery")):
            os.chmod(d, 0o755)
            self.open_fails("store_unsafe")
            os.chmod(d, 0o700)
        os.link(db, real)
        self.open_fails("store_unsafe")
        os.unlink(real)
        for p in (db, lock, self.path()):
            os.rename(p, real)
            os.symlink(real, p)
            self.open_fails("store_unsafe")
            os.unlink(p)
            os.rename(real, p)
        os.symlink(real, self.path("state.sqlite-journal"))
        self.open_fails("store_unsafe")
        os.unlink(self.path("state.sqlite-journal"))
        self.start()

    def test_store_modes(self):
        self.converse("hello")
        self.assertEqual(stat.S_IMODE(os.stat(self.path()).st_mode), 0o700)
        for p in Path(self.path()).iterdir():
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p)

    def test_corrupt_record_is_terminal(self):
        history = self.converse("hello")
        self.sql("""UPDATE conversation SET binding='{"provider": "claude-cli", "model": "another"}'""")
        self.crash()
        with self.assertLogs("cortados.provider", "ERROR"):
            self.start()
        self.assertEqual(self.reg.recoverable, {})
        self.terminal("recovery_corrupt", history + [u("x")])
        self.assertEqual(len(self.rows()), 1)                                # kept, not replaced

    def test_store_holds_no_request_or_reply_text(self):
        self.post([u("SECRET-PROMPT please use tool")])
        self.converse("SECRET-PROMPT")
        raw = b"".join(p.read_bytes() for p in Path(self.path()).iterdir())
        for secret in (b"SECRET", b"echo:", TOKEN.encode(), b"8c0f6a52", b"api_key", b"hard_rules", b"toolu_"):
            self.assertNotIn(secret, raw)

    def test_record_count_is_bounded(self):
        with mock.patch.object(server, "RECOVERABLE_MAX", 2):
            for i in range(4):
                self.converse(f"m{i}", headers={"X-Claude-Code-Session-Id": f"c{i}"})
            self.assertEqual(len(self.rows()), 4)                            # live ones are never evicted
            self.restart()
            self.assertEqual((len(self.rows()), len(self.reg.recoverable)), (2, 2))

    def test_a_conversation_the_contract_excludes_is_never_recorded(self):
        for path, s in (("no identity", {"X-Claude-Code-Session-Id": ""}),):
            with self.subTest(path):
                self.converse("hello", headers=s)
                self.assertEqual(self.rows(), [])
        self.assertFalse(self.reg._recordable(server.LocalSession(self.reg, model="m")))
        self.assertFalse(self.reg._recordable(server.ApiSession(self.reg, model="m")))
        self.assertFalse(self.reg._recordable(server.VendorSession(self.reg, model="m")))


class Process:
    """tests/fixtures/restart_provider.py as a child of this test; nothing else is ever signalled."""

    def __init__(self, case, kind="fake", **env):
        self.case, self.kind, self.home, self.work = case, kind, tempfile.mkdtemp(), Path(tempfile.mkdtemp())
        case.addCleanup(shutil.rmtree, self.home, True)
        case.addCleanup(shutil.rmtree, str(self.work), True)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.env = {**os.environ, "CORTADOS_HOME": self.home, "CORTADOS_PROVIDER_RESTART_SURVIVAL": "on",
                    "CORTADOS_SCARCITY_REFRESH": "off", "CORTADOS_VENDOR_LANES_CONFIG": "/nonexistent", **env}
        self.p = None
        case.addCleanup(self.kill)
        self.start()

    def start(self):
        with open(self.work / "log", "a") as log:
            self.p = subprocess.Popen([sys.executable, "-B", str(FIXTURE), str(self.port), str(self.work),
                                       self.kind], env=self.env, stdout=subprocess.DEVNULL, stderr=log)
        end = time.time() + 30
        while time.time() < end:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2).read()
                return
            except OSError:
                if self.p.poll() is not None:
                    break
                time.sleep(0.05)
        self.case.fail("provider did not start: " + (self.work / "log").read_text()[-2000:])

    def kill(self):
        if self.p is not None and self.p.poll() is None:
            self.p.kill()
            self.p.wait(10)

    def lines(self, name):
        f = self.work / name
        return f.read_text().splitlines() if f.exists() else []

    def wait_dispatched(self, n):
        end = time.time() + 20
        while len(self.lines("dispatched")) < n:
            self.case.assertLess(time.time(), end, "turn never dispatched")
            time.sleep(0.02)

    def post(self, wire, items, timeout=40, stream=False, one_shot=False):
        path, key, tools = (("/v1/messages", "messages", [READ]) if wire == "messages" else
                            ("/v1/responses", "input", [READ_FN]))
        tools = [] if one_shot else tools
        ident = {"X-Claude-Code-Session-Id": "e2e"} if wire == "messages" else {"session-id": "e2e"}
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method="POST", headers={
            "content-type": "application/json", "authorization": f"Bearer {TOKEN}", "user-agent": "fake-child/1", **ident},
            data=json.dumps({"model": "cortados", "tools": tools, key: items, "stream": stream,
                             **({"instructions": "s"} if wire == "responses" else {})}).encode())
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            return raw if stream else json.loads(raw)

    def term(self):
        """SIGTERM, and wait until it is acted on."""
        self.p.send_signal(signal.SIGTERM)
        end = time.time() + 10
        while "draining" not in (self.work / "log").read_text():
            self.case.assertIsNone(self.p.poll(), "the provider ended instead of draining")
            self.case.assertLess(time.time(), end, "SIGTERM never started a drain")
            time.sleep(0.02)

    @staticmethod
    def user(wire, text):
        return u(text) if wire == "messages" else {"type": "message", "role": "user",
                                                   "content": [{"type": "input_text", "text": text}]}

    @staticmethod
    def reply(wire, r):
        return [{"role": "assistant", "content": r["content"]}] if wire == "messages" else r["output"]


class DrainTests(unittest.TestCase):
    def test_sigterm_drain_both_wires(self):
        for wire, stream in (("messages", False), ("messages", True), ("responses", False), ("responses", True)):
            with self.subTest(wire=wire, stream=stream):
                self.drain(wire, stream)

    def drain(self, wire, stream):
        prov = Process(self)
        history = [Process.user(wire, "hello")]
        history += Process.reply(wire, prov.post(wire, history)) + [Process.user(wire, "block")]
        got = []
        t = threading.Thread(target=lambda: got.append(prov.post(wire, history, stream=stream)))
        t.start()
        prov.wait_dispatched(2)
        prov.term()
        prov.p.send_signal(signal.SIGTERM)                                   # a second one changes nothing
        for path in ("wire", "count"):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                if path == "wire":
                    prov.post(wire, [Process.user(wire, "new")])
                else:
                    urllib.request.urlopen(urllib.request.Request(
                        f"http://127.0.0.1:{prov.port}/v1/messages/count_tokens", data=b"{}",
                        headers={"authorization": f"Bearer {TOKEN}"}), timeout=10)
            e = cm.exception
            self.assertEqual((e.code, e.headers.get("Retry-After"), e.headers.get("x-should-retry")), (503, "1", None))
            body = json.loads(e.read())
            self.assertIn("restart", body["error"]["message"])
            if path == "wire" and wire == "messages":
                self.assertEqual((body["type"], body["error"]["type"]), ("error", "overloaded_error"))
        with self.assertRaises(urllib.error.HTTPError) as cm:                # a wrong bearer is told nothing of it
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{prov.port}/v1/messages", data=b"{}"),
                                   timeout=10)
        self.assertEqual(cm.exception.code, 401)
        urllib.request.urlopen(f"http://127.0.0.1:{prov.port}/health", timeout=5).read()   # still served
        self.assertIsNone(prov.p.poll())
        (prov.work / "release").touch()
        t.join(20)
        self.assertEqual(prov.p.wait(20), 0)
        self.assertEqual(len(got), 1)                                        # the admitted turn was answered
        if stream:
            self.assertIn("echo: block", got[0])
            self.assertIn("event: response.completed" if wire == "responses" else "event: message_stop", got[0])
            answer = [json.loads(line[6:])["response"]["output"] for line in got[0].splitlines()
                      if line.startswith("data: ") and '"response.completed"' in line][0] if wire == "responses" else [{"role": "assistant", "content": [{"type": "text", "text": "echo: block"}]}]
        else:
            answer = Process.reply(wire, got[0])
        self.assertEqual(len(prov.lines("dispatched")), 2)
        prov.start()
        r = prov.post(wire, history + answer + [Process.user(wire, "after")])
        self.assertIn("after", json.dumps(r))
        self.assertEqual(prov.lines("backends"), ["fake-model"] * 2)

    def test_sigterm_drain_deadline_leaves_running_unknown(self):
        prov = Process(self, CORTADOS_PROVIDER_TURN_TIMEOUT_S="3")
        history = [u("hello")]
        history += Process.reply("messages", prov.post("messages", history)) + [u("wedge")]

        def ask():
            with contextlib.suppress(Exception):
                prov.post("messages", history)
        t = threading.Thread(target=ask)
        t.start()
        prov.wait_dispatched(2)
        began = time.time()
        prov.term()
        self.assertEqual(prov.p.wait(20), 0)
        self.assertGreater(time.time() - began, 1.5)                         # the turn had its own deadline
        t.join(20)
        db = sqlite3.connect(os.path.join(prov.home, "recovery", "v1", "state.sqlite"))
        with contextlib.closing(db):
            self.assertEqual(list(db.execute("SELECT state FROM conversation")), [(recovery.RUNNING_UNKNOWN,)])
        prov.start()
        with self.assertRaises(urllib.error.HTTPError) as cm:
            prov.post("messages", history)
        self.assertEqual((cm.exception.code, cm.exception.headers.get("x-should-retry")), (400, "false"))
        self.assertIn("may already have run", cm.exception.read().decode())
        self.assertEqual(len(prov.lines("backends")), 1)

    def test_sigterm_idle_stops_at_once_and_continues(self):
        prov = Process(self)
        history = [u("hello")]
        history += Process.reply("messages", prov.post("messages", history)) + [u("after")]
        prov.p.send_signal(signal.SIGTERM)
        self.assertEqual(prov.p.wait(10), 0)
        prov.start()
        self.assertIn("after", json.dumps(prov.post("messages", history)))

    def test_sigterm_with_the_flag_off_is_unhandled(self):
        prov = Process(self, CORTADOS_PROVIDER_RESTART_SURVIVAL="off")
        prov.p.send_signal(signal.SIGTERM)
        self.assertEqual(prov.p.wait(10), -signal.SIGTERM)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class RetirementTests(unittest.TestCase):
    """Real backend processes: every one is dead before the provider gives its lock up. The backend itself tries to take
    the lock for as long as it lives (fixtures/restart_backend.py)."""

    def stop(self, prov, text, *, one_shot=False, backends=1):
        """Ask `text`, SIGTERM the provider while it is unanswered, and return how long the stop took."""
        def ask():
            with contextlib.suppress(Exception):
                prov.post("messages", [u(text)], one_shot=one_shot)
        t = threading.Thread(target=ask, daemon=True)
        t.start()
        end = time.time() + 20
        while len(prov.lines("pids")) < backends:
            self.assertLess(time.time(), end, "the backend never started: " + (prov.work / "log").read_text()[-2000:])
            time.sleep(0.02)
        began = time.time()
        prov.term()
        self.assertEqual(prov.p.wait(45), 0)
        took = time.time() - began
        t.join(10)
        self.assertEqual([p for p in prov.lines("pids") if alive(int(p))], [])
        self.assertFalse((prov.work / "lock_released_early").exists(), "the lock was free while a backend lived")
        self.assertNotIn("not confirmed", (prov.work / "log").read_text())
        return took

    def provider(self, kind):
        prov = Process(self, kind, CORTADOS_PROVIDER_TURN_TIMEOUT_S="2")
        (prov.work / "stubborn").touch()                # ended only by the bridge's kill
        return prov

    def test_a_conversation_backend_is_retired_before_the_lock(self):
        self.stop(self.provider("claude"), "wedge")

    def test_a_one_shot_backend_is_retired_before_the_lock(self):
        self.stop(self.provider("claude"), "wedge", one_shot=True)

    def test_a_backend_still_starting_is_retired_before_the_lock(self):
        self.assertLess(self.stop(self.provider("codex"), "hello"), 30)      # not the handshake's own 60 s

    def test_several_backends_are_retired_in_one_close_time(self):
        prov = self.provider("claude")
        for i in range(3):
            prov.post("messages", [u(f"hello {i}")])
        self.assertLess(self.stop(prov, "wedge", backends=4), 20)

    def test_a_backend_that_cannot_be_retired_keeps_the_lock_until_exit(self):
        prov = Process(self, "hang", CORTADOS_PROVIDER_TURN_TIMEOUT_S="2")
        prov.post("messages", [u("hello")])
        prov.p.send_signal(signal.SIGTERM)
        lock, early = os.path.join(prov.home, "recovery", "v1", "provider.lock"), False
        end = time.time() + 45
        while prov.p.poll() is None and not early:
            self.assertLess(time.time(), end, "the provider never ended")
            with open(lock, "r+") as f:
                with contextlib.suppress(OSError):
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    time.sleep(0.5)                     # freed by the exit itself: the process is gone by now
                    early = prov.p.poll() is None
            time.sleep(0.02)
        self.assertEqual((prov.p.poll(), early), (0, False))
        self.assertIn("not confirmed", (prov.work / "log").read_text())


class FenceTests(World):
    """Registry.retire in process: what is still starting, unpublished or one-shot when the drain is over."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(server, "CLOSE_WAIT_S", 0.3)
        p.start()
        self.addCleanup(p.stop)

    def blocked(self, hook, **kw):
        """A request held in `hook` (on_create / on_run) until go is set: (go, its status list, its thread)."""
        at, go, out = threading.Event(), threading.Event(), []

        def hold(*_):
            at.set()
            go.wait(20)

        def ask():
            try:
                out.append(self.post([u("hello")], **kw)["content"])
            except urllib.error.HTTPError as exc:
                out.append(exc.code)
        setattr(self, hook, hold)
        t = threading.Thread(target=ask, daemon=True)
        t.start()
        self.assertTrue(at.wait(10))
        setattr(self, hook, None)
        return go, out, t

    def test_a_backend_that_finishes_starting_after_the_fence_is_never_published(self):
        for tools in (None, []):                                             # a conversation's and a one-shot's
            with self.subTest(tools=tools):
                go, out, t = self.blocked("on_create", tools=tools)
                n = []
                r = threading.Thread(target=lambda: n.append(self.reg.retire()))
                r.start()
                time.sleep(0.1)
                self.assertEqual(n, [])                                      # the start is waited for
                go.set()
                t.join(10)
                r.join(10)
                self.assertEqual((out, n, self.reg.sessions), ([503], [0], {}))
                self.assertTrue(self.backends[-1].closed)
                self.restart()

    def test_nothing_starts_after_the_fence(self):
        self.reg.fence()
        n = len(self.backends)
        self.assertEqual(self.refused([u("hello")])[0], 503)
        self.assertEqual((len(self.backends), self.reg.sessions), (n, {}))

    def test_a_start_that_never_ends_is_not_confirmed(self):
        go, _, t = self.blocked("on_create")
        began = time.time()
        with self.assertLogs("cortados.provider", "ERROR") as logs:
            self.assertEqual(self.reg.retire(), 1)
        self.assertLess(time.time() - began, 5)
        self.assertTrue(any("not confirmed" in line for line in logs.output))
        go.set()
        t.join(10)

    def test_a_superseded_backend_still_closing_is_waited_for(self):
        """Out of the registry is not retired: its close() is still running."""
        go, closing = threading.Event(), threading.Event()

        def slow(b):
            closing.set()
            go.wait(20)
            b.closed = True
        with mock.patch.object(Backend, "close", slow):
            self.converse("hello")
            (s,) = self.reg.sessions.values()
            d= threading.Thread(target=self.reg.drop, args=(s,))
            d.start()
            self.assertTrue(closing.wait(5))
            self.assertEqual(self.reg.sessions, {})
            n = []
            r = threading.Thread(target=lambda: n.append(self.reg.retire()))
            r.start()
            time.sleep(0.1)
            self.assertEqual(n, [])
            go.set()
            r.join(10)
            d.join(10)
        self.assertEqual(n, [0])

    def test_a_rebuild_past_the_fence_keeps_its_rebuild_charged(self):
        history = self.converse("hello")
        self.restart()
        self.on_create = self.reg.fence                                      # the drain ends while its backend starts
        self.assertEqual(self.refused(history + [u("x")])[0], 503)
        self.assertEqual((self.reg.sessions, self.sent), ({}, ["hello"]))
        self.assertTrue(self.backends[-1].closed)
        self.restart()
        (rec,) = self.reg.recoverable.values()
        self.assertEqual(rec.rebuild_budget.used, 1)                         # a process had started

    def test_closed_backends_are_forgotten(self):
        self.converse("hello")
        (s,) = self.reg.sessions.values()
        self.assertEqual(self.reg.backends.count(), 1)
        self.reg.drop(s)
        self.assertEqual(self.reg.backends.count(), 0)

    def test_flag_off_tracks_nothing(self):
        self.crash()
        with mock.patch.dict(os.environ, {"CORTADOS_PROVIDER_RESTART_SURVIVAL": "off"}):
            self.start()
        self.converse("hello")
        self.assertIsNone(self.reg.backends)
        self.assertNotIn("popen", self.backends[-1].kw)
        self.assertNotIn("close", vars(self.backends[-1]))


class Kill9Tests(unittest.TestCase):
    def test_kill9_between_turns_child_finishes(self):
        prov = Process(self)
        history, effects = [u("please use tool")], []
        r = prov.post("messages", history)
        while r["content"][0]["type"] == "tool_use":                         # the child's own loop
            use = r["content"][0]
            effects.append(use["id"])                                        # it runs its tool, then the provider dies
            prov.p.kill()
            prov.p.wait(10)
            prov.start()
            more = [{"type": "text", "text": "now use tool"}] if len(effects) == 1 else [{"type": "text", "text": "done?"}]
            history += [{"role": "assistant", "content": r["content"]},
                        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": use["id"], "content": "ok"}]
                         + more}]
            r = prov.post("messages", history)
        self.assertTrue(r["content"][0]["text"].startswith("echo:"), r)      # the child finished
        self.assertEqual((len(effects), len(set(effects))), (2, 2))          # each call issued once
        self.assertEqual(prov.lines("backends"), ["fake-model"] * 3)         # the original and one per restart
        self.assertEqual(len(prov.lines("dispatched")), 3)

    def test_kill9_mid_turn_is_refused(self):
        prov = Process(self)
        history = [u("hello")]
        history += Process.reply("messages", prov.post("messages", history)) + [u("block")]
        err = []

        def ask():
            try:
                prov.post("messages", history)
            except Exception as exc:
                err.append(type(exc).__name__)
        t = threading.Thread(target=ask)
        t.start()
        prov.wait_dispatched(2)
        prov.p.kill()
        prov.p.wait(10)
        t.join(20)
        self.assertTrue(err)
        prov.start()
        for _ in range(2):                                                   # terminal, and stays so
            with self.assertRaises(urllib.error.HTTPError) as cm:
                prov.post("messages", history)
            self.assertEqual((cm.exception.code, cm.exception.headers.get("x-should-retry")), (400, "false"))
            self.assertIn("may already have run", cm.exception.read().decode())
        self.assertEqual(len(prov.lines("backends")), 1)                     # no replacement backend
        self.assertEqual(len(prov.lines("dispatched")), 2)


INSTALLED = "CORTADOS_TEST_INSTALLED_CLIS"


@unittest.skipUnless(os.environ.get(INSTALLED) == "1", f"opt-in ({INSTALLED}=1): drives the installed Claude and Codex CLIs")
class InstalledClientTests(unittest.TestCase):
    """The installed clients, through a graceful restart in the middle of their tool loop (contract R6). The model is the
    fixture's in-process fake. No paid call and no credential is possible: the CLI gets an environment built from nothing,
    a throwaway home and the fixture's token, and runs under sandbox-exec with no network but localhost and no read of the
    real logins (~/.claude*, ~/.codex, the keychains)."""

    def client(self, binary, *args, env=None):
        path = shutil.which(binary)
        if path is None or not os.path.exists("/usr/bin/sandbox-exec"):
            self.skipTest(f"{binary} or sandbox-exec is not installed")
        real = os.path.expanduser("~")
        home = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        work = os.path.join(home, "work")
        os.mkdir(work)
        Path(work, "f0.md").write_text("file text\n")
        profile = Path(home, "client.sb")
        profile.write_text(f"""(version 1)
(allow default)
(deny network-outbound)
(allow network-outbound (remote ip "localhost:*"))
(deny file-read* (subpath "{real}/.claude") (literal "{real}/.claude.json") (subpath "{real}/.codex")
  (subpath "{real}/Library/Keychains"))
(deny mach-lookup (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd"))
""")
        self.home = home
        return subprocess.Popen(
            ["/usr/bin/sandbox-exec", "-f", str(profile), path, *args], cwd=work, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={"HOME": home, "TMPDIR": home, "PATH": os.path.dirname(path) + ":/usr/bin:/bin", "TERM": "dumb",
                 **{k: v.format(home=home) for k, v in (env or {}).items()}})

    def through_a_restart(self, start):
        prov = Process(self)
        p = start(prov)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        end = time.time() + 60
        while not any("use tool" in line for line in prov.lines("dispatched")):
            if p.poll() is not None or time.time() > end:
                p.kill()
                self.fail(f"the client never asked: {p.communicate()} {(prov.work / 'log').read_text()[-1500:]}")
            time.sleep(0.05)
        prov.term()                                                          # a turn is in flight: the drain waits for it
        (prov.work / "release").touch()
        self.assertEqual(prov.p.wait(30), 0)
        before = len(prov.lines("dispatched"))
        time.sleep(1)                                                        # the client meets the closed port and retries
        prov.start()
        out, err = p.communicate(timeout=120)
        log = (prov.work / "log").read_text()
        self.assertEqual(p.returncode, 0, (out, err, log[-2000:]))
        self.assertIn("echo:", out, (out, err, log[-2000:]))
        self.assertIn("recovered as", log)
        self.assertGreater(len(prov.lines("dispatched")), before)
        self.assertEqual(sum("use tool" in line for line in prov.lines("dispatched")[:before]), 1)   # asked once

    def test_claude_code_continues_across_a_drained_restart(self):
        self.through_a_restart(lambda prov: self.client(
            "claude", "-p", "block, then use tool", "--model", "cortados", "--tools", "Read", "--allowedTools", "Read",
            "--setting-sources", "", "--strict-mcp-config",
            env={"CLAUDE_CONFIG_DIR": "{home}/.claude", "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{prov.port}",
                 "ANTHROPIC_AUTH_TOKEN": TOKEN, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                 "ENABLE_TOOL_SEARCH": "false", "DISABLE_AUTOUPDATER": "1"}))

    def test_codex_continues_across_a_drained_restart(self):
        def start(prov):
            provider = (f'model_providers.cortados={{ name="CortadOS", base_url="http://127.0.0.1:{prov.port}/v1", '
                        'env_key="CORTADOS_PROVIDER_TOKEN", wire_api="responses", request_max_retries=8, '
                        'stream_max_retries=8 }')
            return self.client("codex", "exec", "-c", provider, "-c", 'model_provider="cortados"', "-m", "cortados",
                               "-c", "model_context_window=200000", "-c", "check_for_update_on_startup=false",
                               "-c", "analytics.enabled=false", "--disable", "apps", "--disable", "multi_agent",
                               "-c", 'web_search="disabled"', "-s", "read-only", "--ephemeral", "--skip-git-repo-check",
                               "block, then use tool",
                               env={"CODEX_HOME": "{home}", "CORTADOS_PROVIDER_TOKEN": TOKEN})
        self.through_a_restart(start)


if __name__ == "__main__":
    unittest.main()
