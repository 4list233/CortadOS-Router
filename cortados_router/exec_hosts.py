"""Execution hosts for child tasks: the machine a `start_task` child really runs on.

Owner decision 2026-11-08 (issues #89, #86): every child task runs on the always-on MacBook Air, whichever machine
asks. The MCP server (subagent_mcp.py) may run on the Pro, the Air itself or another machine; this module tells it
which configured host a task belongs to, whether that host is this very machine (then the child is launched locally,
exactly as before) and, if not, how to reach it: one `ssh` call running the SAME module on the other side
(`python3 cortados_router/child_tasks.py --remote`), JSON request on stdin, JSON reply on stdout.

Configuration: ~/.config/cortados/exec-hosts.json (CORTADOS_EXEC_HOSTS_FILE overrides the path), shaped like
tables/exec-hosts.example.json (pro, air and studio entries). The same file is installed on every machine; each one
recognises its own entry by `hostnames` (this repository never ships it as live config: see tables/*.example.json).
Without it start_task refuses with the path to create, it never quietly runs the child on the requesting machine.

`host: "here"` (or "local"), 2026-11-13: run on the machine whose server received the call, i.e. the entry whose
`hostnames` name it; no such entry is an error, never a fallback to another host. An entry with no `ssh` but with
`hostnames` is reachable only from the machine it names (the Pro: no machine ssh-es into the laptop); from anywhere
else it is refused, not run locally under another machine's name.

Stdlib only. Tests replace TRANSPORT; nothing here opens SSH in tests.
"""
from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import shlex
import socket
import subprocess
from pathlib import Path

CONFIG_FILE = "~/.config/cortados/exec-hosts.json"
EXAMPLE_FILE = Path(__file__).resolve().parent.parent / "tables" / "exec-hosts.example.json"
REMOTE_SCRIPT = "cortados_router/child_tasks.py"     # relative to the host's `router` checkout
PROTOCOL = 1                        # bumped when the request/reply shape changes; both checkouts must agree
# A host name is a config key, a stub-file value and part of every message, so it is kept to a short lowercase slug.
HOST_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")
# The hosts sit on the tailnet: a connection not made in 10 s is a host that is down or unreachable, not a slow one.
SSH_CONNECT_TIMEOUT_S = 10
# start/status/list/cancel are small JSON exchanges (no clone, no wait): the MCP client gives the whole call 60 s
# (child_tasks.CLIENT_REQUEST_TIMEOUT_S), so a remote call that has not answered in 30 s is reported, not waited on.
SSH_RPC_TIMEOUT_S = 30
STDERR_TAIL = 400                   # of ssh's stderr shown in an error: enough for the cause, not a transcript
LOCAL_SENTINEL = "local"            # a host entry with no `ssh` runs children on the machine that runs the server
# start_task's `host` aliases for "the machine this server runs on" (the entry whose hostnames name it). A configured
# entry with one of these names is that entry (it must then have no ssh: the name promises this machine).
HERE_ALIASES = ("here", "local")


class HostError(Exception):
    """Configuration or protocol problem; the message is safe to show the caller (no secrets are ever in it)."""


class HostUnreachable(HostError):
    """The host did not answer: ssh could not connect, timed out, or the remote command produced no reply.
    `ambiguous` is True when the request may have reached the host and run there (a timeout once the session was up,
    or a remote command that ran but left no reply): a `start` may then have launched a child nobody heard about.
    False only when ssh itself could not be run. Every exit 255 is ambiguous (review r3, P1): ssh's stderr is not proof
    of non-delivery (a remote command can launch the child, then exit 255 with a diagnostic of an ancillary
    connection), so no stderr text ever makes a start "never delivered"."""

    def __init__(self, msg: str, ambiguous: bool = False):
        super().__init__(msg)
        self.ambiguous = ambiguous


