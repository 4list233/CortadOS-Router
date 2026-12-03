"""Cost controls (#137) end to end on the real runner: a fake Stack, a fake claude and a fake provider on loopback.
No vendor CLI, no network, throwaway CORTADOS_HOME and tasks dir (ChildTaskBase)."""
import json
import os
import sys
import textwrap
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from cortados_router import child_tasks as ct, cost_controls as cc
from tests.test_child_tasks import ChildTaskBase
from tests.test_stack import ACCEPT, StackTaskBase

# Emits an answer and an OPEN tool call, then waits: `go` (a file) returns the tool result and leaves the child "in a
# model turn"; FAKE_CAP=finish ends normally after it, FAKE_CAP=outage prints the CLI's own API error as the result.
FAKE = textwrap.dedent('''\
    #!{py}
    import json, os, sys, time
    sys.stdin.read()
    def ev(e):
        print(json.dumps(e)); sys.stdout.flush()
    here = os.getcwd()
    ev({{"type": "system", "subtype": "init", "permissionMode": "auto"}})
    text = os.environ.get("FAKE_TEXT") or "finding one: the lock is never released"
    if os.environ.get("FAKE_TEXT_TOKEN"):
        text += " " + os.environ["ANTHROPIC_AUTH_TOKEN"]
    ev({{"type": "assistant", "message": {{"model": "m", "content": [{{"type": "text", "text": text}},
        {{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {{"command": "make"}}}}]}}}})
    with open("tool.started", "w") as f:
        f.write("x")
    while not os.path.exists(os.path.join(here, "go")):
        time.sleep(0.02)
    with open("tool.done", "w") as f:
        f.write("x")
    ev({{"type": "user", "message": {{"content": [{{"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}}]}}}})
    ev({{"type": "assistant", "parent_tool_use_id": "toolu_0", "message": {{"model": "m", "content": [
        {{"type": "text", "text": "a subagent's own words"}}]}}}})
    mode = os.environ.get("FAKE_CAP")
    if mode == "finish":
        ev({{"type": "result", "subtype": "success", "is_error": False, "result": "all done", "total_cost_usd": 9.75}})
        sys.exit(0)
    if mode == "outage":
        err = "API Error: 502 cortados: codex_turn_failed"
        ev({{"type": "assistant", "message": {{"model": "<synthetic>", "content": [{{"type": "text", "text": err}}]}}}})
        ev({{"type": "result", "subtype": "success", "is_error": True, "result": err}})
        sys.exit(0)
    if mode == "die":
        os._exit(9)
    time.sleep(120)
''')


