"""scripts/tracker_check.py with fakes only: gh and git are injected callables that return canned text or raise.
GitHub is never called and no subprocess is started."""
import datetime as dt
import io
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import tracker_check as tc  # noqa: E402

MAIN_SHA = "a" * 40
REFS = "\n".join([
    f"main {MAIN_SHA}",
    f"done-work {'b' * 40}",          # merged
    f"in-progress {'c' * 40}",        # unmerged, mentioned by an open issue
    f"forgotten-branch {'d' * 40}",   # unmerged, mentioned nowhere
    f"fresh-worktree {MAIN_SHA}",     # at main's tip: no commits yet
    f"other-work {'e' * 40}",         # unmerged, mentioned only in a title
]) + "\n"
MERGED = "main\ndone-work\nfresh-worktree\n"

ISSUES = [
    {"number": 10, "title": "[provider] Done thing", "body": "## What\nStuff.\n\nBranch: `done-work`\n"},
    {"number": 11, "title": "[s1] Live thing", "body": "Builds on `in-progress`."},
    {"number": 12, "title": "[ops] Decide other-work branch", "body": None},
    {"number": 13, "title": "Tracker", "body": "## Live status — updated 2026-11-08 evening\n\nmore"},
]


def fake_gh_factory(issues=ISSUES, tracker_body=ISSUES[3]["body"], calls=None):
    import json

    def gh(cmd):
        if calls is not None:
            calls.append(cmd)
        assert cmd[0] == "gh", cmd
        if cmd[1:3] == ["issue", "list"]:
            assert "--state" in cmd and cmd[cmd.index("--state") + 1] == "open"
            return json.dumps(issues)
        if cmd[1:3] == ["issue", "view"]:
            return json.dumps({"body": tracker_body})
        raise AssertionError(f"unexpected gh call {cmd}")
    return gh


def fake_git_factory(refs=REFS, merged=MERGED, remote_main_sha=None, merged_remote="", common_dir="/clone/.git",
                     calls=None):
    """A clone whose local refs are `refs`; `remote_main_sha` is refs/remotes/origin/main's tip (None: no such ref,
    the pre-#174 fixture); `merged_remote` answers `git branch --merged origin/main`; `common_dir` answers
    `git rev-parse ... --git-common-dir`."""
    def git(cmd):
        if calls is not None:
            calls.append(cmd)
        assert cmd[0] == "git", cmd
        if cmd[1] == "for-each-ref":
            if cmd[-1].startswith("refs/remotes/"):
                assert cmd[-1] == "refs/remotes/origin/main", cmd
                return f"refs/remotes/origin/main {remote_main_sha}\n" if remote_main_sha else ""
            assert cmd[-1] == "refs/heads", cmd
            return refs
        if cmd[1] == "branch":
            assert "--merged" in cmd
            base = cmd[cmd.index("--merged") + 1]
            if base == "main":
                return merged
            if base == "origin/main":
                assert remote_main_sha, f"--merged origin/main asked without the ref: {cmd}"
                return merged_remote
            raise AssertionError(f"unexpected merge base {cmd}")
        if cmd[1] == "rev-parse":
            assert "--git-common-dir" in cmd, cmd
            return common_dir + "\n"
        raise AssertionError(f"unexpected git call {cmd}")
    return git


fake_git = fake_git_factory()   # no origin/main ref: exactly the behaviour before #174