# ---- The container block (container PRD stage 2a, docs/CONTAINER-PER-TASK.md) ----
# Optional per host; absent or `"enabled": false` (the default) means every container launch is refused with
# CONTAINER_DISABLED. Owner decisions 2026-12-01: off by default; capacity is a per-task REQUEST {memory_mib, cpus}
# admitted against a budget (cortados_router/container_capacity.py), no fixed slots.
ISOLATION_KINDS = ("host", "container")
CONTAINER_DISABLED = "container_disabled"
CONTAINER_CONFIG_INVALID = "container_config_invalid"
CONTAINER_RUNTIMES = ("docker-desktop", "colima", "engine", "engine-wsl2")   # labels; the docker CLI contract is one
REQUEST_KEY_RE = re.compile(r"[a-z][a-z0-9+_-]{0,31}")
HOST_ALIAS_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
# Bounds (ENG-10: every limit has a reason): a request below 64 MiB cannot start Node; above 64 GiB / 64 CPUs is no VM
# these hosts can give. A queue wait over 6 h outlives every task cap (the sub-orchestrator's is 6 h).
REQUEST_MEMORY_MIB = (64, 65536)
REQUEST_CPUS = (0.05, 64.0)
QUEUE_MAX_S_LIMIT = 6 * 3600
CPU_OVERCOMMIT_LIMIT = 8.0
# A VM no host here can give (1 TiB / 256 CPUs) is a typo, not a size; the VM's own overheads cannot exceed 64 GiB.
VM_MEMORY_MIB_LIMIT = 1024 * 1024
VM_CPUS_LIMIT = 256
OVERHEAD_MIB_LIMIT = 65536
MAX_CONTAINERS_LIMIT = 241   # the address pool .10-.250 (container_capacity.IP_FIRST..IP_LAST): one address each
EGRESS_CPUS = 0.25          # the egress proxy's CPU share (stage 3), held back from the budget now


def _num(v) -> bool:
    """A JSON number that is a real, finite value (not a bool, not NaN or ±Infinity, which json.loads accepts)."""
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return True
    return isinstance(v, float) and math.isfinite(v)


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def parse_request(key, obj) -> tuple:
    """(memory_mib, cpus) of one request entry {"memory_mib": int, "cpus": number}; HostError naming the key otherwise.
    Shared by the host's `container.requests` and tables/container-requests.json (container_capacity.load_requests)."""
    if not isinstance(key, str) or not REQUEST_KEY_RE.fullmatch(key):
        raise HostError(f"request key {key!r} must match {REQUEST_KEY_RE.pattern}")
    if not isinstance(obj, dict) or set(obj) != {"memory_mib", "cpus"}:
        raise HostError(f"request {key!r} must be exactly {{\"memory_mib\": <int>, \"cpus\": <number>}}")
    mem, cpus = obj["memory_mib"], obj["cpus"]
    if not _int(mem) or not REQUEST_MEMORY_MIB[0] <= mem <= REQUEST_MEMORY_MIB[1]:
        raise HostError(f"request {key!r}: memory_mib must be an integer in {REQUEST_MEMORY_MIB[0]}..{REQUEST_MEMORY_MIB[1]}")
    if not _num(cpus) or not REQUEST_CPUS[0] <= cpus <= REQUEST_CPUS[1]:
        raise HostError(f"request {key!r}: cpus must be a number in {REQUEST_CPUS[0]}..{REQUEST_CPUS[1]}")
    return mem, float(cpus)


