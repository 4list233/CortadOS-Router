#!/usr/bin/env python3
"""One full-suite slot per host (#110; docs: README "One full suite at a time per host").

    suite_slot.py run [--label TEXT] [--max-wait SECONDS] [--grace SECONDS] -- COMMAND...
    suite_slot.py status

`run` waits for the slot, runs COMMAND in a process group of its own with the caller's stdio and returns its exit code
(128+n for a death by signal n). `status` prints the owner and the queue as JSON.

AUTHORITY. An exclusive kernel flock on slot.lock, nothing else. owner.json and the tickets' contents are information (and,
while the lock is held, what a nested run is checked against); no lock is ever deleted or taken over because of a pid, an age or a process listing.

DIRECTORY. ~/.config/cortados/suite-slot of the password database's home: the per-user folder the host's other machine-wide
locks already live in (local-gate-epoch.lock). Not $CORTADOS_HOME (every suite has a throwaway one), not $HOME or
$TMPDIR (tests and sandboxes replace them): two runs that disagree about the folder would hold two "only" slots.
CORTADOS_SUITE_SLOT_DIR overrides it FOR TESTS ONLY; it must be absolute. Folder 0700, files 0600, all ours, no symlinks.

QUEUE. Each waiter holds a flock on a numbered ticket file; numbers are given out under queue.lock. Only the lowest ticket
whose flock is held may try slot.lock. A dead waiter's ticket is free, so it is skipped and swept. Every attempt on
slot.lock or on somebody's ticket happens under queue.lock, so a probe (`status`) can never make a real attempt fail.

HOLDING. The wrapper (this process) forks a GUARD, which leads the new process group and starts COMMAND inside it. The two
share the open lock; COMMAND does not inherit it, so a daemon that left the group (setsid) holds nothing. Either may die
by SIGKILL and the other ends the group before the slot is free:
  - wrapper dead (a gate's killpg on timeout): the guard, outside that group, sees its control pipe close;
  - guard dead: the wrapper sees the result pipe close and kills the group. The guard is not reaped until the group is
    empty, so its group id cannot be reissued: no signal here ever rests on a pid read from a listing.
When COMMAND ends, whatever it left in the group gets SIGTERM, then SIGKILL after --grace, before the release. For that
SIGKILL the guard steps out of the group, so it goes on holding the lock even if the wrapper is killed meanwhile.
FAIL CLOSED: the slot is held until a listing confirms the group empty; a failed listing is not "empty" and there is no
time limit, only a line every 30 s naming what is left. The way out is the operator's: end those processes, or as a last
resort SIGKILL the tool's remaining processes (the wrapper and, if it lives, the guard). Other limits: both killed at
once frees the slot with COMMAND still running; a process that left the group is not followed.

STDIN. COMMAND inherits it, except a terminal: then it gets /dev/null, because its group is not the terminal's foreground
group and a read would stop it (SIGTTIN) while it holds the slot. Opening /dev/tty itself is not covered.

NESTED. COMMAND gets CORTADOS_SUITE_SLOT_TOKEN. A `run` whose token matches the hash in owner.json WHILE slot.lock is held
AND whose own process group is the guarded one recorded there runs its command at once, in the same group (so the holder
still ends it). Any other run waits like everybody else, so a COMMAND that waits for a nested run it started in another
group or session waits for itself: use --max-wait there.

GATE. With CSTACK_STEP_WAIT_FILE set, {"state":"waiting"|"running","at":<time.time()>} lines are appended to that existing
file; a failed write is reported on stderr and the run goes on. The variable is removed from COMMAND's environment.

Waiting defaults to 4 h (owner decision 2026-12-03), so a busy host cannot hang a waiter indefinitely.
CORTADOS_SUITE_SLOT_MAX_WAIT configures seconds; --max-wait overrides it. Timeout exits 75.
Exit codes of its own: 2 usage, 75 --max-wait, 125 the slot could not be used (COMMAND did not run), 126/127 COMMAND could
not be started, 128+n signal n.
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import hmac
import json
import math
import os
import pwd
import re
import secrets
import select
import shlex
import signal
import stat
import subprocess
import sys
import time

DIR_ENV = "CORTADOS_SUITE_SLOT_DIR"
TOKEN_ENV = "CORTADOS_SUITE_SLOT_TOKEN"
WAIT_FILE_ENV = "CSTACK_STEP_WAIT_FILE"
SLOT, QUEUE, OWNER = "slot.lock", "queue.lock", "owner.json"
TICKET = re.compile(r"ticket-(\d{12})\Z")
POLL_S = 0.2                # one small directory scan per waiter and poll
GRACE_S = 10.0              # SIGTERM to SIGKILL: time for a suite's own clean-up
KILL_WAIT_S = 30.0          # between reports that a SIGKILLed group is still not confirmed empty; not a limit
KILL_NOW = b"K"             # the wrapper's word to the guard: the grace is over
STATUS_WAIT_S = 10.0        # queue.lock is held for milliseconds
EX_TEMPFAIL, EX_SLOT, EX_NOEXEC, EX_NOTFOUND = 75, 125, 126, 127

pending: list = []          # TERM/INT received and not handled yet


class SlotError(Exception):
    """The slot cannot be used; nothing ran."""


class Interrupted(Exception):
    def __init__(self, sig):
        super().__init__(sig)
        self.sig = sig


class TimedOut(Exception):
    pass


def say(text: str) -> None:
    try:
        print(f"suite-slot: {text}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass                # nobody reads our messages any more; the slot's state must not depend on it


# --- directory and files --------------------------------------------------------------------------------------------

def slot_dir() -> str:
    override = os.environ.get(DIR_ENV)
    if override is not None:
        if not os.path.isabs(override):
            raise SlotError(f"{DIR_ENV} must be an absolute path")
        return override
    return os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".config", "cortados", "suite-slot")


def open_dir(create: bool):
    """The checked directory's fd, or None when it is absent and create is false."""
    path = slot_dir()
    if create:
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if not create:
            return None
        raise
    st = os.fstat(fd)
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        os.close(fd)
        raise SlotError(f"{path} must be ours with mode 0700 (uid {st.st_uid}, mode {stat.S_IMODE(st.st_mode):04o})")
    return fd


