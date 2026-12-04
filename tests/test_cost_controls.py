"""Cost controls (#137, docs/COST-CONTROLS.md): the caps table, the spend view, the cap arithmetic and the daily report.
Pure units on throwaway databases; no provider, vendor CLI, network or live home."""
import contextlib
import datetime
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from cortados_router import core, cost_controls as cc, usage_ledger
from cortados_router.provider import server, spend

REPO = Path(__file__).resolve().parents[1]
PRICES = {"m-priced": 2.0}               # $-eq of N weighted tokens = N x 2 / 2 / 1e6 = N/1e6
T1, T2, T3 = "t20261202100000-aaaaaaaa", "t20261202110000-bbbbbbbb", "t20261201230000-cccccccc"
DAY0 = time.mktime((2026, 12, 2, 0, 0, 0, 0, 0, -1))


def routes_db(path, rows):
    """router.db with core's schema; rows: (ts, run, lane, model, input tokens or None = not recorded)."""
    c = sqlite3.connect(path)
    c.executescript(core.DDL)
    for col, kind in core.EXTRA_COLUMNS:
        c.execute(f"ALTER TABLE routes ADD COLUMN {col} {kind}")
    for n, (ts, run, lane, model, tok) in enumerate(rows):
        c.execute("INSERT INTO routes (turn_id, ts, lane, model, office_run, tok_input, tok_output, tok_cache_read, "
                  "tok_cache_write, tok_turns) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (f"r{n}", ts, lane, model, run, tok, *((0, 0, 0, 1) if tok is not None else (None,) * 4)))
    c.commit()
    c.close()


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def caps(self, **kw):
        p = os.path.join(self.tmp, "caps.json")
        body = {"version": 1, "enabled": True, "aliases": {}, "profiles": {}, **kw}
        Path(p).write_text(json.dumps(body))
        return p


class CapsTableTests(Tmp):
    def test_the_shipped_table_is_disabled_and_caps_nothing(self):
        raw = json.loads((REPO / "tables" / "spend-caps.json").read_text())
        self.assertIs(raw["enabled"], False)
        self.assertEqual(raw["profiles"], {})                     # no live value is invented
        self.assertIn("[ESCALATE]", raw["_doc"])
        for prof in ("built-to-last", "ship-fast", "business", "infra-strict"):
            self.assertIsNone(cc.cap_for(prof, REPO / "tables" / "spend-caps.json"))
        for p in raw["proposed"].values():
            self.assertTrue(p["reason"])

    def test_cap_unset(self):
        self.assertIsNone(cc.cap_for("other", self.caps(profiles={"x": {"per_item_usd": 1, "per_day_usd": 2,
                                                                        "reason": "r"}})))
        self.assertIsNone(cc.cap_for(None, self.caps()))
        off = self.caps(enabled=False, profiles={"x": {"per_item_usd": 1, "per_day_usd": 2, "reason": "r"}})
        self.assertIsNone(cc.cap_for("x", off))

    def test_a_cap_and_its_alias(self):
        p = self.caps(version=7, aliases={"old-x": "x"}, profiles={"x": {"per_item_usd": 1.5, "per_day_usd": None,
                                                                         "reason": "r"}})
        want = {"profile": "x", "per_item_usd": 1.5, "per_day_usd": None, "table_version": 7}
        self.assertEqual(cc.cap_for("x", p), want)
        self.assertEqual(cc.cap_for("old-x", p), want)
        self.assertEqual(cc.canonical("old-x", p), "x")

    def test_a_bad_table_is_an_error_never_uncapped(self):
        ok = {"per_item_usd": 1, "per_day_usd": 2, "reason": "r"}
        for kw in ({"enabled": "yes"}, {"profiles": []}, {"profiles": {"x": {**ok, "per_item_usd": 0}}},
                   {"profiles": {"x": {**ok, "per_day_usd": "20"}}}, {"profiles": {"x": {**ok, "reason": ""}}},
                   {"profiles": {"x": {**ok, "per_item_usd": True}}}, {"profiles": {"x": {**ok, "per_itm": 3}}},
                   {"aliases": {"a": "nowhere"}}, {"version": None}):
            with self.assertRaises(cc.CapError, msg=kw):
                cc.cap_for("x", self.caps(**kw))
        bad = os.path.join(self.tmp, "bad.json")
        Path(bad).write_text("{")
        for p in (bad, os.path.join(self.tmp, "missing.json")):
            with self.assertRaises(cc.CapError):
                cc.cap_for("x", p)


class JudgeTests(unittest.TestCase):
    CAP = {"profile": "x", "per_item_usd": 3.0, "per_day_usd": 20.0, "table_version": 1}

    def test_under_at_and_over(self):
        self.assertIsNone(cc.judge(self.CAP, 2.999, 19.999))
        self.assertEqual(cc.judge(self.CAP, 3.0, 0.0)["reason"], "spend_cap_item")
        self.assertEqual(cc.judge(self.CAP, 0.0, 20.0)["reason"], "spend_cap_day")
        v = cc.judge(self.CAP, 3.25, 21.0)
        self.assertEqual((v["reason"], v["spent_usd"], v["cap_usd"]), ("spend_cap_item", 3.25, 3.0))
        self.assertIn("$3.25", v["message"])
        self.assertIn("owner", v["message"])

    def test_an_unset_side_never_stops(self):
        self.assertIsNone(cc.judge({**self.CAP, "per_item_usd": None}, 99.0, 1.0))
        self.assertIsNone(cc.judge({**self.CAP, "per_day_usd": None}, 1.0, 99.0))


class SpendViewTests(Tmp):
    def view(self, rows, ids, since=0.0, local=()):
        db = os.path.join(self.tmp, "router.db")
        routes_db(db, rows)
        return spend.by_run(Path(db), ids, since, PRICES, lambda r: r in local)

    def test_sums_per_run_from_the_ledger_on_disk(self):
        """Read from the file each time: a provider restart mid-task loses nothing."""
        out = self.view([(10, T1, "claude", "m-priced", 1_000_000), (20, T1, "codex", "m-priced", 500_000),
                         (30, T2, "claude", "m-priced", 7)], [T1])
        self.assertEqual(sorted(out), [T1])
        self.assertAlmostEqual(out[T1]["usd"], 1.5)
        self.assertEqual((out[T1]["recorded"], out[T1]["unpriced"], out[T1]["local"]), (2, 0, 0))

    def test_unknown_is_never_zero(self):
        out = self.view([(10, T1, "claude", "no-price", 5)], [T1, T2])
        self.assertEqual(out[T1]["unpriced"], 1)
        self.assertEqual(out[T2]["usd"], None)                    # nothing recorded: unknown
        self.assertEqual(out[T2]["recorded"], 0)

    def test_local_costs_nothing(self):
        out = self.view([(10, T1, "local-pro", "no-price", 5)], [T1, T2], local=(T2,))
        self.assertEqual((out[T1]["usd"], out[T1]["unpriced"], out[T1]["local"]), (0.0, 0, 1))
        self.assertEqual(out[T2]["usd"], 0.0)                     # the provider's record says the run is on a local node

    def test_an_unreadable_ledger_raises(self):
        with self.assertRaises(Exception):
            spend.by_run(Path(self.tmp, "absent.db"), [T1], 0, PRICES, lambda r: False)
        sqlite3.connect(os.path.join(self.tmp, "empty.db")).close()
        with self.assertRaises(Exception):
            spend.by_run(Path(self.tmp, "empty.db"), [T1], 0, PRICES, lambda r: False)


class SpendEndpointTests(Tmp):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"CORTADOS_HOME": self.tmp})
        p.start()
        self.addCleanup(p.stop)
        self.reg = server.Registry(gateway_url="", token="tok-owner-0001")
        self.httpd = server.ProviderServer(("127.0.0.1", 0), self.reg)
        t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        t.start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def post(self, body, token="tok-owner-0001"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.httpd.server_address[1]}{spend.PATH}", method="POST",
                                     data=json.dumps(body).encode(), headers={"x-api-key": token})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read())

    def test_owner_token_only_and_bounded(self):
        self.assertEqual(self.post({"runs": [T1], "since": 0}, token="nope")[0], 401)
        for bad in ({}, {"runs": [], "since": 0}, {"runs": ["x y"], "since": 0}, {"runs": [T1], "since": "0"},
                    {"runs": [T1], "since": True}, {"runs": [T1] * (spend.RUNS_MAX + 1), "since": 0}):
            self.assertEqual(self.post(bad)[0], 400, bad)

    def test_answers_and_fails_visibly(self):
        self.assertEqual(self.post({"runs": [T1], "since": 0})[0], 503)        # no router.db: not a zero
        routes_db(os.path.join(self.tmp, "router.db"), [(10, T1, "claude", "m-priced", 1_000_000)])
        with mock.patch.object(spend, "load_prices", return_value=PRICES):
            code, out = self.post({"runs": [T1, T2], "since": 0})
        self.assertEqual(code, 200)
        self.assertEqual(out["runs"][T1]["usd"], 1.0)
        self.assertIsNone(out["runs"][T2]["usd"])
        self.reg.runs.record(T2, provider="local-pro", model="q", label="q", tools=True)
        with mock.patch.object(spend, "load_prices", return_value=PRICES):
            self.assertEqual(self.post({"runs": [T2], "since": 0})[1]["runs"][T2]["usd"], 0.0)
        with mock.patch.object(spend, "load_prices", return_value={}):         # unreadable price table
            self.assertEqual(self.post({"runs": [T1], "since": 0})[0], 503)


