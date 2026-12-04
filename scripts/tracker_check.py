#!/usr/bin/env python3
"""Tracker drift check: compares the GitHub issues with the local branches and the tracker's Live status date.

Reads only. Uses `gh` (read-only subcommands) and `git` (local refs) and reports:
  (a) open issues whose named branch ("Branch: `name`" in the body) is already merged to main,
  (b) local branches with unmerged commits that no open issue mentions,
  (c) the age in days of the "Live status — updated YYYY-MM-DD" line of the tracker issue, with a warning past
      MAX_LIVE_STATUS_AGE_DAYS (reason: the tracker went stale for five days in November 2026 while pause notes and
      memory carried their own lists).

Merged means on GitHub main (#174): when the remote-tracking ref refs/remotes/origin/<main> exists, a branch counts as
merged when it is an ancestor of EITHER the local <main> or origin/<main>, and "empty" when it sits at the tip of
either; without that ref only the local <main> is used, as before. Reason: a task runner's shared clone never moves
its local main (worktrees are made from origin/HEAD), and an owner's checkout may be ahead of or behind GitHub. No
fetch is made: the check reads local refs only. Task-runner branches are exempt from (b) and reported as a count in
the header, never silently: a branch named task/t<14 digits>-<8 hex> (a task that named no branch), and a branch
recorded in the clone's workspace index, <clone>/../../index.jsonl (cortados_router/workspaces.py), by a record whose
`repo_dir` is this clone, in any state (active: a running worker's own branch; archived/held/deleted: settled task
work, tracked by its task record and its orchestrator, not by an issue). No index (an owner's machine) means no
exemption; an unreadable or malformed index prints a warning and exempts nothing (that direction can only add
findings, never a false clean).

With non-empty CSTACK_GATE_BRANCH, (b) checks only that branch; (a) and (c) are non-blocking warnings because
global tracker drift is not the worker's doing (#184). Empty/unset keeps the global check (including detached HEAD).
Read/parse failures still fail closed. Bare branch mentions may end with prose punctuation: comma, semicolon,
period, closing parenthesis or colon; punctuation inside a longer name is not a delimiter.

Exit codes: 0 clean (or only global warnings in gate mode), 1 drift found, 2 the check itself failed (gh or git unavailable, auth missing, unparsable
output). A failure never prints a clean result, so a caller gating a merge on this script cannot mistake a broken
check for a passing one. Stdlib only. Run: `python3 -B scripts/tracker_check.py` (add `--today YYYY-MM-DD` to pin the
date, `--repo`, `--tracker`, `--main`).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Callable

DEFAULT_REPO = "4list233/CortadOS-Router"
DEFAULT_TRACKER = 60
DEFAULT_MAIN = "main"
REMOTE = "origin"
# The branch a task that named none works on: workspaces.TASK_BRANCH_PREFIX + a task id (child_tasks.TASK_ID_RE).
# Repeated here so this script stands alone; always used with fullmatch.
TASK_BRANCH_RE = re.compile(r"task/t\d{14}-[0-9a-f]{8}")
# The task runner's workspace index, one JSON line per task, two levels above the clone (<root>/repos/<name>).
INDEX_NAME = "index.jsonl"
# Two days: a session pauses at most daily, so a date older than that means a pause happened without an update.
MAX_LIVE_STATUS_AGE_DAYS = 2
# gh's page cap for `issue list`; the repo had 85 issues on 2026-11-08, so one page is enough and more would hide
# a silent truncation behind a clean result. The check fails loudly when the page is full (see fetch_open_issues).
ISSUE_PAGE = 200

Runner = Callable[[list[str]], str]
# Returns the workspace index's text, or None when there is no index at that path; may raise OSError.
IndexReader = Callable[[str], "str | None"]


class CheckError(Exception):
    """The check could not run; the caller exits 2 and reports nothing as clean."""


@dataclass
class Issue:
    number: int
    title: str
    body: str

    @property
    def branch(self) -> str | None:
        return parse_branch(self.body)


@dataclass
class Branches:
    """Local branches by state relative to the base refs (local main, and origin/main when that ref exists).
    `empty` are branches at a base's tip: refs cannot distinguish a fresh worktree from fast-forwarded work. Named
    open issues therefore report these conservatively as merged; unnamed ones produce no finding. `exempt` are the
    task-runner branches (#174) that finding (b) skips; `warnings` are printed, never swallowed."""

    merged: set[str] = field(default_factory=set)
    unmerged: set[str] = field(default_factory=set)
    empty: set[str] = field(default_factory=set)
    exempt: set[str] = field(default_factory=set)
    base_refs: list[str] = field(default_factory=lambda: [DEFAULT_MAIN])
    warnings: list[str] = field(default_factory=list)


@dataclass
class Report:
    merged_but_open: list[tuple[int, str, str]]  # (issue number, title, branch)
    orphan_branches: list[str]
    live_status_date: dt.date | None
    live_status_age_days: int | None
    gate_branch: str | None = None

    @property
    def stale(self) -> bool:
        return self.live_status_age_days is None or self.live_status_age_days > MAX_LIVE_STATUS_AGE_DAYS

    @property
    def clean(self) -> bool:
        return not self.orphan_branches and (bool(self.gate_branch) or (not self.merged_but_open and not self.stale))

    def lines(self) -> list[str]:
        out = ["(a) open issues whose branch is merged to main:"]
        out += [f"    #{n} {title} — branch `{b}`" for n, title, b in self.merged_but_open] or ["    none"]
        out.append("(b) local unmerged branches no open issue mentions:")
        out += [f"    {b}" for b in self.orphan_branches] or ["    none"]
        if self.live_status_date is None:
            out.append("(c) Live status date: NOT FOUND in the tracker body (expected 'Live status — updated YYYY-MM-DD')")
        else:
            flag = "  WARNING: older than %d days" % MAX_LIVE_STATUS_AGE_DAYS if self.stale else ""
            out.append(f"(c) Live status dated {self.live_status_date.isoformat()}, {self.live_status_age_days} day(s) old{flag}")
        if self.gate_branch:
            out.insert(0, f"gate branch: {self.gate_branch} (only this branch gates finding (b))")
            if self.merged_but_open:
                out.append("WARNING (a): merged open issues are outside the worker's responsibility")
            if self.stale:
                out.append("WARNING (c): tracker freshness is outside the worker's responsibility")
        out.append("result: clean" if self.clean else "result: drift found")
        return out


# ---- parsing (pure; tested with fakes) ----

_BRANCH_LINE = re.compile(r"^\s*Branch:\s*`([^`\s]+)`", re.MULTILINE)
# The dash between "status" and "updated" has been an em dash, an en dash or a hyphen; accept any run of them.
_LIVE_DATE = re.compile(r"Live status\s*[-–—]+\s*updated\s+(\d{4}-\d{2}-\d{2})")


def parse_branch(body: str) -> str | None:
    """The branch an issue names with a `Branch: \\`name\\`` line; None when there is none."""
    m = _BRANCH_LINE.search(body or "")
    return m.group(1) if m else None


def parse_live_status_date(body: str) -> dt.date | None:
    m = _LIVE_DATE.search(body or "")
    if not m:
        return None
    try:
        return dt.date.fromisoformat(m.group(1))
    except ValueError as exc:
        raise CheckError(f"Live status date {m.group(1)!r} is not a calendar date: {exc}") from exc


# Split only on characters forbidden anywhere in a Git ref (git check-ref-format).
# Remaining characters may continue a name; mentions() also accepts trailing prose punctuation.
_BRANCH_TOKEN_SEPARATOR = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]+")


