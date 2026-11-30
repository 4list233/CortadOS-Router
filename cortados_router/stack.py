"""CortadOS Stack (cstack, repo 4list233/cortados-stack) for child tasks: issue #133, stage 1; docs/STACK.md.

A start_task that names `profile`, `playbook` and `role` runs its child under the Stack: the execution host resolves the
bundle with ITS pinned checkout (`cstack/bin/cstack resolve`), and the child gets the bundle's hooks (merged after the
router's own hooks, never replacing them), its brief (the Stack's SessionStart hook reads the bundle file), its env and
a per-task task file and state dir. A start without them never calls anything here, never reads the config, and its
settings and env are what they were before this module existed (tests/test_stack.py proves it).

Per-host config `~/.config/cortados/stack.json` (the same shape on every host):
    {"pack_home": "<absolute path of a cortados-stack checkout (its top level)>",
     "pack_commit": "<the 40-hex commit that checkout must be at>",
     "pack_node": "<absolute path of the pinned Node >= 22 for the safety-net hook>",
     "mode": "log" | "enforce"}
Every refusal is a StackError with the reason; there is never a fallback to running without the Stack (reason: a task
that asked for the Stack and silently ran without it would look governed and not be).

Stdlib only. Runs one subprocess per start (`git` three times, the resolver once); no network.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys

CONFIG_PATH = "~/.config/cortados/stack.json"
CONFIG_KEYS = ("pack_home", "pack_commit", "pack_node", "mode")
CONFIG_MAX_BYTES = 16 * 1024
MODES = ("log", "enforce")
CLI_REL = os.path.join("cstack", "bin", "cstack")
# Profile, playbook and role ids: the Stack's ids are lower-case words joined by '-' (profiles/*.json, roles.json).
# Checked here only so a value can never be read as a flag by the resolver's argparse; the Stack decides what exists.
NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
GIT_TIMEOUT_S = 20
# Variables that would make `git -C pack_home` look at another repository or index than pack_home's own.
GIT_LOCATION_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE")
RESOLVE_TIMEOUT_S = 60          # the resolver loads and schema-checks the whole Stack: seconds, not minutes
ERROR_CHARS = 800               # a refusal goes into a tool result
BUNDLE_MAX_BYTES = 4 * 1024 * 1024
STACK_DIR = "cstack"            # in the task dir: bundle.json, task.json, state/
# Variables the Stack reads (cstack_env: CSTACK_* and their deprecated PACK_* names, D-15) and cc-safety-net's own.
# Removed from EVERY child's inherited env (reason: a worker started by a Stack-run sub-orchestrator must not inherit its
# parent's role, bundle or state dir: nothing is inherited implicitly, #133). A child that never had a Stack parent has
# none of them, so its env is unchanged.
ENV_PREFIXES = ("CSTACK_", "PACK_", "CC_SAFETY_NET_")
# The names this module mirrors under the deprecated PACK_* spelling (same value, so the Stack's D-15 check sees no
# conflict and prints no deprecation line): the owner's #133 brief names PACK_HOME/NODE/MODE/STATE_DIR, the Stack's
# main reads CSTACK_*; both spellings keep one pinned commit working across the rename.
MIRRORED = ("HOME", "NODE", "MODE", "STATE_DIR", "TASK_FILE", "BUNDLE_FILE")
# Names the ROUTER sets in the child's env (materialize) under both spellings; a bundle setting one is refused, never
# overridden quietly (review of #133 stage 1, finding 3). APPROVAL_KEY_FILE is never set in stage 1 (approval minting is
# #135): a bundle naming it would switch minting on. HOME and NODE are the exception for CSTACK_* only: the real
# resolver echoes both (docs/STACK.md step 5), so they are accepted when they equal this host's own value and refused
# otherwise; the router writes its own value either way.
ROUTER_ENV = ("MODE", "STATE_DIR", "TASK_FILE", "BUNDLE_FILE", "APPROVAL_KEY_FILE", "HOME", "NODE")
ECHOED_ENV = ("CSTACK_HOME", "CSTACK_NODE")
# The only names a bundle's env may set (review of #133 stage 1, round 2: an unchecked env could give the hooks another
# identity than the one requested and recorded, or reach the child's runtime, e.g. NODE_OPTIONS). Taken from what the
# resolver at the pinned commit 4febf1a actually emits: cstack/lib/cstack_bundle.py `_env` sets CSTACK_HOME, _VERSION,
# _PROFILE, _PLAYBOOK, _ROLE, _ALLOWED_OUTWARD, _STOP_GATE_MAX, _STOP_GATE_TIMEOUT and, for a role running the safety
# net, CSTACK_NODE plus the four CC_SAFETY_NET_* below. Each CSTACK_ name is also accepted under its deprecated PACK_
# alias (D-15), except the router-owned ones (ROUTER_ENV keeps its own rule). Anything else refuses the start, naming
# the variable, never its value. A Stack release emitting a new name needs this list extended (deliberately).
STACK_ENV_NAMES = ("HOME", "VERSION", "PROFILE", "PLAYBOOK", "ROLE", "ALLOWED_OUTWARD", "STOP_GATE_MAX",
                   "STOP_GATE_TIMEOUT", "NODE")
SAFETY_NET_ENV = ("CC_SAFETY_NET_HOME", "CC_SAFETY_NET_LEVEL", "CC_SAFETY_NET_PROJECT_TIGHTEN_ONLY",
                  "CC_SAFETY_NET_NO_UPDATE_CHECK")
ALLOWED_BUNDLE_ENV = frozenset(
    [p + n for p in ("CSTACK_", "PACK_") for n in STACK_ENV_NAMES] + list(SAFETY_NET_ENV))
# Identity names: must equal the validated request exactly under either spelling (the resolver at 4febf1a emits no
# overlay variable, so CSTACK_OVERLAY is not allowed at all).
IDENTITY_ENV = ("PROFILE", "PLAYBOOK", "ROLE")
BUNDLE_KEYS = ("cstack_digest", "cstack_version", "profile", "playbook", "role", "brief", "hooks", "env", "unresolved")
# The task-file fields a start may give (#161). The Stack's hooks read exactly these from task.json: the stop gate runs
# `acceptance.command` as the step `task` (cstack/hooks/stop_gate.py; without it every Stop is BLOCKED "step 'task' has
# no command", CORE-05), protect-verifier-specs keeps writes inside `owned_paths` and away from `acceptance_paths`
# (cstack/hooks/protect_verifier_specs.py), and D-12's risk triggers read both path lists.
TASK_FIELDS = ("acceptance", "owned_paths", "acceptance_paths")
# Bounds: one command is a line someone types, not a script (a script belongs in a file the command runs); the record
# goes into meta.json and task_status. A list is joined with ` && ` for the Stack's single `acceptance.command`.
ACCEPTANCE_MAX_CHARS = 4000
ACCEPTANCE_MAX_STEPS = 16
# Characters a LIST element may not hold (each element must stay one pipeline): joined with ` && `, an element with
# `||`, `;`, a background `&` or a `#` comment would change what the other elements mean, e.g. `a && b` then `c || true`
# becomes `a && b && c || true`, which passes when `a` fails, and the Stack's own mask check (stop_gate.py N6) only
# reads the END of the joined line. A compound command is given as ONE string, which reaches the Stack unchanged.
LIST_SEPARATOR_RE = re.compile(r"\|\||;|#|(?<![&>])&(?![&>])")
PATHS_MAX = 64
PATH_MAX_CHARS = 512
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class StackError(Exception):
    pass


def _acceptance(value) -> list | None:
    """`acceptance`: one command (a string) or a list of them, validated; returned as a list (None when not given)."""
    if value in (None, "", []):
        return None if value is None else _fail("acceptance must be a runnable command (or a list of them), not empty")
    many = isinstance(value, list)
    cmds = value if many else [value]
    if not all(isinstance(c, str) for c in cmds):
        _fail("acceptance must be a string (one command) or a list of strings")
    if len(cmds) > ACCEPTANCE_MAX_STEPS:
        _fail(f"acceptance has more than {ACCEPTANCE_MAX_STEPS} commands")
    for c in cmds:
        if not c.strip():
            _fail("acceptance has a blank command (a blank step would pass as a shell no-op)")
        if CONTROL_RE.search(c):
            _fail("acceptance commands are one line each, without control characters (a multi-line script belongs "
                  "in a file the command runs)")
        if many and len(cmds) > 1 and LIST_SEPARATOR_RE.search(c):
            _fail("an acceptance LIST element may not contain ||, ;, a background & or # (joined with && it would "
                  "change what the other commands mean); give a compound command as one string instead")
    cmds = [c.strip() for c in cmds]
    if len(" && ".join(cmds)) > ACCEPTANCE_MAX_CHARS:
        _fail(f"acceptance is longer than {ACCEPTANCE_MAX_CHARS} characters")
    return cmds


def _paths(name: str, value) -> list | None:
    """`owned_paths` / `acceptance_paths`: a non-empty list of repo-relative globs, checked by the Stack's own rules
    (cstack/lib/cstack_paths.py normalize_pattern: no absolute or ~ path, no backslash, no `..` segment) so a pattern the
    hooks would reject is refused at start instead of failing every write closed. Kept as given; the Stack normalizes."""
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        _fail(f"{name} must be a non-empty list of repo-relative paths or globs (omit it for none)")
    if len(value) > PATHS_MAX:
        _fail(f"{name} has more than {PATHS_MAX} entries")
    for p in value:
        if not isinstance(p, str) or not p.strip():
            _fail(f"{name} entries must be non-empty strings")
        if len(p) > PATH_MAX_CHARS or CONTROL_RE.search(p):
            _fail(f"{name} entries are at most {PATH_MAX_CHARS} characters, without control characters")
        if p.startswith(("/", "~")) or re.match(r"^[A-Za-z]:[\\/]", p):
            _fail(f"{name} entries must be repo-relative, not absolute")
        if "\\" in p:
            _fail(f"{name} entries use '/', not a backslash")
        if ".." in p.split("/"):
            _fail(f"{name} entries may not contain a '..' segment")
    return list(value)


def _fail(msg: str):
    raise StackError(msg)


def request(profile=None, playbook=None, role=None, overlay=None, acceptance=None, owned_paths=None,
            acceptance_paths=None) -> dict | None:
    """The validated Stack request of a start, or None when the start names none of it (then nothing else here runs).
    All three of profile, playbook and role are required together: the Stack's resolve takes all three and has no
    default (README "Router contract" 1), so none is invented here. `overlay`: an absolute path of a project overlay
    file on the execution host, optional. `acceptance` / `owned_paths` / `acceptance_paths` (#161): the task file's
    fields (TASK_FIELDS), optional, only with a profile."""
    given = {"profile": profile, "playbook": playbook, "role": role}
    task_given = [k for k, v in (("acceptance", acceptance), ("owned_paths", owned_paths),
                                 ("acceptance_paths", acceptance_paths)) if v is not None]
    if all(v in (None, "") for v in given.values()) and overlay in (None, ""):
        if task_given:
            raise StackError(f"{', '.join(task_given)} go into the CortadOS Stack task file: they need profile, "
                             "playbook and role (a task without the Stack has no task file)")
        return None
    missing = [k for k, v in given.items() if v in (None, "")]
    if missing:
        raise StackError(f"a CortadOS Stack start needs profile, playbook and role together (missing: "
                         f"{', '.join(missing)}); the Stack has no default for any of them")
    for k, v in given.items():
        if not isinstance(v, str) or not NAME_RE.fullmatch(v):
            raise StackError(f"{k} must be a CortadOS Stack id (lower-case letters, digits, '.', '_', '-'; at most 64)")
    if overlay in (None, ""):
        overlay = None
    elif not (isinstance(overlay, str) and os.path.isabs(overlay) and "\n" not in overlay and len(overlay) <= 4096):
        raise StackError("overlay must be the absolute path of a project overlay file on the execution host "
                         "(e.g. <repo>/.cstack/overlay.json)")
    return {**given, "overlay": overlay, "acceptance": _acceptance(acceptance),
            "owned_paths": _paths("owned_paths", owned_paths),
            "acceptance_paths": _paths("acceptance_paths", acceptance_paths)}


def task_contents(task_id: str, goal: str, title, req: dict) -> dict:
    """The Stack's task.json: `id` (approval tokens), `goal` / `title` (D-12's sensitive-content triggers) and, when the
    start gave them, `acceptance` ({"command": ...}: the stop gate's step `task`; a list joined with ` && `, each
    element one pipeline, _acceptance), `owned_paths` and `acceptance_paths`. Nothing else: no field the Stack does not
    read (an outward allowance has no task-file field in the Stack, docs/STACK.md "Outward effects")."""
    task = {"id": task_id, "goal": goal, **({"title": title} if isinstance(title, str) and title else {})}
    if req.get("acceptance"):
        task["acceptance"] = {"command": " && ".join(req["acceptance"])}
    for k in ("owned_paths", "acceptance_paths"):
        if req.get(k):
            task[k] = list(req[k])
    return task


def config_path() -> str:
    return os.path.expanduser(CONFIG_PATH)


def load_config(path: str | None = None) -> dict:
    """The host's stack.json, validated: exactly CONFIG_KEYS, an absolute pack_home directory, a 40-hex pack_commit,
    an absolute executable pack_node, a mode of MODES. It decides which code runs as every Stack hook, so it must be a
    regular file of this user that nobody else can write."""
    path = path or config_path()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise StackError(f"this execution host has no CortadOS Stack config ({path}); a task with a profile is not "
                         "started without it (docs/STACK.md)") from None
    except OSError as exc:
        raise StackError(f"cannot open the CortadOS Stack config {path} ({type(exc).__name__})") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
            raise StackError(f"the CortadOS Stack config {path} must be a regular file of this user, writable by no one "
                             "else (it decides which code runs as the child's hooks)")
        raw = f.read(CONFIG_MAX_BYTES + 1)
    if len(raw) > CONFIG_MAX_BYTES:
        raise StackError(f"the CortadOS Stack config {path} is larger than {CONFIG_MAX_BYTES} bytes")
    try:
        cfg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise StackError(f"the CortadOS Stack config {path} is not valid JSON ({type(exc).__name__})") from None
    if not isinstance(cfg, dict) or sorted(cfg) != sorted(CONFIG_KEYS):
        raise StackError(f"the CortadOS Stack config {path} must hold exactly the keys {', '.join(CONFIG_KEYS)}")
    home, commit, node, mode = (cfg[k] for k in CONFIG_KEYS)
    if not (isinstance(home, str) and os.path.isabs(home) and os.path.isdir(home)):
        raise StackError(f"pack_home in {path} is not an absolute path of an existing directory")
    if not (isinstance(commit, str) and COMMIT_RE.fullmatch(commit)):
        raise StackError(f"pack_commit in {path} must be a full 40-hex commit id (a pinned commit, not a branch)")
    if not (isinstance(node, str) and os.path.isabs(node) and os.path.isfile(node) and os.access(node, os.X_OK)):
        raise StackError(f"pack_node in {path} is not an absolute path of an executable file (the pinned Node >= 22 "
                         "the Stack's safety-net hook runs on)")
    if mode not in MODES:
        raise StackError(f"mode in {path} must be one of {', '.join(MODES)}")
    return {"pack_home": os.path.realpath(home), "pack_commit": commit, "pack_node": node, "mode": mode}


def _git(home: str, *args) -> str:
    env = {k: v for k, v in os.environ.items() if k not in GIT_LOCATION_ENV}   # git -C decides which repository
    try:
        p = subprocess.run(["git", "-C", home, *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_S, env=env,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StackError(f"cannot check the CortadOS Stack checkout {home} with git ({type(exc).__name__})") from None
    if p.returncode != 0:
        raise StackError(f"the CortadOS Stack checkout {home} is not a usable git checkout "
                         f"(git {args[0]}: {p.stderr.strip()[:200]})")
    return p.stdout


def check_checkout(cfg: dict) -> str:
    """pack_home must be a checkout's top level, at exactly pack_commit, with no modified or untracked file (ignored
    files such as the hooks' own __pycache__ are allowed). Returns the resolver's path."""
    home = cfg["pack_home"]
    top = os.path.realpath(_git(home, "rev-parse", "--show-toplevel").strip())
    if top != home:
        raise StackError(f"pack_home {home} is not the top level of its checkout ({top})")
    head = _git(home, "rev-parse", "HEAD").strip()
    if head != cfg["pack_commit"]:
        raise StackError(f"the CortadOS Stack checkout {home} is at {head[:12]}, not the pinned pack_commit "
                         f"{cfg['pack_commit'][:12]}; check out the pinned commit or update pack_commit")
    dirty = _git(home, "status", "--porcelain", "--untracked-files=all")
    if dirty.strip():
        raise StackError(f"the CortadOS Stack checkout {home} has modified or untracked files; the pinned commit must "
                         "be clean (git status there)")
    cli = os.path.join(home, CLI_REL)
    if not os.path.isfile(cli):
        raise StackError(f"the CortadOS Stack checkout {home} has no resolver at {CLI_REL}")
    return cli


def _resolver_error(stderr: str) -> str:
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    errors = [ln for ln in lines if ln.startswith("cstack: error:")]
    text = " ".join(errors) if errors else (lines[-1] if lines else "no message")
    return text[:ERROR_CHARS]


def resolve(cfg: dict, req: dict) -> dict:
    """Run the pinned checkout's `cstack resolve` (README "Router contract") with the host's Node in CSTACK_NODE and
    return its bundle. A non-zero exit is refused with the Stack's own message; a bundle with anything `unresolved` is
    refused too (contract 2: not dispatched while the overlay or host leaves something open)."""
    cli = check_checkout(cfg)
    if req.get("overlay") is not None and not os.path.isfile(req["overlay"]):
        raise StackError(f"overlay {req['overlay']} is not a file on this execution host")
    argv = [sys.executable, "-I", "-B", cli, "resolve", "--profile", req["profile"], "--playbook", req["playbook"],
            "--role", req["role"]] + (["--overlay", req["overlay"]] if req.get("overlay") else [])
    # A small explicit env: nothing of the caller's (no inherited CSTACK_*/PACK_* that could conflict, D-15).
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": os.path.expanduser("~"), "LANG": "C.UTF-8",
           "CSTACK_NODE": cfg["pack_node"], "CSTACK_MODE": cfg["mode"]}
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=RESOLVE_TIMEOUT_S, env=env, cwd=cfg["pack_home"],
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StackError(f"cstack resolve did not run ({type(exc).__name__})") from None
    if p.returncode != 0:
        raise StackError(f"cstack resolve refused {req['profile']}/{req['playbook']}/{req['role']}: "
                         f"{_resolver_error(p.stderr)}")
    if len(p.stdout) > BUNDLE_MAX_BYTES:
        raise StackError("cstack resolve printed more than a bundle")
    try:
        bundle = json.loads(p.stdout)
    except ValueError:
        raise StackError("cstack resolve exited 0 but did not print one JSON bundle") from None
    check_bundle(bundle, req, cfg)
    return bundle


def check_bundle(bundle, req: dict, cfg: dict) -> None:
    if not isinstance(bundle, dict) or any(k not in bundle for k in BUNDLE_KEYS):
        raise StackError(f"cstack resolve's bundle lacks {', '.join(k for k in BUNDLE_KEYS if not isinstance(bundle, dict) or k not in bundle)}")
    for k in ("profile", "playbook", "role"):
        if bundle[k] != req[k]:
            raise StackError(f"cstack resolve answered {k} {bundle[k]!r} for {req[k]!r}")
    if not (isinstance(bundle["cstack_digest"], str) and DIGEST_RE.fullmatch(bundle["cstack_digest"])):
        raise StackError("cstack resolve's bundle has no sha256 cstack_digest")
    if not isinstance(bundle["unresolved"], list):
        raise StackError("cstack resolve's bundle has a malformed `unresolved`")
    if bundle["unresolved"]:
        raise StackError("cstack resolve left " + ", ".join(str(x) for x in bundle["unresolved"])[:ERROR_CHARS]
                         + " unresolved; the task is BLOCKED on the project overlay or this host, not started with a "
                         "guess (cstack README, Router contract 2)")
    env = bundle["env"]
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise StackError("cstack resolve's bundle env must map names to strings")
    owned = sorted(p + n for p in ("CSTACK_", "PACK_") for n in ROUTER_ENV if p + n in env and p + n not in ECHOED_ENV)
    if owned:
        raise StackError("cstack resolve's bundle sets " + ", ".join(owned) + ", which only the router sets (approval "
                         "minting is #135 and never on in stage 1); the start is refused")
    # Names only, never values: a refusal goes into a tool result and the value could be anything.
    unknown = sorted(k for k in env if k not in ALLOWED_BUNDLE_ENV)
    if unknown:
        raise StackError("cstack resolve's bundle env sets " + ", ".join(unknown)[:ERROR_CHARS] + ", not a variable "
                         "the pinned Stack's resolver emits (docs/STACK.md, bundle env allowlist); the start is refused")
    for n in IDENTITY_ENV:
        for name in ("CSTACK_" + n, "PACK_" + n):
            if name in env and env[name] != req[n.lower()]:
                raise StackError(f"cstack resolve's bundle env sets {name} to another {n.lower()} than the one "
                                 f"requested ({req[n.lower()]!r}); the start is refused")
    for name in ("CSTACK_VERSION", "PACK_VERSION"):
        if name in env and env[name] != bundle["cstack_version"]:
            raise StackError(f"cstack resolve's bundle env sets {name} to another version than its cstack_version")
    split = sorted(n for n in STACK_ENV_NAMES
                   if "CSTACK_" + n in env and "PACK_" + n in env and env["CSTACK_" + n] != env["PACK_" + n])
    if split:
        raise StackError("cstack resolve's bundle env sets " + ", ".join("CSTACK_" + n + "/PACK_" + n for n in split)
                         + " to different values (D-15 conflict); the start is refused")
    if env.get("CSTACK_NODE") not in (None, cfg["pack_node"]):
        raise StackError("cstack resolve's bundle names another Node than this host's pack_node")
    if "CSTACK_HOME" in env and os.path.realpath(env["CSTACK_HOME"]) != stack_home(cfg):
        raise StackError("cstack resolve's bundle names another CSTACK_HOME than this host's pinned checkout")
    if not isinstance(bundle["brief"], str) or not bundle["brief"].strip():
        raise StackError("cstack resolve's bundle has no brief")
    hook_events(bundle)
    if "mode" in bundle and bundle["mode"] != cfg["mode"]:
        raise StackError(f"cstack resolve answered mode {bundle['mode']!r}; this host's stack.json says {cfg['mode']!r}")


def stack_home(cfg: dict) -> str:
    """The Stack's home on this host: the pinned checkout's cstack/ (pack_home is already a realpath)."""
    return os.path.realpath(os.path.join(cfg["pack_home"], STACK_DIR))


def hook_events(bundle: dict) -> dict:
    """The bundle's settings fragment ({"hooks": {event: [entry]}}) as {event: [entry]}, shape-checked: every entry a
    dict whose `hooks` are command hooks with a string command."""
    frag = bundle.get("hooks")
    events = frag.get("hooks") if isinstance(frag, dict) else None
    if not isinstance(events, dict):
        raise StackError("cstack resolve's bundle hooks are not a settings fragment ({\"hooks\": {event: [...]}})")
    for event, entries in events.items():
        ok = isinstance(event, str) and isinstance(entries, list) and all(
            isinstance(e, dict) and isinstance(e.get("hooks"), list) and e["hooks"] and all(
                isinstance(h, dict) and h.get("type") == "command" and isinstance(h.get("command"), str)
                for h in e["hooks"]) for e in entries)
        if not ok:
            raise StackError(f"cstack resolve's bundle has a malformed {event!r} hook entry")
    return events


def merge_hooks(ours: dict, theirs: dict) -> dict:
    """The router's hooks with the Stack's ADDED: per event, every one of our entries first and unchanged, then the
    Stack's (Claude Code runs every matching hook of an event and any block wins, so neither side can switch the
    other off). Events only the Stack has are added. Neither input is modified."""
    out = {event: list(entries) for event, entries in ours.items()}
    for event, entries in theirs.items():
        out.setdefault(event, [])
        out[event] = out[event] + [json.loads(json.dumps(e)) for e in entries]
    return out


def strip_env(env: dict) -> dict:
    """`env` without any Stack variable (ENV_PREFIXES): what every child inherits."""
    return {k: v for k, v in env.items() if not k.startswith(ENV_PREFIXES)}


def bundle_sha256(bundle: dict) -> str:
    """sha256 of the canonical bundle (sorted keys, no whitespace): identifies the exact resolved bundle, which
    `cstack_digest` (the Stack's whole tree, the same for every profile) does not."""
    canon = json.dumps(bundle, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _sha256_file(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return "sha256:" + hashlib.sha256(f.read()).hexdigest()
    except OSError as exc:
        raise StackError(f"cannot read overlay {path} ({type(exc).__name__})") from None


def prepare(cfg: dict, req: dict, host_name: str) -> dict:
    """Resolve on this host and return the start's Stack plan: the bundle and the record (what is written to meta.json,
    events, status, list rows and the run export). Nothing is written yet (a refusal leaves no trace)."""
    bundle = resolve(cfg, req)
    record = {"profile": req["profile"], "playbook": req["playbook"], "role": req["role"], "mode": cfg["mode"],
              # pack_digest: the resolver's own digest (cstack_digest covers every Stack file including vendor/)
              "pack_digest": bundle["cstack_digest"], "bundle_sha256": bundle_sha256(bundle),
              "pack_version": bundle.get("cstack_version"), "pack_commit": cfg["pack_commit"], "host": host_name,
              # the resolver does not say whether this pinned commit implements log mode (Stack gap, docs/STACK.md):
              # True only when the bundle itself echoed the mode
              "mode_confirmed": "mode" in bundle}
    if req.get("overlay"):
        record["overlay"] = req["overlay"]
        record["overlay_sha256"] = _sha256_file(req["overlay"])
    for k in TASK_FIELDS:                       # metadata (commands and paths), recorded as given (#161)
        if req.get(k):
            record[k] = list(req[k])
    return {"bundle": bundle, "record": record, "cfg": cfg, "req": req}


def materialize(plan: dict, task_dir: str, task_id: str, title, task_text: str) -> dict:
    """Write the bundle, the task file and the state dir under <task_dir>/cstack (outside every worktree, as the Stack
    asks: its hooks protect them at their real location) and return the env to add to the child's."""
    root = os.path.join(task_dir, STACK_DIR)
    state = os.path.join(root, "state")
    bundle_file, task_file = os.path.join(root, "bundle.json"), os.path.join(root, "task.json")
    # The task file: what the Stack's hooks read (task_contents; acceptance and paths only when the start gave them, #161).
    task = task_contents(task_id, task_text, title, plan.get("req") or {})
    try:
        os.mkdir(root, 0o700)
        os.mkdir(state, 0o700)
        for path, obj in ((bundle_file, plan["bundle"]), (task_file, task)):
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
                json.dump(obj, f, indent=2, sort_keys=True)
                f.write("\n")
    except OSError as exc:
        # A refusal with the reason, not a bare OSError (reason: a child without its bundle or task file would run
        # with hooks that cannot read them; the caller rolls the task dir back).
        raise StackError(f"cannot write the Stack files in the task dir ({type(exc).__name__}: {exc.strerror or exc})"
                         ) from None
    cfg = plan["cfg"]
    env = dict(plan["bundle"]["env"])
    env.update({"CSTACK_HOME": stack_home(cfg),
                "CSTACK_NODE": cfg["pack_node"], "CSTACK_MODE": cfg["mode"], "CSTACK_STATE_DIR": state,
                "CSTACK_TASK_FILE": task_file, "CSTACK_BUNDLE_FILE": bundle_file})
    for name in MIRRORED:
        env["PACK_" + name] = env["CSTACK_" + name]
    # CSTACK_APPROVAL_KEY_FILE is not set: approval minting is #135. Without it the deny-outward hook refuses every
    # outward category that needs a token (D-02); grants without a token still pass.
    return env


# --- a worker's acceptance verdict, read after the task ends (#161 part 2: the router pushes on PASS) ------------------

ACCEPTANCE_FILE = "acceptance.json"     # <task dir>/cstack/state/acceptance.json, written by the Stack's stop gate
ACCEPTANCE_MAX_BYTES = 256 * 1024       # the stop gate records each step's command and exit, never its output
VERDICTS = ("PASS", "FAIL", "BLOCKED")
# The only role whose branch the router pushes: a worker cannot push itself (policy/outward.json grants push to
# integrator/executor only; the worker's safety-net home hard-stops `git push`), so its handback is the router's push.
# Every other role is left exactly as it was (an integrator pushes under its own grant).
PUSH_ROLES = ("worker",)
# The stop gate writes acceptance.json in one go (write_text: truncate and write), which sets its mtime and ctime to
# the same instant. A ctime further than this from the mtime means the file's times or inode were changed after it was
# written (`touch -t`, utime, chmod, a rename into place), so it is not a verdict. An extra refusal only: what PASS
# proves is the commit its `head` names (workspaces.push_task_branch), never a file time (#161 review).
ACCEPTANCE_TIME_SKEW_NS = 1_000_000_000


def acceptance_path(task_dir: str) -> str:
    return os.path.join(task_dir, STACK_DIR, "state", ACCEPTANCE_FILE)


def _open_dir_nofollow(name: str, dir_fd=None) -> int:
    """A directory fd for `name` (relative to dir_fd when given) that is this user's own real directory, never a
    symlink. Raises OSError otherwise."""
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise OSError("not this user's own directory")
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_acceptance(task_dir: str) -> tuple:
    """(verdict, record, reason_code) for the task's stop-gate record.

    verdict is "PASS", "FAIL" or "BLOCKED" when the record is trustworthy (record is then the parsed JSON object, whose
    `head` the push binds to: workspaces.push_task_branch), else (None, None, reason_code): `acceptance_missing`,
    `acceptance_not_regular` (a symlink, directory, FIFO, a file with another link, another owner, or a `cstack` or
    `state` directory that is a symlink or not this user's own: no component under the task dir is followed; the
    chain is opened directory by directory with O_NOFOLLOW, so a parent swapped for a symlink is refused, not
    followed), `acceptance_malformed` (not a JSON object of at most ACCEPTANCE_MAX_BYTES whose `result` is a string),
    `acceptance_touched` (its ctime and mtime differ by more than ACCEPTANCE_TIME_SKEW_NS: an extra refusal only, the
    proof of what was tested is `head`), `acceptance_not_pass` (any other result)."""
    fds = []
    try:
        try:
            fds.append(os.open(task_dir, os.O_RDONLY | os.O_DIRECTORY))
            for name in (STACK_DIR, "state"):
                fds.append(_open_dir_nofollow(name, dir_fd=fds[-1]))
        except FileNotFoundError:
            return None, None, "acceptance_missing"
        except OSError:
            return None, None, "acceptance_not_regular"
        try:
            fd = os.open(ACCEPTANCE_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fds[-1])
        except FileNotFoundError:
            return None, None, "acceptance_missing"
        except OSError:                             # ELOOP: a symlink; anything else unreadable is not a verdict
            return None, None, "acceptance_not_regular"
    finally:
        for d in fds:
            os.close(d)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid():
            return None, None, "acceptance_not_regular"
        if st.st_size > ACCEPTANCE_MAX_BYTES:
            return None, None, "acceptance_malformed"
        raw = os.read(fd, ACCEPTANCE_MAX_BYTES + 1)
    except OSError:
        return None, None, "acceptance_not_regular"
    finally:
        os.close(fd)
    try:
        rec = json.loads(raw.decode("utf-8")) if len(raw) <= ACCEPTANCE_MAX_BYTES else None
    except (UnicodeDecodeError, ValueError):
        rec = None
    if not isinstance(rec, dict) or not isinstance(rec.get("result"), str):
        return None, None, "acceptance_malformed"
    if abs(st.st_ctime_ns - st.st_mtime_ns) > ACCEPTANCE_TIME_SKEW_NS:
        return None, None, "acceptance_touched"
    result = rec["result"]
    if result not in VERDICTS:
        return None, None, "acceptance_not_pass"
    return result, rec, None