class ContainerConfig:
    """A host's validated `container` block. Every field is checked; any unknown key or wrong type raises HostError
    (Host turns it into CONTAINER_CONFIG_INVALID: containers off, host tasks unaffected)."""

    FIELDS = ("enabled", "runtime", "docker", "vm_memory_mib", "vm_cpus", "vm_overhead_mib", "egress_reserve_mib",
              "cpu_overcommit", "max_containers", "queue_max_s", "subnet", "host_alias", "requests")
    REQUIRED_WHEN_ENABLED = ("runtime", "docker", "vm_memory_mib", "vm_cpus")
    NULLABLE = ("max_containers",)            # null = no count cap, the same as leaving it out

    def __init__(self, cfg):
        if not isinstance(cfg, dict):
            raise HostError("container must be an object")
        unknown = sorted(set(cfg) - set(self.FIELDS) - {"_comment"})
        if unknown:
            raise HostError(f"container: unknown field(s) {', '.join(unknown)}; known: {', '.join(self.FIELDS)}")
        # An absent key takes its default; an explicit null is a value, and only NULLABLE fields accept it (review B2:
        # a null reaching float()/arithmetic would escape as TypeError and break the whole host's loading).
        nulls = sorted(k for k in self.FIELDS if k in cfg and cfg[k] is None and k not in self.NULLABLE)
        if nulls:
            raise HostError(f"container: {', '.join(nulls)} cannot be null (leave a field out for its default)")
        self.enabled = cfg.get("enabled", False)
        if not isinstance(self.enabled, bool):
            raise HostError("container.enabled must be true or false")
        if self.enabled:
            missing = [k for k in self.REQUIRED_WHEN_ENABLED if k not in cfg]
            if missing:
                raise HostError(f"container: an enabled block needs {', '.join(missing)}")
        self.runtime = cfg.get("runtime")
        if self.runtime is not None and self.runtime not in CONTAINER_RUNTIMES:
            raise HostError(f"container.runtime must be one of {', '.join(CONTAINER_RUNTIMES)}")
        self.docker = cfg.get("docker")
        if self.docker is not None and not (isinstance(self.docker, str) and os.path.isabs(self.docker)
                                            and os.path.normpath(self.docker) == self.docker):
            raise HostError("container.docker must be an absolute, normalised path")
        self.vm_memory_mib = self._get(cfg, "vm_memory_mib", None, _int, 1, VM_MEMORY_MIB_LIMIT)
        self.vm_cpus = self._get(cfg, "vm_cpus", None, _num, 0, VM_CPUS_LIMIT, strict=True)
        self.vm_overhead_mib = self._get(cfg, "vm_overhead_mib", 512, _int, 0, OVERHEAD_MIB_LIMIT)
        self.egress_reserve_mib = self._get(cfg, "egress_reserve_mib", 128, _int, 0, OVERHEAD_MIB_LIMIT)
        self.cpu_overcommit = float(self._get(cfg, "cpu_overcommit", 1.0, _num, 0, CPU_OVERCOMMIT_LIMIT, strict=True))
        self.max_containers = self._get(cfg, "max_containers", None, _int, 1, MAX_CONTAINERS_LIMIT)
        self.queue_max_s = self._get(cfg, "queue_max_s", 3600, _num, 0, QUEUE_MAX_S_LIMIT, strict=True)
        self.subnet = cfg.get("subnet", "10.77.0.0/24")
        try:
            net = ipaddress.IPv4Network(self.subnet, strict=True) if isinstance(self.subnet, str) else None
        except ValueError:
            net = None
        if net is None or net.prefixlen != 24 or not net.is_private:
            raise HostError("container.subnet must be a private IPv4 /24 network such as 10.77.0.0/24")
        self.host_alias = cfg.get("host_alias", "host.docker.internal")
        if not isinstance(self.host_alias, str) or not HOST_ALIAS_RE.fullmatch(self.host_alias):
            raise HostError("container.host_alias must be a host name")
        reqs = cfg.get("requests", {})
        if not isinstance(reqs, dict):
            raise HostError("container.requests must be an object {<key>: {memory_mib, cpus}}")
        self.requests = {k: parse_request(k, v) for k, v in reqs.items()}
        if self.vm_memory_mib is not None and self.memory_budget_mib <= 0:
            raise HostError("container: vm_memory_mib leaves no memory after vm_overhead_mib and egress_reserve_mib")
        if self.vm_cpus is not None and self.cpu_budget <= 0:
            raise HostError(f"container: vm_cpus x cpu_overcommit leaves no CPU after the egress share {EGRESS_CPUS}")

    @staticmethod
    def _get(cfg, key, default, check, minimum, maximum, strict=False):
        """The field's value: `default` when absent (None only where the field has no default or is NULLABLE: the
        constructor refused every other explicit null already); otherwise a finite number of the right kind in
        (minimum, maximum] (strict) or [minimum, maximum], else HostError."""
        if key not in cfg:
            return default
        v = cfg[key]
        if v is None:
            return None                       # only NULLABLE fields get here
        if not check(v) or (v <= minimum if strict else v < minimum) or v > maximum:
            raise HostError(f"container.{key} must be a {'number' if check is _num else 'whole number'} in "
                            f"{'(' if strict else '['}{minimum:g}, {maximum:g}]")
        return v

    @property
    def memory_budget_mib(self) -> int:
        """What container requests may reserve: the VM's memory less its own overhead and the egress proxy's share."""
        return self.vm_memory_mib - self.vm_overhead_mib - self.egress_reserve_mib

    @property
    def cpu_budget(self) -> float:
        return round(self.vm_cpus * self.cpu_overcommit - EGRESS_CPUS, 6)


def short_hostname() -> str:
    return socket.gethostname().split(".")[0].lower()


