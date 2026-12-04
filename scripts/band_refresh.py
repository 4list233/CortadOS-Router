#!/usr/bin/env python3
"""Nightly refresh of the public benchmarks and model bands, published only when every check passes (docs/runbooks/BAND-REFRESH.md).

    band_refresh.py run [--dry-run [--work DIR] [--skip-inventory]]
    band_refresh.py rollback | resume | status

`run` lets bin/refresh-tiers.sh build into a staging folder, checks the result, replays recent decisions on copies with the
current and the new tables, then swaps the whole generated-tables folder (paths.generated_dir()) in one rename. The router
reads that folder on every decision, so nothing is restarted. Any problem keeps the current tables; the reason goes to
stdout (the job's log) and to <state dir>/table-refresh/last.json. `rollback` swaps the previous set back and holds
publishing until `resume`.
Exit: 0 decided (publish or keep), 1 the run itself failed (tables kept), 2 refused, 75 another run is active.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import ctypes
import datetime
import fcntl
import importlib.util
import json
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from cortados_router import paths, router_db  # noqa: E402

LANE_POINTS, COST_RISE = 10.0, 0.10      # owner 2026-12-04: the most a refresh may move by itself
QUIET = (2, 6)                           # local hours the job may run in; a Mac that woke late skips the night
MAX_RUN_S = 2 * 3600                     # waiting for the full-suite slot included; never past the quiet hours
SLOT_POLL_S = 30
MIN_DECISIONS, MAX_DECISIONS = 200, 3000 # fewer say nothing about a 10-point limit; more only take longer
REPLAY_HOURS, COPY_HOURS = 24, 72        # decisions replayed; rows the usage split reads (standard_usage.COST_HOURS)
MIN_SOURCE_SHARE = 0.5                   # a source that lost more than half its rows is a broken download
SCORES, TIERS, CSV = "model-scores.generated.json", "tiers.generated.json", "benchmarks/scores.csv"
PENDING = ".pending"                     # marks a set until its swap is complete (recover)


class Refused(Exception):
    """The operation is not safe here; nothing was changed."""


def state() -> Path:
    return paths.state_dir() / "table-refresh"


# ---------------------------------------------------------------- checks
def check_sources(new, old, ids, today, max_age_days):
    """(problems, {source: what it contributed}). Carried rows keep their own date_fetched (fetch_benchmarks.carry_forward)."""
    problems, summary, any_fresh = [], {}, False
    before = Counter(r["source_id"] for r in old)
    for sid in ids:
        mine = [r for r in new if r["source_id"] == sid]
        if not mine:
            problems.append(f"source {sid}: missing and nothing left to carry forward")
            continue
        try:
            expired = any((today - datetime.date.fromisoformat(r["date_fetched"])).days > max_age_days for r in mine)
        except ValueError:
            expired = True
        if expired:
            problems.append(f"source {sid}: rows older than {max_age_days} days or undated")
        if len(mine) < MIN_SOURCE_SHARE * before[sid]:
            problems.append(f"source {sid}: shrank from {before[sid]} to {len(mine)} rows")
        fresh = [r for r in mine if r["date_fetched"] >= today.isoformat()]
        any_fresh = any_fresh or bool(fresh)
        stale = sorted({r["date_fetched"] for r in mine} - {r["date_fetched"] for r in fresh})
        summary[sid] = ", ".join(([f"fresh, {len(fresh)} rows"] if fresh else [])
                                 + ([f"{len(mine) - len(fresh)} rows carried forward from {' '.join(stale)}"] if stale else []))
    if not any_fresh:
        problems.append("no source answered in this run")
    return problems, summary


def _num(x, lo, hi=math.inf) -> bool:
    return type(x) in (int, float) and math.isfinite(x) and lo <= x <= hi


def check_tables(scores, tiers, table):
    problems = []
    uses = {"general", *scores.get("use_cases", {})}
    if not scores.get("models") or not tiers.get("families"):
        problems.append("tables: no models or no families")
    for band in table["tiering"]["band_references"]:
        ref = scores.get("reference_index", {}).get(band) or {}
        bad = sorted(u for u in uses if not _num(ref.get(u), 0, 100))
        if bad:
            problems.append(f"tables: band {band} has no valid reference index for {', '.join(bad)}")
    scale = scores.get("policy_index_scale") or {}
    if not scale or not all(_num(v, 1e-6) for v in scale.values()):
        problems.append("tables: policy_index_scale missing or invalid")
    for m in scores.get("models") or []:
        price = m.get("price_1m_blended_usd")
        if any(not _num(m["index"].get(u), 0, 100) for u in uses) or not (price is None or _num(price, 1e-6)):
            problems.append(f"tables: {m['family']} has an invalid index or price")
    return problems


def sole_unpriced(scores, served):
    """Bars (use case, band) that served models reach, but only models without a price."""
    out = []
    for band, refs in scores["reference_index"].items():
        for use, need in refs.items():
            able = [m for m in scores["models"] if m["index"].get(use, 0) >= need
                    and any((r["provider"], r["model"]) in served for r in m["reach"])]
            if able and not any(m.get("price_1m_blended_usd") for m in able):
                out.append(f"{band}/{use}: only unpriced {', '.join(m['family'] for m in able)}")
    return out


def compare(current, new):
    """(problems, numbers) of the same decisions on both table sets. Cost: each decision's own tokens at list price."""
    n = len(current)
    if n < MIN_DECISIONS:
        return [f"replay: too few recent decisions ({n} < {MIN_DECISIONS})"], {"decisions": n}
    problems, lanes = [], {}
    a, b = (Counter((p["lane"] or "none").split("#")[0] for p in ps) for ps in (current, new))
    for lane in sorted(set(a) | set(b)):
        lanes[lane] = [round(100 * x[lane] / n, 2) for x in (a, b)]
        if abs(b[lane] - a[lane]) * 100 > LANE_POINTS * n:
            problems.append(f"replay: lane {lane} moves from {lanes[lane][0]} % to {lanes[lane][1]} % (limit {LANE_POINTS:g} points)")
    for what, count in (("without a route", lambda ps: sum(not p["lane"] for p in ps)),
                        ("on an unpriced model", lambda ps: sum(bool(p["lane"]) and p["cost"] is None for p in ps))):
        if count(new) > count(current):
            problems.append(f"replay: decisions {what} rise from {count(current)} to {count(new)}")
    both = [(x["cost"], y["cost"]) for x, y in zip(current, new) if x["cost"] is not None and y["cost"] is not None]
    before, after = (math.fsum(c[i] for c in both) for i in (0, 1))
    if after > before * (1 + COST_RISE) + 1e-9:
        problems.append(f"replay: estimated cost rises from ${before:.2f} to ${after:.2f} (limit {COST_RISE:.0%})")
    return problems, {"decisions": n, "lane_share_pct": lanes, "cost_usd": [round(before, 2), round(after, 2)], "priced_in_both": len(both)}


