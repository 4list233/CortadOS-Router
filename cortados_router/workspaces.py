"""Task workspaces on an execution host (owner decision 2026-11-08, issues #86/#89; layout: ~/CortadOS/README.md there).

  <root>/repos/<name>      one clone per repository; every task worktree branches from it
  <root>/active/<task_id>  the task's working folder while it runs: a git worktree, or a plain folder (no repo)
  <root>/archive/<task_id> finished and pushed (or no repository): HEAD detached at its commit so the branch is free
                           for the next task; deleted by cleanup_archive() after ARCHIVE_AGE_S
  <root>/held/<task_id>    finished with unpushed work (any file not proven published, regenerable caches aside; see
                           CACHE_DIR_NAMES): keeps its branch checked out (a new task on that branch is refused);
                           never deleted from; `held_paths` names what held it. A cleanup run moves one to archive/
                           once the whole settle proof holds for it and nothing uses it (_release_held, #100)
  <root>/index.jsonl       one line per task (rewritten in place under index.lock, never appended twice for a task)

Only archive/ is ever deleted from, only entries named like a task id, only regular directories directly inside it
(never a symlink, never through one), only with an index record saying `archived` long enough ago. A worktree is
deleted from a quarantine: renamed first to archive/.deleting-<task_id>-<nonce>, re-assessed there in full, and only
then deleted (_cleanup_entry; a leftover from a crash is re-assessed the same way, never deleted by its name alone). held/, repos/,
services/ and everything else are never deleted from: cleanup_archive() refuses them by construction, not by convention.

"Published" covers what deleting a worktree would lose and nothing else: its files, its HEAD, and its worktree-private
refs (refs/worktree/*, refs/bisect/*, refs/rewritten/*, and a stopped operation's MERGE_HEAD etc. in its own git dir:
PRIVATE_REF_PREFIXES, PRIVATE_PSEUDOREFS), each of which must be reachable from a remote-tracking ref, or it is held.
A stopped merge's or rebase's autostash (MERGE_AUTOSTASH, rebase-merge/autostash, rebase-apply/autostash) is never on
a remote, so it always holds (`unpushed_autostash`). Any in-progress git operation holds outright, whatever it names
(`unpushed_operation_state`, review 8): rebase-merge/, rebase-apply/, MERGE_HEAD, CHERRY_PICK_HEAD, REVERT_HEAD,
REBASE_HEAD, sequencer/, BISECT_* (BISECT_LOG...), NOTES_MERGE_* in the worktree's own git dir (OPERATION_STATE_*;
AUTO_MERGE is reported with them), matched in any letter case (review 9: macOS's usual case-insensitive filesystem lets git
read Rebase-Apply/ as rebase-apply/). Its files are not parsed: seven review rounds each found a todo, label, short-id or
reset/merge form the parser missed, and round 7 lost an unpublished commit to one (`reset <id>` before `label <id>`).
A task ending mid-operation is rare, a false hold costs only a kept folder, a false archive loses work. Branches,
tags and the stash belong to the clone, are shared by every task's worktree and survive the deletion: they neither
hold a worktree nor count as a change in it (#102).
ORIG_HEAD and the worktree's own reflogs do not hold (every reset, amend, rebase or pull writes them, #102), but
before a worktree is archived, and again before the cleanup deletes it, every commit only they reach gets a recovery
ref in the clone, refs/cortados-recovery/<YYYYMMDD>/<task_id>/orig-head or .../reflog-<n>, <YYYYMMDD> the UTC day
it was created (preserve_recovery_refs); if one cannot be written the worktree is held (`recovery_refs_failed`).
Only a MISSING state file is absent (review 5, P1 #2): ORIG_HEAD, a reflog or an autostash that exists but cannot be
read, is not a regular file, is malformed (an ORIG_HEAD that is not one object id) or is past a size cap, and a git
dir that cannot be listed (so no operation state can be ruled out), hold the worktree (`unreadable_git_state`,
StateUnreadableError).
Recovery refs expire 30 days after they were created (owner, 2026-11-14; RECOVERY_REF_RETENTION_S): the daily
cleanup deletes them (expire_recovery_refs), counted from the end of the creation day, each with `git update-ref -d`
at the value it was read with, so one that moved is kept; nothing outside refs/cortados-recovery/ is touched. Refs
are never dereferenced (review 5, P1 #1): they are listed with their symref target, a symbolic ref in the namespace is
reported and left alone (never followed, renamed or deleted), and every write passes --no-deref. An
undated ref from the first layout (refs/cortados-recovery/<task_id>/...) is dated today on first sight and so kept
30 days from then. FETCH_HEAD names fetched commits, not local work, and is not checked.

Known limit (review 5): a clone with the reftable ref backend (extensions.refStorage=reftable) keeps ORIG_HEAD's and
the reflogs' data where _recovery_candidates cannot read them, so EVERY worktree of such a clone is held
(`unreadable_git_state`) and none is ever archived: safe (nothing is deleted), but noisy. Managed clones get git's default
backend, which is files unless the host's git config sets init.defaultRefFormat=reftable.

Known limit, accepted by the owner (2026-11-14, review 3 P1 #1): the quarantine stops writers that reach the tree by
its path, not one that already holds a descriptor inside it (an open file or directory, a current directory). Such a
process can still write between the last re-assessment and the deletion, and that write is deleted. No file-system
lock can exclude a descriptor opened before it, and the case needs a process that left the task's process group
(confirmed gone at settle) and kept a descriptor into a clean, pushed archive for ARCHIVE_AGE_S (three days).

<root>/cleanup.lock serializes the cleanup's reassess-through-delete section with every move of a worktree between the
layout directories: settle()'s move out of active/ and a task start that frees a legacy archived worktree. The cleanup's
run budget (CLEANUP_MAX_SECONDS) bounds how long it holds the lock, because every git call it makes gets the time left
as its timeout; a start or a settle waits for the lock at most CLEANUP_LOCK_WAIT_S. A start is then refused with a
retryable reason; a settle leaves the folder in active/ marked `settle_deferred`, and the next cleanup settles it (#93).
An assessment that times out is an unknown: nothing is deleted or moved on it.

Lock order (#93): repos/.<name>.lock -> cleanup.lock -> index.lock, never the reverse. A start holds its clone's lock
and may then take cleanup.lock (bounded); the cleanup and settle() take cleanup.lock and never a clone lock; index.lock
is a leaf. settle() takes cleanup.lock rather than the clone lock because the cleanup would otherwise need the clone
lock inside cleanup.lock, the reverse of a start's order.

Worktree admin dirs (<clone>/.git/worktrees/<id>: the worktree's HEAD, index and reflogs; HEAD and index keep an
unpublished detached commit reachable) are never pruned globally (#93). `git worktree prune` drops EVERY entry whose path is
missing, and a moved but not yet repaired worktree looks exactly like that, so this module never runs it. Instead:
  - the cleanup removes only the admin dir of the worktree it deletes, resolved from that worktree's own .git file and
    checked to be inside the clone and to name the deleted path, through no-follow descriptors;
  - every managed clone has gc.worktreePruneExpire=never and runs no automatic gc or maintenance at all (gc.auto=0,
    gc.autoDetach=false, maintenance.auto=false; set on clone, checked on every prepare, settle and cleanup; every fetch
    also passes -c gc.auto=0 -c maintenance.auto=false). Even with an expiry of never, gc's `git worktree prune` drops
    every registry entry whose backlink duplicates another's (a registry_conflict leaves exactly that), so no gc may run
    unasked (#93 round 4). An explicit `git gc` by a person is outside this module: fix a registry_conflict first;
  - every move (settle's, the cleanup's move to held/) is a rename followed by `git worktree repair` of the new path
    under its own fixed cap; a failed repair is recorded (`repair_error`), never rolled back;
  - every cleanup, and every start that finds cleanup.lock free, repairs the registry entry of any worktree under
    active/, archive/ or held/ whose admin dir names another path, under a deadline and with a per-entry backoff
    recorded in index.jsonl, unless the path it names is an existing worktree whose .git names the admin dir back:
    then the admin dir belongs to that worktree, the entry is a conflict (reported, `registry_conflict`), and
    nothing is rewritten. A deletion likewise refuses an admin dir that any other existing worktree names.
A registry entry at a stale path is therefore never destructive: it only waits for the next repair.

Stdlib only. git runs as a subprocess with GIT_TERMINAL_PROMPT=0 (an unauthenticated clone fails instead of hanging).
"""
from __future__ import annotations

import calendar
import fcntl
import json
import os
import re
import stat
import subprocess
import tempfile
import time

ARCHIVE_AGE_S = 3 * 24 * 3600       # owner decision 2026-11-08: archived (pushed) work is kept three days, then deleted
TASK_ID_RE = re.compile(r"t\d{14}-[0-9a-f]{8}")     # child_tasks.TASK_ID_RE; repeated here so this module stands alone
# A clone directory name under repos/: from the URL's last path segment. Dots, dashes and underscores as git hosts
# allow; no leading dot or dash (hidden dirs, option-looking names); 64 is plenty for any repository name.
REPO_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# git check-ref-format, the subset we accept: no control chars/space/~^:?*[\ , no "..", no "@{", no leading "-" or "/",
# no trailing "/", ".lock" or "."; 128 chars is our bound (a branch name longer than that is pasted text, not a name).
BRANCH_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,127}")
TASK_BRANCH_PREFIX = "task/"        # a task that names no branch works on task/<task_id>, never on the default branch
# Timeouts (seconds). A clone over the tailnet of a large repository takes minutes; past these it is stuck, not slow.
CLONE_TIMEOUT_S = 900
FETCH_TIMEOUT_S = 300
GIT_TIMEOUT_S = 60                  # local operations: worktree add/move/remove, status, rev-list
CLEANUP_MAX_DELETIONS = 100          # daily cleanup stays bounded even after a long outage
# The cleanup's whole-run budget. It is checked between entries and, since #93, carried into every git call an entry
# makes (each call gets min(its own cap, time left)), so one hung fetch cannot hold cleanup.lock past the budget.
CLEANUP_MAX_SECONDS = 300            # held moves and failures consume this budget too
# How long a task start waits for cleanup.lock before it is refused (#93). A cleanup entry normally holds the lock for
# one fetch plus a few local commands (seconds); 60 s covers a slow one, while a start that waited the full cleanup
# budget (300 s) would already have failed its caller's expectations. The refusal is retryable, never a bypass.
CLEANUP_LOCK_WAIT_S = 60
# settle() waits as long as a start for the lock (a cleanup entry is seconds); past it the move is deferred, not lost.
SETTLE_LOCK_WAIT_S = CLEANUP_LOCK_WAIT_S
CLEANUP_LOCK_POLL_S = 0.1            # between non-blocking flock attempts: no spin, and at most 0.1 s added after release
GIT = "git"                          # resolved on PATH at call time (the execution host's PATH is set by its entry)
SUBDIRS = ("repos", "active", "archive", "held")
# A registry repair that failed is retried after 1 h, doubling per consecutive failure up to a week (#93 round 3): the
# daily cleanup still retries a transient failure the next day, and a persistently hanging entry costs one capped
# attempt per backoff period instead of the front of every run's budget.
REPAIR_BACKOFF_BASE_S = 3600
REPAIR_BACKOFF_MAX_S = 7 * 24 * 3600
# Ignored content that may be archived (and so deleted with the archive after ARCHIVE_AGE_S) without being published.
# Only regenerable tool caches: deleting them loses nothing a rerun does not rebuild. Every other ignored file is owner
# data (this repo's own s1/data/ holds S1 training data and is git-ignored), so it still holds the workspace. Empty
# ignored directories hold nothing and never block (2026-11-13: five pushed worktrees were held for an empty
# s1/data/outcome/journals/ that a test left behind).
CACHE_DIR_NAMES = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
CACHE_FILE_SUFFIXES = (".pyc", ".pyo")
IGNORED_WALK_MAX = 20000            # entries walked per assessment; past it the content is unknown, so it holds
HELD_PATHS_MAX = 20                 # paths recorded as `held_paths` (names only); the reason names the first few
# settle() reassesses a worktree held only for leftover files after these pauses (seconds): the child's process group
# is already stopped, but a process that left the group (setsid, nohup) may still be removing its temp file. A
# reassessment can only turn "held" into "archived" when it proves everything published again; ~7 s in total.
SETTLE_RECHECK_DELAYS_S = (2.0, 5.0)
# Writer quiescence (review of held-settle-fix, P1): a worktree is archived (settle) or deleted (cleanup) only when two
# clean assessments, separated by a pause, are bracketed by identical snapshots of the tree (file set, sizes, mtimes,
# ctimes and inodes of everything outside the regenerable caches) and of its own git state (HEAD, worktree-private
# refs, index: _git_state; the clone's shared refs and stash are not part of it, #102). settle() detaches HEAD at
# exactly the assessed commit, re-checked on the remote first. settle() pauses SETTLE_RECHECK_DELAYS_S; the cleanup
# pauses CLEANUP_QUIESCE_S per entry it would delete. Anything that cannot be snapshotted holds.
CLEANUP_QUIESCE_S = 2.0
SNAPSHOT_MAX = 200000               # entries scanned per snapshot (caches included); past it, it holds
# Code points HFS+/APFS ignore when comparing names (git's is_hfs_dotgit list): ".g\u200cit" names .git there too.
_HFS_IGNORABLE = frozenset(map(chr, (0x200C, 0x200D, 0x200E, 0x200F, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
                                     0x206A, 0x206B, 0x206C, 0x206D, 0x206E, 0x206F, 0xFEFF)))
_sleep = time.sleep                 # the pauses between assessments; tests patch this seam, never the shared time.sleep


class WorkspaceError(Exception):
    pass


class _Reason(str):
    """A settle/hold reason (human text, may name paths) carrying a path-free `code` for exports (`reason_code`)."""
    def __new__(cls, code: str, text: str):
        obj = super().__new__(cls, text)
        obj.code = code
        return obj


def _unreadable_reason(exc) -> "_Reason":
    return _Reason("unreadable_git_state", "a git state file of the worktree (ORIG_HEAD, a reflog, a stopped "
                   f"operation's state) exists but could not be read or parsed; unread is never absent: {exc}")


def reason_code(reason) -> str:
    return getattr(reason, "code", None) or ("pushed" if reason == "pushed" else "other")


def _is_git_meta(name: str) -> bool:
    """Whether a directory entry named `name` is git metadata (a .git directory, or a .git file of a worktree or
    submodule) on a case-insensitive file system: .GIT and .Git are .git on macOS, as is a name with HFS-ignorable
    code points in it."""
    return "".join(c for c in name if c not in _HFS_IGNORABLE).lower() == ".git"


class StateUnreadableError(WorkspaceError):
    """A git state file the assessment needs (ORIG_HEAD, a reflog, a stopped operation's state) exists but cannot be
    read, is not a regular file, is malformed or is past a size cap (review 5, P1 #2). Only a missing file
    (FileNotFoundError) means "absent"; this always holds the folder (`unreadable_git_state`), never counts as clean."""


class _StateMissing(StateUnreadableError):
    """_read_capped's FileNotFoundError: _read_state turns it into None; every other caller holds on it."""


class GitTimeoutError(WorkspaceError):
    """A git call hit its timeout (or had no time left before it started). Nothing is known about what it would have
    reported, so callers that act on git's answer must treat this as "unknown", never as "clean" or "not pushed"."""


# Every fetch runs with automatic gc and maintenance off, whatever the clone's config says (belt and braces next to
# protect_clone): a fetch ends with `git maintenance run --auto`, whose gc prunes duplicate worktree entries (#93).
# And with hooks off: a fetch runs the reference-transaction hook, and a hook that writes a file into the worktree
# being assessed (pushed() fetches from inside it) would make a clean, pushed worktree look dirty and hold it.
_FETCH_NO_GC = ("-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "core.hooksPath=/dev/null")


def _git(args, cwd=None, timeout=GIT_TIMEOUT_S, input=None) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    pre = _FETCH_NO_GC if args and args[0] == "fetch" else ()
    try:
        p = subprocess.run([GIT, *pre, *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env,
                           **({"input": input} if input is not None else {}))
    except FileNotFoundError:
        raise WorkspaceError("git is not installed or not on PATH on this execution host") from None
    except subprocess.TimeoutExpired:
        raise GitTimeoutError(f"git {args[0]} did not finish within {timeout:g} s") from None
    if p.returncode != 0:
        raise WorkspaceError(f"git {' '.join(args[:2])} failed (exit {p.returncode}): {p.stderr.strip()[-400:]}")
    return p.stdout


def _within(deadline, cap: float) -> float:
    """The timeout for one git call under an overall deadline (a time.monotonic() value, or None for no deadline):
    the call's own cap, or less when the deadline comes first. Raises GitTimeoutError when no time is left, so a call
    that could not finish anyway is not started (and the caller handles it exactly like a call that timed out)."""
    if deadline is None:
        return cap
    left = deadline - time.monotonic()
    if left <= 0:
        raise GitTimeoutError("no time left in the cleanup budget before this git call started")
    return min(cap, left)


# GitHub's `owner/name` shorthand (as `gh` takes it): exactly one slash, no scheme, no colon, not a path (a path starts
# with '/', '.' or '~'). Agents pass it (2026-11-29: a sub-orchestrator's `4list233/CortadOS-Router` was compared
# literally with the clone's origin URL and refused); it means https://github.com/owner/name.git.
GITHUB_SHORTHAND_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9][A-Za-z0-9._-]{0,63}?)(?:\.git)?")
# The forms of one GitHub repository's URL, compared by (owner, name), case-insensitively as GitHub does.
_GITHUB_URL_RE = re.compile(r"(?:https://(?:[^@/]+@)?github\.com/|ssh://git@github\.com(?::22)?/|git@github\.com:)"
                            r"([A-Za-z0-9-]+)/([A-Za-z0-9._-]+?)(?:\.git)?/?", re.I)


def _github_key(url: str):
    m = _GITHUB_URL_RE.fullmatch(url or "")
    return (m.group(1).lower(), m.group(2).lower()) if m else None


def same_remote(have: str, url: str) -> bool:
    """Whether a clone whose origin is `have` serves a task that asked for `url`: the same string up to a trailing '/'
    or '.git', or the same GitHub repository in another of its URL forms (https, ssh, scp-like)."""
    if have == url or have == url.rstrip("/") or have + ".git" == url or have == url + ".git":
        return True
    key = _github_key(have)
    return key is not None and key == _github_key(url)


def parse_repo(repo):
    """(url, name) for a `repo` argument: a clone URL/path (anything with '://', 'git@...' or a '/' in it) gives both;
    GitHub's `owner/name` shorthand gives https://github.com/owner/name.git; a bare name gives (None, name) and must
    already be cloned under repos/."""
    if not isinstance(repo, str) or not repo.strip():
        raise WorkspaceError("repo must be a clone URL (https://..., git@host:owner/name.git) or the name of an existing clone")
    repo = repo.strip()
    if any(c.isspace() for c in repo) or repo.startswith("-"):
        raise WorkspaceError(f"repo {repo!r} is not a clone URL or a clone name")
    short = GITHUB_SHORTHAND_RE.fullmatch(repo)
    if short:
        repo = f"https://github.com/{short.group(1)}/{short.group(2)}.git"
    is_url = "://" in repo or repo.startswith("git@") or "/" in repo or ":" in repo
    last = repo.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1] if is_url else repo
    name = last[:-4] if last.endswith(".git") else last
    if not REPO_NAME_RE.fullmatch(name):
        raise WorkspaceError(f"cannot derive a clone name from repo {repo!r}: the last path segment must match "
                             f"{REPO_NAME_RE.pattern}")
    return (repo if is_url else None), name


def check_branch(branch) -> str:
    if not isinstance(branch, str) or not BRANCH_RE.fullmatch(branch) or ".." in branch or "@{" in branch \
            or branch.endswith(("/", ".lock", ".")) or "//" in branch:
        raise WorkspaceError(f"branch {branch!r} is not a valid git branch name")
    return branch


def ensure_root(root: str) -> str:
    """The workspace root must already exist (it is the host's layout, created by its owner); its four subdirectories
    are created if missing. index.jsonl is created on first write."""
    if not os.path.isdir(root):
        raise WorkspaceError(f"workspace root {root} does not exist on this execution host")
    for sub in SUBDIRS:
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    return root


def workspace_spec(task_id: str, repo=None, branch=None) -> dict:
    """What the runner will prepare: validated now (so start_task refuses a bad name at once), executed by prepare()
    later (a clone can take minutes; start_task must answer in seconds)."""
    if not TASK_ID_RE.fullmatch(task_id):
        raise WorkspaceError(f"invalid task id {task_id!r}")
    if repo is None:
        if branch is not None:
            raise WorkspaceError("branch needs repo")
        return {"kind": "folder", "task_id": task_id}
    url, name = parse_repo(repo)
    return {"kind": "repo", "task_id": task_id, "url": url, "name": name,
            "branch": check_branch(branch) if branch is not None else None}


def _worktree_branches(repo_dir: str) -> dict:
    """{branch: worktree path} for every worktree of the clone (git worktree list --porcelain)."""
    out = _git(["worktree", "list", "--porcelain"], cwd=repo_dir)
    found, path = {}, None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line.startswith("branch refs/heads/") and path:
            found[line[len("branch refs/heads/"):]] = path
    return found


