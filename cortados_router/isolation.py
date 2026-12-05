"""The container launch kind's docker seam (container PRD stage 2a, docs/CONTAINER-PER-TASK.md).

Every `docker` call of the router is in this module: subprocess with an argv list, never a shell, the binary from the
host's `container.docker` (CORTADOS_DOCKER_BIN overrides it; the suite sets it to tests/fixtures/fake-docker and, while
unittest is loaded, nothing else is accepted). The host's container switch is OFF by default (owner 2026-12-01):
`require_enabled` refuses every launch with CONTAINER_DISABLED until the owner sets `"enabled": true`.

Part a (this module) is pure and fully faked; part b wires it into child_tasks.py (_start_task/_prepare refusals, the
_run branch, --container-init, cancel/recover by name, the queued phase). Stdlib only.
"""
from __future__ import annotations

import calendar
import importlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Mapping

from cortados_router import exec_hosts
from cortados_router.container_capacity import (CAPACITY_LEDGER_CORRUPT, QUEUE_CANCELLED, QUEUE_TIMEOUT,
                                                RECLAIM_PENDING, REQUEST_UNKNOWN, RESOURCES_EXCEED_HOST)

CAPABILITY = "isolation-container"      # part b adds it to the host capabilities (child_tasks capability list)

# ---- fixed reasons (every one an event and an export field in part b) ----
CONTAINER_DISABLED = exec_hosts.CONTAINER_DISABLED
CONTAINER_CONFIG_INVALID = exec_hosts.CONTAINER_CONFIG_INVALID
CONTAINER_RUNTIME_UNAVAILABLE = "container_runtime_unavailable"
IMAGE_MISSING = "image_missing"
IMAGE_PINS_MISMATCH = "image_pins_mismatch"
MOUNT_OUTSIDE_ROOT = "mount_outside_root"
ENV_NAME_REFUSED = "env_name_refused"
ENV_VALUE_REFUSED = "env_value_refused"
REASONS = (CONTAINER_DISABLED, CONTAINER_CONFIG_INVALID, CONTAINER_RUNTIME_UNAVAILABLE, IMAGE_MISSING,
           IMAGE_PINS_MISMATCH, RESOURCES_EXCEED_HOST, QUEUE_TIMEOUT, QUEUE_CANCELLED, CAPACITY_LEDGER_CORRUPT,
           REQUEST_UNKNOWN, MOUNT_OUTSIDE_ROOT, ENV_NAME_REFUSED, ENV_VALUE_REFUSED, RECLAIM_PENDING,
           "container_incompatible", "container_stack_unavailable", "egress_unavailable",
           "credential_unavailable", "owner_token_exposed")   # container_runner, #195

DOCKER_BIN_ENV = "CORTADOS_DOCKER_BIN"
# Docker Engine majors this code was written against (the CLI flags used here exist in all of them). Docker Desktop
# 4.3x ships Engine 27-29. A newer major is refused until it is checked and added here, never assumed compatible.
SUPPORTED_MAJORS = range(24, 31)
VERSION_TIMEOUT_S = 15       # a daemon that has not answered `version` in 15 s is down for a launch
CALL_TIMEOUT_S = 30          # inspect / ps / kill / rm: small requests
STOP_EXTRA_S = 15            # docker stop waits `grace` itself; this is the CLI's own margin on top
PIDS_LIMIT = 512             # PRD 4.5: a fork bomb stops at 512 tasks; Claude Code + git + node hooks use < 100
CONTAINER_USER = "1000:1000"   # the image's unprivileged `cortados` user (PRD 4.2)
TMP_TMPFS = "/tmp:rw,size=1g"
ENV_FILE_NAME = "session-container-env"   # in the task dir; `session-*` files are removed with the settings
INIT_SCRIPT = os.path.join("cortados_router", "child_tasks.py")
NAME_PREFIX = "cortados-"
TASK_LABEL = "cortados.task"
HARNESS_LABEL = "cortados.harness"
HARNESSES = ("claude", "codex", "cursor", "agy")
TASK_ID_RE = re.compile(r"t\d{14}-[0-9a-f]{8}")
IMAGE_RE = re.compile(r"[a-z0-9][a-z0-9._/-]{0,127}(?::[A-Za-z0-9._-]{1,128})?")
NETWORK_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
LABEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}(?:=[A-Za-z0-9._-]{1,128})?")
ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")
# The docker CLI's own environment (not the container's): what it needs to find its daemon and config. FAKE_DOCKER_*
# reaches only tests/fixtures/fake-docker (no meaning to the real CLI).
DOCKER_CLI_ENV = frozenset({"HOME", "PATH", "USER", "LOGNAME", "LANG", "TMPDIR", "XDG_RUNTIME_DIR", "DOCKER_HOST",
                            "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY"})