def changes(old_tiers, new_tiers, old_rows, new_rows):
    old, new = ({f["family"]: f["band"] for f in t["families"]} for t in (old_tiers, new_tiers))
    names = lambda rows: {r["model_name_as_published"] for r in rows}
    return {"band_moves": {f: f"{old[f]} -> {b}" for f, b in new.items() if f in old and old[f] != b},
            "new_reachable": {f: b or "unranked: gets no traffic" for f, b in new.items() if f not in old},
            "gone": sorted(set(old) - set(new)), "new_published": sorted(names(new_rows) - names(old_rows))}


# ---------------------------------------------------------------- replay on copies
def snapshot(home, work, now):
    """Copy what a decision reads into work/home, never request text, and return the recent decisions to replay."""
    copy = work / "home"
    copy.mkdir(mode=0o700)
    for name in ("scarcity.json", "scarcity-history.jsonl", "unit-cost.json", "api-credit-ledger.json", "usage.db", "usage.db-wal"):
        if (home / name).exists():
            shutil.copyfile(home / name, copy / name)
    kept = ["ts", "lane", "model", "band", "degraded", "engine", "band_window", "office_run",
            "tok_input", "tok_output", "tok_cache_read", "tok_cache_write", "tok_turns"]
    extra = ["session_id", "unit_kind", "answers", "runner_up", "skipped", "hard_rules", "route_pick", "workload"]
    cases = []
    with contextlib.closing(router_db.reader(home / "router.db", timeout=10)) as src, \
            contextlib.closing(sqlite3.connect(copy / "router.db")) as dst:
        dst.execute(f"CREATE TABLE routes ({', '.join(kept)})")
        since = now - COPY_HOURS * 3600
        last = (src.execute("SELECT min(rowid) FROM routes WHERE ts >= ?", (since,)).fetchone()[0] or 0) - 1
        while True:                              # short reads: a long one would delay the live provider's commits
            got = src.execute(f"SELECT rowid, {', '.join(kept + extra)} FROM routes WHERE rowid > ? ORDER BY rowid LIMIT 500",
                              (last,)).fetchall()
            if not got:
                break
            last = got[-1][0]
            for raw in got:
                r = dict(zip(kept + extra, raw[1:]))
                if r["ts"] < since:
                    continue
                dst.execute(f"INSERT INTO routes VALUES ({','.join('?' * len(kept))})", [r[k] for k in kept])
                if (r["ts"] < now - REPLAY_HOURS * 3600 or r["engine"] == "pin" or r["route_pick"] or r["workload"]
                        or (r["lane"] or "").startswith("local")):
                    continue                     # not chosen by the tables alone
                seen = f'"{r["lane"]}" {r["skipped"]} {r["runner_up"]}'
                notes = [x for x in json.loads(r["hard_rules"] or "[]") if x.startswith("avoided (built the work under review): ")]
                cases.append({"key": r["session_id"], "unit": r["unit_kind"], "degraded": bool(r["degraded"]),
                              "answers": json.loads(r["answers"] or "null"), "window": r["band_window"],
                              # the stateless vendor lanes take tool-less calls only; the row names them when they could compete
                              "vendor": '"cursor"' in seen or '"antigravity"' in seen,
                              "avoid": notes[0].split(": ", 1)[1].split(", ") if notes else [],
                              "tokens": [r[k] for k in ("tok_input", "tok_output", "tok_cache_read", "tok_cache_write")]})
        dst.commit()
    step_ = max(1.0, len(cases) / MAX_DECISIONS)
    return [cases[int(i * step_)] for i in range(min(len(cases), MAX_DECISIONS))]


