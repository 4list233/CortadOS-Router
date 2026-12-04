#!/usr/bin/env python3
"""Nightly refresh of the public benchmarks and model bands, published only when every check passes (docs/runbooks/BAND-REFRESH.md).

    band_refresh.py run [--dry-run [--work DIR] [--skip-inventory]]
    band_refresh.py rollback | resume | status | accept FAMILY...

`run` exports the commit the checkout (and so the running provider) is on into a private folder and runs everything else
from that export: bin/refresh-tiers.sh builds into a staging folder, the result is checked, recent decisions are replayed
on copies with the current, the new and a fixed older baseline set, and the whole generated-tables folder
(paths.generated_dir()) is swapped in one rename. Right before and right after the swap the checkout and the provider are
checked again; a change undoes the swap. The router reads that folder on every decision, so nothing is restarted. Any
problem keeps the current tables; the reason goes to stdout (the job's log) and to <state dir>/table-refresh/last.json.
`rollback` swaps the previous set back and holds publishing until `resume`. `accept` lets the named new families take
more than the nightly share of decisions on their first night (they still pass every quality check).
Exit: 0 decided (publish or keep), 1 the run itself failed (tables kept), 2 refused, 75 another run is active.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import ctypes
import datetime
import fcntl
import filecmp
import importlib.util
import json
import math
import os
import shutil
import signal
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]      # in a run: the private export, never the live checkout (except the launcher)
sys.path.insert(0, str(REPO))
from cortados_router import index_scale, paths, router_db  # noqa: E402

# owner 2026-12-04: the most a refresh may move by itself in one night ...
NIGHT = {"lane_points": 10.0, "cost_rise": 0.10,
         "mean_drop": 2.0,          # mean chosen-model index, on the older set's scale, may fall by at most this
         "big_drop": 5.0, "big_drop_share": 0.05,   # ... and at most 5 % of decisions may lose more than 5 points each
         "model_change": 0.25,      # at most a quarter of decisions may change model family
         "new_share": 0.15,         # a family the older set does not know may take at most 15 % of decisions (see accept)
         "family_jump": 10.0,       # a chosen family's index may rise at most 10 points beyond the median move of all
         # per use case and band: a decision collapses when its new model is more than `collapse` points below the older
         # set's bar for it (the band's reference for the use case, or the earlier pick when that was lower). A group is
         # refused when `collapse_count` of its decisions collapse, or all of a smaller group; a use case and band with no
         # recent decision is checked on a standard task shape (PROBE_SHAPES) by the same rule
         "collapse": 10.0, "collapse_count": 2}
# ... and against a fixed baseline at most BASELINE_DAYS old, so small nightly moves cannot add up without limit
DRIFT = {"lane_points": 20.0, "cost_rise": 0.20, "mean_drop": 4.0, "big_drop": 5.0, "big_drop_share": 0.10,
         "model_change": 0.50, "new_share": 0.40, "family_jump": 20.0, "collapse": 20.0, "collapse_count": 2}
BASELINE_DAYS = 28
LANE_POINTS, COST_RISE = NIGHT["lane_points"], NIGHT["cost_rise"]
QUIET = (2, 6)                           # local hours the job may run in; a Mac that woke late skips the night
MAX_RUN_S = 2 * 3600                     # waiting for the full-suite slot included; never past the quiet hours
SLOT_POLL_S = 30
MIN_DECISIONS, MAX_DECISIONS = 200, 3000 # fewer say nothing about a 10-point limit; more only take longer
REPLAY_HOURS, COPY_HOURS = 24, 72        # decisions replayed; rows the usage split reads (standard_usage.COST_HOURS)
MIN_SOURCE_SHARE = 0.5                   # a source that lost more than half its rows is a broken download
SCORES, TIERS, CSV = "model-scores.generated.json", "tiers.generated.json", "benchmarks/scores.csv"
PENDING = ".pending"                     # marks a set until its swap is confirmed (recover)
# machine-local, untracked configuration the router reads from the checkout's tables/ (see .gitignore); copied into the export
LOCAL_CONFIG = ("accounts.json", "s1-endpoints.json", "resources.json", "manual-resets.json", "sensitive-keywords.txt")
# working copies removed when a run ends, however it ends: copied accounting state, decisions and the code export
WORKING = ("code", "code.tar", "home", "current", "baseline", "raw", "cases.json",
           "replay-current.json", "replay-new.json", "replay-baseline.json")
PROVIDER = "cortados_router.provider.server"
# standard task shapes, one per band, replayed for every use case (work kind) on both sets: a use case or band with no
# recent decision still has its pick checked (guard). The band window holds each shape in its band.
_SHAPE = {"outward": False, "urgency": "now", "needs_clarification": False, "parts": 0, "diversity": False,
          "blast_radius": 0, "context_size": 0, "parallelizability": 0}
PROBE_SHAPES = {"R1": dict(_SHAPE, steps=1, ambiguity=1, novelty=0),
                "R2": dict(_SHAPE, steps=2, ambiguity=2, novelty=1, context_size=1),
                "R3": dict(_SHAPE, steps=3, ambiguity=3, novelty=3, blast_radius=2, context_size=2),
                "R4": dict(_SHAPE, steps=3, ambiguity=3, novelty=3, blast_radius=3, context_size=2)}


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


def task_references(scores):
    """The per-band bars core.required_index holds tasks to: the pinned quality cohort's, not the band labels, which move
    with the line-up. A catalog built before the cohort existed has only `reference_index`, and the router reads that."""
    return scores.get("quality_reference_index", scores.get("reference_index")) or {}


def check_tables(scores, tiers, table):
    problems = []
    uses = {"general", *scores.get("use_cases", {})}
    if not scores.get("models") or not tiers.get("families"):
        problems.append("tables: no models or no families")
    for key in ("reference_index", "quality_reference_index"):
        for band in table["tiering"]["band_references"]:
            ref = (scores.get(key) or {}).get(band) or {}
            bad = sorted(u for u in uses if not _num(ref.get(u), 0, 100))
            if bad:
                problems.append(f"tables: band {band} has no valid {key} for {', '.join(bad)}")
    cohort_error = index_scale.quality_cohort_error(table, scores.get("models") or [])
    if cohort_error:      # the cap of the hardest-task bar
        problems.append(f"tables: {cohort_error}")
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
    for band, refs in task_references(scores).items():
        for use, need in refs.items():
            able = [m for m in scores["models"] if m["index"].get(use, 0) >= need
                    and any((r["provider"], r["model"]) in served for r in m["reach"])]
            if able and not any(m.get("price_1m_blended_usd") for m in able):
                out.append(f"{band}/{use}: only unpriced {', '.join(m['family'] for m in able)}")
    return out


def compare(current, new, limits=NIGHT, label="replay"):
    """(problems, numbers) of the same decisions on both table sets. Cost: each decision's own tokens at list price."""
    n = len(current)
    if n < MIN_DECISIONS:
        return [f"{label}: too few recent decisions ({n} < {MIN_DECISIONS})"], {"decisions": n}
    problems, lanes, pts, rise = [], {}, limits["lane_points"], limits["cost_rise"]
    a, b = (Counter((p["lane"] or "none").split("#")[0] for p in ps) for ps in (current, new))
    for lane in sorted(set(a) | set(b)):
        lanes[lane] = [round(100 * x[lane] / n, 2) for x in (a, b)]
        if abs(b[lane] - a[lane]) * 100 > pts * n:
            problems.append(f"{label}: lane {lane} moves from {lanes[lane][0]} % to {lanes[lane][1]} % (limit {pts:g} points)")
    for what, count in (("without a route", lambda ps: sum(not p["lane"] for p in ps)),
                        ("on an unpriced model", lambda ps: sum(bool(p["lane"]) and p["cost"] is None for p in ps))):
        if count(new) > count(current):
            problems.append(f"{label}: decisions {what} rise from {count(current)} to {count(new)}")
    both = [(x["cost"], y["cost"]) for x, y in zip(current, new) if x["cost"] is not None and y["cost"] is not None]
    before, after = (math.fsum(c[i] for c in both) for i in (0, 1))
    if after > before * (1 + rise) + 1e-9:
        problems.append(f"{label}: estimated cost rises from ${before:.2f} to ${after:.2f} (limit {rise:.0%})")
    return problems, {"decisions": n, "lane_share_pct": lanes, "cost_usd": [round(before, 2), round(after, 2)], "priced_in_both": len(both)}


