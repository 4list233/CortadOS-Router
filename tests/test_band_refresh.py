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
import threading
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
              "quality_reference_index": {b: {"general": 50, "code": 60} for b in ("R1", "R2")},
              "models": [{"family": "f", "index": {"general": 70, "code": 80}, "price_1m_blended_usd": 2.0,
                          "reach": [{"provider": "codex-cli", "model": "f-1", "lane": "codex"}]}]}
    tiers = {"generated": "2026-12-04 03:20", "families": [{"family": "f", "band": "R2"}]}
    return scores, tiers, {"tiering": {"band_references": {"R1": ["x"], "R2": ["y"]}, "quality_references": {"R2": ["f"]}},
                           "selection": {"ceiling_by_score": True}}


class Tables(unittest.TestCase):
    def test_good_set_passes(self):
        self.assertEqual(br.check_tables(*good_set()), [])

    def test_refuses_one_unmatched_quality_band(self):
        s, t, r = good_set()
        r["tiering"]["quality_references"]["R4"] = ["missing-model"]
        problems = br.check_tables(s, t, r)
        self.assertTrue(any("quality_references" in p and "R4" in p for p in problems), problems)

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
                "no quality references": lambda s, t: s.pop("quality_reference_index"),
                "quality reference use case": lambda s, t: s["quality_reference_index"]["R2"].pop("code"),
                "cohort not in the catalog": lambda s, t: s["models"][0].update(family="other"),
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

    def test_unpriced_sole_route_is_judged_on_the_task_bar_not_the_band_label(self):
        s = good_set()[0]
        s["models"].append({"family": "new", "index": {"general": 99, "code": 99}, "price_1m_blended_usd": None,
                            "reach": [{"provider": "codex-cli", "model": "new", "lane": "codex"}]})
        for ref in s["reference_index"].values():
            ref.update(general=95, code=95)                       # only the unpriced newcomer reaches the label
        self.assertEqual(br.sole_unpriced(s, {("codex-cli", "f-1"), ("codex-cli", "new")}), [])


def picks(codex, claude, cost=1.0, family="f"):
    return [{"lane": "codex" if i < codex else "claude", "family": family, "use": "code", "cost": cost} for i in range(codex + claude)]


def scored(**families):
    """A model-scores table: family -> code index (general = code)."""
    return {"models": [{"family": f, "index": {"general": v, "code": v}} for f, v in families.items()]}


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
            with contextlib.closing(sqlite3.connect(home / "usage.db")) as u:   # a live WAL database, not checkpointed
                u.execute("PRAGMA journal_mode=WAL")
                u.execute("PRAGMA wal_autocheckpoint=0")
                u.execute("CREATE TABLE t (x)")
                u.execute("INSERT INTO t VALUES (42)")
                u.commit()
                self.assertTrue((home / "usage.db-wal").stat().st_size)
                before = (home / "router.db").read_bytes()
                cases = br.snapshot(home, work, now)
            self.assertFalse((work / "home" / "usage.db-wal").exists())          # one consistent copy, not two files
            with contextlib.closing(sqlite3.connect(work / "home" / "usage.db")) as u:
                self.assertEqual(u.execute("SELECT x FROM t").fetchall(), [(42,)])   # the WAL's rows came along
            self.assertEqual([c["key"] for c in cases], ["s0", "s5"])
            self.assertEqual([c["vendor"] for c in cases], [False, True])
            self.assertEqual((home / "router.db").read_bytes(), before)
            for f in work.rglob("*"):
                if f.is_file():
                    self.assertNotIn(b"SECRET-TEXT", f.read_bytes(), f)