def replay_child(cases_file, out_file):
    """In a process of its own, on the copied home and one table set (both from the environment): route every case."""
    given = json.loads(Path(cases_file).read_text())
    time.time = lambda: given["now"]             # both sets see the readings at the same age
    import statistics
    from cortados_router import core, standard_usage as su
    from cortados_router.provider import routing, vendor_lanes_config
    served, vendor = routing.served_routes(core), set(vendor_lanes_config.PROVIDERS.values())
    router, scores = routing._NoClaudeWhenDegraded(core), core.model_scores()
    prices, family = su.prices_from_scores(scores), {r["model"]: m["family"] for m in scores["models"] for r in m["reach"]}
    _, got = core.standard_usage_pools()
    weights = [su.weighted_tokens(*c["tokens"]) for c in given["cases"]]
    typical = statistics.median([w for w in weights if w] or [0])
    picks = []
    for c, weight in zip(given["cases"], weights):
        allowed = tuple(p for p in served if c["vendor"] or p[0] not in vendor)
        avoid = {routing.model_key(m) for m in c["avoid"]}
        soft = tuple(p for p in allowed if routing.model_key(p[1]) not in avoid)
        kw = dict(execution=True, accounts_aware=True, split_key=c["key"],
                  band_window=core.parse_band_window(c["window"]) if c["window"] else None)
        for routes in ((soft, allowed) if soft != allowed else (allowed,)):     # an avoided model is taken only when nothing else will do
            r = router.resolve({"answers": c["answers"], "degraded": c["degraded"], "engine": "replay", "engine_ms": 0},
                               c["unit"], allowed_routes=routes, **kw)
            ch = r.get("chosen") or {}
            need = next((float(x.split("≥ ")[1].split()[0]) for x in r["hard_rules"] if x.startswith("needs index ≥ ")), 0)
            if ch and ch.get("index", need) >= need:
                break
        picks.append({"lane": ch.get("lane"), "family": family.get(ch.get("model")),
                      "cost": su.eq_usd(prices.get(ch.get("model")), weight or typical)})
    Path(out_file).write_text(json.dumps({"picks": picks, "errors": got["errors"], "sole_unpriced": sole_unpriced(scores, set(served))}))