def _ref_exists(repo_dir: str, ref: str) -> bool:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    p = subprocess.run([GIT, "rev-parse", "--verify", "--quiet", ref], cwd=repo_dir, capture_output=True, text=True,
                       timeout=GIT_TIMEOUT_S, env=env)
    return p.returncode == 0


def prepare(spec: dict, root: str) -> dict:
    """Create the task's working folder under <root>/active/ and return its record (written to the task dir as
    workspace.json and to index.jsonl). repo: clone into repos/<name> if absent, fetch, then add a worktree."""
    ensure_root(root)
    tid = spec["task_id"]
    path = os.path.join(root, "active", tid)
    if os.path.lexists(path):
        raise WorkspaceError(f"{path} already exists")
    rec = {"task_id": tid, "kind": spec["kind"], "path": path, "state": "active", "created_at": time.time()}
    if spec["kind"] == "folder":
        os.mkdir(path)
        return rec
    name, url, branch = spec["name"], spec.get("url"), spec.get("branch")
    repo_dir = os.path.join(root, "repos", name)
    lock = os.open(os.path.join(root, "repos", f".{name}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        return _prepare_repo_locked(rec, tid, path, repo_dir, name, url, branch, root)
    finally:
        os.close(lock)


def _prepare_repo_locked(rec, tid, path, repo_dir, name, url, branch, root):
    """Clone/fetch/add while holding repos/.<name>.lock."""
    if os.path.islink(repo_dir):
        raise WorkspaceError(f"repos/{name} is a symlink; refusing to use it")
    if not os.path.isdir(repo_dir):
        if not url:
            raise WorkspaceError(f"no clone named {name!r} under {os.path.join(root, 'repos')}; pass the clone URL as repo")
        _git(["clone", "--", url, repo_dir], timeout=CLONE_TIMEOUT_S)
        protect_clone(repo_dir)
    else:
        if url:
            have = _git(["remote", "get-url", "origin"], cwd=repo_dir).strip()
            if not same_remote(have, url):
                raise WorkspaceError(f"repos/{name} is a clone of {have}, not {url}; use that URL or another name")
        protect_clone(repo_dir)     # before the fetch: a fetch can start an auto-gc
        # Point the registry back at any of this clone's worktrees that moved without a repair, so the branch listing
        # below names their real paths. Only when cleanup.lock is free right now (the lock order allows it: the clone
        # lock is held, cleanup.lock is taken second); a running cleanup does the same repair itself.
        try:
            with _cleanup_lock(root, timeout=0):
                fixed = repair_registry(root, repo_dir=repo_dir, deadline=time.monotonic() + CLEANUP_LOCK_WAIT_S)
            if fixed["errors"]:
                rec["registry_errors"] = fixed["errors"]
        except CleanupBusyError:
            pass
        _git(["fetch", "--prune", "origin"], cwd=repo_dir, timeout=FETCH_TIMEOUT_S)
    if not _ref_exists(repo_dir, "refs/remotes/origin/HEAD"):
        _git(["remote", "set-head", "origin", "--auto"], cwd=repo_dir, timeout=FETCH_TIMEOUT_S)
    taken = _worktree_branches(repo_dir)
    if branch is not None and branch in taken:
        if _settled_under(taken[branch], root) == "archive":
            # Releasing a legacy archived worktree must not interleave with the archive cleanup's reassess-then-delete
            # section: take its lock, then look again (cleanup may have deleted the holder meanwhile).
            # The wait is bounded (#93): a cleanup that is slow keeps the lock, and the start is refused with a
            # retryable reason rather than blocking for the cleanup's whole budget. It never proceeds without the lock.
            try:
                with _cleanup_lock(root, timeout=CLEANUP_LOCK_WAIT_S):
                    taken = _worktree_branches(repo_dir)
                    if branch in taken:
                        _release_branch(rec, taken[branch], branch, repo_dir, root)
            except CleanupBusyError as exc:       # only __enter__ raises it: the body was never run
                raise WorkspaceError(f"branch {branch!r} is checked out by an archived worktree ({taken[branch]}) "
                                     f"that was not released: {exc}") from None
        else:
            _release_branch(rec, taken[branch], branch, repo_dir, root)
    if branch is None:
        branch = TASK_BRANCH_PREFIX + tid
        _git(["worktree", "add", "-b", branch, "--", path, "origin/HEAD"], cwd=repo_dir)
    elif _ref_exists(repo_dir, "refs/heads/" + branch):
        if _ref_exists(repo_dir, "refs/remotes/origin/" + branch):
            counts = _git(["rev-list", "--left-right", "--count",
                           branch + "...origin/" + branch], cwd=repo_dir).split()
            if len(counts) != 2:
                raise WorkspaceError(f"could not compare local branch {branch!r} with origin/{branch}")
            local_only, remote_only = map(int, counts)
            if local_only and remote_only:
                raise WorkspaceError(f"local branch {branch!r} has diverged from origin/{branch}; refusing to reset "
                                     "or discard either history")
            if not local_only and remote_only:
                _git(["branch", "-f", branch, "origin/" + branch], cwd=repo_dir)
        # A local branch is owner work even when a remote branch has the same name. Check it out unchanged; never use
        # `-B`, because resetting to the remote can discard commits that have not been published.
        _git(["worktree", "add", "--", path, branch], cwd=repo_dir)
    elif _ref_exists(repo_dir, "refs/remotes/origin/" + branch):
        _git(["worktree", "add", "-b", branch, "--", path, "origin/" + branch], cwd=repo_dir)
    else:
        _git(["worktree", "add", "-b", branch, "--", path, "origin/HEAD"], cwd=repo_dir)   # a new branch
    rec.update(repo=name, url=url or _git(["remote", "get-url", "origin"], cwd=repo_dir).strip(),
               repo_dir=repo_dir, branch=branch)
    return rec


def _release_branch(rec, holder, branch, repo_dir, root):
    """`branch` is checked out at `holder`: refuse, unless holder is a legacy archived worktree that can be detached
    without losing anything (then record it as freed). An archived holder is only released under the cleanup lock."""
    where = _settled_under(holder, root)
    if where == "held":
        raise WorkspaceError(f"branch {branch!r} is checked out by a held worktree with unpushed work ({holder}); "
                             "publish or recover that work there first, or name another branch")
    if where != "archive":
        raise WorkspaceError(f"branch {branch!r} is checked out by another worktree ({holder}); wait for that "
                             "task or name another branch")
    why = _free_archived_branch(holder, branch, repo_dir, root)
    if why:
        raise WorkspaceError(f"branch {branch!r} is checked out by another worktree ({holder}); it is under "
                             f"archive/ but was not detached: {why}")
    rec["freed_from_archive"] = holder


class CleanupBusyError(WorkspaceError):
    """cleanup.lock stayed held for the whole bounded wait. The operation that wanted it was not run; it can be retried."""


class _cleanup_lock:
    """<root>/cleanup.lock, held by cleanup_archive() from reassessment through deletion and by a start that releases
    a legacy archived worktree, so neither can act on an entry the other is examining or has just changed.

    timeout=None blocks until the lock is free (the cleanup itself: a second cleanup simply runs after the first).
    A timeout in seconds polls a non-blocking flock every CLEANUP_LOCK_POLL_S and raises CleanupBusyError once it is
    exceeded (a start: see CLEANUP_LOCK_WAIT_S). flock itself has no timed variant, hence the poll."""

    def __init__(self, root: str, timeout=None):
        self.root = root
        self.timeout = timeout
        self.fd = None

    def __enter__(self):
        self.fd = os.open(os.path.join(self.root, "cleanup.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if self.timeout is None:
                fcntl.flock(self.fd, fcntl.LOCK_EX)
            else:
                deadline = time.monotonic() + self.timeout     # timeout=0: a single non-blocking attempt
                while True:
                    try:
                        fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:                        # EWOULDBLOCK: another process holds it
                        if time.monotonic() >= deadline:
                            raise CleanupBusyError("archive cleanup is running; retry in a minute (waited "
                                                   f"{self.timeout:g} s for {os.path.join(self.root, 'cleanup.lock')})") \
                                from None
                        time.sleep(min(CLEANUP_LOCK_POLL_S, max(0.0, deadline - time.monotonic())))
        except BaseException:
            os.close(self.fd)
            self.fd = None
            raise
        return self

    def __exit__(self, *exc):
        os.close(self.fd)       # closing the only descriptor releases the flock
        return False


def _settled_under(path: str, root: str):
    """'archive' or 'held' when path is lexically a direct entry of <root>/archive or <root>/held, else None.

    The layout directories must be real directories: with archive -> active, a still-running worktree would otherwise
    resolve to "archive" and be detached. A symlinked active/, archive/ or held/ is refused outright. Paths are
    compared without resolving anything below the root (only the root itself may sit under a symlinked ancestor)."""
    for sub in ("active", "archive", "held"):
        layout = os.path.join(root, sub)
        try:
            info = os.lstat(layout)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise WorkspaceError(f"{layout} is a symlink or not a directory; refusing to classify worktrees under it")
    parent = os.path.dirname(os.path.normpath(os.path.abspath(path)))
    roots = {os.path.normpath(os.path.abspath(root)), os.path.realpath(root)}
    for sub in ("archive", "held"):
        if parent in {os.path.join(r, sub) for r in roots}:
            return sub
    return None


def _git_nohooks(args, cwd):
    """git with every hook disabled (post-checkout, reference-transaction, ...): a hook can create files, and a file
    created in an archived worktree is unpublished data that the archive cleanup would delete."""
    return _git(["-c", "core.hooksPath=/dev/null", *args], cwd=cwd)


def _detach_head(path: str, expect=None):
    """Detach the worktree's HEAD so its branch is free for another worktree: at `expect` (the commit the assessment
    proved published) when given, else at the commit it is on. Plumbing only: `update-ref --no-deref HEAD <sha> <sha>`
    rewrites the worktree's own HEAD and nothing else (no checkout, no file, no index, no hook), and git itself refuses
    it unless HEAD is still exactly <sha> at that moment (the old-value check), so it never detaches at a commit that
    was not assessed. That is `git checkout --detach <sha>` without the checkout. Returns None on success, else why
    it did not happen."""
    try:
        head = _git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=path).strip()
        if expect is not None and head != expect:
            return f"HEAD moved from {expect} to {head} before detaching"
        _git_nohooks(["update-ref", "--no-deref", "-m", "cortados: detach settled worktree", "HEAD", head, head],
                     cwd=path)
        after = _git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=path).strip()
        attached = subprocess.run([GIT, "symbolic-ref", "--quiet", "HEAD"], cwd=path, capture_output=True,
                                  text=True, timeout=GIT_TIMEOUT_S,
                                  env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}).returncode == 0
    except (WorkspaceError, OSError, subprocess.TimeoutExpired) as exc:
        return f"could not detach HEAD: {exc}"
    if after != head:
        return f"HEAD moved from {head} to {after} while detaching"
    if attached:
        return "HEAD is still on a branch after detaching"
    return None


def _published_at(path: str, sha: str, deadline=None):
    """None when commit `sha` is on a remote-tracking ref fetched just now (every remote, explicit all-heads refspec,
    no tags), else why not. The re-check settle() makes right before it detaches HEAD at `sha`."""
    try:
        remotes = _git(["remote"], cwd=path, timeout=_within(deadline, GIT_TIMEOUT_S)).split()
        if not remotes:
            return "it has no remote"
        for remote in remotes:
            _git(["fetch", "--prune", "--no-tags", remote, f"+refs/heads/*:refs/remotes/{remote}/*"], cwd=path,
                 timeout=_within(deadline, FETCH_TIMEOUT_S))
        ahead = _git(["rev-list", sha, "--not", "--remotes"], cwd=path, timeout=_within(deadline, GIT_TIMEOUT_S))
    except WorkspaceError as exc:
        return f"could not re-check that {sha[:12]} is on a remote: {exc}"
    if ahead.strip():
        return f"{sha[:12]} is no longer on any remote ({len(ahead.split())} commit(s) not published)"
    return None


def _free_archived_branch(path: str, branch: str, repo_dir: str, root: str):
    """A worktree archived before settle() detached HEAD may still hold `branch`. Detach it only when that cannot lose
    anything: its tree is clean (no untracked, ignored or hidden-modified file) and its HEAD is exactly origin/<branch>
    as fetched just now with an explicit all-heads refspec (a narrowed remote.origin.fetch would leave it stale; a
    failed fetch refuses). The archive/ directory and the entry must be the same directories (st_dev/st_ino) from
    assessment to detach. Called under the cleanup lock. Returns None once detached, else why it was left alone."""
    layout = os.path.join(root, "archive")
    name = os.path.basename(os.path.normpath(path))
    try:
        layout_fd = _open_dir(layout)
    except OSError as exc:
        return f"archive/ is not a real directory ({exc})"
    entry_fd = None
    try:
        try:
            entry_fd = _open_dir(name, dir_fd=layout_fd)
        except OSError:
            return "the archived worktree is missing, a symlink or not a directory"
        if not (_same_entry(layout_fd, layout) and _same_entry(entry_fd, path)):
            return "the archived worktree is not the directory at its recorded path"
        try:
            if _git(["symbolic-ref", "--quiet", "HEAD"], cwd=path).strip() != "refs/heads/" + branch:
                return f"its HEAD is not on {branch!r}"
            head = _git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=path).strip()
            try:
                _git(["fetch", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*"], cwd=repo_dir,
                     timeout=FETCH_TIMEOUT_S)
            except WorkspaceError as exc:
                return f"could not refresh origin/{branch}, so its tip is not proven current: {exc}"
            if not _ref_exists(path, "refs/remotes/origin/" + branch):
                return f"origin/{branch} does not exist, so its commits are not proven published"
            tip = _git(["rev-parse", "--verify", "refs/remotes/origin/" + branch + "^{commit}"], cwd=path).strip()
            if head != tip:
                return f"its HEAD {head[:12]} is not the tip of origin/{branch} ({tip[:12]})"
            flagged = _git(["ls-files", "-v"], cwd=path)
            if any(line and (line[0].islower() or line[0] == "S") for line in flagged.splitlines()):
                return "it has files hidden by assume-unchanged or skip-worktree"
            left = _leftovers(path)
            if left:
                return f"it has {_held_reason(left)}"
        except WorkspaceError as exc:
            return f"could not assess it: {exc}"
        if not (_same_entry(layout_fd, layout) and _same_entry(entry_fd, path)):
            return "the archived worktree changed while it was being assessed"
        return _detach_head(path, expect=head)
    finally:
        if entry_fd is not None:
            os.close(entry_fd)
        os.close(layout_fd)


def _is_cache_path(rel: str) -> bool:
    parts = rel.strip("/").split("/")
    return any(p in CACHE_DIR_NAMES for p in parts) or parts[-1].endswith(CACHE_FILE_SUFFIXES)


def _ignored_blocker(top: str, rel: str, deadline=None):
    """None when the ignored entry `rel` (a file, or a directory as `git status` names it: "dir/") holds nothing but
    regenerable caches or empty directories; else the first path inside it that is owner data. A nested .git always
    blocks (it may hold unpushed commits), and so does anything that cannot be walked. Every listed entry counts
    against IGNORED_WALK_MAX before any filtering; `deadline` is checked per directory (GitTimeoutError)."""
    full = os.path.join(top, rel.rstrip("/"))
    try:
        info = os.lstat(full)
    except FileNotFoundError:
        return None                                  # already gone: nothing left to lose
    except OSError as exc:
        return f"{rel} (cannot be read: {type(exc).__name__})"
    if not stat.S_ISDIR(info.st_mode):
        return None if _is_cache_path(rel) else rel
    errors, seen = [], 0
    for directory, dirs, files in os.walk(full, followlinks=False, onerror=errors.append):
        seen += len(dirs) + len(files)               # every entry listed, before any filtering
        if seen > IGNORED_WALK_MAX:
            return f"{rel} (more than {IGNORED_WALK_MAX} entries; not assessed)"
        _check_deadline(deadline, "walk the ignored files")
        base = os.path.relpath(directory, top)
        meta = next((n for n in (*dirs, *files) if _is_git_meta(n)), None)
        if meta is not None:
            return os.path.join(base, meta)
        real_dirs = []
        for name in dirs:                            # a symlink to a directory is listed here and never followed
            (files if os.path.islink(os.path.join(directory, name)) else real_dirs).append(name)
        dirs[:] = real_dirs
        for name in files:
            if not _is_cache_path(os.path.join(base, name)):
                return os.path.join(base, name)
    if errors:
        return f"{rel} (cannot be walked: {type(errors[0]).__name__})"
    return None


def _leftovers(path: str, deadline=None) -> list:
    """Working-tree paths that keep `path` from being proven published: every tracked change and every untracked file
    git does not ignore (named by `git status`), and, for ignored content, whatever _ignored_blocker finds that is not
    a regenerable cache or an empty directory. Paths only, relative to the worktree, in git's order."""
    # --no-optional-locks: status must not refresh (rewrite) the index, whose stat is part of the snapshot.
    out = _git(["--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all",
                "--ignored=matching"], cwd=path, timeout=_within(deadline, GIT_TIMEOUT_S))
    tokens = out.split("\0")
    blocking, i = [], 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        xy, rel = entry[:2], entry[3:]
        if xy[0] in "RC":
            i += 1                                   # -z: a rename's or copy's source path follows as its own token
        if xy == "!!":
            why = _ignored_blocker(path, rel, deadline)
            if why is not None:
                blocking.append(why)
        else:
            blocking.append(rel)
    return blocking


def _held_reason(paths: list) -> str:
    shown = ", ".join(paths[:5]) + (f" (+{len(paths) - 5} more)" if len(paths) > 5 else "")
    return f"{len(paths)} uncommitted or untracked file(s) (ignored ones included, regenerable caches not): {shown}"


def assess(path: str, deadline=None):
    """(ok, reason, paths): pushed()'s answer plus, when the worktree is held for files in it, the paths that held it
    (at most HELD_PATHS_MAX; [] otherwise), so a hold can be diagnosed after the files are gone."""
    try:
        remotes = _git(["remote"], cwd=path, timeout=_within(deadline, GIT_TIMEOUT_S)).split()
        if not remotes:
            return False, _Reason("no_remote", "could not assess the worktree: it has no remote"), []
        for remote in remotes:
            # An explicit all-heads refspec also prunes stale refs excluded by a locally narrowed fetch refspec.
            # --no-tags: a tag the fetch auto-follows would change the snapshot's refs and hold a clean worktree.
            _git(["fetch", "--prune", "--no-tags", remote,
                  f"+refs/heads/*:refs/remotes/{remote}/*"], cwd=path, timeout=_within(deadline, FETCH_TIMEOUT_S))
        submodules = _git(["ls-files", "--stage"], cwd=path, timeout=_within(deadline, GIT_TIMEOUT_S))
        if any(line.startswith("160000 ") for line in submodules.splitlines()):
            return False, _Reason("submodule", "submodule content cannot be proven published; holding the workspace"), []
        flagged = _git(["ls-files", "-v"], cwd=path, timeout=_within(deadline, GIT_TIMEOUT_S))
        hidden = [line for line in flagged.splitlines() if line and (line[0].islower() or line[0] == "S")]
        if hidden:
            return (False, _Reason("hidden_files", f"{len(hidden)} tracked file(s) hidden by assume-unchanged or skip-worktree"),
                    [line[2:] for line in hidden[:HELD_PATHS_MAX]])
        # Ignored content is owner data too, except regenerable caches and empty directories (CACHE_DIR_NAMES):
        # everything archived is deleted after ARCHIVE_AGE_S, so only what a rerun rebuilds may go unpublished.
        paths = _leftovers(path, deadline)
        if paths:
            return False, _Reason("unpushed_files", _held_reason(paths)), paths[:HELD_PATHS_MAX]
        ahead = _git(["rev-list", "HEAD", "--not", "--remotes"], cwd=path, timeout=_within(deadline, GIT_TIMEOUT_S))
        if ahead.strip():
            return False, _Reason("unpushed_commits", f"{len(ahead.split())} commit(s) not on any remote"), []
        gitdir = _git(["rev-parse", "--absolute-git-dir"], cwd=path, timeout=_within(deadline, GIT_TIMEOUT_S)).strip()
        operation = _operation_state(gitdir)         # raises StateUnreadableError: an unlistable git dir holds
        unpublished = _unpublished_private_refs(path, _private_refs(path, gitdir, deadline), deadline)
        stashes = [name for name in unpublished if name in AUTOSTASH_FILES]
        if stashes:
            return False, _Reason("unpushed_autostash", f"a stopped merge or rebase keeps local changes in an "
                                  f"autostash that exists only in this worktree's git dir: {', '.join(stashes)}"), []
        if operation:
            return False, _Reason("unpushed_operation_state", f"a git operation is in progress in this worktree "
                                  f"(its state is never parsed; any in-progress operation holds): "
                                  f"{', '.join(operation)}"), []
        if unpublished:
            shown = ", ".join(unpublished[:5]) + (f" (+{len(unpublished) - 5} more)" if len(unpublished) > 5 else "")
            return False, _Reason("unpushed_private_refs", f"{len(unpublished)} worktree-private ref(s) not proven on "
                                  f"any remote (deleting the worktree would delete them): {shown}"), []
        _read_orig_head(gitdir)                      # raises StateUnreadableError: an unreadable ORIG_HEAD holds
    except GitTimeoutError as exc:
        return None, _Reason("assess_timeout", f"could not assess the worktree in time: {exc}"), []
    except StateUnreadableError as exc:
        return False, _unreadable_reason(exc), []
    except WorkspaceError as exc:
        return False, _Reason("assess_failed", f"could not assess the worktree: {exc}"), []
    return True, _Reason("pushed", "pushed"), []


# Refs that live in a worktree's own git dir and go with it when the worktree is deleted (gitglossary "per-worktree
# ref"; review 3 of held-settle-fix, P1 #2): every other ref (branches, tags, notes, the stash, packed-refs) is the
# clone's, shared by all its worktrees, and survives the deletion. Pseudo-refs a stopped merge, cherry-pick, revert,
# rebase or bisect leaves behind are checked too, and so are the autostashes a stopped `merge --autostash` or
# `rebase --autostash` (either backend) keeps in the worktree's own git dir (review 4, P1): a stash commit is never
# on a remote, so a pending autostash always holds. ORIG_HEAD and the reflogs are not checked here: `git worktree
# add` and every reset, rebase or pull write them (after a `pull --rebase` ORIG_HEAD names the pre-rebase commits,
# which are never on the remote), so holding on them would hold clean, pushed work (#102). What only they reach is
# kept by recovery refs in the clone instead (preserve_recovery_refs). FETCH_HEAD names fetched, not local, commits.
PRIVATE_REF_PREFIXES = ("refs/worktree", "refs/bisect", "refs/rewritten")
AUTOSTASH_FILES = ("MERGE_AUTOSTASH", "rebase-merge/autostash", "rebase-apply/autostash")
PRIVATE_PSEUDOREFS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "BISECT_HEAD", *AUTOSTASH_FILES)
_OID_RE = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")

