"""scripts/band_refresh.py and its installer: the nightly table refresh publishes only a set that passes every check.
Fakes only: no network, vendor CLI, real launchctl, live state or provider."""
import argparse
import contextlib
import datetime
import importlib.util
import io
import json
import os
import plistlib
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
INSTALL = REPO / "scripts" / "install_band_refresh.sh"
_spec = importlib.util.spec_from_file_location("band_refresh", REPO / "scripts" / "band_refresh.py")
br = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(br)

TODAY = datetime.date(2026, 12, 4)


def rows(source, n, date="2026-12-04"):
    return [{"source_id": source, "benchmark": "b", "skill": "code", "model_name_as_published": f"m{i}", "score": "1",
             "unit": "u", "date_fetched": date} for i in range(n)]


class Sources(unittest.TestCase):
    def check(self, new, old=()):
        return br.check_sources(new, list(old), ["a", "b"], TODAY, 180)

    def test_fresh_and_carried_within_age_pass_and_are_named(self):
        problems, summary = self.check(rows("a", 10) + rows("b", 5, "2026-10-13"))
        self.assertEqual(problems, [])
        self.assertEqual(summary["a"], "fresh, 10 rows")
        self.assertIn("carried forward", summary["b"])
        self.assertIn("2026-10-13", summary["b"])

    def test_refuses_missing_expired_undated_shrunken_and_all_stale(self):
        for new, old, want in (
                (rows("a", 10), (), "b: missing"),
                (rows("a", 10) + rows("b", 5, "2026-01-01"), (), "b: rows older than 180 days"),
                (rows("a", 10) + rows("b", 5, "soon"), (), "b: rows older than 180 days"),
                (rows("a", 4) + rows("b", 5), rows("a", 10), "a: shrank from 10 to 4 rows"),
                (rows("a", 10, "2026-12-01") + rows("b", 5, "2026-12-01"), (), "no source answered")):
            with self.subTest(want=want):
                self.assertTrue(any(want in p for p in self.check(new, old)[0]), self.check(new, old)[0])


def good_set():
    scores = {"generated": "2026-12-04 03:20", "use_cases": {"code": "x"}, "policy_index_scale": {"general": .7, "code": .8},
              "reference_index": {b: {"general": 50, "code": 60} for b in ("R1", "R2")},
              "models": [{"family": "f", "index": {"general": 70, "code": 80}, "price_1m_blended_usd": 2.0,
                          "reach": [{"provider": "codex-cli", "model": "f-1", "lane": "codex"}]}]}
    tiers = {"generated": "2026-12-04 03:20", "families": [{"family": "f", "band": "R2"}]}
    return scores, tiers, {"tiering": {"band_references": {"R1": ["x"], "R2": ["y"]}}}


class Tables(unittest.TestCase):
    def test_good_set_passes(self):
        self.assertEqual(br.check_tables(*good_set()), [])

    def test_refuses_bad_tables(self):
        def edit(fn):
            s, t, r = good_set()
            fn(s, t)
            return br.check_tables(s, t, r)
        for name, fn in {
                "no models": lambda s, t: s.update(models=[]),
                "no band reference": lambda s, t: s["reference_index"].pop("R2"),
                "reference use case": lambda s, t: s["reference_index"]["R1"].pop("code"),
                "reference NaN": lambda s, t: s["reference_index"]["R1"].update(code=float("nan")),
                "index range": lambda s, t: s["models"][0]["index"].update(code=101),
                "zero price": lambda s, t: s["models"][0].update(price_1m_blended_usd=0),
                "no scale": lambda s, t: s.pop("policy_index_scale"),
                "no families": lambda s, t: t.update(families=[])}.items():
            with self.subTest(name):
                self.assertTrue(edit(fn))

    def test_unpriced_sole_route(self):
        s = good_set()[0]
        served = {("codex-cli", "f-1")}
        self.assertEqual(br.sole_unpriced(s, served), [])
        s["models"][0]["price_1m_blended_usd"] = None
        self.assertTrue(br.sole_unpriced(s, served))
        self.assertEqual(br.sole_unpriced(s, set()), [])          # not served: carries no traffic


def picks(codex, claude, cost=1.0):
    return [{"lane": "codex" if i < codex else "claude", "family": "f", "cost": cost} for i in range(codex + claude)]


