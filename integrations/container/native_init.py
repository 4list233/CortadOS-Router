"""In-container init of a native-harness run (docs/HYBRID-HARNESS.md §1 steps 9-15).

Standalone and stdlib only: cortados_router/native_harness.py passes this file's source to `python3 -I -c` in each
container, so the code that runs is always the reviewed repo copy. Every path comes from an argument (the host decides
the mount points); nothing here reads the host.

Modes (one per container):
  stage  --work W --base SHA --max-volume-bytes V --max-tree-bytes T
                                            stdin: a tar stream holding repo.bundle and prompt.txt
  token  --login L --home H --agent-bin B   refresh the login, write the access token only into H
  agent  --work W --home H --base SHA --model M --max-s N --max-volume-bytes V --agent-bin B [--http1]
  export --work W --max-bytes M             stdout: W/out/result.bundle, raw; nothing at all when over M bytes
  gate   --work W --base SHA --result SHA --accept CMD --max-s N --max-volume-bytes V --max-tree-bytes T
         [--protected P ...]
                                            stdin: a tar stream holding repo.bundle and result.bundle

Output: lines `I <json>` are the init's own; every line the agent or the acceptance command prints is passed on as
`A <line>`, so neither can forge an init line. Nothing the init reports is trusted by the host for a verdict: the host
checks the result from git data and takes the gate's verdict from the container's exit code.
Exit codes: 0 done; 3 init error; 5 a size limit passed (stage, agent, export, gate); gate: 0 pass, 1 fail, 124 timeout.

Volume watch (stage, agent and gate): Docker Desktop's named volumes have no quota, so while the agent, the acceptance
command or a git step that writes repository content (Bounds) runs, a thread of this init (PID 1, non-dumpable) measures
the writable volumes every few seconds and kills every other process once they pass --max-volume-bytes, hold more than
MAX_ENTRIES entries, or hold a directory it cannot read. Between two measurements a fast writer can overshoot, so a
checkout is also refused before it starts when its tree would expand past --max-tree-bytes (docs/HYBRID-HARNESS.md §4).
"""
import argparse
import base64
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time

INIT_ERROR = 3
GATE_FAIL = 1
GATE_TIMEOUT = 124
LIMIT_EXCEEDED = 5
MAX_ENTRIES = 1_000_000             # files + directories on the watched volumes; more counts as over the limit
WATCH_INTERVAL_S = 2.0              # the pause between two measurements (longer when a walk itself takes long)
GIT_PHASE_S = 300                   # all git steps of one phase together: stage, after the agent, before the acceptance
MAX_LISTING = 256 * 1024 ** 2       # bytes of a tree's listing (its path names); the host's audit holds them in memory
MAX_RECORD = 8192                   # one entry of that listing: Linux paths end at 4096
BLOCK = 4096                        # a file or directory takes at least one block on the volume
MAX_BUNDLE = 4 * 1024 ** 3          # a whole repository's history
MAX_PROMPT = 200_000                # the host's own limit on the task file
MAX_LINE = 1024 * 1024              # one stream-json line; longer lines are cut
KILL_GRACE_S = 10
PATH = "/usr/local/bin:/usr/bin:/bin"
PROXY_VARS = ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "GLOBAL_AGENT_HTTPS_PROXY",
              "GLOBAL_AGENT_HTTP_PROXY", "NO_PROXY", "no_proxy")
AGENT_NAME = "Cursor agent"
AGENT_EMAIL = "cursor-agent@cortados.invalid"
LEFTOVER_MESSAGE = "cursor: uncommitted work"
# Every git call of the init: no hooks, no fsmonitor, no signing program, no system or global config. A task can edit
# the repo's own .git/config; these switches win over it for the programs they name.
GIT = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false",
       "-c", "tag.gpgsign=false", "-c", "user.name=" + AGENT_NAME, "-c", "user.email=" + AGENT_EMAIL,
       "-c", "advice.detachedHead=false", "-c", "init.defaultBranch=work", "-c", "gc.auto=0",
       "-c", "maintenance.auto=false"]
