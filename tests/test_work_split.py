"""Work split: tokens per routed conversation (core.log_tokens + the routes migration in core._db), their read side
(provider/work_split.routed_tokens, tasks.collect), the heartbeat `orchestrator` block (validate_block, the sender's
orchestrator_block and its 400 fallback) and the live `work_split` section. Throwaway state only: core.STATE points at
a fresh temp dir, the sender's scan is a fake and its cache a temp file; no transcript, vendor CLI or network is read."""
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
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from cortados_router import core, live_heartbeat as hbs, orchestrator_usage as ou, router_db
from cortados_router.provider import live, tasks, work_split

NOW = 1_800_000_000.0
TAG = "3f9a1c2e9b7d4a10"
SECRET = "SECRET-PROMPT-TEXT-5519"


def old_db(state: Path) -> None:
    """A router.db as the writer left it before the work split: core.DDL plus the three columns _db() already added."""
    c = sqlite3.connect(state / "router.db")
    c.executescript(core.DDL)
    for col in ("scarcity", "context", "task_context"):
        c.execute(f"ALTER TABLE routes ADD COLUMN {col} TEXT")
    c.execute("INSERT INTO routes (turn_id, ts, session_id, request, lane, model, band, engine) "
              "VALUES ('old-1', ?, 's', ?, 'codex', 'gpt-6.1', 'R1', 's1')", (NOW - 60, SECRET))
    c.commit()
    c.close()


def cols(state: Path) -> list[str]:
    c = sqlite3.connect(state / "router.db")
    try:
        return [r[1] for r in c.execute("PRAGMA table_info(routes)")]
    finally:
        c.close()


class StateBase(unittest.TestCase):
    def setUp(self):
        self._keep = (core.STATE, core.ROUTE_LOG_RETRY_S)
        core.STATE = Path(tempfile.mkdtemp(prefix="cortados-work-split-"))     # never the live router.db
        core.ROUTE_LOG_RETRY_S = 0.001
        router_db._reset()

    def tearDown(self):
        shutil.rmtree(core.STATE, True)
        core.STATE, core.ROUTE_LOG_RETRY_S = self._keep
        router_db._reset()

    def insert(self, turn_id, ts=NOW - 60, lane="claude#b", model="claude-sonnet-5"):
        c = core._db()
        c.execute("INSERT INTO routes (turn_id, ts, session_id, request, lane, model, band, engine) "
                  "VALUES (?, ?, 's', ?, ?, ?, 'R1', 's1')", (turn_id, ts, SECRET, lane, model))
        c.commit()
        c.close()


class MigrationTest(StateBase):
    def test_additive_and_idempotent(self):
        old_db(core.STATE)
        before = cols(core.STATE)
        self.assertNotIn("tok_input", before)
        core._db().close()
        after = cols(core.STATE)
        self.assertEqual(after[:len(before)], before)                    # nothing renamed, dropped or reordered
        self.assertEqual(after[len(before):], [c for c, _ in core.EXTRA_COLUMNS])   # tokens, then #124's record
        core._db().close()                                               # a second open changes nothing
        self.assertEqual(cols(core.STATE), after)
        c = sqlite3.connect(core.STATE / "router.db")
        row = c.execute("SELECT request, tok_input, tok_turns, office_session FROM routes WHERE turn_id='old-1'").fetchone()
        c.close()
        self.assertEqual(row, (SECRET, None, None, None))                # old rows: NULL = not recorded

    def test_a_fresh_db_gets_the_columns(self):
        core._db().close()
        self.assertTrue(set(c for c, _ in core.TOKEN_COLUMNS) <= set(cols(core.STATE)))

    def test_two_openers_racing_on_an_old_db(self):
        # both read the old column list, both ALTER: the loser's "duplicate column" is the outcome it wanted
        old_db(core.STATE)
        real_connect, gate = sqlite3.connect, threading.Barrier(2)

        class Conn:
            def __init__(self, c):
                self.c = c

            def execute(self, sql, *a):
                r = self.c.execute(sql, *a)
                if sql.startswith("PRAGMA table_info"):
                    rows = r.fetchall()
                    gate.wait(5)
                    return iter(rows)
                return r

            def __getattr__(self, k):
                return getattr(self.c, k)
        errors = []

        def open_once():
            try:
                core._db().close()
            except Exception as exc:                 # noqa: BLE001 - reported below
                errors.append(exc)
        sqlite3.connect = lambda *a, **k: Conn(real_connect(*a, **k))
        try:
            ts = [threading.Thread(target=open_once) for _ in range(2)]
            [t.start() for t in ts]
            [t.join(10) for t in ts]
        finally:
            sqlite3.connect = real_connect
        self.assertEqual(errors, [])
        self.assertIn("tok_cache_write", cols(core.STATE))

    def test_a_reader_never_migrates(self):
        old_db(core.STATE)
        v = tasks.collect(core.STATE, now=NOW)                           # mode=rw + query_only: reads, never ALTERs
        self.assertNotIn("tok_input", cols(core.STATE))
        self.assertEqual(v["errors"], [])
        self.assertEqual(v["token_totals"]["status"], "not recorded")
        self.assertEqual(v["tokens_status"], "not recorded")
        self.assertEqual((v["tasks"][0]["tokens"], v["tasks"][0]["tokens_status"]), (None, "not recorded"))


