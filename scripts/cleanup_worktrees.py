#!/usr/bin/env python3
"""Merged-worktree and scratch-file report for one clone (#59). DRY RUN unless --apply names one exact worktree.

    python3 -B scripts/cleanup_worktrees.py [--repo DIR] [--root DIR] [--verbose]
    python3 -B scripts/cleanup_worktrees.py --apply --worktree /abs/path --expect-head <full sha>

The dry run reads local refs and files only: no fetch, no write. `origin/main` is therefore as old as the last fetch.

A worktree is a CANDIDATE only when every check passes; anything unknown blocks:
  - registered, a real directory, not the main worktree, not locked, not the one this runs in;
  - not the task runner's: not under <root> and not in <root>/index.jsonl. workspaces.py owns those (archive cleanup,
    held = kept for the owner), and a live task's worktree looks exactly like a merged one. A bad index stops the run;
  - HEAD is an ancestor of origin/main. Merged into a local main only, or merely pushed, does not count;
  - no change, untracked file, ignored file (regenerable Python caches excepted), hidden file, submodule or nested .git;
  - no git operation in progress, no worktree-private ref, no commit that only this worktree's reflog reaches;
  - nothing changed in it for --min-age-days (7), and no process has its working directory inside it (lsof).

--apply fetches origin (a failed fetch stops), repeats every check between two identical snapshots, and then runs
`git worktree remove` without force on that one path. Branches are kept. Scratch files are only ever reported; this
script has no way to delete one. A process holding a file open from outside the directory is not detected, and a file
git ignores that is created in the moment between the last snapshot and git's own removal would be lost: run --apply
only on a worktree nobody uses.

Exit: 0 report printed / worktree removed, 1 --apply refused, 2 the check could not run. Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cortados_router import workspaces as ws  # noqa: E402  (the runner's own published-or-hold checks)

BASE = "refs/remotes/origin/main"
DEFAULT_ROOT = "~/CortadOS"
# A week: the runner deletes archived worktrees after 3 days, so a hand-made one idle for longer than that is not mid-use.
MIN_AGE_DAYS = 7.0
LSOF_TIMEOUT_S = 60
ASSESS_TIMEOUT_S = 60       # per worktree; past it the worktree is unknown and blocks
SCRATCH_SHOWN = 50
SHA_RE = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


class CleanupError(Exception):
    """The check could not run; nothing is reported as removable."""


@dataclass
class Worktree:
    path: str
    head: str = ""
    branch: str = ""
    locked: bool = False
    blockers: list = field(default_factory=list)      # (code, text)

    @property
    def codes(self) -> list:
        return [code for code, _ in self.blockers]

    @property
    def candidate(self) -> bool:
        return not self.blockers

    def block(self, code: str, text: str) -> None:
        self.blockers.append((code, text))


@dataclass
class Scan:
    base: str
    worktrees: list
    scratch: list


def _git(args, cwd) -> str:
    return ws._git(["--no-optional-locks", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd)


def list_worktrees(repo: str) -> list:
    """Every registered worktree; git lists the main one first."""
    found = []
    # -z: a path may hold a newline.
    for block in _git(["worktree", "list", "--porcelain", "-z"], repo).split("\0\0"):
        fields = dict((line.partition(" ")[0], line.partition(" ")[2]) for line in block.split("\0") if line)
        if "worktree" in fields:
            found.append(Worktree(fields["worktree"], fields.get("HEAD", ""), fields.get("branch", ""),
                                  "locked" in fields))
    if not found:
        raise CleanupError("git listed no worktree")
    return found


def runner_paths(root: str) -> set:
    """The worktree paths the task runner's index records, real paths. No index: none. A bad one stops the run."""
    path = os.path.join(root, "index.jsonl")
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().split("\n")
    except FileNotFoundError:
        return set()
    except (OSError, UnicodeDecodeError) as exc:
        raise CleanupError(f"{path} cannot be read: {type(exc).__name__}") from exc
    out = set()
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            rec = None
        if not isinstance(rec, dict) or not isinstance(rec.get("path"), (str, type(None))):
            raise CleanupError(f"{path} line {n} is malformed")
        if rec.get("path"):
            out.add(os.path.realpath(rec["path"]))
    return out


def process_cwds():
    """The working directory of every process lsof can see, or None when that is unknown."""
    try:
        p = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fn", "-w"], capture_output=True, text=True,
                           timeout=LSOF_TIMEOUT_S, errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return None
    found = {os.path.realpath(line[1:]) for line in p.stdout.splitlines() if line.startswith("n/")}
    # lsof exits 1 for trifles (a process that ended meanwhile), but a result without this process is not a listing.
    return found if os.path.realpath(os.getcwd()) in found else None