class ModelGuard(unittest.TestCase):
    """Blocker 2: quality collapse inside a lane, invisible to lane shares and prices, keeps the current tables."""
    OLD = scored(f=80, g=78, weak=40, other=60)

    def test_reviewers_case_every_pick_moves_to_a_weaker_cheaper_family_in_the_same_lane(self):
        base, worse = picks(600, 400), picks(600, 400, cost=0.5, family="weak")
        self.assertEqual(br.compare(base, worse)[0], [])                        # lanes and cost alone see nothing
        new = scored(f=80, g=78, weak=85, other=60)                             # a source inflated the weak family
        problems = " ".join(br.guard(self.OLD, new, base, worse)[0])
        for want in ("on average", "change model family", "weak/code rises", "decisions lose more than"):
            self.assertIn(want, problems)

    def test_small_quality_drop_and_few_changes_pass(self):
        base = picks(600, 400)
        new = base[:]
        new[:100] = [dict(p, family="g") for p in new[:100]]                    # 10 % to a family 2 points weaker
        problems, numbers = br.guard(self.OLD, scored(f=81, g=79, weak=41, other=61), base, new)
        self.assertEqual(problems, [])
        self.assertEqual((numbers["family_changes"], numbers["median_move"]["code"]), (100, 1.0))

    def test_a_drop_in_a_few_decisions_is_refused(self):
        base = picks(600, 400)
        new = [dict(p, family="other") if i < 60 else p for i, p in enumerate(base)]   # 6 % lose 20 points
        self.assertIn("lose more than", " ".join(br.guard(self.OLD, self.OLD, base, new)[0]))

    def test_a_new_family_enters_within_its_share_and_beyond_it_only_when_accepted(self):
        base = picks(600, 400)
        new_scores = dict(scored(f=80, g=78, weak=40, other=60, fresh=95))
        some = [dict(p, family="fresh") if i < 150 else p for i, p in enumerate(base)]  # 15 %: the nightly share
        self.assertEqual(br.guard(self.OLD, new_scores, base, some)[0], [])
        more = [dict(p, family="fresh") if i < 200 else p for i, p in enumerate(base)]
        self.assertIn("new family fresh", " ".join(br.guard(self.OLD, new_scores, base, more)[0]))
        self.assertEqual(br.guard(self.OLD, new_scores, base, more, accepted={"fresh"})[0], [])
        weak_new = dict(scored(f=80, g=78, weak=40, other=60, fresh=50))      # accepted, but weaker: quality still refuses
        self.assertTrue(br.guard(self.OLD, weak_new, base, more, accepted={"fresh"})[0])

    def test_a_uniform_rescale_is_not_a_jump(self):
        base = picks(600, 400)
        self.assertEqual(br.guard(self.OLD, scored(f=60, g=58, weak=20, other=40), base, base)[0], [])
        self.assertIn("f/code rises", " ".join(br.guard(self.OLD, scored(f=95, g=78, weak=40, other=60), base, base)[0]))
        problems, numbers = br.guard(self.OLD, scored(f=65, g=78, weak=40, other=60), base, base)
        self.assertEqual((problems, numbers["family_jumps"]), ([], {"f/code": -15.0, "f/general": -15.0}))   # a fall: reported, quality checks decide


def grouped(n, use="code", band="R2", family="f"):
    return [{"lane": "codex", "family": family, "use": use, "band": band, "cost": 1.0} for _ in range(n)]


def probes(**families):
    """One standard task shape per (use case, band) -> the family it picks."""
    return [{"lane": "codex", "family": f, "use": k.split("_")[0], "band": k.split("_")[1], "cost": None}
            for k, f in families.items()]