# An in-progress git operation in the worktree's own git dir holds the worktree outright (review 8, owner's decision):
# a rebase (rebase-merge/, rebase-apply/, also a stopped `git am`), a merge, cherry-pick or revert (MERGE_HEAD,
# CHERRY_PICK_HEAD, REVERT_HEAD, REBASE_HEAD, sequencer/), a bisect (BISECT_LOG and the other BISECT_* files), a notes
# merge (NOTES_MERGE_*). Only the names' presence is checked; nothing in them is parsed, so no todo form, label, short
# id or reset/merge argument can be misread (round 7 archived an unpublished commit named by `reset <id>` before a
# later `label <id>`). AUTO_MERGE (a tree merge-ort keeps while conflicts are open) is reported with them but does not
# hold alone: git 2.50 leaves a stale one after every rebase that completes without a conflict (`pull --rebase`
# included), so it would hold clean, pushed work, and it names only a tree in the clone's shared object store, which
# the deletion keeps. A task rarely ends mid-operation; a false hold keeps a folder, a false archive deletes work.
# Names match in any letter case (review 9, P1): on a case-insensitive filesystem (macOS's usual one) git opens
# Rebase-Apply/ as rebase-apply/, so a case-sensitive check archived a stopped `git am` and cleanup deleted its patch.
# _operation_state checks both ways: os.path.lexists() of each canonical name (the filesystem applies its own case
# rules) and a casefold scan of the listing (any variant, whatever the filesystem). On a case-sensitive filesystem a
# variant git would not read still holds: a false hold costs a folder.
# Round 10 audit: every other comparison of an on-disk name with a git-defined one does the same: the reflog reader's
# logs/ (casefold, review of round 9, P1), the snapshot's own top-level .git (the same entry, _is_own_dotgit), and the
# admin dir's .git/worktrees in _clone_of_admin and _AdminDir (_same_dir). Names opened by their canonical path
# (ORIG_HEAD, PRIVATE_PSEUDOREFS, refs/, index) are resolved by the filesystem itself; ref names git reports are exact.
# Round 11 (review of round 10, P2): every ownership, duplication and may-delete decision compares two paths by
# filesystem identity, never by spelling: _same_dir for directories (_other_referrer, _valid_owner's back-pointer,
# _clone_of_admin's repos/, the registry prepass's clone, the deferred-settle and archive-record paths, the unprotected
# clone set via _in_dirs) and _same_file for a backlink naming a .git file (_registry_names, _valid_owner, _AdminDir).
# Left by spelling on purpose: _settled_under (lexical by design; an alias refuses), the index-record bookkeeping
# match in repair_registry/_note_repair (an alias only loses backoff bookkeeping) and the refs walk's own error filter.
OPERATION_STATE_DIRS = ("rebase-merge", "rebase-apply", "sequencer", "NOTES_MERGE_WORKTREE")
OPERATION_STATE_FILES = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "BISECT_LOG")
OPERATION_STATE_PREFIXES = ("BISECT_", "NOTES_MERGE_")
OPERATION_STATE_COMPANIONS = ("AUTO_MERGE",)
_OPERATION_STATE_NAMES = (*OPERATION_STATE_DIRS, *OPERATION_STATE_FILES)
_OPERATION_STATE_FOLDED = frozenset(n.casefold() for n in _OPERATION_STATE_NAMES)
_OPERATION_STATE_PREFIXES_FOLDED = tuple(p.casefold() for p in OPERATION_STATE_PREFIXES)
# _op_state_files (the late-writer snapshot and the reflog reader) lists these trees and top-level files.
OP_STATE_DIRS = OPERATION_STATE_DIRS
OP_STATE_FILE_PREFIXES = OPERATION_STATE_PREFIXES
OP_STATE_MAX_FILES = 10000
REFLOG_MAX_BYTES = 16 * 1024 * 1024         # across the worktree's own reflogs (recovery refs)
_OP_STATE_DIRS_FOLDED = frozenset(n.casefold() for n in (*OP_STATE_DIRS, "logs"))
_OP_STATE_TOP_FILES_FOLDED = frozenset(n.casefold() for n in ("ORIG_HEAD", "MERGE_AUTOSTASH", *OPERATION_STATE_FILES,
                                                                *OPERATION_STATE_COMPANIONS))


def _is_operation_state_name(name: str) -> bool:
    """True when the git-dir entry `name` is operation state (OPERATION_STATE_*) in any letter case."""
    folded = name.casefold()
    return folded in _OPERATION_STATE_FOLDED or folded.startswith(_OPERATION_STATE_PREFIXES_FOLDED)

# Recovery refs (review 4, #2): `refs/cortados-recovery/<YYYYMMDD>/<task_id>/orig-head` and `.../reflog-<n>` in the
# clone keep the commits a worktree's ORIG_HEAD or own reflogs reach and no shared ref does, before the worktree is
# archived (and again before the cleanup deletes it). <YYYYMMDD> is the UTC day the ref was created. The creation date
# lives in the ref's own name rather than in an index file next to it: it is written in the same atomic update-ref
# transaction as the ref, so the two can never disagree, a crash cannot leave one without the other, and no second
# store needs a lock or a repair; `git for-each-ref` alone answers "how old". Refs from 99d0e9f's undated layout
# (`<task_id>/<name>`) are renamed to today's date by the first cleanup that sees them (expire_recovery_refs), so they
# get the full retention from then on. The daily cleanup deletes a ref RECOVERY_REF_RETENTION_S after the END of its
# creation day (so 30 to 31 days after creation, never sooner).
RECOVERY_REF_PREFIX = "refs/cortados-recovery/"
RECOVERY_REF_RETENTION_S = 30 * 24 * 3600   # owner, 2026-11-14: 30 days (measured from creation, not the task's start)
_RECOVERY_DATE_RE = re.compile(r"\d{8}")


def _op_state_files(gitdir: str, deadline=None) -> list:
    """[(name relative to `gitdir`, full path)] for the worktree's per-worktree operation and recovery state:
    everything under OP_STATE_DIRS and logs/, and the top-level ORIG_HEAD, MERGE_AUTOSTASH, OPERATION_STATE_FILES
    AUTO_MERGE and OP_STATE_FILE_PREFIXES files, each name matched in any letter case (review 9). Directories are listed with a trailing "/"; a symlink is listed, never
    followed. Raises WorkspaceError when a tree cannot be walked or has more than OP_STATE_MAX_FILES entries,
    GitTimeoutError past `deadline`."""
    out, errors = [], []
    try:
        top = os.listdir(gitdir)
    except OSError as exc:
        raise WorkspaceError(f"the worktree's git dir cannot be listed: {type(exc).__name__}")
    for name in sorted(top):
        full = os.path.join(gitdir, name)
        folded = name.casefold()
        is_dir_name = folded in _OP_STATE_DIRS_FOLDED
        if folded in _OP_STATE_TOP_FILES_FOLDED or folded.startswith(_OPERATION_STATE_PREFIXES_FOLDED):
            # A file name (a directory in its place is listed as the file), except NOTES_MERGE_WORKTREE, a directory
            # that is walked.
            if not is_dir_name or not (os.path.isdir(full) and not os.path.islink(full)):
                out.append((name, full))
                continue
        if not is_dir_name:
            continue
        if os.path.islink(full) or not os.path.isdir(full):
            out.append((name, full))
            continue
        out.append((name + "/", full))
        for directory, dirs, files in os.walk(full, followlinks=False, onerror=errors.append):
            _check_deadline(deadline, "list the worktree's operation state")
            real_dirs = []
            for d in dirs:
                (files if os.path.islink(os.path.join(directory, d)) else real_dirs).append(d)
            dirs[:] = real_dirs
            for d in real_dirs:
                out.append((os.path.relpath(os.path.join(directory, d), gitdir).replace(os.sep, "/") + "/",
                            os.path.join(directory, d)))
            for f in files:
                out.append((os.path.relpath(os.path.join(directory, f), gitdir).replace(os.sep, "/"),
                            os.path.join(directory, f)))
            if len(out) > OP_STATE_MAX_FILES:
                raise StateUnreadableError(f"more than {OP_STATE_MAX_FILES} operation state entries")
    if errors:
        raise StateUnreadableError(f"the worktree's operation state cannot be walked: {type(errors[0]).__name__}")
    return out


def _read_capped(full: str, cap: int) -> bytes:
    """A regular file's bytes, never through a symlink; WorkspaceError when it is not one, cannot be read or is
    longer than `cap` (the caller holds: unread state is not proven published)."""
    try:
        fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        raise _StateMissing("does not exist")
    except OSError as exc:
        raise StateUnreadableError(f"cannot be read: {type(exc).__name__}")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise StateUnreadableError("not a regular file")
        chunks, size = [], 0
        while True:
            try:
                chunk = os.read(fd, 1 << 16)
            except OSError as exc:
                raise StateUnreadableError(f"cannot be read: {type(exc).__name__}")
            if not chunk:
                return b"".join(chunks)
            size += len(chunk)
            if size > cap:
                raise StateUnreadableError("too large to assess")
            chunks.append(chunk)
    finally:
        os.close(fd)


def _read_state(full: str, cap: int = 4096):
    """A git state file's text, or None ONLY when it does not exist (review 5, P1 #2: an unreadable file is not a
    missing one). Anything else that keeps it from being read in full (permissions, a directory or symlink in its
    place, past `cap`) raises StateUnreadableError: the caller holds."""
    try:
        data = _read_capped(full, cap)
    except _StateMissing:
        return None                                  # FileNotFoundError on open: absent, nothing to keep
    return data.decode("utf-8", "replace")


def _read_orig_head(gitdir: str):
    """ORIG_HEAD's commit id, or None when there is no ORIG_HEAD. Raises StateUnreadableError when it exists but
    cannot be read or does not hold exactly one full object id (what git writes): malformed is not absent."""
    text = _read_state(os.path.join(gitdir, "ORIG_HEAD"))
    if text is None:
        return None
    words = text.split()
    if len(words) != 1 or not _OID_RE.fullmatch(words[0]):
        raise StateUnreadableError("ORIG_HEAD does not hold one object id")
    return words[0]


def _object_types(path: str, names, deadline=None) -> dict:
    """{name: (oid, type)} for object names (full or abbreviated ids) via one `git cat-file --batch-check`; type is
    "missing" or "ambiguous" (oid None) when git says so."""
    names = list(names)
    if not names:
        return {}
    out = _git(["--no-optional-locks", "cat-file", "--batch-check=%(objectname) %(objecttype)"], cwd=path,
               timeout=_within(deadline, GIT_TIMEOUT_S), input="".join(n + "\n" for n in names)).splitlines()
    if len(out) != len(names):
        raise WorkspaceError(f"git cat-file answered {len(out)} lines for {len(names)} names")
    types = {}
    for name, line in zip(names, out):
        oid, _, kind = line.strip().rpartition(" ")
        types[name] = (None, kind) if kind in ("missing", "ambiguous") else (oid, kind)
    return types


def _not_reachable(path: str, commits, keep, deadline=None) -> set:
    """The commits in `commits` that no object id in `keep` reaches (one `git rev-list --stdin`)."""
    commits = list(commits)
    if not commits:
        return set()
    lines = commits + ["^" + oid for oid in keep]
    listed = _git(["--no-optional-locks", "rev-list", "--stdin"], cwd=path, timeout=_within(deadline, GIT_TIMEOUT_S),
                  input="".join(line + "\n" for line in lines)).split()
    listed = set(listed)
    return {c for c in commits if c in listed}


def _ref_oids(path: str, patterns=(), deadline=None) -> dict:
    """{ref name: object id} from `git for-each-ref` in the worktree at `path` (the clone's shared refs and this
    worktree's own private refs; never another worktree's)."""
    out = {}
    listed = _git(["--no-optional-locks", "for-each-ref", "--format=%(refname) %(objectname)", *patterns], cwd=path,
                  timeout=_within(deadline, GIT_TIMEOUT_S))
    for line in listed.splitlines():
        ref, _, oid = line.rpartition(" ")
        if ref:
            out[ref] = oid
    return out


def _ref_entries(path: str, patterns=(), deadline=None) -> dict:
    """{ref name: (object id, symref target or "")} from `git for-each-ref`. A symbolic ref is listed by its OWN name
    with its target's object id; the target is reported so callers can refuse it rather than write through it
    (review 5, P1 #1)."""
    out = {}
    listed = _git(["--no-optional-locks", "for-each-ref", "--format=%(refname) %(objectname) %(symref)", *patterns],
                  cwd=path, timeout=_within(deadline, GIT_TIMEOUT_S))
    for line in listed.splitlines():
        parts = line.split(" ", 2)
        if len(parts) == 3 and parts[0]:
            out[parts[0]] = (parts[1], parts[2].strip())
    return out


def _operation_state(gitdir: str) -> list:
    """The in-progress operation state names in the worktree's own git dir `gitdir` (OPERATION_STATE_*), as they are
    on disk, sorted, with AUTO_MERGE added when it is there beside one of them; [] when no operation is in progress.
    Any letter case counts (review 9):
    a casefold scan of the listing, plus os.path.lexists() of each canonical name, which the filesystem resolves
    with its own case rules (a canonical name found only that way is reported as such). Presence alone counts: a
    name is not opened, so an unreadable file, a dangling symlink or a directory in a file's place holds like any
    other. Raises StateUnreadableError when the git dir cannot be listed (no operation can be ruled out)."""
    try:
        names = os.listdir(gitdir)
    except OSError as exc:
        raise StateUnreadableError(f"the worktree's git dir cannot be listed: {type(exc).__name__}")
    found = {n.casefold(): n for n in names if _is_operation_state_name(n)}
    for canonical in _OPERATION_STATE_NAMES:
        if canonical.casefold() not in found and os.path.lexists(os.path.join(gitdir, canonical)):
            found[canonical.casefold()] = canonical
    if not found:
        return []
    for companion in OPERATION_STATE_COMPANIONS:
        variants = [n for n in names if n.casefold() == companion.casefold()]
        if not variants and os.path.lexists(os.path.join(gitdir, companion)):
            variants = [companion]
        found.update((v.casefold(), v) for v in variants[:1])
    return sorted(found.values())


def _recovery_candidates(path: str, gitdir: str, deadline=None):
    """(ORIG_HEAD's commit id or None, [every commit id in the worktree's own reflogs, newest first]), read from the
    files backend. A reftable clone keeps them where this cannot read them: WorkspaceError (the caller holds)."""
    try:
        fmt = _git(["config", "--get", "extensions.refstorage"], cwd=path,
                   timeout=_within(deadline, GIT_TIMEOUT_S)).strip().lower()
    except GitTimeoutError:
        raise
    except WorkspaceError:                           # unset: the files backend
        fmt = ""
    if fmt not in ("", "files"):
        raise StateUnreadableError(f"the clone's ref storage is {fmt!r}; its reflogs cannot be read")
    orig = _read_orig_head(gitdir)                   # None only when missing; unreadable or malformed raises
    logged, budget = [], REFLOG_MAX_BYTES
    for rel, full in _op_state_files(gitdir, deadline):
        # Review 9 of the round-9 fix, P1: _op_state_files lists logs/ as it is on disk, and git on a case-insensitive
        # filesystem writes HEAD's reflog into Logs/HEAD; a case-sensitive "logs/" check read no reflog there and the
        # cleanup deleted a commit only that reflog reached. The first component matches in any letter case.
        top, sep, _ = rel.partition("/")
        if top.casefold() != "logs":
            continue
        if not sep:                                  # not a directory (a file, a symlink): its reflogs are unknown
            raise StateUnreadableError(f"the worktree's {top}/ is not a directory")
        if rel.endswith("/"):
            continue
        data = _read_capped(full, budget)
        budget -= len(data)
        for line in reversed(data.decode("utf-8", "replace").splitlines()):
            for oid in line.split(None, 2)[:2]:
                if _OID_RE.fullmatch(oid) and oid.strip("0"):
                    logged.append(oid)
    return orig, logged


def _recovery_day(now: float) -> str:
    return time.strftime("%Y%m%d", time.gmtime(now))


def _recovery_ref_parts(ref: str):
    """(creation day "YYYYMMDD" or None for the undated 99d0e9f layout, task id) of a recovery ref, or None when the
    name is neither layout (such a ref is never touched)."""
    if not ref.startswith(RECOVERY_REF_PREFIX):
        return None
    parts = ref[len(RECOVERY_REF_PREFIX):].split("/")
    if len(parts) == 3 and _RECOVERY_DATE_RE.fullmatch(parts[0]) and TASK_ID_RE.fullmatch(parts[1]) and parts[2]:
        try:
            time.strptime(parts[0], "%Y%m%d")
        except ValueError:
            return None
        return parts[0], parts[1]
    if len(parts) == 2 and TASK_ID_RE.fullmatch(parts[0]) and parts[1]:
        return None, parts[0]
    return None


def recovery_ref_expired(day: str, now: float) -> bool:
    """Whether a recovery ref created on UTC `day` ("YYYYMMDD") is past RECOVERY_REF_RETENTION_S at `now`, counted
    from the end of that day (the ref may have been made at 23:59), so never early."""
    end_of_day = calendar.timegm(time.strptime(day, "%Y%m%d")) + 24 * 3600
    return now - end_of_day >= RECOVERY_REF_RETENTION_S


def preserve_recovery_refs(path: str, task_id: str, deadline=None, now=None) -> int:
    """Keep what deleting the worktree at `path` would lose from its ORIG_HEAD and its own reflogs (HEAD's and its
    private refs'): every such commit no shared ref of the clone reaches (branches, tags, remote-tracking refs, earlier
    recovery refs; never this or another worktree's HEAD or private refs) gets a ref in the clone, one per tip that
    no other kept commit has as a descendant: RECOVERY_REF_PREFIX<YYYYMMDD>/<task_id>/orig-head for ORIG_HEAD,
    reflog-<n> for the rest (<YYYYMMDD>: today, UTC, from `now`), all created in one `git update-ref --stdin`
    transaction (hooks off) and read back. Returns how many recovery refs the task has, of any date or layout.
    Idempotent: a second call finds everything kept. Raises WorkspaceError (GitTimeoutError included) when anything
    cannot be read, written or verified: the caller holds (fail closed)."""
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise WorkspaceError(f"not a task id: {task_id!r}")
    prefix = f"{RECOVERY_REF_PREFIX}{_recovery_day(time.time() if now is None else now)}/{task_id}/"
    gitdir = _git(["rev-parse", "--absolute-git-dir"], cwd=path, timeout=_within(deadline, GIT_TIMEOUT_S)).strip()
    orig, logged = _recovery_candidates(path, gitdir, deadline)
    cands = list(dict.fromkeys(([orig] if orig else []) + logged))
    refs = _ref_oids(path, (), deadline)
    if cands:
        types = _object_types(path, cands, deadline)
        commits = [c for c in cands if types[c] == (c, "commit")]     # a missing object leaves nothing to keep
        keep = {oid for ref, oid in refs.items() if not ref.startswith(tuple(p + "/" for p in PRIVATE_REF_PREFIXES))}
        lost = _not_reachable(path, commits, keep, deadline)
        lost = [c for c in commits if c in lost]
        if lost:
            tips = set(lost) if len(lost) == 1 else set(_git(
                ["--no-optional-locks", "merge-base", "--independent", *lost], cwd=path,
                timeout=_within(deadline, GIT_TIMEOUT_S)).split())
            taken, n, plan = set(refs), 0, []
            for c in lost:
                if c not in tips:
                    continue
                name = prefix + "orig-head" if c == orig and prefix + "orig-head" not in taken else None
                while name is None or name in taken:
                    n += 1
                    name = f"{prefix}reflog-{n}"
                taken.add(name)
                plan.append((name, c))
            _git(["-c", "core.hooksPath=/dev/null", "update-ref", "--no-deref", "--stdin"], cwd=path,
                 timeout=_within(deadline, GIT_TIMEOUT_S), input="".join(f"create {r} {c}\n" for r, c in plan))
            made = _ref_entries(path, (prefix,), deadline)
            wrong = [r for r, c in plan if made.get(r) != (c, "")]
            if wrong:
                raise WorkspaceError(f"recovery ref(s) not written as planned: {', '.join(wrong)}")
            refs.update((r, oid) for r, (oid, _) in made.items())
    return sum(1 for ref in refs if (_recovery_ref_parts(ref) or (None, None))[1] == task_id)