# $GIT_DIR/info/attributes wins over every .gitattributes in the tree: files are written exactly as stored. ident,
# eol=crlf and working-tree-encoding would make them larger than the sizes check_tree added up.
RAW_ATTRIBUTES = "* -text -ident !eol !filter !working-tree-encoding\n"
GIT_ENV = {"PATH": PATH, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
           "LANG": "C.UTF-8", "HOME": "/nonexistent"}

_out_lock = threading.Lock()


class InitError(Exception):
    pass


class LimitExceeded(Exception):
    """A size limit was passed, or would be."""


def emit(obj, stream=None):
    stream = stream or sys.stdout
    with _out_lock:
        stream.write("I " + json.dumps(obj, sort_keys=True) + "\n")
        stream.flush()


def _passthrough(pipe, stream):
    for raw in iter(lambda: pipe.readline(MAX_LINE), b""):
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        with _out_lock:
            stream.write("A " + line + "\n")
            stream.flush()


def git(cwd, *args, check=True, capture=True):
    p = subprocess.run(GIT + list(args), cwd=cwd, env=GIT_ENV, stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                       stderr=subprocess.PIPE if capture else subprocess.DEVNULL)
    if check and p.returncode != 0:
        raise InitError(f"git {args[0]} failed")
    return p.stdout.decode("utf-8", "replace").strip() if capture else ""


def no_dump():
    """Linux: make PID 1 non-dumpable, so a process of the same uid cannot open /proc/1/fd/1 to forge an init line."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(4, 0, 0, 0, 0)       # PR_SET_DUMPABLE = 4
    except Exception:
        pass


def kill_rest(proc):
    """End the agent and everything it left behind. As PID 1 of the container: every other process (kill(-1) spares
    the caller); else (tests) the agent's own process group."""
    try:
        if os.getpid() == 1:
            os.kill(-1, signal.SIGKILL)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    if os.getpid() == 1:
        while True:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if pid == 0:
                time.sleep(0.05)
                try:
                    os.kill(-1, signal.SIGKILL)
                except OSError:
                    pass


def volume_usage(roots):
    """Bytes allocated under `roots` (each inode once), or None: more than MAX_ENTRIES entries, or a directory that
    cannot be read (a hidden directory would hide its size, so it counts as over)."""
    seen, total, entries = set(), 0, 0
    stack = list(roots)
    while stack:
        top = stack.pop()
        try:
            it = os.scandir(top)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        with it:
            for entry in it:
                entries += 1
                if entries > MAX_ENTRIES:
                    return None
                try:
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError:
                    return None
                if (st.st_dev, st.st_ino) not in seen:
                    seen.add((st.st_dev, st.st_ino))
                    total += max(getattr(st, "st_blocks", 0) * 512, 0) or st.st_size
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
    return total


def _stop_all(proc):
    try:
        if os.getpid() == 1:
            os.kill(-1, signal.SIGKILL)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


def _watch(proc, roots, max_bytes, over):
    """Measure until proc ends; past the limit, record it in `over` and kill every other process."""
    while proc.poll() is None:
        started = time.monotonic()
        used = volume_usage(roots)
        if used is None or used > max_bytes:
            over.append(used)
            _stop_all(proc)
            return
        took = time.monotonic() - started
        deadline = time.monotonic() + max(WATCH_INTERVAL_S, 2 * took)
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)