# ---------------------------------------------------------------- steps
def step(cmd, env, log, deadline):
    """Run one command in its own process group, output to `log`, ended with everything it started at the deadline."""
    with open(log, "ab") as out:
        p = subprocess.Popen(cmd, cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
        try:
            rc = p.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"{Path(cmd[-1]).name}: time limit reached") from None
        finally:
            if p.poll() is None:                 # also on SIGTERM to this job
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
    if rc:
        raise RuntimeError(f"{' '.join(Path(c).name for c in cmd[:4])} failed (exit {rc}); see {log}")


def env_for(tables, home=None):
    env = dict(os.environ, CORTADOS_ROUTER_GENERATED=str(tables), CORTADOS_SCARCITY_REFRESH="off", CORTADOS_TRANSCRIPTS="0",
               PYTHONDONTWRITEBYTECODE="1")
    return dict(env, CORTADOS_HOME=str(home)) if home else env


def slot_busy() -> bool:
    try:
        r = subprocess.run([sys.executable, "-B", str(REPO / "scripts/suite_slot.py"), "status"], capture_output=True, text=True, timeout=60)
        got = json.loads(r.stdout)
        return got["state"] != "free" or bool(got["queue"])
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return True


def wait_for_slot(deadline):
    while slot_busy():
        if time.monotonic() > deadline:
            raise RuntimeError("the full test suite kept its slot until the time limit")
        time.sleep(SLOT_POLL_S)


def build(work, stage, deadline, skip_inventory):
    env = dict(env_for(stage), CORTADOS_BENCH_RAW=str(work / "raw"))
    if skip_inventory:
        env["CORTADOS_REFRESH_INVENTORY"] = "off"
    step(["/bin/bash", str(REPO / "bin/refresh-tiers.sh")], env, work / "build.log", deadline)


def evaluate(work, current, stage, today, deadline):
    load = lambda d, rel: json.loads((d / rel).read_text())
    def read_csv(d):
        with open(d / CSV, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    spec = importlib.util.spec_from_file_location("fetch_benchmarks", REPO / "tables/benchmarks/fetch_benchmarks.py")
    fetch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fetch)
    old_rows, new_rows = read_csv(current), read_csv(stage)
    problems, sources = check_sources(new_rows, old_rows, [s for s, _ in fetch.SOURCES], today, fetch.CARRY_MAX_AGE_DAYS)
    scores, tiers = load(stage, SCORES), load(stage, TIERS)
    report = {"sources": sources, "changes": changes(load(current, TIERS), tiers, old_rows, new_rows)}
    bad = check_tables(scores, tiers, json.loads((REPO / "tables/routing-table.json").read_text()))
    if bad:
        return problems + bad, report            # a replay on invalid tables says nothing
    now = time.time()
    cases = snapshot(paths.state_dir(), work, now)
    (work / "cases.json").write_text(json.dumps({"now": now, "cases": cases}))
    step([sys.executable, "-B", str(REPO / "cortados_router/core.py"), "table"], env_for(stage, work / "home"), work / "replay.log", deadline)
    got = {}
    for name, tables in (("current", current), ("new", stage)):
        out = work / f"replay-{name}.json"
        step([sys.executable, "-B", str(Path(__file__).resolve()), "_replay", str(work / "cases.json"), str(out)],
             env_for(tables, work / "home"), work / "replay.log", deadline)
        got[name] = json.loads(out.read_text())
        if got[name]["errors"]:
            problems.append(f"replay: usage inputs unreadable ({name}): {got[name]['errors']}")
    problems += [f"unpriced sole route: {x}" for x in got["new"]["sole_unpriced"]]
    more, report["replay"] = compare(got["current"]["picks"], got["new"]["picks"])
    share = Counter(p["family"] for p in got["new"]["picks"])
    report["replay"]["decisions_on_new_models"] = {f: share[f] for f in report["changes"]["new_reachable"] if share[f]}
    return problems + more, report


