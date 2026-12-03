#!/usr/bin/env python3
"""One local day's cost, from the provider host's existing ledgers (#137). Read-only, metadata only.

    python3 -B scripts/cost_report.py [--date YYYY-MM-DD] [--home DIR] [--json]

Run it on the machine the provider runs on: router.db and usage.db elsewhere are copies. Two views, never added up:
  routes  router.db conversations routed that day, by profile, task, model and lane (a conversation counts whole in the
          day it was routed in, as the work split does);
  ledger  usage.db backend turns that day, by lane and model (each turn at its own time; no task id).
$-eq as standard_usage.eq_usd. Anything missing is unknown (JSON null), never 0; a sum over rows of which some are
unknown is a lower bound and says so. Profiles come from this host's child-tasks.jsonl: a task another execution host
logged is under profile `unknown`. Not covered: the owner's own (unrouted) sessions, login-mode tasks, search-lane
routes, and the API grant's billed dollars (its ledger is per UTC day; its lane shows $-eq here)."""
import argparse
import datetime
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cortados_router import paths, router_db  # noqa: E402
from cortados_router.provider.spend import is_local  # noqa: E402
from cortados_router.safe_text import escape_controls  # noqa: E402
from cortados_router.standard_usage import eq_usd, load_prices, weighted_tokens  # noqa: E402

NO_TASK, NO_PROFILE, UNKNOWN = "(no task)", "(no profile)", "unknown"
LINE_CAP = 400          # a report line is under 200 characters; a longer one is a hostile or broken name
DB_TIMEOUT_S = 5       # a busy ledger is reported as missing, not waited out


def day_bounds(day: datetime.date) -> tuple:
    """The local day's [start, end) epochs; mktime with isdst -1 gets 23- and 25-hour days right."""
    nxt = day + datetime.timedelta(days=1)
    return tuple(time.mktime((d.year, d.month, d.day, 0, 0, 0, 0, 0, -1)) for d in (day, nxt))


class Sum:
    def __init__(self):
        self.rows = self.unrecorded = self.unpriced = self.tokens = 0
        self.usd = None

    def add(self, lane, model, toks, prices):
        """toks: the four counts, or None when the row has no recorded usage."""
        self.rows += 1
        if toks is None:
            self.unrecorded += 1
            if is_local(lane):
                self.usd = self.usd or 0.0      # local lanes cost nothing; their tokens are still unknown
            return
        w = weighted_tokens(*toks)
        self.tokens += sum(int(t or 0) for t in toks)
        e = 0.0 if is_local(lane) else eq_usd(prices.get(str(model or "")), w)
        if e is None and w > 0:
            self.unpriced += 1
        elif e is not None:
            self.usd = (self.usd or 0.0) + e

    def out(self, **extra):
        known = self.rows > self.unrecorded
        return {**extra, "usd": None if self.usd is None else round(self.usd, 6),
                "tokens": self.tokens if known else None, "rows": self.rows, "unrecorded": self.unrecorded,
                "unpriced": self.unpriced, "lower_bound": bool(self.usd is not None and (self.unrecorded or self.unpriced))}


def read_rows(db: Path, sql: str, args: tuple) -> list:
    c = router_db.reader(db, DB_TIMEOUT_S)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def task_events(path: Path) -> dict:
    """{task id: {"profile", "state", "stop_reason"}} from the event log; metadata fields only."""
    out = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict) or ev.get("event") not in ("started", "finished") \
                    or not isinstance(ev.get("task_id"), str):
                continue
            stack = ev.get("stack")
            rec = out.setdefault(ev["task_id"], {"profile": None, "state": None, "stop_reason": None})
            rec["profile"] = str(stack.get("profile")) if isinstance(stack, dict) else NO_PROFILE
            if ev["event"] == "finished":
                rec.update(state=ev.get("status"), stop_reason=ev.get("stop_reason"))
    return out