class Host:
    """One configured execution host (validated on load so a bad entry fails at start_task with a clear message)."""

    FIELDS = ("ssh", "hostnames", "root", "router", "python", "claude", "path", "gui", "provider_url", "container",
              "isolation_default", "max_concurrent_tasks", "hosting_enabled")

    def __init__(self, name: str, cfg: dict):
        if not isinstance(name, str) or not HOST_NAME_RE.fullmatch(name):
            raise HostError(f"exec host name {name!r} must match {HOST_NAME_RE.pattern} (a short lowercase slug)")
        if not isinstance(cfg, dict):
            raise HostError(f"exec host {name!r}: the entry must be an object")
        unknown = sorted(set(cfg) - set(self.FIELDS) - {"_comment"})
        if unknown:
            raise HostError(f"exec host {name!r}: unknown field(s) {', '.join(unknown)}; known: {', '.join(self.FIELDS)}")
        self.hosting_enabled = cfg.get("hosting_enabled", True)
        if type(self.hosting_enabled) is not bool:
            raise HostError(f"exec host {name!r}: hosting_enabled must be true or false")
        self.max_concurrent_tasks = cfg.get("max_concurrent_tasks")
        if self.max_concurrent_tasks is not None and (type(self.max_concurrent_tasks) is not int
                                                     or self.max_concurrent_tasks < 1):
            raise HostError(f"exec host {name!r}: max_concurrent_tasks must be a positive integer or null (uncapped)")
        self.name = name
        self.ssh = self._opt_str(cfg, "ssh")
        hn = cfg.get("hostnames", [])
        if not isinstance(hn, list) or not all(isinstance(h, str) and h.strip() for h in hn):
            raise HostError(f"exec host {name!r}: hostnames must be a list of short host names")
        self.hostnames = [h.strip().split(".")[0].lower() for h in hn]
        self.root = self._opt_path(cfg, "root")
        self.router = self._opt_path(cfg, "router")
        self.python = self._opt_str(cfg, "python") or "python3"
        self.claude = self._opt_path(cfg, "claude")
        self.path = self._opt_str(cfg, "path")
        self.gui = cfg.get("gui", False)
        if not isinstance(self.gui, bool):
            raise HostError(f"exec host {name!r}: gui must be true or false")
        self.provider_url = self._opt_str(cfg, "provider_url")
        if self.provider_url and not self.provider_url.startswith(("http://", "https://")):
            raise HostError(f"exec host {name!r}: provider_url must be an http:// or https:// URL")
        if self.ssh and not self.router:
            # The remote side runs this repository's own code; without its checkout path there is no command to run.
            raise HostError(f"exec host {name!r}: an ssh host needs `router`, the absolute path of its cortados-router "
                            "checkout")
        if self.ssh and (self.ssh.startswith("-") or any(c.isspace() for c in self.ssh)):
            raise HostError(f"exec host {name!r}: ssh must be a destination (an ssh_config alias or user@host), not options")
        if self.ssh and name in HERE_ALIASES:
            raise HostError(f"exec host {name!r}: {', '.join(repr(a) for a in HERE_ALIASES)} mean this machine, so an "
                            "entry with that name cannot have an ssh destination; give it another name")
        self.isolation_default = cfg.get("isolation_default", "host")
        if self.isolation_default not in ISOLATION_KINDS:
            raise HostError(f"exec host {name!r}: isolation_default must be one of {', '.join(ISOLATION_KINDS)}")
        # The container block never fails the host (its host tasks run as before): a bad block only turns containers
        # off, with a fixed reason (container_refusal) and a message naming the field (container_error, no secrets).
        self.container = None
        self.container_error = None
        if "container" in cfg:
            try:
                self.container = ContainerConfig(cfg["container"])
            except HostError as exc:
                self.container_error = f"exec host {name!r}: {exc}"
            except (TypeError, ValueError, ArithmeticError) as exc:
                # ContainerConfig turns every malformed value into HostError itself (review B2); this is the backstop
                # that keeps an unforeseen one from failing the host's loading. Containers stay off either way.
                self.container_error = f"exec host {name!r}: container block malformed ({type(exc).__name__})"

    def container_refusal(self):
        """None when this host may launch container tasks; otherwise the fixed reason every container launch is refused
        with: CONTAINER_CONFIG_INVALID for a block that did not validate, CONTAINER_DISABLED for no block or
        `enabled: false` (the default: owner decision 2026-12-01, nothing flips it but the owner's edit)."""
        if self.container_error is not None:
            return CONTAINER_CONFIG_INVALID
        if self.container is None or not self.container.enabled:
            return CONTAINER_DISABLED
        return None

    def default_isolation(self) -> str:
        """The isolation a start without one gets: `isolation_default`, but "host" while containers are refused here
        (owner 2026-12-01: while the switch is off isolation_default stays host)."""
        if self.isolation_default == "container" and self.container_refusal() is None:
            return "container"
        return "host"

    @staticmethod
    def _opt_str(cfg, key):
        v = cfg.get(key)
        if v is None:
            return None
        if not isinstance(v, str) or not v.strip():
            raise HostError(f"exec host field {key!r} must be a non-empty string")
        return v.strip()

    @classmethod
    def _opt_path(cls, cfg, key):
        v = cls._opt_str(cfg, key)
        if v is not None and not os.path.isabs(v):
            raise HostError(f"exec host field {key!r} must be an absolute path (got {v!r})")
        return v

    def is_local(self) -> bool:
        """This machine: an entry whose hostnames name this machine, or one with neither ssh nor hostnames. An ssh-less
        entry naming OTHER machines is not this one (a shared file's Pro entry, read on the Air)."""
        if short_hostname() in self.hostnames:
            return True
        return not self.ssh and not self.hostnames

    def describe(self) -> str:
        if self.ssh:
            return f"'{self.name}' (ssh {self.ssh})"
        return f"'{self.name}'" + (" (this machine)" if self.is_local() else f" ({', '.join(self.hostnames)}, no ssh)")

    def remote_command(self) -> str:
        """The command ssh runs on the host: this repository's module in --remote mode, from the host's checkout."""
        return f"{shlex.quote(self.python)} -B {shlex.quote(os.path.join(self.router, REMOTE_SCRIPT))} --remote"