class TotalsTests(Tmp):
    """The item and day totals of one task, from the ledger's answers and the task records on this host."""

    def task(self, tid, profile="x", started=None, ended=None, spend_rec=None, cap=True, children=()):
        d = os.path.join(self.tmp, tid)
        os.makedirs(os.path.join(d, "children"))
        Path(d, "meta.json").write_text(json.dumps({
            "task_id": tid, "started_at": DAY0 + 3600 if started is None else started, "stack": {"profile": profile},
            **({"spend_cap": {"profile": profile}} if cap else {})}))
        if ended:
            Path(d, "result.json").write_text(json.dumps({"ended_at": ended}))
        if spend_rec:
            Path(d, cc.SPEND_FILE).write_text(json.dumps(spend_rec))
        for k in children:
            Path(d, "children", k).write_text("")
        return d

    def totals(self, got, tid=T1, now=None, **kw):
        asked = {}

        def fetch(ids, since):
            asked.update(ids=sorted(ids), since=since)
            return {i: got.get(i, {"usd": None, "recorded": 0, "unpriced": 0, "local": 0}) for i in ids}
        out = cc.totals(self.tmp, tid, "x", fetch, DAY0 + 40000 if now is None else now, canonical=lambda p: p, **kw)
        return out, asked

    @staticmethod
    def rec(usd, unpriced=0):
        return {"usd": usd, "recorded": 1, "unpriced": unpriced, "local": 0}

    def test_item_counts_the_task_and_its_workers_day_counts_the_profile(self):
        self.task(T1, children=[T2])
        self.task(T2, profile="y")
        other = "t20261202120000-dddddddd"
        self.task(other, cap=False)                               # same profile, started before caps were on
        out, _ = self.totals({T1: self.rec(1.0), T2: self.rec(0.5), other: self.rec(4.0)})
        self.assertEqual((out["item_usd"], out["day_usd"], out["own_usd"]), (1.5, 5.0, 1.0))

    def test_day_boundary(self):
        """Work before the local midnight is yesterday's: a task across midnight counts only what it added since."""
        self.task(T1)
        self.task(T3, started=DAY0 - 3600, spend_rec={"day": "2026-12-01", "own_usd": 6.0, "day_base_usd": 0.0,
                                                      "at": DAY0 - 20})
        done = "t20261201220000-eeeeeeee"
        self.task(done, started=DAY0 - 7200, ended=DAY0 - 100)
        out, asked = self.totals({T1: self.rec(1.0), T3: self.rec(8.0), done: self.rec(50.0)})
        self.assertEqual(out["day_usd"], 3.0)
        self.assertNotIn(done, asked["ids"])
        self.assertLessEqual(asked["since"], DAY0 - 3600)
        # its own runner already rolled the day over: the recorded base is used
        Path(self.tmp, T3, cc.SPEND_FILE).write_text(json.dumps({"day": "2026-12-02", "own_usd": 7.5,
                                                                 "day_base_usd": 7.0, "at": DAY0 + 10}))
        self.assertEqual(self.totals({T1: self.rec(1.0), T3: self.rec(8.0)})[0]["day_usd"], 2.0)
        # no usable record: all of it counts today (over-counting stops early and visibly, never late)
        for text in ("{", json.dumps({"day": "2026-12-01", "own_usd": "6"}), json.dumps({"day": "2026-12-02",
                                                                                            "day_base_usd": -5})):
            Path(self.tmp, T3, cc.SPEND_FILE).write_text(text)
            self.assertEqual(self.totals({T1: self.rec(1.0), T3: self.rec(8.0)})[0]["day_usd"], 9.0)

    def test_a_crashed_task_still_counts_after_a_restart(self):
        self.task(T1)
        self.task(T2, ended=DAY0 + 5000)
        self.assertEqual(self.totals({T1: self.rec(0.5), T2: self.rec(2.0)})[0]["day_usd"], 2.5)

    def test_concurrent_tasks_read_one_live_total(self):
        """No cached share: two tasks asking at the same moment both see both tasks' recorded spend."""
        self.task(T1)
        self.task(T2)
        got = {T1: self.rec(6.0), T2: self.rec(6.0)}
        self.assertEqual(self.totals(got, T1)[0]["day_usd"], 12.0)
        self.assertEqual(self.totals(got, T2)[0]["day_usd"], 12.0)
        cap = {"profile": "x", "per_item_usd": None, "per_day_usd": 10.0, "table_version": 1}
        for t in (T1, T2):
            out = self.totals(got, t)[0]
            self.assertEqual(cc.judge(cap, out["item_usd"], out["day_usd"])["reason"], "spend_cap_day")

    def test_unpriced_and_unreadable_records_make_it_unreadable(self):
        self.task(T1)
        with self.assertRaisesRegex(cc.SpendUnreadable, "no price"):
            self.totals({T1: self.rec(1.0, unpriced=1)})
        self.task(T2)
        Path(self.tmp, T2, "meta.json").write_text("{")
        with self.assertRaisesRegex(cc.SpendUnreadable, "record"):
            self.totals({T1: self.rec(1.0)}, now=time.time())

    def test_no_ledger_record_after_the_child_answered_is_unreadable(self):
        self.task(T1)
        self.assertEqual(self.totals({})[0]["item_usd"], 0.0)     # nothing answered yet: nothing spent
        with self.assertRaisesRegex(cc.SpendUnreadable, "no usage record"):
            self.totals({}, answered=True)

    def test_before_a_start_the_task_itself_is_not_known(self):
        self.task(T2)
        out, _ = self.totals({T2: self.rec(3.0)}, tid=None)
        self.assertEqual(out["day_usd"], 3.0)
        empty = os.path.join(self.tmp, "none")
        os.mkdir(empty)
        self.assertEqual(cc.totals(empty, None, "x", lambda i, s: self.fail("asked"), DAY0, canonical=str)["day_usd"], 0.0)

    def test_local_midnight(self):
        self.assertEqual(cc.local_midnight(DAY0 + 1), DAY0)
        self.assertEqual(cc.local_midnight(DAY0 - 1), time.mktime((2026, 12, 1, 0, 0, 0, 0, 0, -1)))