class Replay(unittest.TestCase):
    def test_limits(self):
        base = picks(600, 400)
        self.assertEqual(br.compare(base, picks(700, 300, 1.1))[0], [])                 # exactly 10 points, exactly +10 %
        self.assertIn("lane codex", " ".join(br.compare(base, picks(701, 299))[0]))
        self.assertIn("cost", br.compare(base, picks(600, 400, 1.101))[0][0])

    def test_account_lanes_count_as_one_lane(self):
        other = [dict(p, lane="claude#b") if p["lane"] == "claude" else p for p in picks(600, 400)]
        self.assertEqual(br.compare(picks(600, 400), other)[0], [])

    def test_refuses_lost_routes_new_unpriced_picks_and_too_few_decisions(self):
        base = picks(600, 400)
        self.assertTrue(br.compare(base, [dict(base[0], lane=None)] + base[1:])[0])
        self.assertTrue(br.compare(base, [dict(base[0], cost=None)] + base[1:])[0])
        self.assertIn("too few", br.compare(base[:50], base[:50])[0][0])

    def test_snapshot_copies_decisions_without_request_text(self):
        with tempfile.TemporaryDirectory() as d:
            home, work = Path(d) / "home", Path(d) / "work"
            home.mkdir(), work.mkdir()
            (home / "scarcity.json").write_text("{}")
            now = time.time()
            cols = ["turn_id", "ts", "session_id", "unit_kind", "request", "engine", "degraded", "answers", "band", "lane", "model",
                    "runner_up", "skipped", "hard_rules", "band_window", "route_pick", "workload", "office_run",
                    "tok_input", "tok_output", "tok_cache_read", "tok_cache_write", "tok_turns"]
            with contextlib.closing(sqlite3.connect(home / "router.db")) as c:
                c.execute(f"CREATE TABLE routes ({','.join(cols)})")
                c.execute("CREATE INDEX routes_ts ON routes(ts)")
                base = dict.fromkeys(cols)
                for i, over in enumerate(({}, {"engine": "pin"}, {"lane": "local-pro"}, {"route_pick": "R3:*"},
                                          {"ts": now - 60 * 86400}, {"skipped": '[{"lane": "cursor"}]'})):
                    row = {**base, "turn_id": str(i), "ts": now - 60, "session_id": f"s{i}", "unit_kind": "interactive",
                           "request": "SECRET-TEXT", "engine": "s1", "degraded": 0, "answers": '{"steps": 1}', "lane": "codex",
                           "model": "m", "hard_rules": "[]", "skipped": "[]", "tok_input": 100, **over}
                    c.execute(f"INSERT INTO routes VALUES ({','.join('?' * len(cols))})", [row[k] for k in cols])
                c.commit()
            before = (home / "router.db").read_bytes()
            cases = br.snapshot(home, work, now)
            self.assertEqual([c["key"] for c in cases], ["s0", "s5"])
            self.assertEqual([c["vendor"] for c in cases], [False, True])
            self.assertEqual((home / "router.db").read_bytes(), before)
            for f in work.rglob("*"):
                if f.is_file():
                    self.assertNotIn(b"SECRET-TEXT", f.read_bytes(), f)


