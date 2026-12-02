#!/usr/bin/env python3
"""Scarcity v2 shadow report (#147 step 2): today's pick vs the controller's pick, per route, from a COPY of router.db.

Read-only: the database is opened with mode=ro (a copy, never the live file: a path inside the live ~/.cortados, or the
live CORTADOS_HOME, is refused). Metadata only: lanes, models, bands and the shadow record; no request text is read.

  scarcity_v2_shadow_report.py --db <copy of router.db> [--hours 24] [--json]

Prints, over the rows of the last --hours (by the newest row's time, so an old copy still reports) that carry a
v2_shadow record:
  * how many agree on the pool (lane), and the controller's errors;
  * per band, the pool counts under today's ranking and under the controller;
  * the moves: today's pool -> the controller's pool, with counts;
  * the latest water level and each pool's rate / cap / forecast end;
  * #170: reading_age_s percentiles per pool the route was on (the age, at decision, of that lane's last good usage
    reading; a local route and a lane without a reading have none), and per planned pool how many records planned it on a
    HELD reading (its last try failed, its last good reading still stands).
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import os
import sqlite3
import sys
from pathlib import Path


def refuse_live(path: Path) -> str | None:
    """Why `path` may not be used: it IS a live state directory (~/.cortados, $CORTADOS_HOME) or anything inside one.
    Symlinks are resolved on both sides, and every existing ancestor is also compared by identity (samefile), so another
    spelling of the same directory (a case-insensitive volume) is refused too. A path that cannot be resolved is
    refused: the guard fails closed."""
    live = [Path.home() / ".cortados"]
    if os.environ.get("CORTADOS_HOME"):
        live.append(Path(os.environ["CORTADOS_HOME"]))
    try:
        p = Path(path).resolve()
        for d in live:
            d = d.resolve()
            for q in (p, *p.parents):
                if q == d or (q.exists() and d.exists() and os.path.samefile(q, d)):
                    return f"{path} is inside the live state directory {d}: copy it elsewhere first"
    except (OSError, RuntimeError) as exc:
        return f"{path} cannot be checked against the live state directory ({type(exc).__name__})"
    return None


def percentile(values: list[float], p: float) -> float:
    """Nearest rank of a sorted list (never an interpolated figure that was not read)."""
    return values[max(0, math.ceil(p / 100.0 * len(values)) - 1)]


def age_row(values: list[float], null: int) -> dict:
    v = sorted(values)
    out = {"n": len(v), "null": null}
    if v:
        out.update({f"p{p}": percentile(v, p) for p in (50, 90, 99)}, max=v[-1])
    return out


def report(db: Path, hours: float) -> dict:
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(routes)")}
        if "v2_shadow" not in cols:
            return {"rows": 0, "note": "this router.db has no v2_shadow column (written before scarcity v2 step 2)"}
        newest = con.execute("SELECT MAX(ts) FROM routes WHERE v2_shadow IS NOT NULL").fetchone()[0]
        if newest is None:
            return {"rows": 0, "note": "no row carries a shadow record"}
        has_age = "reading_age_s" in cols
        rows = con.execute("SELECT ts, band, lane, model, v2_pick, v2_shadow, "
                           f"{'reading_age_s' if has_age else 'NULL'} FROM routes "
                           "WHERE v2_shadow IS NOT NULL AND ts >= ? ORDER BY ts", (newest - hours * 3600,)).fetchall()
    finally:
        con.close()
    agree = errors = no_pick = 0
    today_by_band: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    v2_by_band: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    moves: collections.Counter = collections.Counter()
    err_kinds: collections.Counter = collections.Counter()
    last_alloc = None
    ages: dict[str, list[float]] = collections.defaultdict(list)
    no_age: collections.Counter = collections.Counter()
    seen: collections.Counter = collections.Counter()
    held: collections.Counter = collections.Counter()
    for ts, band, lane, model, pick, raw, age in rows:
        if has_age:
            if age is None:
                no_age[lane or "-"] += 1
            else:
                ages[lane or "-"].append(float(age))
        try:
            rec = json.loads(raw)
        except ValueError:
            err_kinds["unreadable record"] += 1
            errors += 1
            continue
        if rec.get("error"):
            errors += 1
            err_kinds[rec["error"]] += 1
        today = lane or "-"
        v2 = (rec.get("pick") or {}).get("lane") if isinstance(rec.get("pick"), dict) else None
        if v2 is None:
            no_pick += 1
            v2 = "-"
        agree += bool(rec.get("agree"))
        b = band or "?"
        today_by_band[b][today] += 1
        v2_by_band[b][v2] += 1
        if today != v2:
            moves[(today, v2)] += 1
        if rec.get("alloc"):
            last_alloc = {"ts": ts, **rec["alloc"]}
            for p, v in (rec["alloc"].get("pools") or {}).items():
                seen[p] += 1
                held[p] += isinstance(v, list) and "held" in v
    return {"rows": len(rows), "hours": hours, "agree": agree, "no_pick": no_pick, "errors": errors,
            "error_kinds": dict(err_kinds),
            "by_band": {b: {"today": dict(today_by_band[b]), "v2": dict(v2_by_band[b])} for b in sorted(today_by_band)},
            "moves": [{"from": a, "to": z, "n": n} for (a, z), n in moves.most_common()],
            "reading_age_s": {p: age_row(ages[p], no_age[p]) for p in sorted(set(ages) | set(no_age))},
            "pools": {p: {"n": n, "held": held[p]} for p, n in sorted(seen.items())},
            "latest_alloc": last_alloc}


def text(r: dict) -> str:
    if not r.get("rows"):
        return r.get("note") or "no rows"
    out = [f"{r['rows']} routed rows with a shadow record (last {r['hours']:g} h): {r['agree']} agree on the pool "
           f"({100.0 * r['agree'] / r['rows']:.0f} %), {r['no_pick']} without a controller pick, {r['errors']} errors"
           + (f" {r['error_kinds']}" if r["error_kinds"] else "")]
    out.append(f"{'band':5s} {'pool':16s} {'today':>7s} {'v2':>7s}")
    for b, v in r["by_band"].items():
        for pool in sorted(set(v["today"]) | set(v["v2"])):
            out.append(f"{b:5s} {pool:16s} {v['today'].get(pool, 0):7d} {v['v2'].get(pool, 0):7d}")
    if r["moves"]:
        out.append("moves (today -> controller):")
        out += [f"  {m['from']:16s} -> {m['to']:16s} {m['n']:6d}" for m in r["moves"][:20]]
    if r["reading_age_s"]:
        out.append("reading_age_s of the route's pool, seconds (n rows with an age, null without):")
        out.append(f"  {'pool':24s} {'n':>6s} {'null':>6s} {'p50':>8s} {'p90':>8s} {'p99':>8s} {'max':>8s}")
        for p, v in r["reading_age_s"].items():
            out.append(f"  {p:24s} {v['n']:6d} {v['null']:6d} " + " ".join(
                f"{v[k]:8.0f}" if k in v else f"{'-':>8s}" for k in ("p50", "p90", "p99", "max")))
    else:
        out.append("no reading_age_s in this copy (written before equal pace, #170)")
    if r["pools"]:
        out.append("held readings per planned pool (records planned on one / records with the pool):")
        out += [f"  {p:24s} {v['held']:6d} / {v['n']:6d}" for p, v in r["pools"].items()]
    a = r.get("latest_alloc")
    if a:
        out.append(f"latest water level {a.get('L')} %, flexible demand {a.get('flex')} $-eq/h; pool: rate $-eq/h, cap %, end %")
        out += [f"  {p:16s} {v}" for p, v in (a.get("pools") or {}).items()]
        if a.get("excluded"):
            out.append(f"  excluded: {a['excluded']}")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True, help="a COPY of router.db")
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    db = Path(a.db)
    why = refuse_live(db)
    if why:
        print(f"refused: {why}", file=sys.stderr)
        return 2
    if not db.is_file():
        print(f"no such file: {db}", file=sys.stderr)
        return 2
    r = report(db, a.hours)
    print(json.dumps(r, indent=1) if a.json else text(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
