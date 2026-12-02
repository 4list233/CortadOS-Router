"""Owner hosting control and availability discovery, using execution-host RPC.

The runtime seam is child_tasks (also when executed as __main__ on a remote host).
No copied task-state logic or container-specific policy belongs here.
"""
from concurrent.futures import ThreadPoolExecutor
from cortados_router import exec_hosts, task_admission


def switch(runtime, state="status", host=None):
    if state not in ("on", "off", "status"):
        raise runtime.TaskError("host_switch: state must be on, off or status")
    if host is not None and not isinstance(host, str):
        raise runtime.TaskError("host_switch: host must be a configured host name")
    if state != "status" and not runtime._REMOTE_SERVING and runtime.caller_identity() is not None:
        raise runtime.TaskError("host_switch: only the owner's main session may change hosting")
    if host is None:
        if state != "status":
            raise runtime.TaskError("host_switch: name a host to change its switch")
        names = list(exec_hosts.load().hosts)
        def one(name):
            try:
                return switch(runtime, "status", name)
            except (runtime.TaskError, exec_hosts.HostError, OSError, ValueError):
                return {"host": name, "switch": "unknown", "available": False}
        with ThreadPoolExecutor(max_workers=min(4, len(names))) as pool:
            return {"hosts": list(pool.map(one, names))}
    target = runtime._resolve_host(host)
    if not target.is_local():
        if runtime._REMOTE_SERVING:
            raise runtime.TaskError("host_switch: this executor does not own the requested host")
        row = runtime._remote(target.name, "host_switch", {"state": state}, timeout_s=3)
        clean = task_admission.clean(row)
        if clean is None:
            raise runtime.TaskError("host_switch: invalid host response")
        return {"host": target.name, **clean}
    root = runtime._private_root()
    try:
        if state == "status":
            return task_admission.status(target, root, runtime.TASK_ID_RE, runtime._state)
        return task_admission.switch(target, root, state == "on", runtime.TASK_ID_RE, runtime._state)
    except (OSError, ValueError):
        raise runtime.TaskError("host_switch: hosting state unavailable; no admission is granted") from None


def alternatives(runtime):
    try:
        rows = switch(runtime)["hosts"]
        names = [r["host"] for r in rows if r.get("available") is True]
        return " Available hosts (on with room at this snapshot): " + (", ".join(names) or "none confirmed") + "."
    except (runtime.TaskError, exec_hosts.HostError, OSError, ValueError):
        return " Available hosts: unknown (hosting status unavailable)."
