"""Spend caps per CortadOS Stack profile (#137, docs/COST-CONTROLS.md). Off unless tables/spend-caps.json enables them;
while off nothing is refused, slowed or stopped, and everything below applies only when they are on.

SPEND is the $-eq of the tokens the provider recorded for a task's routed conversations (router.db `routes`, joined on
the task's run id; provider/spend.py serves it, priced as standard_usage.eq_usd). Never the CLI's own cost estimate:
that prices the model Claude Code thinks it talks to. ITEM spend is the task plus the workers it started; DAY spend is
every task of the profile on THIS execution host since the local midnight.

Unreadable spend: a start is refused (nothing is lost and nothing was spent); a running task goes on for
UNREADABLE_MAX_S and is then stopped, both visibly (its finished work is worth more than a short blind spell, and an
endless one would be no cap at all).

Stdlib only; used by child_tasks (the start gate, the runner's monitor). No SQLite here: the ledger lives on the
provider's machine, and another host's copy of router.db is stale.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request

TABLE = "spend-caps.json"
SPEND_FILE = "spend.json"           # in the task dir: the runner's last reading (status, the day boundary, recovery)
SPEND_PATH = "/v1/cortados/spend"   # provider/spend.PATH
TASK_ID_RE = re.compile(r"t\d{14}-[0-9a-f]{8}")
# Reason: one reading is one indexed query on the provider. At 30 s a task overshoots by at most one interval plus the
# turn in flight; a model turn itself takes tens of seconds, so reading oftener buys almost nothing.
CHECK_S = 30
# Reason: a provider restart or a locked ledger clears in a few minutes (and while the provider is down the child can
# spend nothing through it); a quarter hour unmetered is a fault someone must see.
UNREADABLE_MAX_S = 900
# Reason: Claude Code's own ceiling for one foreground Bash call is 10 minutes; a tool call open longer than that (a
# long subagent, a hung tool) must not keep a task over its cap alive.
SAFE_POINT_MAX_S = 600
FETCH_TIMEOUT_S = 10                # one small reading; a hung provider is an unreadable reading, not a hung monitor
CLOCK_SLACK_S = 3600                # hosts' clocks may differ: rows are looked for from this long before the task started
REASONS = ("spend_cap_item", "spend_cap_day", "spend_unreadable")


class CapError(Exception):
    """The caps table cannot be used. With caps switched on, a start under a Stack profile is refused, never uncapped."""


class SpendUnreadable(Exception):
    """The recorded spend could not be read (or cannot be trusted as a total)."""


# --- the table ------------------------------------------------------------------------------------------------------

def caps_path():
    from cortados_router.paths import tables_dir
    return tables_dir() / TABLE


def _money(v) -> bool:
    return type(v) in (int, float) and math.isfinite(v) and v > 0


def load_caps(path=None) -> dict:
    path = caps_path() if path is None else path
    try:
        with open(path, encoding="utf-8") as f:
            t = json.load(f)
    except (OSError, ValueError) as exc:
        raise CapError(f"{TABLE} cannot be read ({type(exc).__name__})") from None
    ok = (isinstance(t, dict) and type(t.get("version")) is int and type(t.get("enabled")) is bool
          and isinstance(t.get("profiles"), dict) and isinstance(t.get("aliases"), dict))
    if not ok:
        raise CapError(f"{TABLE} needs version (int), enabled (bool), profiles and aliases (objects)")
    for name, p in t["profiles"].items():
        if not (isinstance(p, dict) and set(p) == {"per_item_usd", "per_day_usd", "reason"}
                and all(p[k] is None or _money(p[k]) for k in ("per_item_usd", "per_day_usd"))
                and isinstance(p["reason"], str) and p["reason"].strip()):
            raise CapError(f"{TABLE}: profile {name!r} needs exactly per_item_usd and per_day_usd (a positive number "
                           "or null) and a reason")
    for old, new in t["aliases"].items():
        if new not in t["profiles"]:
            raise CapError(f"{TABLE}: alias {old!r} names a profile that has no cap entry")
    return t


def switch(path=None):
    """The table's `enabled` as written, whatever else is wrong with the table; None when it cannot be read. Caps that
    are not known to be on refuse nothing (owner decision pending, Stack D-17): only an enabled table fails closed."""
    try:
        return _load(caps_path() if path is None else path).get("enabled")
    except (OSError, ValueError):
        return None


def canonical(profile, path=None) -> str:
    return load_caps(path)["aliases"].get(profile, profile)


def cap_for(profile, path=None):
    """{"profile", "per_item_usd", "per_day_usd", "table_version"} for a Stack profile, or None: no profile, caps
    disabled, or none set for it. Raises CapError on a table that cannot be used."""
    if profile is None:
        return None
    t = load_caps(path)
    name = t["aliases"].get(profile, profile)
    p = t["profiles"].get(name)
    if not t["enabled"] or p is None or (p["per_item_usd"] is None and p["per_day_usd"] is None):
        return None
    return {"profile": name, "per_item_usd": p["per_item_usd"], "per_day_usd": p["per_day_usd"],
            "table_version": t["version"]}


# --- the arithmetic -------------------------------------------------------------------------------------------------

def judge(cap: dict, item_usd: float, day_usd: float):
    """None while both totals are below their caps, else {"reason", "spent_usd", "cap_usd", "message"}. Reaching the
    cap counts: the next turn could only go past it. The item cap is judged first (the narrower answer)."""
    for reason, spent, limit, what in (("spend_cap_item", item_usd, cap["per_item_usd"], "per-item"),
                                       ("spend_cap_day", day_usd, cap["per_day_usd"], "per-day")):
        if limit is not None and round(spent, 6) >= limit:
            return {"reason": reason, "spent_usd": round(spent, 6), "cap_usd": limit,
                    "message": f"${spent:.2f} of recorded spend ($-eq) has reached the {what} cap of ${limit:.2f} for "
                               f"Stack profile {cap['profile']} ({TABLE} v{cap['table_version']}). Ask the owner "
                               "whether to raise the cap or go on tomorrow"}
    return None


def local_midnight(now: float) -> float:
    return time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))


def local_day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now))


def _load(path):
    with open(path, encoding="utf-8") as f:
        v = json.load(f)
    if not isinstance(v, dict):
        raise ValueError("not an object")
    return v


def read_record(d: str):
    """The task's SPEND_FILE, or None (absent or unreadable: it is only a cache of a reading)."""
    try:
        return _load(os.path.join(d, SPEND_FILE))
    except (OSError, ValueError):
        return None