class FakeProvider(BaseHTTPRequestHandler):
    usd, status, asked = {}, 200, []

    def _send(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._send(404, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        cls = type(self)
        cls.asked.append(body)
        if cls.status != 200:
            return self._send(cls.status, {"error": "x"})
        every = cls.usd.get("*")
        self._send(200, {"runs": {r: {"usd": cls.usd.get(r, every), "unpriced": 0, "local": 0,
                                      "recorded": 0 if cls.usd.get(r, every) is None else 1} for r in body["runs"]}})

    def log_message(self, *a):
        pass


class CapTaskBase(StackTaskBase):
    def setUp(self):
        super().setUp()
        fake = os.path.join(self.tmp, "fake-cap-claude")
        Path(fake).write_text(FAKE.format(py=sys.executable))
        os.chmod(fake, 0o755)
        os.environ["CORTADOS_CHILD_CLAUDE_BIN"] = fake
        self.provider = type("P", (FakeProvider,), {"usd": {"*": 0.5}, "status": 200, "asked": []})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.provider)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.cfg["url"] = f"http://127.0.0.1:{httpd.server_address[1]}"
        for p in (mock.patch.object(ct, "_urlopen", urllib.request.urlopen),
                  mock.patch.object(cc, "CHECK_S", 0.1), mock.patch.object(cc, "UNREADABLE_MAX_S", 60),
                  mock.patch.object(cc, "SAFE_POINT_MAX_S", 60)):
            p.start()
            self.addCleanup(p.stop)
        self.configure()

    def cap(self, item=3.0, day=20.0, enabled=True, **kw):
        path = os.path.join(self.tmp, "spend-caps.json")
        Path(path).write_text(json.dumps({"version": 4, "enabled": enabled, "aliases": {}, "profiles": {
            "infra-strict": {"per_item_usd": item, "per_day_usd": day, "reason": "test"}}, **kw}))
        p = mock.patch.object(cc, "caps_path", lambda: path)
        p.start()
        self.addCleanup(p.stop)

    def begin(self, **kw):
        _, out = self.call("start_task", task="spend", cwd=kw.pop("cwd", self.work), **ACCEPT, **kw)
        self.assertIsNotNone(out)
        return out["task_id"]

    def until(self, fn, s=30):
        end = time.time() + s
        while time.time() < end:
            v = fn()
            if v:
                return v
            time.sleep(0.05)
        self.fail("timed out")

    def go(self, cwd=None):
        Path(cwd or self.work, "go").write_text("")

    def done(self, tid):
        return self.until(lambda: (lambda st: st if st["state"] != "running" else None)(
            ct.status(tid, provider_url=self.cfg["url"], token=self.cfg["token"])), 40)

    def running(self, tid):
        return ct.status(tid, provider_url=self.cfg["url"], token=self.cfg["token"])

    def asks(self):
        n = len(self.provider.asked)
        self.until(lambda: len(self.provider.asked) >= n + 3)


class CapRunTests(CapTaskBase):
    def test_over_the_item_cap_stops_at_a_safe_point_and_keeps_everything(self):
        self.cap()
        tid = self.begin()
        self.until(lambda: os.path.exists(os.path.join(self.work, "tool.started")))
        self.provider.usd["*"] = 3.5
        self.asks()
        self.until(lambda: self.running(tid).get("spend", {}).get("stopping"))
        self.assertEqual(self.running(tid)["state"], "running")          # a tool call is open: not killed inside it
        self.assertEqual(self.running(tid)["spend"]["item_usd"], 3.5)
        self.go()
        st = self.done(tid)
        self.assertTrue(os.path.exists(os.path.join(self.work, "tool.done")))
        self.assertEqual((st["state"], st["stop_reason"]), ("failed", "spend_cap_item"))
        self.assertIn("$3.50", st["error"])
        self.assertIn("$3.00", st["error"])
        self.assertIn("infra-strict", st["error"])
        self.assertTrue(st["spend"]["safe_point"])
        self.assertEqual(st["spend"]["source"], "ledger")
        self.assertIn("finding one", st["partial_result"]["text"])
        self.assertNotIn("cancelled", (st["state"],))
        ev = [e for e in self.events() if e["event"] == "finished" and e["task_id"] == tid][0]
        self.assertEqual((ev["status"], ev["stop_reason"]), ("failed", "spend_cap_item"))
        self.assertEqual(ct._watch_row(tid, st, 1.0)["stop_reason"], "spend_cap_item")
        self.assertEqual([r for r in ct.list_recent() if r["task_id"] == tid][0]["stop_reason"], "spend_cap_item")

    def test_no_safe_point_in_time_is_stopped_and_says_so(self):
        self.cap()
        with mock.patch.object(cc, "SAFE_POINT_MAX_S", 1):
            tid = self.begin()
        self.until(lambda: os.path.exists(os.path.join(self.work, "tool.started")))
        self.provider.usd["*"] = 3.0                                     # exactly at the cap
        st = self.done(tid)
        self.assertEqual(st["stop_reason"], "spend_cap_item")
        self.assertIs(st["spend"]["safe_point"], False)
        self.assertIn("in the middle of a tool call", st["error"])

    def test_the_workspace_is_held(self):
        self.cap()
        _, out = self.call("start_task", task="spend", **ACCEPT)
        tid = out["task_id"]
        ws = self.until(lambda: (ct._read_json(os.path.join(ct.task_path(tid), "workspace.json")) or {}).get("path"))
        self.until(lambda: os.path.exists(os.path.join(ws, "tool.started")))
        os.makedirs(os.path.join(ws, "r", ".git"))                        # a plain folder with a nested repo is held
        self.provider.usd["*"] = 5.0
        self.go(ws)
        st = self.done(tid)
        self.assertEqual((st["stop_reason"], st["workspace"]["state"]), ("spend_cap_item", "held"))

    def test_under_the_cap_is_untouched(self):
        self.cap()
        os.environ["FAKE_CAP"] = "finish"
        tid = self.begin()
        self.asks()
        self.go()
        st = self.done(tid)
        self.assertEqual((st["state"], st["result"]), ("succeeded", "all done"))
        self.assertNotIn("stop_reason", st)
        self.assertNotIn("partial_result", st)
        self.assertEqual((st["spend"]["item_usd"], st["spend"]["cap"]["per_item_usd"]), (0.5, 3.0))

    def test_a_child_that_finished_before_the_stop_succeeded(self):
        self.cap()
        os.environ["FAKE_CAP"] = "finish"
        tid = self.begin()
        self.provider.usd["*"] = 9.0
        self.until(lambda: self.running(tid).get("spend", {}).get("stopping"))
        self.go()
        st = self.done(tid)
        self.assertIn((st["state"], st.get("stop_reason")), (("succeeded", None), ("failed", "spend_cap_item")))
        if st["state"] == "succeeded":
            self.assertTrue(st["spend"]["over_cap"])

    def test_cap_unset_never_asks_for_spend(self):
        for kw in ({"enabled": False}, {"item": None, "day": None}):
            self.cap(**kw)
            os.environ["FAKE_CAP"] = "finish"
            self.go()
            tid = self.begin()
            st = self.done(tid)
            self.assertEqual(st["state"], "succeeded")
            self.assertNotIn("spend", st)
        self.assertEqual(self.provider.asked, [])

    def test_unreadable_mid_run_waits_then_stops_visibly(self):
        self.cap()
        with mock.patch.object(cc, "UNREADABLE_MAX_S", 2):
            tid = self.begin()
        self.asks()
        self.provider.status = 503
        self.until(lambda: self.running(tid).get("spend", {}).get("state") == "unreadable")
        self.go()
        st = self.done(tid)
        self.assertEqual((st["state"], st["stop_reason"]), ("failed", "spend_unreadable"))
        self.assertIn("HTTP 503", st["error"])
        self.assertEqual(st["spend"]["item_usd"], 0.5)                    # the last reading, marked as such
        self.assertEqual(st["spend"]["source"], "ledger (last reading)")

    def test_a_short_unreadable_spell_is_survived(self):
        self.cap()
        os.environ["FAKE_CAP"] = "finish"
        tid = self.begin()
        self.asks()
        self.provider.status = 503
        self.until(lambda: self.running(tid).get("spend", {}).get("state") == "unreadable")
        self.provider.status = 200
        self.until(lambda: self.running(tid).get("spend", {}).get("state") == "ok")
        self.go()
        self.assertEqual(self.done(tid)["state"], "succeeded")

    def test_never_read_spend_reports_the_cli_estimate_as_an_estimate(self):
        self.cap()
        os.environ["FAKE_CAP"] = "finish"
        tid = self.begin()
        self.provider.usd = {"*": None}                                  # reachable, but nothing recorded
        self.until(lambda: self.running(tid).get("spend", {}).get("state") == "unreadable")
        rec = os.path.join(ct.task_path(tid), cc.SPEND_FILE)
        self.assertTrue(os.path.exists(rec))
        self.go()
        st = self.done(tid)
        self.assertEqual(st["state"], "succeeded")
        self.assertEqual(st["spend"]["cli_estimate_usd"], 9.75)

    def test_day_cap_stops_every_concurrent_task_and_refuses_the_next(self):
        self.cap(item=None, day=10.0)
        dirs = []
        for n in ("a", "b"):
            d = os.path.join(self.tmp, n)
            os.mkdir(d)
            dirs.append(d)
        tids = [self.begin(cwd=d) for d in dirs]
        for d in dirs:
            self.until(lambda: os.path.exists(os.path.join(d, "tool.started")))
        self.provider.usd.update({tids[0]: 6.0, tids[1]: 6.0})
        for d in dirs:
            self.go(d)
        for t in tids:
            st = self.done(t)
            self.assertEqual((st["state"], st["stop_reason"], st["spend"]["day_usd"]), ("failed", "spend_cap_day", 12.0))
        r, _ = self.call("start_task", task="next", cwd=self.work, **ACCEPT)
        self.assertTrue(r.get("isError"))
        self.assertIn("$12.00", r["content"][0]["text"])
        self.assertEqual([e["reason"] for e in self.events() if e["event"] == "refused"], ["spend_cap_day"])

    def test_restart_mid_task_counts_what_the_dead_runner_spent(self):
        self.cap(item=None, day=10.0)
        tid = self.begin()
        self.asks()
        self.provider.usd[tid] = 4.0
        self.until(lambda: self.running(tid).get("spend", {}).get("day_usd") == 4.0)
        runner = ct._REAP[tid]
        runner.kill()                                                    # our own runner, started by this test
        runner.wait()
        st = self.done(tid)
        self.assertEqual(st["state"], "failed")
        self.assertIn("killed or crashed", st["error"])
        self.assertEqual((st["spend"]["item_usd"], st["spend"]["source"]), (4.0, "ledger (last reading)"))
        self.assertIn("finding one", st["partial_result"]["text"])
        self.provider.usd[tid] = 10.0
        r, _ = self.call("start_task", task="next", cwd=self.work, **ACCEPT)
        self.assertIn("$10.00", r["content"][0]["text"])

    def test_the_cap_a_task_started_under_holds(self):
        """The child cannot lift its cap by editing its records: the runner holds it in memory."""
        self.cap()
        tid = self.begin()
        self.asks()
        for name in ("meta.json", "cmd.json"):
            p = os.path.join(ct.task_path(tid), name)
            rec = json.loads(Path(p).read_text())
            rec.pop("spend_cap", None)
            Path(p).write_text(json.dumps(rec))
        self.provider.usd["*"] = 4.0
        self.go()
        self.assertEqual(self.done(tid)["stop_reason"], "spend_cap_item")


class StartGateTests(CapTaskBase):
    def refuse(self, **kw):
        r, _ = self.call("start_task", task="x", cwd=self.work, **{**ACCEPT, **kw})
        self.assertTrue(r.get("isError"), r)
        root = os.environ["CORTADOS_TASKS_DIR"]
        self.assertEqual([x for x in os.listdir(root) if x.startswith("t2")] if os.path.isdir(root) else [], [])
        return r["content"][0]["text"]

    def _seed(self):
        """Another capped task on record, so the day total has to be asked for."""
        d = os.path.join(os.environ["CORTADOS_TASKS_DIR"], ct._new_id())
        os.makedirs(d, mode=0o700)
        os.chmod(os.environ["CORTADOS_TASKS_DIR"], 0o700)
        Path(d, "meta.json").write_text(json.dumps({"started_at": time.time(), "stack": {"profile": "infra-strict"}}))
        Path(d, "result.json").write_text(json.dumps({"ended_at": time.time(), "cancelled": True}))
        return d

    def test_unreadable_spend_refuses_a_start(self):
        self.cap()
        self._seed()
        self.provider.status = 500
        r, _ = self.call("start_task", task="x", cwd=self.work, **ACCEPT)
        self.assertTrue(r.get("isError"))
        self.assertIn("could not be read", r["content"][0]["text"])
        self.assertIn("HTTP 500", r["content"][0]["text"])
        self.assertEqual([e["reason"] for e in self.events() if e["event"] == "refused"], ["spend_unreadable"])

    def test_a_first_start_still_proves_the_ledger_answers(self):
        self.cap()
        self.provider.status = 404                                       # an older provider without the endpoint
        self.assertIn("HTTP 404", self.refuse())

    def test_a_broken_caps_table_refuses(self):
        self.cap(aliases=[])
        self.assertIn("spend-caps", self.refuse())

    def test_a_login_mode_task_cannot_be_metered(self):
        self.cap()
        self.assertIn("chrome", self.refuse(chrome=True))

    def test_no_profile_is_never_capped(self):
        self.cap(aliases=[])                                             # even a broken table is not read
        os.environ["FAKE_CAP"] = "finish"
        self.go()
        tid = self.start()
        self.assertEqual(self.done(tid)["state"], "succeeded")


class DisabledTests(CapTaskBase):
    """Owner decision pending (Stack D-17): with caps off no task may be refused, slowed or stopped."""

    def runs_untouched(self, **kw):
        os.environ["FAKE_CAP"] = "finish"
        self.go()
        st = self.done(self.begin(**kw))
        self.assertEqual((st["state"], st["result"]), ("succeeded", "all done"))
        self.assertNotIn("spend", st)
        self.assertNotIn("stop_reason", st)
        self.assertEqual(self.provider.asked, [])                        # no ledger reading: nothing to wait for
        self.assertEqual([e for e in self.events() if e["event"] == "refused"], [])

    def test_the_shipped_table_lets_any_spend_through(self):
        self.provider.usd["*"] = 1e6
        self.runs_untouched()

    def test_an_unreadable_ledger_does_not_matter(self):
        self.provider.status = 500
        self.runs_untouched()

    def test_a_disabled_table_with_other_faults_refuses_nothing(self):
        self.cap(enabled=False, aliases=[])
        self.runs_untouched()

    def test_a_table_that_cannot_be_read_is_not_enabled(self):
        for text in (None, "{"):
            path = os.path.join(self.tmp, "broken-caps.json")
            if text is not None:
                Path(path).write_text(text)
            with mock.patch.object(cc, "caps_path", lambda: path):
                self.runs_untouched()

    def test_switching_caps_off_releases_a_running_task(self):
        self.cap()
        os.environ["FAKE_CAP"] = "finish"
        tid = self.begin()
        self.provider.usd["*"] = 9.0
        self.until(lambda: self.running(tid).get("spend", {}).get("stopping"))
        self.cap(enabled=False)                                          # same file: the owner turns the switch
        self.until(lambda: "stopping" not in self.running(tid)["spend"])
        self.go()
        st = self.done(tid)
        self.assertEqual(st["state"], "succeeded")
        self.assertNotIn("over_cap", st["spend"])


class PartialResultTests(CapTaskBase):
    """Outage salvage: no Stack profile and no cap needed."""

    def finish(self, mode, **env):
        os.environ.update(FAKE_CAP=mode, **env)
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in env])
        self.go()
        tid = self.start()
        return tid, self.done(tid)

    def test_an_outage_leaves_the_answers_so_far(self):
        tid, st = self.finish("outage")
        self.assertEqual(st["state"], "failed")
        self.assertIn("502", st["error"])
        p = st["partial_result"]
        self.assertEqual((p["text"], p["messages"], p["complete"]), ("finding one: the lock is never released", 1, False))
        self.assertNotIn("502", p["text"])                               # the CLI's own error is not the child's work
        self.assertNotIn("subagent's own", p["text"])

    def test_a_killed_child_leaves_it_too(self):
        _, st = self.finish("die")
        self.assertEqual(st["state"], "failed")
        self.assertIn("finding one", st["partial_result"]["text"])

    def test_bounded_and_redacted(self):
        key = "sk-ant-api03-" + "a1B2c3D4" * 8
        tid, st = self.finish("outage", FAKE_TEXT="HEAD " + key + " " + "z" * 60_000 + " TAIL", FAKE_TEXT_TOKEN="1")
        raw = json.dumps(st["partial_result"]) + Path(ct.task_path(tid), "result.json").read_text()
        self.assertNotIn(self.cfg["token"], raw)
        self.assertNotIn(key, raw)
        self.assertLessEqual(len(st["partial_result"]["text"]), ct.PARTIAL_CHARS + 200)
        self.assertTrue(st["partial_result"]["truncated"])

    def test_text_that_looks_like_json_survives(self):
        _, st = self.finish("outage", FAKE_TEXT="[P1] {broken")
        self.assertEqual(st["partial_result"]["text"], "[P1] {broken")

    def test_the_newest_messages_are_kept(self):
        path = os.path.join(self.tmp, "s.log")
        with open(path, "w") as f:
            for n in range(50):
                f.write(json.dumps({"type": "assistant", "message": {"model": "m", "content": [
                    {"type": "text", "text": f"message {n} " + "y" * 1000}]}}) + "\n")
        p = ct.collect_partial(path, ct.Redactor([]))
        self.assertIn("message 49", p["text"])
        self.assertNotIn("message 0 ", p["text"])
        self.assertLess(p["text"].index("message 48"), p["text"].index("message 49"))
        self.assertEqual(p["messages"] + p["omitted"], 50)

    def test_a_success_has_none(self):
        _, st = self.finish("finish")
        self.assertNotIn("partial_result", st)


del StackTaskBase, ChildTaskBase


if __name__ == "__main__":
    import unittest
    unittest.main()