def open_file(dirfd: int, name: str, flags: int) -> int:
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dirfd)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
        os.close(fd)
        raise SlotError(f"{name} in {slot_dir()} must be a regular file of ours with mode 0600")
    return fd


def open_lock_file(dirfd: int, name: str, create: bool) -> int:
    """Open a lock file, creating it once. On macOS open(O_CREAT) of a name that another process is creating at that moment
    can fail with ENOENT, so a first use by several processes retries; a folder that is really gone still ends in ENOENT."""
    for attempt in range(100):
        try:
            return open_file(dirfd, name, os.O_RDWR)
        except FileNotFoundError:
            if not create or attempt == 99:
                raise
        try:
            return open_file(dirfd, name, os.O_RDWR | os.O_CREAT | os.O_EXCL)
        except (FileExistsError, FileNotFoundError):
            time.sleep(0.01)
    raise AssertionError("unreachable")


def check_same(dirfd: int, name: str, fd: int) -> None:
    """Somebody who deleted or replaced a lock file made two locks out of one: refuse instead of running twice."""
    for what, held, path, where in ((name, fd, name, dirfd), (slot_dir(), dirfd, slot_dir(), None)):
        a = os.fstat(held)
        try:
            b = os.stat(path, dir_fd=where, follow_symlinks=False)
        except FileNotFoundError:
            raise SlotError(f"{what} was deleted while in use")
        if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
            raise SlotError(f"{what} was replaced while in use")


def try_lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            return False
        raise