def expire_recovery_refs(clone: str, now: float, deadline=None) -> dict:
    """The recovery-ref retention pass over one clone (run by the daily cleanup, under cleanup.lock, the lock every
    writer of recovery refs holds). An undated ref (99d0e9f's `<task_id>/<name>`) is first seen here: it is renamed to
    `<today>/<task_id>/<name>` in one update-ref transaction (create the new name, delete the old at its old value),
    so it gets the full retention from now and is never deleted on this run. A dated ref whose day is
    RECOVERY_REF_RETENTION_S past (recovery_ref_expired) is deleted with `git update-ref --no-deref -d <ref> <old
    value>`, so a ref that moved since it was read is not deleted. Only names under RECOVERY_REF_PREFIX in one of the
    two layouts are ever touched; hooks are off. A SYMBOLIC ref in the namespace (this module never makes one) is never
    followed, renamed or deleted: it is counted and reported (review 5, P1 #1: deleting one through the symref deleted
    the branch it named), and every write passes --no-deref, so a ref turned symbolic after it was read is written as
    itself, never through to its target. Returns {"expired": n deleted, "dated": n renamed, "symbolic": n skipped,
    "errors": [text]}. Raises GitTimeoutError past `deadline`, WorkspaceError when the refs cannot be listed."""
    out = {"expired": 0, "dated": 0, "symbolic": 0, "errors": []}
    refs = _ref_entries(clone, (RECOVERY_REF_PREFIX,), deadline)
    today, changed, failed = _recovery_day(now), 0, 0
    for ref, (oid, target) in sorted(refs.items()):
        if not ref.startswith(RECOVERY_REF_PREFIX):
            continue
        if target:
            out["symbolic"] += 1
            continue
        parts = _recovery_ref_parts(ref)
        if parts is None or not _OID_RE.fullmatch(oid):
            continue
        day, tid = parts
        if day is None:
            new = f"{RECOVERY_REF_PREFIX}{today}/{tid}/{ref[len(RECOVERY_REF_PREFIX) + len(tid) + 1:]}"
            try:
                _git(["-c", "core.hooksPath=/dev/null", "update-ref", "--no-deref", "--stdin"], cwd=clone,
                     timeout=_within(deadline, GIT_TIMEOUT_S),
                     input=f"option no-deref\ncreate {new} {oid}\noption no-deref\ndelete {ref} {oid}\n")
                out["dated"] += 1
            except GitTimeoutError:
                raise
            except WorkspaceError:
                failed += 1
        elif recovery_ref_expired(day, now):
            try:
                _git(["-c", "core.hooksPath=/dev/null", "update-ref", "--no-deref", "-d", ref, oid], cwd=clone,
                     timeout=_within(deadline, GIT_TIMEOUT_S))
                out["expired"] += 1
            except GitTimeoutError:
                raise
            except WorkspaceError:
                changed += 1
    if changed:
        out["errors"].append(f"{changed} expired recovery ref(s) could not be deleted (changed since read, or locked); "
                             "kept")
    if failed:
        out["errors"].append(f"{failed} undated recovery ref(s) could not be dated; kept undated, retried next run")
    if out["symbolic"]:
        out["errors"].append(f"{out['symbolic']} symbolic ref(s) under {RECOVERY_REF_PREFIX} (never made by the "
                             "cleanup) left alone: not followed, not renamed, not deleted; remove them by hand with "
                             "`git update-ref --no-deref -d`")
    return out


def _ref_text(full: str) -> str:
    """A private ref's or pseudo-ref's text in full (an octopus MERGE_HEAD may pass 4 KiB), or "unreadable" when it
    cannot be read or vanished since it was listed: a value _unpublished_private_refs can never prove published."""
    try:
        text = _read_state(full, cap=1 << 20)
    except StateUnreadableError:
        text = None
    return (text or "unreadable").strip()


def _private_refs(path: str, gitdir: str, deadline=None) -> dict:
    """{ref name: text} for every worktree-private ref of the worktree at `path` whose own git dir is `gitdir`: what
    `git for-each-ref` lists under PRIVATE_REF_PREFIXES (any ref backend), every file under <gitdir>/refs/ that it did
    not list (a ref git cannot parse is kept as its raw text, which _unpublished_private_refs cannot prove published),
    and the PRIVATE_PSEUDOREFS files in <gitdir>. Never follows a symlink. Raises GitTimeoutError / WorkspaceError
    (a refs tree that cannot be walked): callers hold."""
    out = {}
    listed = _git(["--no-optional-locks", "for-each-ref", "--format=%(refname) %(objectname)", *PRIVATE_REF_PREFIXES],
                  cwd=path, timeout=_within(deadline, GIT_TIMEOUT_S))
    for line in listed.splitlines():
        ref, _, oid = line.rpartition(" ")
        if ref:
            out[ref] = oid
    refs_dir, errors = os.path.join(gitdir, "refs"), []
    for directory, dirs, files in os.walk(refs_dir, followlinks=False, onerror=errors.append):
        _check_deadline(deadline, "list the worktree's private refs")
        real_dirs = []
        for name in dirs:                            # a symlink is listed as a ref (unreadable: it holds), never entered
            (files if os.path.islink(os.path.join(directory, name)) else real_dirs).append(name)
        dirs[:] = real_dirs
        for name in files:
            ref = "refs/" + os.path.relpath(os.path.join(directory, name), refs_dir).replace(os.sep, "/")
            if ref not in out:
                out[ref] = _ref_text(os.path.join(directory, name))
    errors = [e for e in errors if not (isinstance(e, FileNotFoundError) and _same_path(e.filename or "", refs_dir))]
    if errors:
        raise WorkspaceError(f"the worktree's refs cannot be walked: {type(errors[0]).__name__}")
    for name in PRIVATE_PSEUDOREFS:
        full = os.path.join(gitdir, name)
        if os.path.lexists(full):
            out[name] = _ref_text(full)
    return out


def _unpublished_private_refs(path: str, refs: dict, deadline=None) -> list:
    """The names in `refs` (_private_refs) not proven published: a value that is not object ids (a pseudo-ref may hold
    several, one per line), an object that is not a commit, or a commit not reachable from any remote-tracking ref."""
    bad = []
    for name in sorted(refs):
        oids = refs[name].split()
        if not oids or not all(_OID_RE.fullmatch(o) for o in oids):
            bad.append(name)
            continue
        for oid in oids:
            try:
                commit = _git(["rev-parse", "--verify", "--quiet", oid + "^{commit}"], cwd=path,
                              timeout=_within(deadline, GIT_TIMEOUT_S)).strip()
            except GitTimeoutError:
                raise
            except WorkspaceError:                   # missing, or not a commit (a tree, a blob): not provable
                commit = ""
            if not commit:
                bad.append(name)
                break
            ahead = _git(["rev-list", "--max-count=1", commit, "--not", "--remotes"], cwd=path,
                         timeout=_within(deadline, GIT_TIMEOUT_S))
            if ahead.strip():
                bad.append(name)
                break
    return bad


def _git_state(path: str, deadline=None) -> dict:
    """The git state a late writer in THIS worktree would change and the deletion would lose, compared like the file
    snapshot: an empty commit, a staged change or a new worktree-private ref touches no working-tree file but changes
    this. HEAD's commit and what it is attached to; the worktree's own git dir and the clone's common dir (`git
    rev-parse --git-dir --git-common-dir`); its worktree-private refs (_private_refs, autostashes included); the size,
    mtime and inode of its index file; and those of its operation and recovery state (`ops`: _op_state_files, i.e.
    rebase-merge/, rebase-apply/, sequencer/, MERGE_HEAD etc., BISECT_*, NOTES_MERGE_*, AUTO_MERGE, ORIG_HEAD and
    its own reflogs, in any letter case, so a late
    reset-and-back that leaves HEAD where it was still counts). Shared state (branches, tags, the stash, packed-refs) is left out (review 3, P2 #3; #102): every
    worktree of the clone writes it, and it survives this worktree's deletion, so a sibling task's stash, commit or
    tag never holds this one. A late commit on this worktree's own branch still moves its HEAD.
    Raises GitTimeoutError / WorkspaceError like _git()."""
    def run(args):
        return _git(["--no-optional-locks", *args], cwd=path, timeout=_within(deadline, GIT_TIMEOUT_S))
    lines = run(["rev-parse", "--git-dir", "--git-common-dir", "HEAD", "--symbolic-full-name", "HEAD"]).splitlines()
    if len(lines) != 4:
        raise WorkspaceError(f"git rev-parse gave {len(lines)} lines, not 4")
    gitdir, common = (os.path.normpath(d if os.path.isabs(d) else os.path.join(path, d)) for d in lines[:2])
    head, attached = lines[2].strip(), lines[3].strip()
    try:
        st = os.lstat(os.path.join(gitdir, "index"))
        index = (stat.S_IFMT(st.st_mode), st.st_size, st.st_mtime_ns, st.st_ino)
    except FileNotFoundError:
        index = None
    ops = []
    for rel, full in _op_state_files(gitdir, deadline):
        try:
            st = os.lstat(full)
        except FileNotFoundError:
            continue                                  # gone between listing and stat: the next snapshot differs
        except OSError as exc:
            raise WorkspaceError(f"cannot stat {rel} in the worktree's git dir: {type(exc).__name__}")
        ops.append((rel, stat.S_IFMT(st.st_mode), None if rel.endswith("/") else st.st_size,
                    None if rel.endswith("/") else st.st_mtime_ns, st.st_ino))
    return {"head": head, "attached": attached, "git_dir": gitdir, "common_dir": common,
            "private": _private_refs(path, gitdir, deadline), "index": index, "ops": frozenset(ops)}


class _Snap(tuple):
    """(files, git state) from _snapshot(): equal when both parts are equal (a plain folder's git state is None)."""
    __hash__ = None

    def __eq__(self, other):
        if not isinstance(other, tuple) or len(other) != 2:
            return NotImplemented
        return self[0] == other[0] and self[1] == other[1]

    def __ne__(self, other):
        eq = self.__eq__(other)
        return eq if eq is NotImplemented else not eq


def _is_own_dotgit(path: str, name: str) -> bool:
    """Whether the top-level entry `name` of the worktree `path` is its own .git, as the filesystem resolves the name:
    ".git" itself, or a case variant (.GIT on a case-insensitive filesystem, where `git worktree repair` rewrites it
    in place) that is the very entry path/.git opens. A variant beside a distinct .git (a case-sensitive filesystem)
    is not, and stays in the snapshot."""
    if name == ".git":
        return True
    if not _is_git_meta(name):
        return False
    try:
        return os.path.samestat(os.lstat(os.path.join(path, name)), os.lstat(os.path.join(path, ".git")))
    except OSError:
        return False


def _same_dir(a: str, b: str) -> bool:
    """_same_path, or both name one existing directory as the filesystem resolves them (a case variant of a git
    directory name on a case-insensitive filesystem)."""
    if _same_path(a, b):
        return True
    try:
        sa, sb = os.stat(a), os.stat(b)
    except OSError:
        return False
    return stat.S_ISDIR(sa.st_mode) and os.path.samestat(sa, sb)


def _same_file(a: str, b: str) -> bool:
    """_same_path, or both name one existing directory entry as the filesystem resolves them: the parents are
    _same_dir, the names match in any letter case and lstat() gives one file (a .git file, say, named through a case
    variant of its worktree's path). A hard link elsewhere never matches: the parents must be the same directory."""
    if _same_path(a, b):
        return True
    if os.path.basename(a).casefold() != os.path.basename(b).casefold() \
            or not _same_dir(os.path.dirname(a), os.path.dirname(b)):
        return False
    try:
        return os.path.samestat(os.lstat(a), os.lstat(b))
    except OSError:
        return False


def _in_dirs(path: str, dirs) -> bool:
    """Whether `path` is, as the filesystem resolves it, one of `dirs`."""
    return any(_same_dir(path, d) for d in dirs)


def _snapshot(path: str, deadline=None, git: bool = True) -> "_Snap":
    """What a late writer would change: (files, git state). `files` holds (relative path, type, size, mtime_ns,
    ctime_ns, inode) for every entry outside the regenerable caches (directories by name only, so a cache file's
    creation does not count), plus any git metadata at any depth, caches included; the worktree's own top-level .git
    (rewritten by `git worktree repair` after a move) is left out. `git state` is _git_state() for a repository
    worktree (`git`), None for a plain folder. Never follows a symlink.

    Bounded: every entry listed counts against SNAPSHOT_MAX before any filtering (a huge cache tree counts too), and
    `deadline` is checked inside the entry loops. Raises GitTimeoutError when `deadline` passes and WorkspaceError
    when the tree cannot be walked completely or has more than SNAPSHOT_MAX entries: callers hold on either."""
    out, errors, scanned = set(), [], 0
    for directory, dirs, files in os.walk(path, followlinks=False, onerror=errors.append):
        scanned += len(dirs) + len(files)
        if scanned > SNAPSHOT_MAX:
            raise WorkspaceError(f"more than {SNAPSHOT_MAX} entries")
        _check_deadline(deadline, "snapshot the worktree")
        base = os.path.relpath(directory, path)
        if base == ".":
            dirs[:] = [n for n in dirs if not _is_own_dotgit(path, n)]
            files = [n for n in files if not _is_own_dotgit(path, n)]
        real_dirs = []
        for name in dirs:
            (files if os.path.islink(os.path.join(directory, name)) else real_dirs).append(name)
        dirs[:] = real_dirs
        for name in real_dirs:
            rel = os.path.normpath(os.path.join(base, name))
            if _is_git_meta(name) or not _is_cache_path(rel):
                out.add((rel, "d"))
        for name in files:
            _check_deadline(deadline, "snapshot the worktree")
            rel = os.path.normpath(os.path.join(base, name))
            if not _is_git_meta(name) and _is_cache_path(rel):
                continue
            try:
                st = os.lstat(os.path.join(directory, name))
            except FileNotFoundError:
                continue                                # gone between listing and stat: the next snapshot differs
            except OSError as exc:
                raise WorkspaceError(f"cannot stat {rel}: {type(exc).__name__}")
            out.add((rel, stat.S_IFMT(st.st_mode), st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino))
    if errors:
        raise WorkspaceError(f"cannot be walked: {type(errors[0]).__name__}")
    return _Snap((frozenset(out), _git_state(path, deadline) if git else None))


def _snapshot_head(snap):
    """The HEAD commit a repository snapshot recorded, or None."""
    if not snap or snap[1] is None:
        return None
    return snap[1].get("head")


def _check_deadline(deadline, what: str) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise GitTimeoutError(f"no time left to {what}")


def _not_quiet(text: str):
    return _Reason("not_quiescent", f"writer quiescence not established ({text}); held rather than risk a late write")


def _quiet_assess(path: str, delays, deadline=None):
    """assess() until two clean assessments `delays[i]` seconds apart are bracketed by identical snapshots: a snapshot
    taken before the first and one taken after the second (so a file written during either assessment, or between
    them, makes them differ). Returns (ok, reason, paths, rechecks, snapshot): `snapshot` is the closing one when ok,
    for the caller to compare again just before it moves, detaches or deletes. Not ok when the files kept changing,
    could not be snapshotted, or `delays` is empty (one assessment proves nothing about writers); None as assess()
    when it ran out of time (a deadline that leaves no room for the next pause counts). Paused only while a retry can
    help: a hold for commits or an error is final at once."""
    delays = tuple(delays)
    prev = None                                       # (ok, snapshot taken before that assessment)
    ok, reason, paths, rechecks = False, _not_quiet("no pause to compare across"), [], 0
    for i in range(len(delays) + 1):
        if i:
            if deadline is not None and time.monotonic() + delays[i - 1] >= deadline:
                return None, _Reason("assess_timeout", "no time left to establish writer quiescence"), [], rechecks, None
            _sleep(delays[i - 1])
            rechecks += 1
        try:
            pre = _snapshot(path, deadline)
            ok, reason, paths = assess(path, deadline)
            post = _snapshot(path, deadline) if ok else None
        except GitTimeoutError as exc:
            return None, _Reason("assess_timeout", f"could not assess the worktree in time: {exc}"), [], rechecks, None
        except WorkspaceError as exc:
            return False, _not_quiet(f"snapshot failed: {exc}"), [], rechecks, None
        if ok is None:
            return None, reason, [], rechecks, None
        if ok and prev is not None and prev[0] is True and prev[1] == post:
            return True, reason, [], rechecks, post
        prev = (ok, pre)
        if not ok and not paths:
            return ok, reason, paths, rechecks, None
    if ok:
        return False, _not_quiet(f"its files changed across {rechecks} pause(s)" if delays else
                                 "no pause to compare across"), [], rechecks, None
    return ok, reason, paths, rechecks, None


def _same_snapshot(path: str, expect, deadline=None) -> bool:
    try:
        return _snapshot(path, deadline) == expect
    except WorkspaceError:                            # timeouts included: unknown is not "unchanged"
        return False


def _writers_running(writers_alive) -> bool:
    """True when the task's process group is alive or its state is unknown (`writers_alive` returned None or
    raised); False when there is no probe (no task process to wait for) or it says the group is gone."""
    if writers_alive is None:
        return False
    try:
        return writers_alive() is not False
    except Exception:                                 # a broken probe is not proof the writers are gone
        return True


WRITERS_RUNNING = ("the task's process group is still running, or its state is unknown; held rather than risk a "
                   "late write")


def pushed(path: str, deadline=None):
    """(True, "pushed") only after fresh remote refs prove every byte and commit is published (assess() without the
    paths).

    (False, reason): not proven published; any git or fetch failure is uncertainty too, so the caller holds the
    workspace rather than risking owner data. (None, reason): the assessment did not finish (a git call timed out, or
    `deadline` — a time.monotonic() value — left no time for one), so nothing is known either way; a caller that
    would otherwise move or delete must leave the workspace exactly as it is. `None` is falsy on purpose: a caller
    that only asks "proven pushed?" (settle) holds, which is the conservative answer.
    """
    ok, reason, _ = assess(path, deadline)
    return ok, reason


def settle(rec: dict, root: str, lock_wait=SETTLE_LOCK_WAIT_S, recheck_delays=SETTLE_RECHECK_DELAYS_S,
           writers_alive=None) -> dict:
    """Move a finished task's folder out of active/: to archive/ when it is pushed or had no repository, else to
    held/. Returns the updated record (state archived|held, or still active with `error` if the move failed, in which
    case the folder stays where it is and nothing is deleted).

    The move runs under cleanup.lock (waited for at most `lock_wait` seconds; see the lock order in the module
    docstring), so a cleanup never acts on a registry it listed before the move. When the lock stays busy the folder
    stays in active/ and the record says `settle_deferred`: the next cleanup run settles it (cleanup_archive).

    Archiving needs writer quiescence: `writers_alive` (a callable: True / None while the task's process group is
    alive or unknown, False once it is gone) must say gone, before the assessment and again under the lock; and two
    clean assessments `recheck_delays` apart must be bracketed by identical snapshots (_quiet_assess), compared again
    under the lock before the move and before HEAD is detached. Otherwise it is held. The record keeps the paths that
    held it (`held_paths`), how many reassessments ran, and a path-free `reason_code`."""
    rec = dict(rec)
    path = rec.get("path")
    if rec.get("state") != "active" or not path:
        return rec
    if not os.path.isdir(path):
        return _already_settled(rec, root)
    snap = None
    if _writers_running(writers_alive):
        ok, reason = False, _Reason("writers_running", WRITERS_RUNNING)
    elif rec.get("kind") == "repo":
        try:
            if os.path.isdir(rec.get("repo_dir") or ""):
                protect_clone(rec["repo_dir"])          # before pushed()'s fetch, which can start an auto-gc
        except WorkspaceError as exc:
            unparseable = _unparseable_config(rec["repo_dir"])
            if unparseable is None:                     # a timeout or a busy config lock: the next cleanup retries
                rec.update(error=f"not settled: {exc}", settle_deferred=True)
                return rec
            ok, reason = False, unparseable
        else:
            ok, reason, paths, rechecks, snap = _quiet_assess(path, recheck_delays)
            rec.pop("held_paths", None)
            if paths:
                rec["held_paths"] = paths
            if rechecks:
                rec["settle_rechecks"] = rechecks
    else:
        ok = not _contains_git_entry(path)
        reason = _Reason("no_repository", "no repository") if ok else \
            _Reason("nested_git", "plain folder contains a nested .git entry")
    try:
        with _cleanup_lock(root, timeout=lock_wait):
            if ok and _writers_running(writers_alive):
                ok, reason, snap = False, _Reason("writers_running", WRITERS_RUNNING), None
            return _move_settled(rec, root, bool(ok), reason, snapshot=snap)
    except CleanupBusyError as exc:                     # only __enter__ raises it: nothing was moved
        rec.update(error=f"not settled yet, left in active/ for the next cleanup to settle: {exc}",
                   settle_deferred=True)
        return rec