class ParsingTests(unittest.TestCase):
    def test_parse_branch_reads_the_branch_line_only(self):
        self.assertEqual(tc.parse_branch("x\nBranch: `usage-api`\ny"), "usage-api")
        self.assertEqual(tc.parse_branch("  Branch: `fix/teacher-identity`"), "fix/teacher-identity")
        self.assertIsNone(tc.parse_branch("mentions `usage-api` without the line"))
        self.assertIsNone(tc.parse_branch(""))
        self.assertIsNone(tc.parse_branch(None))

    def test_live_status_date_accepts_em_dash_en_dash_and_hyphen(self):
        for dash in ("—", "–", "-", " — "):
            body = f"## Live status{dash}updated 2026-11-03 afternoon (Toronto)"
            self.assertEqual(tc.parse_live_status_date(body), dt.date(2026, 11, 3), repr(dash))
        self.assertIsNone(tc.parse_live_status_date("no such heading"))

    def test_live_status_date_rejects_impossible_date(self):
        with self.assertRaises(tc.CheckError):
            tc.parse_live_status_date("Live status — updated 2026-13-40")

    def test_mentions_is_whole_token(self):
        self.assertTrue(tc.mentions("see `foo-bar` here", "foo-bar"))
        self.assertTrue(tc.mentions("branch foo-bar, then", "foo-bar"))
        self.assertFalse(tc.mentions("see foo-bar-baz", "foo-bar"))
        self.assertFalse(tc.mentions("see foo", "foo-bar"))
        self.assertFalse(tc.mentions("fix/teacher-identity-two", "fix/teacher-identity"))
        self.assertTrue(tc.mentions("tag fix/teacher-identity.", "fix/teacher-identity"))
        for suffix in ("+bar", "@bar", "=bar", "$bar"):
            self.assertFalse(tc.mentions("see foo" + suffix, "foo"))
            self.assertTrue(tc.mentions("see foo" + suffix, "foo" + suffix))

    def test_mentions_valid_ref_extensions(self):
        for char in map(chr, range(33, 127)):
            if char in "~^:?*[\\":
                continue
            with self.subTest(char=char):
                longer = "foo" + char + "bar"
                self.assertFalse(tc.mentions(longer, "foo"))
                self.assertFalse(tc.mentions("bar" + char + "foo", "foo"))
                self.assertTrue(tc.mentions(longer, longer))

    def test_mentions_sentence_punctuation(self):
        for text in ("foo.", "foo,", "foo, then", "foo;", "foo)", "foo:"):
            with self.subTest(text=text):
                self.assertTrue(tc.mentions(text, "foo"))
        self.assertTrue(tc.mentions("a, b, c", "b"))
        self.assertFalse(tc.mentions("foo!", "foo"))
        self.assertTrue(tc.mentions("Use `foo`, then continue.", "foo"))
        self.assertFalse(tc.mentions("Use `foo,bar`.", "foo"))

    def test_parse_branches_classifies_merged_unmerged_and_empty(self):
        b = tc.parse_branches(REFS, MERGED, "main")
        self.assertEqual(b.merged, {"done-work"})
        self.assertEqual(b.unmerged, {"in-progress", "forgotten-branch", "other-work"})
        self.assertEqual(b.empty, {"fresh-worktree"})

    def test_parse_branches_needs_main(self):
        with self.assertRaises(tc.CheckError):
            tc.parse_branches(f"dev {MAIN_SHA}\n", "", "main")
        with self.assertRaises(tc.CheckError):
            tc.parse_branches("garbage line without sha\n", "", "main")

    def test_parse_issue_list_rejects_bad_json_and_shapes(self):
        with self.assertRaises(tc.CheckError):
            tc.parse_issue_list("not json")
        with self.assertRaises(tc.CheckError):
            tc.parse_issue_list('{"number": 1}')
        with self.assertRaises(tc.CheckError):
            tc.parse_issue_list('[{"title": "no number"}]')
        issues = tc.parse_issue_list('[{"number": 3, "title": "t", "body": null}]')
        self.assertEqual((issues[0].number, issues[0].body), (3, ""))


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.issues = tc.parse_issue_list(__import__("json").dumps(ISSUES))
        self.branches = tc.parse_branches(REFS, MERGED, "main")

    def test_report_finds_merged_open_orphans_and_age(self):
        r = tc.build_report(self.issues, self.branches, ISSUES[3]["body"], dt.date(2026, 11, 9))
        self.assertEqual(r.merged_but_open, [(10, "[provider] Done thing", "done-work")])
        self.assertEqual(r.orphan_branches, ["forgotten-branch"])  # other-work is named in a title; in-progress in a body
        self.assertEqual(r.live_status_date, dt.date(2026, 11, 8))
        self.assertEqual(r.live_status_age_days, 1)
        self.assertFalse(r.stale)
        self.assertFalse(r.clean)
        text = "\n".join(r.lines())
        self.assertIn("#10", text)
        self.assertIn("forgotten-branch", text)
        self.assertIn("result: drift found", text)

    def test_longer_branch_mention_cannot_hide_orphan(self):
        r = tc.build_report(
            [tc.Issue(1, "foo,bar", "")], tc.Branches(unmerged={"foo"}),
            ISSUES[3]["body"], dt.date(2026, 11, 8),
        )
        self.assertEqual(r.orphan_branches, ["foo"])
        self.assertFalse(r.clean)

    def test_stale_tracker_warns_past_two_days(self):
        fresh = tc.build_report([], tc.Branches(), ISSUES[3]["body"], dt.date(2026, 11, 10))
        self.assertEqual(fresh.live_status_age_days, 2)
        self.assertFalse(fresh.stale)
        self.assertTrue(fresh.clean)
        stale = tc.build_report([], tc.Branches(), ISSUES[3]["body"], dt.date(2026, 11, 11))
        self.assertTrue(stale.stale)
        self.assertFalse(stale.clean)
        self.assertIn("WARNING: older than 2 days", "\n".join(stale.lines()))

    def test_missing_live_status_line_is_never_clean(self):
        r = tc.build_report([], tc.Branches(), "no heading here", dt.date(2026, 11, 8))
        self.assertIsNone(r.live_status_date)
        self.assertTrue(r.stale)
        self.assertFalse(r.clean)
        self.assertIn("NOT FOUND", "\n".join(r.lines()))

    def test_named_branch_at_main_tip_is_not_clean(self):
        issues = tc.parse_issue_list('[{"number": 1, "title": "t", "body": "Branch: `fresh-worktree`"}]')
        r = tc.build_report(issues, self.branches, ISSUES[3]["body"], dt.date(2026, 11, 8))
        self.assertEqual(r.merged_but_open, [(1, "t", "fresh-worktree")])
        self.assertFalse(r.clean)
        self.assertNotIn("fresh-worktree", r.orphan_branches)

    def test_unnamed_branch_at_main_tip_appears_in_no_finding(self):
        branches = tc.parse_branches(f"main {MAIN_SHA}\nfresh-worktree {MAIN_SHA}\n", MERGED, "main")
        r = tc.build_report([], branches, ISSUES[3]["body"], dt.date(2026, 11, 8))
        self.assertTrue(r.clean)