def day_base(started, rec, day0: float, day: str) -> float:
    """How much of a task's recorded spend belongs to earlier days: what its runner last read before the midnight. A
    task with no usable record has none, so all of it counts today (stops early and visibly, never late)."""
    if started >= day0 or not isinstance(rec, dict):
        return 0.0
    v = rec.get("day_base_usd") if rec.get("day") == day else rec.get("own_usd")
    at = rec.get("at")
    if rec.get("day") != day and not (type(at) in (int, float) and at < day0):
        return 0.0
    return float(v) if type(v) in (int, float) and math.isfinite(v) and v >= 0 else 0.0


def _day_tasks(root: str, profile: str, day0: float, canon) -> dict:
    """{task id: (started_at, spend record)} of the profile's tasks on this host that ran at any time since day0.
    Remote stubs (they count on their own host) and dirs without a meta.json (nothing launched) are passed over."""
    out = {}
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        return out
    for tid in names:
        if not TASK_ID_RE.fullmatch(tid):
            continue
        d = os.path.join(root, tid)
        try:
            meta = _load(os.path.join(d, "meta.json"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            try:
                recent = os.stat(d).st_mtime >= day0
            except FileNotFoundError:
                continue                    # pruned while we looked
            if recent:
                raise SpendUnreadable(f"the record of task {tid} cannot be read, so its profile is not known") from None
            continue                        # untouched since before today: it added nothing to this day
        stack = meta.get("stack")
        if not isinstance(stack, dict) or canon(stack.get("profile")) != profile:
            continue
        started = meta.get("started_at")
        started = float(started) if type(started) in (int, float) else 0.0
        try:
            ended = _load(os.path.join(d, "result.json")).get("ended_at")
        except (OSError, ValueError):
            ended = None                    # running (or its record is unreadable): counted, never dropped
        if type(ended) in (int, float) and ended < day0:
            continue
        out[tid] = (started, read_record(d))
    return out


def totals(root: str, tid, profile: str, fetch, now: float, *, answered=False, canonical=None) -> dict:
    """{"own_usd", "item_usd", "day_usd", "day", "unrecorded_tasks"} as recorded right now. `fetch(run ids, since)`
    asks the provider's ledger; nothing is cached, so concurrent tasks of one profile read the same live total. `tid`
    None: before a start (item is 0). `answered`: the child has had a model answer, so no ledger row for it means the
    ledger is not recording it (unknown), not that it was free."""
    canon = canonical or globals()["canonical"]
    day0, day = local_midnight(now), local_day(now)
    tasks = _day_tasks(root, profile, day0, canon)
    item = []
    started = [s for s, _ in tasks.values()]
    if tid is not None:
        d = os.path.join(root, tid)
        try:
            kids = sorted(k for k in os.listdir(os.path.join(d, "children")) if TASK_ID_RE.fullmatch(k))
        except FileNotFoundError:
            kids = []
        item = [tid] + kids
        if tid not in tasks:                # its own record changed under it: still counted
            tasks[tid] = (now, read_record(d))
    ids = sorted(set(item) | set(tasks))
    if not ids:
        return {"own_usd": 0.0, "item_usd": 0.0, "day_usd": 0.0, "day": day, "unrecorded_tasks": 0}
    got = fetch(ids, min(started + [now]) - CLOCK_SLACK_S)
    usd = {}
    for i in ids:
        r = got.get(i)
        if not isinstance(r, dict):
            raise SpendUnreadable("the provider's answer does not cover every task")
        if r.get("unpriced"):
            raise SpendUnreadable(f"task {i} used a model with no price, so its spend is not known")
        v = r.get("usd")
        if v is not None and not (type(v) in (int, float) and math.isfinite(v) and v >= 0):
            raise SpendUnreadable("the provider's answer holds a value that is not an amount")
        usd[i] = v
    if tid is not None and answered and usd[tid] is None:
        raise SpendUnreadable("the child has answered but the ledger holds no usage record for it")
    return {"own_usd": usd[tid] or 0.0 if tid is not None else 0.0,
            "item_usd": sum(usd[i] or 0.0 for i in item),
            "day_usd": sum(max(0.0, (usd[i] or 0.0) - day_base(s, rec, day0, day)) for i, (s, rec) in tasks.items()),
            "day": day, "unrecorded_tasks": sum(1 for i in ids if usd[i] is None)}


def fetcher(url: str, token: str, opener=None):
    """fetch(run ids, since) over the provider's POST SPEND_PATH. Any failure is SpendUnreadable (type or status only:
    the text of an error could hold the token)."""
    def fetch(ids, since):
        if not (url and token):
            raise SpendUnreadable("provider URL or token not configured")
        try:
            req = urllib.request.Request(url.rstrip("/") + SPEND_PATH, method="POST",
                                         data=json.dumps({"runs": list(ids), "since": max(0.0, since)}).encode(),
                                         headers={"x-api-key": token, "content-type": "application/json"})
            with (opener or urllib.request.urlopen)(req, timeout=FETCH_TIMEOUT_S) as resp:
                out = json.loads(resp.read())
            runs = out["runs"]
            if not isinstance(runs, dict):
                raise ValueError("runs")
            return runs
        except urllib.error.HTTPError as exc:
            with exc:
                raise SpendUnreadable(f"the provider answered HTTP {exc.code}") from None
        except Exception as exc:
            raise SpendUnreadable(f"the provider's spend view did not answer ({type(exc).__name__})") from None
    return fetch


# --- the running child ----------------------------------------------------------------------------------------------

class StreamTail:
    """The tool calls open in a child's stream-json stdout, read incrementally. Empty = a safe point: every tool it
    started has returned, so a stop interrupts no half-done tool (a model turn in flight is discarded)."""

    def __init__(self, path: str):
        self.path, self.pos, self.open, self.answered = path, 0, set(), False

    def read(self) -> set:
        try:
            with open(self.path, "rb") as f:
                f.seek(self.pos)
                data = f.read()
        except FileNotFoundError:
            return set(self.open)
        end = data.rfind(b"\n") + 1         # a half-written line waits for its end
        self.pos += end
        for line in data[:end].split(b"\n"):
            try:
                ev = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(ev, dict) or ev.get("type") not in ("assistant", "user"):
                continue
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            if ev["type"] == "assistant" and msg.get("model") != "<synthetic>":
                self.answered = True
            content = msg.get("content")
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if ev["type"] == "assistant" and b.get("type") == "tool_use" and isinstance(b.get("id"), str):
                    self.open.add(b["id"])
                elif ev["type"] == "user" and b.get("type") == "tool_result":
                    self.open.discard(b.get("tool_use_id"))
        return set(self.open)


class Monitor(threading.Thread):
    """Reads a capped task's spend every `check_s` off the runner's own loop (a slow provider must not delay a cancel)
    and decides. The runner reads `verdict` (None, or judge()'s dict / spend_unreadable) and asks due() when to stop."""

    def __init__(self, d: str, cap: dict, fetch, *, check_s, unreadable_max_s, safe_point_max_s, write, table=None):
        super().__init__(name="cortados-spend-monitor", daemon=True)
        self.table = table                  # the caps table the start read; the owner's switch in it is honoured live
        self.d, self.cap, self.fetch, self.write = d, cap, fetch, write
        self.root, self.tid = os.path.split(d)
        self.check_s, self.unreadable_max_s, self.safe_point_max_s = check_s, unreadable_max_s, safe_point_max_s
        self.tail = StreamTail(os.path.join(d, "stdout.log"))
        self.halt = threading.Event()
        self.verdict, self.verdict_at, self.safe_point, self.stopped_for = None, None, None, None
        self.good_at = time.monotonic()
        self.rec = {"cap": cap, "state": "pending", "source": "unknown", "day_base_usd": 0.0}
        self._lock = threading.Lock()

    def run(self):
        while not self.halt.is_set():
            self.check()
            self.halt.wait(self.check_s)

    def _switched_off(self) -> bool:
        """Whether the owner has switched caps off since the start. Then the verdict is withdrawn, the record keeps the
        last reading marked as such, and the time until caps are on again is not unreadable time."""
        if switch(self.table) is not False:
            return False
        self.verdict, self.good_at = None, time.monotonic()
        rec = {k: v for k, v in self.rec.items() if k not in ("stopping", "unreadable")}
        rec.update(state="off", source="ledger (last reading)" if rec.get("own_usd") is not None else "unknown")
        self.rec = rec
        return True

    def check(self):
        if not self._switched_off():
            self._read()
        try:
            self.write(os.path.join(self.d, SPEND_FILE), self.rec)
        except OSError:
            pass                            # a cache for status and the day boundary; the verdict does not need it

    def _read(self):
        now = time.time()
        with self._lock:
            self.tail.read()
            answered = self.tail.answered
        rec = dict(self.rec)
        try:
            t = totals(self.root, self.tid, self.cap["profile"], self.fetch, now, answered=answered,
                       canonical=lambda p: canonical(p, self.table))
            if rec.get("day") not in (None, t["day"]):
                rec["day_base_usd"] = rec.get("own_usd") or 0.0     # the day rolled over: the last reading before it
            rec.update(state="ok", source="ledger", day=t["day"], at=now, own_usd=round(t["own_usd"], 6),
                       item_usd=round(t["item_usd"], 6), day_usd=round(t["day_usd"], 6),
                       unrecorded_tasks=t["unrecorded_tasks"])
            rec.pop("unreadable", None)
            self.good_at = time.monotonic()
            found = judge(self.cap, t["item_usd"], t["day_usd"])
        except Exception as exc:            # whatever it was, the spend is not known now; never a dead monitor
            why = str(exc) if isinstance(exc, SpendUnreadable) else f"internal error ({type(exc).__name__})"
            rec.update(state="unreadable", unreadable=why,
                       source="ledger (last reading)" if rec.get("own_usd") is not None else "unknown")
            found = None
            blind = time.monotonic() - self.good_at
            if blind >= self.unreadable_max_s:
                found = {"reason": "spend_unreadable", "message": f"its spend could not be read for {blind:.0f} s "
                         f"(limit {self.unreadable_max_s} s): {why}; the cap for Stack profile "
                         f"{self.cap['profile']} cannot be kept without it"}
        if self._switched_off():
            return                          # switched off during the reading: nothing is stopped
        if self.verdict is None and found is not None:
            self.verdict_at, self.verdict = time.monotonic(), found
        rec.pop("stopping", None)
        if self.verdict is not None:
            rec["stopping"] = self.verdict["reason"]
        self.rec = rec

    def due(self) -> bool:
        """Whether the runner should stop the child now: a verdict, at a safe point or after safe_point_max_s."""
        verdict = self.verdict              # one reading: the monitor thread may withdraw it at any moment
        if verdict is None:
            return False
        with self._lock:
            safe = not self.tail.read()
        if not safe and time.monotonic() - self.verdict_at < self.safe_point_max_s:
            return False
        if switch(self.table) is False:
            return False                    # switched off since the last reading, which withdraws the verdict
        self.safe_point, self.stopped_for = safe, verdict
        return True

    def stop_message(self) -> str:
        how = ("between tool calls" if self.safe_point else
               f"in the middle of a tool call (no safe point within {self.safe_point_max_s} s)")
        return (f"stopped at its spend cap: {self.stopped_for['message']}. The child was stopped {how}; its work, its "
                "partial result and its workspace are kept")

    def finish(self, stopped: bool, output) -> dict:
        """The `spend` block of the result: one last reading, then what is known and from where. With caps switched off
        there is no last reading, and one in flight is not waited for."""
        self.halt.set()
        if not self._switched_off():
            self.join(FETCH_TIMEOUT_S + 2)
            if not self.is_alive():
                self.check()
        rec = {k: v for k, v in self.rec.items() if k != "stopping"}
        if stopped:
            rec["safe_point"] = self.safe_point
        elif self.verdict is not None:
            rec["over_cap"] = self.verdict["reason"] != "spend_unreadable"   # it ended by itself before the stop
        if rec["state"] != "ok":
            est = output.get("total_cost_usd") if isinstance(output, dict) else None
            rec["cli_estimate_usd"] = est if type(est) in (int, float) and math.isfinite(est) else None
        return rec