class LogTokensTest(StateBase):
    def test_sums_turns_and_keeps_the_first_session_tag(self):
        self.insert("r1")
        self.assertTrue(core.log_tokens("r1", {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 1000,
                                               "cache_creation_input_tokens": 200}, TAG))
        self.assertTrue(core.log_tokens("r1", {"input_tokens": 3, "output_tokens": 2}, "ffffffffffffffff"))
        self.assertTrue(core.log_tokens("r1", {"input_tokens": -5, "output_tokens": float("nan"), "x": 1,
                                               "cache_read_input_tokens": "9"}, None))   # junk counts as 0, still a turn
        c = sqlite3.connect(core.STATE / "router.db")
        row = c.execute("SELECT tok_input, tok_output, tok_cache_read, tok_cache_write, tok_turns, office_session "
                        "FROM routes WHERE turn_id='r1'").fetchone()
        c.close()
        self.assertEqual(row, (13, 7, 1000, 200, 3, TAG))

    def test_the_attribution_keys_keep_the_first_seen(self):
        self.insert("r1")
        self.assertTrue(core.log_tokens("r1", {"input_tokens": 1}, "c0ffeec0ffee0001", office_origin=TAG,
                                        office_run="t20261116160946-4437347b"))
        self.assertTrue(core.log_tokens("r1", {"input_tokens": 1}, None, office_origin="ffffffffffffffff",
                                        office_run="t20990101000000-00000000", office_via="route_task"))
        c = sqlite3.connect(core.STATE / "router.db")
        try:
            row = c.execute("SELECT office_session, office_origin, office_run, office_via, tok_turns FROM routes").fetchone()
        finally:
            c.close()
        self.assertEqual(row, ("c0ffeec0ffee0001", TAG, "t20261116160946-4437347b", "route_task", 2))

    def test_no_matching_row_is_a_lost_write_not_a_success(self):
        self.insert("r1")
        before = router_db.stats()
        self.assertFalse(core.log_tokens("missing", {"input_tokens": 10}, TAG))
        after = router_db.stats()
        self.assertEqual((after["count"] - before["count"], after["lost"] - before["lost"]), (1, 1))
        self.assertEqual(after["last_op"], "log_tokens")
        c = sqlite3.connect(core.STATE / "router.db")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM routes WHERE tok_turns IS NOT NULL").fetchone()[0], 0)
        c.close()

    def test_a_failed_write_is_counted_never_raised(self):
        self.insert("r1")
        real = core._db

        class Failing:
            def __init__(self):
                self.c = real()

            def execute(self, sql, *a):
                if sql.lstrip().upper().startswith("UPDATE"):
                    raise sqlite3.OperationalError("database is locked")
                return self.c.execute(sql, *a)

            def commit(self):
                self.c.commit()

            def close(self):
                self.c.close()
        core._db = Failing
        try:
            self.assertFalse(core.log_tokens("r1", {"input_tokens": 1}, TAG))
        finally:
            core._db = real
        st = router_db.stats()
        # a locked db gets core.ROUTE_LOG_BUSY_ATTEMPTS attempts (#187), then the write is given up and counted once
        self.assertEqual((st["count"], st["lost"], st["last_op"]), (core.ROUTE_LOG_BUSY_ATTEMPTS, 1, "log_tokens"))


class RoutedTokensTest(StateBase):
    def setUp(self):
        super().setUp()
        self.insert("r1", ts=NOW - 600)
        self.insert("r2", ts=NOW - 3 * 86400, lane="codex", model="gpt-6.1")
        self.insert("r3", ts=NOW - 900, lane="codex", model="gpt-6.1")
        self.insert("r4", ts=NOW - 60)                                    # routed, no turn completed yet
        self.insert("r5", ts=NOW - 30 * 86400)                            # outside both windows
        core.log_tokens("r1", {"input_tokens": 1200, "output_tokens": 800, "cache_read_input_tokens": 50000,
                               "cache_creation_input_tokens": 2000}, TAG)
        core.log_tokens("r2", {"input_tokens": 9000, "output_tokens": 1000}, TAG)
        core.log_tokens("r3", {"input_tokens": 300, "output_tokens": 200}, None)
        core.log_tokens("r5", {"input_tokens": 7, "output_tokens": 7}, TAG)

    def test_windows_sessions_and_models(self):
        v = tasks.collect(core.STATE, now=NOW)
        self.assertEqual(v["tokens_status"], "recorded per routed conversation")
        raw = json.dumps(v)
        self.assertNotIn(SECRET, raw)
        by_id = {t["task_id"]: t for t in v["tasks"]}
        self.assertEqual(by_id["r1"]["tokens"], {"input": 1200, "output": 800, "cache_read": 50000, "cache_write": 2000})
        self.assertEqual(by_id["r1"]["tokens_status"], "recorded")
        self.assertEqual((by_id["r4"]["tokens"], by_id["r4"]["tokens_status"]), (None, "not recorded"))
        tt = v["token_totals"]
        self.assertEqual(tt["status"], "recorded")
        d, w = tt["by_window"]["24h"], tt["by_window"]["7d"]
        self.assertEqual(d["totals"], {"input": 1500, "output": 1000, "cache_read": 50000, "cache_write": 2000,
                                       "fresh": 4500, "all": 54500})
        self.assertEqual((d["conversations"], d["recorded"], d["unrecorded"], d["unattributed_fresh"]), (3, 2, 1, 500))
        totals = {"input": 1200, "output": 800, "cache_read": 50000, "cache_write": 2000, "fresh": 4000, "all": 54000}
        self.assertEqual(set(d["by_session"]), {TAG})                     # r4: no turn, no tag
        got = d["by_session"][TAG]
        self.assertEqual({k: got[k] for k in totals}, totals)
        self.assertEqual(got["conversations"], 1)
        # a tagged conversation with no run id and no via is a routed subagent (#127)
        self.assertEqual(got["by_route"], [{"route": "claude#b/claude-sonnet-5", **totals, "conversations": 1}])
        self.assertEqual(got["by_via"], {"subagent": {**totals, "conversations": 1}})
        self.assertEqual([m["route"] for m in d["by_model"]], ["claude#b/claude-sonnet-5", "codex/gpt-6.1"])
        self.assertEqual(w["by_session"][TAG]["fresh"], 14000)
        self.assertEqual(w["by_model"][0]["route"], "codex/gpt-6.1")      # most fresh tokens first
        self.assertEqual(w["conversations"], 4)

    def test_live_routed_totals_carry_the_tokens(self):
        v = tasks.collect(core.STATE, now=NOW)
        sec = live.routed_section(v, NOW)
        self.assertEqual(sec["totals"]["tokens"]["by_window"]["24h"]["totals"]["fresh"], 4500)
        self.assertEqual(sec["totals"]["decisions"], 5)