class SwitchedOffMonitorTests(Tmp):
    """The owner switches caps off while a capped task runs: no spend is read and nothing waits for a reading."""

    def monitor(self, fetch):
        d = os.path.join(self.tmp, "tasks", T1)
        os.makedirs(d)
        self.table = os.path.join(self.tmp, "switch.json")
        self.turn(True)
        self.written = []
        return cc.Monitor(d, {"profile": "x", "per_item_usd": 3.0, "per_day_usd": None, "table_version": 1}, fetch,
                          check_s=60, unreadable_max_s=900, safe_point_max_s=60, table=self.table,
                          write=lambda path, rec: self.written.append(rec))

    def turn(self, on):
        Path(self.table).write_text(json.dumps({"version": 1, "enabled": on, "aliases": {}, "profiles": {}}))

    def test_no_reading_and_no_verdict_once_off(self):
        asked = []

        def fetch(ids, since):
            asked.append(ids)
            return {i: {"usd": 9.0, "unpriced": 0} for i in ids}
        m = self.monitor(fetch)
        m.check()
        self.assertEqual((m.verdict["reason"], len(asked)), ("spend_cap_item", 1))
        self.turn(False)
        m.check()
        self.assertEqual((m.verdict, len(asked)), (None, 1))
        self.assertNotIn("stopping", self.written[-1])
        self.assertFalse(m.due())
        rec = m.finish(False, None)
        self.assertEqual(len(asked), 1)
        self.assertNotIn("over_cap", rec)
        self.assertEqual((rec["state"], rec["source"], rec["item_usd"]), ("off", "ledger (last reading)", 9.0))

    def test_the_end_of_the_task_does_not_wait_for_a_reading_in_flight(self):
        reading, answer = threading.Event(), threading.Event()

        def fetch(ids, since):
            reading.set()
            answer.wait(30)
            return {i: {"usd": 9.0, "unpriced": 0} for i in ids}
        m = self.monitor(fetch)
        m.start()
        self.assertTrue(reading.wait(10))
        self.turn(False)
        with mock.patch.object(m, "join") as join:
            rec = m.finish(False, None)
        join.assert_not_called()
        self.assertNotIn("over_cap", rec)
        answer.set()
        m.join(10)
        self.assertFalse(m.is_alive())
        self.assertIsNone(m.verdict)                                     # the late answer brings no verdict back

    def test_time_spent_off_is_not_unreadable_time(self):
        def fetch(ids, since):
            raise cc.SpendUnreadable("down")
        m = self.monitor(fetch)
        m.good_at -= 1000                                                # last read long ago, then switched off
        self.turn(False)
        m.check()
        self.turn(True)
        m.check()
        self.assertIsNone(m.verdict)
        self.assertEqual(m.rec["state"], "unreadable")


