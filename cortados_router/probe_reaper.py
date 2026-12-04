"""Cleanup for the usage probe's PTY-hosted vendor CLIs (claude, codex, cursor-agent, agy).

Owner of one rule: a probe CLI never outlives the probe that opened it. scarcity.tui_capture opens each CLI in a
PTY inside its own folder under the probe directory; this module kills that CLI and every helper it spawned.
Three paths enforce the rule:
  reap        the normal end of a probe (tui_capture's finally);
  atexit      a process that exits while a probe thread is still running. Samplers are daemon threads, and Python
              kills daemon threads at exit without running their finally, which orphaned 47 CLIs by 2026-10-13
              and exhausted the Mac's PTYs (every usage probe then failed with "out of pty devices");
  sweep_stale folders left by a process that was SIGKILLed or crashed, which atexit cannot cover.
Probe folders are judged stale by age, never by the owner pid in their name: macOS reuses pids, and 179
leftover folders on 2026-10-13 carried "live" owner pids that belonged to unrelated processes.

Who may be signalled (#110): the CLI itself and its process group while it is our unreaped child (neither id can have
been reissued), and any other individual pid only through _signal_verified, which re-reads start times right before the
signal and skips a pid whose start time is not the one seen when it was listed. Two limits remain, both accepted: the
few milliseconds between that ps and kill(2) (macOS has no pidfd, so check and signal cannot be one step), and lstart's
one-second resolution (a pid reissued within the same second as the original's start would look the same; the kernel
hands pids out in sequence, so that needs a whole wrap of the pid space in that second). A check that cannot be made
signals nobody; it is retried CHECK_TRIES times and then reported (reap's return value, stderr), and the probe folder is
kept with a LEFTOVER_RECORD, so sweep_stale tries those same processes again. When the first listing of the CLI's helpers
fails every time there is nothing to record: a helper that also left the group and the folder is then reported, not ended.
"""
from __future__ import annotations

import atexit
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

# Folder age (seconds) after which no probe can still be using it. The longest legitimate tui_capture is about
# 3 minutes (boot 20 s + trust-prompt boot 20 s + command and retry with run_s up to 25 s each + up to two
# rate-limit nudges of ~10 s), and the sampler stops waiting on a probe after 240 s. Too small: a sweep from a
# second process kills a live probe (EIO, lost reading). Too large: orphans keep their PTYs longer before reclaim.
STALE_PROBE_AGE_S = 600
# Executable names the vendor CLIs and their helpers run under; lsof matches these as name prefixes.
PROBE_COMMANDS = ("claude", "agy", "cursor-agent", "codex", "node")
# How often a failed ps / lsof check is made before cleanup counts as incomplete. More: a host where ps hangs holds the
# probe's end and the interpreter's exit longer. One: a single failed fork on a loaded host leaves a helper for 10 min.
CHECK_TRIES = 3
CHECK_PAUSE_S = 0.3          # between tries: long enough for a momentary process-table / fd shortage to pass
PS_TIMEOUT_S = 5             # one listing; CHECK_TRIES of them bound one check at about 16 s
# In a probe folder whose cleanup was incomplete: [[pid, start], ...] still to be verified and ended by sweep_stale.
LEFTOVER_RECORD = ".cleanup-incomplete.json"


class Child:
    """One tracked probe child and the single claim on its cleanup (#144 fix round 8). The normal end of a probe and the
    exit-time reaper can run reap() on the same child at once; reap() holds `lock` for its whole run and sets `reaped`
    when done, so exactly one path signals, closes the PTY fd and waits, and the other then does nothing. Signals are
    sent only under the lock while `reaped` is unset, i.e. while the child is still our unreaped child: an unreaped
    (even zombie) child keeps its pid and pgid, so neither can have been reused. A second close of the fd could close
    an unrelated file that reused the number; the claim prevents that too."""
    __slots__ = ("pid", "fd", "my_dir", "probe_dir", "lock", "reaped", "left")

    def __init__(self, pid: int, fd: int, my_dir: Path | None, probe_dir: Path | None):
        self.pid, self.fd, self.my_dir, self.probe_dir = pid, fd, my_dir, probe_dir
        self.lock = threading.Lock()
        self.reaped = False
        self.left: list[str] = []           # why its cleanup was incomplete ([]: complete), for the path that came second


_active: dict[int, Child] = {}      # child pid -> its claim, while its probe runs
_active_lock = threading.Lock()


def track(pid: int, fd: int, my_dir: Path | None, probe_dir: Path | None) -> Child:
    """Record a running probe so a process exit mid-probe still reaps it. Returns the claim; the probe passes it to
    reap() so both cleanup paths share it even after the entry left _active."""
    child = Child(pid, fd, my_dir, probe_dir)
    with _active_lock:
        _active[pid] = child
    return child