def block(**over):
    b = {"version": ou.VERSION, "sampled_at": NOW - 30, "salt": True, "windows": {"24h": 86400, "7d": 604800},
         "totals": {"24h": {"input": 4000, "output": 6000, "cache_read": 900000, "cache_write": 30000, "sessions": 1},
                    "7d": {"input": 4000, "output": 6000, "cache_read": 900000, "cache_write": 30000, "sessions": 1}},
         "sessions": [{"session": TAG, "project": "CortadOS-Router", "model": "claude-opus-5", "last_at": NOW - 60,
                       "24h": {"input": 4000, "output": 6000, "cache_read": 900000, "cache_write": 30000},
                       "7d": {"input": 4000, "output": 6000, "cache_read": 900000, "cache_write": 30000}}],
         "sessions_hidden": 0, "excluded": {"child_task_files": 1, "sidechain_entries": 0, "routed_model_entries": 0,
                                            "unreadable_files": 0, "bad_lines": 0}}
    b.update(over)
    return b


class ValidateBlockTest(unittest.TestCase):
    def check(self, b):
        return work_split.validate_block(b, NOW, live.TIME_SKEW_S)

    def test_a_good_block_passes_without_its_version(self):
        out, bad = self.check(block())
        self.assertIsNone(bad)
        self.assertEqual(out["sessions"][0]["session"], TAG)
        self.assertNotIn("version", out)

    def test_subagent_subtotal_and_bridge_counter_pass_an_older_block_has_none(self):
        sub = {"24h": {"input": 100, "output": 200, "cache_read": 0, "cache_write": 50},
               "7d": {"input": 100, "output": 200, "cache_read": 0, "cache_write": 50}}
        ex = dict(block()["excluded"], provider_bridge_files=2)
        del ex["sidechain_entries"]
        out, bad = self.check(block(subagent=sub, excluded=ex))
        self.assertIsNone(bad)
        self.assertEqual((out["subagent"], out["excluded"]["provider_bridge_files"]), (sub, 2))
        self.assertIsNone(self.check(block())[0]["subagent"])

    def test_bad_blocks_name_the_field_only(self):
        s0 = block()["sessions"][0]
        cases = {
            "": block(prompt=SECRET),
            ".sampled_at": block(sampled_at=NOW + 3600),
            ".windows": block(windows={"24h": 86400}),
            ".totals.24h": block(totals={"24h": {"input": -1, "output": 0, "cache_read": 0, "cache_write": 0},
                                         "7d": block()["totals"]["7d"]}),
            ".sessions[0]": block(sessions=[dict(s0, text=SECRET)]),
            ".sessions[0].session": block(sessions=[dict(s0, session="raw-session-id-1234")]),
            ".sessions[0].project": block(sessions=[dict(s0, project="/Users/o/" + SECRET + "<x>")]),
            ".sessions[0].7d": block(sessions=[dict(s0, **{"7d": {"input": 1.5, "output": 0, "cache_read": 0,
                                                                   "cache_write": 0}})]),
            ".sessions": block(sessions=[s0] * (ou.SESSIONS_MAX + 1)),
            ".excluded": block(excluded={"other": 1}),
            ".salt": block(salt="yes"),
        }
        for want, b in cases.items():
            out, bad = self.check(b)
            self.assertIsNone(out, want)
            self.assertEqual(bad, want)
            self.assertNotIn(SECRET, bad)
        z = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        for want, sub in ((".subagent", {"24h": z}), (".subagent.7d", {"24h": z, "7d": dict(z, input=-1)}),
                          (".subagent.24h", {"24h": dict(z, sessions=1), "7d": z})):
            self.assertEqual(self.check(block(subagent=sub)), (None, want))
        hb, bad = live.validate_heartbeat({"host": "air", "jobs": [], "orchestrator": block(salt=3)}, NOW)
        self.assertEqual((hb, bad), (None, "orchestrator.salt"))