class GroupGuard(unittest.TestCase):
    """Review round 3: the quality guard per use case and band, so a small group cannot collapse unseen in the total."""
    OLD = dict(scored(f=80, g=78, weak=5, mid=60), reference_index={"R2": {"general": 48, "code": 48}, "R4": {"general": 78, "code": 78}})

    def test_reviewers_case_two_percent_collapse_in_one_band_is_refused(self):
        base = grouped(980) + grouped(20, band="R4")
        new = grouped(980) + grouped(20, band="R4", family="weak")      # 80 -> 5 on both scales
        problems, numbers = br.guard(self.OLD, self.OLD, base, new)
        self.assertIn("code/R4: 20 of 20 decisions", " ".join(problems))
        self.assertEqual(numbers["collapsed_groups"], {"code/R4": [20, 20]})

    def test_a_rare_use_case_with_one_decision_is_checked(self):
        base = grouped(999) + grouped(1, band="R4")
        problems = br.guard(self.OLD, self.OLD, base, grouped(999) + grouped(1, band="R4", family="weak"))[0]
        self.assertIn("code/R4: 1 of 1 decisions", " ".join(problems))

    def test_noise_is_not_refused(self):
        base = grouped(1000)
        one = [dict(p, family="weak") if i == 0 else p for i, p in enumerate(base)]     # one outlier in a large group
        self.assertEqual(br.guard(self.OLD, self.OLD, base, one)[0], [])
        cheaper = grouped(995) + grouped(5, family="mid")              # cheaper but still above the band's old reference
        self.assertEqual(br.guard(self.OLD, self.OLD, base, cheaper)[0], [])
        small = grouped(997) + grouped(3, band="R4")                   # a small group moving 2 points
        self.assertEqual(br.guard(self.OLD, self.OLD, small, grouped(997) + grouped(3, band="R4", family="g"))[0], [])
        reflex = grouped(997) + grouped(3, band="R0")                  # a band without a reference sets no bar
        self.assertEqual(br.guard(self.OLD, self.OLD, reflex, grouped(997) + grouped(3, band="R0", family="weak"))[0], [])

    def test_the_bar_is_the_pinned_quality_reference_not_the_band_label(self):
        """The label moved up with the line-up (78); the router still asks R4 tasks for the cohort's 62."""
        old = dict(self.OLD, quality_reference_index={"R4": {"general": 62, "code": 62}})
        base = grouped(980) + grouped(20, band="R4")
        new = grouped(980) + grouped(20, band="R4", family="mid")      # 60: 2 below the task bar, 18 below the label
        self.assertEqual(br.guard(old, old, base, new)[0], [])
        self.assertIn("code/R4: 20 of 20", " ".join(br.guard(self.OLD, self.OLD, base, new)[0]))

    def test_a_use_case_without_recent_decisions_is_checked_by_standard_shapes(self):
        base = grouped(1000)
        old_p = probes(code_R2="f", writing_R2="f", writing_R4="f")
        bad = probes(code_R2="weak", writing_R2="mid", writing_R4="weak")   # code/R2 has decisions: those decide
        problems = br.guard(self.OLD, self.OLD, base, base, old_probes=old_p, new_probes=bad)[0]
        self.assertEqual(problems, ["models: writing/R4 standard task shape moves from f to weak "
                                    "(5 on the older scale, below 78 by more than 10)"])
        problems, numbers = br.guard(self.OLD, self.OLD, base, base, old_probes=old_p, new_probes=old_p)
        self.assertEqual((problems, numbers["shapes_checked"]), ([], 2))