class GateModeTests(unittest.TestCase):
    def test_gate_scope_and_global_warnings(self):
        for branch, expected in (("in-progress", 0), ("forgotten-branch", 1), (None, 1), ("", 1)):
            with self.subTest(branch=branch), mock.patch.dict(tc.os.environ):
                tc.os.environ.pop("CSTACK_GATE_BRANCH", None)
                if branch is not None:
                    tc.os.environ["CSTACK_GATE_BRANCH"] = branch
                out, err = io.StringIO(), io.StringIO()
                rc = tc.main(["--today", "2026-11-12"], gh=fake_gh_factory(), git=fake_git,
                             read_index=lambda path: None, out=out, err=err)
                self.assertEqual(rc, expected, out.getvalue())
                self.assertEqual(err.getvalue(), "")
                if branch == "in-progress":
                    self.assertNotIn("    forgotten-branch", out.getvalue())
                    self.assertIn("#10 [provider] Done thing", out.getvalue())
                    self.assertIn("WARNING (a)", out.getvalue())
                    self.assertIn("WARNING (c)", out.getvalue())
                else:
                    self.assertIn("    forgotten-branch", out.getvalue())


class MainTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(tc.os.environ, {"CSTACK_GATE_BRANCH": ""})
        patch.start()
        self.addCleanup(patch.stop)

    def run_main(self, argv, gh, git):
        out, err = io.StringIO(), io.StringIO()
        rc = tc.main(argv, gh=gh, git=git, out=out, err=err)
        return rc, out.getvalue(), err.getvalue()

    def test_drift_exits_one_and_prints_findings(self):
        calls = []
        rc, out, err = self.run_main(["--today", "2026-11-09"], fake_gh_factory(calls=calls), fake_git)
        self.assertEqual(rc, 1)
        self.assertIn("#10 [provider] Done thing", out)
        self.assertIn("forgotten-branch", out)
        self.assertIn("1 day(s) old", out)
        self.assertEqual(err, "")
        self.assertTrue(all(c[0] == "gh" for c in calls))
        self.assertTrue(all("--repo" in c and c[c.index("--repo") + 1] == tc.DEFAULT_REPO for c in calls))
        # Only read-only gh subcommands are used.
        self.assertEqual(sorted({tuple(c[1:3]) for c in calls}), [("issue", "list"), ("issue", "view")])

    def test_clean_exits_zero(self):
        issues = [{"number": 11, "title": "[s1] Live thing", "body": "`in-progress` `forgotten-branch` other-work"}]
        rc, out, _ = self.run_main(["--today", "2026-11-08"], fake_gh_factory(issues=issues), fake_git)
        self.assertEqual(rc, 0, out)
        self.assertIn("result: clean", out)

    def test_gh_failure_exits_two_and_never_says_clean(self):
        def broken_gh(cmd):
            raise tc.CheckError("gh issue list failed (exit 4): not logged in")
        rc, out, err = self.run_main(["--today", "2026-11-08"], broken_gh, fake_git)
        self.assertEqual(rc, 2)
        self.assertIn("tracker check FAILED", err)
        self.assertIn("not logged in", err)
        self.assertNotIn("clean", out + err)

    def test_git_failure_exits_two(self):
        def broken_git(cmd):
            raise tc.CheckError("git for-each-ref failed (exit 128): not a git repository")
        rc, out, err = self.run_main(["--today", "2026-11-08"], fake_gh_factory(), broken_git)
        self.assertEqual(rc, 2)
        self.assertIn("not a git repository", err)
        self.assertNotIn("clean", out + err)

    def test_full_issue_page_is_a_failure_not_a_clean_result(self):
        issues = [{"number": n, "title": "t", "body": ""} for n in range(tc.ISSUE_PAGE)]
        rc, out, err = self.run_main(["--today", "2026-11-08"], fake_gh_factory(issues=issues), fake_git)
        self.assertEqual(rc, 2)
        self.assertIn("page cap", err)

    def test_future_live_status_exits_two(self):
        rc, out, err = self.run_main(["--today", "2026-11-07"], fake_gh_factory(), fake_git)
        self.assertEqual(rc, 2)
        self.assertIn("tracker check FAILED", err)
        self.assertIn("future", err)
        self.assertNotIn("result:", out)

    def test_os_errors_exit_two(self):
        for error in (PermissionError("permission denied"), OSError("cannot execute")):
            with self.subTest(error=error), mock.patch.object(tc.subprocess, "run", side_effect=error):
                rc, out, err = self.run_main(["--today", "2026-11-08"], tc.run, fake_git)
                self.assertEqual(rc, 2)
                self.assertIn("tracker check FAILED", err)
                self.assertIn(str(error), err)
                self.assertNotIn("result:", out)

    def test_bad_today_exits_two(self):
        rc, _, err = self.run_main(["--today", "yesterday"], fake_gh_factory(), fake_git)
        self.assertEqual(rc, 2)
        self.assertIn("FAILED", err)

    def test_run_reports_missing_binary_as_check_error(self):
        with self.assertRaises(tc.CheckError) as cm:
            tc.run(["/nonexistent/binary/for/tracker-check-test", "x"])
        self.assertIn("not installed", str(cm.exception))