def probe_held(fd: int) -> bool:
    if not try_lock(fd):
        return True
    fcntl.flock(fd, fcntl.LOCK_UN)
    return False


def read_json(dirfd: int, name: str):
    """(record or None, 'ok' | 'missing' | 'unreadable'): information only."""
    try:
        fd = open_file(dirfd, name, os.O_RDONLY)
    except FileNotFoundError:
        return None, "missing"
    except (OSError, SlotError):
        return None, "unreadable"
    with os.fdopen(fd, "rb") as f:
        try:
            value = json.loads(f.read(65536))
        except ValueError:
            return None, "unreadable"
    return (value, "ok") if isinstance(value, dict) else (None, "unreadable")


def write_all(fd: int, value: dict) -> None:
    data = (json.dumps(value) + "\n").encode()
    while data:
        data = data[os.write(fd, data):]


def about(label: str) -> dict:
    """Who is asking: for people only."""
    def line(argv):
        try:
            r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        return (r.stdout.strip() or None) if r.returncode == 0 else None
    return {"pid": os.getpid(), "start_time": line(["/bin/ps", "-o", "lstart=", "-p", str(os.getpid())]), "label": label,
            "cwd": os.getcwd(), "commit": line(["git", "rev-parse", "HEAD"]), "since": time.time()}


# --- queue ----------------------------------------------------------------------------------------------------------