class Hosts:
    def __init__(self, default: str, hosts: dict):
        self.default = default
        self.hosts = hosts

    def resolve(self, name=None, env=None) -> Host:
        """The host for a start_task call: `name` if given, else CORTADOS_EXEC_HOST, else the file's default. "here" /
        "local" (unless an entry has that name) is the entry naming this machine. A host this machine cannot reach (no
        ssh, and its hostnames name another machine) is refused here, before anything runs."""
        env = os.environ if env is None else env
        chosen = name if name not in (None, "") else (env.get("CORTADOS_EXEC_HOST") or self.default)
        if isinstance(chosen, str) and chosen in self.hosts:
            host = self.hosts[chosen]
        elif chosen in HERE_ALIASES:
            host = self.local_entry()
            if host is None:
                raise HostError(f"host {chosen!r} means this machine ({short_hostname()}), but no entry in "
                                f"{config_path(env)} names it in `hostnames` (configured: "
                                f"{', '.join(sorted(self.hosts))}); add this machine's entry (scripts/install_exec_host.sh "
                                "prints it) or name another host. Nothing runs elsewhere instead.")
        else:
            raise HostError(f"unknown execution host {chosen!r}; configured: {', '.join(sorted(self.hosts))}, or "
                            f"'here' for this machine (see {config_path(env)})")
        if not host.ssh and not host.is_local():
            raise HostError(f"execution host {host.describe()} has no ssh destination and is not this machine "
                            f"({short_hostname()}): start the task on {', '.join(host.hostnames)} itself (host 'here' "
                            "there), or give the entry an ssh destination this machine can reach")
        return host

    def local_entry(self):
        """The entry naming this machine in `hostnames` (ssh or not), else an entry with neither ssh nor hostnames;
        None when there is none. Never an entry that names other machines."""
        me = short_hostname()
        for h in self.hosts.values():
            if me in h.hostnames:
                return h
        for h in self.hosts.values():
            if not h.ssh and not h.hostnames:
                return h
        return None


def config_path(env=None) -> str:
    env = os.environ if env is None else env
    p = env.get("CORTADOS_EXEC_HOSTS_FILE") or CONFIG_FILE
    if p.startswith("~/"):
        p = os.path.join(env.get("HOME") or os.path.expanduser("~"), p[2:])
    return p


def load(path=None, env=None) -> Hosts:
    path = path or config_path(env)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        raise HostError(f"no execution hosts are configured: create {path} (copy {EXAMPLE_FILE}, which holds the pro, air "
                        "and studio entries) or set CORTADOS_EXEC_HOSTS_FILE. Child tasks run on the configured host, never "
                        "silently on this machine.") from None
    except (OSError, ValueError, UnicodeError) as exc:
        raise HostError(f"cannot read the execution hosts file {path}: {type(exc).__name__}") from None
    if not isinstance(raw, dict) or not isinstance(raw.get("hosts"), dict) or not raw["hosts"]:
        raise HostError(f"{path}: expected {{\"default\": <name>, \"hosts\": {{<name>: {{...}}}}}} with at least one host")
    hosts = {name: Host(name, cfg) for name, cfg in raw["hosts"].items()}
    default = raw.get("default")
    if default not in hosts:
        raise HostError(f"{path}: `default` must name one of the hosts ({', '.join(sorted(hosts))}), got {default!r}")
    return Hosts(default, hosts)