DOCKER_CLI_PREFIXES = ("LC_", "FAKE_DOCKER_")


class IsolationError(Exception):
    """A refusal with a fixed `reason` (REASONS) and a `detail` safe to show (paths and names, never secrets)."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


# ---- the switch and the binary ----

def require_enabled(host):
    """The host's validated, enabled container block (exec_hosts.ContainerConfig); IsolationError with the host's
    fixed refusal (CONTAINER_DISABLED: no block or `enabled: false`; CONTAINER_CONFIG_INVALID) otherwise."""
    reason = host.container_refusal()
    if reason is not None:
        raise IsolationError(reason, host.container_error or f"containers are off on exec host {host.name!r}")
    return host.container


def _under_unittest() -> bool:
    return "unittest" in sys.modules


_FAKE_DOCKER = os.path.realpath(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests",
                                             "fixtures", "fake-docker"))


def _test_fake(path: str) -> bool:
    """True only for the repo's own fake, tests/fixtures/fake-docker (an identity check on the resolved path: a symlink
    to it is it; any other executable, in a temp dir or anywhere, is not)."""
    return isinstance(path, str) and os.path.isabs(path) and os.path.realpath(path) == _FAKE_DOCKER


def docker_bin(block=None, environ=None) -> str:
    """The docker CLI to run: CORTADOS_DOCKER_BIN when set, else the host block's `docker`. While unittest is loaded
    only the repo's fake (tests/fixtures/fake-docker) is accepted and an unset variable is refused (AssertionError:
    the suite must never reach the owner's real docker, as tests/__init__.py's pty guard for vendor CLIs)."""
    env = os.environ if environ is None else environ
    override = env.get(DOCKER_BIN_ENV) or None
    if _under_unittest():
        if not override or not _test_fake(override):
            raise AssertionError(f"test isolation: {DOCKER_BIN_ENV} must name tests/fixtures/fake-docker while "
                                 f"unittest runs (got {override!r}); no test runs a real docker")
        return override
    if override:
        if not os.path.isabs(override):
            # a bare name would be looked up on whatever PATH the runner has: only an exact binary is run
            raise IsolationError(CONTAINER_RUNTIME_UNAVAILABLE, f"{DOCKER_BIN_ENV} must be an absolute path")
        return override
    block = getattr(block, "container", block)
    if block is None or not getattr(block, "docker", None):
        raise IsolationError(CONTAINER_DISABLED, "no container block names the docker binary")
    return block.docker


def _cli_env() -> dict:
    return {k: v for k, v in os.environ.items() if k in DOCKER_CLI_ENV or k.startswith(DOCKER_CLI_PREFIXES)}


def _docker(block, args: list, timeout: float):
    """(returncode, stdout, stderr) of one docker call; IsolationError(CONTAINER_RUNTIME_UNAVAILABLE) when the binary
    cannot be run or does not answer in time."""
    argv = [docker_bin(block)] + [str(a) for a in args]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=_cli_env(), shell=False,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise IsolationError(CONTAINER_RUNTIME_UNAVAILABLE, f"docker {args[0]} did not answer in {timeout:g} s") from None
    except OSError as exc:
        raise IsolationError(CONTAINER_RUNTIME_UNAVAILABLE, f"cannot run docker: {type(exc).__name__}") from None
    return p.returncode, p.stdout, p.stderr


def _no_such(stderr: str) -> bool:
    return "No such container" in stderr or "No such object" in stderr


def _down(stderr: str) -> IsolationError:
    return IsolationError(CONTAINER_RUNTIME_UNAVAILABLE, (stderr or "docker failed").strip()[-200:])


# ---- version and image pins ----

def version(block=None) -> str:
    """The docker server's version; IsolationError(CONTAINER_RUNTIME_UNAVAILABLE) when the daemon is down, the answer
    is not a version, or its major is not in SUPPORTED_MAJORS."""
    rc, out, err = _docker(block, ["version", "--format", "{{.Server.Version}}"], VERSION_TIMEOUT_S)
    v = out.strip()
    m = re.fullmatch(r"(\d+)\.\d+(?:\.\d+)?(?:[-+.][0-9A-Za-z.+-]*)?", v)
    if rc != 0 or not m:
        raise IsolationError(CONTAINER_RUNTIME_UNAVAILABLE, (err or v or "no server version").strip()[-200:])
    if int(m.group(1)) not in SUPPORTED_MAJORS:
        raise IsolationError(CONTAINER_RUNTIME_UNAVAILABLE, f"docker server {v} is not a supported major "
                                                            f"({SUPPORTED_MAJORS.start}-{SUPPORTED_MAJORS.stop - 1})")
    return v


def image_pins_ok(image: str, block=None, expected=None) -> bool:
    """True when the local `image` carries the pin label the repo expects (`cortados.pins` =
    container_images.expected_label(image)). IsolationError otherwise: IMAGE_MISSING (no such image),
    IMAGE_PINS_MISMATCH (label absent or different, or the repo pins no such image), CONTAINER_RUNTIME_UNAVAILABLE.
    `expected` is for tests; production reads the pin table lazily (stage 1's module)."""
    if not isinstance(image, str) or not IMAGE_RE.fullmatch(image):
        raise IsolationError(IMAGE_PINS_MISMATCH, f"not an image name: {image!r}")
    label = "cortados.pins"
    if expected is None:
        try:
            container_images = importlib.import_module("cortados_router.container_images")   # stage 1, lazily
            label = container_images.LABEL
            expected = container_images.expected_label(image)
        except ImportError:
            raise IsolationError(IMAGE_PINS_MISMATCH, "the pin table module (container_images) is missing") from None
        except ValueError as exc:
            raise IsolationError(IMAGE_PINS_MISMATCH, f"the repo pins no image {image!r}: {exc}") from None
    rc, out, err = _docker(block, ["image", "inspect", "--format", "{{json .Config.Labels}}", image], CALL_TIMEOUT_S)
    if rc != 0:
        if "No such image" in err or "No such object" in err:
            raise IsolationError(IMAGE_MISSING, f"{image}: build it with scripts/container_image.sh build")
        raise _down(err)
    try:
        labels = json.loads(out.strip() or "null")
    except ValueError:
        raise _down("docker image inspect answered no JSON") from None
    got = labels.get(label) if isinstance(labels, dict) else None
    if got != expected:
        raise IsolationError(IMAGE_PINS_MISMATCH, f"{image}: label {label} does not match the repo's pin table; "
                                                  "rebuild with scripts/container_image.sh build")
    return True


def network_ready(block, name="cortados-tasks") -> bool:
    """Validate stage 3's pre-provisioned network; never create or relax one.

    A name alone is not a boundary: an external network with the right name must
    not give a stage 2 task unrestricted egress. Missing/unknown fails closed.
    """
    rc, out, err = _docker(block, ["network", "inspect", "--format", "{{json .}}", name], CALL_TIMEOUT_S)
    try:
        network = json.loads(out) if rc == 0 else None
    except ValueError:
        network = None
    ipam = network.get("IPAM") if isinstance(network, dict) else None
    pools = ipam.get("Config") if isinstance(ipam, dict) else None
    # Docker adds Gateway/IPRange fields: compare only the subnet, but require
    # one address pool (no unaccounted IPv6 or second subnet).
    if not (isinstance(network, dict) and network.get("Internal") is True
            and isinstance(pools, list) and len(pools) == 1 and isinstance(pools[0], dict)
            and pools[0].get("Subnet") == block.subnet):
        raise IsolationError("egress_unavailable", "internal cortados-tasks network with configured subnet required")
    return True


# ---- the run argv ----

@dataclass
class RunSpec:
    """Everything one `docker run` needs. Paths are the host's; the container sees them at the same paths."""
    task_id: str
    image: str
    network: str
    ip: str
    memory_mib: int
    cpus: float
    cwd: str                  # --workdir: the workspace or a folder inside it
    task_dir: str             # <tasks_root>/<task_id>, rw
    workspace: str            # <ws_root>/active/<task_id>, rw
    router: str               # the host's router checkout, ro
    tasks_root: str
    ws_root: str              # the host's `root`
    argv_tail: list           # the agent's argv inside the container (argv[0] = the image's claude)
    harness: str = "claude"
    repo_dir: "str | None" = None   # <ws_root>/repos/<name> for a repo task, rw
    pack: "str | None" = None       # the Stack pack home for a Stack task, ro
    env_file: str = field(default="")

    def __post_init__(self):
        if not self.env_file and isinstance(self.task_dir, str):
            self.env_file = os.path.join(self.task_dir, ENV_FILE_NAME)


def container_name(task_id: str) -> str:
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise ValueError(f"not a task id: {task_id!r}")
    return NAME_PREFIX + task_id


def _clean(p, what: str) -> str:
    """An absolute, normalised path without `..`, `:` or `,` (they would change the -v syntax), else refused."""
    if (not isinstance(p, str) or not os.path.isabs(p) or os.path.normpath(p) != p or p.startswith("//")
            or any(c in p for c in ":,\x00\n")):
        raise IsolationError(MOUNT_OUTSIDE_ROOT, f"{what} is not an absolute, normalised path: {p!r}")
    return p


def _within(p: str, root: str, what: str, strict: bool = True) -> None:
    """`p` lies inside `root`, both as written and with symlinks resolved."""
    for a, b in ((p, root), (os.path.realpath(p), os.path.realpath(root))):
        inside = a.startswith(b + os.sep) if strict else (a == b or a.startswith(b + os.sep))
        if not inside:
            raise IsolationError(MOUNT_OUTSIDE_ROOT, f"{what} {p} is not inside {root}")


def _not_a_parent(p: str, what: str, protected) -> None:
    """A read-only code mount (router, pack) must not be / or contain the home or a task root: it would expose them."""
    rp = os.path.realpath(p)
    for q in protected:
        rq = os.path.realpath(q)
        if rp == rq or rq.startswith(rp.rstrip(os.sep) + os.sep) or rp == os.sep:
            raise IsolationError(MOUNT_OUTSIDE_ROOT, f"{what} {p} contains {q}")


def mounts(spec: RunSpec) -> list:
    """[(path, mode)] of the identical-path mounts, validated: task dir and workspace (rw), the repo's clone (rw, repo
    tasks), the router (ro) and the pack (ro, Stack tasks); nothing else. IsolationError(MOUNT_OUTSIDE_ROOT) for any
    path outside its root."""
    tasks_root = _clean(spec.tasks_root, "tasks root")
    ws_root = _clean(spec.ws_root, "workspace root")
    task_dir = _clean(spec.task_dir, "task dir")
    if task_dir != os.path.join(tasks_root, spec.task_id):
        raise IsolationError(MOUNT_OUTSIDE_ROOT, f"task dir {task_dir} is not {tasks_root}/<task id>")
    _within(task_dir, tasks_root, "task dir")
    ws = _clean(spec.workspace, "workspace")
    active = os.path.join(ws_root, "active")
    if ws != os.path.join(active, spec.task_id):
        raise IsolationError(MOUNT_OUTSIDE_ROOT, f"workspace {ws} is not {active}/<task id>")
    _within(ws, active, "workspace")
    _within(_clean(spec.cwd, "cwd"), ws, "cwd", strict=False)
    out = [(task_dir, "rw"), (ws, "rw")]
    if spec.repo_dir is not None:
        repo = _clean(spec.repo_dir, "repo clone")
        repos = os.path.join(ws_root, "repos")
        if os.path.dirname(repo) != repos:
            raise IsolationError(MOUNT_OUTSIDE_ROOT, f"repo clone {repo} is not {repos}/<name>")
        _within(repo, repos, "repo clone")
        out.append((repo, "rw"))
    protected = (os.path.expanduser("~"), tasks_root, ws_root)
    router = _clean(spec.router, "router")
    _not_a_parent(router, "router", protected)
    out.append((router, "ro"))
    if spec.pack is not None:
        pack = _clean(spec.pack, "pack")
        _not_a_parent(pack, "pack", protected)
        out.append((pack, "ro"))
    return out


def _cpus(c) -> str:
    return f"{float(c):g}"


def run_argv(spec: RunSpec) -> list:
    """The `docker run` argv after the binary (PRD 4.5 shape, the request's caps). Use run_command to prepend it."""
    name = container_name(spec.task_id)
    if spec.harness not in HARNESSES:
        raise ValueError(f"unknown harness {spec.harness!r}")
    if not isinstance(spec.image, str) or not IMAGE_RE.fullmatch(spec.image):
        raise ValueError(f"not an image name: {spec.image!r}")
    if not isinstance(spec.network, str) or not NETWORK_RE.fullmatch(spec.network):
        raise ValueError(f"not a network name: {spec.network!r}")
    if not isinstance(spec.ip, str) or not re.fullmatch(r"(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)",
                                                         spec.ip):
        raise ValueError(f"not an IPv4 address: {spec.ip!r}")
    if not exec_hosts._int(spec.memory_mib) or spec.memory_mib <= 0:
        raise ValueError("memory_mib must be a positive integer")
    if not exec_hosts._num(spec.cpus) or spec.cpus <= 0:
        raise ValueError("cpus must be a positive number")
    tail = spec.argv_tail
    if not isinstance(tail, list) or not tail or not all(isinstance(a, str) and "\x00" not in a for a in tail):
        raise ValueError("argv_tail must be a non-empty list of strings")
    vols = mounts(spec)
    env_file = _clean(spec.env_file, "env file")
    if os.path.dirname(env_file) != vols[0][0]:
        raise IsolationError(MOUNT_OUTSIDE_ROOT, f"env file {env_file} is not in the task dir")
    mem = f"{spec.memory_mib}m"
    argv = ["run", "--rm", "--name", name, "--label", f"{TASK_LABEL}={spec.task_id}",
            "--label", f"{HARNESS_LABEL}={spec.harness}", "--network", spec.network, "--ip", spec.ip,
            "--memory", mem, "--memory-swap", mem, "--cpus", _cpus(spec.cpus), "--pids-limit", str(PIDS_LIMIT),
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
            "--tmpfs", TMP_TMPFS, "--tmpfs", "/run", "--user", CONTAINER_USER, "--workdir", spec.cwd]
    for path, mode in vols:
        argv += ["-v", f"{path}:{path}" + (":ro" if mode == "ro" else "")]
    argv += ["--env-file", env_file, spec.image, "python3", "-B", os.path.join(spec.router, INIT_SCRIPT),
             "--container-init", vols[0][0], "--"] + tail
    return argv


def run_command(block, spec: RunSpec) -> list:
    """[docker binary] + run_argv(spec): the runner's one Popen in part b (stdin/stdout/stderr as for a host child)."""
    return [docker_bin(block)] + run_argv(spec)


# ---- the container's environment file ----

# What a container task's environment may hold, one reason each (child_env.py style: an allowlist, never the runner's
# inherited environment). Values are the caller's (part b builds them from the prepared child env and the egress
# settings); container_env picks the allowed ones from a prepared env, write_env_file refuses anything else.
CONTAINER_ENV = frozenset({
    "HOME",                         # the task's own home (<taskdir>/home): ~/.claude, transcripts
    "PATH",                         # the image's PATH (node, git, claude)
    "USER", "LOGNAME",              # the image user's name, read by the CLIs' account checks
    "LANG", "TZ", "TERM",           # locale (LC_* by prefix), local time, terminal type of the CLI's output
    "TMPDIR",                       # the tmpfs
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",   # the egress proxy (stage 3)
    "ANTHROPIC_BASE_URL",           # the provider, through the egress relay
    "ANTHROPIC_CUSTOM_HEADERS",     # run id / office / avoid headers (newline-separated: see ENV_VALUE_REFUSED)
    "ANTHROPIC_SMALL_FAST_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL_FORCE", "CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL",
    "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CONFIG_DIR", "ENABLE_TOOL_SEARCH",
    "DISABLE_AUTOUPDATER", "DISABLE_TELEMETRY", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",   # quiet switches
    "CORTADOS_CHILD_TASK", "CORTADOS_TASK_ID", "CORTADOS_TASK_DEPTH", "CORTADOS_TASK_DELEGATE",   # claims (checked)
    "CORTADOS_WHOLE_SESSION", "CORTADOS_DELEGATE_BUDGET", "CORTADOS_PROVIDER_URL",
    "CORTADOS_STEER_MARKERS_SHA256",  # the steering hook's check of its marker file (#199 review; a digest, no secret)
    "CSTACK_NODE", "PACK_NODE",     # covered by the prefixes too; named for the stage 4 reader
})
CONTAINER_ENV_PREFIXES = ("LC_", "CSTACK_", "PACK_")      # locale categories; the Stack's own variables (#133)
# Never, whatever the lists say (owner 2026-12-01: containers hold no long-lived credentials, no GitHub token): API
# keys, auth tokens, the provider token, GitHub tokens, the ssh agent, cloud credentials.
NEVER_CONTAINER_ENV = frozenset({"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY",
                                 "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                                 "CLAUDE_CODE_OAUTH_TOKEN", "SSH_AUTH_SOCK"})
NEVER_CONTAINER_PREFIXES = ("CORTADOS_ANTHROPIC_API_KEY", "CORTADOS_PROVIDER_TOKEN", "AWS_", "GOOGLE_", "AZURE_")
NEVER_CONTAINER_MARKERS = ("_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "_SECRET", "PASSWORD", "OAUTH_TOKEN",
                           "AUTH_TOKEN")


def env_name_allowed(name) -> bool:
    if not isinstance(name, str) or not ENV_NAME_RE.fullmatch(name):
        return False
    if (name in NEVER_CONTAINER_ENV or name.startswith(NEVER_CONTAINER_PREFIXES)
            or any(m in name for m in NEVER_CONTAINER_MARKERS)):
        return False
    return name in CONTAINER_ENV or name.startswith(CONTAINER_ENV_PREFIXES)


def container_env(prepared: Mapping[str, str]) -> dict:
    """The allowed variables of `prepared` (an env the caller built, e.g. _prepare's child env), nothing else and
    nothing from this process's environment."""
    return {k: v for k, v in prepared.items() if env_name_allowed(k)}


def write_env_file(path: str, values: Mapping[str, str]) -> None:
    """Write `values` as a docker --env-file (NAME=value lines, sorted), mode 0600, created new (never over an
    existing file or through a symlink). Every name must be allowed (ENV_NAME_REFUSED otherwise) and every value a
    single line (ENV_VALUE_REFUSED: the env-file format has no escapes); nothing is written on a refusal."""
    lines = []
    for k in sorted(values):
        if not env_name_allowed(k):
            raise IsolationError(ENV_NAME_REFUSED, f"{k!r} may not enter a container's environment")
        v = values[k]
        if not isinstance(v, str) or any(c in v for c in "\n\r\x00"):
            raise IsolationError(ENV_VALUE_REFUSED, f"{k}: the value must be one line of text")
        lines.append(f"{k}={v}\n")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, "".join(lines).encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


# ---- lifecycle by name ----

def stop(name: str, grace: float, block=None) -> str:
    """`docker stop --time <grace> <name>`: "ok", "gone" (no such container), or "error" (runtime down, other)."""
    try:
        rc, _out, err = _docker(block, ["stop", "--time", str(max(0, int(grace))), name], grace + STOP_EXTRA_S)
    except IsolationError:
        return "error"
    return "ok" if rc == 0 else ("gone" if _no_such(err) else "error")


def kill(name: str, block=None) -> str:
    """`docker kill <name>`: "ok", "gone" or "error"."""
    try:
        rc, _out, err = _docker(block, ["kill", name], CALL_TIMEOUT_S)
    except IsolationError:
        return "error"
    return "ok" if rc == 0 else ("gone" if _no_such(err) else "error")


def exists(name: str, block=None):
    """True / False (no such container) / None (cannot tell: the runtime is down). Never None read as gone."""
    try:
        rc, _out, err = _docker(block, ["container", "inspect", "--format", "{{.Id}}", name], CALL_TIMEOUT_S)
    except IsolationError:
        return None
    if rc == 0:
        return True
    return False if _no_such(err) else None


def container_gone_check(block=None):
    """The `container_gone(task_id)` check container_capacity's try_admit / wait_admit / release / reclaim take:
    True only when docker says there is no container `cortados-<task_id>`; False when it exists; None when it cannot
    tell (daemon down, any other error). Only True frees a reclaim_pending reservation (review B1)."""
    def gone(task_id):
        e = exists(container_name(task_id), block)
        return None if e is None else (not e)
    return gone


def inspect(name: str, block=None):
    """{"running", "exit_code", "oom_killed", "status"} of the container, or None when there is no such container.
    IsolationError(CONTAINER_RUNTIME_UNAVAILABLE) when the runtime cannot answer or answers garbage."""
    rc, out, err = _docker(block, ["container", "inspect", "--format", "{{json .State}}", name], CALL_TIMEOUT_S)
    if rc != 0:
        if _no_such(err):
            return None
        raise _down(err)
    try:
        st = json.loads(out.strip())
    except ValueError:
        st = None
    if not isinstance(st, dict) or not isinstance(st.get("Running"), bool):
        raise _down("docker container inspect answered no state")
    code = st.get("ExitCode")
    return {"running": st["Running"], "exit_code": code if exec_hosts._int(code) else None,
            "oom_killed": st.get("OOMKilled") is True, "status": st.get("Status") if isinstance(st.get("Status"), str)
            else None}


def terminate(name: str, grace: float, block=None) -> str:
    """Cancel and recovery path: stop (SIGTERM, then Docker's own SIGKILL after `grace`), then kill if it still runs.
    "stopped", "killed", "gone" (was not there) or "error" (cannot tell: the caller keeps the task held/failed)."""
    s = stop(name, grace, block)
    if s == "gone":
        return "gone"
    try:
        st = inspect(name, block)
    except IsolationError:
        st = {"running": True}
    if s == "ok" and (st is None or not st["running"]):
        return "stopped"
    k = kill(name, block)
    if k == "ok":
        return "killed"
    return "stopped" if k == "gone" else "error"


def list_by_label(label: str, block=None) -> list:
    """Names of all containers (running or not) carrying `label` (`key` or `key=value`), sorted."""
    if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
        raise ValueError(f"not a label filter: {label!r}")
    rc, out, err = _docker(block, ["ps", "-a", "--filter", f"label={label}", "--format", "{{.Names}}"], CALL_TIMEOUT_S)
    if rc != 0:
        raise _down(err)
    return sorted(n for n in (line.strip() for line in out.splitlines()) if n)


def _created_epoch(s):
    m = re.fullmatch(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.\d+)?Z", s or "")
    if not m:
        return None
    return float(calendar.timegm(tuple(int(x) for x in m.groups())))


def prune(label: str, older_than_s: float, block=None, now=None, exclude=()) -> list:
    """Remove (`docker rm -f`) every container carrying `label` created more than `older_than_s` ago; the daily cleanup
    uses it with TASK_LABEL and the task cap. A container whose creation time cannot be read is left alone. Returns the
    removed names."""
    now = time.time() if now is None else now
    removed = []
    for name in list_by_label(label, block):
        if name in exclude:
            continue  # a live/unknown runner still owns this reservation
        rc, out, _err = _docker(block, ["container", "inspect", "--format", "{{json .Created}}", name], CALL_TIMEOUT_S)
        try:
            created = _created_epoch(json.loads(out.strip())) if rc == 0 else None
        except ValueError:
            created = None
        if created is None or now - created <= older_than_s:
            continue
        rc, _out, _err = _docker(block, ["rm", "-f", name], CALL_TIMEOUT_S)
        if rc == 0:
            removed.append(name)
    return removed