class Slot:
    def __init__(self, create: bool = True):
        self.dirfd = open_dir(create)
        if self.dirfd is None:
            raise FileNotFoundError(slot_dir())
        self.queue = open_lock_file(self.dirfd, QUEUE, create)
        self.lock = open_lock_file(self.dirfd, SLOT, create)
        self.ticket = None          # (name, fd)

    def enter(self, deadline) -> None:
        """Take queue.lock, noticing signals and the deadline."""
        while True:
            if pending:
                raise Interrupted(pending[0])
            if try_lock(self.queue):
                try:
                    check_same(self.dirfd, QUEUE, self.queue)
                    check_same(self.dirfd, SLOT, self.lock)
                except BaseException:
                    self.leave()
                    raise
                return
            if deadline is not None and time.monotonic() >= deadline:
                raise TimedOut()
            time.sleep(0.01)

    def leave(self) -> None:
        fcntl.flock(self.queue, fcntl.LOCK_UN)

    def live_tickets(self, sweep: bool) -> list:
        """Names of the tickets whose waiter lives, in order. Under queue.lock."""
        live = []
        for name in sorted(n for n in os.listdir(self.dirfd) if TICKET.match(n)):
            if self.ticket and name == self.ticket[0]:
                live.append(name)
                continue
            try:
                fd = open_file(self.dirfd, name, os.O_RDONLY)
            except FileNotFoundError:
                continue
            try:
                if not try_lock(fd):
                    live.append(name)
                elif sweep:         # its flock is free: the kernel says the waiter is gone
                    os.unlink(name, dir_fd=self.dirfd)
            finally:
                os.close(fd)
        return live

    def join(self, record: dict, deadline) -> None:
        self.enter(deadline)
        try:
            names = [n for n in os.listdir(self.dirfd) if TICKET.match(n)]
            name = "ticket-%012d" % (max((int(TICKET.match(n).group(1)) for n in names), default=0) + 1)
            fd = open_file(self.dirfd, name, os.O_RDWR | os.O_CREAT | os.O_EXCL)
            self.ticket = (name, fd)
            if not try_lock(fd):
                raise SlotError(f"{name}: a new ticket is already locked")
            write_all(fd, record)
        except BaseException:
            self._drop_ticket()
            raise
        finally:
            self.leave()

    def _drop_ticket(self) -> None:
        if self.ticket:
            name, fd = self.ticket
            self.ticket = None
            try:
                os.unlink(name, dir_fd=self.dirfd)
            except FileNotFoundError:
                pass
            os.close(fd)

    def abandon(self) -> None:
        """Leave the queue. Without queue.lock at hand the ticket is only unlocked: the next waiter sweeps it."""
        if self.ticket and try_lock(self.queue):
            try:
                self._drop_ticket()
            finally:
                self.leave()
        elif self.ticket:
            os.close(self.ticket[1])
            self.ticket = None

    def attempt(self, record: dict, deadline):
        """(got the slot, position, owner record). Position 1 is next."""
        self.enter(deadline)
        try:
            live = self.live_tickets(sweep=True)
            if self.ticket[0] not in live:
                raise SlotError("our ticket was lost")
            position = live.index(self.ticket[0]) + 1
            if os.stat(self.ticket[0], dir_fd=self.dirfd, follow_symlinks=False).st_ino != \
                    os.fstat(self.ticket[1]).st_ino:
                raise SlotError("our ticket was replaced")
            if position == 1 and try_lock(self.lock):
                self.write_owner(record)
                self._drop_ticket()
                return True, 0, None
            return False, position, read_json(self.dirfd, OWNER)[0]
        finally:
            self.leave()

    def write_owner(self, record: dict) -> None:
        # Not optional although it only informs: without it a nested run could not prove itself and would deadlock.
        tmp = OWNER + ".tmp"
        fd = open_file(self.dirfd, tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        try:
            write_all(fd, record)
        finally:
            os.close(fd)
        os.replace(tmp, OWNER, src_dir_fd=self.dirfd, dst_dir_fd=self.dirfd)

    def release(self) -> None:
        """After the group is gone. The kernel frees the lock when the last process holding this open file closes it."""
        try:
            os.unlink(OWNER, dir_fd=self.dirfd)
        except OSError:
            pass            # a leftover record is reported "stale" once the lock is free
        os.close(self.lock)

    def is_nested(self, token: str, deadline) -> bool:
        self.enter(deadline)
        try:
            if not probe_held(self.lock):
                return False
            owner = read_json(self.dirfd, OWNER)[0] or {}
        finally:
            self.leave()
        # The group is what the holder can end. While the lock is held its id cannot be another group's: see HOLDING.
        want, group = owner.get("token_sha256"), owner.get("group")
        return type(group) is int and group == os.getpgrp() and isinstance(want, str) \
            and hmac.compare_digest(want.encode(), token_hash(token).encode())


def token_hash(token: str) -> str:
    return hashlib.sha256(os.fsencode(token)).hexdigest()


def public(record) -> dict:
    return {k: v for k, v in (record or {}).items() if k != "token_sha256"}


def describe(owner) -> str:
    if not owner:
        return "owner not recorded"
    return "owner " + " ".join(f"{k}={json.dumps(owner.get(k))}" for k in ("pid", "label", "cwd", "commit", "start_time",
                                                                         "since"))


def note_wait(state: str) -> None:
    path = os.environ.get(WAIT_FILE_ENV)
    if not path:
        return
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("not a regular file")
            data = (json.dumps({"state": state, "at": time.time()}) + "\n").encode()
            if os.write(fd, data) != len(data):
                raise OSError("short write")
        finally:
            os.close(fd)
    except (OSError, ValueError) as exc:
        say(f"{WAIT_FILE_ENV}: could not record {state!r}: {exc}")


def wait_for_slot(slot: Slot, record: dict, deadline) -> None:
    slot.join({k: v for k, v in record.items() if k != "token_sha256"}, deadline)
    shown = owner = None
    while True:
        record["since"] = time.time()
        got, position, owner = slot.attempt(record, deadline)
        if got:
            return
        key = (position, (owner or {}).get("token_sha256"))
        if key != shown:
            shown = key
            say(f"waiting, position {position}; {describe(owner)}")
        left = POLL_S if deadline is None else min(POLL_S, deadline - time.monotonic())
        if left <= 0:
            raise TimedOut()
        time.sleep(left)


# --- the command's group ----------------------------------------------------------------------------------------------

def live_members(pgid: int):
    """Live members of the group except this process, or None when the listing failed."""
    try:
        with subprocess.Popen(["/bin/ps", "-Ao", "pid=,pgid=,stat="], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) as ps:
            try:
                out, _ = ps.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                ps.kill()
                return None
        rows = [(int(pid), int(group), state) for pid, group, state in (row.split() for row in out.splitlines())]
    except (OSError, ValueError):
        return None
    if ps.returncode != 0 or os.getpid() not in [pid for pid, _, _ in rows]:
        return None             # a listing without ourselves is not a full one: it must not read as "empty"
    return [pid for pid, group, state in rows
            if group == pgid and pid not in (os.getpid(), ps.pid) and not state.startswith("Z")]


def kill_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):       # only zombies are left (EPERM on macOS)
        pass


