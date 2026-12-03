"""Stateless vendor lanes (cursor-agent, agy): the macOS Seatbelt profile and one sandboxed process per backend turn.

Contract: docs/STATELESS-VENDOR-LANES.md "Build contract" (2). This file starts as the shared types the lane adapters
import (LaneError, SandboxSpec, RunResult); build_profile and run are filled in by the sandbox worker.
Stdlib only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
import logging
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.parse

from cortados_router.provider import run_procs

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


# Kinds that may pass with time (R2 finding 6). Every other kind is permanent for a PINNED request (configuration,
# binary, sandbox, the request's own content): answered as a client error (400), never a retryable 503.
TRANSIENT_KINDS = frozenset({"timeout", "not-signed-in", "rate-limited", "vendor-error", "exec-failed",
                             "bad-output", "model-unavailable"})


def pin_client_error(kind: str) -> bool:
    """A pinned turn failing with this kind is the client's (or the owner's configuration's) to fix: 400."""
    return kind not in TRANSIENT_KINDS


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


def _path(path):
    if (not isinstance(path, str) or not os.path.isabs(path)
            or os.path.normpath(path) != path or path.startswith('//')
            or any(c in path for c in '"\\\n\r\0()')):
        raise ValueError('invalid sandbox path')
    return '"' + path + '"'


# Local services on this machine a loopback-enabled lane must never reach (R2 finding 2c): this repo's own vllm-mlx
# backend (local_backend.SERVE_DEFAULTS port 8000, behind the gate's token and governor; #175 finding 2), S1 (8431),
# the provider (8432), Ollama (11434) and the local gate (local_gate.DEFAULT_PORT 11435, or CORTADOS_LOCAL_GATE_PORT).
# Seatbelt cannot restrict loopback to the port the vendor binds itself, so these are denied explicitly AFTER the allow.
# The node's configured backend ports (vllm_mlx.serve.port, the upstream address) are added by _backend_ports.
LOCAL_SERVICE_PORTS = (8000, 8431, 8432, 11434, 11435)

# Refusal patterns are searched over a rolling tail of each stream (R2 finding 4): every pattern must match within
# this many bytes. The full buffer is kept only for the result.
SCAN_WINDOW = 4096


def _backend_ports():
    """The loopback ports the node's configured local backend listens on, read through local_backend's own config
    reader (one owner, #175 finding 2): vllm_mlx.serve.port and the port of the `upstream` address the gate relays to.
    A missing or invalid config, or any failure reading it, is no extra port: LOCAL_SERVICE_PORTS still denies the
    default 8000, and the profile never fails open."""
    try:
        from cortados_router import local_backend
        cfg = local_backend.load()
        ports = []
        serve = cfg.get('serve') or {}
        if isinstance(serve.get('port'), int) and not isinstance(serve['port'], bool):
            ports.append(serve['port'])
        upstream = cfg.get('upstream')
        if isinstance(upstream, str):
            port = urllib.parse.urlparse(upstream).port
            if port is not None:
                ports.append(port)
        return [p for p in ports if 0 < p < 65536]
    except Exception:
        return []


def _local_service_ports():
    ports = list(LOCAL_SERVICE_PORTS)
    raw = os.environ.get('CORTADOS_LOCAL_GATE_PORT', '')
    if raw.isdigit() and 0 < int(raw) < 65536 and int(raw) not in ports:
        ports.append(int(raw))
    for port in _backend_ports():
        if port not in ports:
            ports.append(port)
    return ports


def _spellings(path):
    """A path under macOS's /var or /tmp alias, in both spellings (Seatbelt sees the resolved one)."""
    if path.startswith(('/var/', '/tmp/')) or path in ('/var', '/tmp'):
        return [path, '/private' + path]
    if path.startswith(('/private/var/', '/private/tmp/')) or path in ('/private/var', '/private/tmp'):
        return [path, path[len('/private'):]]
    return [path]


def user_temp_root():
    """The per-user temp root (`/private/var/folders/<xx>/<hash>`, holding T, C and 0): the parent of the realpath of
    the system temp dir when that is the per-user `T`, else that temp dir itself."""
    temp = os.path.realpath(tempfile.gettempdir())
    return os.path.dirname(temp) if os.path.basename(temp) == 'T' else temp


def refusal_text(stdout, stderr):
    """What refusal patterns may read (R2 finding 1): stderr always, stdout only when it is not a JSON result (its
    first non-blank character is not `{`), so the model's own answer is never taken for a vendor refusal."""
    return stderr + '\n' + ('' if stdout.lstrip().startswith('{') else stdout)


def error_fields(data, keys):
    """A failed vendor result's own error fields as text (top-level strings, or the strings one level inside a dict),
    never its `result` / `response`: the model's answer is not evidence of a vendor failure (R2 finding 1)."""
    parts = []
    for key in keys:
        value = data.get(key)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, dict):
            parts += [v for v in value.values() if isinstance(v, str)]
    return '\n'.join(parts)


