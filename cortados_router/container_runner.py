"""Stage 2 runner adapter, using isolation and request-sized capacity as owners.

No Docker API or slot policy here. Host session admission is task_admission.guard;
the capacity ledger accounts only container memory/CPU/IP. Unknown removal retains
capacity and prevents workspace settlement. All subprocesses use argv, never shell.
"""
import json
import os
import signal
import stat
import subprocess
import time
import urllib.error
import urllib.request

from cortados_router import container_capacity as capacity, exec_hosts, isolation

IMAGE = "cortados-task"
NETWORK = "cortados-tasks"  # PRD §4.4; stage 3 provisions the internal network.

# Per-task provider credential (#195, docs/CONTAINER-CREDENTIALS.md). Paths: provider/clients.py (kept equal by a test).
MINT_PATH = "/v1/cortados/task-credentials"
REVOKE_PATH = "/v1/cortados/task-credentials/revoke"
CREDENTIAL_SLACK_S = 600          # beyond max_s + grace: the runner revokes at the end; expiry is the backstop
CREDENTIAL_MAX_TTL_S = 6 * 3600 + 600   # clients.TASK_CREDENTIAL_MAX_TTL_S
CREDENTIAL_TIMEOUT_S = 10.0
CREDENTIAL_UNAVAILABLE = "credential_unavailable"
OWNER_TOKEN_EXPOSED = "owner_token_exposed"
_MAX_ANSWER = 65536


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kw):
        return None               # a redirect would carry the owner token elsewhere: an answer, not a hop


_open = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open