def kill_until_empty(pgid: int, proc=None) -> None:
    """SIGKILL the group until a listing confirms that nothing of it lives. No limit: a slot released on a guess is two
    suites at once. The caller keeps the id from being reissued (it is, or has not reaped, the process it belongs to)."""
    report = time.monotonic() + KILL_WAIT_S
    while True:
        kill_group(pgid, signal.SIGKILL)
        if proc is not None:
            proc.poll()
        members = live_members(pgid)
        if members == []:
            return
        if time.monotonic() >= report:
            report = time.monotonic() + KILL_WAIT_S
            left = "the process listing failed" if members is None else f"left: {members}"
            say(f"still holding the slot: group {pgid} is not confirmed empty after SIGKILL ({left}). End those processes; "
                f"as a last resort SIGKILL every process of the tool that says this (this one is {os.getpid()}), which "
                f"frees the slot unconfirmed")
        time.sleep(0.05)


def step_out() -> None:
    """Move this process (the leader of its group) into a new group, so that it survives a SIGKILL of the old one. A leader
    cannot found another group itself: a helper does, and ends once this process has joined. While this process lives its
    pid, the old group's id, cannot be reissued."""
    r, w = os.pipe()
    try:
        helper = os.fork()
        if helper == 0:
            try:
                os.close(w)
                os.read(r, 1)           # EOF: joined, or the guard is gone
            finally:
                os._exit(0)
        try:
            os.setpgid(helper, helper)
            os.setpgid(0, helper)
        finally:
            os.close(w)
            w = None
            os.waitpid(helper, 0)
    finally:
        os.close(r)
        if w is not None:
            os.close(w)


def command_stdin():
    """Not the terminal: the command's group is not its foreground group, so a read would stop the command (SIGTTIN) for
    ever while it holds the slot."""
    return subprocess.DEVNULL if os.isatty(0) else None


def told(ctl_r: int, wait: float):
    """The wrapper's word: KILL_NOW, b"" when the wrapper is gone, None when there is none yet."""
    return os.read(ctl_r, 1) if select.select([ctl_r], [], [], wait)[0] else None