def guard(old_scores, new_scores, old_picks, new_picks, limits=NIGHT, accepted=(), label="models", old_probes=(), new_probes=()):
    """(problems, numbers): what the new set does to the quality of the chosen models, independent of lanes and prices.
    Quality is measured on the OLDER set's scale (its index for the family and the decision's use case), so a source that
    inflates a weak family cannot pass it off as good. A family the older set does not know is placed on that scale by the
    median move of the families both sets know; it may take at most `new_share` of decisions unless the owner accepted it.
    The same quality is also checked per use case and band (`collapse`), so a small group cannot collapse unseen in the
    total; `old_probes`/`new_probes` (standard task shapes) cover a use case and band no recent decision shows."""
    old = {m["family"]: m["index"] for m in old_scores.get("models") or []}
    new = {m["family"]: m["index"] for m in new_scores.get("models") or []}
    common = set(old) & set(new)
    uses = sorted({u for f in common for u in old[f] if u in new[f]})
    shift = {u: statistics.median([new[f][u] - old[f][u] for f in common if u in old[f] and u in new[f]]) for u in uses}

    def quality(family, use):
        if family in old:
            return old[family].get(use, old[family].get("general"))
        idx = new.get(family) or {}
        u = use if use in idx else "general"
        return idx[u] - shift.get(u, 0.0) if u in idx else None

    refs = task_references(old_scores)

    def collapsed(a, qa, qb):
        """The new pick is more than `collapse` points below the older set's bar: the band's reference, or qa if lower.
        A band without a reference (R0) sets no bar: only the totals above see it."""
        ref = refs.get(a.get("band")) or {}
        bar = ref.get(a.get("use") or "general", ref.get("general"))
        if not _num(bar, 0):
            return False, None
        bar = min(qa, bar)
        return qb < bar - limits["collapse"], bar

    n = len(old_picks) or 1
    pairs = [(a, b) for a, b in zip(old_picks, new_picks) if a.get("family") and b.get("family")]
    drops, groups = [], {}
    for a, b in pairs:
        qa, qb = (quality(p["family"], a.get("use") or "general") for p in (a, b))
        if qa is not None and qb is not None:
            drops.append(qa - qb)
            g = groups.setdefault(f"{a.get('use') or 'general'}/{a.get('band')}", [0, 0])
            g[0] += collapsed(a, qa, qb)[0]
            g[1] += 1
    mean_drop = math.fsum(drops) / len(drops) if drops else 0.0
    big = sum(d > limits["big_drop"] for d in drops)
    changed = sum(a["family"] != b["family"] for a, b in pairs)
    newcomers = Counter(b["family"] for _, b in pairs if b["family"] not in old)
    jumps = {}
    for f in sorted(common & {p.get("family") for p in [*old_picks, *new_picks]}):
        for u in uses:
            if u in old[f] and u in new[f]:
                j = new[f][u] - old[f][u] - shift[u]
                if abs(j) > limits["family_jump"]:
                    jumps[f"{f}/{u}"] = round(j, 1)
    problems = []
    if mean_drop > limits["mean_drop"]:
        problems.append(f"{label}: chosen models lose {mean_drop:.1f} index points on average on the older scale "
                        f"(limit {limits['mean_drop']:g})")
    if big > limits["big_drop_share"] * n:
        problems.append(f"{label}: {big} of {n} decisions lose more than {limits['big_drop']:g} index points "
                        f"(limit {limits['big_drop_share']:.0%})")
    if changed > limits["model_change"] * n:
        problems.append(f"{label}: {changed} of {n} decisions change model family (limit {limits['model_change']:.0%})")
    for f, c in sorted(newcomers.items()):
        if f not in accepted and c > limits["new_share"] * n:
            problems.append(f"{label}: new family {f} takes {c} of {n} decisions (limit {limits['new_share']:.0%}; "
                            f"band_refresh.py accept {f} lets it in)")
    for k, j in jumps.items():                   # a fall is only reported: the quality checks above see where its traffic goes
        if j > 0:
            problems.append(f"{label}: {k} rises {j:+g} points beyond the median move (limit {limits['family_jump']:g})")
    for k, (c, size) in sorted(groups.items()):  # small groups: all of them; larger: a few, never a single outlier
        if c and c >= min(size, limits["collapse_count"]):
            problems.append(f"{label}: {k}: {c} of {size} decisions land more than {limits['collapse']:g} index points "
                            f"below the older set's bar for them (the band's reference, or the earlier pick if lower)")
    shapes, checked = {(p.get("use") or "general", p.get("band")): p for p in new_probes}, 0
    for a in old_probes:                         # standard task shapes, only where no recent decision shows the group
        k, b = (a.get("use") or "general", a.get("band")), shapes.get((a.get("use") or "general", a.get("band"))) or {}
        if f"{k[0]}/{k[1]}" in groups or not a.get("family") or not b.get("family"):
            continue
        qa, qb = (quality(p["family"], k[0]) for p in (a, b))
        if qa is None or qb is None:
            continue
        bad, bar = collapsed(a, qa, qb)
        checked += bar is not None
        if bad:
            problems.append(f"{label}: {k[0]}/{k[1]} standard task shape moves from {a['family']} to {b['family']} "
                            f"({qb:g} on the older scale, below {bar:g} by more than {limits['collapse']:g})")
    return problems, {"mean_quality_drop": round(mean_drop, 2), "big_drops": big, "family_changes": changed,
                      "new_families": dict(newcomers), "median_move": {u: round(v, 2) for u, v in shift.items()},
                      "family_jumps": jumps, "collapsed_groups": {k: g for k, g in sorted(groups.items()) if g[0]},
                      "shapes_checked": checked}