def untrack(pid: int) -> None:
    with _active_lock:
        _active.pop(pid, None)


def _reap_active() -> None:
    """atexit: reap every probe whose thread did not finish before the interpreter began shutting down. Entries stay
    in _active until their reap finishes, so a probe thread finishing at the same time finds the same claim."""
    with _active_lock:
        pending = list(_active.values())
    for child in pending:
        reap(child.pid, child.fd, child.probe_dir, child.my_dir, claim=child)


atexit.register(_reap_active)


def _ps(columns: str) -> list[str] | None:
    """The rows of one `ps -Ao columns`; None when ps could not run, timed out or exited nonzero (whatever it printed): a
    failed listing must never read as "every pid is gone". UTC, so a clock change cannot alter a start time's text."""
    try:
        r = subprocess.run([PS, "-Ao", columns], capture_output=True, text=True, timeout=PS_TIMEOUT_S,
                           env={"PATH": "/bin:/usr/bin", "LC_ALL": "C", "TZ": "UTC"})
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return r.stdout.splitlines()[1:] if r.returncode == 0 else None


def _retried(check):
    """check()'s first answer that is not None, in at most CHECK_TRIES tries; else None."""
    for attempt in range(CHECK_TRIES):
        if attempt:
            time.sleep(CHECK_PAUSE_S)
        answer = check()
        if answer is not None:
            return answer
    return None


def descendants(root: int) -> list[tuple[int, str]] | None:
    """(pid, start) of all descendants of root, from one `ps` snapshot (the CLIs spawn helpers that setsid themselves, so
    a process-group kill misses them). start is ps's `lstart`, whitespace-normalised: what _signal_verified compares.
    None when ps failed."""
    rows = _ps("pid,ppid,lstart")
    if not rows:
        return None
    kids: dict[int, list[tuple[int, str]]] = {}
    for line in rows:
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            kids.setdefault(int(parts[1]), []).append((int(parts[0]), " ".join(parts[2].split())))
    pairs, stack, seen = [], [root], {root}
    while stack:
        p = stack.pop()
        for k, start in kids.get(p, []):
            if k in seen:
                continue
            seen.add(k)
            pairs.append((k, start)); stack.append(k)
    return pairs


def start_times() -> dict[int, str] | None:
    """pid -> lstart (whitespace-normalised) of every process, from one ps snapshot; None when ps failed."""
    starts: dict[int, str] = {}
    for line in _ps("pid,lstart") or []:
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            starts[int(parts[0])] = " ".join(parts[1].split())
    return starts or None


def _kill_owned(p: int, sig) -> bool:
    """kill(2) one pid of ours, never 0 (the caller's own process group), 1 (launchd) or a negative (a group). False when
    the process is there but could not be signalled."""
    if not isinstance(p, int) or p <= 1:
        return True
    try:
        os.kill(p, sig)
    except ProcessLookupError:
        pass
    except OSError:
        return False
    return True


class _Outcome:
    """What _signal_verified did with the listed (pid, start) pairs. A pid that is gone is in none of the three."""
    __slots__ = ("signalled", "reissued", "left")

    def __init__(self, signalled=(), reissued=(), left=()):
        self.signalled, self.reissued, self.left = list(signalled), list(reissued), list(left)


def _signal_verified(listed: list[tuple[int, str]], sig) -> _Outcome:
    """The one way an individual listed pid is signalled (#110): start times are read again now, and a pid is signalled
    only if it is alive with the start time it was listed with. reissued: alive with another start time, i.e. another
    process; never signalled. left: not signalled although it may still be ours, because the check failed CHECK_TRIES
    times (nothing is signalled on a guess) or kill(2) was refused."""
    if not listed:
        return _Outcome()
    now = _retried(start_times)
    if now is None:
        return _Outcome(left=listed)
    out = _Outcome()
    for p, start in listed:
        if p not in now:
            continue
        if now[p] != start:
            out.reissued.append((p, start))
        else:
            (out.signalled if _kill_owned(p, sig) else out.left).append((p, start))
    return out


def probe_cwd_pids(probe_dir: Path, only_dir: Path | None = None) -> list[int]:
    """Any CLI helper still living in the probe folder (orphans re-parented to launchd); with only_dir, just that probe's
    own folder. Raises when lsof could not run (a failed listing is not "nobody there")."""
    names = [a for name in PROBE_COMMANDS for a in ("-c", name)]
    return _cwd_pids(only_dir or probe_dir, names)