def guard_main(slot: Slot, record: dict, command: list, env: dict, ctl_r: int, res_w: int, grace: float) -> None:
    """Lead the group, run the command, and end what is left of the group. Never returns."""
    group = os.getpgrp()
    stop = []
    # Signals aimed at the whole group must not end or stop the guard; handlers (not SIG_IGN) so that the command's exec
    # resets them to the default.
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda sig, _frame: stop.append(sig))
    for s in (signal.SIGHUP, signal.SIGQUIT, signal.SIGUSR1, signal.SIGUSR2, signal.SIGALRM, signal.SIGVTALRM,
              signal.SIGPROF, signal.SIGTSTP, signal.SIGTTIN, signal.SIGTTOU):
        signal.signal(s, lambda _sig, _frame: None)
    proc = code = order = None
    if stop:
        code = 128 + stop[0]
    else:
        try:
            slot.write_owner(dict(record, group=group))  # before the command: a nested run proves itself with it
        except (OSError, SlotError) as exc:
            say(f"cannot record the command's group: {exc}")
            code = EX_SLOT
    if code is None:
        try:
            proc = subprocess.Popen(command, env=env, stdin=command_stdin())
        except OSError as exc:
            say(f"cannot run {command[0]!r}: {exc.strerror or exc}")
            code = EX_NOTFOUND if isinstance(exc, FileNotFoundError) else EX_NOEXEC
    while code is None and order is None:
        rc = proc.poll()
        if rc is not None:
            code = rc if rc >= 0 else 128 - rc
        else:
            order = told(ctl_r, 0.05)
    if code is not None:
        try:
            os.write(res_w, b"%d\n" % code)
        except OSError:
            pass                                        # the wrapper is gone; the group still has to end
    if live_members(group) == []:
        os._exit(0)
    if order != KILL_NOW:
        os.killpg(group, signal.SIGTERM)
    end = time.monotonic() + grace
    while order != KILL_NOW and time.monotonic() < end:
        if live_members(group) == []:
            os._exit(0)
        if proc is not None:
            proc.poll()
        order = told(ctl_r, 0)
        time.sleep(0.05)
    while True:                                         # this process must outlive the SIGKILL: it holds the lock
        try:
            step_out()
            break
        except OSError as exc:
            say(f"cannot leave group {group} to end it, still holding the slot: {exc}")
            time.sleep(1)
    kill_until_empty(group, proc)
    os._exit(0)


def run_in_group(slot: Slot, record: dict, command: list, env: dict, grace: float) -> int:
    ctl_r, ctl_w = os.pipe()
    res_r, res_w = os.pipe()
    sys.stdout.flush()
    sys.stderr.flush()
    pid = os.fork()
    if pid == 0:
        try:
            os.setpgid(0, 0)
            os.close(ctl_w)
            os.close(res_r)
            guard_main(slot, record, command, env, ctl_r, res_w, grace)
        except BaseException as exc:
            say(f"guard failed: {exc!r}")
            os.killpg(os.getpid(), signal.SIGKILL)       # nothing of the group may outlive a broken guard; the wrapper,
        finally:                                         # which still holds the lock, confirms it
            os._exit(1)
    try:
        os.setpgid(pid, pid)                             # both sides, so the group exists before either signals it
    except (PermissionError, ProcessLookupError):
        pass
    os.close(ctl_r)
    os.close(res_w)
    data, first_signal, deadline = b"", None, None
    while True:
        while pending:
            sig = pending.pop(0)
            first_signal = first_signal or sig
            kill_group(pid, sig)
            if deadline is None:
                deadline = time.monotonic() + grace
        if deadline is not None and time.monotonic() >= deadline:
            # The guard does it, so that it still holds the slot if this process is killed next (a gate's TERM, then KILL).
            kill_group(pid, signal.SIGCONT)             # it may be stopped with its group
            try:
                os.write(ctl_w, KILL_NOW)
            except OSError:
                pass                                    # the guard is gone: the loop ends below
            deadline = math.inf
        if select.select([res_r], [], [], 0.05)[0]:
            chunk = os.read(res_r, 64)
            if not chunk:
                break                                   # the guard is gone, and stays unreaped until the group is empty
            data += chunk
    kill_until_empty(pid)
    os.waitpid(pid, 0)
    os.close(res_r)
    os.close(ctl_w)
    if data.endswith(b"\n"):
        return int(data)
    if first_signal is None:
        say("the guard was killed before the command ended; its group was ended")
    return 128 + signal.SIGKILL


def run_nested(command: list, env: dict) -> int:
    """Inside a held slot: same group, so the holder's own clean-up covers it."""
    try:
        proc = subprocess.Popen(command, env=env, stdin=command_stdin())
    except OSError as exc:
        say(f"cannot run {command[0]!r}: {exc.strerror or exc}")
        return EX_NOTFOUND if isinstance(exc, FileNotFoundError) else EX_NOEXEC
    while True:
        while pending:
            proc.send_signal(pending.pop(0))
        try:
            rc = proc.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            continue
        return rc if rc >= 0 else 128 - rc