def provider_problem(ps, code_changed):
    """Why a running provider must not get new tables yet: it hot-reads them but keeps the code it started with, and older
    code misreads a newer scale (docs/MODEL-BANDS-REFRESH-20261204.md). Never restarted here: running tasks would die."""
    for line in ps.splitlines():
        if "cortados_router.provider.server" in line:
            try:
                started = time.mktime(time.strptime(line.strip()[:24], "%a %b %d %H:%M:%S %Y"))
            except ValueError:
                return "cannot tell when the running provider started"
            if started < int(code_changed):
                return "the running provider started before this checkout's router code changed (older code); waits for its next restart"
    return None


def provider_state():
    code = max((REPO / "cortados_router" / f).stat().st_mtime for f in ("core.py", "index_scale.py", "standard_usage.py", "paths.py"))
    r = subprocess.run(["/bin/ps", "-axww", "-o", "lstart=,command="], env={"LC_ALL": "C"}, capture_output=True, text=True, timeout=30)
    return provider_problem(r.stdout, code) if r.returncode == 0 else "cannot list processes to check the running provider"


# ---------------------------------------------------------------- publish and rollback
def swap(a, b):
    """Exchange two folders in one atomic step: a reader always finds a complete set."""
    libc, (x, y) = ctypes.CDLL(None, use_errno=True), (os.fsencode(a), os.fsencode(b))
    if sys.platform == "darwin":
        rc = libc.renamex_np(x, y, ctypes.c_uint(2))                 # RENAME_SWAP
    else:
        rc = libc.renameat2(-100, x, -100, y, ctypes.c_uint(2))      # AT_FDCWD, RENAME_EXCHANGE
    if rc:
        raise OSError(ctypes.get_errno(), "cannot swap the tables folders", str(a))


def _beside(live, what):
    return live.with_name(f"{live.name}.{what}")


def recover(live):
    """Finish or undo what a crash left. `.next` still marked PENDING never went live; unmarked, it is the replaced set."""
    nxt, prev, trash = (_beside(live, x) for x in ("next", "previous", "building"))
    shutil.rmtree(trash, ignore_errors=True)
    if nxt.exists():
        if (nxt / PENDING).exists():
            nxt.rename(trash)                    # renamed first: a half-deleted folder must not lose its mark
            shutil.rmtree(trash)
        else:
            if prev.exists():
                prev.rename(trash)
                shutil.rmtree(trash)
            nxt.rename(prev)
    if (live / PENDING).exists():
        (live / PENDING).unlink()


def publish(stage, live):
    if (live / "routing-table.json").exists():
        raise Refused(f"{live} also holds hand-written tables; only a folder of generated tables is ever replaced")
    live.mkdir(parents=True, exist_ok=True)      # empty: the router goes on reading the committed seed
    recover(live)
    new = _beside(live, "building")
    new.mkdir()
    (new / PENDING).touch()
    for rel in paths.GENERATED_TABLES:
        if (stage / rel).exists():
            (new / rel).parent.mkdir(exist_ok=True)
            shutil.copyfile(stage / rel, new / rel)
    new.rename(_beside(live, "next"))
    swap(_beside(live, "next"), live)
    recover(live)


def rollback(live):
    recover(live)
    if not _beside(live, "previous").exists():
        raise Refused("there is no previous set to go back to")
    swap(_beside(live, "previous"), live)