def _provider_post(url, token, path, body):
    """POST `body` to the provider with the owner token; the JSON answer, or an exception (never its text logged)."""
    req = urllib.request.Request(url.rstrip("/") + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with _open(req, timeout=CREDENTIAL_TIMEOUT_S) as r:
        if r.status != 200:
            raise OSError(f"provider answered {r.status}")
        raw = r.read(_MAX_ANSWER + 1)
    if len(raw) > _MAX_ANSWER:
        raise OSError("provider answer too large")
    answer = json.loads(raw)
    if not isinstance(answer, dict):
        raise ValueError("provider answer is not an object")
    return answer


def _launch_credential():
    """(provider URL, owner token) from the runner's OWN environment (the launch env session.prepare built), never from
    a file in the task dir, which the container can write."""
    url = (os.environ.get("ANTHROPIC_BASE_URL") or "").strip()
    token = (os.environ.get("ANTHROPIC_AUTH_TOKEN") or "").strip()
    if not url.startswith(("http://", "https://")) or not token:
        raise isolation.IsolationError(CREDENTIAL_UNAVAILABLE, "the runner has no provider URL or launch token")
    return url, token


# The launch headers the provider may bind into the credential (clients.TASK_HEADERS; a test keeps the two equal).
GRANT_HEADERS = ("x-cortados-local", "x-cortados-avoid-model", "x-cortados-session", "x-cortados-project",
                 "x-cortados-device", "x-cortados-task-title", "x-cortados-origin", "x-cortados-reveal",
                 "x-cortados-boundary-hook")


def _grants(argv):
    """What this task was started with, for the credential to carry (the provider trusts none of it from the task's own
    requests): the owner-named pin of the launch argv and the launch headers, from the runner's OWN environment."""
    out, headers = {}, {}
    model = argv[argv.index("--model") + 1] if "--model" in argv else "cortados"
    if model != "cortados":
        out["model"] = model
    for line in (os.environ.get("ANTHROPIC_CUSTOM_HEADERS") or "").splitlines():
        name, _, value = line.partition(":")
        if name.strip().lower() in GRANT_HEADERS and value.strip():
            headers[name.strip().lower()] = value.strip()
    if headers:
        out["headers"] = headers
    return out


def mint(url, owner, task_id, ttl_s, grants=None):
    """A fresh task credential from the provider; IsolationError(CREDENTIAL_UNAVAILABLE) on any failure."""
    try:
        answer = _provider_post(url, owner, MINT_PATH, {"task_id": task_id, "run_id": task_id, "ttl_s": int(ttl_s),
                                                        **(grants or {})})
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise isolation.IsolationError(CREDENTIAL_UNAVAILABLE, f"mint failed: {type(exc).__name__}") from None
    token = answer.get("token")
    if (not isinstance(token, str) or not token.startswith("cxt_") or token == owner
            or any(c in token for c in "\n\r\x00")):
        raise isolation.IsolationError(CREDENTIAL_UNAVAILABLE, "mint answered no task credential")
    return token


def revoke(url, owner, task_id):
    """"revoked" (also: none was live) or "failed" (expiry and the run-ended pass still end it). Never raises."""
    try:
        _provider_post(url, owner, REVOKE_PATH, {"task_id": task_id})
        return "revoked"
    except Exception:
        return "failed"


def _scan_handoff(d, command, env, owners):
    """Refuse (OWNER_TOKEN_EXPOSED) when any launch token occurs in what the container is handed: the docker argv, its
    env, or any regular file under the read-write task dir. Symlinks are not followed (the container sees the link)."""
    owners = [t for t in owners if t]
    if not owners:
        return
    def hit(text):
        return any(t in text for t in owners)
    if any(hit(a) for a in command) or any(hit(k) or hit(v) for k, v in env.items()):
        raise isolation.IsolationError(OWNER_TOKEN_EXPOSED, "a launch token is in the container's argv or env")
    needles = [t.encode("utf-8") for t in owners]
    for top, dirs, names in os.walk(d):
        dirs[:] = [x for x in dirs if not os.path.islink(os.path.join(top, x))]
        for n in names:
            p = os.path.join(top, n)
            try:
                fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
            except OSError:
                continue          # a symlink (ELOOP) or vanished file
            with os.fdopen(fd, "rb") as f:
                if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                    continue
                data = f.read()
            if any(x in data for x in needles):
                raise isolation.IsolationError(OWNER_TOKEN_EXPOSED,
                                               f"a launch token is in {os.path.relpath(p, d)} of the task dir")


def host_for(meta):
    return exec_hosts.load().resolve(meta["host"])


def validate(host, *, chrome=False, connectors=None, delegate=False, cwd=None, stack_req=None):
    """Cheap validation on requester and executor; no daemon calls on a remote host."""
    block = isolation.require_enabled(host)
    if chrome or connectors or delegate:
        raise isolation.IsolationError("container_incompatible", "chrome, connectors and delegate require host isolation")
    if stack_req:
        raise isolation.IsolationError("container_stack_unavailable", "Stack's Linux hooks are stage 4; use host isolation")
    if not host.root or not host.router:
        raise isolation.IsolationError("mount_outside_root", "container host needs root and router paths")
    if cwd:
        isolation._within(isolation._clean(cwd, "cwd"), os.path.join(host.root, "active"), "cwd", strict=False)
    try:
        request = capacity.request_for(block, "claude")
        budget = capacity.budget_for(block)
    except capacity.CapacityError as exc:
        raise isolation.IsolationError(exc.reason, exc.detail) from None
    if request.memory_mib > budget.memory_mib or request.cpus > budget.cpus:
        raise isolation.IsolationError("resources_exceed_host",
            f"request {request.memory_mib} MiB/{request.cpus:g} CPUs; budget {budget.memory_mib} MiB/{budget.cpus:g} CPUs")
    if host.is_local():
        isolation.version(block)
        isolation.image_pins_ok(IMAGE, block)
        isolation.network_ready(block, NETWORK)
    return block


def _meta(d):
    with open(os.path.join(d, "meta.json"), encoding="utf-8") as f:
        return json.load(f)


def _write_meta(d, update):
    # Runner owns this record while holding runner.lock.
    from cortados_router.child_tasks import _write_json
    meta = _meta(d)
    meta.update(update)
    _write_json(os.path.join(d, "meta.json"), meta)
    return meta


def cleanup(d, meta, grace):
    """Stop by name BEFORE release; a missing/down host cannot prove quiescence."""
    try:
        host = host_for(meta)
        block = host.container
        if block is None:
            return {"termination": "error", "released": False}
        name = isolation.container_name(os.path.basename(d))
        outcome = isolation.terminate(name, grace, block)
        confirmed = isolation.exists(name, block) is False
        capacity.release(os.path.dirname(d), os.path.basename(d),
                         container_gone=lambda task_id: confirmed)
        # release() returns False for an already absent reservation too (e.g. a
        # runner killed before admission). That is not an unknown/live container.
        return {"termination": outcome, "released": confirmed}
    except (exec_hosts.HostError, isolation.IsolationError, capacity.CapacityError, OSError, ValueError, KeyError):
        return {"termination": "error", "released": False}


def alive(d, meta):
    try:
        return isolation.exists(isolation.container_name(os.path.basename(d)), host_for(meta).container)
    except (exec_hosts.HostError, isolation.IsolationError, capacity.CapacityError, OSError, ValueError, KeyError):
        return None


def _settings(d, argv, host, credential):
    """Only the per-task provider credential (`credential`, minted for this task) may enter settings, never inherited
    keys: the routed child's ANTHROPIC_AUTH_TOKEN / ANTHROPIC_API_KEY there are the owner token and are replaced.

    The host interpreter path in router hooks is replaced with the image's python3.
    Network relay provisioning and provider URL translation belong to stage 3.
    """
    from cortados_router.child_tasks import _write_json
    path = argv[argv.index("--settings") + 1]
    if os.path.dirname(path) != d:
        raise isolation.IsolationError("mount_outside_root", "settings must be in the task directory")
    with open(path, encoding="utf-8") as f:
        settings = json.load(f)
    env = settings.get("env") or {}
    safe = isolation.container_env(env)
    safe["ANTHROPIC_AUTH_TOKEN"] = safe["ANTHROPIC_API_KEY"] = credential   # never the inherited value (#195)
    settings["env"] = safe
    # Router-generated hook commands quote their interpreter; do not rewrite arbitrary text.
    import shlex
    import sys
    for hooks in (settings.get("hooks") or {}).values():
        for matcher in hooks:
            for hook in matcher.get("hooks", []):
                command = hook.get("command")
                if isinstance(command, str):
                    words = shlex.split(command)
                    if words and words[0] in (sys.executable, os.path.realpath(sys.executable)):
                        words[0] = "/usr/bin/python3"
                        hook["command"] = shlex.join(words)
    _write_json(path, settings)
    return safe


def run(d, spec, flag, holder, stdin, stdout, stderr, result):
    """Called only by the host runner, under runner.lock, after workspace preparation."""
    meta = _meta(d)
    host = host_for(meta)
    block = validate(host)
    tid, root = os.path.basename(d), os.path.dirname(d)
    request = capacity.request_for(block, "claude")
    gone = isolation.container_gone_check(block)
    stopped = lambda: flag["pre"] or flag["term"] or os.path.exists(os.path.join(d, "cancelled"))
    from cortados_router.container_images import expected_label
    record = {"image": IMAGE, "image_pins": expected_label(IMAGE),
              "request": {"key": "claude", "memory_mib": request.memory_mib, "cpus": request.cpus},
              "name": isolation.container_name(tid)}
    _write_meta(d, {"container": record})
    admitted = None
    attempted = False
    proc = None
    issued = None                 # (provider URL, owner token) once a task credential was minted: revoked in finally
    try:
        def queued(ticket):
            _write_meta(d, {"phase": "queued", "queued_s": max(0, time.time() - ticket.enqueued_at)})
        admitted = capacity.wait_admit(root, tid, request, capacity.budget_for(block), block.queue_max_s,
                                       should_stop=stopped, on_progress=queued, container_gone=gone)
        if isinstance(admitted, capacity.Refused):
            result["error"] = admitted.reason
            result["cancelled"] = admitted.reason == "queue_cancelled"
            return
        if stopped():
            result.update(cancelled=True, error="queue_cancelled")
            return
        url, owner = _launch_credential()
        ttl = min(int(spec["max_s"] + spec.get("grace_s", 0)) + CREDENTIAL_SLACK_S, CREDENTIAL_MAX_TTL_S)
        credential = mint(url, owner, tid, ttl, _grants(spec["argv"]))
        issued = (url, owner)
        holder["secrets"] = [credential]    # the runner's log redactor masks it too
        argv = ["claude"] + spec["argv"][1:]  # never the host's absolute CLI path
        settings = _settings(d, argv, host, credential)
        # A fresh, writable task-local HOME; no host home, login, MCP or gh config.
        home = os.path.join(d, "home")
        os.mkdir(home, 0o700)
        env = isolation.container_env({k: v for k, v in os.environ.items()
                                       if k not in settings})
        env.update(HOME=home, CLAUDE_CONFIG_DIR=os.path.join(home, ".claude"),
                   PATH="/opt/cortados/node/bin:/usr/local/bin:/usr/bin:/bin", TMPDIR="/tmp",
                   USER="cortados", LOGNAME="cortados", DISABLE_AUTOUPDATER="1", DISABLE_TELEMETRY="1",
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
        env.pop("ANTHROPIC_CUSTOM_HEADERS", None)  # multiline headers are already in settings
        workspace = os.path.join(host.root, "active", tid)
        ws = spec.get("workspace") or {}
        repo = os.path.join(host.root, "repos", ws["name"]) if ws.get("kind") == "repo" else None
        run_spec = isolation.RunSpec(tid, IMAGE, NETWORK, admitted.ip, request.memory_mib, request.cpus,
                                    spec["cwd"], d, workspace, host.router, root, host.root, argv, repo_dir=repo)
        command = isolation.run_command(block, run_spec)  # validates all mounts before publishing env
        isolation.write_env_file(run_spec.env_file, env)
        from cortados_router.child_tasks import launch_tokens
        _scan_handoff(d, command, env, launch_tokens(os.environ) + [owner])
        record["ip_index"] = admitted.ip_index
        _write_meta(d, {"phase": "running", "container": record})
        if stopped():
            result.update(cancelled=True, error="queue_cancelled")
            return
        attempted = True  # even Popen failure is ambiguous until docker confirms absence
        proc = subprocess.Popen(command, stdin=stdin, stdout=stdout, stderr=stderr,
                                start_new_session=True, env=isolation._cli_env())
        from cortados_router.child_tasks import _log_deliveries
        deliveries, next_delivery = set(), 0.0
        holder["proc"] = proc
        deadline = time.monotonic() + spec["max_s"]  # queue time never spends the execution deadline
        while proc.poll() is None:
            if time.monotonic() >= next_delivery:
                _log_deliveries(d, deliveries)
                next_delivery = time.monotonic() + 1
            if stopped() or time.monotonic() >= deadline:
                result["cancelled"] = stopped()
                if not result["cancelled"]:
                    result.update(timed_out=True, error="container_timeout")
                isolation.terminate(record["name"], spec["grace_s"], block)
                try:
                    proc.wait(timeout=spec["grace_s"] + 1)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                break
            time.sleep(0.1)
        _log_deliveries(d, deliveries)
        state = isolation.inspect(record["name"], block)
        result["exit_code"] = proc.returncode
        result["container"] = {**record, **(state or {})}
        if state and state["oom_killed"]:
            result["error"] = "oom"
    except (isolation.IsolationError, capacity.CapacityError) as exc:
        result["error"] = exc.reason
    finally:
        if issued is not None:
            # Every exit path, before the reclaim: the task's provider access ends with its run (#195).
            result["credential_revoke"] = revoke(issued[0], issued[1], tid)
        if admitted is not None and not isinstance(admitted, capacity.Refused):
            if attempted:
                clean = cleanup(d, meta, spec["grace_s"])
                result["container_cleanup"] = clean
                if not clean["released"]:
                    result["error"] = "container_reclaim_pending"
            else:
                capacity.release(root, tid)  # never called docker run: unconditional release is safe
        if proc is not None and proc.poll() is None:
            # The docker CLI is not the container. Killing it never establishes container absence.
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        try:
            os.unlink(os.path.join(d, isolation.ENV_FILE_NAME))
        except FileNotFoundError:
            pass


def daily(root, max_age_s):
    """Daily label prune then ledger reclaim; disabled hosts still clean old runs."""
    host = exec_hosts.load().local_entry()
    if host is None or host.container is None:
        return {"removed": [], "reclaimed": [], "pending": []}
    snap = capacity.snapshot(root)  # corrupt state refuses before deleting any container
    if not host.container.enabled and not snap["reservations"] and not snap["queue"]:
        return {"removed": [], "reclaimed": [], "pending": []}
    protected = {isolation.container_name(tid) for tid, row in snap["reservations"].items()
                 if row["runner"] != "gone"}
    removed = isolation.prune(isolation.TASK_LABEL, max_age_s, host.container, exclude=protected)
    reclaimed = capacity.reclaim(root, isolation.container_gone_check(host.container))
    return {"removed": removed, **reclaimed}


def init(d, argv):
    """Container PID 1: forward signals and reap adopted children until agent exits."""
    if not argv:
        raise ValueError("container-init needs an agent argv")
    child = None
    pending = []
    def forward(signum, frame):
        if child is None:
            pending.append(signum)
        else:
            try:
                os.killpg(child.pid, signum)
            except ProcessLookupError:
                pass
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, forward)
    with open(os.path.join(d, "prompt.txt"), "rb") as prompt:
        child = subprocess.Popen(argv, stdin=prompt, start_new_session=True)
        for sig in pending:
            forward(sig, None)
        status = None
        while status is None:
            try:
                pid, value = os.waitpid(-1, 0)
            except InterruptedError:
                continue
            if pid == child.pid:
                status = os.waitstatus_to_exitcode(value)
        # Container PID 1 exits only after the agent; Docker ends every remaining namespace process.
        return status if status >= 0 else 128 - status