def mentions(text: str, branch: str) -> bool:
    """Match complete ref-name tokens, or an explicitly backtick-delimited name."""
    # Trailing prose punctuation counts as a delimiter (#184), but punctuation
    # inside a longer ref must not hide an orphan (foo,bar does not mention foo).
    # Check exact tokens first so punctuation-bearing refs still match themselves.
    for token in _BRANCH_TOKEN_SEPARATOR.split(text or ""):
        if token == branch or token.rstrip(",;.)") == branch:
            return True
        quoted = re.fullmatch(r"`([^`]+)`[.,;!)]*", token)
        if quoted and quoted.group(1) == branch:
            return True
    return False


def parse_issue_list(raw: str) -> list[Issue]:
    try:
        rows = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CheckError(f"gh issue list returned non-JSON output: {exc}") from exc
    if not isinstance(rows, list):
        raise CheckError("gh issue list returned JSON that is not a list")
    issues = []
    for row in rows:
        try:
            issues.append(Issue(int(row["number"]), str(row.get("title") or ""), str(row.get("body") or "")))
        except (KeyError, TypeError, ValueError) as exc:
            raise CheckError(f"gh issue list row missing fields: {row!r} ({exc})") from exc
    return issues


def parse_remote_tip(raw: str, main: str) -> str | None:
    """`raw` is `git for-each-ref --format='%(refname) %(objectname)' refs/remotes/origin/<main>`: one line when the
    remote-tracking ref exists, nothing when it does not (a clone with no remote, or one never fetched)."""
    lines = [line for line in raw.splitlines() if line.strip()]
    if not lines:
        return None
    parts = lines[0].split()
    if len(lines) != 1 or len(parts) != 2 or parts[0] != f"refs/remotes/{REMOTE}/{main}":
        raise CheckError(f"unexpected git for-each-ref output for refs/remotes/{REMOTE}/{main}: {raw!r}")
    return parts[1]