# ---- #174: the check on a task runner's shared clone (local main never moves; task branches have no issue) ----

REMOTE_SHA = "f" * 40
TASK_BRANCH = "task/t20261201125354-a7c38422"
# The Air's clone: local main is stale (never updated by the task runner), origin/main is ahead of it, and the
# finished task branches are ancestors of origin/main only. `handmade` is an owner's branch with its own commits.
AIR_REFS = "\n".join([
    f"main {MAIN_SHA}",
    f"origin-main-tip {REMOTE_SHA}",       # at origin/main's tip: empty (a fresh worktree of a current task)
    f"settled-1 {'1' * 40}",               # merged on GitHub, not into the stale local main
    f"settled-2 {'2' * 40}",               # same
    f"handmade {'3' * 40}",                # unmerged everywhere, mentioned nowhere: still drift
    f"{TASK_BRANCH} {'4' * 40}",           # unmerged, a task's default branch name: exempt
    f"indexed-work {'5' * 40}",            # unmerged, recorded in the clone's workspace index: exempt
    f"other-clone-work {'6' * 40}",        # unmerged, recorded in the index for ANOTHER clone: not exempt
]) + "\n"
AIR_MERGED_LOCAL = "main\n"
AIR_MERGED_REMOTE = "main\norigin-main-tip\nsettled-1\nsettled-2\n"
TRACKER_ONLY = [ISSUES[3]]