def build(home: Path, day: datetime.date) -> dict:
    lo, hi = day_bounds(day)
    prices, missing = load_prices(), []
    if not prices:
        missing.append("model prices: unreadable, every $ is unknown")
    try:
        events = task_events(home / "child-tasks.jsonl")
    except OSError as exc:
        events = {}
        missing.append(f"child-tasks.jsonl: {type(exc).__name__} (profiles and states unknown)")
    total, groups = Sum(), {"by_profile": {}, "by_task": {}, "by_model": {}, "by_lane": {}}
    tasks_of = {}
    try:
        rows = read_rows(home / "router.db", "SELECT office_run, lane, model, tok_input, tok_output, tok_cache_read, "
                         "tok_cache_write, tok_turns FROM routes WHERE ts >= ? AND ts < ?", (lo, hi))
    except (sqlite3.Error, OSError) as exc:
        rows = []
        missing.append(f"router.db: {type(exc).__name__} (profile, task, model and lane totals unknown)")
    for run, lane, model, i, o, cr, cw, turns in rows:
        toks = None if turns is None else (i, o, cr, cw)
        profile = NO_TASK if run is None else (events.get(run) or {}).get("profile") or UNKNOWN
        tasks_of.setdefault(profile, set()).add(run)
        for g, key in (("by_profile", profile), ("by_task", run or NO_TASK), ("by_model", str(model or UNKNOWN)),
                       ("by_lane", str(lane or UNKNOWN))):
            groups[g].setdefault(key, Sum()).add(lane, model, toks, prices)
        total.add(lane, model, toks, prices)
    ledger, turns = Sum(), {}
    try:
        for lane, model, i, o, cr, cw in read_rows(
                home / "usage.db", "SELECT lane, model, input_tokens, output_tokens, cache_read_tokens, "
                "cache_write_tokens FROM usage WHERE ts >= ? AND ts < ?", (lo, hi)):
            for s in (ledger, turns.setdefault(f"{lane or UNKNOWN} / {model or UNKNOWN}", Sum())):
                s.add(lane, model, (i, o, cr, cw), prices)
    except (sqlite3.Error, OSError) as exc:
        ledger, turns = Sum(), {}
        missing.append(f"usage.db: {type(exc).__name__} (turn totals unknown)")
    rep = {"date": day.isoformat(), "tz": time.strftime("%Z", time.localtime(lo)), "missing": missing,
           "total": total.out(), **{g: {k: s.out() for k, s in sorted(v.items())} for g, v in groups.items()},
           "ledger": {"total": ledger.out(), "by_lane_model": {k: s.out() for k, s in sorted(turns.items())}}}
    for p, r in rep["by_profile"].items():
        r["tasks"] = len(tasks_of[p] - {None})
    for t, r in rep["by_task"].items():
        ev = events.get(t) or {}
        r.update(profile=NO_TASK if t == NO_TASK else ev.get("profile") or UNKNOWN, state=ev.get("state"),
                 stop_reason=ev.get("stop_reason"))
    return rep


def line(name: str, r: dict) -> str:
    usd = "unknown" if r["usd"] is None else f"${r['usd']:.2f}"
    tok = "unknown" if r["tokens"] is None else f"{r['tokens']:,}"
    note = [f"{r[k]} {k}" for k in ("unrecorded", "unpriced") if r[k]]
    if r["lower_bound"]:
        note.insert(0, "lower bound")
    if r.get("profile") and r["profile"] != name:
        note.insert(0, str(r["profile"]))
    if r.get("state"):
        note.append(str(r["state"]) + (f" ({r['stop_reason']})" if r.get("stop_reason") else ""))
    return escape_controls(f"  {name[:44]:44s} {usd:>10s} {tok:>16s} tok {r['rows']:>5d} rows  {'; '.join(note)}".rstrip(), LINE_CAP)


def text(rep: dict) -> str:
    out = [f"Cost report {rep['date']} ({rep['tz']} day), $-eq"]
    out += [escape_controls("  MISSING " + m, LINE_CAP) for m in rep["missing"]]
    out += ["Conversations routed that day (router.db)", line("total", rep["total"])]
    for g, title in (("by_profile", "by profile"), ("by_task", "by task"), ("by_model", "by model"), ("by_lane", "by lane")):
        out += [" " + title] + ([line(k, r) for k, r in rep[g].items()] or ["  unknown (nothing recorded)"])
    out += ["Backend turns that day (usage.db; a second view of the same work, not added to the above)",
            line("total", rep["ledger"]["total"])]
    out += [line(k, r) for k, r in rep["ledger"]["by_lane_model"].items()]
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="One local day's cost from the provider host's ledgers (read-only).")
    ap.add_argument("--date", type=datetime.date.fromisoformat, default=None, help="YYYY-MM-DD, default today (local)")
    ap.add_argument("--home", type=Path, default=None, help="the router's state dir (default $CORTADOS_HOME or ~/.cortados)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rep = build(a.home or paths.state_dir(), a.date or datetime.date.today())
    print(json.dumps(rep, indent=1, sort_keys=True) if a.json else text(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