def run_bounded(argv, cwd, env, stdin, max_s, stream, watch=None):
    """Run argv in its own session, passing its output on as `A` lines; (returncode, timed_out, over_limit).
    watch: (roots, max_bytes) to stop it when the volumes under roots pass max_bytes."""
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True)
    reader = threading.Thread(target=_passthrough, args=(proc.stdout, stream), daemon=True)
    reader.start()
    over = []
    watcher = None
    if watch:
        watcher = threading.Thread(target=_watch, args=(proc, watch[0], watch[1], over), daemon=True)
        watcher.start()
    timed_out = False
    try:
        proc.wait(timeout=max_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            pass
    kill_rest(proc)
    try:
        proc.wait(timeout=KILL_GRACE_S)
    except subprocess.TimeoutExpired:
        pass
    reader.join(timeout=KILL_GRACE_S)
    proc.stdout.close()
    if watcher:
        watcher.join(timeout=KILL_GRACE_S)
    return proc.returncode, timed_out, bool(over)


def check_tree(repo, commit, max_bytes, max_s, env=GIT_ENV):
    """LimitExceeded when checking out `commit` would write more than max_bytes, hold more than MAX_ENTRIES entries, or
    cannot be measured within max_s. Every path counts: a blob under many paths is written once per path. Sizes come
    from the object headers; no file content is inflated, and the listing is read as a stream. Directories are listed
    too (-t), so trees that nest into many empty ones count. The host runs this too (native_harness._check_pack)."""
    proc = subprocess.Popen(GIT + ["ls-tree", "-r", "-t", "-l", "-z", "--full-tree", commit], cwd=repo, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    late = threading.Event()

    def stop():
        late.set()
        proc.kill()

    timer = threading.Timer(max(max_s, 0), stop)
    timer.start()
    total = entries = listed = 0
    rest = b""
    try:
        for chunk in iter(lambda: proc.stdout.read1(65536), b""):
            listed += len(chunk)
            records = (rest + chunk).split(b"\0")
            rest = records.pop()
            for record in records:
                _mode, kind, _sha, size = record.split(b"\t", 1)[0].split()
                if kind == b"blob" and not size.isdigit():
                    raise InitError("the tree names a missing object")
                entries += 1
                total += max(-(-int(size) // BLOCK), 1) * BLOCK if kind == b"blob" else BLOCK
            if total > max_bytes or entries > MAX_ENTRIES or listed > MAX_LISTING or len(rest) > MAX_RECORD:
                raise LimitExceeded("the tree would expand past the limit")
        rc = proc.wait()
    finally:
        timer.cancel()
        proc.kill()
        proc.wait()
        proc.stdout.close()
    if late.is_set():
        raise LimitExceeded("the tree could not be measured in time")
    if rc != 0:
        raise InitError("git ls-tree failed")


class Bounds:
    """The limits of one phase's git steps that write repository content: each runs under the volume watch, and all of
    them share GIT_PHASE_S."""

    def __init__(self, roots, max_bytes):
        self.roots, self.max_bytes = roots, max_bytes
        self.deadline = time.monotonic() + GIT_PHASE_S

    def left(self):
        return max(self.deadline - time.monotonic(), 0)

    def git(self, cwd, *args, ok=(0,)):
        rc, timed_out, over = run_bounded(GIT + list(args), cwd, GIT_ENV, subprocess.DEVNULL, self.left(), sys.stdout,
                                          watch=(self.roots, self.max_bytes))
        used = None if over else volume_usage(self.roots)       # a short step can end between two measurements
        if used is None or used > self.max_bytes:
            raise LimitExceeded(f"git {args[0]} passed the volume limit")
        if timed_out:
            raise InitError(f"git {args[0]} took too long")
        if rc not in ok:
            raise InitError(f"git {args[0]} failed")
        return rc


def _fresh_dir(path):
    if os.path.islink(path) or os.path.isfile(path):
        os.unlink(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)
    os.makedirs(path, mode=0o700)


def read_tar(stream, dest, allowed):
    """Extract exactly the regular files named in `allowed` ({name: max_bytes}) from a tar stream into `dest`.
    Anything else (another name, a link, a device, a path, a file over its limit) is an InitError."""
    _fresh_dir(dest)
    got = set()
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            name = member.name
            if name not in allowed or not member.isfile() or name in got:
                raise InitError("unexpected tar member")
            if member.size > allowed[name]:
                raise InitError("tar member too large")
            src = tar.extractfile(member)
            fd = os.open(os.path.join(dest, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as f:
                shutil.copyfileobj(src, f, 1024 * 1024)
            got.add(name)
    if got != set(allowed):
        raise InitError("tar stream incomplete")
    return {n: os.path.join(dest, n) for n in got}


def _clone(repo, bundle, base, bounds, max_tree_bytes, raw=False):
    """raw: no attribute of the repository changes a file on checkout (RAW_ATTRIBUTES)."""
    os.makedirs(repo)
    git(repo, "init", "-q")
    if raw:
        os.makedirs(os.path.join(repo, ".git", "info"), exist_ok=True)
        with open(os.path.join(repo, ".git", "info", "attributes"), "w") as f:
            f.write(RAW_ATTRIBUTES)
    bounds.git(repo, "fetch", "-q", "--no-tags", bundle, "+refs/*:refs/bundle/*")
    check_tree(repo, base, max_tree_bytes, bounds.left())
    bounds.git(repo, "checkout", "-q", "-b", "work", base)
    if git(repo, "rev-parse", "HEAD") != base:
        raise InitError("base commit not checked out")
    for ref in git(repo, "for-each-ref", "--format=%(refname)", "refs/bundle/").splitlines():
        git(repo, "update-ref", "-d", ref)


def stage(args, stream_in):
    work = args.work
    files = read_tar(stream_in, os.path.join(work, "in"), {"repo.bundle": MAX_BUNDLE, "prompt.txt": MAX_PROMPT})
    repo = os.path.join(work, "repo")
    if os.path.lexists(repo):
        raise InitError("work volume is not empty")
    _clone(repo, files["repo.bundle"], args.base, Bounds([work], args.max_volume_bytes), args.max_tree_bytes)
    git(repo, "config", "user.name", AGENT_NAME)
    git(repo, "config", "user.email", AGENT_EMAIL)
    os.replace(files["prompt.txt"], os.path.join(work, "prompt.txt"))
    os.unlink(files["repo.bundle"])
    emit({"ok": True, "head": args.base})
    return 0


def _jwt_exp(token):
    try:
        payload = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        exp = data.get("exp")
        return exp if isinstance(exp, int) and not isinstance(exp, bool) else None
    except (IndexError, ValueError, TypeError, AttributeError):
        return None


def _write_private(path, data):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    if os.path.lexists(path):
        os.unlink(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)


def token(args):
    login, home = args.login, args.home
    env = {"PATH": PATH, "HOME": os.path.join(login, "home"), "XDG_CONFIG_HOME": os.path.join(login, "config"),
           "AGENT_CLI_CREDENTIAL_STORE": "file", "NO_OPEN_BROWSER": "1", "LANG": "C.UTF-8", "TMPDIR": "/tmp"}
    env.update({k: os.environ[k] for k in PROXY_VARS if k in os.environ})
    os.makedirs(env["HOME"], mode=0o700, exist_ok=True)
    # `status` lets the CLI refresh its session in the login volume. Its output (it names the account) is dropped.
    try:
        subprocess.run([args.agent_bin, "status"], env=env, cwd=env["HOME"], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        emit({"ok": False, "reason": "harness_unavailable"})
        return INIT_ERROR
    path = os.path.join(env["XDG_CONFIG_HOME"], "cursor", "auth.json")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as f:
            record = json.load(f)
        tok = record.get("accessToken") if isinstance(record, dict) else None
    except (OSError, ValueError):
        tok = None
    if (not isinstance(tok, str) or not 16 <= len(tok) <= 16384
            or not all(c.isalnum() or c in "._-" for c in tok)):
        emit({"ok": False, "reason": "harness_auth"})
        return INIT_ERROR
    given = {"accessToken": tok, "refreshToken": tok, "givenTokenDigest": hashlib.sha256(tok.encode()).hexdigest()}
    _write_private(os.path.join(home, ".config", "cursor", "auth.json"), json.dumps(given))
    emit({"ok": True, "exp": _jwt_exp(tok)})
    return 0


def agent(args):
    no_dump()
    work, home = args.work, args.home
    repo = os.path.join(work, "repo")
    if args.http1:
        _write_private(os.path.join(home, ".cursor", "cli-config.json"),
                       json.dumps({"network": {"useHttp1ForAgent": True}}))
    env = {"PATH": PATH, "HOME": home, "XDG_CONFIG_HOME": os.path.join(home, ".config"),
           "AGENT_CLI_CREDENTIAL_STORE": "file", "NO_OPEN_BROWSER": "1", "LANG": "C.UTF-8", "TMPDIR": "/tmp"}
    env.update({k: os.environ[k] for k in PROXY_VARS if k in os.environ})
    argv = [args.agent_bin, "-p", "--output-format", "stream-json", "--force", "--trust", "--sandbox", "disabled",
            "--model", args.model]
    started = time.time()
    with open(os.path.join(work, "prompt.txt"), "rb") as prompt:
        try:
            rc, timed_out, over = run_bounded(argv, repo, env, prompt, args.max_s, sys.stdout,
                                              watch=([work, home], args.max_volume_bytes))
        except OSError:
            emit({"ok": False, "reason": "harness_unavailable"})
            return INIT_ERROR
    if over:        # nothing is committed or bundled from a run stopped at the limit
        emit({"ok": False, "reason": "volume_limit", "exit": rc, "timed_out": timed_out,
              "elapsed_s": round(time.time() - started, 1)})
        return LIMIT_EXCEEDED
    # The repo's config and attributes are the agent's: a clean filter runs its program here, and pack.compression=0
    # writes the bundle uncompressed. So these steps stay under the watch.
    bounds = Bounds([work, home], args.max_volume_bytes)
    bounds.git(repo, "add", "-A")
    leftovers = bounds.git(repo, "diff", "--cached", "--quiet", "--no-ext-diff", "HEAD", ok=(0, 1)) == 1
    if leftovers:
        bounds.git(repo, "commit", "-q", "--no-verify", "-m", LEFTOVER_MESSAGE)
    head = git(repo, "rev-parse", "HEAD")
    out = os.path.join(work, "out")
    _fresh_dir(out)
    bundled = False
    if head != args.base:
        git(repo, "update-ref", "refs/cortados/result", head)
        bounds.git(repo, "bundle", "create", "-q", os.path.join(out, "result.bundle"), "refs/cortados/result",
                   "^" + args.base)
        bundled = True
    emit({"ok": True, "exit": rc, "timed_out": timed_out, "head": head, "bundle": bundled,
          "committed_leftovers": leftovers, "elapsed_s": round(time.time() - started, 1)})
    return 0


def export(args):
    path = os.path.join(args.work, "out", "result.bundle")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return 4
    with os.fdopen(fd, "rb") as f:
        if os.fstat(f.fileno()).st_size > args.max_bytes:     # the volume is read-only here: the size cannot change
            return LIMIT_EXCEEDED
        left = args.max_bytes
        while True:
            chunk = f.read(min(1024 * 1024, left + 1))
            if not chunk:
                break
            left -= len(chunk)
            if left < 0:
                return LIMIT_EXCEEDED
            sys.stdout.buffer.write(chunk)
    sys.stdout.buffer.flush()
    return 0


def gate(args, stream_in):
    no_dump()
    work = args.work
    files = read_tar(stream_in, os.path.join(work, "in"), {"repo.bundle": MAX_BUNDLE, "result.bundle": MAX_BUNDLE})
    repo = os.path.join(work, "repo")
    bounds = Bounds([work], args.max_volume_bytes)
    _clone(repo, files["repo.bundle"], args.base, bounds, args.max_tree_bytes, raw=True)
    bounds.git(repo, "fetch", "-q", "--no-tags", files["result.bundle"], "+refs/*:refs/result/*")
    if git(repo, "rev-parse", "--verify", args.result + "^{commit}") != args.result:
        raise InitError("result commit missing")
    check_tree(repo, args.result, args.max_tree_bytes, bounds.left())       # before any of it is written out
    bounds.git(repo, "checkout", "-q", "--detach", args.result)
    # Extra protection only: the enforcement point is the host's audit_changes, which fails a result touching these.
    for path in args.protected:
        present = subprocess.run(GIT + ["cat-file", "-e", f"{args.base}:{path}"], cwd=repo, env=GIT_ENV,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        if present:
            bounds.git(repo, "checkout", "-q", args.base, "--", path)
    home = os.path.join(work, "home")
    os.makedirs(home, exist_ok=True)
    env = {"PATH": PATH, "HOME": home, "LANG": "C.UTF-8", "TMPDIR": "/tmp"}
    emit({"ok": True, "gate": "running", "head": args.result})
    rc, timed_out, over = run_bounded(["sh", "-c", args.accept], repo, env, subprocess.DEVNULL, args.max_s,
                                      sys.stdout, watch=([work], args.max_volume_bytes))
    if over:
        return LIMIT_EXCEEDED
    if timed_out:
        return GATE_TIMEOUT
    return 0 if rc == 0 else GATE_FAIL


def build_parser():
    ap = argparse.ArgumentParser(prog="native_init")
    sub = ap.add_subparsers(dest="mode", required=True)
    s = sub.add_parser("stage")
    s.add_argument("--work", required=True)
    s.add_argument("--base", required=True)
    s.add_argument("--max-volume-bytes", type=int, required=True)
    s.add_argument("--max-tree-bytes", type=int, required=True)
    t = sub.add_parser("token")
    t.add_argument("--login", required=True)
    t.add_argument("--home", required=True)
    t.add_argument("--agent-bin", required=True)
    a = sub.add_parser("agent")
    a.add_argument("--work", required=True)
    a.add_argument("--home", required=True)
    a.add_argument("--base", required=True)
    a.add_argument("--model", required=True)
    a.add_argument("--max-s", type=float, required=True)
    a.add_argument("--max-volume-bytes", type=int, required=True)
    a.add_argument("--agent-bin", required=True)
    a.add_argument("--http1", action="store_true")
    e = sub.add_parser("export")
    e.add_argument("--work", required=True)
    e.add_argument("--max-bytes", type=int, required=True)
    g = sub.add_parser("gate")
    g.add_argument("--work", required=True)
    g.add_argument("--base", required=True)
    g.add_argument("--result", required=True)
    g.add_argument("--accept", required=True)
    g.add_argument("--max-s", type=float, required=True)
    g.add_argument("--max-volume-bytes", type=int, required=True)
    g.add_argument("--max-tree-bytes", type=int, required=True)
    g.add_argument("--protected", action="append", default=[])
    return ap


def main(argv=None, stdin=None):
    args = build_parser().parse_args(argv)
    stream_in = stdin if stdin is not None else sys.stdin.buffer
    try:
        if args.mode == "stage":
            return stage(args, stream_in)
        if args.mode == "token":
            return token(args)
        if args.mode == "agent":
            return agent(args)
        if args.mode == "export":
            return export(args)
        return gate(args, stream_in)
    except LimitExceeded as exc:
        emit({"ok": False, "reason": "volume_limit", "detail": str(exc)})
        return LIMIT_EXCEEDED
    except (InitError, OSError, tarfile.TarError) as exc:
        emit({"ok": False, "reason": "init_error", "detail": type(exc).__name__ + ": " + str(exc)[:200]})
        return INIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