# --- commands -----------------------------------------------------------------------------------------------------------

def cmd_run(args) -> int:
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda sig, _frame: pending.append(sig))
    deadline = None if args.max_wait is None else time.monotonic() + args.max_wait
    env = dict(os.environ)
    env.pop(WAIT_FILE_ENV, None)
    slot = Slot()
    try:
        token = os.environ.get(TOKEN_ENV)
        if token and slot.is_nested(token, deadline):
            os.close(slot.lock)
            return run_nested(args.command, env)
        token = secrets.token_hex(16)
        record = dict(about(args.label or shlex.join(args.command)[:120]), token_sha256=token_hash(token))
        note_wait("waiting")
        wait_for_slot(slot, record, deadline)
        if pending:
            raise Interrupted(pending[0])
        note_wait("running")
        env[TOKEN_ENV] = token
        code = run_in_group(slot, record, args.command, env, args.grace)
        slot.release()
        return code
    except Interrupted as exc:
        return 128 + exc.sig
    except TimedOut:
        owner = read_json(slot.dirfd, OWNER)[0]
        duration = "4 h" if args.max_wait == 14400 else f"{args.max_wait:g} s"
        say(f"suite slot busy after {duration}; {describe(owner)}")
        return EX_TEMPFAIL
    finally:
        slot.abandon()


def cmd_status(_args) -> int:
    try:
        slot = Slot(create=False)
    except FileNotFoundError:                           # nobody has used the slot on this host yet
        print(json.dumps({"state": "free", "owner": None, "queue": []}))
        return 0
    try:
        slot.enter(time.monotonic() + STATUS_WAIT_S)
    except TimedOut:
        raise SlotError("queue.lock stayed busy")
    try:
        held = probe_held(slot.lock)
        record, found = read_json(slot.dirfd, OWNER)
        waiting = [(n, read_json(slot.dirfd, n)[0]) for n in slot.live_tickets(sweep=False)]
    finally:
        slot.leave()
    owner = None
    if held or found != "missing":
        owner = dict(public(record), record="stale" if not held else "current" if found == "ok" else found)
    print(json.dumps({"state": "held" if held else "free", "owner": owner,
                      "queue": [dict(public(r), position=i) for i, (_, r) in enumerate(waiting, 1)]}, indent=2))
    return 0


def seconds(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("must be a finite number of seconds, zero or more")
    return value


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="One full-suite slot per host (#110).")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", usage="suite_slot.py run [--label TEXT] [--max-wait SECONDS] [--grace SECONDS] "
                                      "-- COMMAND...")
    run.add_argument("--label")
    run.add_argument("--max-wait", type=seconds, default=os.environ.get("CORTADOS_SUITE_SLOT_MAX_WAIT", "14400"),
                     help="exit 75 after this many seconds (env CORTADOS_SUITE_SLOT_MAX_WAIT; default 14400 / 4 h)")
    run.add_argument("--grace", type=seconds, default=GRACE_S, help="seconds from SIGTERM to SIGKILL (default 10)")
    run.add_argument("command", nargs=argparse.REMAINDER)
    sub.add_parser("status")
    args = parser.parse_args(argv)
    if args.cmd == "run":
        if args.command[:1] != ["--"] or len(args.command) < 2:
            parser.error("run needs -- COMMAND...")
        args.command = args.command[1:]
    try:
        return cmd_run(args) if args.cmd == "run" else cmd_status(args)
    except (SlotError, OSError) as exc:
        say(f"cannot use the slot in {os.environ.get(DIR_ENV) or 'its directory'}: {exc}")
        return EX_SLOT


if __name__ == "__main__":
    sys.exit(main())