def parse_branches(refs: str, merged_list: str, main: str, remote_tip: str | None = None,
                   merged_remote_list: str = "") -> Branches:
    """`refs` is `git for-each-ref --format='%(refname:short) %(objectname)' refs/heads`; `merged_list` is
    `git branch --format=%(refname:short) --merged <main>`. With `remote_tip` (origin/<main>'s object id, #174),
    `merged_remote_list` is the same listing for `--merged origin/<main>`, and a branch is merged (or empty) when it
    is so against either base."""
    tips: dict[str, str] = {}
    for line in refs.splitlines():
        parts = line.split()
        if len(parts) != 2:
            raise CheckError(f"unexpected git for-each-ref line: {line!r}")
        tips[parts[0]] = parts[1]
    if main not in tips:
        raise CheckError(f"branch {main!r} not found among local refs")
    merged = {b.strip() for b in merged_list.splitlines() if b.strip()}
    base_tips = {tips[main]}
    out = Branches(base_refs=[main])
    if remote_tip is not None:
        merged |= {b.strip() for b in merged_remote_list.splitlines() if b.strip()}
        base_tips.add(remote_tip)
        out.base_refs.append(f"{REMOTE}/{main}")
    for name, sha in tips.items():
        if name == main:
            continue
        if sha in base_tips:
            out.empty.add(name)
        elif name in merged:
            out.merged.add(name)
        else:
            out.unmerged.add(name)
    return out