# ---------------------------------------------------------------- the run
@contextlib.contextmanager
def lock():
    state().mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(state() / "run.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def in_quiet_hours(now) -> bool:
    return QUIET[0] <= now.hour < QUIET[1]


def decide(work, dry, skip_inventory):
    """(reasons to keep the current tables, report). Every check that can run does, so one night names every reason."""
    now = datetime.datetime.now()
    if not dry and not in_quiet_hours(now):
        return [f"outside the quiet hours {QUIET[0]}:00-{QUIET[1]}:00"], {}
    left = MAX_RUN_S if dry else min(MAX_RUN_S, (now.replace(hour=QUIET[1], minute=0, second=0) - now).total_seconds())
    deadline = time.monotonic() + left
    current, stage = work / "current", work / "stage"
    for rel in paths.GENERATED_TABLES:           # what the router reads now: the refreshed file or the committed seed
        src = paths.generated_table(rel)
        for d in (current, stage):
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            if src.exists():
                shutil.copyfile(src, d / rel)
    if not dry:
        wait_for_slot(deadline)
    build(work, stage, deadline, skip_inventory)
    if not dry:
        wait_for_slot(deadline)
    reasons, report = evaluate(work, current, stage, now.date(), deadline)
    if (state() / "hold").exists():
        reasons = reasons + ["publishing is on hold since a rollback (band_refresh.py resume)"]
    problem = provider_state()
    return reasons + ([problem] if problem else []), report


def run(args):
    if args.dry_run:
        work = Path(args.work or tempfile.mkdtemp(prefix="band-refresh-"))
        work.mkdir(parents=True, exist_ok=True)
        if any(work.iterdir()):
            raise Refused(f"{work} is not empty")
        return _run(work.resolve(), True, args.skip_inventory)
    try:
        with lock():
            work = state() / "last-run"          # kept until the next run, for a look at why it was refused
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir(mode=0o700)
            return _run(work, False, args.skip_inventory)
    except BlockingIOError:
        print("another table refresh is running")
        return 75


def _run(work, dry, skip_inventory):
    rc, report = 0, {}
    try:
        reasons, report = decide(work, dry, skip_inventory)
        if not reasons and not dry:
            publish(work / "stage", paths.generated_dir())
    except Exception as exc:                     # whatever went wrong, the current tables stay and the reason is recorded
        rc, reasons = 1, [f"{type(exc).__name__}: {exc}"]
    result = {"at": datetime.datetime.now().isoformat(timespec="seconds"), "dry_run": dry,
              "decision": "keep" if reasons else "publish", "reasons": reasons, **report}
    text = json.dumps(result, indent=1)
    (work / "report.json").write_text(text)
    if not dry:
        tmp = state() / "last.json.tmp"
        tmp.write_text(text)
        tmp.replace(state() / "last.json")
    print(text)
    print(f"{result['at']} {'DRY RUN ' if dry else ''}decision: {result['decision']}" + "".join(f"\n  - {r}" for r in reasons), flush=True)
    return rc


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_replay"]:
        replay_child(*argv[1:])
        return 0
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true", help="decide, publish nothing and write only the work folder")
    r.add_argument("--work", help="dry run: an empty or new folder (default: a new temporary one)")
    r.add_argument("--skip-inventory", action="store_true", help="keep the current model lists; no vendor CLI is opened")
    for name in ("rollback", "resume", "status"):
        sub.add_parser(name)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "run":
            if args.work and not args.dry_run:
                ap.error("--work needs --dry-run")
            os.nice(15)
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
            return run(args)
        if args.cmd == "status":
            last = state() / "last.json"
            print(last.read_text() if last.exists() else "no refresh has run here")
            return 0
        with lock():
            if args.cmd == "rollback":
                (state() / "hold").touch()       # before the swap: tonight's run must not publish the same set again
                rollback(paths.generated_dir())
                print("previous tables restored; publishing is on hold until: band_refresh.py resume")
            elif (state() / "hold").exists():
                (state() / "hold").unlink()
                print("publishing resumed")
        return 0
    except BlockingIOError:
        print("a table refresh is running; try again when it has ended", file=sys.stderr)
        return 75
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