class SectionTest(unittest.TestCase):
    def routed(self):
        c = sqlite3.connect(":memory:")
        c.executescript(core.DDL)
        for col, kind in core.TOKEN_COLUMNS:
            c.execute(f"ALTER TABLE routes ADD COLUMN {col} {kind}")
        for tid, tag, inp in (("a", TAG, 10000), ("b", "aaaaaaaaaaaaaaaa", 500)):
            c.execute("INSERT INTO routes (turn_id, ts, lane, model, office_session, tok_input, tok_output, tok_turns) "
                      "VALUES (?, ?, 'codex', 'gpt-6.1', ?, ?, 0, 1)", (tid, NOW - 60, tag, inp))
        try:
            return work_split.routed_tokens(c, NOW)
        finally:
            c.close()

    def test_join_and_routed_only_sessions(self):
        hb = {"air": {"orchestrator": self_valid(block())}}
        s = work_split.section(self.routed(), hb, NOW)
        self.assertEqual((s["status"], s["errors"]), ("ok", []))
        o = s["overall"]["24h"]
        self.assertEqual((o["orchestrator"]["fresh"], o["routed"]["fresh"], o["routed_pct"]), (40000, 10500, 20.8))
        main, other = s["sessions"]
        self.assertEqual((main["session"], main["host"], main["24h"]["routed_fresh"], main["24h"]["routed_pct"]),
                         (TAG, "air", 10000, 20.0))
        # routed work whose main session no heartbeat reported keeps its own row
        self.assertEqual((other["session"], other["host"], other["24h"]["orchestrator_fresh"], other["24h"]["routed_fresh"]),
                         ("aaaaaaaaaaaaaaaa", None, None, 500))
        self.assertEqual(s["hosts"][0]["host"], "air")
        self.assertFalse(s["hosts"][0]["stale"])

    def test_subagent_subtotal_is_summed_and_unknown_when_a_host_omits_it(self):
        sub = {w: {"input": 1000, "output": 1000, "cache_read": 7, "cache_write": 0} for w in ("24h", "7d")}
        hb = {"air": {"orchestrator": self_valid(block(subagent=sub))},
              "studio": {"orchestrator": self_valid(block(subagent=sub, sessions=[]))}}
        s = work_split.section(self.routed(), hb, NOW)
        self.assertEqual(s["overall"]["24h"]["orchestrator_subagent"],
                         {"input": 2000, "output": 2000, "cache_read": 14, "cache_write": 0, "fresh": 4000, "all": 4014})
        hb["studio"] = {"orchestrator": self_valid(block(sessions=[]))}     # an older sender: no split, so no sum
        self.assertIsNone(work_split.section(self.routed(), hb, NOW)["overall"]["24h"]["orchestrator_subagent"])
        self.assertIsNone(work_split.section(self.routed(), {}, NOW)["overall"]["24h"]["orchestrator_subagent"])
        self.assertIn("subagent", work_split.DEFINITION)

    def test_each_missing_side_is_an_error_not_a_zero(self):
        s = work_split.section(None, {}, NOW)
        self.assertEqual(s["status"], "error")
        self.assertEqual([e["source"] for e in s["errors"]], ["orchestrator", "router.db"])
        self.assertIsNone(s["overall"]["24h"]["routed_pct"])
        s = work_split.section({"status": "not recorded", "by_window": {}}, {"air": {"orchestrator": self_valid(block())}}, NOW)
        self.assertEqual(s["status"], "partial")
        self.assertIn("not migrated", s["errors"][0]["error"])
        old = self_valid(block(sampled_at=NOW - 3600))
        s = work_split.section(self.routed(), {"air": {"orchestrator": old}}, NOW + 0)
        self.assertTrue(s["hosts"][0]["stale"])