def inside(path: str, top: str) -> bool:
    path, top = os.path.realpath(path), os.path.realpath(top)
    return path == top or path.startswith(top.rstrip(os.sep) + os.sep)


def newest_change(path: str, gitdir: str, deadline) -> float:
    """The newest mtime or ctime in the worktree's files and its own git dir."""
    newest, errors = 0.0, []
    for top in (path, gitdir):
        for directory, _dirs, files in os.walk(top, onerror=errors.append):
            ws._check_deadline(deadline, "read the worktree's age")
            for name in [".", *files]:
                st = os.lstat(os.path.join(directory, name))
                newest = max(newest, st.st_mtime, st.st_ctime)
    if errors:
        raise ws.WorkspaceError(f"cannot be walked: {type(errors[0]).__name__}")
    return newest


def assess(w: Worktree, *, base: str, now: float, min_age_days: float, cwds) -> None:
    """Add every content blocker of a worktree whose directory exists."""
    deadline = time.monotonic() + ASSESS_TIMEOUT_S
    gitdir = _git(["rev-parse", "--absolute-git-dir"], w.path).strip()
    head = _git(["rev-parse", "--verify", "HEAD^{commit}"], w.path).strip()
    if head != w.head:
        w.block("changed", "its HEAD moved during the check")
    if _git(["rev-list", "--max-count=1", head, "--not", base], w.path).strip():
        w.block("not_merged", "HEAD is not in origin/main")
    if any(line.startswith("160000 ") for line in _git(["ls-files", "--stage"], w.path).splitlines()):
        w.block("submodule", "it has a submodule")
    flagged = _git(["ls-files", "-v"], w.path).splitlines()
    if any(line and (line[0].islower() or line[0] == "S") for line in flagged):
        w.block("hidden_files", "it has assume-unchanged or skip-worktree files")
    left = ws._leftovers(w.path, deadline)
    if left:
        w.block("files", ws._held_reason(left))
    operation = ws._operation_state(gitdir)
    if operation:
        w.block("operation", "a git operation is in progress: " + ", ".join(operation))
    private = ws._private_refs(w.path, gitdir, deadline)
    if private:                                       # stricter than the runner: even a published one goes with it
        w.block("private_refs", "worktree-private refs: " + ", ".join(sorted(private)[:5]))
    orig, logged = ws._recovery_candidates(w.path, gitdir, deadline)
    named = sorted({oid for oid in [orig, *logged] if oid})
    types = ws._object_types(w.path, named, deadline)
    commits = [oid for oid in named if types[oid][1] == "commit"]
    # Merged means origin/main here as well: another branch that reaches the commit today may be deleted tomorrow.
    lost = ws._not_reachable(w.path, commits, [base], deadline)
    if lost:
        w.block("reflog_only", f"{len(lost)} reflog/ORIG_HEAD commit(s) not in origin/main")
    if now - newest_change(w.path, gitdir, deadline) < min_age_days * 86400:
        w.block("recent", f"changed within {min_age_days:g} days")
    if cwds is None:
        w.block("in_use_unknown", "lsof gave no usable answer")
    elif any(inside(cwd, w.path) for cwd in cwds):
        w.block("in_use", "a process has its working directory in it")


def scratch_files(repo: str) -> list:
    out = _git(["status", "--porcelain=v1", "-z", "--untracked-files=all"], repo)
    return [entry[3:] for entry in out.split("\0") if entry.startswith("?? ")]


def base_commit(repo: str) -> str:
    # Reuse the workspace owner's history-integrity check. Both our git calls and
    # its recovery helpers must see real ancestry, not replacement objects/grafts.
    common = _git(["rev-parse", "--git-common-dir"], repo).strip()
    common = os.path.realpath(os.path.join(repo, common))
    problem = ws._replace_problem(common, common)
    if problem:
        raise CleanupError(problem)
    try:
        return _git(["rev-parse", "--verify", "--quiet", BASE + "^{commit}"], repo).strip()
    except ws.WorkspaceError as exc:
        raise CleanupError("there is no origin/main, so nothing can be proven merged") from exc