def changes(old_tiers, new_tiers, old_rows, new_rows):
    old, new = ({f["family"]: f["band"] for f in t["families"]} for t in (old_tiers, new_tiers))
    names = lambda rows: {r["model_name_as_published"] for r in rows}
    return {"band_moves": {f: f"{old[f]} -> {b}" for f, b in new.items() if f in old and old[f] != b},
            "new_reachable": {f: b or "unranked: gets no traffic" for f, b in new.items() if f not in old},
            "gone": sorted(set(old) - set(new)), "new_published": sorted(names(new_rows) - names(old_rows))}


# ---------------------------------------------------------------- replay on copies
def copy_db(src, dst):
    """A consistent copy of a live SQLite database (its WAL included) through the backup API, read only on the source."""
    with contextlib.closing(router_db.reader(src, timeout=10)) as s, contextlib.closing(sqlite3.connect(dst)) as d:
        s.backup(d)


def snapshot(home, work, now):
    """Copy what a decision reads into work/home, never request text, and return the recent decisions to replay."""
    copy = work / "home"
    copy.mkdir(mode=0o700)
    for name in ("scarcity.json", "scarcity-history.jsonl", "unit-cost.json", "api-credit-ledger.json"):
        if (home / name).exists():
            shutil.copyfile(home / name, copy / name)
    if (home / "usage.db").exists():
        copy_db(home / "usage.db", copy / "usage.db")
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
    from cortados_router import core, standard_usage as su
    from cortados_router.provider import routing, vendor_lanes_config
    served, vendor = routing.served_routes(core), set(vendor_lanes_config.PROVIDERS.values())
    router, scores = routing._NoClaudeWhenDegraded(core), core.model_scores()
    prices, family = su.prices_from_scores(scores), {r["model"]: m["family"] for m in scores["models"] for r in m["reach"]}
    _, got = core.standard_usage_pools()
    weights = [su.weighted_tokens(*c["tokens"]) for c in given["cases"]]
    typical = statistics.median([w for w in weights if w] or [0])
    def pick(c, weight):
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
        return {"lane": ch.get("lane"), "family": family.get(ch.get("model")), "use": ch.get("use_case"),
                "band": r.get("band"), "cost": su.eq_usd(prices.get(ch.get("model")), weight) if weight is not None else None}

    picks = [pick(c, weight or typical) for c, weight in zip(given["cases"], weights)]
    shapes = [{"key": "band-refresh-probe", "unit": "interactive", "degraded": False, "window": band, "vendor": False,
               "avoid": [], "answers": dict(shape, work_kind=kind)}
              for kind in core.WORK_KINDS for band, shape in PROBE_SHAPES.items()]
    probes = [pick(c, None) for c in shapes]
    Path(out_file).write_text(json.dumps({"picks": picks, "probes": probes, "errors": got["errors"],
                                          "sole_unpriced": sole_unpriced(scores, set(served))}))