class Publish(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.live, self.stage = self.dir / "tables", self.dir / "stage"

    def put(self, where, text):
        where.mkdir(exist_ok=True)
        (where / "model-scores.generated.json").write_text(text)

    def read(self, where=None):
        p = (where or self.live) / "model-scores.generated.json"
        return p.read_text() if p.exists() else None

    def test_publish_keeps_previous_and_rollback_restores_it(self):
        self.put(self.live, "old")
        self.put(self.stage, "new")
        (self.stage / "junk").write_text("x")
        br.publish(self.stage, self.live)
        self.assertEqual((self.read(), self.read(self.dir / "tables.previous")), ("new", "old"))
        self.assertEqual([p.name for p in self.live.iterdir()], ["model-scores.generated.json"])
        br.rollback(self.live)
        self.assertEqual((self.read(), self.read(self.dir / "tables.previous")), ("old", "new"))

    def test_first_publish_rolls_back_to_the_committed_seed(self):
        self.put(self.stage, "new")
        br.publish(self.stage, self.live)
        br.rollback(self.live)
        self.assertIsNone(self.read())                            # empty folder: paths.generated_table reads the seed

    def test_crash_before_or_after_the_swap_is_repaired(self):
        self.put(self.live, "old")
        self.put(self.dir / "tables.previous", "older")
        self.put(self.stage, "new")
        with mock.patch.object(br, "swap", side_effect=OSError("crash")), self.assertRaises(OSError):
            br.publish(self.stage, self.live)
        self.assertEqual(self.read(), "old")
        br.recover(self.live)                                     # the unpublished set is dropped, never taken for the previous one
        self.assertEqual((self.read(), self.read(self.dir / "tables.previous")), ("old", "older"))
        real = br.swap

        def then_crash(a, b):
            real(a, b)
            raise OSError("crash")
        with mock.patch.object(br, "swap", then_crash), self.assertRaises(OSError):
            br.publish(self.stage, self.live)
        br.recover(self.live)
        self.assertEqual((self.read(), self.read(self.dir / "tables.previous")), ("new", "old"))

    def test_refuses_a_folder_with_hand_written_tables_and_a_rollback_without_previous(self):
        self.put(self.live, "old")
        self.put(self.stage, "new")
        (self.live / "routing-table.json").write_text("{}")
        with self.assertRaises(br.Refused):
            br.publish(self.stage, self.live)
        with self.assertRaises(br.Refused):
            br.rollback(self.live)
        self.assertEqual(self.read(), "old")


class ProviderCode(unittest.TestCase):
    LINE = "Fri Dec  4 08:54:27 2026     python -B -m cortados_router.provider.server --port 8432\n"

    def test_older_running_code_blocks_publishing(self):
        start = time.mktime(time.strptime("2026-12-04 08:54:27", "%Y-%m-%d %H:%M:%S"))
        self.assertIsNone(br.provider_problem(self.LINE, start + .5))          # same second: the deploy's own restart
        self.assertIn("older code", br.provider_problem(self.LINE, start + 60))
        self.assertIsNone(br.provider_problem("", start))                      # no provider here
        self.assertIn("cannot tell", br.provider_problem("?? cortados_router.provider.server", start))


class Run(unittest.TestCase):
    """The whole decision with the slow steps replaced."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        self.live = self.home / "tables"
        env = mock.patch.dict(os.environ, {"CORTADOS_HOME": str(self.home), "CORTADOS_ROUTER_GENERATED": str(self.live)})
        env.start()
        self.addCleanup(env.stop)
        self.live.mkdir()
        (self.live / "tiers.prev.json").write_text("old")

        def build(work, stage, deadline, skip_inventory):
            (stage / "tiers.prev.json").write_text("new")
        self.fakes = {"build": build, "evaluate": lambda *a: ([], {"lanes": {}}), "slot_busy": lambda: False,
                      "provider_state": lambda: None, "in_quiet_hours": lambda *a: True}

    def run_job(self, dry=False, **over):
        with contextlib.ExitStack() as s:
            for k, v in {**self.fakes, **over}.items():
                s.enter_context(mock.patch.object(br, k, v))
            s.enter_context(contextlib.redirect_stdout(io.StringIO()))
            work = self.home / "dry" if dry else None
            return br.run(argparse.Namespace(dry_run=dry, work=work, skip_inventory=False))

    def text(self):
        return (self.live / "tiers.prev.json").read_text()

    def last(self):
        return json.loads((self.home / "table-refresh" / "last.json").read_text())

    def test_all_checks_pass_publishes_and_records(self):
        self.assertEqual(self.run_job(), 0)
        self.assertEqual((self.text(), self.last()["decision"]), ("new", "publish"))

    def test_any_problem_keeps_current_tables_and_records_why(self):
        def boom(*a):
            raise RuntimeError("build failed")
        for over, why in (({"evaluate": lambda *a: (["lane codex moved"], {})}, "lane codex moved"),
                          ({"provider_state": lambda: "older code"}, "older code"), ({"build": boom}, "build failed"),
                          ({"in_quiet_hours": lambda *a: False}, "quiet hours")):
            with self.subTest(why):
                self.run_job(**over)
                self.assertEqual(self.text(), "old")
                self.assertEqual(self.last()["decision"], "keep")
                self.assertIn(why, " ".join(self.last()["reasons"]))

    def test_dry_run_decides_but_writes_only_its_work_folder(self):
        self.assertEqual(self.run_job(dry=True), 0)
        self.assertEqual(self.text(), "old")
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), ["dry", "tables"])
        self.assertEqual(json.loads((self.home / "dry" / "report.json").read_text())["decision"], "publish")

    def test_second_run_is_refused_while_one_runs(self):
        with br.lock():
            self.assertEqual(self.run_job(), 75)
        self.assertEqual(self.text(), "old")

    def test_rollback_holds_publishing_until_resumed(self):
        self.run_job()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(br.main(["rollback"]), 0)
            self.assertEqual(self.text(), "old")
            self.run_job()
            self.assertEqual(self.text(), "old")
            self.assertIn("rollback", " ".join(self.last()["reasons"]))
            self.assertEqual(br.main(["resume"]), 0)
        self.run_job()
        self.assertEqual(self.text(), "new")

    def test_waits_for_the_suite_slot_but_not_for_ever(self):
        with mock.patch.object(br, "SLOT_POLL_S", 0), mock.patch.object(br, "slot_busy", side_effect=[True, True, False]) as busy:
            br.wait_for_slot(time.monotonic() + 60)
            self.assertEqual(busy.call_count, 3)
        with mock.patch.object(br, "slot_busy", return_value=True), self.assertRaisesRegex(RuntimeError, "suite"):
            br.wait_for_slot(time.monotonic() - 1)

    def test_a_stuck_step_is_killed_with_its_children(self):
        marker = self.home / "late"
        with self.assertRaisesRegex(RuntimeError, "time limit"):
            br.step(["/bin/sh", "-c", f"(sleep 2; touch {marker}) & wait"], dict(os.environ), self.home / "log", time.monotonic() + .3)
        time.sleep(2.2)
        self.assertFalse(marker.exists())


class Changes(unittest.TestCase):
    def test_new_models_and_band_moves_are_reported(self):
        old = {"families": [{"family": "a", "band": "R2"}]}
        new = {"families": [{"family": "a", "band": "R3"}, {"family": "n", "band": "R4"}, {"family": "u", "band": None}]}
        got = br.changes(old, new, rows("s", 1), rows("s", 2))
        self.assertEqual(got["band_moves"], {"a": "R2 -> R3"})
        self.assertEqual(got["new_reachable"], {"n": "R4", "u": "unranked: gets no traffic"})
        self.assertEqual(got["new_published"], ["m1"])


@unittest.skipUnless(os.path.exists("/usr/bin/python3"), "needs /usr/bin/python3")
class Install(unittest.TestCase):
    def setUp(self):
        self.home = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.repo = self.home / "a & b"                            # an XML special in the path
        (self.repo / "scripts").mkdir(parents=True)
        (self.repo / ".git").mkdir()
        for name in ("install_band_refresh.sh", "band_refresh.py"):
            shutil.copy(REPO / "scripts" / name, self.repo / "scripts" / name)
        self.log, fake = self.home / "log", self.home / "launchctl"
        fake.write_text('#!/bin/sh\necho "$*" >> "$FAKE_LOG"\n')
        fake.chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "CORTADOS_LAUNCHCTL": str(fake), "FAKE_LOG": str(self.log)}
        self.plist = self.home / "Library/LaunchAgents/com.cortados.band-refresh.plist"

    def install(self, *args):
        return subprocess.run(["/bin/bash", str(self.repo / "scripts/install_band_refresh.sh"), *args], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def test_dry_run_changes_nothing(self):
        r = self.install("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("com.cortados.band-refresh", r.stdout)
        self.assertFalse(self.plist.exists() or self.log.exists())

    def test_install_then_uninstall(self):
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        p = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(p["ProgramArguments"][-2:], [str(self.repo / "scripts/band_refresh.py"), "run"])
        self.assertFalse(p["RunAtLoad"])
        self.assertTrue(br.QUIET[0] <= p["StartCalendarInterval"]["Hour"] < br.QUIET[1])
        self.assertIn("bootstrap", self.log.read_text())
        self.assertEqual(self.install("--uninstall").returncode, 0)
        self.assertFalse(self.plist.exists())
        self.assertIn("bootout", self.log.read_text().splitlines()[-1])

    def test_refuses_a_temporary_worktree(self):
        (self.repo / ".git").rmdir()
        (self.repo / ".git").write_text("gitdir: x")
        self.assertEqual(self.install().returncode, 2)
        self.assertFalse(self.plist.exists())


class SharedScripts(unittest.TestCase):
    def test_download_size_is_bounded(self):
        spec = importlib.util.spec_from_file_location("fb", REPO / "tables/benchmarks/fetch_benchmarks.py")
        fb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fb)
        with mock.patch.object(fb, "MAX_BYTES", 4):
            self.assertEqual(fb.read_capped(io.BytesIO(b"1234")), b"1234")
            with self.assertRaises(RuntimeError):
                fb.read_capped(io.BytesIO(b"12345"))


if __name__ == "__main__":
    unittest.main()