def ssh_argv(host: Host) -> list:
    """BatchMode: never prompt (no one is there); StrictHostKeyChecking=yes: an unknown or changed key is a refusal, not
    a prompt, as cortados_router.local_resources does for its sampling hosts."""
    return ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT_S}",
            "-o", "StrictHostKeyChecking=yes", "--", host.ssh, host.remote_command()]


def run_ssh(argv: list, stdin: bytes, timeout_s: float):
    """(returncode, stdout, stderr) of one ssh invocation; the TRANSPORT tests replace."""
    p = subprocess.run(argv, input=stdin, capture_output=True, timeout=timeout_s)
    return p.returncode, p.stdout, p.stderr


TRANSPORT = run_ssh


def _tail(b: bytes) -> str:
    return b.decode("utf-8", "replace").strip()[-STDERR_TAIL:]


def call(host: Host, op: str, args: dict, timeout_s: float = SSH_RPC_TIMEOUT_S, transport=None):
    """Run one child-task operation on `host` and return its result. HostUnreachable when the host does not answer;
    HostError for a protocol or remote-side error (the remote's TaskError text). Nothing is retried elsewhere."""
    if host.is_local():
        raise HostError(f"exec host {host.describe()} is this machine; nothing to call over ssh")
    if not host.ssh:
        raise HostError(f"exec host {host.describe()} has no ssh destination: it cannot be reached from this machine")
    transport = transport or TRANSPORT
    req = json.dumps({"v": PROTOCOL, "op": op, "host": host.name, "args": args}).encode("utf-8")
    try:
        rc, out, err = transport(ssh_argv(host), req, timeout_s)
    except subprocess.TimeoutExpired:
        # Ambiguous: ssh gives up connecting after SSH_CONNECT_TIMEOUT_S (exit 255, below), well inside timeout_s, so a
        # timeout here means the session was up and the request was sent; the host may have acted on it.
        raise HostUnreachable(f"execution host {host.describe()} did not answer {op} within {timeout_s:g} s",
                              ambiguous=True) from None
    except OSError as exc:
        raise HostUnreachable(f"cannot run ssh for execution host {host.describe()}: {type(exc).__name__}: {exc}") from None
    if rc == 255:
        # ssh's exit status for ITS OWN failures, before the session or after it (an established connection dropped
        # while the remote command ran, or the remote command exited 255 itself): the host may have acted. Always
        # ambiguous (review r3, P1: stderr text is not proof); the requester reconciles by id with the host.
        raise HostUnreachable(f"execution host {host.describe()} is unreachable: {_tail(err) or 'ssh exited 255'}",
                              ambiguous=True)
    text = out.decode("utf-8", "replace").strip()
    line = text.rsplit("\n", 1)[-1] if text else ""    # the reply is the last line (a login banner may precede it)
    try:
        reply = json.loads(line) if line else None
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        # Ambiguous: the remote command ran (ssh did not exit 255) and may have acted before failing to reply.
        raise HostUnreachable(f"execution host {host.describe()} returned no reply to {op} (exit {rc}): "
                              f"{_tail(err) or _tail(out) or 'no output'}", ambiguous=True)
    if reply.get("v") != PROTOCOL:
        err = HostError(f"execution host {host.describe()} runs a cortados-router checkout speaking protocol "
                        f"{reply.get('v')!r}, this one speaks {PROTOCOL}: update the checkout there ({host.router})")
        err.protocol = True                 # child_tasks drops its capability cache for this host
        raise err
    if not reply.get("ok"):
        err = HostError(str(reply.get("error") or f"{op} failed on {host.describe()} without a reason"))
        failure = reply.get("failure")
        if isinstance(failure, dict):
            # An unexpected exception on the host, classified there ({"type", "launched", "task_id"}): the caller
            # rebuilds the guidance from it. `ambiguous` as for HostUnreachable: the operation may have taken effect.
            err.failure = failure
            err.ambiguous = failure.get("launched") in ("maybe", "yes")
        raise err
    return reply.get("result")