def _kill_by_cwd(probe_dir: Path, only_dir: Path | None) -> tuple[int, str]:
    """SIGKILL every CLI helper whose cwd is in the folder; (how many, why incomplete or ""). lsof gives bare pids, so
    each round lists start times, then cwds, then start times again (_signal_verified): a pid unchanged across both is
    the process lsof saw. One that appeared or changed in between is judged by the next round, at most CHECK_TRIES."""
    killed: set[tuple[int, str]] = set()
    why = ""
    for attempt in range(CHECK_TRIES):
        if attempt:
            time.sleep(CHECK_PAUSE_S)
        before = _retried(start_times)
        try:
            pids = [p for p in probe_cwd_pids(probe_dir, only_dir) if p != os.getpid()]
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            why = f"lsof failed ({type(exc).__name__})"
            continue
        if not pids:
            return len(killed), ""
        if before is None:
            why = f"ps failed, {len(pids)} process(es) in the probe folder not verified"
            continue
        out = _signal_verified([(p, before[p]) for p in pids if p in before], signal.SIGKILL)
        killed.update(out.signalled)
        unsettled = len(out.left) + len(out.reissued) + len([p for p in pids if p not in before])
        if not unsettled:
            return len(killed), ""
        why = f"{unsettled} process(es) in the probe folder could not be verified and killed"
    return len(killed), why


# Absolute paths (macOS's own): the probe's checks never depend on the caller's PATH, which a sampler may have narrowed.
LSOF = "/usr/sbin/lsof"
PS = "/bin/ps"


def cwd_pids_in(folder: Path) -> list[int]:
    """Every process (any command) whose cwd is `folder` or inside it, as lsof lists them. Raises when lsof could not run
    (the caller must not read a failed listing as "nobody there"). Read-only: the agy probe skips its sample on a hit and
    never kills what it finds (#144 fix round 6). As a non-root user lsof lists the user's own processes; another user
    cannot enter the 0700 folder anyway."""
    return _cwd_pids(folder, [])


def _cwd_pids(folder: Path, name_args: list[str]) -> list[int]:
    r = subprocess.run([LSOF, "-a", "-d", "cwd", *name_args, "-Fpn"], capture_output=True, text=True, timeout=20)
    if r.returncode not in (0, 1):            # 1: nothing matched (or some processes not readable); output still valid
        raise RuntimeError(f"lsof exited {r.returncode}")
    pids, cur = [], None
    for line in r.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            cur = int(line[1:])
        elif line.startswith("n") and cur and _inside(line[1:], folder):
            pids.append(cur)
    return sorted(set(pids))


def process_identity(pid: int) -> tuple[int, str] | None:
    """(uid, start time) of a live process from ps, or None when no such process. The start time is ps's `lstart` (to the
    second): with the pid and uid it tells the probe's own child from an unrelated process that reused its pid. Raises
    when ps could not run."""
    r = subprocess.run([PS, "-o", "uid=,lstart=", "-p", str(int(pid))], capture_output=True, text=True, timeout=10,
                       env={"PATH": "/bin:/usr/bin", "LC_ALL": "C"})
    line = r.stdout.strip()
    if r.returncode != 0 or not line:
        if r.returncode in (0, 1) and not line:
            return None
        raise RuntimeError(f"ps exited {r.returncode}")
    uid, _, start = line.partition(" ")
    return int(uid), " ".join(start.split())


def _inside(path: str, folder: Path) -> bool:
    """lsof prints resolved paths (/private/var/… for /var/…), so compare against the resolved folder."""
    folder_s = os.path.realpath(folder)
    return path == folder_s or path.startswith(folder_s + os.sep)


def reap(pid: int, fd: int, probe_dir: Path | None, my_dir: Path | None = None, claim: Child | None = None) -> list[str]:
    """Kill the probe CLI and EVERY descendant, then anything left with cwd in the probe folder. 2026-09-26: the old killpg
    left 437 orphaned claude/agy/cursor/codex helpers (load 63, gateway liveness kills). Order matters on macOS: close the
    PTY master before waiting.
    probe_dir None (the agy probe's shared fixed folder, #144 fix rounds 6-7): only the spawned child and its own process
    group (pty.fork made it a session leader, so its pgid is its pid) are signalled, while the child is still unreaped,
    so neither id can have been reused. No descendant scan (a scanned pid can be reused before the kill) and no kill by
    cwd. A helper that left the group and stays in the folder makes the next sample skip `probe_folder_busy`.
    claim: the Child that track() returned; without it the tracked entry for pid is used, or a fresh one for an
    untracked child. Whichever caller takes the claim first does the whole cleanup; a later one returns at once.
    Returns why the cleanup was incomplete, [] when it was complete (both paths get the first one's answer). Incomplete:
    also printed to stderr, and the probe's own folder keeps a LEFTOVER_RECORD for sweep_stale; do not remove it."""
    if claim is None:
        with _active_lock:
            claim = _active.get(pid)
        if claim is None or claim.fd != fd:
            claim = Child(pid, fd, my_dir, probe_dir)
    with claim.lock:
        if claim.reaped:
            return claim.left
        try:
            claim.left = _reap_claimed(pid, fd, probe_dir, my_dir)
        finally:
            claim.reaped = True
            with _active_lock:
                if _active.get(pid) is claim:
                    del _active[pid]
    return claim.left