def _already_settled(rec: dict, root: str) -> dict:
    """The active folder is gone: when the index says the task was settled since (a deferred settle the cleanup
    completed) and that folder exists, that record is the answer; otherwise the folder is really missing."""
    done = read_index(root).get(rec.get("task_id"))
    if isinstance(done, dict) and done.get("state") in ("archived", "held") and isinstance(done.get("path"), str) \
            and os.path.isdir(done["path"]):
        return dict(done)
    return {**rec, "state": "missing", "settled_at": time.time(), "reason": "the working folder no longer exists"}


def _move_settled(rec: dict, root: str, ok: bool, reason: str, snapshot=None) -> dict:
    """settle()'s move, under cleanup.lock: rename into archive/ or held/, then repair the clone's registry entry
    (fixed cap). A failed repair is recorded as `repair_error` and is not rolled back: the folder is where its state
    says, and the stale entry is repaired by the next cleanup or start (it is never pruned, see the module docstring).

    A repository worktree goes to archive/ only with `snapshot` (_quiet_assess's closing one) still matching just
    before the move, and its HEAD is detached only if it still matches after the move; a change before the move holds
    it, a change after moves it on from archive/ to held/ with its branch still checked out."""
    path = rec["path"]
    if not os.path.isdir(path):
        return _already_settled(rec, root)
    if ok and rec.get("kind") == "repo" and (snapshot is None or not _same_snapshot(path, snapshot)):
        ok, reason = False, _not_quiet("its files changed after the last assessment, before the move")
    if ok and rec.get("kind") == "repo":
        # Review 4, #2: what only ORIG_HEAD or this worktree's reflogs reach gets a recovery ref in the clone before
        # the worktree may be archived (and so, three days later, deleted). No ref, no archive: fail closed. The
        # post-move snapshot comparison (reflogs and ORIG_HEAD included) catches a write after this point.
        try:
            rec["recovery_refs"] = preserve_recovery_refs(path, rec.get("task_id"))
        except StateUnreadableError as exc:
            ok, reason = False, _unreadable_reason(exc)
        except WorkspaceError as exc:
            ok, reason = False, _Reason("recovery_refs_failed", "commits reachable only from ORIG_HEAD or the "
                                        f"worktree's reflog could not be kept by a recovery ref ({exc})")
    dest_dir = os.path.join(root, "archive" if ok else "held")
    dest = os.path.join(dest_dir, rec["task_id"])
    try:
        os.makedirs(dest_dir, exist_ok=True)
        if os.path.lexists(dest):
            raise WorkspaceError(f"{dest} already exists")
        os.rename(path, dest)
    except (OSError, WorkspaceError) as exc:
        rec["error"] = f"could not move {path} to {dest}: {exc}"
        return rec
    for key in ("error", "settle_deferred", *_REPAIR_FIELDS):    # the repair below decides these afresh
        rec.pop(key, None)
    rec.update(state="archived" if ok else "held", path=dest, settled_at=time.time(), reason=str(reason),
               reason_code=reason_code(reason))
    _repair_settled(rec, dest)
    if not (ok and rec.get("kind") == "repo"):
        return rec
    sha = _snapshot_head(snapshot)
    if not _same_snapshot(dest, snapshot):
        # A late write after the move (a file, a commit, a private ref, a staged change): not detached (the branch
        # stays held by it), and on to held/, never deleted.
        return _move_on_to_held(rec, root, dest, _not_quiet(
            "its files or git state changed after the move to archive/; moved on to held/ without detaching HEAD"))
    if rec.get("registry_conflict") or rec.get("repair_error"):
        # #93 round 4: no git operation through a .git that may name another worktree's admin dir: detaching "this"
        # HEAD would detach that worktree's, freeing its branch. The branch stays held here until the entry is fixed.
        rec["detached"] = False
        rec["detach_error"] = ("HEAD not detached: the registry entry was not repaired after the move, so its .git "
                               "may name another worktree's admin dir; nothing was run through it")
        return rec
    # The assessed commit, re-checked on the remote right before the detach, then the whole state once more: the
    # detach goes to exactly that commit (update-ref's old-value check refuses any other).
    code, why = "not_published", (_published_at(dest, sha) if sha else "the assessment recorded no HEAD commit")
    if why is None and not _same_snapshot(dest, snapshot):
        code, why = "not_quiescent", "its files or git state changed while the remote was re-checked"
    if why is not None:
        return _move_on_to_held(rec, root, dest, _Reason(
            code, f"not detached: {why}; moved on to held/ without detaching HEAD"))
    # Pushed work: free the branch for the next task (the commit stays checked out, detached). Held work keeps its
    # branch, so a new task cannot start on it while it is unpushed. A failed detach loses nothing: the worktree
    # stays archived and attached, the reason is recorded here and in index.jsonl, and the cleanup reassesses it in
    # full (quarantined) before any deletion.
    why = _detach_head(dest, expect=sha)
    if why:
        rec["detach_error"] = why
    else:
        rec.update(detached=True, detached_at=sha)
    return rec


def _move_on_to_held(rec: dict, root: str, dest: str, late) -> dict:
    """settle()'s second move, archive/ -> held/, for a worktree that changed (or lost its remote proof) after its
    move into archive/. HEAD is not detached. If the move fails it stays archived and attached; the cleanup reassesses
    it before any deletion."""
    held = os.path.join(root, "held", rec["task_id"])
    try:
        os.makedirs(os.path.dirname(held), exist_ok=True)
        if os.path.lexists(held):
            raise WorkspaceError(f"{held} already exists")
        os.rename(dest, held)
    except (OSError, WorkspaceError) as exc:
        rec.update(detached=False, detach_error=f"HEAD not detached: {late}; and it could not be moved to held/ "
                                                f"({exc}), so the cleanup reassesses it before any deletion")
        return rec
    for key in _REPAIR_FIELDS + ("registry_conflict",):
        rec.pop(key, None)
    rec.update(state="held", path=held, reason=str(late), reason_code=late.code)
    _repair_settled(rec, held)
    return rec


def _repair_settled(rec: dict, dest: str) -> None:
    repo_dir = rec.get("repo_dir")
    if rec.get("kind") == "repo" and isinstance(repo_dir, str) and os.path.isdir(repo_dir):
        try:
            _repair_worktree(dest, repo_dir)
        except RegistryConflictError as exc:
            rec["registry_conflict"] = str(exc)
        except WorkspaceError as exc:
            rec["repair_error"] = (f"moved to {dest} but `git worktree repair` failed ({exc}); the clone's registry "
                                   "still names the old path until the next cleanup or start repairs it")


# --- index.jsonl: one line per task ------------------------------------------------------------------------------

def index_path(root: str) -> str:
    return os.path.join(root, "index.jsonl")