def self_valid(b):
    out, bad = work_split.validate_block(b, NOW, live.TIME_SKEW_S)
    assert bad is None, bad
    return out


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class SenderTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.token = self.dir / "token"
        self.token.write_text("heartbeat-token-0123456789abcdef\n")
        os.chmod(self.token, 0o600)
        self.cache = self.dir / "cache" / "orch.json"
        self.scans = []

    def scan(self, projects, *, now, salt, task_roots):
        self.scans.append((projects, salt, tuple(task_roots)))
        return dict(block(), sampled_at=round(now, 3), sessions=[dict(block()["sessions"][0], last_at=now - 60)])

    def config(self, orch):
        p = self.dir / "heartbeat.json"
        p.write_text(json.dumps({"version": 1, "host": "air", "provider_url": "http://provider.test:8432",
                                 "token_file": str(self.token), "jobs": [], "hardware": False, "orchestrator": orch,
                                 "tasks": False}))                  # the orchestrator block alone (#118's is apart)
        return p

    def test_config_rules(self):
        cfg = hbs.load_config(self.config({"projects": "/p", "task_roots": ["/r"], "every_s": 120, "cache": "/c"}))
        self.assertEqual(cfg["orchestrator"], {"projects": "/p", "task_roots": ["/r"], "every_s": 120, "cache": "/c"})
        self.assertEqual(hbs.load_config(self.config(True))["orchestrator"]["every_s"], hbs.ORCH_EVERY_S)
        for bad in ({"every_s": 5}, {"task_roots": "/r"}, {"projects": ""}, {"other": 1}, "yes"):
            with self.assertRaises(hbs.ConfigError, msg=bad):
                hbs.load_config(self.config(bad))

    def test_block_is_cached_for_every_s_and_rescanned_after(self):
        cfg = {"projects": "/p", "task_roots": ["/r"], "every_s": 300, "cache": str(self.cache)}
        now = time.time()
        b1 = hbs.orchestrator_block(cfg, now, self.scan, lambda: "f" * 32)
        b2 = hbs.orchestrator_block(cfg, now + 100, self.scan, lambda: "f" * 32)
        self.assertEqual(len(self.scans), 1)
        self.assertEqual(b1, b2)
        self.assertEqual(self.scans[0], ("/p", "f" * 32, ("/r",)))
        self.assertEqual(os.stat(self.cache).st_mode & 0o777, 0o600)
        hbs.orchestrator_block(cfg, now + 400, self.scan, lambda: None)
        self.assertEqual(len(self.scans), 2)

    def test_a_failed_or_invalid_scan_costs_the_block_not_the_heartbeat(self):
        cfg = hbs.load_config(self.config({"cache": str(self.cache)}))

        def boom(*a, **k):
            raise PermissionError(SECRET)
        err = io.StringIO()
        with redirect_stderr(err):
            body = hbs.build(cfg, run=lambda *a, **k: None, scan=boom, salt=lambda: None)
            self.assertNotIn("orchestrator", body)
            body = hbs.build(cfg, run=lambda *a, **k: None, scan=lambda *a, **k: block(prompt=SECRET), salt=lambda: None)
            self.assertNotIn("orchestrator", body)
        self.assertIn("orchestrator scan failed: PermissionError", err.getvalue())
        self.assertIn("orchestrator block dropped", err.getvalue())
        self.assertNotIn(SECRET, err.getvalue())

    def test_posts_the_block_and_an_older_provider_gets_it_dropped(self):
        seen = []

        def opener(req, timeout):
            body = json.loads(req.data)
            seen.append(body)
            if "orchestrator" in body:
                raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, io.BytesIO(
                    b'{"type": "error", "error": {"message": "cortados: heartbeat field (unknown field) is invalid"}}'))
            return FakeResponse(b"{}")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = hbs.main(["--config", str(self.config({"cache": str(self.cache)}))], run=lambda *a, **k: None,
                            opener=opener, scan=self.scan, salt=lambda: None)
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0]["orchestrator"]["sessions"][0]["session"], TAG)
        self.assertIsNone(live.validate_heartbeat(seen[0], time.time())[1])
        self.assertNotIn("orchestrator", seen[1])
        self.assertIn("posting without it", err.getvalue())

    def test_an_oversize_heartbeat_drops_the_orchestrator_block_not_the_post(self):
        seen = []

        def opener(req, timeout):
            seen.append(json.loads(req.data))
            return FakeResponse(b"{}")
        cfg = str(self.config({"cache": str(self.cache)}))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(live, "HEARTBEAT_MAX_BYTES", 400), redirect_stdout(out), redirect_stderr(err):
            code = hbs.main(["--config", cfg], run=lambda *a, **k: None, opener=opener, scan=self.scan,
                            salt=lambda: None)
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(len(seen), 1)
        self.assertNotIn("orchestrator", seen[0])
        self.assertEqual(seen[0]["host"], "air")
        self.assertIn("over 400; posting without the orchestrator block", err.getvalue())
        # without an orchestrator block there is nothing optional to drop: still refused, nothing sent
        with mock.patch.object(live, "HEARTBEAT_MAX_BYTES", 10), redirect_stderr(io.StringIO()):
            with self.assertRaises(hbs.OversizeError):
                hbs.check_fit({"host": "air", "ttl_s": 600, "jobs": []})

    def test_dry_run_shows_the_block(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = hbs.main(["--config", str(self.config({"cache": str(self.cache)})), "--dry-run"],
                            run=lambda *a, **k: None, scan=self.scan, salt=lambda: None)
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["orchestrator"]["totals"]["24h"]["output"], 6000)


if __name__ == "__main__":
    unittest.main()


