"""Uniform, host-owned session admission: hosting switch and optional slot cap.

The task records/liveness reader own running state. One lock serializes the owner
switch and admission through launch; no separate slot ledger. Host and container
launches (#138) use this same guard and task-record lifecycle, not a second cap.
"""
from contextlib import contextmanager
import fcntl
import json
import os
import tempfile

CAPABILITY = "host-task-admission"
SWITCH_FILE = "hosting-switch.json"


@contextmanager
def locked(root):
    fd = os.open(os.path.join(root, "host-task-admission.lock"),
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def enabled(target, root):
    try:
        fd = os.open(os.path.join(root, SWITCH_FILE), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return target.hosting_enabled
    with os.fdopen(fd, encoding="utf-8") as f:
        raw = json.loads(f.read(1025))
    if not isinstance(raw, dict) or type(raw.get("on")) is not bool:
        raise ValueError("invalid hosting switch record")
    return raw["on"]


def running_count(root, task_id_re, state):
    running = 0
    for name in os.listdir(root):
        if task_id_re.fullmatch(name):
            try:
                current, _, _ = state(os.path.join(root, name))
            except FileNotFoundError:
                continue  # concurrent pruning of a completed task
            if current == "running":
                running += 1
    return running


def status(target, root, task_id_re, state):
    """Advisory snapshot, not a slot reservation. No remote calls or raw paths."""
    on = enabled(target, root)
    running = running_count(root, task_id_re, state)
    cap = target.max_concurrent_tasks
    return {"host": target.name, "switch": "on" if on else "off",
            "max_concurrent_tasks": cap, "running": running,
            "available": on and (cap is None or running < cap)}


def switch(target, root, on, task_id_re, state):
    """Owner-only caller checked by child_tasks.host_switch. Atomic, persistent."""
    if type(on) is not bool:
        raise ValueError("hosting switch must be boolean")
    with locked(root):
        fd, path = tempfile.mkstemp(prefix=".hosting-switch-", dir=root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"on": on}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(path, os.path.join(root, SWITCH_FILE))
            directory = os.open(root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(path):
                os.unlink(path)
        return status(target, root, task_id_re, state)


@contextmanager
def guard(target, root, requested_id, task_id_re, state, error):
    """Only the executor admits, across processes and aliases, through launch."""
    if not target.is_local():
        yield
        return
    with locked(root):
        # Replays still reach existing idempotency/depth checks, even when off.
        if not (requested_id and os.path.lexists(os.path.join(root, requested_id))):
            on = enabled(target, root)
            cap = target.max_concurrent_tasks
            # An uncapped start does not depend on unrelated historical task records.
            # For a capped host unreadable records still refuse: never invent a free slot.
            running = running_count(root, task_id_re, state) if cap is not None else 0
            reason = ("hosting is off" if not on else
                      f"max_concurrent_tasks={cap} ({running} running)")
            if not on or (cap is not None and running >= cap):
                exc = error(f"start_task refused: execution host '{target.name}': {reason}. "
                            'The Air is the main session host (host: "air"); nothing was redirected or queued.')
                exc.hosting_refused = True
                raise exc
        yield


def clean(row):
    """Metadata boundary for RPC/heartbeat/live: reject malformed or extra data."""
    if not isinstance(row, dict) or row.get("switch") not in ("on", "off"):
        return None
    cap, running, available = row.get("max_concurrent_tasks"), row.get("running"), row.get("available")
    if ((cap is not None and (type(cap) is not int or cap < 1))
            or type(running) is not int or running < 0 or type(available) is not bool):
        return None
    if available != (row["switch"] == "on" and (cap is None or running < cap)):
        return None
    return {"switch": row["switch"], "max_concurrent_tasks": cap, "running": running, "available": available}
