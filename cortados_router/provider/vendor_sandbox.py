"""Stateless vendor lanes (cursor-agent, agy): the macOS Seatbelt profile and one sandboxed process per backend turn.

Contract: docs/STATELESS-VENDOR-LANES.md "Build contract" (2). This file starts as the shared types the lane adapters
import (LaneError, SandboxSpec, RunResult); build_profile and run are filled in by the sandbox worker.
Stdlib only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time

# kind -> retryable (the conversation re-routes to another lane for this turn). All are retryable for the turn; the
# kind is metadata for the views and logs. Messages are fixed words, never vendor output or prompt text.
LANE_ERROR_KINDS: dict[str, bool] = {
    "not-signed-in": True,
    "timeout": True,
    "exec-failed": True,
    "bad-output": True,
    "model-unavailable": True,
    "rate-limited": True,
    "vendor-error": True,
    "too-large": True,
    "unsupported": True,
    "binary-missing": True,
    "settings-refused": True,
    "forbidden-env": True,
    "sandbox-unavailable": True,
}


class LaneError(Exception):
    """A vendor lane could not serve this turn. `kind` is one of LANE_ERROR_KINDS; `retryable` says the turn may be
    re-routed to another lane. The message is fixed words only (never vendor output, prompt text or paths that may be
    private)."""

    def __init__(self, kind: str, message: str = "") -> None:
        if kind not in LANE_ERROR_KINDS:
            raise ValueError(f"unknown lane error kind: {kind!r}")
        self.kind = kind
        self.retryable = LANE_ERROR_KINDS[kind]
        super().__init__(message or kind)


@dataclass(frozen=True)
class SandboxSpec:
    """What one lane's Seatbelt profile allows beyond the per-turn workdir. Every path is absolute."""
    binary: str
    exec_literals: tuple[str, ...] = ()
    exec_subpaths: tuple[str, ...] = ()
    read_literals: tuple[str, ...] = ()
    read_subpaths: tuple[str, ...] = ()
    write_subpaths: tuple[str, ...] = ()
    loopback: bool = False


@dataclass
class LaneOutput:
    text: str
    usage: dict
    vendor_ref: str | None


@dataclass
class RunResult:
    stdout: str
    stderr: str
    exit_code: int
    elapsed_s: float
    workdir: str = ""
    notes: list[str] = field(default_factory=list)


@dataclass
class LaneOutput:
    text: str
    usage: dict
    vendor_ref: str | None


def _path(path):
    if (not isinstance(path, str) or not os.path.isabs(path)
            or os.path.normpath(path) != path or path.startswith('//')
            or any(c in path for c in '"\\\n\r\0()')):
        raise ValueError('invalid sandbox path')
    return '"' + path + '"'


def build_profile(spec, *, workdir, home):
    def filters(kind, paths):
        return ' '.join('(' + kind + ' ' + _path(p) + ')' for p in paths)
    writes = [workdir]
    if workdir.startswith(('/var/', '/tmp/')):
        writes.append('/private' + workdir)
    elif workdir.startswith(('/private/var/', '/private/tmp/')):
        writes.append(workdir[len('/private'):])
    lines = ['(version 1)', '(allow default)', '(deny network*)',
             '(allow network-outbound (remote tcp "*:443"))',
             '(allow network-outbound (literal "/private/var/run/mDNSResponder"))',
             '(allow system-socket)']
    if spec.loopback:
        lines += ['(allow network-bind (local ip "localhost:*"))',
                  '(allow network-inbound (local ip "localhost:*"))',
                  '(allow network-outbound (remote ip "localhost:*"))']
    lines += ['(deny process-exec*)',
              '(allow process-exec* ' + filters('literal', (spec.binary,) + spec.exec_literals)
              + ' ' + filters('subpath', spec.exec_subpaths) + ')',
              '(deny file-read* (subpath ' + _path(home) + '))',
              '(allow file-read* ' + filters('literal', (home, spec.binary) + spec.read_literals)
              + ' ' + filters('subpath', (workdir,) + spec.read_subpaths) + ')',
              '(deny file-write*)',
              '(allow file-write* ' + filters('subpath', tuple(writes) + spec.write_subpaths
                                             + ('/private/var/folders',))
              + ' (literal "/dev/null") (literal "/dev/tty") (regex #"^/dev/ttys"))']
    return '\n'.join(lines) + '\n'


