"""Admission of container tasks against an execution host's container budget (container PRD stage 2a; owner decisions
2026-12-01, docs/CONTAINER-PER-TASK.md "Capacity").

No fixed slots. Each task reserves a REQUEST {memory_mib, cpus} (tables/container-requests.json by key, a host may
override a key in its `container.requests`); the container's caps equal the request. The budget is the host block's
`memory_budget_mib` / `cpu_budget` (VM memory less its overhead and the egress proxy's share; VM CPUs x overcommit less
the egress share) and its optional `max_containers`.

The ledger is `<root>/container-capacity.json`, read and written only under an exclusive flock on
`<root>/container-capacity.lock` (`root`: the execution host's tasks root; one ledger per host). It holds
`reservations` {task_id: {memory_mib, cpus, ip_index, runner_pid, runner_start, since, reclaim_pending}} and a FIFO
`queue` of tickets {task_id, seq, request, runner_pid, runner_start, enqueued_at}. Rules:
- strict FIFO: only the oldest live ticket may be admitted; a smaller ticket behind it waits (no backfill);
- admitted when the sums fit the budget, `max_containers` is not reached and an address is free;
- `release` on the end of the task; a queued runner re-polls every second (`wait_admit`), so a freed reservation is
  refilled from the queue within about a second;
- a queued ticket whose runner is gone (no such pid, or the pid now belongs to a process with another start time) is
  dropped under the lock by whoever takes it next;
- a RESERVATION whose runner is gone is NOT freed: its container is a separate process that can outlive the runner.
  It is marked `reclaim_pending` (the time it was marked), stays counted in the budget and keeps its address, and is
  removed only when the injected `container_gone(task_id)` answers True (confirmed gone; part b wires
  isolation.container_gone_check). False (still there) or None (unknown, daemon down) keep it. The cleanup that makes
  it True is the dead runner's recovery or the daily prune (both remove the container by name); the next lock holder
  then reclaims (review B1, fix round 1);
- a request larger than the whole budget is refused at once (RESOURCES_EXCEED_HOST); a wait longer than `queue_max_s`
  ends in QUEUE_TIMEOUT;
- each reservation holds the lowest free address index 10..250 of the host's /24 `subnet` (the task's static --ip);
- every write is a temp file + fsync + rename (+ directory fsync); a ledger that does not parse or validate refuses
  with CAPACITY_LEDGER_CORRUPT and is left exactly as found: nothing guesses what it meant.

Stdlib only. The clock, the runner identity, the liveness check and the sleep are injectable (tests).
"""
from __future__ import annotations

import fcntl
import ipaddress
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from cortados_router import exec_hosts

LEDGER = "container-capacity.json"
LOCK = "container-capacity.lock"
LEDGER_VERSION = 2                      # 2: reservations carry `reclaim_pending` (fix round 1, review B1)
RESERVATION_KEYS = frozenset({"memory_mib", "cpus", "ip_index", "runner_pid", "runner_start", "since",
                              "reclaim_pending"})
REQUESTS_VERSION = 1
REQUESTS_FILE = Path(__file__).resolve().parent.parent / "tables" / "container-requests.json"
LEDGER_MAX_BYTES = 4 * 1024 * 1024      # thousands of entries; a bigger file is not ours
IP_FIRST, IP_LAST = 10, 250             # .1-.9 for the network's own services (.2 is the egress proxy, PRD 4.4)
POLL_S = 1.0                            # owner 2026-12-01: queued runners re-check every second
EPS = 1e-9                              # float sums of CPU shares
TASK_ID_RE = re.compile(r"t\d{14}-[0-9a-f]{8}")
PS = "/bin/ps"
PS_TIMEOUT_S = 5