class PerSessionSplitTest(unittest.TestCase):
    """#127: the per-session join in work_split.section, on a real routes table (core.TOKEN_COLUMNS)."""
    ALT = "abcdefabcdef0001"           # the same session under the mod's older store salt (session_alt)
    MCP = "c0ffeec0ffee0001"           # a child's own x-cortados-session: never an orchestrator
    RUN = "t20261116160946-4437347b"

    def routed(self, rows):
        c = sqlite3.connect(":memory:")
        c.executescript(core.DDL)
        for col, kind in core.TOKEN_COLUMNS:
            c.execute(f"ALTER TABLE routes ADD COLUMN {col} {kind}")
        for i, (sess, origin, run, via, lane, model, tok) in enumerate(rows):
            c.execute("INSERT INTO routes (turn_id, ts, lane, model, office_session, office_origin, office_run, "
                      "office_via, tok_input, tok_output, tok_cache_read, tok_cache_write, tok_turns) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)", (f"x{i}", NOW - 60, lane, model, sess, origin, run, via, *tok))
        try:
            return work_split.routed_tokens(c, NOW)
        finally:
            c.close()

    def hb(self, sessions, at=NOW - 30):
        return {"pro": {"orchestrator": self_valid(block(sampled_at=at, sessions=sessions))}}

    def row(self, tag, **over):
        z = {"input": 1000, "output": 1000, "cache_read": 100000, "cache_write": 0}
        return {"session": tag, "project": "CortadOS-Router", "model": "claude-opus-5-5", "last_at": NOW - 60,
                "24h": z, "7d": z, **over}

    def test_routed_under_both_salts_of_one_session_joins_once(self):
        routed = self.routed([(self.ALT, None, None, None, "codex", "gpt-6.1-sol", (500, 500, 0, 0)),   # mod, store salt
                              (TAG, None, None, "route_task", "codex", "gpt-6.1-sol", (200, 0, 0, 0)),
                              (self.MCP, TAG, self.RUN, None, "claude#b", "claude-opus-5-5", (3000, 0, 0, 0))])
        s = work_split.section(routed, self.hb([self.row(TAG, session_alt=self.ALT)]), NOW)
        [row] = s["sessions"]
        self.assertEqual((row["match"], row["matched_on"]), ("both", ["session", "session_alt"]))
        r = row["24h"]["routed"]
        self.assertEqual(r["fresh"], 4200)
        self.assertEqual({k: v["fresh"] for k, v in r["by_via"].items()},
                         {"subagent": 1000, "route_task": 200, "child_task": 3000})
        self.assertEqual(r["by_route"][0], {"route": "claude#b/claude-opus-5-5", "input": 3000, "output": 0,
                                            "cache_read": 0, "cache_write": 0, "fresh": 3000, "all": 3000,
                                            "conversations": 1})
        self.assertEqual(row["24h"]["routed_pct"], round(100 * 4200 / (4200 + 2000), 1))
        self.assertEqual(row["24h"]["routed_pct_all"], round(100 * 4200 / (4200 + 102000), 1))

    def test_api_lane_tokens_join_the_session_like_any_other_lane(self):
        # #168: the anthropic-api lane now writes office_session/_origin/_run/_via like the CLI lanes, so this join
        # (grouped by office_* and lane/model, never filtered to a particular lane) picks an API-lane child-task row
        # up exactly as it would a "claude#b" or "codex" one.
        routed = self.routed([(self.MCP, TAG, self.RUN, None, "anthropic-api", "claude-sonnet-5", (1000, 100, 0, 0))])
        s = work_split.section(routed, self.hb([self.row(TAG)]), NOW)
        [row] = s["sessions"]
        r = row["24h"]["routed"]
        self.assertEqual(r["fresh"], 1100)
        self.assertEqual(r["by_via"]["child_task"]["fresh"], 1100)
        self.assertEqual(r["by_route"][0]["route"], "anthropic-api/claude-sonnet-5")

    def test_unmatched_tags_on_either_side_are_said_never_paired(self):
        routed = self.routed([("dddddddddddddddd", None, None, None, "codex", "gpt-6.1", (100, 0, 0, 0))])
        s = work_split.section(routed, self.hb([self.row(TAG)]), NOW)
        by = {r["session"]: r for r in s["sessions"]}
        self.assertEqual((by[TAG]["match"], by[TAG]["24h"]["routed"], by[TAG]["24h"]["routed_pct"]),
                         ("native only", None, 0.0))
        other = by["dddddddddddddddd"]
        self.assertEqual((other["match"], other["24h"]["native"], other["24h"]["routed_pct"]), ("routed only", None, None))
        ws = work_split.session_split(s, "dddddddddddddddd")
        self.assertEqual(ws["status"], "partial")
        self.assertIn(work_split.SESSION_NOTES["no_native"], ws["notes"])
        # a child run with no observed origin and no task-log entry is unattributed, not anyone's
        routed = self.routed([(self.MCP, None, self.RUN, None, "codex", "gpt-6.1", (700, 0, 0, 0))])
        s = work_split.section(routed, self.hb([self.row(TAG)]), NOW)
        self.assertEqual(s["overall"]["24h"]["routed_unattributed_fresh"], 700)
        self.assertEqual([r["session"] for r in s["sessions"]], [TAG])
        s = work_split.section(self.routed([(self.MCP, None, self.RUN, None, "codex", "gpt-6.1", (700, 0, 0, 0))]),
                               self.hb([self.row(TAG)]), NOW, run_origins={self.RUN: TAG})
        self.assertEqual(s["sessions"][0]["24h"]["routed"]["by_via"]["child_task"]["fresh"], 700)
        self.assertEqual(s["overall"]["24h"]["routed_from_task_log_fresh"], 700)

    def test_a_stale_heartbeat_and_unreadable_transcripts_are_partial(self):
        b = block(sampled_at=NOW - 3600, sessions=[self.row(TAG)],
                  excluded=dict(block()["excluded"], unreadable_files=2))
        s = work_split.section(self.routed([]), {"pro": {"orchestrator": self_valid(b)}}, NOW)
        ws = work_split.session_split(s, TAG)
        self.assertEqual(ws["status"], "partial")
        self.assertTrue(any("stale" in n for n in ws["notes"]))
        self.assertIn("2 transcript files on pro could not be read", ws["notes"])

    def test_session_split_is_metadata_of_one_session_only(self):
        routed = self.routed([(TAG, None, None, None, "codex", "gpt-6.1", (1, 1, 0, 0)),
                              ("dddddddddddddddd", None, None, None, "codex", "gpt-6.1", (9, 9, 0, 0))])
        s = work_split.section(routed, self.hb([self.row(TAG), self.row("eeeeeeeeeeeeeeee", project="Grounds")]), NOW)
        ws = work_split.session_split(s, TAG)
        raw = json.dumps(ws)
        for bad in ("dddddddddddddddd", "eeeeeeeeeeeeeeee", "Grounds", SECRET, "pending_runs", "hosts", "overall"):
            self.assertNotIn(bad, raw, bad)
        self.assertEqual(set(ws), {"as_of", "status", "session", "definition", "windows", "row", "notes"})
        # no text field anywhere: every string is a tag, a model or route id, a project, a host or a fixed phrase
        strings = []
        def walk(v):
            if isinstance(v, dict):
                [walk(x) for x in v.values()]
            elif isinstance(v, list):
                [walk(x) for x in v]
            elif isinstance(v, str):
                strings.append(v)
        walk(ws["row"])
        allowed = {TAG, "pro", "CortadOS-Router", "claude-opus-5-5", "both", "session", "codex/gpt-6.1"}
        self.assertLessEqual(set(strings), allowed)

    def test_the_same_tag_as_session_and_session_alt_is_counted_once(self):
        # review round 2, finding 1: one routed conversation (fresh 7, all 10) under a row whose two tags are equal
        routed = self.routed([(TAG, None, None, None, "codex", "gpt-6.1", (5, 2, 3, 0))])
        valid = self_valid(block(sessions=[self.row(TAG, session_alt=TAG)]))
        self.assertIsNone(valid["sessions"][0]["session_alt"])         # the validator keeps one tag
        for o in (valid, {**valid, "sessions": [{**valid["sessions"][0], "session_alt": TAG}]}):   # and section alone
            s = work_split.section(routed, {"pro": {"orchestrator": o}}, NOW)
            [row] = s["sessions"]
            r = row["24h"]["routed"]
            self.assertEqual((r["fresh"], r["all"], r["conversations"]), (7, 10, 1))
            self.assertEqual((row["24h"]["routed_fresh"], row["24h"]["routed_conversations"]), (7, 1))
            self.assertEqual(row["matched_on"], ["session"])
            self.assertEqual(s["tag_conflicts"], 0)

    def test_two_sessions_claiming_one_tag_are_a_conflict_never_counted_twice(self):
        routed = self.routed([(TAG, None, None, None, "codex", "gpt-6.1", (5, 2, 3, 0))])
        other = "eeeeeeeeeeeeeeee"
        # two hosts report the same tag: the most recently active row owns the routed work, the other lists a conflict
        hb = {"air": {"orchestrator": self_valid(block(sampled_at=NOW - 30, sessions=[self.row(TAG, last_at=NOW - 600)]))},
              "pro": {"orchestrator": self_valid(block(sampled_at=NOW - 30, sessions=[self.row(TAG, last_at=NOW - 60)]))}}
        s = work_split.section(routed, hb, NOW)
        by = {r["host"]: r for r in s["sessions"]}
        self.assertEqual((by["pro"]["24h"]["routed_fresh"], by["air"]["24h"]["routed_fresh"]), (7, 0))
        self.assertEqual((by["pro"].get("conflicts"), by["air"]["conflicts"]), (None, ["session"]))
        self.assertEqual(sum(r["24h"]["routed_conversations"] for r in s["sessions"]), 1)
        self.assertEqual((s["tag_conflicts"], s["overall"]["24h"]["routed"]["fresh"]), (1, 7))
        ws = work_split.session_split(s, TAG)
        self.assertEqual(ws["row"]["host"], "pro")                       # the owner's row, deterministically
        # a `session` claim beats a more recent row's `session_alt` claim on the same tag
        s = work_split.section(routed, self.hb([self.row(other, session_alt=TAG, last_at=NOW - 10),
                                                self.row(TAG, last_at=NOW - 900)]), NOW)
        by = {r["session"]: r for r in s["sessions"]}
        self.assertEqual((by[TAG]["24h"]["routed_fresh"], by[other]["24h"]["routed_fresh"]), (7, 0))
        self.assertEqual((by[other]["conflicts"], by[other]["match"]), (["session_alt"], "native only"))
        self.assertEqual(sum(r["24h"]["routed_fresh"] for r in s["sessions"]), 7)
        ws = work_split.session_split(s, other)
        self.assertIn(work_split.SESSION_NOTES["conflict"], ws["notes"])
        self.assertNotIn(TAG, json.dumps(ws["notes"]))
        # the same input in another order gives the same owner
        s2 = work_split.section(routed, self.hb([self.row(TAG, last_at=NOW - 900),
                                                 self.row(other, session_alt=TAG, last_at=NOW - 10)]), NOW)
        self.assertEqual(s2["sessions"], s["sessions"])

    def test_the_requested_session_is_found_beyond_the_fleet_cap(self):
        # review round 2, finding 2: host blocks of 30 + 11 sessions; the oldest (41st) is the pane's own
        tags = [f"{i:016x}" for i in range(1, 42)]
        rows = [self.row(t, last_at=NOW - 60 - i) for i, t in enumerate(tags)]
        hb = {"air": {"orchestrator": self_valid(block(sessions=rows[:30]))},
              "pro": {"orchestrator": self_valid(block(sessions=rows[30:]))}}
        routed = self.routed([(tags[-1], None, None, None, "codex", "gpt-6.1", (5, 2, 3, 0))])
        fleet = work_split.section(routed, hb, NOW)
        self.assertEqual((len(fleet["sessions"]), fleet["sessions_hidden"]), (work_split.SESSIONS_MAX, 1))
        self.assertNotIn("session_row", fleet)
        self.assertNotIn(tags[-1], [r["session"] for r in fleet["sessions"]])
        s = work_split.section(routed, hb, NOW, session=tags[-1])
        self.assertEqual(len(s["sessions"]), work_split.SESSIONS_MAX)    # the cap is the fleet table's only
        ws = work_split.session_split(s, tags[-1])
        self.assertEqual((ws["row"]["session"], ws["row"]["host"], ws["row"]["24h"]["routed_fresh"]), (tags[-1], "pro", 7))
        self.assertEqual(ws["status"], "ok")
        self.assertIsNone(work_split.session_split(s, "ffffffffffffffff")["row"])   # another tag: never this row
        self.assertIsNone(work_split.session_split(work_split.section(routed, hb, NOW, session="ffffffffffffffff"),
                                                   "ffffffffffffffff")["row"])

    def test_the_101st_routed_tag_keeps_its_routed_work(self):
        # review round 3, finding 1: 101 routed tags, totals descending; the 101st (900 fresh) is the pane's session
        tags = [f"{i:016x}" for i in range(1, 102)]
        routed = self.routed([(t, None, None, None, "codex", "gpt-6.1", (900 + (101 - i) * 100, 0, 0, 0))
                              for i, t in enumerate(tags, 1)])
        self.assertEqual(len(routed["by_window"]["24h"]["by_session"]), 101)        # the read keeps every tag
        hb = self.hb([self.row(tags[-1])])
        ws = work_split.session_split(work_split.section(routed, hb, NOW, session=tags[-1]), tags[-1])
        self.assertEqual((ws["row"]["24h"]["routed_fresh"], ws["row"]["match"], ws["status"]), (900, "both", "ok"))
        self.assertNotIn(work_split.SESSION_NOTES["no_routed"], ws["notes"])
        # the published copy (the routed section, GET /v1/cortados/tasks) is still capped at BY_SESSION_MAX
        pub = work_split.resolve_pending(routed, None)["by_window"]["24h"]
        self.assertEqual((len(pub["by_session"]), pub["by_session_hidden"]), (work_split.BY_SESSION_MAX, 1))
        self.assertNotIn(tags[-1], pub["by_session"])
        # and a child run whose origin only the task log knows survives too (no pending-run cap)
        many = [(self.MCP, None, f"t20261116160946-{i:08x}", None, "codex", "gpt-6.1", (10, 0, 0, 0)) for i in range(600)]
        last = many[-1][2]
        s = work_split.section(self.routed(many), hb, NOW, run_origins={last: tags[-1]}, session=tags[-1])
        self.assertEqual(work_split.session_split(s, tags[-1])["row"]["24h"]["routed_fresh"], 10)

    def test_every_cap_small_still_gives_the_requested_sessions_full_row(self):
        # review round 3: the caps bound the fleet display only; at 1 each, the pane's row is whole
        tags = [f"{i:016x}" for i in range(1, 6)]
        mine, alt = tags[-1], "abcdefabcdef0001"
        rows = [(t, None, None, None, "codex", "gpt-6.1", (5000 - 100 * i, 0, 0, 0)) for i, t in enumerate(tags[:-1])]
        rows += [(mine, None, None, "route_task", "codex", "gpt-6.1-sol", (300, 0, 0, 0)),
                 (alt, None, None, None, "claude#b", "claude-haiku-5", (200, 0, 0, 0)),
                 (self.MCP, mine, self.RUN, None, "claude#b", "claude-opus-5-5", (400, 0, 0, 0))]
        full = None
        for small in (False, True):
            caps = {k: 1 if small else getattr(work_split, k)
                    for k in ("BY_SESSION_MAX", "SESSIONS_MAX", "BY_MODEL_MAX", "SESSION_ROUTES_MAX")}
            with mock.patch.multiple(work_split, **caps), mock.patch.object(ou, "SESSIONS_MAX", 1 if small else 30):
                routed = self.routed(rows)
                natives = [self.row(t, last_at=NOW - 3000 - i) for i, t in enumerate(tags[:-1])]
                natives.append(self.row(mine, session_alt=alt, last_at=NOW - 3500,
                                        **{w: {"input": 7, "output": 0, "cache_read": 0, "cache_write": 0}
                                           for w in ("24h", "7d")}))
                hb = {f"h{i}": {"orchestrator": self_valid(block(sessions=[r]))} for i, r in enumerate(natives)}
                s = work_split.section(routed, hb, NOW, session=mine)
                if small:
                    self.assertEqual((len(s["sessions"]), s["sessions_hidden"]), (1, 4))
                ws = work_split.session_split(s, mine)
            row = ws["row"]
            self.assertEqual((ws["status"], row["match"], row["matched_on"]), ("ok", "both", ["session", "session_alt"]))
            got = {w: (row[w]["routed_fresh"], row[w]["orchestrator_fresh"], row[w]["routed_conversations"],
                       {k: v["fresh"] for k, v in row[w]["routed"]["by_via"].items()},
                       sum(r["fresh"] for r in row[w]["routed"]["by_route"])) for w in ("24h", "7d")}
            self.assertEqual(got["24h"], (900, 7, 3, {"route_task": 300, "subagent": 200, "child_task": 400}, 900))
            if full is None:
                full = got
            self.assertEqual(got, full)               # the same row as with the real caps
        # the sender's own cap keeps the active (pane's) session before heavier quiet ones
        msgs = [("heavy", NOW - 5000, "claude-opus-5-5", {"input": 9000, "output": 0, "cache_read": 0, "cache_write": 0},
                 None), ("pane", NOW - 60, "claude-opus-5-5", {"input": 3, "output": 0, "cache_read": 0, "cache_write": 0},
                         None)]
        b = ou.summarize(msgs, now=NOW, windows=dict(ou.WINDOWS), salt="00" * 16, sessions_max=1, excluded={})
        self.assertEqual(([r["24h"]["input"] for r in b["sessions"]], b["sessions_hidden"]), ([3], 1))
        b = ou.summarize(msgs, now=NOW, windows=dict(ou.WINDOWS), salt="00" * 16, sessions_max=2, excluded={})
        self.assertEqual([r["24h"]["input"] for r in b["sessions"]], [9000, 3])      # under the cap: tokens first

    def test_an_old_db_without_the_split_columns_still_reads(self):
        c = sqlite3.connect(":memory:")
        c.executescript(core.DDL)
        for col, kind in core.TOKEN_COLUMNS[:6]:                         # the work split's first columns only
            c.execute(f"ALTER TABLE routes ADD COLUMN {col} {kind}")
        c.execute("INSERT INTO routes (turn_id, ts, lane, model, office_session, tok_input, tok_output, tok_turns) "
                  "VALUES ('o', ?, 'codex', 'gpt-6.1', ?, 5, 5, 1)", (NOW - 60, TAG))
        try:
            r = work_split.routed_tokens(c, NOW)
        finally:
            c.close()
        self.assertFalse(r["split_keys"])
        self.assertEqual(r["by_window"]["24h"]["by_session"][TAG]["by_via"], {"subagent": {
            "input": 5, "output": 5, "cache_read": 0, "cache_write": 0, "fresh": 10, "all": 10, "conversations": 1}})