class Baseline(unittest.TestCase):
    """Follow-up: small nightly moves cannot add up without limit."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        env = mock.patch.dict(os.environ, {"CORTADOS_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.current = self.home / "cur"
        self.current.mkdir()
        (self.current / br.SCORES).write_text("one")

    def take(self, today, dry=False):
        work = Path(tempfile.mkdtemp(dir=self.home))
        folder, since = br.take_baseline(work, self.current, today, dry)
        return (folder / br.SCORES).read_text(), since

    def test_kept_for_its_window_then_taken_again_and_never_written_by_a_dry_run(self):
        self.assertEqual(self.take(TODAY, dry=True), ("one", "none yet: the tables in use"))
        self.assertFalse((br.state() / "baseline").exists())
        self.assertEqual(self.take(TODAY), ("one", "2026-12-04"))
        (self.current / br.SCORES).write_text("two")
        self.assertEqual(self.take(TODAY + datetime.timedelta(days=27)), ("one", "2026-12-04"))
        self.assertEqual(self.take(TODAY + datetime.timedelta(days=28)), ("two", "2027-01-01"))

    def test_drift_against_the_baseline_is_refused_when_each_night_passed(self):
        base, cur, new = picks(450, 550), picks(580, 420), picks(660, 340)
        self.assertEqual(br.compare(cur, new)[0], [])                              # 8 points tonight
        self.assertIn("drift", br.compare(base, new, br.DRIFT, "drift since the baseline")[0][0])   # 21 since the baseline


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
        self.assertEqual(self.read(), "new")
        br.recover(self.live)                                     # swapped but never confirmed: swapped back
        self.assertEqual((self.read(), self.read(self.dir / "tables.previous")), ("old", "older"))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["stage", "tables", "tables.previous"])

    def test_confirmation_failure_undoes_the_swap(self):
        """Blocker 4: a deploy seen right after the swap puts the old set back and keeps the previous one."""
        self.put(self.live, "old")
        self.put(self.dir / "tables.previous", "older")
        self.put(self.stage, "new")
        seen = []
        why = br.publish(self.stage, self.live, lambda: seen.append(self.read()) or "the checkout moved")
        self.assertEqual((why, seen), ("the checkout moved", ["new"]))
        self.assertEqual((self.read(), self.read(self.dir / "tables.previous")), ("old", "older"))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["stage", "tables", "tables.previous"])
        self.assertFalse((self.live / br.PENDING).exists())

    def test_publication_is_flushed_to_disk(self):
        self.put(self.stage, "new")
        with mock.patch.object(br, "sync", wraps=br.sync) as sync:
            br.publish(self.stage, self.live)
        synced = {Path(c.args[0]).name for c in sync.call_args_list}
        self.assertTrue({"model-scores.generated.json", "tables.building", self.dir.name, "tables"} <= synced, synced)

    def test_refuses_a_folder_with_other_files_and_changes_nothing(self):
        """Blocker 3: accounts.json, budgets.json or anything else in the live folder would leave the live path."""
        for extra in ("accounts.json", "budgets.json", "benchmarks/raw/x", "inventory/mine.txt", ".DS_Store"):
            with self.subTest(extra):
                shutil.rmtree(self.dir)
                self.dir.mkdir()
                self.put(self.live, "old")
                self.put(self.stage, "new")
                (self.live / extra).parent.mkdir(parents=True, exist_ok=True)
                (self.live / extra).write_text("keep me")
                with self.assertRaisesRegex(br.Refused, "only a folder of generated tables"):
                    br.publish(self.stage, self.live)
                self.assertEqual(((self.live / extra).read_text(), self.read()), ("keep me", "old"))
                self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["stage", "tables"])
        shutil.rmtree(self.live)
        self.put(self.dir / "elsewhere", "x")
        self.live.symlink_to(self.dir / "elsewhere")
        with self.assertRaises(br.Refused):
            br.publish(self.stage, self.live)

    def test_generated_files_in_their_folders_are_expected(self):
        self.put(self.live, "old")
        for rel in ("benchmarks/scores.csv", "inventory/codex.txt"):
            (self.live / rel).parent.mkdir(exist_ok=True)
            (self.live / rel).write_text("x")
        self.assertEqual(br.unexpected(self.live), [])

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
    LINE = "  4242 Fri Dec  4 08:54:27 2026     python -B -m cortados_router.provider.server --port 8432\n"

    def test_older_running_code_blocks_publishing(self):
        start = time.mktime(time.strptime("2026-12-04 08:54:27", "%Y-%m-%d %H:%M:%S"))
        self.assertIsNone(br.provider_problem(self.LINE, start + .5))          # same second: the deploy's own restart
        self.assertIn("older code", br.provider_problem(self.LINE, start + 60))
        self.assertIsNone(br.provider_problem("", start))                      # no provider here
        self.assertIn("cannot tell", br.provider_problem("1 ?? cortados_router.provider.server", start))

    def test_the_provider_must_run_from_the_checkout(self):
        start = time.mktime(time.strptime("2026-12-04 08:54:27", "%Y-%m-%d %H:%M:%S"))
        where = {"4242": "/srv/a"}
        self.assertIsNone(br.provider_problem(self.LINE, start, where.get, "/srv/a"))
        self.assertIn("runs from /srv/a", br.provider_problem(self.LINE, start, where.get, "/srv/b"))
        self.assertIn("cannot tell which", br.provider_problem(self.LINE, start, {}.get, "/srv/a"))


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

        def evaluate(work, current, stage, today, deadline, baseline):
            for name in ("home", "cases.json"):                            # what the real one leaves: private copies
                (work / name).mkdir() if name == "home" else (work / name).write_text("x")
            return [], {"lanes": {}}

        def export(checkout, rev, dest):
            dest.mkdir()
            (dest / "tables").mkdir()
            return dest
        self.fakes = {"build": build, "evaluate": evaluate, "slot_busy": lambda: False,
                      "deploy_problem": lambda *a: None, "in_quiet_hours": lambda *a: True,
                      "checkout_revision": lambda c: "c0ffee", "export": export,
                      "relaunch": lambda code, work, dry, skip, rev: br._run(work, dry, skip, REPO, rev)}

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
        def dirty(c):
            raise br.Refused("uncommitted changes")
        for over, why in (({"evaluate": lambda *a: (["lane codex moved"], {})}, "lane codex moved"),
                          ({"deploy_problem": lambda *a: "older code"}, "older code"), ({"build": boom}, "build failed"),
                          ({"in_quiet_hours": lambda *a: False}, "quiet hours"),
                          ({"checkout_revision": dirty}, "uncommitted changes"),
                          ({"relaunch": lambda *a: 1}, "without a decision")):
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

    def test_working_copies_are_removed_however_the_run_ends(self):
        """Follow-up: copied accounting state, decisions and the code export never outlive the run, dry run included."""
        def boom(*a):
            raise RuntimeError("build failed")
        for dry, over in ((True, {}), (False, {}), (False, {"build": boom}), (True, {"relaunch": lambda *a: 1})):
            with self.subTest(dry=dry, over=sorted(over)):
                shutil.rmtree(self.home / "dry", ignore_errors=True)
                self.run_job(dry=dry, **over)
                work = self.home / "dry" if dry else br.state() / "last-run"
                self.assertTrue((work / "report.json").exists())
                self.assertEqual([n for n in br.WORKING if (work / n).exists()], [])

    def test_a_deploy_during_publication_undoes_it(self):
        """Blocker 4: the revision and the provider are checked again around the swap."""
        answers = iter([None, "the checkout moved from c0ffee to beef"])        # decide's check, then the confirmation
        self.assertEqual(self.run_job(deploy_problem=lambda *a: next(answers)), 0)
        self.assertEqual(self.text(), "old")
        self.assertEqual(self.last()["decision"], "keep")
        self.assertIn("swap was undone", self.last()["reasons"][0])
        self.assertEqual(self.last()["revision"], "c0ffee")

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


@unittest.skipUnless(shutil.which("git"), "needs git")
class Revision(unittest.TestCase):
    """Blocker 4: the run executes from a private export of one commit, whatever happens to the checkout meanwhile."""

    def setUp(self):
        self.dir = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.repo = self.dir / "checkout"
        (self.repo / "tables").mkdir(parents=True)
        (self.repo / "code.py").write_text("v1")
        (self.repo / ".gitignore").write_text("tables/accounts.json\n")
        (self.repo / "tables" / "accounts.json").write_text("local")
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "one")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def test_export_is_the_commit_and_never_follows_the_checkout(self):
        rev = br.checkout_revision(self.repo)
        code = br.export(self.repo, rev, self.dir / "work-code")
        (self.repo / "code.py").write_text("v2")                                # a deploy in the middle of the run
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qam", "two")
        self.assertEqual((code / "code.py").read_text(), "v1")
        self.assertEqual((code / "tables" / "accounts.json").read_text(), "local")   # the machine's own config came along
        self.assertFalse((code / ".git").exists() or (self.dir / "work-code.tar").exists())
        self.assertEqual(oct((self.dir / "work-code").stat().st_mode & 0o777), "0o700")
        with mock.patch.object(br, "provider_state", return_value=None):
            self.assertIsNone(br.deploy_problem(self.repo, br.checkout_revision(self.repo)))
            self.assertIn("moved from", br.deploy_problem(self.repo, rev))

    def test_a_checkout_with_uncommitted_code_is_refused(self):
        (self.repo / "code.py").write_text("edited")
        with self.assertRaisesRegex(br.Refused, "uncommitted"):
            br.checkout_revision(self.repo)
        with mock.patch.object(br, "provider_state", return_value=None):
            self.assertIn("uncommitted", br.deploy_problem(self.repo, "x"))

    def test_steps_load_no_code_from_outside_the_export(self):
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(self.repo), "PYTHONSTARTUP": "x"}):
            env = br.env_for(self.dir)
        self.assertEqual(sorted(k for k in env if k.startswith("PYTHON")), ["PYTHONDONTWRITEBYTECODE"])
        self.assertTrue(str(br.REPO / "scripts" / "band_refresh.py").endswith("scripts/band_refresh.py"))

    def test_relaunch_runs_the_exported_copy(self):
        code = self.dir / "code"
        (code / "scripts").mkdir(parents=True)
        (code / "scripts" / "band_refresh.py").write_text(
            "import sys, pathlib; pathlib.Path(sys.argv[sys.argv.index('--work') + 1], 'ran').write_text(' '.join(sys.argv[1:]))")
        work = self.dir / "w"
        work.mkdir()
        self.assertEqual(br.relaunch(code, work, True, True, "abc"), 0)
        args = (work / "ran").read_text()
        self.assertIn(f"_exported --work {work} --checkout {br.REPO} --rev abc --dry-run --skip-inventory", args)


class Evaluate(unittest.TestCase):
    """The checks wired together: the baseline replay is compared with the new set too."""

    def test_drift_from_the_baseline_and_quality_guard_are_both_applied(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        sets = {}
        for name, version in (("current", "c"), ("stage", "n"), ("baseline", "b")):
            sets[name] = d / name
            (d / name / "benchmarks").mkdir(parents=True)
            (d / name / "benchmarks" / "scores.csv").write_text("source_id,model_name_as_published,date_fetched\n")
            (d / name / br.SCORES).write_text(json.dumps(dict(scored(f=80, g=78), v=version)))
            (d / name / br.TIERS).write_text(json.dumps({"families": [{"family": "f", "band": "R2"}]}))
        replays = {"c": picks(580, 420), "n": picks(660, 340), "b": picks(450, 550)}

        def step(cmd, env, log, deadline, **kw):
            if "_replay" in cmd:
                version = json.loads((Path(env["CORTADOS_ROUTER_GENERATED"]) / br.SCORES).read_text())["v"]
                Path(cmd[-1]).write_text(json.dumps({"picks": replays[version], "errors": [], "sole_unpriced": []}))
        with mock.patch.multiple(br, step=step, snapshot=lambda *a: [], check_sources=lambda *a: ([], {}),
                                 check_tables=lambda *a: []):
            problems, report = br.evaluate(d, sets["current"], sets["stage"], TODAY, 0, sets["baseline"])
        self.assertEqual(problems, ["drift since the baseline: lane claude moves from 55.0 % to 34.0 % (limit 20 points)",
                                    "drift since the baseline: lane codex moves from 45.0 % to 66.0 % (limit 20 points)"])
        self.assertEqual((report["models"]["family_changes"], report["drift"]["decisions"]), (0, 1000))


class OneGeneration(unittest.TestCase):
    """Blocker 1: a decision reads one generation of model scores, even when a refresh is published in the middle of it."""

    def test_resolve_reads_one_generation(self):
        from cortados_router import core
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        seed = json.loads((REPO / "tables" / br.SCORES).read_text())
        a, b = d / "a.json", d / "b.json"
        a.write_text(json.dumps(dict(seed, generated="A")))
        b.write_text(json.dumps(dict(seed, generated="B")))
        real, seen = core.model_scores, []

        def spy():
            got = real()
            seen.append(got and got.get("generated"))
            return got
        answers = {"steps": 3, "ambiguity": 2, "blast_radius": 0, "context_size": 0, "novelty": 1, "parallelizability": 0,
                   "outward": False, "work_kind": "code", "urgency": "now", "needs_clarification": False, "parts": 0, "diversity": False}
        with mock.patch.object(core, "model_scores", spy), mock.patch.object(core, "lane_health", lambda: {}), \
                mock.patch.object(core, "scores_path", side_effect=[a] + [b] * 100):    # the swap lands after the first read
            r = core.resolve({"answers": answers, "degraded": False, "engine": "test", "engine_ms": 1})
        self.assertGreater(len(seen), 1)
        self.assertEqual(set(seen), {"A"})
        self.assertTrue(any(x.startswith("needs index") for x in r["hard_rules"]))
        with mock.patch.object(core, "scores_path", return_value=b):
            self.assertEqual(core.model_scores()["generated"], "B")              # outside a decision: the newest set again

    ANSWERS = {"steps": 3, "ambiguity": 2, "blast_radius": 0, "context_size": 0, "novelty": 1, "parallelizability": 0,
               "outward": False, "work_kind": "code", "urgency": "now", "needs_clarification": False, "parts": 0,
               "diversity": False}

    def swap_after_first_read(self):
        """(seen generations, patches): model_scores reads set A first, then B (a refresh lands right after)."""
        from cortados_router import core
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        seed = json.loads((REPO / "tables" / br.SCORES).read_text())
        a, b = d / "a.json", d / "b.json"
        a.write_text(json.dumps(dict(seed, generated="A")))
        b.write_text(json.dumps(dict(seed, generated="B")))
        real, seen = core.model_scores, []

        def spy():
            got = real()
            seen.append(got and got.get("generated"))
            return got
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for p in (mock.patch.object(core, "model_scores", spy), mock.patch.object(core, "lane_health", lambda: {}),
                  mock.patch.object(core, "scores_path", side_effect=[a] + [b] * 500)):
            stack.enter_context(p)
        return seen

    def test_current_models_rules_read_the_pinned_generation(self):
        """The capped bar and the succession preference read set A too: set B, published after the first read, has neither
        its quality references nor its model indexes used."""
        from cortados_router import core
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        seed = json.loads((REPO / "tables" / br.SCORES).read_text())
        a, b = d / "a.json", d / "b.json"
        a.write_text(json.dumps(dict(seed, generated="A", quality_reference_index=seed["reference_index"])))
        b.write_text(json.dumps(dict(seed, generated="B")))          # no quality references: the old, uncapped rules
        real, seen, bars = core.model_scores, [], []

        def spy():
            got = real()
            seen.append(got["generated"])
            return got
        need = core.required_index

        def bar(t, ms, *args, **kw):
            bars.append(ms["generated"])
            return need(t, ms, *args, **kw)
        with mock.patch.object(core, "model_scores", spy), mock.patch.object(core, "required_index", bar), \
                mock.patch.object(core, "lane_health", lambda: {}), \
                mock.patch.object(core, "scores_path", side_effect=[a] + [b] * 100):
            r = core.resolve({"answers": self.ANSWERS, "degraded": False, "engine": "test", "engine_ms": 1})
        self.assertEqual((set(seen), set(bars)), ({"A"}, {"A"}))
        self.assertGreater(len(seen), 1)
        self.assertTrue(any(x.startswith("current models:") for x in r["hard_rules"]), r["hard_rules"])

    def test_execution_select_reads_one_generation(self):
        """Review round 3: select() builds its candidates from model_scores() before resolve(); both read one set."""
        from cortados_router import core, execution_routing
        seen = self.swap_after_first_read()
        got = execution_routing.select(core, prompt="fix the failing test", log=False,
                                       credential_resolver=lambda **kw: None,
                                       decision={"answers": self.ANSWERS, "degraded": False, "engine": "test", "engine_ms": 1})
        self.assertTrue(got.get("provider"), got)
        self.assertGreater(len(seen), 1)
        self.assertEqual(set(seen), {"A"})

    def test_provider_choose_reads_one_generation(self):
        """The provider reads model_scores() (served_routes) before execution_routing.select: one set for the request."""
        from cortados_router import core
        from cortados_router.provider import routing
        seen = self.swap_after_first_read()

        def fake_choose(core_, body, **kw):
            routing.served_routes(core_)
            return {"seen": core_.model_scores()["generated"]}
        with mock.patch.object(routing, "_choose", fake_choose):
            routing.choose(core, {"model": "cortados"}, client="c", conversation_id="x")
        self.assertEqual(set(seen), {"A"})

    def test_another_threads_reload_never_mixes_generations(self):
        """Thread B loads set B after this decision pinned set A and before its first read returns: every read is A."""
        from cortados_router import core
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        a, b = d / "a.json", d / "b.json"
        a.write_text(json.dumps({"generated": "A"}))
        b.write_text(json.dumps({"generated": "B"}))
        published, other = [a], []

        class Pin(list):
            def append(self, scores):
                super().append(scores)
                published[0] = b                                   # the refresh lands here, and thread B reads it
                t = threading.Thread(target=lambda: other.append(core.model_scores()["generated"]), daemon=True)
                t.start()
                t.join(10)
        with mock.patch.object(core, "_scores_cache", None), mock.patch.object(core, "scores_path", lambda: published[0]):
            token = core._scores_pin.set(Pin())
            try:
                seen = [core.model_scores()["generated"] for _ in range(3)]
            finally:
                core._scores_pin.reset(token)
        self.assertEqual(other, ["B"])                             # the other thread did replace the shared cache
        self.assertEqual(seen, ["A", "A", "A"])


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