def scan(repo: str, *, root: str = DEFAULT_ROOT, current=None, now=None, min_age_days: float = MIN_AGE_DAYS,
         cwds=process_cwds, only=None) -> Scan:
    """Assess every worktree of the clone at `repo` (or only the one at path `only`). Reads only."""
    now = time.time() if now is None else now
    root = os.path.realpath(os.path.expanduser(root))
    current = os.path.realpath(current or os.getcwd())
    base, managed, trees = base_commit(repo), runner_paths(root), list_worktrees(repo)
    scratch = scratch_files(trees[0].path) if only is None else []
    used = cwds()
    for i, w in enumerate(trees):
        if only is not None and w.path != only:
            continue
        real = os.path.realpath(w.path)
        if i == 0:
            w.block("main_worktree", "the clone's main worktree")
        if inside(current, w.path):
            w.block("current_worktree", "this command runs in it")
        if inside(w.path, root) or real in managed:
            w.block("runner_managed", "the task runner owns it")
        if w.locked:
            w.block("locked", "locked")
        if w.blockers:
            continue                                  # never opened: a live task's worktree is not even read
        if os.path.islink(w.path) or not os.path.isdir(w.path):
            w.block("missing", "its directory is missing or a symlink (registry entry left alone)")
            continue
        try:
            assess(w, base=base, now=now, min_age_days=min_age_days, cwds=used)
        except (ws.WorkspaceError, OSError) as exc:
            w.block("unknown", f"could not be assessed: {exc}")
    return Scan(base, trees if only is None else [w for w in trees if w.path == only], scratch)


def report(result: Scan, verbose: bool) -> None:
    print(f"DRY RUN: nothing was changed. origin/main = {result.base[:12]} as last fetched.")
    good = [w for w in result.worktrees if w.candidate]
    print(f"worktrees: {len(result.worktrees)}, candidates: {len(good)}")
    for w in good:
        print(f"  CANDIDATE {w.path}  HEAD {w.head}  {w.branch or 'detached'}")
    counts = {}
    for w in result.worktrees:
        for code in w.codes:
            counts[code] = counts.get(code, 0) + 1
    print("blocked by: " + (", ".join(f"{c} {n}" for c, n in sorted(counts.items())) or "nothing"))
    for w in result.worktrees:
        if w.blockers and (verbose or "runner_managed" not in w.codes):
            print(f"  kept {w.path}: " + "; ".join(text for _, text in w.blockers))
    print(f"untracked files in the main worktree (report only, never deleted): {len(result.scratch)}")
    for name in result.scratch[:SCRATCH_SHOWN]:
        print(f"  {name!r}")
    if len(result.scratch) > SCRATCH_SHOWN:
        print(f"  (+{len(result.scratch) - SCRATCH_SHOWN} more)")


def apply(repo: str, path: str, head: str, **kw) -> int:
    ws._git(["fetch", "--no-tags", "origin", "+refs/heads/main:" + BASE], cwd=repo, timeout=ws.FETCH_TIMEOUT_S)

    def refused():
        found = scan(repo, only=path, **kw).worktrees
        if not found:
            return "not a registered worktree path, exactly as `git worktree list` prints it"
        w = found[0]
        if w.blockers:
            return "; ".join(text for _, text in w.blockers)
        return None if w.head == head else f"its HEAD is {w.head}, not the expected one"

    why = refused()
    if why is None:
        before = ws._snapshot(path)
        why = refused()
        if why is None and ws._snapshot(path) != before:
            why = "it changed during the checks"
    if why is not None:
        print(f"REFUSED {path}: {why}", file=sys.stderr)
        return 1
    ws._git(["-c", "core.hooksPath=/dev/null", "worktree", "remove", "--", path], cwd=repo)
    print(f"removed worktree {path} (HEAD {head}); its branch, if any, is kept")
    return 0


def main(argv=None, *, now=None, cwds=process_cwds) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--repo", default=".", help="the clone, or any of its worktrees (default: here)")
    p.add_argument("--root", default=DEFAULT_ROOT, help="the task runner's root; everything under it is kept")
    p.add_argument("--min-age-days", type=float, default=MIN_AGE_DAYS)
    p.add_argument("--verbose", action="store_true", help="also list the task runner's worktrees")
    p.add_argument("--apply", action="store_true", help="remove the one worktree named below")
    p.add_argument("--worktree", help="with --apply: its absolute path")
    p.add_argument("--expect-head", help="with --apply: the full commit id the dry run printed")
    args = p.parse_args(argv)
    if args.apply != bool(args.worktree) or args.apply != bool(args.expect_head):
        p.error("--apply, --worktree and --expect-head go together")
    if args.expect_head and not SHA_RE.fullmatch(args.expect_head):
        p.error("--expect-head takes a full commit id")
    if not args.min_age_days >= 1:
        p.error("--min-age-days must be at least 1")
    kw = {"root": args.root, "now": now, "min_age_days": args.min_age_days, "cwds": cwds}
    try:
        repo = os.path.realpath(args.repo)
        if args.apply:
            return apply(list_worktrees(repo)[0].path, args.worktree, args.expect_head, **kw)
        report(scan(repo, **kw), args.verbose)
        return 0
    except (CleanupError, ws.WorkspaceError, OSError) as exc:
        print(f"cleanup check FAILED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