class SafePointTests(Tmp):
    def test_open_tool_calls(self):
        p = os.path.join(self.tmp, "stdout.log")
        tail = cc.StreamTail(p)
        self.assertEqual((tail.read(), tail.answered), (set(), False))
        use = {"type": "assistant", "message": {"model": "m", "content": [{"type": "tool_use", "id": "a"}]}}
        line = json.dumps(use) + "\n"
        with open(p, "w") as f:
            f.write(line[:20])
        self.assertEqual(tail.read(), set())                      # half a line: not an event yet
        with open(p, "a") as f:
            f.write(line[20:] + "not json\n[1]\n")
        self.assertEqual(tail.read(), {"a"})
        self.assertTrue(tail.answered)
        with open(p, "a") as f:
            f.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result",
                                                                          "tool_use_id": "a"}]}}) + "\n")
        self.assertEqual(tail.read(), set())


class ReportTests(Tmp):
    def setUp(self):
        super().setUp()
        spec = importlib.util.spec_from_file_location("cost_report", REPO / "scripts" / "cost_report.py")
        self.cr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.cr)

    def run_report(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(self.cr, "load_prices", return_value=PRICES):
            code = self.cr.main(["--home", self.tmp, "--date", "2026-12-02", *args])
        return code, out.getvalue()

    def fill(self):
        routes_db(os.path.join(self.tmp, "router.db"),
                  [(DAY0 + 10, T1, "claude", "m-priced", 1_000_000), (DAY0 + 20, T2, "codex", "no-price", 9),
                   (DAY0 + 30, None, "claude", "m-priced", 500_000), (DAY0 + 40, None, "claude", "m-priced", None),
                   (DAY0 - 1, T1, "claude", "m-priced", 77_000_000), (DAY0 + 86400, T1, "claude", "m-priced", 88_000_000)])
        usage_ledger.record("claude", "m-priced", {"input_tokens": 2_000_000}, ts=DAY0 + 10,
                            path=Path(self.tmp, "usage.db"))
        with open(os.path.join(self.tmp, "child-tasks.jsonl"), "w") as f:
            f.write(json.dumps({"event": "started", "task_id": T1, "stack": {"profile": "x"}, "ts": DAY0}) + "\nnoise\n")
            f.write(json.dumps({"event": "finished", "task_id": T1, "stack": {"profile": "x"}, "ts": DAY0 + 99,
                                "status": "failed", "stop_reason": "spend_cap_item"}) + "\n")

    def test_totals_by_profile_task_model_and_lane(self):
        self.fill()
        code, text = self.run_report("--json")
        self.assertEqual(code, 0)
        rep = json.loads(text)
        self.assertEqual(rep["by_profile"]["x"]["usd"], 1.0)
        self.assertEqual(rep["by_task"][T1]["usd"], 1.0)
        self.assertEqual((rep["by_task"][T1]["state"], rep["by_task"][T1]["stop_reason"]), ("failed", "spend_cap_item"))
        self.assertEqual(rep["by_profile"]["unknown"]["tasks"], 1)           # T2: no task event on this host
        self.assertIsNone(rep["by_task"][T2]["usd"])                         # no price: unknown, not 0
        self.assertEqual(rep["by_model"]["m-priced"]["usd"], 1.5)
        self.assertEqual(rep["by_model"]["m-priced"]["unrecorded"], 1)
        self.assertEqual(rep["by_lane"]["claude"]["usd"], 1.5)
        self.assertEqual(rep["ledger"]["by_lane_model"]["claude / m-priced"]["usd"], 2.0)
        _, text = self.run_report()
        self.assertIn("unknown", text)
        self.assertIn("lower bound", text)
        self.assertNotIn(" 88", text)

    def test_missing_ledgers_are_unknown(self):
        before = os.listdir(self.tmp)
        code, text = self.run_report("--json")
        rep = json.loads(text)
        self.assertEqual(code, 0)
        self.assertIsNone(rep["total"]["usd"])
        self.assertIsNone(rep["ledger"]["total"]["usd"])
        self.assertEqual(len(rep["missing"]), 3)
        self.assertIn("unknown", self.run_report()[1])
        self.assertEqual(os.listdir(self.tmp), before)                       # read-only

    def test_an_empty_day_and_a_corrupt_ledger_are_unknown(self):
        routes_db(os.path.join(self.tmp, "router.db"), [])
        Path(self.tmp, "usage.db").write_bytes(b"not a database at all, not even close" * 40)
        rep = json.loads(self.run_report("--json")[1])
        self.assertIsNone(rep["total"]["usd"])
        self.assertTrue(any("usage.db" in m for m in rep["missing"]))

    def test_local_day_across_a_dst_change(self):
        with mock.patch.dict(os.environ, {"TZ": "America/Toronto"}):
            time.tzset()
            try:
                a, b = self.cr.day_bounds(datetime.date(2026, 11, 1))        # clocks go back: 25 hours
            finally:
                os.environ.pop("TZ")
        time.tzset()
        self.assertEqual(b - a, 25 * 3600)

    def test_a_bad_date_is_refused(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.cr.main(["--date", "yesterday-ish"])


if __name__ == "__main__":
    unittest.main()