# ---------------------------------------------------------------- steps
def _end(p, grace):
    """End a process group: TERM first, so a step that runs steps of its own ends them, then KILL."""
    for sig, wait in ([(signal.SIGTERM, grace)] if grace else []) + [(signal.SIGKILL, None)]:
        if p.poll() is not None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):      # PermissionError: macOS, a group of zombies
            os.killpg(p.pid, sig)
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(timeout=wait)


def step(cmd, env, log, deadline, check=True, grace=0.0):
    """Run one command from REPO in its own process group, output to `log`, ended with everything it started at the deadline."""
    with open(log, "ab") as out:
        p = subprocess.Popen(cmd, cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
        try:
            rc = p.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"{Path(cmd[-1]).name}: time limit reached") from None
        finally:
            _end(p, grace)                       # also on SIGTERM to this job
    if rc and check:
        raise RuntimeError(f"{' '.join(Path(c).name for c in cmd[:4])} failed (exit {rc}); see {log}")
    return rc


def env_for(tables, home=None):
    """Every step's environment: nothing that could load code from outside the export (PYTHONPATH and the like)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env.update(CORTADOS_ROUTER_GENERATED=str(tables), CORTADOS_SCARCITY_REFRESH="off", CORTADOS_TRANSCRIPTS="0",
               PYTHONDONTWRITEBYTECODE="1")
    return dict(env, CORTADOS_HOME=str(home)) if home else env


def slot_busy() -> bool:
    """Advisory only: suite_slot.py has no reservation for this job, so a suite may still start during a step."""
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


def same_set(a, b):
    return all((a / r).exists() == (b / r).exists() and (not (a / r).exists() or filecmp.cmp(a / r, b / r, shallow=False))
               for r in paths.GENERATED_TABLES)


def accepted() -> set:
    try:
        return set(json.loads((state() / "accepted.json").read_text())["families"])
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def evaluate(work, current, stage, today, deadline, baseline=None):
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
    sets = [("current", current), ("new", stage)]
    if baseline is not None and not same_set(baseline, current):
        sets.append(("baseline", baseline))
    got = {}
    for name, tables in sets:
        out = work / f"replay-{name}.json"
        step([sys.executable, "-B", str(REPO / "scripts/band_refresh.py"), "_replay", str(work / "cases.json"), str(out)],
             env_for(tables, work / "home"), work / "replay.log", deadline)
        got[name] = json.loads(out.read_text())
        if got[name]["errors"]:
            problems.append(f"replay: usage inputs unreadable ({name}): {got[name]['errors']}")
    problems += [f"unpriced sole route: {x}" for x in got["new"]["sole_unpriced"]]
    cur, new = got["current"]["picks"], got["new"]["picks"]
    more, report["replay"] = compare(cur, new, NIGHT, "replay")
    ok = accepted()
    shapes = {name: got[name].get("probes") or [] for name in got}
    quality, report["models"] = guard(load(current, SCORES), scores, cur, new, NIGHT, ok, "models",
                                      shapes["current"], shapes["new"])
    base_name = "baseline" if "baseline" in got else "current"
    base_dir, base = (baseline, got["baseline"]["picks"]) if "baseline" in got else (current, cur)
    drift, report["drift"] = compare(base, new, DRIFT, "drift since the baseline")
    drift_q, report["drift"]["models"] = guard(load(base_dir, SCORES), scores, base, new, DRIFT, ok, "drift since the baseline",
                                               shapes[base_name], shapes["new"])
    share = Counter(p["family"] for p in new)
    report["replay"]["decisions_on_new_models"] = {f: share[f] for f in report["changes"]["new_reachable"] if share[f]}
    return problems + more + quality + drift + drift_q, report


# ---------------------------------------------------------------- the revision the provider runs
def git(checkout, *args):
    r = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, text=True, timeout=120,
                       env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": os.environ.get("HOME", "/"),
                            "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0"})
    if r.returncode:
        raise RuntimeError(f"git {args[0]} failed in {checkout}: {r.stderr.strip()[:200]}")
    return r.stdout


def checkout_revision(checkout) -> str:
    """The commit the checkout is on. Refused when tracked files differ from it: then no one commit is what runs."""
    rev = git(checkout, "rev-parse", "--verify", "HEAD^{commit}").strip()
    if git(checkout, "status", "--porcelain", "--untracked-files=no").strip():
        raise Refused(f"{checkout} has uncommitted changes to tracked files: the running code is not one commit")
    return rev


def export(checkout, rev, dest):
    """A private copy of `rev` (git archive), plus the checkout's untracked machine-local configuration, that no deploy
    touches. Every step of the run executes from here."""
    dest.mkdir(mode=0o700)
    tar = dest.with_name(dest.name + ".tar")
    try:
        git(checkout, "archive", "--format=tar", "-o", str(tar), rev)
        subprocess.run(["/usr/bin/tar", "-x", "-f", str(tar), "-C", str(dest)], check=True, capture_output=True, timeout=300)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tar.unlink()
    for name in LOCAL_CONFIG:
        src = Path(checkout) / "tables" / name
        if src.is_file() and not (dest / "tables" / name).exists():
            (dest / "tables").mkdir(exist_ok=True)
            shutil.copyfile(src, dest / "tables" / name)
    return dest


def provider_problem(ps, code_changed, cwd_of=None, checkout=None):
    """Why a running provider must not get new tables yet: it hot-reads them but keeps the code it started with, and older
    code misreads a newer scale (docs/MODEL-BANDS-REFRESH-20261204.md). It must run from `checkout` and have started
    after its router code last changed. Never restarted here: running tasks would die. `ps`: lines of `pid lstart command`."""
    for line in ps.splitlines():
        if PROVIDER not in line:
            continue
        pid, _, rest = line.strip().partition(" ")
        try:
            started = time.mktime(time.strptime(rest.strip()[:24], "%a %b %d %H:%M:%S %Y"))
        except ValueError:
            return "cannot tell when the running provider started"
        if started < int(code_changed):
            return "the running provider started before this checkout's router code changed (older code); waits for its next restart"
        if cwd_of is not None:
            where = cwd_of(pid)
            if where is None:
                return "cannot tell which checkout the running provider runs from"
            if os.path.realpath(where) != os.path.realpath(checkout):
                return f"the running provider runs from {where}, not from {checkout}"
    return None


def _cwd_of(pid):
    try:
        r = subprocess.run(["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return next((l[1:] for l in r.stdout.splitlines() if l.startswith("n")), None)


def provider_state(checkout):
    code = max(p.stat().st_mtime for p in (Path(checkout) / "cortados_router").rglob("*.py"))
    r = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,lstart=,command="], env={"LC_ALL": "C"}, capture_output=True, text=True, timeout=30)
    if r.returncode:
        return "cannot list processes to check the running provider"
    return provider_problem(r.stdout, code, _cwd_of, checkout)


def deploy_problem(checkout, rev):
    """Why the checkout and the provider are no longer the revision this run evaluated (None: they are)."""
    try:
        head = checkout_revision(checkout)
    except (Refused, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    if head != rev:
        return f"the checkout moved from {rev[:12]} to {head[:12]} during the run (a deploy); the new code waits for the next night"
    return provider_state(checkout)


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


def sync(path):
    """Flush a file or folder to the disk itself (F_FULLFSYNC on macOS: fsync alone leaves it in the drive's cache)."""
    fd = os.open(path, os.O_RDONLY)
    try:
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
        except (AttributeError, OSError):
            os.fsync(fd)
    finally:
        os.close(fd)


def _beside(live, what):
    return live.with_name(f"{live.name}.{what}")


def unexpected(live):
    """Entries in the tables folder that are not generated tables: a swap would take them out of the live path."""
    if live.is_symlink():
        return [str(live)]
    if not live.exists():
        return []
    files, dirs = set(paths.GENERATED_TABLES) | {PENDING}, {str(Path(r).parent) for r in paths.GENERATED_TABLES} - {"."}
    out = []
    for p in sorted(live.rglob("*")):
        rel = p.relative_to(live).as_posix()
        if p.is_symlink() or not (p.is_file() and rel in files or p.is_dir() and rel in dirs):
            out.append(rel)
    return out


def _refuse_unexpected(live):
    extra = unexpected(live)
    if extra:
        raise Refused(f"{live} also holds {', '.join(extra[:5])}: only a folder of generated tables is ever replaced")


def _drop(path):
    trash = _beside(path, "trash")
    shutil.rmtree(trash, ignore_errors=True)
    path.rename(trash)                           # renamed first: a half-deleted folder must not keep its name or mark
    sync(path.parent)
    shutil.rmtree(trash)


def recover(live):
    """Finish or undo what a crash left. A swap is confirmed by removing PENDING from the live set: a live set still marked
    was never confirmed and is swapped back. `.next` still marked never went live; unmarked, it is the replaced set."""
    nxt, prev = _beside(live, "next"), _beside(live, "previous")
    for t in (_beside(live, "building"), _beside(nxt, "trash"), _beside(prev, "trash")):
        shutil.rmtree(t, ignore_errors=True)
    if (live / PENDING).exists():
        if nxt.exists() and not (nxt / PENDING).exists():
            swap(nxt, live)                      # unconfirmed: the replaced set goes back
            sync(live.parent)
        else:
            (live / PENDING).unlink()
            sync(live)
    if nxt.exists():
        if (nxt / PENDING).exists():
            _drop(nxt)
        else:
            if prev.exists():
                _drop(prev)
            nxt.rename(prev)
            sync(live.parent)


def publish(stage, live, confirm=lambda: None):
    """Swap `live` for the generated tables in `stage`. `confirm()` runs after the swap and before it is made final; a reason
    from it undoes the swap and is returned (None: published). Refused, changing nothing, when `live` holds anything else."""
    _refuse_unexpected(live)
    live.mkdir(parents=True, exist_ok=True)      # empty: the router goes on reading the committed seed
    recover(live)
    new = _beside(live, "building")
    new.mkdir()
    (new / PENDING).touch()
    for rel in paths.GENERATED_TABLES:
        if (stage / rel).exists():
            (new / rel).parent.mkdir(exist_ok=True)
            shutil.copyfile(stage / rel, new / rel)
            sync(new / rel)
    for d in {(new / rel).parent for rel in paths.GENERATED_TABLES if (new / rel).exists()} | {new}:
        sync(d)
    new.rename(_beside(live, "next"))
    sync(live.parent)
    swap(_beside(live, "next"), live)
    sync(live.parent)
    why = confirm()
    if why:
        recover(live)                            # still marked: swapped back, the new set dropped
        return why
    (live / PENDING).unlink()                    # the commit point
    sync(live)
    recover(live)
    return None


def rollback(live):
    _refuse_unexpected(live)
    recover(live)
    if not _beside(live, "previous").exists():
        raise Refused("there is no previous set to go back to")
    swap(_beside(live, "previous"), live)
    sync(live.parent)


# ---------------------------------------------------------------- the baseline
def take_baseline(work, current, today, dry):
    """A copy, in work/baseline, of the set in use at most BASELINE_DAYS ago (taken from the set in use now when there is none
    or it has expired; a dry run never writes it). Returns (folder, since)."""
    b, meta = state() / "baseline", state() / "baseline.json"
    try:
        since = datetime.date.fromisoformat(json.loads(meta.read_text())["since"]) if b.is_dir() else None
    except (OSError, ValueError, KeyError, TypeError):
        since = None
    if (since is None or (today - since).days >= BASELINE_DAYS) and not dry:
        tmp = state() / "baseline.new"
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.copytree(current, tmp)
        shutil.rmtree(b, ignore_errors=True)
        tmp.rename(b)
        _write(meta, json.dumps({"since": today.isoformat()}))
        since = today
    src = b if since is not None and (today - since).days < BASELINE_DAYS else current
    shutil.copytree(src, work / "baseline")
    return work / "baseline", (since.isoformat() if src == b else "none yet: the tables in use")


# ---------------------------------------------------------------- the run
@contextlib.contextmanager
def lock():
    state().mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(state() / "run.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def in_quiet_hours(now) -> bool:
    return QUIET[0] <= now.hour < QUIET[1]


def held():
    return "publishing is on hold since a rollback (band_refresh.py resume)" if (state() / "hold").exists() else None


def decide(work, dry, skip_inventory, checkout, rev):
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
    baseline, since = take_baseline(work, current, now.date(), dry)
    if not dry:
        wait_for_slot(deadline)
    build(work, stage, deadline, skip_inventory)
    if not dry:
        wait_for_slot(deadline)
    reasons, report = evaluate(work, current, stage, now.date(), deadline, baseline)
    report = {"revision": rev, "baseline_since": since, **report}
    for problem in (held(), deploy_problem(checkout, rev)):
        if problem:
            reasons = reasons + [problem]
    return reasons, report


def _write(path, text):
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)
    sync(path.parent)


def record(work, dry, reasons, report, rc):
    result = {"at": datetime.datetime.now().isoformat(timespec="seconds"), "dry_run": dry,
              "decision": "keep" if reasons else "publish", "reasons": reasons, **report}
    text = json.dumps(result, indent=1)
    (work / "report.json").write_text(text)
    if not dry:
        _write(state() / "last.json", text)
    print(text)
    print(f"{result['at']} {'DRY RUN ' if dry else ''}decision: {result['decision']}" + "".join(f"\n  - {r}" for r in reasons), flush=True)
    return rc


def _run(work, dry, skip_inventory, checkout, rev):
    """The run itself, in the process started from the export."""
    rc, report = 0, {}
    try:
        reasons, report = decide(work, dry, skip_inventory, checkout, rev)
        if not reasons and not dry:
            why = publish(work / "stage", paths.generated_dir(), lambda: held() or deploy_problem(checkout, rev))
            if why:
                reasons = [f"{why} (the swap was undone)"]
    except Exception as exc:                     # whatever went wrong, the current tables stay and the reason is recorded
        rc, reasons = 1, [f"{type(exc).__name__}: {exc}"]
    return record(work, dry, reasons, report, rc)


def relaunch(code, work, dry, skip_inventory, rev):
    """Run the job from the export `code`, with the live checkout named only for the checks."""
    cmd = [sys.executable, "-I", "-B", str(code / "scripts/band_refresh.py"), "_exported", "--work", str(work),
           "--checkout", str(REPO), "--rev", rev] + (["--dry-run"] if dry else []) + (["--skip-inventory"] if skip_inventory else [])
    with open(work / "run.log", "ab") as out:
        p = subprocess.Popen(cmd, cwd=code, env={k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}, stdin=subprocess.DEVNULL, stdout=None, stderr=out, start_new_session=True)
        try:
            return p.wait(timeout=MAX_RUN_S + 600)
        except subprocess.TimeoutExpired:
            return 1
        finally:
            _end(p, 30)


def scrub(work):
    for name in WORKING:
        p = work / name
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
        else:
            with contextlib.suppress(FileNotFoundError):
                p.unlink()


def supervise(work, dry, skip_inventory):
    """Export the commit the checkout is on, run the job from the export, remove every working copy however it ends."""
    try:
        try:
            rev = checkout_revision(REPO)
            code = export(REPO, rev, work / "code")
        except Exception as exc:
            return record(work, dry, [f"{type(exc).__name__}: {exc}"], {}, 1)
        rc = relaunch(code, work, dry, skip_inventory, rev)
        if not (work / "report.json").exists():
            return record(work, dry, [f"the run ended without a decision (exit {rc})"], {"revision": rev}, 1)
        return rc
    finally:
        scrub(work)


def run(args):
    if args.dry_run:
        work = Path(args.work or tempfile.mkdtemp(prefix="band-refresh-"))
        work.mkdir(parents=True, exist_ok=True, mode=0o700)
        if any(work.iterdir()):
            raise Refused(f"{work} is not empty")
        return supervise(work.resolve(), True, args.skip_inventory)
    try:
        with lock():
            work = state() / "last-run"          # its report, logs and staged set are kept until the next run
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir(mode=0o700)
            return supervise(work, False, args.skip_inventory)
    except BlockingIOError:
        print("another table refresh is running")
        return 75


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
    x = sub.add_parser("_exported")               # internal: the run, started by `run` from the export
    x.add_argument("--work", required=True)
    x.add_argument("--checkout", required=True)
    x.add_argument("--rev", required=True)
    x.add_argument("--dry-run", action="store_true")
    x.add_argument("--skip-inventory", action="store_true")
    a = sub.add_parser("accept", help="let new families take more than the nightly share of decisions")
    a.add_argument("families", nargs="+")
    for name in ("rollback", "resume", "status"):
        sub.add_parser(name)
    args = ap.parse_args(argv)
    try:
        if args.cmd in ("run", "_exported"):
            if args.cmd == "run" and args.work and not args.dry_run:
                ap.error("--work needs --dry-run")
            os.nice(15)
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
            if args.cmd == "_exported":
                return _run(Path(args.work), args.dry_run, args.skip_inventory, Path(args.checkout), args.rev)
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
            elif args.cmd == "accept":
                _write(state() / "accepted.json", json.dumps({"families": sorted(accepted() | set(args.families))}))
                print(f"accepted: {', '.join(sorted(args.families))}")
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