# Fixed reasons (also collected in cortados_router.isolation.REASONS).
RESOURCES_EXCEED_HOST = "resources_exceed_host"
QUEUE_TIMEOUT = "queue_timeout"
CAPACITY_LEDGER_CORRUPT = "capacity_ledger_corrupt"
QUEUE_CANCELLED = "queue_cancelled"
REQUEST_UNKNOWN = "container_request_unknown"
RECLAIM_PENDING = "container_reclaim_pending"   # this task's own reservation awaits proof its container is gone


class CapacityError(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Request:
    memory_mib: int
    cpus: float


@dataclass(frozen=True)
class Budget:
    memory_mib: int
    cpus: float
    max_containers: "int | None" = None
    subnet: str = "10.77.0.0/24"


@dataclass(frozen=True)
class Admitted:
    task_id: str
    request: Request
    ip_index: int
    ip: str


@dataclass(frozen=True)
class Queued:
    task_id: str
    position: int           # 1 = next to be admitted
    enqueued_at: float


@dataclass(frozen=True)
class Refused:
    reason: str
    detail: str = ""


# ---- requests and budget ----

def load_requests(path=None) -> dict:
    """{key: Request} from tables/container-requests.json (or `path`), validated: version, `requests` an object of
    exactly-shaped entries (exec_hosts.parse_request), nothing else but `_comment`. CapacityError otherwise."""
    path = str(path or REQUESTS_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError, UnicodeError) as exc:
        raise CapacityError(REQUEST_UNKNOWN, f"cannot read {path}: {type(exc).__name__}") from None
    if (not isinstance(raw, dict) or set(raw) - {"_comment"} != {"version", "requests"}
            or raw["version"] != REQUESTS_VERSION or not isinstance(raw["requests"], dict) or not raw["requests"]):
        raise CapacityError(REQUEST_UNKNOWN, f"{path}: expected {{\"version\": {REQUESTS_VERSION}, \"requests\": "
                                             "{<key>: {memory_mib, cpus}}}")
    try:
        return {k: Request(*exec_hosts.parse_request(k, v)) for k, v in raw["requests"].items()}
    except exec_hosts.HostError as exc:
        raise CapacityError(REQUEST_UNKNOWN, f"{path}: {exc}") from None


def _block(host_or_block):
    return getattr(host_or_block, "container", host_or_block)


def request_for(host_or_block, key: str, path=None) -> Request:
    """The request of `key` (e.g. "claude", "claude+stack") on this host: its `container.requests` override, else the
    repo table. CapacityError(REQUEST_UNKNOWN) for a key neither names."""
    block = _block(host_or_block)
    own = getattr(block, "requests", None) or {}
    if key in own:
        return Request(*own[key])
    table = load_requests(path)
    if key not in table:
        raise CapacityError(REQUEST_UNKNOWN, f"no container request named {key!r} (known: {', '.join(sorted(table))})")
    return table[key]


def budget_for(host_or_block) -> Budget:
    """The admission budget of a host's validated container block (exec_hosts.ContainerConfig, or the Host)."""
    b = _block(host_or_block)
    if b is None or b.vm_memory_mib is None or b.vm_cpus is None:
        raise CapacityError(exec_hosts.CONTAINER_DISABLED, "the host has no container budget")
    return Budget(memory_mib=b.memory_budget_mib, cpus=b.cpu_budget, max_containers=b.max_containers, subnet=b.subnet)


# ---- runner liveness ----

def process_start(pid: int):
    """The start time of process `pid` as ps prints it (`lstart`, C locale), or None when there is no such process or
    ps cannot tell. Recorded beside the pid so a reused pid is not mistaken for the runner (1 s resolution)."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        p = subprocess.run([PS, "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                           timeout=PS_TIMEOUT_S, env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = " ".join(p.stdout.split())
    return out if p.returncode == 0 and out else None


RUNNER_LIVE, RUNNER_GONE, RUNNER_UNKNOWN = "live", "gone", "unknown"


def runner_state(pid, start) -> str:
    """"gone" only when the runner is provably gone (no process `pid`, or one with another start time); "live" when
    the pid runs with the recorded start time; "unknown" when it exists but its identity cannot be proven (ps failed,
    or no start was recorded). Diagnostics show unknown apart from live; admission treats both as running."""
    if not isinstance(pid, int) or pid <= 0:
        return RUNNER_GONE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return RUNNER_GONE
    except PermissionError:
        pass                                  # exists, another user's: its start time decides
    now = process_start(pid)
    if now is None:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return RUNNER_GONE
        except PermissionError:
            pass
        return RUNNER_UNKNOWN
    if start is None:
        return RUNNER_UNKNOWN                 # no start recorded (ps failed then): the pid alone cannot prove it
    return RUNNER_LIVE if now == start else RUNNER_GONE


def runner_alive(pid, start) -> bool:
    """False only when the runner is provably gone. Any doubt counts as alive: a wrongly kept entry delays a queue, a
    wrongly reclaimed one over-commits the host. (Even a gone runner's reservation is only marked reclaim_pending: its
    container is a separate process that can outlive it; see _reclaim.)"""
    return runner_state(pid, start) != RUNNER_GONE


def this_runner() -> tuple:
    pid = os.getpid()
    return pid, process_start(pid)


# ---- the ledger ----

def _empty() -> dict:
    return {"version": LEDGER_VERSION, "seq": 0, "reservations": {}, "queue": []}


def _valid_request(r) -> bool:
    return (isinstance(r, dict) and exec_hosts._int(r.get("memory_mib")) and r["memory_mib"] > 0
            and exec_hosts._num(r.get("cpus")) and r["cpus"] > 0)


def _valid(led) -> bool:
    if not isinstance(led, dict) or set(led) != {"version", "seq", "reservations", "queue"}:
        return False
    if led["version"] != LEDGER_VERSION or not exec_hosts._int(led["seq"]) or led["seq"] < 0:
        return False
    res, queue = led["reservations"], led["queue"]
    if not isinstance(res, dict) or not isinstance(queue, list):
        return False
    ips = set()
    for tid, r in res.items():
        if not TASK_ID_RE.fullmatch(tid) or not _valid_request(r):
            return False
        if set(r) != RESERVATION_KEYS:
            return False
        if r["reclaim_pending"] is not None and not exec_hosts._num(r["reclaim_pending"]):
            return False
        if not exec_hosts._int(r["ip_index"]) or not IP_FIRST <= r["ip_index"] <= IP_LAST or r["ip_index"] in ips:
            return False
        ips.add(r["ip_index"])
        if not exec_hosts._int(r["runner_pid"]) or not exec_hosts._num(r["since"]):
            return False
        if r["runner_start"] is not None and not isinstance(r["runner_start"], str):
            return False
    seen = set()
    for t in queue:
        if not isinstance(t, dict) or set(t) != {"task_id", "seq", "request", "runner_pid", "runner_start",
                                                  "enqueued_at"}:
            return False
        if not isinstance(t["task_id"], str) or not TASK_ID_RE.fullmatch(t["task_id"]) or t["task_id"] in seen:
            return False
        seen.add(t["task_id"])
        if not exec_hosts._int(t["seq"]) or not _valid_request(t["request"]) or set(t["request"]) != {"memory_mib",
                                                                                                       "cpus"}:
            return False
        if not exec_hosts._int(t["runner_pid"]) or not exec_hosts._num(t["enqueued_at"]):
            return False
        if t["runner_start"] is not None and not isinstance(t["runner_start"], str):
            return False
    return True


def _read(root: str) -> dict:
    """The ledger (an empty one when the file does not exist); CapacityError(CAPACITY_LEDGER_CORRUPT) otherwise."""
    path = os.path.join(root, LEDGER)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return _empty()
    except OSError as exc:
        raise CapacityError(CAPACITY_LEDGER_CORRUPT, f"cannot open {path}: {type(exc).__name__}") from None
    try:
        data = os.read(fd, LEDGER_MAX_BYTES + 1)
    finally:
        os.close(fd)
    try:
        led = json.loads(data.decode("utf-8")) if len(data) <= LEDGER_MAX_BYTES else None
    except (ValueError, UnicodeError):
        led = None
    if not _valid(led):
        raise CapacityError(CAPACITY_LEDGER_CORRUPT, f"{path} does not parse as the capacity ledger; not guessed: "
                                                     "inspect it, then remove it once no container task runs")
    return led


def _write(root: str, led: dict) -> None:
    path = os.path.join(root, LEDGER)
    tmp = os.path.join(root, f".{LEDGER}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, json.dumps(led, sort_keys=True).encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    dfd = os.open(root, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


class _Locked:
    """The exclusive ledger lock (blocking: every holder only reads, decides and writes a small file)."""

    def __init__(self, root: str):
        self.root = root
        self.fd = None

    def __enter__(self):
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        self.fd = os.open(os.path.join(self.root, LOCK), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        os.close(self.fd)                     # closing releases the lock
        return False


def _unknown(task_id):
    """The default container check: nobody can tell, so nothing is reclaimed (fail-safe)."""
    return None


def _confirmed_gone(container_gone, task_id) -> bool:
    """True only for a literal True from the injected check; False, None, anything else or an exception keep it."""
    try:
        return container_gone(task_id) is True
    except Exception:                         # noqa: BLE001 - a failing check is "unknown", never "gone"
        return False


def _reclaim(led: dict, alive, container_gone, now: float) -> tuple:
    """Under the lock: drop queued tickets whose runner is gone (a ticket has no container); mark every reservation
    whose runner is gone `reclaim_pending` (it stays counted and keeps its address); then remove each pending
    reservation whose container the injected `container_gone(task_id)` positively confirms gone (True).
    Returns (changed, reclaimed task ids, still-pending task ids)."""
    changed = False
    for tid, r in led["reservations"].items():
        if r["reclaim_pending"] is None and not alive(r["runner_pid"], r["runner_start"]):
            r["reclaim_pending"] = now
            changed = True
    reclaimed = [t for t, r in sorted(led["reservations"].items())
                 if r["reclaim_pending"] is not None and _confirmed_gone(container_gone, t)]
    for tid in reclaimed:
        del led["reservations"][tid]
        changed = True
    pending = sorted(t for t, r in led["reservations"].items() if r["reclaim_pending"] is not None)
    keep = [t for t in led["queue"] if alive(t["runner_pid"], t["runner_start"])]
    if len(keep) != len(led["queue"]):
        led["queue"] = keep
        changed = True
    return changed, reclaimed, pending


def _used(led: dict) -> tuple:
    rs = led["reservations"].values()
    return sum(r["memory_mib"] for r in rs), sum(r["cpus"] for r in rs), len(led["reservations"])


def _ip(subnet: str, index: int) -> str:
    return str(ipaddress.IPv4Network(subnet)[index])


def _free_ip(led: dict):
    taken = {r["ip_index"] for r in led["reservations"].values()}
    return next((i for i in range(IP_FIRST, IP_LAST + 1) if i not in taken), None)


def _exceeds(req: Request, budget: Budget) -> bool:
    return req.memory_mib > budget.memory_mib or req.cpus > budget.cpus + EPS


def try_admit(root: str, task_id: str, request: Request, budget: Budget, now=None, runner=None,
              alive=None, container_gone=None):
    """One admission attempt under the ledger lock: Admitted (the reservation exists: also when it already did),
    Queued(position) (a ticket is held for `task_id`; call again to re-check), or Refused(reason) (the ticket, if any,
    is withdrawn). `runner` = (pid, start) recorded for liveness (default: this process); `alive(pid, start)` decides
    whether an entry's runner still runs (default runner_alive). `container_gone(task_id) -> True | False | None`
    decides whether a reclaim_pending reservation's container is confirmed gone (part b:
    isolation.container_gone_check(block)); only True frees it. Default: unknown for every task, nothing reclaimed.
    A task whose own reservation is reclaim_pending is Refused(RECLAIM_PENDING), never admitted twice."""
    if not TASK_ID_RE.fullmatch(str(task_id)):
        raise ValueError(f"not a task id: {task_id!r}")
    now = time.time() if now is None else now
    pid, start = runner if runner is not None else this_runner()
    alive = alive or runner_alive
    container_gone = container_gone or _unknown
    with _Locked(root):
        try:
            led = _read(root)
        except CapacityError as exc:
            return Refused(exc.reason, exc.detail)
        changed, _reclaimed, _pending = _reclaim(led, alive, container_gone, now)
        res = led["reservations"].get(task_id)
        if res is not None:
            if changed:
                _write(root, led)
            if res["reclaim_pending"] is not None:
                return Refused(RECLAIM_PENDING, f"{task_id}'s reservation waits for its container to be confirmed "
                                                "gone")
            return Admitted(task_id, Request(res["memory_mib"], float(res["cpus"])), res["ip_index"],
                            _ip(budget.subnet, res["ip_index"]))
        ticket = next((t for t in led["queue"] if t["task_id"] == task_id), None)
        req = Request(ticket["request"]["memory_mib"], float(ticket["request"]["cpus"])) if ticket else request
        if _exceeds(req, budget):
            if ticket is not None:
                led["queue"].remove(ticket)
                changed = True
            if changed:
                _write(root, led)
            return Refused(RESOURCES_EXCEED_HOST, f"requests {req.memory_mib} MiB / {req.cpus:g} CPUs; this host's "
                                                  f"whole container budget is {budget.memory_mib} MiB / "
                                                  f"{budget.cpus:g} CPUs")
        if ticket is None:
            led["seq"] += 1
            ticket = {"task_id": task_id, "seq": led["seq"], "request": {"memory_mib": req.memory_mib,
                                                                         "cpus": req.cpus},
                      "runner_pid": pid, "runner_start": start, "enqueued_at": now}
            led["queue"].append(ticket)
            changed = True
        led["queue"].sort(key=lambda t: t["seq"])
        position = led["queue"].index(ticket) + 1
        if position == 1:
            mem, cpus, count = _used(led)
            ip = _free_ip(led)
            fits = (mem + req.memory_mib <= budget.memory_mib and cpus + req.cpus <= budget.cpus + EPS
                    and (budget.max_containers is None or count < budget.max_containers) and ip is not None)
            if fits:
                led["queue"].remove(ticket)
                led["reservations"][task_id] = {"memory_mib": req.memory_mib, "cpus": req.cpus, "ip_index": ip,
                                                "runner_pid": ticket["runner_pid"],
                                                "runner_start": ticket["runner_start"], "since": now,
                                                "reclaim_pending": None}
                _write(root, led)
                return Admitted(task_id, req, ip, _ip(budget.subnet, ip))
        if changed:
            _write(root, led)
        return Queued(task_id, position, ticket["enqueued_at"])


def wait_admit(root: str, task_id: str, request: Request, budget: Budget, max_s: float, poll: float = POLL_S,
               on_progress=None, clock=time.time, sleep=time.sleep, runner=None, alive=None, should_stop=None,
               container_gone=None):
    """try_admit every `poll` seconds until Admitted or Refused. Before EVERY attempt `should_stop()` (a cancel) and
    the deadline are checked: a cancel withdraws the ticket with Refused(QUEUE_CANCELLED), and once `max_s` (the
    host's queue_max_s) has passed the ticket is withdrawn with Refused(QUEUE_TIMEOUT), even if capacity has just
    freed. `should_stop()` is checked once more right after an admission: a cancel that raced it releases the new,
    never-launched reservation and answers QUEUE_CANCELLED (the handoff never leaks a reservation). After the
    function returns Admitted the caller owns the reservation: a cancel before its launch must `release` it (it never
    started). `on_progress(Queued)` after each queued attempt (the caller rate-limits its own meta.json writes).
    Never anything but those outcomes; never a host run."""
    t0 = clock()
    runner = runner if runner is not None else this_runner()

    def stopped():
        return should_stop is not None and should_stop()

    while True:
        if stopped():
            release(root, task_id)
            return Refused(QUEUE_CANCELLED, "cancelled while queued")
        if clock() - t0 >= max_s:
            release(root, task_id)
            return Refused(QUEUE_TIMEOUT, f"no container capacity within {max_s:g} s")
        r = try_admit(root, task_id, request, budget, now=clock(), runner=runner, alive=alive,
                      container_gone=container_gone)
        if isinstance(r, Admitted):
            if stopped():
                release(root, task_id)        # admitted, never launched: no container exists, free it at once
                return Refused(QUEUE_CANCELLED, "cancelled as it was admitted; the reservation was released")
            return r
        if not isinstance(r, Queued):
            return r
        if on_progress is not None:
            on_progress(r)
        sleep(poll)


def release(root: str, task_id: str, container_gone=None, now=None) -> bool:
    """Give up `task_id`'s reservation and withdraw its ticket. True when something was removed.
    - Without `container_gone`: the reservation is removed outright. Only for a task whose container NEVER started
      (refused, timed out or cancelled in the queue, cancelled before the launch).
    - With `container_gone` (a task whose container did start): removed only when the check answers True (confirmed
      gone); otherwise the reservation is marked reclaim_pending, stays counted with its address, and the next lock
      holder (any try_admit, or `reclaim`) frees it once the container is confirmed gone. Returns False then.
    CapacityError(CAPACITY_LEDGER_CORRUPT) for a corrupt ledger (left as found)."""
    now = time.time() if now is None else now
    with _Locked(root):
        led = _read(root)
        changed = False
        res = led["reservations"].get(task_id)
        removed = False
        if res is not None:
            if container_gone is None or _confirmed_gone(container_gone, task_id):
                del led["reservations"][task_id]
                removed = changed = True
            elif res["reclaim_pending"] is None:
                res["reclaim_pending"] = now
                changed = True
        before = len(led["queue"])
        led["queue"] = [t for t in led["queue"] if t["task_id"] != task_id]
        if len(led["queue"]) != before:
            removed = changed = True
        if changed:
            _write(root, led)
        return removed


def reclaim(root: str, container_gone, alive=None, now=None) -> dict:
    """One reclaim pass under the lock without admitting anything (the daily prune calls it after removing containers
    by name; any try_admit does the same pass). {"reclaimed": [task ids freed], "pending": [task ids still waiting]}.
    CapacityError(CAPACITY_LEDGER_CORRUPT) for a corrupt ledger."""
    now = time.time() if now is None else now
    with _Locked(root):
        led = _read(root)
        changed, reclaimed, pending = _reclaim(led, alive or runner_alive, container_gone or _unknown, now)
        if changed:
            _write(root, led)
    return {"reclaimed": reclaimed, "pending": pending}


def snapshot(root: str, runner_state=None) -> dict:
    """Read-only view for status and the live view: reservations (each with `runner`: "live" | "unknown" | "gone",
    from `runner_state(pid, start)`, default the module's), the queue in order and the sums in use (reclaim_pending
    reservations included: they still hold their share and address). Reclaims nothing (that needs a write; the next
    try_admit or `reclaim` does it). CapacityError for a corrupt ledger."""
    state = runner_state or globals()["runner_state"]
    with _Locked(root):
        led = _read(root)
    mem, cpus, count = _used(led)
    res = {t: {**r, "runner": state(r["runner_pid"], r["runner_start"])} for t, r in led["reservations"].items()}
    pending = sum(1 for r in led["reservations"].values() if r["reclaim_pending"] is not None)
    return {"reservations": res, "queue": sorted(led["queue"], key=lambda t: t["seq"]),
            "used": {"memory_mib": mem, "cpus": round(cpus, 6), "containers": count, "reclaim_pending": pending}}
