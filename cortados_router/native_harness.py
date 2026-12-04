"""Run one whole coding task in a vendor's own agent (slice 1: Cursor's cursor-agent) inside Docker.

docs/HYBRID-HARNESS.md is the spec and the owner's runbook. A standalone command-line launcher: it does not use the task
runner (child_tasks.py, container_runner.py, isolation.py stay unchanged; start_task(harness=...) is slice 2).

    python3 -B -m cortados_router.native_harness check
    python3 -B -m cortados_router.native_harness run --harness cursor --repo R --base SHA --task-file F \
        --owned P [--owned P ...] [--protected P ...] --accept CMD [--max-s S] [--model M] [--http1]
    python3 -B -m cortados_router.native_harness login --harness cursor     (owner, interactive)
    python3 -B -m cortados_router.native_harness image build|record         (owner; build downloads the package)

Off by default: every command but `image` refuses unless ~/.config/cortados/harnesses.json says cursor.pins: true.
The docker binary is CORTADOS_DOCKER_BIN (absolute); while unittest runs only an injected fake is used. Stdlib only.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import io
import json
import os
import re
import secrets
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from cortados_router import paths

REPO_ROOT = Path(__file__).resolve().parents[1]
INIT_PATH = REPO_ROOT / "integrations" / "container" / "native_init.py"
PROXY_PATH = Path(__file__).resolve().with_name("egress_proxy.py")
DOCKERFILE = REPO_ROOT / "integrations" / "container" / "Dockerfile.cursor"
PINS_PATH = REPO_ROOT / "integrations" / "container" / "cursor-pins.json"
HARNESSES_ENV = "CORTADOS_HARNESSES_CONFIG"
HARNESSES_DEFAULT = Path.home() / ".config" / "cortados" / "harnesses.json"
HARNESS_NAMES = ("codex", "cursor", "agy")
SUPPORTED = ("cursor",)                 # slice 1

# ---- fixed reasons ----
HARNESS_DISABLED = "harness_disabled"
HARNESS_CONFIG_INVALID = "harness_config_invalid"
PINS_INVALID = "cursor_pins_invalid"
PINS_PENDING = "cursor_pins_pending"
IMAGE_MISSING = "image_missing"
IMAGE_PINS_MISMATCH = "image_pins_mismatch"
DOCKER_UNAVAILABLE = "docker_unavailable"
NOT_SIGNED_IN = "harness_not_signed_in"
BAD_INPUT = "bad_input"
SCORER_DEGRADED = "scorer_degraded"
OUTWARD = "outward_effect"
BLAST_RADIUS = "blast_radius"
BAND_TOO_HIGH = "band_too_high"
NO_MODEL = "no_model_clears_band"
MODEL_UNAVAILABLE = "model_unavailable"
BUSY = "busy"
TOKEN_LIFETIME = "token_lifetime"
TOKEN_LIFETIME_UNKNOWN = "token_lifetime_unknown"
EGRESS_UNAVAILABLE = "egress_unavailable"
HARNESS_AUTH = "harness_auth"
HARNESS_ERROR = "harness_error"
DELIVERY_FAILED = "delivery_failed"
GATE_ERROR = "gate_error"
SETUP_FAILED = "setup_failed"
PASS = "PASS"
VOLUME_LIMIT = "FAIL:volume_limit"
RESULT_TOO_LARGE = "FAIL:result_too_large"

EXIT_PASS, EXIT_FAIL, EXIT_REFUSED, EXIT_ERROR = 0, 1, 2, 3

# ---- container layout and limits (each with its reason) ----
AGENT_BIN = "/usr/local/bin/cursor-agent"      # the Dockerfile links the package's entry point here
WORK, HOME, LOGIN = "/work", "/home/agent", "/login"   # created in the image, owned by uid 1000 (volumes copy it)
LOGIN_VOLUME = "cortados-cursor-login"
RUN_LABEL = "cortados.native-run"
HARNESS_LABEL = "cortados.harness"
LOGIN_LABEL = "cortados.harness-login"
PINS_LABEL = "cortados.cursor-pins"
BASE_PINS_LABEL = "cortados.base-pins"
PROXY_ALIAS = "egress"
PROXY_PORT = 3128
PROXY_URL = f"http://{PROXY_ALIAS}:{PROXY_PORT}"
PROXY_ENV = {k: PROXY_URL for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy",
                                     "GLOBAL_AGENT_HTTPS_PROXY", "GLOBAL_AGENT_HTTP_PROXY")}
TASK_MEMORY_MIB = 1024      # PRD §4.1's cursor request (unmeasured; the pilot refits it)
TASK_CPUS = "1"
PIDS = "512"                # PRD §4.5: a fork bomb stops here; node + git + a test run use far fewer
PROXY_MEMORY_MIB = 128      # PRD §4.1's egress reservation
PROXY_CPUS = "0.25"
PROXY_PIDS = "64"
STEP_MEMORY_MIB = 1024      # stage / export / gate: git and the acceptance command
TMPFS = "/tmp:rw,size=1g"   # as isolation.TMP_TMPFS; Docker's tmpfs default keeps noexec,nosuid,nodev
HARDEN = ["--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only", "--tmpfs", TMPFS,
          "--user", "1000:1000"]
MAX_TASK_BYTES = 200_000    # the init's prompt limit
# Size limits (docs/HYBRID-HARNESS.md §4). Docker Desktop's named volumes have no quota: the init watches them.
VOLUME_MAX_BYTES = 8 * 1024 ** 3     # agent step: work + home volumes together; gate step: the gate volume
RESULT_MAX_BYTES = 512 * 1024 ** 2   # the exported result bundle (base..result only)
TREE_MAX_BYTES = 4 * 1024 ** 3       # a commit's files when checked out: half the volume limit, history needs the rest
BUNDLE_HEADER_MAX = 64 * 1024        # the result bundle's text header: one ref and its prerequisites
LIMIT_EXCEEDED = 5                   # the init's exit code for a size limit
# What the host keeps of a container's output (§4 "Output limits"). Past a cap the call is stopped, never drained on.
LOG_MAX_BYTES = 64 * 1024 ** 2       # each log file on the host: stream.log, gate.log, proxy.log
CAPTURE_MAX_BYTES = 1024 ** 2        # stdout of any other docker call, kept in memory (status lines, names)
STDERR_MAX_BYTES = 1024 ** 2         # stderr of every docker call, kept in memory
LINE_MAX_BYTES = 4 * 1024 ** 2       # one log line read back for parsing; a longer one is skipped, never held whole
OUTPUT_CHUNK = 65536
OUTPUT_LIMIT = "output_limit"        # DockerCLI.call's rc when a stream passed its cap (None: timed out)
LOG_LIMIT = "FAIL:log_limit"
ZERO_SHA = "0" * 40
# Every git call that reads the agent's bundle into the clone: no hooks, no submodules, no tags, no FETCH_HEAD, no
# auto maintenance, objects checked (fetch does not check a bundle's objects itself: _check_pack does).
SAFE_FETCH_CONFIG = ["-c", "core.hooksPath=/dev/null", "-c", "submodule.recurse=false",
                     "-c", "fetch.recurseSubmodules=false", "-c", "fetch.fsckObjects=true",
                     "-c", "transfer.fsckObjects=true", "-c", "fetch.writeCommitGraph=false",
                     "-c", "pack.threads=1"]
# One allocation of such a call: a few bytes of delta can name an object of any size, which git builds in memory. Above
# core.bigFileThreshold (512 MiB) git never writes deltas itself and streams whole blobs.
GIT_ALLOC_LIMIT = "640m"
DELIVERY_GIT_S = 300        # each host-side step that reads the agent's objects: object check, tree check, fetch
GIT_STOP_S = 5              # after SIGTERM, for git to remove its lock files
DEFAULT_MAX_S = 3600
MAX_MAX_S = 3 * 3600        # a plain child's cap (AGENTS.md)
TOKEN_MARGIN_S = 300        # the token must outlive the run by 5 minutes
STEP_TIMEOUT_S = 600        # stage, token, export
GATE_MAX_S = 1200           # PRD §5.5 acceptance_max_s
AGENT_GRACE_S = 420         # the init's own timeouts fire first (its git steps may take GIT_PHASE_S, 300 s, on top of
                            # max_s); the host kills the container after this margin
PROXY_READY_S = 30
DOCKER_CALL_S = 60
BANDS_ALLOWED = ("R0", "R1", "R2")
OWN_POOL = "cursor-models"
AUTH_PATTERNS = re.compile(r"login keychain is locked|\bnot logged in\b|Please log in|Authentication required|"
                           r"run [`'\" ]*(?:cursor-)?agent login", re.I)
RUN_ID_RE = re.compile(r"\d{14}-[0-9a-f]{8}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
PENDING = "pending-first-build"
ARCHES = {"arm64": "arm64", "aarch64": "arm64", "amd64": "x64", "x86_64": "x64"}

HARNESS_DIRECTIVE = """You are working inside an isolated container, in a git clone of a repository (the current
directory). Do the task below, then commit your work on the current branch with git.
Rules for this run:
- Change only these paths: {owned}
- Never change these paths (they are the verifier's): {protected}
- When you end, this acceptance command is run on your last commit, in a fresh container without network: {accept}
- There is no network except your own model service. GitHub and package registries are unreachable; do not try to
  push, fetch or install anything.

Task:
"""


class Refusal(Exception):
    """A fixed `reason` and a `detail` safe to print (names and paths, never secrets or file contents)."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


# ---------------------------------------------------------------- the switch

def harnesses_path() -> Path:
    return Path(os.environ.get(HARNESSES_ENV) or HARNESSES_DEFAULT)


def _no_dupes(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate key")
        out[k] = v
    return out


def harness_enabled(name: str, path: Path | None = None) -> None:
    """None when `name` may be run by pin; Refusal otherwise. Fail closed: a missing or unreadable file, invalid JSON,
    unknown keys or wrong types all refuse, and the reason never quotes the file."""
    p = path or harnesses_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"), object_pairs_hook=_no_dupes)
    except FileNotFoundError:
        raise Refusal(HARNESS_DISABLED, f"{p} is missing; the {name} harness is off") from None
    except (OSError, ValueError, UnicodeError):
        raise Refusal(HARNESS_CONFIG_INVALID, f"{p} is unreadable or not JSON") from None
    if not isinstance(data, dict) or not set(data) <= set(HARNESS_NAMES):
        raise Refusal(HARNESS_CONFIG_INVALID, f"{p}: top level must be an object with keys {HARNESS_NAMES}")
    for key, entry in data.items():
        allowed = {"pins": bool, "auto": bool} if key == "cursor" else {"pins": bool, "auto": bool, "cred_dir": str}
        if (not isinstance(entry, dict) or not set(entry) <= set(allowed)
                or any(type(entry[k]) is not allowed[k] for k in entry)):
            raise Refusal(HARNESS_CONFIG_INVALID, f"{p}: entry {key!r} has unknown keys or wrong types")
    if (data.get(name) or {}).get("pins") is not True:
        raise Refusal(HARNESS_DISABLED, f"{p} does not set {name}.pins: true")


# ---------------------------------------------------------------- pins

def load_pins(path: Path | None = None) -> dict:
    p = path or PINS_PATH
    try:
        pins = json.loads(p.read_text(encoding="utf-8"), object_pairs_hook=_no_dupes)
    except (OSError, ValueError, UnicodeError):
        raise Refusal(PINS_INVALID, f"{p} is unreadable") from None
    ok = (isinstance(pins, dict) and set(pins) == {"version", "cursor-agent", "image", "base_image", "egress"}
          and pins["version"] == 1)
    ca = pins.get("cursor-agent") if ok else None
    ok = ok and isinstance(ca, dict) and set(ca) == {"version", "url", "sha256"}
    ok = ok and isinstance(ca["version"], str) and re.fullmatch(r"\d{4}\.\d{2}\.\d{2}-[0-9a-f]{7}", ca["version"])
    ok = ok and ca["url"] == "https://downloads.cursor.com/lab/{version}/linux/{arch}/agent-cli-package.tar.gz"
    ok = ok and isinstance(ca["sha256"], dict) and set(ca["sha256"]) == {"arm64", "x64"} and all(
        isinstance(v, str) and (v == PENDING or re.fullmatch(r"[0-9a-f]{64}", v)) for v in ca["sha256"].values())
    ok = ok and pins["image"] == "cortados-harness-cursor:latest" and pins["base_image"] == "cortados-task:latest"
    if ok:
        from cortados_router import egress_proxy
        try:
            ok = isinstance(pins["egress"], list) and bool(egress_proxy.parse_allow(pins["egress"]))
        except ValueError:
            ok = False
    if not ok:
        raise Refusal(PINS_INVALID, f"{p} does not match the pin schema")
    return pins


def pins_hash(pins: dict) -> str:
    return hashlib.sha256(json.dumps(pins, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
                          .encode("utf-8")).hexdigest()


def package_url(pins: dict, arch: str) -> str:
    ca = pins["cursor-agent"]
    return ca["url"].format(version=ca["version"], arch=arch)


# ---------------------------------------------------------------- docker seam

class DockerCLI:
    """Every docker call of this module. `call` returns (rc, stdout bytes, stderr bytes); rc None = timed out."""

    def __init__(self, binary: str | None = None):
        self._binary = binary

    @property
    def binary(self) -> str:
        if self._binary is None:
            from cortados_router import isolation
            try:
                self._binary = isolation.docker_bin(None)
            except isolation.IsolationError as exc:
                raise Refusal(DOCKER_UNAVAILABLE, "set CORTADOS_DOCKER_BIN to the docker binary (absolute path)"
                              if exc.reason == isolation.CONTAINER_DISABLED else exc.detail) from None
        return self._binary

    def call(self, args: list, *, stdin_path: str | None = None, stdout_path: str | None = None,
             timeout: float = DOCKER_CALL_S, interactive: bool = False, max_out: int | None = None,
             merge_stderr: bool = False):
        from cortados_router import isolation
        argv = [self.binary] + [str(a) for a in args]
        env = isolation._cli_env()
        if interactive:
            try:
                return subprocess.run(argv, env=env, timeout=timeout).returncode, b"", b""
            except subprocess.TimeoutExpired:
                return None, b"", b""
        try:
            return run_capped(argv, env, stdin_path=stdin_path, stdout_path=stdout_path, timeout=timeout,
                              max_out=max_out, merge_stderr=merge_stderr)
        except OSError as exc:
            raise Refusal(DOCKER_UNAVAILABLE, f"cannot run docker: {type(exc).__name__}") from None


def run_capped(argv, env, *, stdin_path: str | None = None, stdout_path: str | None = None,
               timeout: float = DOCKER_CALL_S, max_out: int | None = None, merge_stderr: bool = False):
    """(rc, stdout bytes, stderr bytes) of one process whose output the host keeps, with every stream bounded while it
    is read: stdout goes to `stdout_path` (at most `max_out`, default LOG_MAX_BYTES) or into memory (default
    CAPTURE_MAX_BYTES), stderr into memory (STDERR_MAX_BYTES) or, with `merge_stderr`, into stdout. Both pipes are
    drained together, so neither can fill and block the process. A stream past its cap stops the process at once
    (its whole session, SIGKILL) and rc is OUTPUT_LIMIT, with what was kept up to the cap; rc None = timed out.
    Bytes are counted, not lines: one endless line without a newline stops at the same cap."""
    if max_out is None:
        max_out = LOG_MAX_BYTES if stdout_path else CAPTURE_MAX_BYTES
    stdin = open(stdin_path, "rb") if stdin_path else subprocess.DEVNULL
    sink = None
    try:
        sink = open(stdout_path, "wb") if stdout_path else None
        proc = subprocess.Popen(argv, env=env, stdin=stdin, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE, start_new_session=True)
    except BaseException:
        for f in (stdin, sink):
            if hasattr(f, "close"):
                f.close()
        raise
    kept = {"out": bytearray(), "err": bytearray()}
    sizes = {"out": 0, "err": 0}
    caps = {"out": max_out, "err": STDERR_MAX_BYTES}
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, "out")
    if not merge_stderr:
        sel.register(proc.stderr, selectors.EVENT_READ, "err")
    deadline = time.monotonic() + timeout
    status = 0
    try:
        while sel.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                status = None
                break
            for key, _ev in sel.select(min(left, 1.0)):
                chunk = os.read(key.fd, OUTPUT_CHUNK)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                which = key.data
                room = caps[which] - sizes[which]
                take = chunk[:max(room, 0)]
                sizes[which] += len(chunk)
                if which == "out" and sink is not None:
                    sink.write(take)
                else:
                    kept[which] += take
                if sizes[which] > caps[which]:
                    status = OUTPUT_LIMIT
                    break
            if status == OUTPUT_LIMIT:
                break
        if status == 0:
            try:
                status = proc.wait(timeout=max(deadline - time.monotonic(), 0.01))
            except subprocess.TimeoutExpired:
                status = None
    finally:
        if status in (None, OUTPUT_LIMIT) or proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()
        sel.close()
        for f in (proc.stdout, proc.stderr, stdin, sink):
            if hasattr(f, "close"):
                f.close()
    if status is None:
        return None, b"", b""
    return status, bytes(kept["out"]), bytes(kept["err"])


def _text(b) -> str:
    return (b or b"").decode("utf-8", "replace")


def docker_info(docker) -> tuple[str, str]:
    """(server version, pin arch: arm64 | x64)."""
    rc, out, err = docker.call(["version", "--format", "{{.Server.Version}} {{.Server.Arch}}"], timeout=15)
    parts = _text(out).split()
    if rc != 0 or len(parts) != 2 or parts[1] not in ARCHES:
        raise Refusal(DOCKER_UNAVAILABLE, (_text(err).strip() or "docker version failed")[-200:])
    return parts[0], ARCHES[parts[1]]


def image_labels(docker, image: str) -> dict:
    rc, out, err = docker.call(["image", "inspect", "--format", "{{json .Config.Labels}}", image])
    if rc != 0:
        if "No such image" in _text(err) or "No such object" in _text(err):
            raise Refusal(IMAGE_MISSING, f"{image}: build it (docs/HYBRID-HARNESS.md §6)")
        raise Refusal(DOCKER_UNAVAILABLE, _text(err).strip()[-200:])
    try:
        labels = json.loads(_text(out).strip() or "null")
    except ValueError:
        labels = None
    return labels if isinstance(labels, dict) else {}


def base_label() -> str:
    from cortados_router import container_images
    return container_images.expected_label("cortados-task")


def check_images(docker, pins: dict) -> None:
    """The cursor image carries this repo's cursor pin hash and the cortados-task pin hash it was built on, and the
    base image itself still matches its pins."""
    expected_base = base_label()
    base = image_labels(docker, pins["base_image"])
    if base.get("cortados.pins") != expected_base:
        raise Refusal(IMAGE_PINS_MISMATCH, f"{pins['base_image']}: rebuild with scripts/container_image.sh build")
    labels = image_labels(docker, pins["image"])
    if labels.get(PINS_LABEL) != pins_hash(pins) or labels.get(BASE_PINS_LABEL) != expected_base:
        raise Refusal(IMAGE_PINS_MISMATCH, f"{pins['image']}: its labels do not match cursor-pins.json; rebuild it")


def preflight(docker, name: str = "cursor", pins_path: Path | None = None, need_login: bool = True) -> dict:
    harness_enabled(name)
    pins = load_pins(pins_path)
    _version, arch = docker_info(docker)
    if pins["cursor-agent"]["sha256"][arch] == PENDING:
        raise Refusal(PINS_PENDING, f"no SHA-256 pinned for {arch}: run `image build` then `image record` "
                                    "(docs/HYBRID-HARNESS.md §6)")
    check_images(docker, pins)
    if need_login:
        rc, _o, _e = docker.call(["volume", "inspect", "--format", "{{.Name}}", LOGIN_VOLUME])
        if rc != 0:
            raise Refusal(NOT_SIGNED_IN, f"no login volume {LOGIN_VOLUME}: run `login --harness cursor`")
    return pins


# ---------------------------------------------------------------- inputs

def clean_relpath(p: str, what: str) -> str:
    if (not isinstance(p, str) or not p or p.startswith("/") or "\\" in p or "\x00" in p or "\n" in p
            or os.path.normpath(p) != p or p in (".", "..") or p.startswith("../")
            or any(part in ("..", ".git") for part in p.split("/"))):
        raise Refusal(BAD_INPUT, f"{what} must be a normalised repo-relative path: {p!r}")
    return p


def _covers(prefix: str, path: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _git_env() -> dict:
    return {**{k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR")},
            "GIT_TERMINAL_PROMPT": "0"}


def host_git(repo: str, *args, check: bool = True, input_bytes: bytes | None = None) -> str:
    p = subprocess.run(["git", "-C", repo] + list(args), input=input_bytes, capture_output=True, env=_git_env())
    if check and p.returncode != 0:
        raise Refusal(BAD_INPUT, f"git {args[0]} failed in {repo}")
    return p.stdout.decode("utf-8", "replace").strip() if p.returncode == 0 else ""


def _kill_group(proc) -> None:
    """End a process started in its own session, and its children."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            pass
        try:
            proc.wait(timeout=GIT_STOP_S)
        except subprocess.TimeoutExpired:
            pass


def untrusted_git(repo, *args, what: str, stdin=subprocess.DEVNULL) -> tuple[int, str]:
    """(exit code, stderr) of a git call that reads the agent's objects, bounded in time and memory. A timeout is a
    delivery failure; git and the processes it started are gone when it is raised."""
    proc = subprocess.Popen(["git", "-C", str(repo)] + SAFE_FETCH_CONFIG + list(args), stdin=stdin,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True,
                            env={**_git_env(), "GIT_ALLOC_LIMIT": GIT_ALLOC_LIMIT})
    try:
        _out, err = proc.communicate(timeout=DELIVERY_GIT_S)
    except BaseException as exc:
        _kill_group(proc)
        if isinstance(exc, subprocess.TimeoutExpired):
            raise Refusal(DELIVERY_FAILED, f"{what} took over {DELIVERY_GIT_S} s") from None
        raise
    finally:
        proc.stderr.close()
    return proc.returncode, _text(err).strip()[-200:]


def container_init():
    """integrations/container/native_init.py as a module: the host runs the same tree check as the gate."""
    spec = importlib.util.spec_from_file_location("cortados_native_init", str(INIT_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def validate_inputs(a) -> dict:
    repo = os.path.realpath(a.repo)
    if not os.path.isdir(repo) or host_git(repo, "rev-parse", "--git-dir", check=False) == "":
        raise Refusal(BAD_INPUT, f"{a.repo} is not a git repository")
    base = host_git(repo, "rev-parse", "--verify", "--quiet", f"{a.base}^{{commit}}", check=False)
    if not SHA_RE.fullmatch(base):
        raise Refusal(BAD_INPUT, f"{a.base!r} is not a commit in {repo}")
    owned = [clean_relpath(p, "--owned") for p in (a.owned or [])]
    protected = [clean_relpath(p, "--protected") for p in (a.protected or [])]
    if not owned:
        raise Refusal(BAD_INPUT, "at least one --owned path is required")
    for o in owned:
        for q in protected:
            if _covers(o, q) or _covers(q, o):
                raise Refusal(BAD_INPUT, f"owned {o} and protected {q} overlap")
    accept = a.accept if isinstance(a.accept, str) else ""
    if not accept.strip() or "\x00" in accept or len(accept) > 4000:
        raise Refusal(BAD_INPUT, "--accept is required (one command, at most 4000 characters)")
    try:
        raw = Path(a.task_file).read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeError):
        raise Refusal(BAD_INPUT, f"{a.task_file} is not a readable UTF-8 file") from None
    if not text.strip():
        raise Refusal(BAD_INPUT, "the task file is empty")
    max_s = float(a.max_s)
    if not 60 <= max_s <= MAX_MAX_S:
        raise Refusal(BAD_INPUT, f"--max-s must be within 60..{MAX_MAX_S}")
    prompt = HARNESS_DIRECTIVE.format(owned=", ".join(owned), protected=", ".join(protected) or "(none)",
                                      accept=accept) + text
    if len(prompt.encode("utf-8")) > MAX_TASK_BYTES:
        raise Refusal(BAD_INPUT, f"the task is over {MAX_TASK_BYTES} bytes")
    return {"repo": repo, "base": base, "owned": owned, "protected": protected, "accept": accept, "text": text,
            "prompt": prompt, "max_s": max_s, "model": a.model, "http1": bool(a.http1)}


# ---------------------------------------------------------------- scoring and model choice

def s1_score(text: str) -> dict:
    """S1 once, then the band and required index exactly as routing computes them (core.decide + core.resolve)."""
    from cortados_router import core
    d = core.decide(text)
    if d.get("degraded") or not isinstance(d.get("answers"), dict):
        return {"degraded": True}
    r = core.resolve(d)
    ans = d["answers"]
    return {"degraded": False, "band": r.get("band"), "required_index": r.get("required_index"),
            "outward": ans.get("outward"), "blast_radius": ans.get("blast_radius"), "work_kind": ans.get("work_kind")}


def check_decision(dec: dict) -> None:
    if not isinstance(dec, dict) or dec.get("degraded") is not False:
        raise Refusal(SCORER_DEGRADED, "S1 is degraded: no native-harness run without a score")
    if dec.get("outward") is not False:
        raise Refusal(OUTWARD, "S1 says the task has an outward effect")
    br = dec.get("blast_radius")
    if type(br) is not int or br > 1:
        raise Refusal(BLAST_RADIUS, f"blast radius {br!r} is above 1")
    if dec.get("band") not in BANDS_ALLOWED:
        raise Refusal(BAND_TOO_HIGH, f"band {dec.get('band')!r}: native harnesses take R0-R2 only")


def own_pool_candidates(dec: dict, scores: dict, inventory) -> list:
    """[(index, model)] of Cursor's own pool that clear the required index, best first."""
    use_cases = scores.get("use_cases") or {}
    uc = dec.get("work_kind") if dec.get("work_kind") in use_cases else "general"
    need = dec.get("required_index") or 0.0
    out = {}
    for m in scores.get("models") or []:
        idx = (m.get("index") or {}).get(uc, (m.get("index") or {}).get("general"))
        if not isinstance(idx, (int, float)) or idx < need:
            continue
        for r in m.get("reach") or []:
            if r.get("lane") == "cursor" and r.get("pool") == OWN_POOL and r.get("model") in inventory:
                out[r["model"]] = max(idx, out.get(r["model"], -1))
    return sorted(((i, mdl) for mdl, i in out.items()), key=lambda t: (-t[0], t[1]))


def select_model(dec: dict, scores: dict, inventory, pin: str | None = None) -> tuple[str, float]:
    cands = own_pool_candidates(dec, scores, inventory)
    if pin:
        for idx, mdl in cands:
            if mdl == pin:
                return mdl, idx
        raise Refusal(MODEL_UNAVAILABLE, f"{pin} is not a Cursor own-pool model clearing {dec.get('band')}")
    if not cands:
        raise Refusal(NO_MODEL, f"no Cursor own-pool model clears {dec.get('band')} "
                                f"(index {dec.get('required_index')})")
    return cands[0][1], cands[0][0]


def production_scores():
    from cortados_router import core
    return core.model_scores() or {}, core._cursor_inventory()


# ---------------------------------------------------------------- the stream

def parse_stream(lines) -> dict:
    """cursor-agent stream-json, as the init passed it on (`A ` lines) plus the init's own `I ` lines."""
    out = {"init": None, "result": None, "usage": None, "session_id": None, "tool_calls": 0, "auth_refused": False,
           "model": None, "events": 0}
    for raw in lines:
        if raw.startswith("I "):
            try:
                obj = json.loads(raw[2:])
            except ValueError:
                continue
            if isinstance(obj, dict):
                out["init"] = obj
            continue
        if not raw.startswith("A "):
            continue
        line = raw[2:]
        try:
            ev = json.loads(line)
        except ValueError:
            if AUTH_PATTERNS.search(line):       # only from non-JSON output, never from the model's own text
                out["auth_refused"] = True
            continue
        if not isinstance(ev, dict):
            continue
        out["events"] += 1
        kind = ev.get("type")
        if kind == "system" and isinstance(ev.get("model"), str):
            out["model"] = ev["model"]
        elif kind == "tool_call" and ev.get("subtype") == "started":
            out["tool_calls"] += 1
        elif kind == "result":
            out["result"] = {"is_error": ev.get("is_error") is not False, "subtype": ev.get("subtype")}
            sid = ev.get("session_id")
            out["session_id"] = sid if isinstance(sid, str) else None
            usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
            norm = {}
            for src, dst in (("inputTokens", "input_tokens"), ("outputTokens", "output_tokens"),
                             ("cacheReadTokens", "cache_read_tokens"), ("cacheWriteTokens", "cache_write_tokens")):
                v = usage.get(src)
                if type(v) is int and v >= 0:
                    norm[dst] = v
            out["usage"] = norm or None
    return out


def log_lines(path, skipped: list | None = None):
    """The lines of a host-side log, read in bounded memory: a line longer than LINE_MAX_BYTES is skipped in chunks
    (counted in `skipped[0]` when given), never held whole. A missing file has no lines."""
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        return
    with f:
        while True:
            line = f.readline(LINE_MAX_BYTES + 1)
            if not line:
                return
            if len(line) > LINE_MAX_BYTES and not line.endswith(b"\n"):
                while line and not line.endswith(b"\n"):
                    line = f.readline(OUTPUT_CHUNK)
                if skipped is not None:
                    skipped[0] += 1
                continue
            yield line.rstrip(b"\r\n").decode("utf-8", "replace")


def init_line(text: str) -> dict | None:
    found = None
    for raw in text.splitlines():
        if raw.startswith("I "):
            try:
                obj = json.loads(raw[2:])
            except ValueError:
                continue
            if isinstance(obj, dict):
                found = obj
    return found


# ---------------------------------------------------------------- host-side audit

def audit_changes(repo: str, base: str, result: str, owned, protected) -> tuple[str | None, list]:
    """(failure reason or None, changed paths) from git data only."""
    if subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", base, result],
                      capture_output=True).returncode != 0:
        return "FAIL:not_descendant", []
    p = subprocess.run(["git", "-C", repo, "diff", "--raw", "-z", "--no-renames", "--no-ext-diff", base, result],
                       capture_output=True)
    if p.returncode != 0:
        return "FAIL:audit_error", []
    fields = p.stdout.split(b"\x00")
    changed, special = [], []
    i = 0
    while i + 1 < len(fields):
        meta = fields[i].decode("ascii", "replace")
        path = fields[i + 1].decode("utf-8", "surrogateescape")
        i += 2
        if not meta.startswith(":"):
            return "FAIL:audit_error", []
        old_mode, new_mode = meta[1:].split(" ")[:2]
        changed.append(path)
        if {old_mode, new_mode} & {"120000", "160000"}:
            special.append(path)
    if any(_covers(q, c) for c in changed for q in protected):
        return "FAIL:protected_paths", changed
    if any(not any(_covers(o, c) for o in owned) for c in changed):
        return "FAIL:owned_paths", changed
    if special:
        return "FAIL:special_file", changed
    return None, changed


# ---------------------------------------------------------------- the run

def new_run_id() -> str:
    return time.strftime("%Y%m%d%H%M%S", time.gmtime()) + "-" + secrets.token_hex(4)


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _tar(path: str, members: dict) -> None:
    """members: {name: host file path or bytes}."""
    with tarfile.open(path, "w") as tar:
        for name, src in members.items():
            if isinstance(src, bytes):
                info = tarfile.TarInfo(name)
                info.size = len(src)
                info.mode = 0o600
                tar.addfile(info, io.BytesIO(src))
            else:
                info = tar.gettarinfo(src, arcname=name)
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mode = 0o600
                with open(src, "rb") as f:
                    tar.addfile(info, f)


class Run:
    """One native-harness run. `docker` is the seam (DockerCLI or a test fake); `scorer(text) -> decision` and
    `scores() -> (model scores, cursor inventory)` are seams for S1 and the generated tables."""

    def __init__(self, inputs: dict, pins: dict, docker, *, scorer: Callable = s1_score,
                 scores: Callable = production_scores, now: Callable = time.time, run_id: str | None = None,
                 state: Path | None = None):
        self.i = inputs
        self.pins = pins
        self.docker = docker
        self.scorer = scorer
        self.scores = scores
        self.now = now
        self.id = run_id or new_run_id()
        self.state = state or (paths.state_dir() / "native-harness")
        self.dir = self.state / "runs" / self.id
        self.image = pins["image"]
        self.created = {"containers": [], "networks": [], "volumes": []}
        self.kept_volume = None
        self.summary: dict[str, Any] = {"run": self.id, "harness": "cursor", "verdict": None, "base": inputs["base"],
                                        "branch": None, "commit": None, "model": None}
        self.base_ref = f"refs/cortados-native/{self.id}/base"
        # The result waits here, outside refs/heads and refs/tags, until the audit and the gate pass.
        self.quarantine_ref = f"refs/cortados-native/{self.id}/result"
        self.keep_bundle = False

    # names
    def n(self, part: str) -> str:
        return f"cortados-nh-{self.id}-{part}"

    def labels(self) -> list:
        return ["--label", f"{RUN_LABEL}={self.id}", "--label", f"{HARNESS_LABEL}=cursor"]

    def d(self, args, **kw):
        return self.docker.call(args, **kw)

    def _create(self, kind: str, args: list, name: str) -> None:
        rc, _o, err = self.d(args)
        if rc != 0:
            raise Refusal(SETUP_FAILED, f"docker {args[0]} {args[1] if len(args) > 1 else ''} {name}: "
                                        + _text(err).strip()[-200:])
        self.created[kind].append(name)

    # ---- steps
    def score(self) -> None:
        dec = self.scorer(self.i["text"])
        check_decision(dec)
        scores, inventory = self.scores()
        model, idx = select_model(dec, scores, inventory, self.i.get("model"))
        self.summary.update({"model": model, "model_index": idx, "band": dec["band"],
                             "required_index": dec.get("required_index")})

    def setup(self) -> None:
        self._create("networks", ["network", "create", "--internal"] + self.labels() + [self.n("int")], self.n("int"))
        self._create("networks", ["network", "create"] + self.labels() + [self.n("ext")], self.n("ext"))
        for v in ("work", "home", "gate"):
            self._create("volumes", ["volume", "create"] + self.labels() + [self.n(v)], self.n(v))

    def start_proxy(self) -> None:
        name = self.n("proxy")
        args = (["run", "-d", "--name", name] + self.labels() + ["--network", self.n("ext")] + HARDEN
                + ["--memory", f"{PROXY_MEMORY_MIB}m", "--memory-swap", f"{PROXY_MEMORY_MIB}m", "--cpus", PROXY_CPUS,
                   "--pids-limit", PROXY_PIDS, self.image, "python3", "-I", "-c", _source(PROXY_PATH),
                   "--listen", f"0.0.0.0:{PROXY_PORT}"])
        for entry in self.pins["egress"]:
            args += ["--allow", entry]
        self.created["containers"].append(name)     # before the call: a failed start can leave a created container
        rc, _o, err = self.d(args)
        if rc != 0:
            raise Refusal(EGRESS_UNAVAILABLE, _text(err).strip()[-200:])
        rc, _o, err = self.d(["network", "connect", "--alias", PROXY_ALIAS, self.n("int"), name])
        if rc != 0:
            raise Refusal(EGRESS_UNAVAILABLE, _text(err).strip()[-200:])
        deadline = self.now() + PROXY_READY_S
        while True:
            rc, out, err = self.d(["logs", name])
            if rc == 0 and "egress-proxy ready" in _text(out):
                return
            if self.now() > deadline:
                raise Refusal(EGRESS_UNAVAILABLE, "the proxy did not report ready")
            time.sleep(0.5)

    def _step(self, part: str, network: str, mounts: list, cmd: list, *, image: str | None = None,
              env: dict | None = None, stdin_path: str | None = None, stdout_path: str | None = None,
              timeout: float = STEP_TIMEOUT_S, memory: int = STEP_MEMORY_MIB, cpus: str = TASK_CPUS,
              workdir: str | None = None, max_out: int | None = None):
        name = self.n(part)
        args = ["run", "--rm", "--name", name] + self.labels() + ["--network", network] + HARDEN + [
            "--memory", f"{memory}m", "--memory-swap", f"{memory}m", "--cpus", cpus, "--pids-limit", PIDS]
        if stdin_path:
            args.append("-i")
        for vol, target, mode in mounts:
            args += ["-v", f"{vol}:{target}" + (":ro" if mode == "ro" else "")]
        for k in sorted(env or {}):
            args += ["-e", f"{k}={env[k]}"]
        if workdir:
            args += ["--workdir", workdir]
        args += [image or self.image] + cmd
        self.created["containers"].append(name)
        rc, out, err = self.d(args, stdin_path=stdin_path, stdout_path=stdout_path, timeout=timeout, max_out=max_out)
        if rc is None or rc == OUTPUT_LIMIT:   # the CLI was stopped: the container may still run
            self.d(["kill", name])
        if rc == OUTPUT_LIMIT:
            self.summary.setdefault("truncated_outputs", []).append(
                os.path.basename(stdout_path) if stdout_path else f"{part} output")
        return rc, out, err

    def init_cmd(self, *args) -> list:
        return ["python3", "-I", "-c", _source(INIT_PATH)] + list(args)

    def stage(self) -> None:
        bundle = str(self.dir / "repo.bundle")
        host_git(self.i["repo"], "update-ref", self.base_ref, self.i["base"])
        try:
            host_git(self.i["repo"], "bundle", "create", "-q", bundle, self.base_ref)
        finally:
            host_git(self.i["repo"], "update-ref", "-d", self.base_ref, check=False)
        tar = str(self.dir / "stage.tar")
        _tar(tar, {"repo.bundle": bundle, "prompt.txt": self.i["prompt"].encode("utf-8")})
        rc, out, _err = self._step("stage", "none", [(self.n("work"), WORK, "rw")],
                                   self.init_cmd("stage", "--work", WORK, "--base", self.i["base"],
                                                 "--max-volume-bytes", str(VOLUME_MAX_BYTES),
                                                 "--max-tree-bytes", str(TREE_MAX_BYTES)),
                                   stdin_path=tar)
        os.unlink(tar)
        if rc == LIMIT_EXCEEDED:
            raise Refusal(SETUP_FAILED, "the base commit is over the size limits (docs/HYBRID-HARNESS.md §4)")
        line = init_line(_text(out))
        if rc != 0 or not line or line.get("ok") is not True:
            raise Refusal(SETUP_FAILED, "staging the repository failed")

    def token(self) -> None:
        rc, out, _err = self._step("token", self.n("int"),
                                   [(LOGIN_VOLUME, LOGIN, "rw"), (self.n("home"), HOME, "rw")],
                                   self.init_cmd("token", "--login", LOGIN, "--home", HOME, "--agent-bin", AGENT_BIN),
                                   env=PROXY_ENV)
        line = init_line(_text(out)) or {}
        if rc != 0 or line.get("ok") is not True:
            raise Refusal(HARNESS_AUTH if line.get("reason") == HARNESS_AUTH else HARNESS_ERROR,
                          "the Cursor login could not give a token; re-run `login --harness cursor`")
        exp = line.get("exp")
        self.summary["token_exp"] = exp
        if type(exp) is not int:
            raise Refusal(TOKEN_LIFETIME_UNKNOWN, "the access token carries no readable expiry")
        if exp < self.now() + self.i["max_s"] + TOKEN_MARGIN_S:
            raise Refusal(TOKEN_LIFETIME, f"the access token expires in {int(exp - self.now())} s, "
                                          f"before the run's {int(self.i['max_s'])} s")

    def agent(self) -> dict:
        log = str(self.dir / "stream.log")
        cmd = self.init_cmd("agent", "--work", WORK, "--home", HOME, "--base", self.i["base"],
                            "--model", self.summary["model"], "--max-s", str(int(self.i["max_s"])),
                            "--max-volume-bytes", str(VOLUME_MAX_BYTES), "--agent-bin", AGENT_BIN) + (["--http1"] if self.i["http1"] else [])
        rc, _out, _err = self._step("task", self.n("int"), [(self.n("work"), WORK, "rw"), (self.n("home"), HOME, "rw")],
                                    cmd, env=PROXY_ENV, stdout_path=log, timeout=self.i["max_s"] + AGENT_GRACE_S,
                                    memory=TASK_MEMORY_MIB, workdir=WORK)
        skipped = [0]
        parsed = parse_stream(log_lines(log, skipped))
        parsed["skipped_lines"] = skipped[0]
        parsed["docker_rc"] = rc
        parsed["truncated"] = rc == OUTPUT_LIMIT
        return parsed

    def export(self) -> str:
        """The result bundle on the host, at most RESULT_MAX_BYTES (the init refuses to stream a larger one)."""
        path = str(self.dir / "result.bundle")
        rc, _o, _e = self._step("export", "none", [(self.n("work"), WORK, "ro")],
                                self.init_cmd("export", "--work", WORK, "--max-bytes", str(RESULT_MAX_BYTES)),
                                stdout_path=path, max_out=RESULT_MAX_BYTES)
        size = os.path.getsize(path) if os.path.exists(path) else 0
        if rc in (LIMIT_EXCEEDED, OUTPUT_LIMIT) or size > RESULT_MAX_BYTES:
            raise Refusal(RESULT_TOO_LARGE, f"the result bundle is over {RESULT_MAX_BYTES} bytes")
        if rc != 0 or not size:                       # an empty or cut file says nothing: the work volume is kept
            raise Refusal(DELIVERY_FAILED, "the result bundle could not be read from the work volume")
        self.keep_bundle = True                       # from here on a failure keeps the inert file for inspection
        return path

    def _bundle_head(self, bundle: str) -> tuple[str, int]:
        """(result sha, offset of the pack) from the bundle's own header: v2/v3, exactly one ref named
        refs/cortados/result, sha1 only. Read as bytes; the agent wrote this file."""
        with open(bundle, "rb") as f:
            head = f.read(BUNDLE_HEADER_MAX + 1)
        end = head.find(b"\n\n")
        if end < 0 or end > BUNDLE_HEADER_MAX:
            raise Refusal(DELIVERY_FAILED, "the result bundle has no readable header")
        lines = head[:end].split(b"\n")
        if lines[0] not in (b"# v2 git bundle", b"# v3 git bundle"):
            raise Refusal(DELIVERY_FAILED, "not a git bundle")
        refs = []
        for line in lines[1:]:
            text = line.decode("ascii", "replace")
            if text.startswith("@"):
                if text != "@object-format=sha1":
                    raise Refusal(DELIVERY_FAILED, "the result bundle names an unsupported capability")
            elif text.startswith("-"):
                if not SHA_RE.fullmatch(text[1:41]):
                    raise Refusal(DELIVERY_FAILED, "the result bundle has a malformed prerequisite")
            else:
                refs.append(text)
        if len(refs) != 1 or not SHA_RE.fullmatch(refs[0][:40]) or refs[0][40:] != " refs/cortados/result":
            raise Refusal(DELIVERY_FAILED, "the result bundle must hold exactly refs/cortados/result")
        if head[end + 2:end + 6] != b"PACK":
            raise Refusal(DELIVERY_FAILED, "the result bundle holds no pack")
        return refs[0][:40], end + 2

    def _check_pack(self, bundle: str, sha: str, offset: int) -> None:
        """index-pack --strict the bundle's pack in a throwaway repository that borrows the clone's objects
        (alternates): every new object passes fsck and links only to objects that exist, and the result's files stay
        under TREE_MAX_BYTES, before the clone sees it. The pack stays compressed on disk."""
        check = self.dir / "check.git"
        shutil.rmtree(check, ignore_errors=True)
        init = container_init()
        try:
            common = host_git(self.i["repo"], "rev-parse", "--path-format=absolute", "--git-common-dir")
            subprocess.run(["git", "init", "-q", "--bare", str(check)], capture_output=True, check=True,
                           env=_git_env())
            (check / "objects" / "info" / "alternates").write_text(os.path.join(common, "objects") + "\n")
            with open(bundle, "rb") as f:
                f.seek(offset)
                rc, err = untrusted_git(check, "index-pack", "--stdin", "--fix-thin", "--strict",
                                        f"--max-input-size={RESULT_MAX_BYTES}", what="the object check", stdin=f)
            if rc != 0:
                raise Refusal(DELIVERY_FAILED, "the result bundle failed the object check: " + err)
            init.check_tree(str(check), sha, TREE_MAX_BYTES, DELIVERY_GIT_S,
                            env={**_git_env(), "GIT_ALLOC_LIMIT": GIT_ALLOC_LIMIT})
        except init.LimitExceeded as exc:
            raise Refusal(RESULT_TOO_LARGE, f"{exc} ({TREE_MAX_BYTES} bytes)") from None
        except init.InitError:
            raise Refusal(DELIVERY_FAILED, "the result's tree could not be read") from None
        except subprocess.CalledProcessError:
            raise Refusal(DELIVERY_FAILED, "the object check could not run") from None
        finally:
            shutil.rmtree(check, ignore_errors=True)

    def _remove_partial_pack(self, bundle: str, offset: int) -> None:
        """A stopped fetch leaves its unfinished pack in the clone (git removes it weeks later). Remove it, known by
        its content: the bundle's own pack, after the 12-byte header git rewrites. Never another process's file."""
        common = host_git(self.i["repo"], "rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
        with open(bundle, "rb") as f:
            f.seek(offset + 12)
            want = f.read(4096)
        for tmp in Path(common, "objects", "pack").glob("tmp_pack_*") if common else ():
            try:
                with open(tmp, "rb") as f:
                    f.seek(12)
                    got = f.read(len(want))
                if len(got) >= 20 and want.startswith(got):
                    tmp.unlink()
            except OSError:
                pass

    def quarantine(self, bundle: str) -> str:
        """Fetch the checked result into the quarantine ref only; returns its commit. No branch is made here."""
        if os.path.getsize(bundle) > RESULT_MAX_BYTES:
            raise Refusal(RESULT_TOO_LARGE, f"the result bundle is over {RESULT_MAX_BYTES} bytes")
        sha, offset = self._bundle_head(bundle)
        self._check_pack(bundle, sha, offset)
        done = False
        try:
            rc, _err = untrusted_git(self.i["repo"], "fetch", "-q", "--no-tags", "--no-recurse-submodules",
                                     "--no-write-fetch-head", "--no-auto-maintenance", "--no-show-forced-updates",
                                     bundle, f"refs/cortados/result:{self.quarantine_ref}", what="the fetch")
            got = host_git(self.i["repo"], "rev-parse", "--verify", "--quiet", self.quarantine_ref, check=False)
            done = rc == 0 and got == sha
        finally:
            if not done:
                self._remove_partial_pack(bundle, offset)
        if not done:
            raise Refusal(DELIVERY_FAILED, "fetching the result into the clone failed")
        self.summary["result_commit"] = sha
        return sha

    def promote(self, result: str) -> None:
        """Audit and gate passed: create cursor/<run> at the result (only if no such branch exists)."""
        branch = f"cursor/{self.id}"
        try:
            host_git(self.i["repo"], "update-ref", f"refs/heads/{branch}", result, ZERO_SHA)
        except Refusal:
            raise Refusal(DELIVERY_FAILED, f"could not create {branch}") from None
        self.summary.update({"branch": branch, "commit": result})
        self.keep_bundle = False

    def gate(self, result: str, bundle: str) -> str:
        tar = str(self.dir / "gate.tar")
        _tar(tar, {"repo.bundle": str(self.dir / "repo.bundle"), "result.bundle": bundle})
        cmd = self.init_cmd("gate", "--work", WORK, "--base", self.i["base"], "--result", result,
                            "--accept", self.i["accept"], "--max-s", str(GATE_MAX_S),
                            "--max-volume-bytes", str(VOLUME_MAX_BYTES), "--max-tree-bytes", str(TREE_MAX_BYTES))
        for p in self.i["protected"]:
            cmd += ["--protected", p]
        rc, _o, _e = self._step("gate", "none", [(self.n("gate"), WORK, "rw")], cmd, stdin_path=tar,
                                stdout_path=str(self.dir / "gate.log"), timeout=GATE_MAX_S + AGENT_GRACE_S)
        os.unlink(tar)
        if rc == OUTPUT_LIMIT:                 # a cut log proves nothing: never a PASS
            return LOG_LIMIT
        return {0: PASS, 1: "FAIL:acceptance", 124: "FAIL:acceptance_timeout",
                LIMIT_EXCEEDED: VOLUME_LIMIT}.get(rc, GATE_ERROR)

    def collect_proxy_log(self) -> None:
        if self.n("proxy") not in self.created["containers"]:
            return
        log = str(self.dir / "proxy.log")
        rc, _out, _err = self.d(["logs", self.n("proxy")], stdout_path=log, merge_stderr=True)
        if rc == OUTPUT_LIMIT:                 # diagnostics only: the verdict stands, the cut is reported
            self.summary.setdefault("truncated_outputs", []).append("proxy.log")
        refused = []
        for line in log_lines(log):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("event") == "refused":
                refused.append(f"{ev.get('host')}:{ev.get('port')}")
        self.summary["egress_refused"] = sorted(set(refused))

    def cleanup(self) -> None:
        for name in self.created["containers"]:
            self.d(["rm", "-f", name])
        for name in self.created["volumes"]:
            if name != self.kept_volume:
                self.d(["volume", "rm", "-f", name])
        for name in self.created["networks"]:
            self.d(["network", "rm", name])
        left = []
        flt = f"label={RUN_LABEL}={self.id}"
        for kind, args in (("container", ["ps", "-a", "--filter", flt, "--format", "{{.Names}}"]),
                           ("network", ["network", "ls", "--filter", flt, "--format", "{{.Name}}"]),
                           ("volume", ["volume", "ls", "--filter", flt, "--format", "{{.Name}}"])):
            rc, out, _e = self.d(args)
            if rc != 0:
                left.append(f"{kind}:unknown")
                continue
            left += [f"{kind}:{n}" for n in _text(out).split() if n and n != self.kept_volume]
        self.summary["leftovers"] = left
        self.summary["kept_volume"] = self.kept_volume
        for f in ("repo.bundle", "stage.tar", "gate.tar") + (() if self.keep_bundle else ("result.bundle",)):
            try:
                (self.dir / f).unlink()
            except FileNotFoundError:
                pass
        if self.keep_bundle and (self.dir / "result.bundle").is_file():
            self.summary["result_bundle"] = str(self.dir / "result.bundle")      # inert: never fetched into a branch
        # What a failure leaves behind on purpose, with the command that removes it.
        self.summary["remove_kept"] = (
            ([f"docker volume rm {self.kept_volume}"] if self.kept_volume else [])
            + ([f"rm {shlex.quote(self.summary['result_bundle'])}"] if self.summary.get("result_bundle") else []))
        shutil.rmtree(self.dir / "check.git", ignore_errors=True)
        for ref in (self.base_ref, self.quarantine_ref):
            host_git(self.i["repo"], "update-ref", "-d", ref, check=False)

    # ---- the whole run
    def execute(self) -> int:
        """Score, lock, run, deliver, gate, clean up. Returns the exit code; self.summary holds the result."""
        try:
            self.score()
        except Refusal as r:
            return self._end(r.reason, EXIT_REFUSED, r.detail)
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = open(self.state / "cursor.lock", "a")
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return self._end(BUSY, EXIT_REFUSED, "another cursor run holds the lock")
            self.dir.mkdir(parents=True, mode=0o700)
            return self._locked()
        finally:
            lock.close()

    def _locked(self) -> int:
        model_turn = False
        code, verdict, detail = EXIT_ERROR, HARNESS_ERROR, ""
        try:
            self.setup()
            self.start_proxy()
            self.stage()
            self.token()
            model_turn = True
            ag = self.agent()
            init = ag.get("init") or {}
            self.summary.update({"usage": ag["usage"], "session_id": ag["session_id"], "tool_calls": ag["tool_calls"],
                                 "agent_exit": init.get("exit"), "timed_out": init.get("timed_out"),
                                 "committed_leftovers": init.get("committed_leftovers")})
            if ag["truncated"]:                    # stopped at the cap: whatever the cut log says, never a success
                code, verdict, detail = EXIT_FAIL, LOG_LIMIT, f"stream.log passed {LOG_MAX_BYTES} bytes; task stopped"
                return code
            if init.get("reason") == "volume_limit":
                code, verdict = EXIT_FAIL, VOLUME_LIMIT
                return code
            if init.get("ok") is not True:
                raise Refusal(HARNESS_AUTH if ag["auth_refused"] else HARNESS_ERROR, "the agent step failed")
            if ag["auth_refused"] and ag["result"] is None:
                raise Refusal(HARNESS_AUTH, "Cursor refused the login")
            if not init.get("bundle"):
                code, verdict = EXIT_FAIL, "FAIL:no_changes"
                return code
            try:
                bundle = self.export()
                result = self.quarantine(bundle)
            except Refusal as r:
                if r.reason != RESULT_TOO_LARGE:
                    self.kept_volume = self.n("work")          # the work stays on the volume, named in the summary
                    raise
                code, verdict, detail = EXIT_FAIL, r.reason, r.detail
                return code
            failure, changed = audit_changes(self.i["repo"], self.i["base"], result, self.i["owned"],
                                             self.i["protected"])
            self.summary["changed"] = changed[:100]
            if failure:
                code, verdict = EXIT_FAIL, failure
                return code
            verdict = self.gate(result, bundle)
            if verdict == LOG_LIMIT:
                detail = f"gate.log passed {LOG_MAX_BYTES} bytes; acceptance stopped"
            if verdict == PASS:
                self.promote(result)
            code = EXIT_PASS if verdict == PASS else (EXIT_ERROR if verdict == GATE_ERROR else EXIT_FAIL)
            return code
        except Refusal as r:
            verdict, detail = r.reason, r.detail
            code = EXIT_ERROR if model_turn or r.reason in (DELIVERY_FAILED, SETUP_FAILED, HARNESS_AUTH,
                                                            HARNESS_ERROR, EGRESS_UNAVAILABLE) else EXIT_REFUSED
            return code
        finally:
            try:
                self.collect_proxy_log()
            finally:
                self.cleanup()
                self._end(verdict, code, detail)

    def _end(self, verdict: str, code: int, detail: str = "") -> int:
        self.summary["verdict"] = verdict
        self.summary["exit"] = code
        if detail:
            self.summary["detail"] = detail
        if self.dir.is_dir():
            (self.dir / "summary.json").write_text(json.dumps(self.summary, sort_keys=True, indent=2) + "\n",
                                                   encoding="utf-8")
        return code


# ---------------------------------------------------------------- login and image (owner commands)

def login(docker, pins: dict, run_id: str | None = None) -> int:
    """Create the login volume and run `cursor-agent login` in it, behind the same proxy as a run. Interactive."""
    rc, _o, _e = docker.call(["volume", "inspect", "--format", "{{.Name}}", LOGIN_VOLUME])
    if rc != 0:
        rc, _o, err = docker.call(["volume", "create", "--label", f"{LOGIN_LABEL}=cursor", LOGIN_VOLUME])
        if rc != 0:
            raise Refusal(SETUP_FAILED, _text(err).strip()[-200:])
    inputs = {"base": "", "repo": "", "max_s": 0, "text": "", "prompt": "", "owned": [], "protected": [],
              "accept": "", "model": None, "http1": False}
    r = Run(inputs, pins, docker, run_id=run_id)
    r.base_ref = ""
    try:
        r._create("networks", ["network", "create", "--internal"] + r.labels() + [r.n("int")], r.n("int"))
        r._create("networks", ["network", "create"] + r.labels() + [r.n("ext")], r.n("ext"))
        r.start_proxy()
        name = r.n("login")
        args = (["run", "--rm", "-it", "--name", name] + r.labels() + ["--network", r.n("int")] + HARDEN
                + ["--memory", f"{TASK_MEMORY_MIB}m", "--memory-swap", f"{TASK_MEMORY_MIB}m", "--cpus", TASK_CPUS,
                   "--pids-limit", PIDS, "-v", f"{LOGIN_VOLUME}:{LOGIN}"])
        env = {"HOME": f"{LOGIN}/home", "XDG_CONFIG_HOME": f"{LOGIN}/config", "AGENT_CLI_CREDENTIAL_STORE": "file",
               "NO_OPEN_BROWSER": "1", **PROXY_ENV}
        for k in sorted(env):
            args += ["-e", f"{k}={env[k]}"]
        args += ["--entrypoint", "/bin/sh", pins["image"], "-c",
                 f'mkdir -p "$HOME" && exec {AGENT_BIN} login']
        r.created["containers"].append(name)
        rc, _o, _e = docker.call(args, interactive=True, timeout=1800)
        return 0 if rc == 0 else EXIT_ERROR
    finally:
        for name in r.created["containers"]:
            docker.call(["rm", "-f", name])
        for name in r.created["networks"]:
            docker.call(["network", "rm", name])


def image_build(docker, pins: dict, pins_path: Path) -> int:
    """Owner only: builds cortados-harness-cursor (downloads the package inside the build)."""
    _v, arch = docker_info(docker)
    expected_base = base_label()
    if image_labels(docker, pins["base_image"]).get("cortados.pins") != expected_base:
        raise Refusal(IMAGE_PINS_MISMATCH, f"{pins['base_image']}: build and verify it first")
    sha = pins["cursor-agent"]["sha256"][arch]
    with tempfile.TemporaryDirectory(prefix="cortados-cursor-build-") as ctx:
        args = ["build", "-f", str(DOCKERFILE), "--build-arg", f"BASE_IMAGE={pins['base_image']}",
                "--build-arg", f"CURSOR_VERSION={pins['cursor-agent']['version']}",
                "--build-arg", f"CURSOR_URL={package_url(pins, arch)}", "--build-arg", f"CURSOR_SHA256={sha}",
                "--label", f"{PINS_LABEL}={pins_hash(pins)}", "--label", f"{BASE_PINS_LABEL}={expected_base}",
                "-t", pins["image"], ctx]
        rc, _o, _e = docker.call(args, interactive=True, timeout=3600)
    return 0 if rc == 0 else EXIT_ERROR


def image_record(docker, pins: dict, pins_path: Path) -> int:
    """Owner only: copy the checksum the first build recorded into cursor-pins.json (this architecture only)."""
    _v, arch = docker_info(docker)
    rc, out, _e = docker.call(["run", "--rm", "--network", "none"] + HARDEN + [pins["image"], "cat",
                                                                             "/opt/cortados/cursor-agent.sha256"])
    got = _text(out).strip()
    if rc != 0 or not re.fullmatch(r"[0-9a-f]{64}", got):
        raise Refusal(IMAGE_MISSING, "the image holds no recorded checksum: run `image build` first")
    current = pins["cursor-agent"]["sha256"][arch]
    if current not in (PENDING, got):
        raise Refusal(IMAGE_PINS_MISMATCH, f"the image's package checksum differs from the pinned {arch} one")
    pins["cursor-agent"]["sha256"][arch] = got
    pins_path.write_text(json.dumps(pins, indent=2) + "\n", encoding="utf-8")
    print(f"recorded {arch} sha256 {got} in {pins_path}; review and commit it, then run `image build` again")
    return 0


# ---------------------------------------------------------------- CLI

def build_parser():
    ap = argparse.ArgumentParser(prog="native_harness", description="Run a whole task in a vendor's own agent, "
                                                                     "in Docker (docs/HYBRID-HARNESS.md).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    r = sub.add_parser("run")
    r.add_argument("--harness", required=True, choices=SUPPORTED)
    r.add_argument("--repo", required=True)
    r.add_argument("--base", required=True)
    r.add_argument("--task-file", required=True)
    r.add_argument("--owned", action="append")
    r.add_argument("--protected", action="append")
    r.add_argument("--accept", required=True)
    r.add_argument("--max-s", type=float, default=DEFAULT_MAX_S)
    r.add_argument("--model")
    r.add_argument("--http1", action="store_true")
    lg = sub.add_parser("login")
    lg.add_argument("--harness", required=True, choices=SUPPORTED)
    im = sub.add_parser("image")
    im.add_argument("action", choices=("build", "record"))
    return ap


def _report(summary: dict, out=None) -> None:
    out = out or sys.stdout
    usage = summary.get("usage") or {}
    print(f"verdict: {summary.get('verdict')}", file=out)
    print(f"commit: {summary.get('commit') or '-'}  branch: {summary.get('branch') or '-'}", file=out)
    print(f"model: {summary.get('model') or '-'}  band: {summary.get('band') or '-'}", file=out)
    print("tokens: " + (", ".join(f"{k}={v}" for k, v in sorted(usage.items())) or "-"), file=out)
    if summary.get("leftovers"):
        print("leftovers: " + " ".join(summary["leftovers"]), file=out)
    if summary.get("kept_volume"):
        print(f"work kept in volume: {summary['kept_volume']}", file=out)
    print(json.dumps(summary, sort_keys=True), file=out)


def main(argv=None, docker=None, scorer=s1_score, scores=production_scores) -> int:
    a = build_parser().parse_args(argv)
    docker = docker or DockerCLI()
    try:
        if a.cmd == "image":
            pins = load_pins()
            return image_build(docker, pins, PINS_PATH) if a.action == "build" else image_record(docker, pins,
                                                                                                PINS_PATH)
        if a.cmd == "check":
            preflight(docker)
            print("ready")
            return 0
        if a.cmd == "login":
            harness_enabled("cursor")
            pins = load_pins()
            docker_info(docker)
            check_images(docker, pins)
            return login(docker, pins)
        pins = preflight(docker)
        inputs = validate_inputs(a)
    except Refusal as r:
        print(json.dumps({"verdict": r.reason, "detail": r.detail, "exit": EXIT_REFUSED}, sort_keys=True))
        return EXIT_REFUSED
    run = Run(inputs, pins, docker, scorer=scorer, scores=scores)
    code = run.execute()
    _report(run.summary)
    return code


if __name__ == "__main__":
    sys.exit(main())