def _reap_claimed(pid: int, fd: int, probe_dir: Path | None, my_dir: Path | None) -> list[str]:
    """reap()'s work, run only by the holder of the child's claim."""
    why: list[str] = []
    tree: list[tuple[int, str]] = []
    if probe_dir is not None:
        snapshot = _retried(lambda: descendants(pid))
        if snapshot is None:
            why.append("ps failed, the CLI's helpers could not be listed")
        tree = snapshot or []
    left: list[tuple[int, str]] = []
    for sig in (signal.SIGTERM, signal.SIGKILL):
        _kill_owned(pid, sig)                      # our own unreaped child: its pid and (pty.fork) group id are still its own
        left = _signal_verified(tree, sig).left
        if pid > 1:
            try:
                os.killpg(pid, sig)
            except OSError:
                pass
        if sig == signal.SIGTERM:
            time.sleep(1.5)
    try:
        os.close(fd)
    except OSError:
        pass
    for _ in range(30):
        try:
            if os.waitpid(pid, os.WNOHANG)[0]:
                break
        except ChildProcessError:
            break
        time.sleep(0.1)
    if probe_dir is None:                          # a shared fixed folder (the agy probe): never kill by cwd (#144 round 6)
        return []
    left = _signal_verified(left, signal.SIGKILL).left          # what the SIGKILL pass could not check: once more, seconds later
    if left:
        why.append(f"{len(left)} helper(s) of the CLI could not be verified and killed")
    _, cwd_why = _kill_by_cwd(probe_dir, my_dir)   # this probe's own leftovers only (2026-09-28: a shared folder let concurrent probes kill each other → EIO)
    if cwd_why:
        why.append(cwd_why)
    if why:
        if my_dir is not None:
            try:
                _write_leftover(my_dir, left)
            except OSError as exc:
                why.append(f"no leftover record ({type(exc).__name__})")
        _report(why)
    return why


def _report(why: list[str]) -> None:
    print("cortados scarcity: probe cleanup incomplete: " + "; ".join(why), file=sys.stderr)


def _write_leftover(folder: Path, left: list[tuple[int, str]]) -> None:
    # O_EXCL | O_NOFOLLOW: the CLI could write in this folder; a planted link must not redirect the write
    fd = os.open(folder / LEFTOVER_RECORD, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(left))


def _read_leftover(folder: Path) -> list[tuple[int, str]]:
    """The folder's leftover processes; [] without a (readable) record. Only a well-formed (pid > 1, start) counts, and
    each is still verified by start time before any signal."""
    try:
        rec = json.loads((folder / LEFTOVER_RECORD).read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        _report([f"a leftover record could not be read ({type(exc).__name__})"])
        return []
    return [(e[0], e[1]) for e in (rec if isinstance(rec, list) else [])
            if isinstance(e, list) and len(e) == 2 and type(e[0]) is int and e[0] > 1 and isinstance(e[1], str)]


def sweep_stale(probe_dir: Path, max_age_s: float = STALE_PROBE_AGE_S, now: float | None = None) -> dict[str, int]:
    """Kill CLIs left in probe folders older than max_age_s and remove those folders. Returns counts for the caller to log.
    Called under the scarcity sampler's cross-process lock, so no other sampler is starting probes meanwhile."""
    now = time.time() if now is None else now
    with _active_lock:
        mine = {c.my_dir for c in _active.values() if c.my_dir is not None}
    stale = []
    for folder in probe_dir.glob("p*"):
        try:
            if folder.is_dir() and folder not in mine and now - folder.stat().st_mtime > max_age_s:
                stale.append(folder)
        except OSError:
            continue
    killed = removed = 0
    for folder in stale:
        record = _signal_verified(_read_leftover(folder), signal.SIGKILL)
        in_folder, why = _kill_by_cwd(probe_dir, folder)  # SIGKILL: orphaned vendor CLIs ignore SIGTERM (observed 2026-10-13: 47 of 47)
        killed += len(record.signalled) + in_folder
        if record.left or why:
            _report([w for w in (why, f"{len(record.left)} recorded helper(s) not verified" if record.left else "") if w])
            continue                            # the folder and its record stay; the next sweep retries
        try:
            (folder / LEFTOVER_RECORD).unlink()
        except OSError:
            pass                                # usually none was written
        try:
            folder.rmdir()
            removed += 1
        except OSError:
            pass                                # not empty yet (a killed CLI still exiting); the next sweep retries
    return {"stale": len(stale), "killed": killed, "removed": removed}