def index_lines(clone_dir, other_clone="/elsewhere/repos/CortadOS-Router"):
    import json
    rows = [
        {"task_id": "t20261101000000-00000001", "state": "active", "repo_dir": clone_dir, "branch": "indexed-work",
         "path": "/x/active/t20261101000000-00000001"},
        {"task_id": "t20261101000000-00000002", "state": "held", "repo_dir": other_clone, "branch": "other-clone-work"},
        {"task_id": "t20261101000000-00000003", "state": "deleted", "repo_dir": clone_dir, "branch": "settled-1"},
        {"task_id": "t20261101000000-00000004", "state": "archived", "repo_dir": None, "branch": None,
         "kind": "folder"},
    ]
    return "\n".join(json.dumps(r) for r in rows) + "\n"


class TaskRunnerCloneTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(tc.os.environ, {"CSTACK_GATE_BRANCH": ""})
        patch.start()
        self.addCleanup(patch.stop)

    CLONE = "/Users/runner/CortadOS/repos/CortadOS-Router"

    def run_main(self, git, read_index=None, issues=TRACKER_ONLY, today="2026-11-09"):
        out, err = io.StringIO(), io.StringIO()
        kwargs = {} if read_index is None else {"read_index": read_index}
        rc = tc.main(["--today", today], gh=fake_gh_factory(issues=issues), git=git, out=out, err=err, **kwargs)
        return rc, out.getvalue(), err.getvalue()

    def air_git(self, **kw):
        kw.setdefault("refs", AIR_REFS)
        kw.setdefault("merged", AIR_MERGED_LOCAL)
        kw.setdefault("remote_main_sha", REMOTE_SHA)
        kw.setdefault("merged_remote", AIR_MERGED_REMOTE)
        kw.setdefault("common_dir", self.CLONE + "/.git")
        return fake_git_factory(**kw)

    def no_index(self, path):
        self.assertEqual(path, "/Users/runner/CortadOS/index.jsonl")   # <clone>/../../index.jsonl
        return None

    def test_parse_branches_merges_against_local_main_or_origin_main(self):
        b = tc.parse_branches(AIR_REFS, AIR_MERGED_LOCAL, "main", remote_tip=REMOTE_SHA,
                              merged_remote_list=AIR_MERGED_REMOTE)
        self.assertEqual(b.merged, {"settled-1", "settled-2"})
        self.assertEqual(b.empty, {"origin-main-tip"})
        self.assertEqual(b.unmerged, {"handmade", TASK_BRANCH, "indexed-work", "other-clone-work"})
        self.assertEqual(b.base_refs, ["main", "origin/main"])
        # Without the remote ref the stale local main is the only base: exactly the behaviour before #174.
        old = tc.parse_branches(AIR_REFS, AIR_MERGED_LOCAL, "main")
        self.assertEqual(old.merged, set())
        self.assertEqual(old.empty, set())
        self.assertEqual(old.base_refs, ["main"])
        self.assertEqual(tc.parse_branches(REFS, MERGED, "main"), tc.parse_branches(REFS, MERGED, "main", None, ""))

    def test_air_scenario_settled_branches_are_not_drift_and_handmade_branch_still_is(self):
        rc, out, err = self.run_main(self.air_git(), read_index=self.no_index)
        self.assertEqual(rc, 1, out)
        body = out.split("(b)")[1].split("(c)")[0]
        for settled in ("settled-1", "settled-2", "origin-main-tip"):
            self.assertNotIn(settled, body)
        self.assertIn("    handmade\n", body)                   # the check stays real
        self.assertNotIn(TASK_BRANCH, body)                     # task/t… name: exempt
        self.assertIn("    indexed-work\n", body)               # no index on this machine: no exemption
        self.assertIn("    other-clone-work\n", body)
        self.assertEqual(err, "")

    def test_task_named_branch_only_is_clean(self):
        refs = f"main {MAIN_SHA}\n{TASK_BRANCH} {'4' * 40}\n"
        rc, out, _ = self.run_main(self.air_git(refs=refs, merged_remote="main\n"), read_index=self.no_index)
        self.assertEqual(rc, 0, out)
        self.assertIn("result: clean", out)
        self.assertIn("1 task branch exempt", out)

    def test_header_shows_base_refs_and_exempt_count(self):
        rc, out, _ = self.run_main(self.air_git(), read_index=lambda path: index_lines(self.CLONE))
        header = out.splitlines()[0]
        self.assertIn("4 unmerged / 2 merged / 1 empty local branches", header)
        self.assertIn("merged against main + origin/main", header)
        # task/t… name + indexed-work (+ settled-1, recorded as a deleted task's branch): never silently
        self.assertIn("3 task branches exempt (workspace index / task/t… names)", header)
        without_remote = self.run_main(fake_git, read_index=lambda path: None)[1].splitlines()[0]
        self.assertIn("merged against main only (no origin/main ref)", without_remote)
        self.assertIn("0 task branches exempt", without_remote)

    def test_index_record_for_this_clone_exempts_and_for_another_clone_does_not(self):
        rc, out, err = self.run_main(self.air_git(), read_index=lambda path: index_lines(self.CLONE))
        body = out.split("(b)")[1].split("(c)")[0]
        self.assertNotIn("indexed-work", body)
        self.assertIn("    other-clone-work\n", body)
        self.assertIn("    handmade\n", body)
        self.assertEqual(rc, 1)
        self.assertEqual(err, "")

    def test_index_is_located_from_the_git_common_dir_and_read_from_disk(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            clone = os.path.join(root, "repos", "CortadOS-Router")
            os.makedirs(os.path.join(clone, ".git"))
            with open(os.path.join(root, "index.jsonl"), "w", encoding="utf-8") as fh:
                fh.write(index_lines(clone))
            calls = []
            git = self.air_git(common_dir=os.path.join(clone, ".git"), calls=calls)
            rc, out, err = self.run_main(git)       # the default reader: the real file
            body = out.split("(b)")[1].split("(c)")[0]
            self.assertNotIn("indexed-work", body)
            self.assertIn("    other-clone-work\n", body)
            self.assertIn("3 task branches exempt", out)
            rev_parse = [c for c in calls if c[1] == "rev-parse"]
            self.assertEqual(len(rev_parse), 1, calls)
            self.assertIn("--git-common-dir", rev_parse[0])
            self.assertEqual(err, "")
            # Every git call stays read-only: list refs, list merged branches, resolve the common dir.
            self.assertEqual(sorted({c[1] for c in calls}), ["branch", "for-each-ref", "rev-parse"])

    def test_missing_index_means_no_exemption_without_a_warning(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            clone = os.path.join(root, "repos", "CortadOS-Router")
            rc, out, err = self.run_main(self.air_git(common_dir=os.path.join(clone, ".git")))
            self.assertIn("    indexed-work\n", out)
            self.assertIn("1 task branch exempt", out)      # only the task/t… name
            self.assertNotIn("warning", out + err)

    def test_unparsable_index_warns_and_exempts_nothing(self):
        for bad in ("not json\n", '{"branch": "indexed-work"}\n[1, 2]\n', '{"branch": "indexed-work", "repo_dir": 3}\n'):
            with self.subTest(bad=bad):
                rc, out, err = self.run_main(self.air_git(), read_index=lambda path: bad)
                self.assertEqual(rc, 1)
                self.assertIn("warning: workspace index", out)
                self.assertIn("    indexed-work\n", out)       # a bad index can only ADD findings
                self.assertIn("1 task branch exempt", out)
                self.assertNotIn("FAILED", err)

    def test_unreadable_index_warns_and_exempts_nothing(self):
        def reader(path):
            raise PermissionError(f"{path}: permission denied")
        rc, out, err = self.run_main(self.air_git(), read_index=reader)
        self.assertEqual(rc, 1)
        self.assertIn("warning: workspace index", out)
        self.assertIn("permission denied", out)
        self.assertIn("    indexed-work\n", out)

    def test_task_branch_name_pattern(self):
        self.assertTrue(tc.TASK_BRANCH_RE.fullmatch(TASK_BRANCH))
        for name in ("task/t2026120112535-a7c38422", "task/t20261201125354-A7C38422", "task/t20261201125354-a7c3842",
                     "t20261201125354-a7c38422", "tasks/t20261201125354-a7c38422", "task/t20261201125354-a7c38422x"):
            self.assertIsNone(tc.TASK_BRANCH_RE.fullmatch(name), name)

    def test_exempt_branch_named_by_an_open_issue_still_counts_for_finding_a(self):
        # (a) is about issues naming a merged branch and is unaffected by the exemption.
        issues = TRACKER_ONLY + [{"number": 7, "title": "t", "body": "Branch: `settled-1`"}]
        rc, out, _ = self.run_main(self.air_git(), read_index=lambda path: index_lines(self.CLONE), issues=issues)
        self.assertIn("#7 t — branch `settled-1`", out)


if __name__ == "__main__":
    unittest.main()