def build_profile(spec, *, workdir, home, user_temp=None):
    def filters(kind, paths):
        return ' '.join('(' + kind + ' ' + _path(p) + ')' for p in paths)
    user_temp = user_temp or user_temp_root()
    workdirs = _spellings(workdir)
    # The per-user temp root and /tmp hold other processes' scratch (the provider's bridge sessions keep their
    # bridge-token mcp.json in $TMPDIR/cortados-bridge-*): denied for read and write, then only the turn's own
    # workdir and the per-user cache dir C are allowed again (later, more specific allow wins).
    temp_denied = _spellings(user_temp) + ['/private/tmp', '/tmp']
    cache = _spellings(user_temp + '/C')
    lines = ['(version 1)', '(allow default)', '(deny network*)',
             '(allow network-outbound (remote tcp "*:443"))',
             '(allow network-outbound (literal "/private/var/run/mDNSResponder"))',
             '(allow system-socket)']
    if spec.loopback:
        lines += ['(allow network-bind (local ip "localhost:*"))',
                  '(allow network-inbound (local ip "localhost:*"))',
                  '(allow network-outbound (remote ip "localhost:*"))']
        lines += ['(deny network-outbound (remote ip "localhost:%d"))' % port for port in _local_service_ports()]
    lines += ['(deny process-exec*)',
              '(allow process-exec* ' + filters('literal', (spec.binary,) + spec.exec_literals)
              + ' ' + filters('subpath', spec.exec_subpaths) + ')',
              '(deny file-read* ' + filters('subpath', [home] + temp_denied) + ')',
              '(allow file-read* ' + filters('literal', (home, spec.binary) + spec.read_literals)
              + ' ' + filters('subpath', tuple(workdirs) + spec.read_subpaths + tuple(cache)) + ')',
              '(deny file-write*)',
              '(deny file-write* ' + filters('subpath', temp_denied) + ')',
              '(allow file-write* ' + filters('subpath', tuple(workdirs) + spec.write_subpaths + tuple(cache))
              + ' (literal "/dev/null") (literal "/dev/tty") (regex #"^/dev/ttys"))']
    return '\n'.join(lines) + '\n'


def run(argv, *, spec, env, timeout_s, refusal_patterns=(), stdin_text=None,
        tmp_root=None, sandbox_exec='/usr/bin/sandbox-exec', max_output_bytes=4_000_000, before_start=None):
    """One sandboxed vendor process (contract: docs/STATELESS-VENDOR-LANES.md "Build contract" 2). `before_start`
    (#175 finding 3), when given, is called with the fresh workdir's path once it exists and before the process
    starts: the driver's per-turn check on the actual directory (agy's dotenv guard). Whatever it raises ends the run
    as the runner's own failures do: nothing was started, the workdir and profile are removed, `.workdir` is set."""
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
    signal_lock = threading.Lock()  # reader failure and main-loop cleanup must not race to signal the same group
    # stdout's first non-blank byte: '{' means a JSON result began, which refusal patterns never read (finding 1).
    stdout_json = [None]

    def kill(sig, reason):
        with signal_lock:
            if proc is not None and not killed.is_set():
                try:
                    logging.getLogger(__name__).warning("vendor backend pid=%s: signal=%d reason=%s elapsed=%.3fs",
                                                        proc.pid, sig, reason, time.monotonic() - started)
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
                        buffer = buffers[index]
                        start = max(0, len(buffer) - SCAN_WINDOW)
                        buffer.extend(chunk)
                        if index == 0 and stdout_json[0] is None:
                            lead = chunk.lstrip()
                            if lead:
                                stdout_json[0] = lead[:1] == b'{'
                        if refusal_patterns and (index == 1 or not stdout_json[0]):
                            # A rolling tail (the previous SCAN_WINDOW bytes + this chunk), never the whole buffer.
                            text = bytes(buffer[start:]).decode('utf-8', errors='replace')
                            for pattern, category in refusal_patterns:
                                if pattern.search(text):
                                    kind = category
                                    break
                    if kind:
                        if not failure:
                            failure.append(kind)
                        failed.set()
                        kill(signal.SIGKILL, kind)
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
        # The vendor's temp files stay inside the turn's workdir (finding 2): the profile denies the per-user temp root.
        scratch = os.path.join(workdir, 'tmp')
        os.mkdir(scratch, 0o700)
        env = dict(env, TMPDIR=scratch)
        for name in ('TMP', 'TEMP'):
            if name in env:
                env[name] = scratch
        profile_dir = tempfile.mkdtemp(prefix='cortados-profile-', dir=root)
        profile = os.path.join(profile_dir, 'profile.sb')
        content = build_profile(spec, workdir=workdir, home=env.get('HOME', os.path.expanduser('~')))
        with os.fdopen(os.open(profile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as f:
            f.write(content)
        if before_start is not None:
            before_start(workdir)                    # the turn's own fresh directory, checked, not assumed (#175)
        try:
            proc = subprocess.Popen([sandbox_exec, '-f', profile, *argv], cwd=workdir, env=env,
                                    start_new_session=True,
                                    stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except (FileNotFoundError, PermissionError) as exc:
            kind = 'sandbox-unavailable' if exc.filename == sandbox_exec else 'exec-failed'
            raise LaneError(kind) from None
        run_procs.track(proc)                        # ended with its run (docs/RUN-ENDED.md)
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
                kill(signal.SIGTERM, 'timeout')
                # The leader can exit before its descendants: grace applies to the group.
                time.sleep(2)
                kill(signal.SIGKILL, 'timeout')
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
        kill(signal.SIGKILL, 'exception-cleanup' if error is not None else 'cleanup')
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