def read_index(root: str) -> dict:
    """{task_id: record}; a line that is not a JSON object with a task_id is skipped (it is reported by cleanup)."""
    out = {}
    try:
        with open(index_path(root), encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and isinstance(rec.get("task_id"), str):
                    out[rec["task_id"]] = rec
    except FileNotFoundError:
        pass
    return out


def update_index(root: str, rec: dict) -> None:
    """Replace (or add) the task's line, atomically, under index.lock (the runner and a cleanup may write at once)."""
    if not isinstance(rec.get("task_id"), str):
        raise WorkspaceError("an index record needs a task_id")

    def replace(recs):
        recs[rec["task_id"]] = {k: v for k, v in rec.items() if k != "error"} if "error" not in rec else dict(rec)
        return True
    _index_transaction(root, replace)


def _index_transaction(root: str, change) -> None:
    """Read index.jsonl, apply change(recs) (which edits the dict in place and returns whether to write) and write it
    back, all under index.lock: a read-modify-write no other writer can interleave with."""
    lock = os.open(os.path.join(root, "index.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        recs = read_index(root)
        if not change(recs):
            return
        fd, tmp = tempfile.mkstemp(prefix=".index.", suffix=".tmp", dir=root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for tid in sorted(recs):
                    f.write(json.dumps(recs[tid], sort_keys=True) + "\n")
            os.replace(tmp, index_path(root))
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(lock)


# --- cleanup: archive/ only -------------------------------------------------------------------------------------

def _open_dir(path: str, *, dir_fd=None) -> int:
    """Open a real directory without following its final component."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    return os.open(path, flags, dir_fd=dir_fd)


def _same_entry(fd: int, path: str) -> bool:
    """Whether path still names the directory held by fd (all ancestors included)."""
    try:
        current = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    opened = os.fstat(fd)
    return (current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino)


def _remove_tree_fd(directory_fd: int) -> None:
    """Remove a directory's contents relative to an already verified descriptor, never through a symlink."""
    for name in os.listdir(directory_fd):
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            child_fd = _open_dir(name, dir_fd=directory_fd)
            try:
                opened = os.fstat(child_fd)
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise WorkspaceError(f"directory entry {name!r} changed while opening it")
                _remove_tree_fd(child_fd)
            finally:
                os.close(child_fd)
            os.rmdir(name, dir_fd=directory_fd)
        else:
            os.unlink(name, dir_fd=directory_fd)


def _contains_git_entry(path: str) -> bool:
    """Find a .git entry (any case, file or directory: _is_git_meta) at any depth without traversing symlinks. A tree
    that cannot be walked, or has more than SNAPSHOT_MAX entries, counts as containing one (it holds)."""
    errors, scanned = [], 0
    for directory, dirs, files in os.walk(path, followlinks=False, onerror=errors.append):
        scanned += len(dirs) + len(files)
        if scanned > SNAPSHOT_MAX or any(_is_git_meta(n) for n in (*dirs, *files)):
            return True
        dirs[:] = [name for name in dirs if not os.path.islink(os.path.join(directory, name))]
    return bool(errors)


def _fd_contains_git_entry(directory_fd: int, _scanned=None) -> bool:
    """_contains_git_entry through descriptors: True (holds) on a .git entry or past SNAPSHOT_MAX entries."""
    scanned = [0] if _scanned is None else _scanned
    names = os.listdir(directory_fd)
    scanned[0] += len(names)
    if scanned[0] > SNAPSHOT_MAX:
        return True
    for name in names:
        if _is_git_meta(name):
            return True
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            child_fd = _open_dir(name, dir_fd=directory_fd)
            try:
                if _fd_contains_git_entry(child_fd, scanned):
                    return True
            finally:
                os.close(child_fd)
    return False


# --- worktree registry: protect, repair, remove one entry (never `git worktree prune`) ----------------------------

_PROTECT_CONFIG = (("gc.worktreePruneExpire", "never"), ("gc.auto", "0"), ("gc.autoDetach", "false"),
                   ("maintenance.auto", "false"))


def protect_clone(repo_dir: str) -> None:
    """Set gc.worktreePruneExpire=never in the clone's own config, so no gc ever prunes a worktree admin dir whose path
    is missing, and turn automatic gc and maintenance off (gc.auto=0, gc.autoDetach=false, maintenance.auto=false):
    gc's worktree prune also drops duplicate registry entries whatever the expiry, so the auto-gc a fetch or commit
    can start must never run in a managed clone (#93 round 4). Idempotent: each key is written only when its local
    value differs.

    Nothing else is needed: with every admin dir kept, gc treats each worktree's HEAD and index as roots, so an
    unpublished commit on a held worktree's HEAD (or staged in its index) stays reachable whatever gc.pruneExpire
    says. Its reflog is NOT a permanent root: a commit reachable only from expired reflog entries (committed, then
    reset away) is lost to git's normal reflog expiry (gc.reflogExpire*), as in any repository. That is acceptable
    because held work's commits are on its HEAD."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for key, value in _PROTECT_CONFIG:
        try:
            have = subprocess.run([GIT, "config", "--local", "--get", key], cwd=repo_dir,
                                  capture_output=True, text=True, timeout=GIT_TIMEOUT_S, env=env).stdout.strip()
        except FileNotFoundError:
            raise WorkspaceError("git is not installed or not on PATH on this execution host") from None
        except subprocess.TimeoutExpired:
            raise GitTimeoutError(f"git config did not finish within {GIT_TIMEOUT_S:g} s") from None
        if have != value:
            _git(["config", "--local", key, value], cwd=repo_dir)


def _unparseable_config(repo_dir: str):
    """The held reason when the clone's own config file does not parse, else None (#182, owner 2026-12-03). Such a
    clone can be neither protected nor assessed, and no retry repairs it, so its worktree goes to held/ unassessed
    instead of waiting in active/; nothing is deleted and the config is not touched. Any other failure to protect is
    None: it may pass, so the settle stays deferred. git gets only the file's bytes, outside the clone and without the
    host's own config, so its "bad config" can only be about this file."""
    config = os.path.join(repo_dir, ".git", "config")
    try:
        data = _read_nofollow(config)
        if data is None:
            return None
        p = subprocess.run([GIT, "config", "--file", "-", "--no-includes", "--list", "-z"], input=data, cwd=os.sep,
                           capture_output=True, timeout=GIT_TIMEOUT_S,
                           env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C",
                                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
    except (_NotPlain, OSError, subprocess.TimeoutExpired):
        return None                                     # not known to be unparseable: the caller keeps its deferral
    why = p.stderr.decode("utf-8", "replace").strip()
    if p.returncode == 0 or "bad config" not in why:
        return None
    return _Reason("clone_protection_failed", f"the clone's git config {config} cannot be parsed, so could not protect "
                   f"the clone or assess the work: {why[-300:]}")


def _same_path(a: str, b: str) -> bool:
    return os.path.normpath(a) == os.path.normpath(b) or os.path.realpath(a) == os.path.realpath(b)


def _parse_gitfile(text: str, base: str):
    """The path in a `gitdir: <path>` line (relative paths, as worktree.useRelativePaths writes them, resolved
    against `base`), or None."""
    line = text.split("\n", 1)[0].strip()
    if line.startswith("gitdir: "):
        line = line[len("gitdir: "):]
    if not line:
        return None
    return os.path.normpath(line if os.path.isabs(line) else os.path.join(base, line))


def _read_small(path: str, dir_fd=None):
    """A regular file's text (at most 4 KiB), never through a symlink; None when it is missing or not a regular file."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        return os.read(fd, 4096).decode("utf-8", "replace")
    finally:
        os.close(fd)


def _clone_of_admin(admin: str, root: str):
    """The managed clone <root>/repos/<name> whose .git/worktrees/ holds `admin`, else None (never a foreign repo)."""
    worktrees = os.path.dirname(admin)
    dot_git = os.path.dirname(worktrees)
    clone = os.path.dirname(dot_git)
    # Any letter case, when it is the clone's own .git/worktrees as the filesystem resolves it (round 10 audit).
    if os.path.basename(worktrees).casefold() != "worktrees" or os.path.basename(dot_git).casefold() != ".git":
        return None
    if (os.path.basename(worktrees), os.path.basename(dot_git)) != ("worktrees", ".git") \
            and not _same_dir(worktrees, os.path.join(clone, ".git", "worktrees")):
        return None
    if not _same_dir(os.path.dirname(clone), os.path.join(root, "repos")):
        return None
    return clone


def _registry_names(path: str, admin: str) -> bool:
    """Whether the admin dir's `gitdir` file names path/.git."""
    text = _read_small(os.path.join(admin, "gitdir"))
    recorded = None if text is None else _parse_gitfile(text, admin)
    return recorded is not None and _same_file(recorded, os.path.join(path, ".git"))


class RegistryConflictError(WorkspaceError):
    """A worktree's .git file names an admin dir that another existing worktree validly owns (its `gitdir` backlink
    names that worktree, whose own .git file names the admin dir back). Repairing would hand the owner's admin dir
    (HEAD, index, reflogs) to the impostor, and a later deletion of the impostor would delete it (#93 round 3)."""


def _gitfile_admin(worktree: str):
    """The admin dir a worktree's .git file names (no-follow read), or None."""
    text = _read_small(os.path.join(worktree, ".git"))
    return None if text is None else _parse_gitfile(text, worktree)


def _valid_owner(admin: str, path: str):
    """The worktree, other than `path`, that validly owns `admin`: the admin dir's `gitdir` names it and its own .git
    file names the admin dir back. None when the backlink names `path`, is missing, or no longer points back."""
    text = _read_small(os.path.join(admin, "gitdir"))
    recorded = None if text is None else _parse_gitfile(text, admin)
    if recorded is None or _same_file(recorded, os.path.join(path, ".git")):
        return None
    owner = os.path.dirname(recorded)
    back = _gitfile_admin(owner)
    if back is not None and _same_dir(back, admin):
        return owner
    return None


def _repair_worktree(path: str, repo_dir: str) -> None:
    """Point the clone's registry at a worktree's current path, and check that it does. Local and fast; it gets its own
    fixed cap, never the cleanup budget. Raises WorkspaceError (GitTimeoutError included) when it did not succeed.
    Even then nothing is lost: the entry is only stale, and the next repair_registry() run tries again.

    Raises RegistryConflictError, and runs nothing, when the admin dir is validly owned by another existing worktree:
    only a backlink whose target is missing or no longer points back is ever rewritten."""
    admin = _gitfile_admin(path)
    if admin is not None:
        owner = _valid_owner(admin, path)
        if owner is not None:
            raise RegistryConflictError(
                f"{path}/.git names the admin dir {admin}, which belongs to the existing worktree {owner} (its "
                f"backlink names {owner} and {owner}/.git names it back); not repaired, nothing touched: {path}'s .git "
                "file is wrong and needs the owner's attention; fix it before anyone runs `git gc` or `git worktree "
                f"prune` in {repo_dir}, which drop a duplicate registry entry even with gc.worktreePruneExpire=never")
    _git(["worktree", "repair", "--", path], cwd=repo_dir, timeout=GIT_TIMEOUT_S)
    text = _read_small(os.path.join(path, ".git"))
    admin = None if text is None else _parse_gitfile(text, path)
    if admin is None or not _registry_names(path, admin):
        raise WorkspaceError(f"`git worktree repair` ran but the registry still does not name {path}")


def _repair_backoff(failures: int) -> float:
    """Seconds before an entry whose repair failed `failures` times in a row is tried again."""
    return min(REPAIR_BACKOFF_BASE_S * 2 ** max(0, failures - 1), REPAIR_BACKOFF_MAX_S)


def repair_registry(root: str, repo_dir=None, deadline=None, now=None) -> dict:
    """Repair the registry entry of every worktree under active/, archive/ or held/ (of `repo_dir` only, when given)
    whose admin dir names another path: a move whose repair failed or never ran. Returns {"repaired": [...],
    "errors": [...], "skipped": [...]}; an error is loud but not destructive (the entry stays stale until a later run).

    Never steals an admin dir: an entry whose admin dir another existing worktree validly owns is not repaired; it is
    an error naming both paths, recorded as `registry_conflict` in its index record (RegistryConflictError).

    Bounded (#93 round 3): `deadline` (time.monotonic()) is checked before each repair, and a repair, once started,
    keeps its own fixed cap; entries not reached are `skipped` (not an error; the next run reaches them). Each entry is
    tried at most once per run. A failed repair is recorded in its index record (`repair_failures`, `repair_next_at`,
    exponential backoff), entries in backoff are skipped until then, and the entries with the fewest failures go
    first, so one entry that always hangs cannot take every run's budget. Success clears all of these fields."""
    now = time.time() if now is None else now
    out = {"repaired": [], "errors": [], "skipped": []}
    index = read_index(root)
    todo = []
    for sub in ("active", "archive", "held"):
        layout = os.path.join(root, sub)
        try:
            if not stat.S_ISDIR(os.lstat(layout).st_mode):
                continue
            names = sorted(os.listdir(layout))
        except OSError:
            continue
        for name in names:
            if not TASK_ID_RE.fullmatch(name):
                continue
            path = os.path.join(layout, name)
            try:
                if not stat.S_ISDIR(os.lstat(path).st_mode):
                    continue
            except OSError:
                continue
            admin = _gitfile_admin(path)
            clone = None if admin is None else _clone_of_admin(admin, root)
            if clone is None or (repo_dir is not None and not _same_dir(clone, repo_dir)):
                continue                         # a plain folder, a nested repo, or another clone's worktree
            rec = index.get(name)
            rec = rec if isinstance(rec, dict) and rec.get("path") == path else None
            if _registry_names(path, admin):
                if rec is not None and any(k in rec for k in _REPAIR_FIELDS):
                    _note_repair(root, name, path, {"repaired_at": now}, clear=True)
                continue
            failures = rec.get("repair_failures", 0) if rec is not None else 0
            failures = failures if isinstance(failures, int) else 0
            # unindexed entries (no backoff can be recorded for them) go last
            todo.append((rec is None, failures, sub, name, path, admin, clone, rec))
    todo.sort(key=lambda t: t[:4])
    for _, failures, sub, name, path, admin, clone, rec in todo:
        next_at = rec.get("repair_next_at") if rec is not None else None
        if isinstance(next_at, (int, float)) and next_at > now:
            out["skipped"].append(f"{name}: registry repair of {path} backing off after {failures} failure(s) until "
                                  f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(next_at))}")
            continue
        if not os.path.isdir(admin):
            out["errors"].append(f"{name}: {path} names the admin dir {admin}, which does not exist; "
                                 "its registry entry cannot be repaired")
            continue
        if deadline is not None and time.monotonic() >= deadline:
            out["skipped"].append(f"{name}: registry repair of {path} not started: no budget left this run")
            continue
        try:
            _repair_worktree(path, clone)
        except RegistryConflictError as exc:
            out["errors"].append(f"{name}: {exc}")
            if rec is not None:
                _note_repair(root, name, path, {"registry_conflict": str(exc)})
            continue
        except WorkspaceError as exc:
            failures += 1
            wait = _repair_backoff(failures)
            out["errors"].append(f"{name}: the registry of {clone} does not name {path} and could not be repaired "
                                 f"({exc}); not destructive, retried in {wait:g} s or later")
            if rec is not None:
                _note_repair(root, name, path, {"repair_failures": failures, "repair_next_at": now + wait,
                                                "repair_error": f"registry repair failed ({exc}); stale, not destructive"})
            continue
        out["repaired"].append(path)
        if rec is not None:
            _note_repair(root, name, path, {"repaired_at": now}, clear=True)
    return out


def _note_repair(root: str, name: str, path: str, fields: dict, clear: bool = False) -> None:
    """Merge repair bookkeeping into the task's CURRENT index record in one transaction under index.lock (#93 round
    4): only the repair fields (and `repaired_at`) are written, so a field the runner wrote meanwhile, such as
    `settle_deferred`, is never erased. Skipped when the record no longer names `path`."""
    def merge(recs):
        rec = recs.get(name)
        if not isinstance(rec, dict) or rec.get("path") != path:
            return False
        if clear:
            for k in _REPAIR_FIELDS:
                rec.pop(k, None)
        rec.update(fields)
        return True
    _index_transaction(root, merge)


_REPAIR_FIELDS = ("repair_error", "repair_failures", "repair_next_at", "registry_conflict")


def _other_referrer(admin: str, path: str, repo_dir: str, root: str):
    """Another existing worktree whose .git file names `admin`: any entry of active/, archive/ or held/ other than
    `path`, or the clone itself. None when there is none."""
    candidates = [repo_dir]
    for sub in ("active", "archive", "held"):
        layout = os.path.join(root, sub)
        try:
            if stat.S_ISDIR(os.lstat(layout).st_mode):
                candidates += [os.path.join(layout, n) for n in sorted(os.listdir(layout))]
        except OSError:
            continue
    for cand in candidates:
        if _same_dir(cand, path):
            continue
        named = _gitfile_admin(cand)
        if named is not None and _same_dir(named, admin):
            return cand
    return None


class _AdminDir:
    """The admin dir of exactly one worktree, opened through no-follow descriptors before the worktree is deleted:
    resolved from the worktree's own .git file, required to sit in <repo_dir>/.git/worktrees/, to name the
    worktree's path in its `gitdir` file, and to be named by no other existing worktree's .git file (under active/,
    archive/ or held/, or the clone's own top level). Raises WorkspaceError otherwise (the caller then deletes nothing):
    a backlink alone is not proof of ownership, since a wrong repair could have rewritten it (#93 round 3)."""

    def __init__(self, entry_fd: int, path: str, repo_dir: str, root: str, named=None):
        # `named`: the path the admin dir's backlink must name, when it is not `path` (a quarantined worktree is
        # deleted from archive/.deleting-<id>-<nonce>, and its registry entry still names archive/<id>).
        named = path if named is None else named
        self.fds = []
        try:
            text = _read_small(".git", dir_fd=entry_fd)
            admin = None if text is None else _parse_gitfile(text, path)
            if admin is None:
                raise WorkspaceError(f"{path} has no readable .git file naming its admin dir")
            if not _same_dir(os.path.dirname(admin), os.path.join(repo_dir, ".git", "worktrees")):
                raise WorkspaceError(f"{path}'s admin dir {admin} is not inside {repo_dir}/.git/worktrees")
            self.name = os.path.basename(admin)
            if self.name in ("", ".", "..") or "/" in self.name:
                raise WorkspaceError(f"{path}'s admin dir name {self.name!r} is not a plain name")
            fd = _open_dir(repo_dir)
            self.fds.append(fd)
            for part in (".git", "worktrees"):
                fd = _open_dir(part, dir_fd=fd)
                self.fds.append(fd)
            self.worktrees_fd = fd
            self.fd = _open_dir(self.name, dir_fd=fd)
            self.fds.append(self.fd)
            recorded = _read_small("gitdir", dir_fd=self.fd)
            recorded = None if recorded is None else _parse_gitfile(recorded, admin)
            if recorded is None or not _same_file(recorded, os.path.join(named, ".git")):
                raise WorkspaceError(f"the admin dir {admin} names {recorded}, not {named}; it is left alone")
            other = _other_referrer(admin, path, repo_dir, root)
            if other is not None:
                raise WorkspaceError(f"the admin dir {admin} is also named by the existing worktree {other}'s .git "
                                     f"file; neither {path} nor the admin dir is deleted")
        except BaseException:
            self.close()
            raise

    def remove(self) -> None:
        _remove_tree_fd(self.fd)
        os.rmdir(self.name, dir_fd=self.worktrees_fd)

    def close(self) -> None:
        for fd in reversed(self.fds):
            os.close(fd)
        self.fds = []


def _hold_changed_archive(root: str, archive_fd: int, name: str, rec: dict, reason: str, now: float,
                          src=None) -> dict:
    """Move a newly changed archived worktree to held/ using anchored source and destination descriptors, then repair
    the clone's registry so it names the new path (fixed cap, never the cleanup budget). There is no rollback: held/
    is never deleted from, so it is the safe place to be, and a failed repair only leaves a stale registry entry,
    which nothing prunes (module docstring). The failure is recorded in the index (`repair_error`) and raised for
    the cleanup report; the next cleanup or start repairs the entry and clears it. `src` is the entry's name in
    archive/ when it is not `name` (a quarantined worktree)."""
    held_path = os.path.join(root, "held", name)
    held_fd = _open_dir(os.path.join(root, "held"))
    try:
        try:
            os.stat(name, dir_fd=held_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise WorkspaceError(f"held/{name} already exists; archived workspace was not deleted")
        os.rename(src or name, name, src_dir_fd=archive_fd, dst_dir_fd=held_fd)
    finally:
        os.close(held_fd)
    updated = {**rec, "state": "held", "path": held_path, "settled_at": now, "reason": str(reason),
               "reason_code": reason_code(reason)}
    repo_dir = rec.get("repo_dir")
    failure = None
    if rec.get("kind") == "repo" and isinstance(repo_dir, str) and os.path.isdir(repo_dir):
        try:
            _repair_worktree(held_path, repo_dir)
        except WorkspaceError as exc:
            failure = exc
            updated["repair_error"] = (f"moved to held/ but `git worktree repair` failed ({exc}); the next cleanup "
                                       "or start repairs the registry entry")
    update_index(root, updated)
    if failure is not None:
        raise WorkspaceError(f"held, but `git worktree repair` of {held_path} failed ({failure}); its registry entry "
                             "is stale (not destructive) until the next cleanup or start repairs it")
    return updated


# A worktree being deleted is first renamed to archive/.deleting-<task_id>-<nonce> (review of held-settle-fix, P1 #1).
_QUARANTINE_PREFIX = ".deleting-"
_QUARANTINE_RE = re.compile(r"\.deleting-(t\d{14}-[0-9a-f]{8})-[0-9a-f]{8,32}")
_after_quarantine = None    # test seam: called with the quarantine path right after the rename, before the re-check


def _cleanup_entry(root: str, archive_fd: int, name: str, tid: str, rec: dict, now: float, deadline, out) -> bool:
    """Assess one old archive entry and delete it only when everything is proven published and nothing changed.
    Returns True when it was deleted, False when it was kept (held, timed out, or left alone); raises WorkspaceError /
    OSError for the cleanup report (nothing deleted). `name` is the entry in archive/: <tid>, or a quarantine leftover
    .deleting-<tid>-<nonce> from a run that crashed mid-deletion, which is never deleted by its name alone: it gets
    the same full assessment as any archived worktree.

    The steps, for an entry still at archive/<tid>:
      1. assess: a repository worktree needs two clean assessments CLEANUP_QUIESCE_S apart bracketed by identical
         snapshots of its files and its git state (_quiet_assess), then its admin dir resolved (_AdminDir) and one
         more identical snapshot; a plain folder needs no .git entry, and its file snapshot is taken.
      2. quarantine: an atomic rename, on the same file system, to archive/.deleting-<tid>-<nonce>. From here a
         writer that reaches the tree by its path (archive/<tid>/...) fails: the path no longer exists.
      3. re-assess the quarantined tree in full: a repository worktree must still be published (assess()) with its
         snapshot (files and git state) identical before and after that assessment and to step 1's; a plain folder
         must still have no .git entry and the same file snapshot. Any difference moves it to held/<tid>.
      4. delete through the descriptor opened in step 1 (never through a path), then its admin dir alone. If
         archive/<tid> exists again afterwards (a writer recreated it), that new entry is moved to held/.
    Known limit, accepted by the owner (2026-11-14, review 3 P1 #1; module docstring): the quarantine excludes
    writers that reach the tree by its path, not a process that already holds a descriptor inside it (an open file
    or directory, its current directory). Such a process can still write between step 3 and step 4, and that write
    is deleted: no lock can exclude a descriptor opened before it. Archiving needed the task's process group
    confirmed gone at settle, ARCHIVE_AGE_S (three days) earlier, so such a process would have to have left the group
    and kept a descriptor into a clean, pushed copy for those three days. No test claims otherwise.

    An assessment that runs out of the cleanup budget is an unknown: nothing is deleted or held on it, and a
    quarantined entry is renamed back to archive/<tid> (or, if that fails, left for the next run to re-assess)."""
    archive = os.path.join(root, "archive")
    orig = os.path.join(archive, tid)
    path = os.path.join(archive, name)
    quarantined = name != tid
    kind = rec.get("kind")
    entry_fd = admin = None

    def hold(reason, hold_rec=None):
        _hold_changed_archive(root, archive_fd, tid, hold_rec or rec, reason, now, src=name)
        return False

    try:
        entry_fd = _open_dir(name, dir_fd=archive_fd)
        if not _same_entry(entry_fd, path):
            raise WorkspaceError("archive path changed after it was opened; refusing deletion")
        if kind == "repo":
            ok, reason, paths, _, snap = _quiet_assess(path, (CLEANUP_QUIESCE_S,), deadline=deadline)
            if not _same_entry(entry_fd, path):
                raise WorkspaceError("archive path changed during reassessment; refusing deletion")
            if ok is None:
                # Timed out: nothing is known about the worktree, so it is neither deleted nor moved. Not an error
                # either (the daily job exits non-zero on errors): a later run reassesses it.
                out["timed_out"].append(f"{name}: {reason}")
                return False
            if not ok:
                return hold(reason, {**rec, "held_paths": paths} if paths else rec)
            if not isinstance(rec.get("repo_dir"), str):
                raise WorkspaceError("its record names no clone; refusing deletion")
            # Resolved and checked before anything is deleted: a worktree whose admin dir cannot be proven its own
            # is not deleted at all. Its backlink names archive/<tid>, also for a quarantine leftover.
            admin = _AdminDir(entry_fd, path, rec["repo_dir"], root, named=orig)
        else:
            if _fd_contains_git_entry(entry_fd):
                return hold(_Reason("nested_git", "plain folder contains a nested .git entry"))
            snap = None
        try:
            final = _snapshot(path, deadline, git=kind == "repo")
        except GitTimeoutError as exc:
            out["timed_out"].append(f"{name}: {exc}")
            return False
        except WorkspaceError as exc:
            return hold(_not_quiet(f"{exc}; checked immediately before deletion"))
        if not _same_entry(entry_fd, path):
            raise WorkspaceError("archive path changed during the final check; refusing deletion")
        if snap is not None and final != snap:
            return hold(_not_quiet("its files or git state changed after the assessment; checked immediately before "
                                   "deletion"))
        snap = final
        if kind == "repo":
            # Review 4, #2: recovery refs for what only ORIG_HEAD or the worktree's reflogs reach, before anything is
            # deleted (idempotent after settle's; covers worktrees archived before recovery refs existed). The
            # quarantine re-check below compares the snapshot, reflogs included, once more.
            try:
                rec = {**rec, "recovery_refs": preserve_recovery_refs(path, tid, deadline)}
            except GitTimeoutError as exc:
                out["timed_out"].append(f"{name}: {exc}")
                return False
            except StateUnreadableError as exc:
                return hold(_unreadable_reason(exc))
            except WorkspaceError as exc:
                return hold(_Reason("recovery_refs_failed", "commits reachable only from ORIG_HEAD or the worktree's "
                                    f"reflog could not be kept by a recovery ref ({exc})"))
        if not quarantined:
            qname = f"{_QUARANTINE_PREFIX}{tid}-{os.urandom(8).hex()}"
            os.rename(name, qname, src_dir_fd=archive_fd, dst_dir_fd=archive_fd)
            name, path, quarantined = qname, os.path.join(archive, qname), True
            if not _same_entry(entry_fd, path):
                raise WorkspaceError(f"the quarantined entry {qname} is not the directory that was assessed; "
                                     "refusing deletion")
            if _after_quarantine is not None:
                _after_quarantine(path)
            changed = _requarantine_check(path, entry_fd, kind, snap, deadline)
            if changed is None:
                _unquarantine(archive_fd, name, tid, out)
                return False
            if changed:
                return hold(_not_quiet(f"{changed}; checked in quarantine immediately before deletion"))
        _remove_tree_fd(entry_fd)
        os.close(entry_fd)
        entry_fd = None
        os.rmdir(name, dir_fd=archive_fd)
        if admin is not None:
            # After the files: a crash in between leaves only a stale entry (never pruned, harmless).
            try:
                admin.remove()
            except OSError as exc:
                out["errors"].append(f"{tid}: deleted, but its admin dir in {rec['repo_dir']}/.git/worktrees "
                                     f"was not removed ({exc}); stale, harmless")
    finally:
        if entry_fd is not None:
            os.close(entry_fd)
        if admin is not None:
            admin.close()
    update_index(root, {**rec, "state": "deleted", "deleted_at": now})
    _hold_reappeared(root, archive_fd, tid, rec, now, out)
    return True


def _requarantine_check(path: str, entry_fd: int, kind, snap, deadline):
    """Step 3 of _cleanup_entry: what changed in the quarantined tree (a string), "" when nothing did, None when the
    budget ran out (unknown)."""
    try:
        if kind == "repo":
            pre = _snapshot(path, deadline)
            ok, reason, _ = assess(path, deadline)
            if ok is None:
                return None
            post = _snapshot(path, deadline)
            if not ok:
                return f"it is no longer proven published ({reason})"
        else:
            if _fd_contains_git_entry(entry_fd):
                return "a .git entry appeared in the plain folder"
            pre = post = _snapshot(path, deadline, git=False)
    except GitTimeoutError:
        return None
    except WorkspaceError as exc:
        return f"it could not be snapshotted ({exc})"
    if not (pre == snap and post == snap):
        return "its files or git state changed"
    return ""


def _unquarantine(archive_fd: int, qname: str, tid: str, out) -> None:
    """An assessment in quarantine ran out of time: rename it back to archive/<tid>, unless that name is taken again
    (then it stays a leftover, which the next run re-assesses before anything)."""
    try:
        os.stat(tid, dir_fd=archive_fd, follow_symlinks=False)
    except FileNotFoundError:
        try:
            os.rename(qname, tid, src_dir_fd=archive_fd, dst_dir_fd=archive_fd)
            out["timed_out"].append(f"{tid}: no time left to re-assess it in quarantine; renamed back, untouched")
            return
        except OSError:
            pass
    out["timed_out"].append(f"{tid}: no time left to re-assess it in quarantine; left as {qname} for the next run")


def _hold_reappeared(root: str, archive_fd: int, tid: str, rec: dict, now: float, out) -> None:
    """After a deletion: a writer that recreated archive/<tid> by its path wrote something new. Never deleted: it goes
    to held/<tid> as a plain folder, and the task's record says so."""
    try:
        info = os.stat(tid, dir_fd=archive_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        out["errors"].append(f"{tid}: deleted, but a new non-directory entry archive/{tid} appeared; left alone")
        return
    reason = _not_quiet("archive/<task id> was recreated while its archived worktree was deleted; the new entry is "
                        "held")
    try:
        _hold_changed_archive(root, archive_fd, tid, {**rec, "kind": "folder", "deleted_at": now}, reason, now)
    except (OSError, WorkspaceError) as exc:
        out["errors"].append(f"{tid}: deleted, but a new archive/{tid} appeared and could not be held ({exc})")


def cleanup_archive(root: str, now=None, max_deletions=CLEANUP_MAX_DELETIONS, max_seconds=CLEANUP_MAX_SECONDS,
                    in_use=None) -> dict:
    """Serialize reassessment through deletion so a concurrent cleanup cannot move an entry being deleted, and so a
    settle or a start releasing a legacy archived worktree (both take the same lock) cannot move one in between.
    `in_use` (child_tasks.held_in_use): path -> False when nothing uses that held folder; without it no held worktree
    is released (_release_held)."""
    with _cleanup_lock(root):
        return _cleanup_archive_locked(root, now=now, max_deletions=max_deletions, max_seconds=max_seconds,
                                       in_use=in_use)


def _protect_clones(root: str, out: dict) -> set:
    """protect_clone() every clone under repos/ (a cleanup's fetches can start an auto-gc in any of them). Returns the
    clones that could not be protected: their worktrees are neither assessed nor deleted this run."""
    unprotected = set()
    repos = os.path.join(root, "repos")
    try:
        names = sorted(os.listdir(repos))
    except OSError:
        return unprotected
    for name in names:
        clone = os.path.join(repos, name)
        if name.startswith(".") or os.path.islink(clone) or not os.path.isdir(os.path.join(clone, ".git")):
            continue
        try:
            protect_clone(clone)
        except WorkspaceError as exc:
            unprotected.add(os.path.normpath(clone))
            out["errors"].append(f"repos/{name}: could not turn off gc worktree pruning and auto gc ({exc}); its worktrees "
                                 "are left alone this run")
    return unprotected


def _expire_recovery_refs(root: str, out: dict, now: float, deadline, unprotected: set) -> None:
    """expire_recovery_refs() for every protected clone under repos/; counts only in the report (numbers, never ref
    names: `recovery_refs_expired`, `recovery_refs_dated`). Runs before any archive entry is assessed, so a deletion's
    preserve_recovery_refs sees the refs that are left (and re-keeps, under today's date, anything a worktree still
    in archive/ needs)."""
    repos = os.path.join(root, "repos")
    try:
        names = sorted(os.listdir(repos))
    except OSError:
        return
    for name in names:
        clone = os.path.join(repos, name)
        if name.startswith(".") or os.path.islink(clone) or not os.path.isdir(os.path.join(clone, ".git")) \
                or _in_dirs(clone, unprotected):
            continue
        if deadline is not None and time.monotonic() >= deadline:
            out["timed_out"].append(f"repos/{name}: no time left to expire recovery refs")
            continue
        try:
            done = expire_recovery_refs(clone, now, deadline)
        except GitTimeoutError as exc:
            out["timed_out"].append(f"repos/{name}: recovery ref expiry: {exc}")
            continue
        except WorkspaceError as exc:
            out["errors"].append(f"repos/{name}: recovery refs could not be listed ({exc})")
            continue
        out["recovery_refs_expired"] += done["expired"]
        out["recovery_refs_dated"] += done["dated"]
        out["errors"].extend(f"repos/{name}: {e}" for e in done["errors"])


def _settle_deferred(root: str, out: dict, deadline, unprotected: set) -> None:
    """Settle the tasks whose own settle() could not get cleanup.lock (index state active, `settle_deferred`). Runs
    under cleanup.lock. An assessment that times out leaves the folder in active/ for the next run."""
    for tid, rec in sorted(read_index(root).items()):
        if rec.get("state") != "active" or not rec.get("settle_deferred"):
            continue
        if deadline is not None and time.monotonic() >= deadline:
            return
        path = rec.get("path")
        if not isinstance(path, str) or not _same_dir(path, os.path.join(root, "active", tid)):
            out["errors"].append(f"{tid}: deferred settle record does not name active/{tid}; left alone")
            continue
        if not os.path.isdir(path):
            done = _already_settled(rec, root)
            update_index(root, {**done, "settled_from": "cleanup"})
            continue
        repo_dir = rec.get("repo_dir")
        if rec.get("unreaped"):                         # its child may still write here: held, as settle() would
            ok, reason, snap = False, _Reason("writers_running", WRITERS_RUNNING), None
        elif rec.get("kind") == "repo":
            if isinstance(repo_dir, str) and _in_dirs(repo_dir, unprotected):
                reason = _unparseable_config(repo_dir)
                if reason is None:
                    continue
                ok, paths, snap = False, [], None       # as in settle(): held unassessed (#182)
            else:
                ok, reason, paths, _, snap = _quiet_assess(path, (CLEANUP_QUIESCE_S,), deadline=deadline)
            if ok is None:
                out["timed_out"].append(f"{tid}: deferred settle: {reason}")
                continue
            rec = {**rec, "held_paths": paths} if paths else {k: v for k, v in rec.items() if k != "held_paths"}
        else:
            snap = None
            ok = not _contains_git_entry(path)
            reason = _Reason("no_repository", "no repository") if ok else \
                _Reason("nested_git", "plain folder contains a nested .git entry")
        done = _move_settled(rec, root, bool(ok), reason, snapshot=snap)
        update_index(root, {**done, "settled_from": "cleanup"})
        if done.get("state") == "active":
            out["errors"].append(f"{tid}: deferred settle failed: {done.get('error')}")
            continue
        out["settled"].append(tid)
        for key in ("repair_error", "registry_conflict"):
            if done.get(key):
                out["errors"].append(f"{tid}: {done[key]}")


def _free_to_release(in_use, path: str) -> bool:
    """True only when the caller's probe says nothing uses `path`; unknown (None) or a failing probe is in use."""
    try:
        return in_use(path) is False
    except Exception:                                   # a broken probe is not proof that nobody works there
        return False


def _release_held(root: str, out: dict, deadline, unprotected: set, in_use) -> None:
    """Move each held repository worktree that is provably published NOW to archive/ and free its branch (#100: a
    transient file held it at settle and is gone, or its work was pushed later). Runs under cleanup.lock, last, so it
    never starves the archive pass. The proof is settle()'s own, nothing weaker: two clean assessments bracketed by
    identical snapshots, recovery refs written, the move, the snapshot again, the commit re-checked on the remote, the
    detach (_quiet_assess, _move_settled). `in_use(path)` must answer False before the assessment and again right
    before the move: a held folder may be a running task's cwd, a person's shell, or still written by its own task.
    Without a probe nothing is released. Anything short of the proof leaves the folder, its branch and its record as
    they are. Archived, it is deleted only ARCHIVE_AGE_S later, after a full reassessment.
    Oldest-checked first (`held_checked_at`), so a run that uses up its budget continues where it stopped.

    Known limit: a process that enters the folder between the second probe and the rename (the two are adjacent) keeps
    working in archive/ under its open cwd; its writes are seen by the reassessment before any deletion."""
    if in_use is None:
        return
    rows = [(rec.get("held_checked_at") if isinstance(rec.get("held_checked_at"), (int, float)) else 0, tid, rec)
            for tid, rec in read_index(root).items()
            if isinstance(rec, dict) and rec.get("state") == "held" and rec.get("kind") == "repo"]
    for _, tid, rec in sorted(rows, key=lambda r: r[:2]):
        if deadline is not None and time.monotonic() >= deadline:
            return
        path = rec.get("path")
        here = os.path.join(root, "held", tid)
        if not TASK_ID_RE.fullmatch(tid) or not isinstance(path, str) or _settled_under(path, root) != "held" \
                or os.path.islink(path) or not os.path.isdir(path) or not _same_dir(path, here) \
                or os.path.islink(here) or rec.get("registry_conflict") or rec.get("repair_error") \
                or rec.get("unreaped"):         # an incident kept for inspection (child_tasks._settle_workspace)
            continue
        repo_dir = rec.get("repo_dir")
        if not isinstance(repo_dir, str) or not os.path.isdir(repo_dir) or _in_dirs(repo_dir, unprotected):
            continue
        if not _free_to_release(in_use, path):
            continue
        try:
            if _leftovers(path, deadline):              # local and cheap: real work needs no fetch to stay held
                update_index(root, {**rec, "held_checked_at": time.time()})
                continue
        except WorkspaceError:                          # unreadable (or out of time): unknown, so it stays held
            continue
        ok, _, _, _, snap = _quiet_assess(path, (CLEANUP_QUIESCE_S,), deadline=deadline)
        if not ok:
            if ok is False:
                update_index(root, {**rec, "held_checked_at": time.time()})
            continue
        if not _free_to_release(in_use, path) or not _same_snapshot(path, snap, deadline):
            continue
        fresh = {k: v for k, v in rec.items() if k not in ("held_paths", "held_checked_at", "settle_rechecks")}
        done = _move_settled(fresh, root, True, _Reason("pushed", "pushed"), snapshot=snap)
        if done.get("state") == "held" and done.get("error"):
            continue                                    # nothing moved (its destination held/<id> is where it is)
        update_index(root, {**done, "settled_from": "cleanup-held"})
        if done.get("state") == "archived":
            out["released"].append(tid)
        for key in ("repair_error", "registry_conflict", "detach_error"):
            if done.get(key):
                out["errors"].append(f"{tid}: {done[key]}")


def _cleanup_archive_locked(root: str, now=None, max_deletions=CLEANUP_MAX_DELETIONS,
                            max_seconds=CLEANUP_MAX_SECONDS, in_use=None) -> dict:
    """Delete old recorded archive entries through no-follow directory descriptors.

    First, for every clone: gc.worktreePruneExpire=never; then deferred settles are completed, then the registry is
    repaired for every worktree under active/, archive/ and held/ (repair_registry: bounded by the same deadline,
    with a per-entry backoff, and never for an admin dir another worktree validly owns). Repository worktrees are
    reassessed immediately before deletion. Any change, stale remote, or assessment failure moves the workspace to
    held/. An assessment that does not finish in time (a hung fetch, or no budget left) is not a failure but an
    unknown: the entry is left exactly as it is, counted in `kept` and named in `timed_out`, and tried again by a
    later run. repos/, services/, and a replacement archive ancestor are never
    traversed, and held/ only by _release_held, which deletes nothing. A deleted worktree's
    admin dir is removed alone (_AdminDir), after its files; no other registry entry is ever touched.

    `max_seconds` is a whole-run deadline: checked between entries, and given to every git call an entry makes as
    its subprocess timeout (min of the call's own cap and the time left), so the run — and the cleanup lock it holds,
    which a task start or settle may be waiting for — ends within the budget plus a few local commands. A registry
    repair is not started past it (named in `timed_out`), but one that has started is not cut short: it has its own
    fixed cap.
    """
    started = time.monotonic()
    deadline = None if max_seconds is None else started + max_seconds
    now = time.time() if now is None else now
    archive = os.path.join(root, "archive")
    out = {"deleted": [], "kept": 0, "refused": [], "errors": [], "timed_out": [], "repaired": [], "settled": [], "released": [],
           "recovery_refs_expired": 0, "recovery_refs_dated": 0}
    unprotected = _protect_clones(root, out)
    # Deferred settles first (#93 round 3): a run whose registry repairs are slow must not starve them. Each move
    # repairs its own entry; the prepass then repairs what is left, under the same deadline (each repair started
    # keeps its fixed cap), before anything in archive/ is assessed or deleted.
    _settle_deferred(root, out, deadline, unprotected)
    fixed = repair_registry(root, deadline=deadline)      # backoff runs on the real clock, not the age test's `now`
    out["repaired"].extend(fixed["repaired"])
    out["errors"].extend(fixed["errors"])
    out["timed_out"].extend(fixed["skipped"])
    _expire_recovery_refs(root, out, now, deadline, unprotected)
    try:
        archive_fd = _open_dir(archive)
    except OSError as exc:
        out["errors"].append(f"{archive} is not a real directory; nothing deleted ({exc})")
        return out
    try:
        index = read_index(root)
        names = sorted(os.listdir(archive_fd))
        for pos, name in enumerate(names):
            if max_seconds is not None and time.monotonic() - started >= max_seconds:
                out["kept"] += len(names) - pos
                break
            leftover = _QUARANTINE_RE.fullmatch(name)
            tid = leftover.group(1) if leftover else name
            if not leftover and not TASK_ID_RE.fullmatch(name):
                out["refused"].append(f"{name}: not a task id")
                continue
            try:
                info = os.stat(name, dir_fd=archive_fd, follow_symlinks=False)
            except OSError as exc:
                out["errors"].append(f"{name}: {type(exc).__name__}: {exc}")
                continue
            if stat.S_ISLNK(info.st_mode):
                out["refused"].append(f"{name}: symlink")
                continue
            if not stat.S_ISDIR(info.st_mode):
                out["refused"].append(f"{name}: not a directory")
                continue
            rec = index.get(tid)
            if not isinstance(rec, dict) or rec.get("state") != "archived" \
                    or not isinstance(rec.get("settled_at"), (int, float)) \
                    or (leftover and not _same_dir(rec.get("path") or "", os.path.join(archive, tid))):
                out["refused"].append(f"{name}: no archive record in index.jsonl")
                continue
            if now - rec["settled_at"] < ARCHIVE_AGE_S:
                out["kept"] += 1
                continue
            if max_deletions is not None and len(out["deleted"]) >= max_deletions:
                out["kept"] += 1
                continue
            if rec.get("kind") == "repo" and isinstance(rec.get("repo_dir"), str) \
                    and _in_dirs(rec["repo_dir"], unprotected):
                out["kept"] += 1
                continue
            try:
                done = _cleanup_entry(root, archive_fd, name, tid, rec, now, deadline, out)
            except (OSError, WorkspaceError) as exc:
                out["errors"].append(f"{name}: {type(exc).__name__}: {exc}")
                continue
            if done:
                out["deleted"].append(tid)
            else:
                out["kept"] += 1
    finally:
        os.close(archive_fd)
    _release_held(root, out, deadline, unprotected, in_use)
    return out


# --- the router's push of a Stack worker's own branch (#161 part 2, docs/STACK.md "Outward effects") ----------------
#
# A Stack worker cannot push (only integrator/executor hold the grant), so when its stop gate recorded PASS the runner
# pushes the task's own branch, then settles as usual (pushed -> archive/). push_task_branch() is the git half; the
# verdict and its write time come from stack.read_acceptance(). Every check below fails closed: a skipped push leaves
# the work exactly where it is and settle() holds it.

PUSH_TIMEOUT_S = FETCH_TIMEOUT_S
# Never pushed to, whatever the task was started on, compared case-insensitively (macOS's usual file system folds case,
# and so do people reading branch lists). The remote's default branch (asked of the remote) is refused too. Pushing without
# force cannot rewrite these, but a worker's handback is a review branch, never a merge into a shared line.
PROTECTED_BRANCHES = frozenset(("main", "master", "trunk", "develop", "development", "production", "prod", "release",
                                "stable", "gh-pages", "head"))
# The clone's own config may hold only what clone, protect_clone and `worktree add` (plus a commit's identity) write.
# Defence in depth only, not load-bearing (#161 review round 5): no git process of the push path runs in the clone or
# the worktree, so none applies that config (a concurrent worker on the same clone can change it at any moment, after
# any check). It is read once, as data: the router opens the file itself (no symlink followed) and hands the bytes to
# `git config --file - --no-includes` in its own bare repository. A key outside the list still refuses the push, because
# it says someone tampered with the clone (credential.helper, core.sshCommand, core.fsmonitor, filter.*, url.*.insteadOf,
# remote.*.pushurl, include.path, extensions.*, ...). An allowlist, not a denylist: git keeps adding keys.
_PUSH_CONFIG_EXACT = frozenset(("core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates",
                                "core.ignorecase", "core.precomposeunicode", "core.symlinks", "remote.origin.url",
                                "remote.origin.fetch", "gc.worktreepruneexpire", "gc.auto", "gc.autodetach",
                                "maintenance.auto", "user.name", "user.email"))
_PUSH_CONFIG_BRANCH_KEYS = ("remote", "merge", "rebase", "description")
_PUSHED_FLAGS = (" ", "*", "=")             # git push --porcelain: fast-forward, new ref, already up to date


def push_result(code: str, detail: str, sha=None) -> dict:
    return {"stack_push": code, "stack_push_detail": detail[:400], **({"stack_push_sha": sha} if sha else {})}


_CLONE_FILE_CAP = 4 << 20       # the clone's config or packed-refs, read whole; larger is refused (prepare() makes neither near it)


class _NotPlain(Exception):
    """A path the push path reads itself is a symlink, not a regular file, too large or unreadable."""


def _read_nofollow(path: str, cap: int = _CLONE_FILE_CAP):
    """A regular file's bytes, opened without following a symlink in its last component (the caller has checked the
    directories above it with _real_below), or None when it does not exist. Raises _NotPlain otherwise."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _NotPlain(f"{os.path.basename(path)} cannot be opened as a plain file ({exc.strerror})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _NotPlain(f"{os.path.basename(path)} is not a regular file")
        if st.st_size > cap:
            raise _NotPlain(f"{os.path.basename(path)} is larger than {cap} bytes")
        chunks, left = [], cap + 1
        while left > 0:
            b = os.read(fd, min(left, 1 << 20))
            if not b:
                break
            chunks.append(b)
            left -= len(b)
        data = b"".join(chunks)
        if len(data) > cap:
            raise _NotPlain(f"{os.path.basename(path)} is larger than {cap} bytes")
        return data
    finally:
        os.close(fd)


def _clone_config_entries(sb, common: str):
    """(entries, None) of the clone's own config file as [(lowercased key, value)], or (None, why). The router reads the
    file (no symlink followed, regular, capped) and gives the bytes to `git config --file - --no-includes --list -z`
    run in its own bare repository: git parses them as data and applies none of them; it never opens the clone's path."""
    try:
        data = _read_nofollow(os.path.join(common, "config"))
    except _NotPlain as exc:
        return None, f"the clone's config: {exc}"
    if data is None:
        return None, "the clone has no config file"
    try:
        code, out, err = _push_git(sb, ["config", "--file", "-", "--no-includes", "--list", "-z"], None, mirror=True,
                                   input=data.decode("utf-8", "surrogateescape"))
    except WorkspaceError as exc:
        return None, f"could not parse the clone's config: {exc}"
    if code != 0:
        return None, f"could not parse the clone's config (git config exit {code}): {err.strip()[-300:]}"
    entries = []
    for entry in out.split("\0"):
        if entry:
            key, _, value = entry.partition("\n")
            entries.append((key.lower(), value))
    return entries, None


def _origin_url_of(entries):
    """The single remote.origin.url among the config entries, or None when it is missing or set more than once."""
    vals = [v for k, v in entries if k == "remote.origin.url" and v]
    return vals[0] if len(vals) == 1 else None


def _packed_refs(common: str):
    """[(oid, refname)] of the clone's packed-refs (peeled `^` lines and `#` headers skipped), [] when there is none.
    Raises _NotPlain for a symlinked, irregular or oversized file, or a line that is not `<oid> <refname>`."""
    data = _read_nofollow(os.path.join(common, "packed-refs"))
    if data is None:
        return []
    out = []
    for line in data.decode("utf-8", "surrogateescape").splitlines():
        if not line or line.startswith("#") or line.startswith("^"):
            continue
        oid, sep, name = line.partition(" ")
        if not sep or not _OID_RE.fullmatch(oid) or not name or " " in name:
            raise _NotPlain("packed-refs holds a line that is not `<object id> <ref name>`")
        out.append((oid, name))
    return out


def _replace_problem(root: str, common: str):
    """Why the clone may hold replacement objects or grafts, or None, read from the file system only (no git process:
    #161 review round 5): any entry under refs/replace/ (lstat, nothing followed; an empty directory tree is what
    `git replace -d` leaves), a packed `refs/replace/` ref, or an info/grafts entry of any kind."""
    if not _real_below(root, os.path.join(common, "refs")):
        return "the clone's refs directory is not a real directory"
    if _holds_anything(os.path.join(common, "refs", "replace")):
        return "the clone holds refs/replace/* (replacement objects): the tested tree cannot be bound to the pushed commit"
    try:
        if any(name.startswith("refs/replace/") for _, name in _packed_refs(common)):
            return "the clone's packed-refs holds refs/replace/* (replacement objects)"
    except _NotPlain as exc:
        return f"the clone's packed-refs cannot be read safely: {exc}"
    if os.path.lexists(os.path.join(common, "info", "grafts")):
        return "the clone has an info/grafts file"
    return None


def _branch_tip(common: str, branch: str):
    """The object id refs/heads/<branch> holds in the clone, read from the file system only (no git process: #161
    review round 5), or None when there is no such ref. The loose ref file when one exists (every directory from
    .git/refs down a real directory, the file itself regular and exactly one object id and a newline), else the single
    packed-refs line naming it. Raises _NotPlain for a symlinked or irregular component, a symbolic or malformed ref,
    or more than one packed line. The caller has checked .git/refs itself (_replace_problem)."""
    parts = ["refs", "heads", *branch.split("/")]
    cur = os.path.join(common, "refs")
    for part in parts[1:-1]:
        cur = os.path.join(cur, part)
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            cur = None
            break
        except OSError as exc:
            raise _NotPlain(f"a directory of the branch's ref cannot be read ({exc.strerror})") from None
        if not stat.S_ISDIR(st.st_mode):
            raise _NotPlain("a directory of the branch's ref is a symlink or not a directory")
    if cur is not None:
        data = _read_nofollow(os.path.join(cur, parts[-1]), cap=4096)
        if data is not None:
            text = data.decode("utf-8", "replace")
            oid = text[:-1] if text.endswith("\n") else text
            if not _OID_RE.fullmatch(oid):
                raise _NotPlain("the branch's ref file is not exactly one object id (a symbolic or malformed ref)")
            return oid
    found = [oid for oid, name in _packed_refs(common) if name == "/".join(parts)]
    if len(found) > 1:
        raise _NotPlain("packed-refs names the branch more than once")
    return found[0] if found else None


def _config_problem(entries):
    """Why the clone's own config is not one the router pushes beside, or None (the allowlist above; not
    load-bearing: nothing applies it)."""
    for key, value in entries:
        if key in _PUSH_CONFIG_EXACT:
            if key == "core.bare" and value.strip().lower() not in ("false", "no", "off", "0"):
                return "the clone's config says core.bare"
            continue
        head, _, last = key.rpartition(".")
        if head.startswith("branch.") and last in _PUSH_CONFIG_BRANCH_KEYS:
            continue
        return f"the clone's config holds {key.split('.', 1)[0]}.* key {key!r}, which is not allowed for a push"
    return None


# The push path's git runs in an environment the router builds from nothing (#161 review round 4, docs/STACK.md
# "Automatic push: threat model"). Reason: the worker runs as the owner, so every file git would read by default
# (~/.gitconfig, $XDG_CONFIG_HOME/git/config, a system file under a user-writable prefix, the files those include) and
# every program it would start from them (credential.helper, core.sshCommand, core.askPass, insteadOf, http.proxy, ...)
# is something the worker could have written; `git config --global` is not a path any Stack hook sees. So: no inherited
# variable at all; HOME and XDG_CONFIG_HOME are a fresh 0700 directory the router made for this one push
# (_PushSandbox); no system file (GIT_CONFIG_NOSYSTEM); the global file is that directory's own empty file; a fixed
# PATH; git and the credential helper by absolute path. Replacement processing is off in the environment and on the
# command line (#161 review round 1: refs/replace/<candidate> would let a worker be tested on one tree and pushed with
# another), hooks off, and only https may be spoken (ssh, ext::, file:// and the rest refused by git itself).
_PUSH_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
_PUSH_GIT_PRE = ("-c", "core.useReplaceRefs=false", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
                 "-c", "maintenance.auto=false", "-c", "core.fsmonitor=false", "-c", "core.askPass=/usr/bin/false",
                 "-c", "core.sshCommand=/usr/bin/false", "-c", "protocol.allow=never",
                 "-c", "protocol.https.allow=always", "-c", "credential.helper=")
# A push from the router's own bare repository (_PushSandbox) borrows the clone's objects through
# objects/info/alternates. git would ask the alternate (the clone) for its refs by running `git for-each-ref` there, which
# reads the clone's config; nothing is needed from those refs (the remote's advertised tips decide what is sent), so the
# command is a no-op program, and no prefix list is consulted. The borrowed objects are content-addressed: what reaches
# the remote is re-hashed there, so a rewritten object file cannot land under the tested id. Auxiliary files a worker
# could plant beside them (objects/info/commit-graph, which records each commit's tree; pack bitmaps) are not consulted
# (#161 review round 5).
_PUSH_MIRROR_PRE = ("-c", "core.alternateRefsCommand=/usr/bin/true", "-c", "core.alternateRefsPrefixes=",
                    "-c", "core.commitGraph=false", "-c", "pack.useBitmaps=false", "-c", "core.multiPackIndex=false")
# Test seam only (tests/test_stack_push.py sets it): also accept `file:///abs/path` push URLs and let git speak file://,
# so the suite pushes to a bare repository in a temp dir. Never set on a host. An environment variable rather than a
# module attribute because the end-to-end tests push from a real runner process. It is the runner's own environment,
# fixed before any child exists; the URL must still be the start request's own (trusted_push_url).
TEST_FILE_PUSH_ENV = "CORTADOS_TEST_PUSH_FILE_URLS"
# The helper the push authenticates with: the git installation's own osxkeychain helper (beside git-remote-https in
# `git --exec-path`), run by absolute path (_credential_helper). Reason: that is how the execution hosts' clones authenticate today (the
# Xcode/Homebrew git's system config sets `credential.helper osxkeychain`; checked on the Pro 2026-11-30), and the
# system file itself is not read any more. Must be a regular file not writable by group or others; missing (a host that
# authenticates another way) means no helper: the push then fails to authenticate (`failed:git`) and the work is held,
# never an inherited one.
_CREDENTIAL_HELPER_NAME = "git-credential-osxkeychain"
_SAFE_HELPER_PATH = re.compile(r"/[A-Za-z0-9/._+-]+")      # git runs it through the shell, verbatim: nothing to quote


def _test_file_urls() -> bool:
    return os.environ.get(TEST_FILE_PUSH_ENV) == "1"


def _git_abs() -> str:
    """git by absolute path, resolved once per push on the runner's own PATH (the host's entry sets it; a child cannot
    change the runner's environment). Raises WorkspaceError when there is none."""
    import shutil
    found = shutil.which(GIT)
    if not found or not os.path.isabs(found):
        raise WorkspaceError("git is not installed or not on PATH on this execution host")
    return found


def _credential_helper(git_abs: str):
    """The `credential.helper` value for the push (see _CREDENTIAL_HELPER_NAME), or None. The git installation's own
    osxkeychain helper by absolute path, run with HOME set to the user's home directory from the password database
    (not from any environment): the macOS keychain lookup follows $HOME (checked on the Pro 2026-11-30: with the
    sandbox's HOME it finds no credential), while git itself keeps the sandbox's HOME. Both paths must be plain (git runs
    the value through the shell)."""
    import pwd
    try:
        # cwd "/": never the runner's own directory, which could be inside a worktree (git discovers no repository for
        # --exec-path, but the push path runs no git where a worker's config could be found, #161 review round 5)
        p = subprocess.run([git_abs, "--exec-path"], capture_output=True, text=True, timeout=GIT_TIMEOUT_S, cwd="/",
                           stdin=subprocess.DEVNULL, env={"PATH": _PUSH_PATH, "GIT_CONFIG_NOSYSTEM": "1", "HOME": "/nonexistent"})
        home = pwd.getpwuid(os.getuid()).pw_dir
    except (OSError, KeyError, subprocess.TimeoutExpired):
        return None
    helper = os.path.join(p.stdout.strip(), _CREDENTIAL_HELPER_NAME) if p.returncode == 0 else ""
    if not helper or not _SAFE_HELPER_PATH.fullmatch(helper) or not _SAFE_HELPER_PATH.fullmatch(home):
        return None
    try:
        st = os.stat(helper)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022 or not os.access(helper, os.X_OK):
        return None
    return f"!HOME={home} {helper}"


class _PushSandbox:
    """The push path's isolated git: a fresh 0700 directory (HOME, XDG_CONFIG_HOME, the empty global config) under
    `parent` (the task's own runner directory: outside the worktree and the temp dir, so not a path a confined worker
    may write), and in it a bare repository whose config is the router's, which borrows the clone's objects. Removed on
    exit."""

    def __init__(self, parent, common):
        self.parent, self.common = parent, common

    def __enter__(self):
        import shutil
        self._rmtree = shutil.rmtree
        self.git = _git_abs()
        self.helper = _credential_helper(self.git)
        self.home = tempfile.mkdtemp(prefix="push-", dir=self.parent)     # 0700, a name nobody chose in advance
        try:
            self.global_config = os.path.join(self.home, "gitconfig")
            with open(self.global_config, "x"):
                pass
            self.mirror = os.path.join(self.home, "mirror.git")
            code, _, err = self.run(["init", "-q", "--bare", "--template=", self.mirror], cwd=self.home)
            if code != 0:
                raise WorkspaceError(f"could not create the push repository: {err.strip()[-300:]}")
            with open(os.path.join(self.mirror, "objects", "info", "alternates"), "w") as f:
                f.write(os.path.realpath(os.path.join(self.common, "objects")) + "\n")
        except BaseException:
            self._rmtree(self.home, ignore_errors=True)
            raise
        return self

    def __exit__(self, *exc):
        self._rmtree(self.home, ignore_errors=True)

    def env(self, git_dir=None) -> dict:
        env = {"PATH": _PUSH_PATH, "HOME": self.home, "XDG_CONFIG_HOME": self.home, "TMPDIR": self.home,
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": self.global_config, "GIT_TERMINAL_PROMPT": "0",
               "GIT_NO_REPLACE_OBJECTS": "1", "LC_ALL": "C"}
        if git_dir:
            env["GIT_DIR"] = git_dir
        return env

    def pre(self, mirror=False):
        pre = list(_PUSH_GIT_PRE)
        if self.helper:                    # after the reset in _PUSH_GIT_PRE: the only helper git consults
            pre += ["-c", "credential.helper=" + self.helper]
        if _test_file_urls():
            pre += ["-c", "protocol.file.allow=always"]
        if mirror:
            pre += list(_PUSH_MIRROR_PRE)
        return pre

    def run(self, args, cwd, timeout=GIT_TIMEOUT_S, mirror=False, input=None):
        """(returncode, stdout, stderr) of the isolated git, in the router's own bare repository (`mirror`, GIT_DIR
        set to it) or, without `mirror`, in `cwd` with no repository at all (_PushSandbox.__enter__'s `init`). Never in
        the clone or the worktree (#161 review round 5: their config is worker-writable at any moment, so a git process
        there could run a program a worker chose, e.g. filter.<x>.clean). Raises WorkspaceError when git cannot run or
        times out."""
        if not mirror and cwd != self.home:
            raise WorkspaceError("the push path runs git only in its own repository")
        try:
            p = subprocess.run([self.git, *self.pre(mirror), *args], cwd=self.mirror if mirror else cwd,
                               capture_output=True, text=True, timeout=timeout,
                               env=self.env(self.mirror if mirror else None),
                               **({"input": input} if input is not None else {"stdin": subprocess.DEVNULL}))
        except FileNotFoundError:
            raise WorkspaceError("git is not installed or not on PATH on this execution host") from None
        except subprocess.TimeoutExpired:
            raise GitTimeoutError(f"git {args[0]} did not finish within {timeout:g} s") from None
        return p.returncode, p.stdout, p.stderr


def _push_git(sb, args, cwd, timeout=GIT_TIMEOUT_S, mirror=False, input=None):
    """sb.run: one seam for the tests to fail (or record) a single git call of the push path."""
    return sb.run(args, cwd, timeout=timeout, mirror=mirror, input=input)


def _push_git_ok(sb, args, cwd, mirror=False) -> str:
    code, out, err = _push_git(sb, args, cwd, mirror=mirror)
    if code != 0:
        raise WorkspaceError(f"git {' '.join(args[:2])} failed (exit {code}): {err.strip()[-400:]}")
    return out


_GITHUB_HTTPS_RE = re.compile(r"https://github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100})")


def push_url_problem(url):
    """(the URL git is given, None) when `url` is one the router may push to, else (None, why). Only
    `https://github.com/<owner>/<name>[.git]` (no user, port, query or fragment), pushed as
    `https://github.com/<owner>/<name>.git`. Reason (#161 review round 4): ssh would need the user's ssh config and
    agent, which the worker can write to or use; any other host has no credential to be given. Under the test seam
    only, also `file:///<absolute path>`."""
    if not isinstance(url, str):
        return None, "no push URL"
    base = normalize_clone_url(url)
    m = _GITHUB_HTTPS_RE.fullmatch(base)
    if m and m.group(2) not in (".", ".."):
        return f"https://github.com/{m.group(1)}/{m.group(2)}.git", None
    if _test_file_urls() and base.startswith("file:///") and "/../" not in base + "/":
        return base, None
    return None, "the automatic push speaks only https://github.com/<owner>/<name>; this clone URL is not one"


def normalize_clone_url(url) -> str:
    """The form two clone URLs are compared in: surrounding space, trailing '/' and one trailing '.git' dropped, the
    same leniency prepare() applies when it matches a start's URL to an existing clone. Not a canonicaliser of hosts or
    schemes: anything else that differs is a different repository (fail closed)."""
    if not isinstance(url, str):
        return ""
    url = url.strip().rstrip("/")
    return url[:-4] if url.endswith(".git") else url


def trusted_push_url(spec, rec):
    """The URL the router may push a task's branch to, decided by the RUNNER before the child exists (#161 review
    rounds 3 and 4): the start request's own clone URL (`spec["url"]`, from the `repo` argument; prepare() refused a
    clone whose origin differs) and nothing else. The runner keeps it in memory, never in a file the worker could
    rewrite (workspace.json, meta.json and the clone's config are all writable by a process of the same user). None
    for a start that named an existing clone by name: the clones under repos/ are shared, so an earlier or concurrent
    task could have set that clone's origin to a URL of its choosing, and prepare() accepts a name-only start's origin
    uncompared; such a task is never pushed (`url_unverified`, held). None too for a folder task."""
    if not isinstance(spec, dict) or spec.get("kind") != "repo" or not isinstance(rec, dict):
        return None
    url = spec.get("url")
    return url if isinstance(url, str) and url and not url.startswith("-") else None


def _remote_default_branch(sb, url: str):
    """(name, None) of the branch the remote's HEAD names, asked of the remote at `url` (`git ls-remote --symref`,
    replacement and hooks off, the push path's environment, PUSH_TIMEOUT_S), or (None, why) when it cannot be
    established: git fails or times out, or the remote reports no symbolic HEAD (detached, empty, or a server that
    does not advertise it). The caller refuses the push then; nothing falls back to the clone's cached origin/HEAD."""
    try:
        code, out, err = _push_git(sb, ["ls-remote", "--symref", url, "HEAD"], None, timeout=PUSH_TIMEOUT_S,
                                   mirror=True)
    except WorkspaceError as exc:
        return None, f"could not ask the remote for its default branch: {exc}"
    if code != 0:
        return None, f"could not ask the remote for its default branch (git ls-remote exit {code}): {err.strip()[-300:]}"
    names = set()
    for line in out.splitlines():
        ref, sep, what = line.partition("\t")
        if sep and what == "HEAD" and ref.startswith("ref: refs/heads/"):
            names.add(ref[len("ref: refs/heads/"):])
    if len(names) != 1 or not all(names):
        return None, "the remote did not report exactly one default branch (no symbolic HEAD)"
    return names.pop(), None


def _real_below(base: str, path: str) -> bool:
    """`path` is a directory under `base` and no component below `base` is a symlink or not a directory (#161 review,
    finding 2: a parent swapped for a symlink must not be followed into another tree). `base` is the host's workspace
    root, the host's own configuration, which may itself be reached through a link."""
    base, path = os.path.abspath(base), os.path.abspath(path)
    rel = os.path.relpath(path, base)
    if rel == os.curdir or rel.startswith(os.pardir):
        return False
    cur = base
    for part in rel.split(os.sep):
        cur = os.path.join(cur, part)
        try:
            st = os.lstat(cur)
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode):         # a symlink is not S_ISDIR under lstat
            return False
    return True


def _holds_anything(path: str) -> bool:
    """Whether `path` exists as anything but a directory tree without a single non-directory entry (an empty
    refs/replace/ is what `git replace -d` leaves). Unreadable counts as holding something."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not stat.S_ISDIR(st.st_mode):
        return True
    try:
        with os.scandir(path) as it:
            return any(not e.is_dir(follow_symlinks=False) or _holds_anything(e.path) for e in it)
    except OSError:
        return True


def _head_problem(head, branch: str):
    """Why the stop gate's `head` record (cortados-stack `acceptance-head`) is not one the router can push, as
    (code, why), or None. The record binds PASS to an immutable commit: {"commit", "tree", "branch", "clean"}."""
    if head is None:
        return ("stack_too_old", "the stop gate's record names no tested commit (`head`): the host's pinned Stack is "
                                 "older than the acceptance-head change, so nothing is pushed")
    if not isinstance(head, dict):
        return ("acceptance_malformed", "the stop gate's `head` is not an object")
    commit, tree = head.get("commit"), head.get("tree")
    if not (isinstance(commit, str) and _OID_RE.fullmatch(commit) and isinstance(tree, str)
            and _OID_RE.fullmatch(tree)):
        return ("acceptance_malformed", "the stop gate's `head` does not hold a commit and a tree object id")
    if head.get("clean") is not True:
        return ("dirty_worktree", "the stop gate tested a worktree with uncommitted or untracked files: the commit is "
                                  "not what it tested")
    if head.get("branch") != branch:
        return ("branch_mismatch", "the stop gate tested another branch (or a detached HEAD) than the task's own")
    return None


def push_task_branch(rec: dict, head, writers_alive=None, push_url=None, scratch_dir=None) -> dict:
    """Push exactly the commit the stop gate tested, to the task's own branch, at the URL the task was started with.
    `rec` is the active workspace record (prepare()'s), `head` the PASS record's `head` object
    (stack.read_acceptance; None when the record has none), `push_url` the URL the runner decided at start
    (trusted_push_url, held in the runner's memory; None: `skipped:url_unverified`), `scratch_dir` the directory the
    push's isolated git home is made in (the task's runner dir; None: the system temp dir). The threat model is
    docs/STACK.md "Automatic push: threat model": nothing a worker confined by the Stack's rules can write decides the
    push's destination, its transport or a program it runs. Returns {"stack_push": "pushed" | "skipped:<code>" |
    "failed:<code>", "stack_push_detail": why, "stack_push_sha": the commit when known}. Never raises.

    The proof is the commit id, never a file time (#161 review): PASS names `head.commit` and its `head.tree`, and a
    commit id names its tree and history for good once replacement objects are off. No git process runs in the clone or
    the worktree (#161 review round 5: a concurrent worker on the same clone can change its config between any check
    and any later git call, e.g. add filter.<x>.clean, so a git process there could run a worker-chosen program): the
    clone's refs and files are read by the router itself, and every git call runs in the router's own bare repository
    (_PushSandbox), which borrows the clone's objects by alternates. The worktree's current files do not affect what
    is pushed (only `head.commit` is); the stop gate's own `clean: true` is required, and settle() still holds a
    worktree that is dirty now. Pushed only when ALL hold (each one's failure is a skip: the folder stays and settle()
    holds it):
      - `head` is present (else `stack_too_old`), names a commit and a tree, `clean: true`, on the task's own branch;
      - the URL is `https://github.com/<owner>/<name>` (push_url_problem, else `url_scheme`), and workspace.json's
        URL and the clone's single remote.origin.url each equal it (else `url_mismatch`);
      - the task's process group is gone (`writers_alive`, as for settle());
      - the branch is not protected (PROTECTED_BRANCHES), and the remote, asked directly (`ls-remote --symref`),
        names a default branch that is not it (none established: `default_branch_unknown`);
      - the clone's config is on the allowlist above (defence in depth), and it holds no `refs/replace/*` (loose or
        packed) and no `info/grafts`;
      - the clone's .git, its refs and worktrees dirs and the task's admin dir are real directories (no symlinked
        component), the worktree is registered (its .git file names that admin dir, which names it back) and its HEAD
        is exactly `ref: refs/heads/<branch>` (an extra refusal);
      - with replacement off: `head.commit` is a commit, its tree is `head.tree`, and refs/heads/<branch> (the loose
        ref file or its packed-refs line, read without git) is exactly `head.commit` now (a later commit, reset or
        rebase moves it: `head_moved_after_pass`).
    Then `git push <url> <head.commit>:refs/heads/<branch>` from the router's own bare repository (its config is the
    router's, the clone's objects borrowed by alternates, the alternate's refs never asked for), in the isolated
    environment, replacement and hooks off, https only, no force, no tags, no submodules."""
    path, repo_dir, branch, rec_url = rec.get("path"), rec.get("repo_dir"), rec.get("branch"), rec.get("url")
    if rec.get("kind") != "repo" or not all(isinstance(v, str) and v for v in (path, repo_dir, branch, rec_url)):
        return push_result("skipped:no_repository", "the task has no repository worktree")
    if not isinstance(push_url, str) or not push_url:
        return push_result("skipped:url_unverified", "this task's runner recorded no push URL at start (a start that "
                                                     "named a shared clone by name, or a recovered or older run): "
                                                     "nothing is pushed")
    try:
        check_branch(branch)
    except WorkspaceError as exc:
        return push_result("skipped:protected_branch", str(exc))
    if branch.casefold() in PROTECTED_BRANCHES:
        return push_result("skipped:protected_branch", f"branch {branch!r} is protected; the router never pushes it")
    problem = _head_problem(head, branch)
    if problem:
        return push_result("skipped:" + problem[0], problem[1])
    commit, tree = head["commit"], head["tree"]
    url, why = push_url_problem(push_url)
    if url is None:
        return push_result("skipped:url_scheme", why, commit)
    if _writers_running(writers_alive):
        return push_result("skipped:writers_running", WRITERS_RUNNING, commit)
    common = os.path.join(repo_dir, ".git")
    worktrees = os.path.join(common, "worktrees")
    # The worktree is <root>/active/<id> and the clone <root>/repos/<name> (prepare()); nothing below the root may be
    # a symlink, so every path read below is the one prepare() made.
    root = os.path.dirname(os.path.dirname(os.path.abspath(path)))
    if (os.path.dirname(os.path.dirname(os.path.abspath(repo_dir))) != root or not _real_below(root, common)
            or not _real_below(root, path)):
        return push_result("skipped:git_state", "the clone's .git or the worktree is not a real directory (a "
                                                "symlinked component, or missing)", commit)
    # Provenance (#161 review round 3): the recorded URL is the only source; the worker-writable copies must agree.
    want = normalize_clone_url(url)
    if normalize_clone_url(rec_url) != want:
        return push_result("skipped:url_mismatch", "workspace.json's clone URL is not the one this task was started "
                                                   "with", commit)
    problem = _replace_problem(root, common)
    if problem:
        return push_result("skipped:replace_refs", problem, commit)
    try:
        with _PushSandbox(scratch_dir, common) as sb:
            return _push_checked(sb, rec, commit, tree, url, root, common, worktrees)
    except (OSError, WorkspaceError) as exc:
        return push_result("skipped:git_state", f"the push's git environment could not be set up: {exc}", commit)


# Test seam only (tests/test_stack_push.py): called with the step name between the push path's checks, so a test can
# play a concurrent worker changing the shared clone at that moment. None on a host.
_PUSH_STEP_HOOK = None


def _step(name: str):
    if _PUSH_STEP_HOOK is not None:
        _PUSH_STEP_HOOK(name)


def _push_checked(sb, rec, commit, tree, url, root, common, worktrees) -> dict:
    """push_task_branch's checks and the push itself. Every git call runs in the router's own bare repository
    (`mirror=True`); the clone and the worktree are only ever read as files."""
    path, branch = rec["path"], rec["branch"]
    entries, why = _clone_config_entries(sb, common)
    if entries is None:
        return push_result("skipped:git_config", why, commit)
    problem = _config_problem(entries)
    if problem:
        return push_result("skipped:git_config", problem, commit)
    if normalize_clone_url(_origin_url_of(entries)) != normalize_clone_url(url):
        return push_result("skipped:url_mismatch", "the clone's remote.origin.url is not the one this task was "
                                                   "started with (changed, missing or set twice)", commit)
    _step("config_checked")
    # The remote's default branch, asked of the remote itself, never the clone's cached refs/remotes/origin/HEAD:
    # the worker can delete or repoint that ref, and it goes stale when the remote's default changes (#161 review
    # round 2). Not established -> refused (fail closed).
    default, why = _remote_default_branch(sb, url)
    if default is None:
        return push_result("skipped:default_branch_unknown", why, commit)
    if default.casefold() == branch.casefold():
        return push_result("skipped:protected_branch", f"branch {branch!r} is the repository's default branch", commit)
    admin = _gitfile_admin(path)
    if (admin is None or not _real_below(root, worktrees) or not _real_below(root, admin)
            or not _same_dir(os.path.dirname(admin), worktrees) or not _registry_names(path, admin)):
        return push_result("skipped:git_state", "the worktree is not registered in its clone", commit)
    head_text = _read_small(os.path.join(admin, "HEAD"))
    if head_text is None:
        return push_result("skipped:git_state", "the worktree's HEAD is not a regular file", commit)
    if head_text.strip() != "ref: refs/heads/" + branch:
        return push_result("skipped:branch_mismatch", "the worktree is not on the task's branch (detached or "
                                                       "switched)", commit)
    target = "refs/heads/" + branch
    _step("worktree_checked")
    try:
        # Object checks in the router's own repository (no refs/replace, no grafts there; objects by id only).
        kind = _push_git(sb, ["cat-file", "-t", commit], None, mirror=True)
        if kind[0] != 0 or kind[1].strip() != "commit":
            return push_result("skipped:git_state", "the tested commit is not a commit in the clone", commit)
        got_tree = _push_git_ok(sb, ["rev-parse", "--verify", "--end-of-options", commit + "^{tree}"], None,
                                mirror=True).strip()
        if got_tree != tree:
            return push_result("skipped:tree_mismatch", "the tested commit's tree is not the tree the stop gate "
                                                        "recorded", commit)
    except WorkspaceError as exc:
        return push_result("skipped:git_state", str(exc), commit)
    # Last, closest to the push: the branch must still be at the tested commit (read as files, no git in the clone).
    try:
        tip = _branch_tip(common, branch)
    except _NotPlain as exc:
        return push_result("skipped:git_state", f"the branch's ref cannot be read safely: {exc}", commit)
    if tip != commit:
        return push_result("skipped:head_moved_after_pass", "the branch no longer points at the commit the stop "
                                                            "gate tested", commit)
    _step("tip_checked")
    # A refused push exits non-zero, and its porcelain status line (stdout) is what says "rejected".
    refspec = f"{commit}:{target}"
    try:
        code, out, err = _push_git(sb, ["push", "--porcelain", "--no-verify", "--no-follow-tags",
                                        "--recurse-submodules=no", url, refspec], None, timeout=PUSH_TIMEOUT_S,
                                   mirror=True)
    except GitTimeoutError:
        return push_result("failed:timeout", f"git push did not finish within {PUSH_TIMEOUT_S:g} s", commit)
    except WorkspaceError as exc:
        return push_result("failed:git", f"git push could not run: {exc}", commit)
    flags = [f[0] for f in (ln.split("\t") for ln in out.splitlines()) if len(f) >= 2 and f[1] == refspec]
    if code == 0 and flags and flags[0] in _PUSHED_FLAGS:
        return push_result("pushed", f"pushed {commit[:12]} to {branch}", commit)
    if flags and flags[0] == "!":
        return push_result("failed:rejected", (out + err).strip()[-400:], commit)
    return push_result("failed:git", f"git push exit {code}: {err.strip()[-400:]}", commit)