def classify_task_branches(names: set[str], index_text: str | None, clone_dir: str) -> tuple[set[str], list[str]]:
    """The task-runner branches among `names` (#174): task/t… names, plus branches the workspace index records for
    this clone (`repo_dir` realpath equal to `clone_dir`'s, any state). `index_text` None means no index: only the
    names count. A malformed index exempts nothing through the index and returns a warning: wrongly exempting
    nothing can only add findings to (b), never hide one, so the check stays safe to gate on."""
    exempt = {name for name in names if TASK_BRANCH_RE.fullmatch(name)}
    if index_text is None:
        return exempt, []
    recorded: set[str] = set()
    want = os.path.realpath(clone_dir)
    for lineno, line in enumerate(index_text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            return exempt, [_malformed(lineno, str(exc))]
        if not isinstance(rec, dict):
            return exempt, [_malformed(lineno, f"not a task record: {line.strip()[:80]!r}")]
        repo_dir, branch = rec.get("repo_dir"), rec.get("branch")
        if not isinstance(repo_dir, (str, type(None))) or not isinstance(branch, (str, type(None))):
            return exempt, [_malformed(lineno, f"repo_dir/branch are not strings: {line.strip()[:80]!r}")]
        if repo_dir and branch and os.path.realpath(repo_dir) == want:
            recorded.add(branch)
    return exempt | (recorded & names), []


def _malformed(lineno: int, why: str) -> str:
    return f"warning: workspace index line {lineno} is malformed ({why}); no branch is exempt through the index"


def build_report(issues: list[Issue], branches: Branches, tracker_body: str, today: dt.date,
                 gate_branch: str | None = None) -> Report:
    merged_but_open = sorted(
        (i.number, i.title, i.branch) for i in issues
        if i.branch and i.branch in (branches.merged | branches.empty)
    )
    corpus = [f"{i.title}\n{i.body}" for i in issues]
    orphans = sorted(b for b in branches.unmerged - branches.exempt
                     if (not gate_branch or b == gate_branch) and not any(mentions(text, b) for text in corpus))
    live = parse_live_status_date(tracker_body)
    age = (today - live).days if live else None
    # A future date cannot establish freshness (bad tracker data or a bad clock).
    if age is not None and age < 0:
        raise CheckError(f"Live status date {live.isoformat()} is in the future relative to {today.isoformat()}")
    return Report(merged_but_open, orphans, live, age, gate_branch)


# ---- runners (subprocess; replaced by fakes in tests) ----

def run(cmd: list[str]) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except FileNotFoundError as exc:
        raise CheckError(f"{cmd[0]} is not installed or not on PATH: {exc}") from exc
    except OSError as exc:
        raise CheckError(f"{cmd[0]} could not be executed: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CheckError(f"{' '.join(cmd)} timed out after 60 s") from exc
    if proc.returncode != 0:
        raise CheckError(f"{' '.join(cmd)} failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def fetch_open_issues(gh: Runner, repo: str) -> list[Issue]:
    raw = gh(["gh", "issue", "list", "--repo", repo, "--state", "open", "--limit", str(ISSUE_PAGE),
              "--json", "number,title,body"])
    issues = parse_issue_list(raw)
    if len(issues) >= ISSUE_PAGE:
        raise CheckError(f"gh returned {len(issues)} open issues, the page cap; raise ISSUE_PAGE before trusting (b)")
    return issues


def fetch_tracker_body(gh: Runner, repo: str, tracker: int) -> str:
    raw = gh(["gh", "issue", "view", str(tracker), "--repo", repo, "--json", "body"])
    try:
        body = json.loads(raw)["body"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise CheckError(f"gh issue view {tracker} returned no body: {exc}") from exc
    return body or ""


def read_index_file(path: str) -> str | None:
    """The default IndexReader: the file's text, None when nothing is there. Other errors propagate as OSError."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except (FileNotFoundError, NotADirectoryError):
        return None


def git_common_dir(git: Runner) -> str:
    """The clone's admin dir (`<clone>/.git`, shared by all its worktrees), absolute. `--path-format=absolute` needs
    git 2.31; older gits get the plain form, which is relative to the current directory."""
    try:
        return git(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]).strip()
    except CheckError:
        return os.path.abspath(git(["git", "rev-parse", "--git-common-dir"]).strip())


def clone_dir_for(common_dir: str) -> str:
    """The clone a worktree belongs to: the parent of its admin dir (`<clone>/.git`)."""
    return os.path.dirname(os.path.normpath(common_dir))


def index_path_for(clone_dir: str) -> str:
    """<root>/index.jsonl for a clone at <root>/repos/<name> (workspaces.py's layout)."""
    return os.path.normpath(os.path.join(clone_dir, os.pardir, os.pardir, INDEX_NAME))


def fetch_branches(git: Runner, main: str, read_index: IndexReader = read_index_file) -> Branches:
    refs = git(["git", "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads"])
    merged = git(["git", "branch", "--format=%(refname:short)", "--merged", main])
    remote_ref = f"refs/remotes/{REMOTE}/{main}"
    remote_tip = parse_remote_tip(git(["git", "for-each-ref", "--format=%(refname) %(objectname)", remote_ref]), main)
    merged_remote = ""
    if remote_tip is not None:
        merged_remote = git(["git", "branch", "--format=%(refname:short)", "--merged", f"{REMOTE}/{main}"])
    branches = parse_branches(refs, merged, main, remote_tip, merged_remote)
    clone_dir = clone_dir_for(git_common_dir(git))
    index_path = index_path_for(clone_dir)
    try:
        index_text = read_index(index_path)
    except OSError as exc:
        index_text = None
        branches.warnings.append(f"warning: workspace index {index_path} could not be read ({exc}); "
                                 f"no branch is exempt through the index")
    names = branches.merged | branches.unmerged | branches.empty
    exempt, warnings = classify_task_branches(names, index_text, clone_dir)
    branches.exempt = exempt
    branches.warnings += [f"{w} ({index_path})" for w in warnings]
    return branches


def main(argv: list[str] | None = None, gh: Runner = run, git: Runner = run, out=sys.stdout, err=sys.stderr,
         read_index: IndexReader = read_index_file) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--repo", default=DEFAULT_REPO)
    p.add_argument("--tracker", type=int, default=DEFAULT_TRACKER, help="tracker issue number")
    p.add_argument("--main", default=DEFAULT_MAIN, help="name of the main branch")
    p.add_argument("--today", default=None, help="YYYY-MM-DD; defaults to the local date")
    args = p.parse_args(argv)
    try:
        today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
        issues = fetch_open_issues(gh, args.repo)
        tracker_body = fetch_tracker_body(gh, args.repo, args.tracker)
        branches = fetch_branches(git, args.main, read_index)
        report = build_report(issues, branches, tracker_body, today, os.environ.get("CSTACK_GATE_BRANCH") or None)
    except (CheckError, ValueError) as exc:
        print(f"tracker check FAILED: {exc}", file=err)
        return 2
    for warning in branches.warnings:
        print(warning, file=out)
    bases = (" + ".join(branches.base_refs) if len(branches.base_refs) > 1
             else f"{branches.base_refs[0]} only (no {REMOTE}/{args.main} ref)")
    n_exempt = len(branches.exempt)
    print(f"tracker check — {args.repo} #{args.tracker}, {len(issues)} open issues, "
          f"{len(branches.unmerged)} unmerged / {len(branches.merged)} merged / {len(branches.empty)} empty local branches "
          f"(merged against {bases}), {n_exempt} task branch{'es' if n_exempt != 1 else ''} exempt "
          f"(workspace index / task/t… names)",
          file=out)
    for line in report.lines():
        print(line, file=out)
    return 0 if report.clean else 1


if __name__ == "__main__":
    sys.exit(main())