def run(argv, *, spec, env, timeout_s, refusal_patterns=(), stdin_text=None,
        tmp_root=None, sandbox_exec='/usr/bin/sandbox-exec', max_output_bytes=4_000_000):
    if not argv or argv[0] != spec.binary:
        raise ValueError('binary mismatch')
    if timeout_s <= 0 or max_output_bytes < 0:
        raise ValueError('invalid runner limit')
    started = time.monotonic()
    workdir = profile_dir = None
    proc = None
    threads = []
    notes = []
    error = None
    buffers = [bytearray(), bytearray()]
    lock = threading.Lock()
    failed = threading.Event()
    failure = []
    total = 0

    killed = threading.Event()

    def kill(sig):
        if proc is not None and not killed.is_set():
            try:
                os.killpg(proc.pid, sig)
                if sig == signal.SIGKILL:
                    killed.set()
            except ProcessLookupError:
                killed.set()

    def reader(stream, index):
        nonlocal total
        try:
            while True:
                chunk = os.read(stream.fileno(), 4096)
                if not chunk:
                    break
                with lock:
                    total += len(chunk)
                    kind = 'bad-output' if total > max_output_bytes else None
                    if kind is None:
                        buffers[index].extend(chunk)
                        text = buffers[index].decode('utf-8', errors='replace')
                        for pattern, category in refusal_patterns:
                            if pattern.search(text):
                                kind = category
                                break
                    if kind:
                        if not failure:
                            failure.append(kind)
                        failed.set()
                        kill(signal.SIGKILL)
                        break
        except OSError:
            with lock:
                if not failure:
                    failure.append('bad-output')
            failed.set()
        finally:
            stream.close()

    try:
        root = tmp_root or os.path.realpath(tempfile.gettempdir())
        workdir = tempfile.mkdtemp(prefix='cortados-vendor-', dir=root)
        os.chmod(workdir, 0o700)
        profile_dir = tempfile.mkdtemp(prefix='cortados-profile-', dir=root)
        profile = os.path.join(profile_dir, 'profile.sb')
        content = build_profile(spec, workdir=workdir, home=env.get('HOME', os.path.expanduser('~')))
        with os.fdopen(os.open(profile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as f:
            f.write(content)
        try:
            proc = subprocess.Popen([sandbox_exec, '-f', profile, *argv], cwd=workdir, env=env,
                                    start_new_session=True,
                                    stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except (FileNotFoundError, PermissionError) as exc:
            kind = 'sandbox-unavailable' if exc.filename == sandbox_exec else 'exec-failed'
            raise LaneError(kind) from None
        for i, stream in enumerate((proc.stdout, proc.stderr)):
            thread = threading.Thread(target=reader, args=(stream, i), daemon=True)
            threads.append(thread)
            thread.start()
        if stdin_text is not None:
            def writer():
                try:
                    proc.stdin.write(stdin_text.encode('utf-8'))
                    proc.stdin.flush()
                except (BrokenPipeError, OSError):
                    pass
                finally:
                    proc.stdin.close()
            thread = threading.Thread(target=writer, daemon=True)
            threads.append(thread)
            thread.start()
        while proc.poll() is None or any(t.is_alive() for t in threads):
            if failed.is_set():
                raise LaneError(failure[0])
            if time.monotonic() - started >= timeout_s:
                kill(signal.SIGTERM)
                # The leader can exit before its descendants: grace applies to the group.
                time.sleep(2)
                kill(signal.SIGKILL)
                raise LaneError('timeout')
            failed.wait(0.01)
        if failure:
            raise LaneError(failure[0])
        stdout, stderr = (b.decode('utf-8', errors='replace') for b in buffers)
        if proc.returncode == 71 and 'sandbox-exec:' in stderr:
            raise LaneError('sandbox-unavailable')
        return RunResult(stdout, stderr, proc.returncode, time.monotonic() - started, workdir, notes)
    except BaseException as exc:
        error = exc
        raise
    finally:
        kill(signal.SIGKILL)
        if proc is not None:
            proc.wait()
        for thread in threads:
            thread.join(timeout=2)
        for path in (workdir, profile_dir):
            if path:
                try:
                    shutil.rmtree(path)
                except OSError:
                    notes.append('sandbox cleanup failed')
        if error is not None:
            error.notes = notes
            error.workdir = workdir or ''
