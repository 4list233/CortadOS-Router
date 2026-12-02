#!/usr/bin/env python3
"""Offline replay for docs/SCARCITY-V2.md: today's scarcity ranking against scarcity v2 and equal pace (#147, #170).

Read-only and offline. It never opens a vendor CLI, never reads or writes a live ~/.cortados, and never sends a request:
it replays the S1 answers and token counts a COPY of a router.db holds, on a throwaway CORTADOS_HOME, with the clock,
the usage readings and the burn rates simulated in memory.

What it simulates
  * Time runs from the copied readings' fetch time (--start) to --end. The demand is the copied 7-day route log replayed
    one week later (and two weeks later for the tail), so every conversation keeps its weekday and hour, its S1 answers,
    its band and its token counts.
  * Pools: Claude account A (lane `claude`), account B (`claude#b`), Codex (`codex`), the API credit grant
    (`anthropic-api`) while it has time left, and, when the copied reading has them, `cursor` (its included month),
    `antigravity:gemini` and `antigravity:claude-gpt` (each group's week). `--local-capacity-eq-h` adds a local node as a
    capacity pool (the copy holds no gate report). Each Claude account also has its Fable week. A call's quota cost is
    its tokens in API-price units ("$-eq": weighted tokens x the model's blended $/1M / 2) divided by the pool's size in
    $-eq per 1 % (--k-claude, --k-codex; the grant: its stop line / 100; Cursor and Antigravity:
    standard_usage.pool_size, and a pool without a size is shown but never planned or filled).
  * The owner's own use (not routed, not in the log) burns each pool at the rate standard_usage.owner_direct_rates
    measures in the copied history, beyond what the copied usage.db ledger explains. --owner-rate fills in only pools
    with no measurable span; `notes` and `owner_rates` in the result say which pool used which.
  * Each lane is "sampled" every scarcity.POLL_INTERVAL of that lane (Claude and Codex 20 min, Cursor and Antigravity 35,
    the grant 5), as the live scheduler does; routing sees only each lane's latest sample.
  * Windows reset one window after their previous reset; the used % at each reset is recorded. 5-hour windows are not
    simulated (so no gate closes), nor are Cursor's two model sub-pools (held at their copied %).

Policies
  before  core.resolve of the checked-out repo as the provider calls it (execution, accounts aware, served routes plus
          the API lane's pairs while the grant has room, the conversation id as split key); pins on Claude by
          core.static_scarcity_rank as it ships: expiring credit first, then pools under FAR_OVER_PACE_PTS over their
          own pace, then not demoted, then furthest behind pace, and configured order (A first) only on a full tie;
          degraded calls on codex/gpt-6.1-sol. The controller runs in shadow, so its figures exist for the checks.
  equal-pace
          the same core.resolve with selection.scarcity_v2.enabled true in the THROWAWAY copy of the tables only (the
          checked-in flag is not touched): the shipped scarcity_v2.allocate / pick on the simulated readings; pins by
          core.scarcity_v2_account_weights; degraded calls as before.
  v2      the 2026-11-24 proposal: band, difficulty and required index from core.resolve, then the equal-usage
          controller over the first four pools, burn-up within the band window, pins by the same rates, drain work.
  v2-nodrain / v2-noburn  v2 without the drain queue / without burn-up, to separate the effects.

Usage
  scarcity_v2_replay.py --repo <checkout> --db <copy of router.db> --data <dir with scarcity.json, unit-cost.json>
                        [--history <scarcity-history.jsonl>] [--usage-db <usage.db>] [--api-ledger <...json>]
                        [--vendor-lanes <copy of vendor-lanes.json>] [--local-capacity-eq-h [NODE=]EQ]
                        --policy before|equal-pace|v2|v2-nodrain|v2-noburn --out <result.json>
  scarcity_v2_replay.py --compare <result.json> [<result.json> ...]     the per-pool tables and the checks, no replay

Inputs (fix round 1 of #147): every input is named explicitly and read only. The databases are opened read-only
(mode=ro: this is a separate process that never writes them). A missing --history (or a --data without
scarcity-history.jsonl) degrades to "readings from scarcity.json only" (no burn rates before the first simulated
samples) and the result says so in `notes`; a missing usage.db means no owner rate can be measured (every routed point
would count as the owner's), also noted. --api-ledger (default <data>/api-credit-ledger.json when present) gives the
grant's real spend for the actual 7-day share: the API lane's routes rows carry no token counts. Without --vendor-lanes
no Cursor or Antigravity route is served (the machine's own switch file is never read). Any path inside the live
~/.cortados (or the live CORTADOS_HOME) is refused, and --out may not be inside the --data or --db folder (the copy is
input only).

The 2026-11-24 runs of §8 used `--gap 1795212516 1795377471 --demand-from 1794890212` on router-audit-143.db and an
owner rate of 0.39 %/h on account A (`--owner-rate claude=0.39`); the defaults now are no gap, the 7 days before
--start and the measured rates.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scarcity_v2_shadow_report import refuse_live  # noqa: E402  the one live-state guard of the scarcity v2 scripts

WEEK = 7 * 86400.0
# blended $/1M (model-scores.generated.json; Haiku 4.5 has none there: $1/$5 blended 3:1 = $2)
PRICE = {"claude-opus-5-5": 8.0, "claude-sonnet-5": 4.0, "claude-opus-5": 10.0, "claude-haiku-4-5-20251001": 2.0,
         "claude-fable-5-1": 20.0, "gpt-6.1-sol": 4.0, "gpt-5.6-luna": 0.45, "gpt-5.6-sol": 8.0, "gpt-6-astra": 20.0,
         "gpt-5.6-terra": 4.5, "gpt-6-luna": 0.2, "gpt-6-sol": 4.0, "gpt-5.5": 11.25}
CLAUDE_LANES = ("claude", "claude#b")
POOLS = ("claude", "claude#b", "codex", "anthropic-api")
API = "anthropic-api"
TRACE_S = 6 * 3600
CATALOG = {}                          # model-scores.generated.json prices (main); PRICE above wins
SPEND_DOWN = ("anthropic-api",)       # budgets.json lanes.anthropic-api.spend_down
BANDS = ("R0", "R1", "R2", "R3", "R4")


def weighted(i, o, cr, cw):
    return (i or 0) + 5 * (o or 0) + 0.1 * (cr or 0) + 1.25 * (cw or 0)


def price_of(model):
    return PRICE.get(model) or CATALOG.get(model) or 8.0


def eq_usd(model, w):
    """API-price units of a call: weighted tokens x blended price / 2 (= Anthropic's input price for Claude models)."""
    return w * price_of(model) / 2.0 / 1e6


def h(x):
    return int.from_bytes(hashlib.sha256(str(x).encode()).digest()[:8], "big") / 2.0 ** 64


def split_pick(key, weights):
    live = sorted((k, float(v)) for k, v in weights.items() if v and v > 0)
    tot = sum(v for _, v in live)
    if not live:
        return None
    u, acc = h(key), 0.0
    for k, v in live:
        acc += v / tot
        if u < acc:
            return k
    return live[-1][0]


class Sim:
    """`sc`: the scarcity module the router loaded; `notes`: the result's notes, appended to."""

    def __init__(self, a, sc, cfg, unit_costs, notes):
        from cortados_router import standard_usage as su
        self.a, self.sc, self.su, self.notes = a, sc, su, notes
        self.now = a.start
        src = json.load(open(os.path.join(a.data, "scarcity.json")))
        self.src = src
        lanes = src["lanes"]
        self.cfg_dir = {"claude": "/sim/acctA", "claude#b": "/sim/acctB"}
        # One K per pool for the simulated quota AND the controller: the owner's priors (--k-*) for Claude and Codex
        # (their learned figures are left out, or the two would disagree), standard_usage.pool_size for the rest.
        self.cfg = {**cfg, "k_prior_eq_per_pct": {**(cfg.get("k_prior_eq_per_pct") or {}), "claude:all": a.k_claude,
                                                  "codex:all": a.k_codex}}
        self.unit_costs = {k: v for k, v in unit_costs.items() if su.base_lane(k.split(":")[0]) not in ("claude", "codex")}
        self.k = {"claude": a.k_claude, "claude#b": a.k_claude, "codex": a.k_codex}
        self.st, self.lanes = {}, {}                                   # pool id -> state; lane -> its pool ids
        self.build_state(lanes)
        self.st[API] = {"lane": API, "used": 100.0, "spent": 0.0}
        self.stop_usd, self.grant_end, self.has_grant = 1.0, a.start, False
        g = grant_window(lanes)
        if g is not None and float(g["reset_epoch"]) > a.start:
            self.has_grant = True
            self.grant_end = float(g["reset_epoch"])                   # the window ends where the grant stops counting
            self.grant_window_s = g["resets_in_h"] * 3600.0 / max(1e-6, 1.0 - g["elapsed_pct"] / 100.0)
            self.stop_usd = a.stop_usd
            # the grant starts where the copied reading has it (a copy taken late in the grant has spent most of it)
            spent0 = float(lanes[API].get("spent_usd") or 0.0) if a.start_spent is None else a.start_spent
            self.st[API].update(used=100.0 * spent0 / self.stop_usd, spent=spent0)
            self.lanes[API] = [API]
        else:
            self.st[API]["spent"] = self.stop_usd
            notes.append("no API grant with time left in the copied reading: the API lane takes no work")
        self.start_spent = self.st[API]["spent"]
        self.k[API] = self.stop_usd / 100.0
        self.local = {n: c for n, c in a.local_capacity.items()}       # node -> $-eq/h
        self.local_eq = collections.Counter()
        self.hist = collections.defaultdict(list)                      # (lane, window) -> [(ts, used)]
        for ts, lane, wname, used in history_lines(a.history):
            if a.start - 2 * 86400 <= ts <= a.start:
                self.hist[(lane, wname)].append((ts, used))
        self.window_ends = []                                          # (pool, window, ended_at, used_pct)
        self.closed = {}                                               # pool -> its first window that ended here
        self.reading = {"fetched_at": a.start, "lanes": {}}
        self.eq_by_pool = collections.Counter()
        self.eq_by_pool_kind = collections.Counter()
        self.calls_by_pool = collections.Counter()
        self.mix = collections.Counter()
        self.pins_by = collections.Counter()
        self.drain_eq = collections.Counter()
        self.drain_hours = collections.Counter()
        self.recent = collections.deque()                              # (ts, kind, pool, base_eq) for the demand forecast
        self.rows = collections.deque()                                # routes-shaped rows: demand_from_routes' input
        self.prices = {}
        self._demand = (None, None)
        self._burns = (None, None)
        self.samples = 0
        self.trace = []
        self.trace_at = None
        self.api_path = []
        self.ctrl = {}
        self.ticks = []                                                # (hour, {pool: {cap, F}}) for check 2
        self.qual = collections.defaultdict(set)                       # hour -> pools with a qualifying route
        self.worked = collections.defaultdict(set)                     # hour -> pools that took a call
        self.interval = {lane: float(sc.poll_interval_s(lane)) for lane in self.lanes}
        self.due = {lane: a.start + s for lane, s in self.interval.items()}
        self.fetched = collections.defaultdict(list)
        self.owner, self.owner_rates = {}, {}

    def build_state(self, lanes):
        def add(pid, lane, w, tag, win_s):
            if not isinstance(w, dict) or w.get("used_pct") is None or w.get("reset_epoch") is None:
                return None
            used, reset = float(w["used_pct"]), float(w["reset_epoch"])
            if reset <= self.now:
                while reset <= self.now:
                    used, reset = 0.0, reset + win_s
                self.notes.append(f"{pid}: the copied window had reset before --start; simulated from 0 %")
            self.st[pid] = {"lane": lane, "window": w["window"], "tag": tag, "used": used, "reset": reset, "win_s": win_s,
                            "start": used, "owner": 0.0, "routed": 0.0, "t0": self.now}
            self.lanes.setdefault(lane, []).append(pid)
            if (lanes[lane].get("error") or "") != "":
                self.notes.append(f"{pid}: the copy's last try failed; simulated from its last good reading")
            return self.st[pid]
        for lane in ("claude", "claude#b", "codex"):
            wins = {w["window"]: w for w in (lanes.get(lane) or {}).get("windows") or []}
            s = add(lane, lane, wins.get("week (all models)") or wins.get("week"), "all", WEEK)
            if s is None:
                self.notes.append(f"{lane}: no usable week in the copied reading; not a pool of this replay")
                continue
            fw = wins.get("week (Fable)")
            if fw and fw.get("used_pct") is not None and fw.get("reset_epoch") is not None:
                s["fable"], s["fable_reset"] = float(fw["used_pct"]), float(fw["reset_epoch"])
                while s["fable_reset"] <= self.now:
                    s["fable"], s["fable_reset"] = 0.0, s["fable_reset"] + WEEK
        month = 30.4 * 86400                                           # scarcity.parse_cursor_usage's month
        cur = lanes.get("cursor") or {}
        for w in cur.get("windows") or []:
            if w.get("pool") == "info":
                s = add("cursor", "cursor", w, "info", month)
                if s is not None:                                      # the two model sub-pools: carried at their %
                    s["subs"] = [dict(x) for x in cur["windows"] if x.get("pool") in ("cursor-models", "other-models")
                                 and x.get("used_pct") is not None and x.get("reset_epoch") is not None]
        agy = lanes.get("antigravity") or {}
        for w in agy.get("windows") or []:
            if w.get("pool") in ("gemini", "claude-gpt") and str(w.get("window", "")).lower().startswith("week"):
                add(f"antigravity:{w['pool']}", "antigravity", w, w["pool"], WEEK)
        for pid, s in self.st.items():
            if s["lane"] in ("cursor", "antigravity"):
                sub = "all" if s["lane"] == "cursor" else s["tag"]
                self.k[pid] = self.su.pool_size(s["lane"], sub, lanes[s["lane"]], self.unit_costs, self.cfg)["K"]
                if not self.k[pid]:
                    self.notes.append(f"{pid}: no size (K): shown, never planned, routed work not added to its %")

    # ------------------------------------------------------------ quota accounting
    def pool_of(self, core, lane, model):
        """The pool id a route counts against (standard_usage.route_pool: the one rule), None without one here."""
        lane = lane or ""
        if lane.startswith("local"):
            return self.su.local_pool_id(lane) or "local"
        try:
            sub = core._v2_sub_pool(self.sc, {"lane": lane, "model": model or ""})
        except Exception:
            sub = None
        pid = self.su.route_pool(lane, sub, set(self.st))
        return pid if pid in self.st else None

    def add_used(self, pid, pct, who):
        s = self.st[pid]
        d = min(100.0 - s["used"], pct)
        s["used"] += d
        s[who] += d

    def charge(self, pool, model, w, kind):
        e = eq_usd(model, w)
        if pool == API:
            s = self.st[pool]
            s["spent"] += e
            s["used"] = 100.0 * s["spent"] / self.stop_usd
        elif pool in self.st:
            s = self.st[pool]
            if self.k.get(pool):
                self.add_used(pool, e / self.k[pool], "routed")
            if "fable" in model and "fable" in s:
                s["fable"] = min(100.0, s["fable"] + e / (self.k[pool] * 0.5))
        self.eq_by_pool[pool] += e
        self.eq_by_pool_kind[(pool, kind)] += e
        self.calls_by_pool[pool] += 1
        self.worked[int(self.now // 3600)].add(pool)
        return e

    def log_row(self, ts, lane, model, band, degraded, w, extra):
        """One routes-shaped row. An unpriced local model stays unpriced (demand_from_routes leaves it out)."""
        p = CATALOG.get(model) if (lane or "").startswith("local") else price_of(model)
        if p:
            self.prices[model] = p
        self.rows.append({"ts": ts, "lane": lane, "model": model, "band": band, "degraded": degraded, "tok_input": w,
                          **extra})

    def demand(self):
        """standard_usage.demand_from_routes over the last 24 h (copied rows before --start, replayed ones after), read
        once per 5-minute clock tick as standard_usage.inputs does."""
        key = int(self.now // 300)
        if self._demand[0] != key:
            while self.rows and self.rows[0]["ts"] < self.now - 86400:
                self.rows.popleft()
            self._demand = (key, self.su.demand_from_routes(list(self.rows), self.prices, self.now))
        return self._demand[1]

    def pools(self, now=None):
        """core.standard_usage_pools on the simulated readings: the shipped pools_from_reading."""
        d = self.demand()
        reports = [{"node": n, "limit": 1, "inflight": 0, "price": 2.0, "tokens_per_s": c * 1e6 / 3600.0, "age_s": 0.0}
                   for n, c in sorted(self.local.items())]             # capacity_pool turns these into exactly c $-eq/h
        pools = self.su.pools_from_reading(
            self.reading, self.now, unit_costs=self.unit_costs, cfg=self.cfg, owner_pct_h=self.owner,
            owner_band_eq_h=d["owner_band_eq_h"], forced_eq_h=d["forced_eq_h"], absorbing_eq_h=d["absorbing_eq_h"],
            flex_absorbing_eq_h=d["flex_absorbing_eq_h"], local=lambda: reports)
        return pools, {"demand": d, "errors": []}

    def advance(self, t):
        """Move the clock to t: the owner's burn, window resets, and each lane's sample on its own cadence."""
        while self.now < t:
            stops = [t] + list(self.due.values()) + [s[k] for s in self.st.values() for k in ("reset", "fable_reset")
                                                     if k in s]
            nxt = max(self.now, min(stops))
            dt_h = (nxt - self.now) / 3600.0
            for pid, rate in self.owner.items():
                self.add_used(pid, rate * dt_h, "owner")
            self.drain_step(nxt, dt_h)
            self.now = nxt
            for pid, s in self.st.items():
                if pid != API and self.now >= s["reset"]:
                    self.window_ends.append((pid, "all", s["reset"], round(s["used"], 1)))
                    self.closed.setdefault(pid, dict(s, t1=s["reset"]))
                    self.hist[(s["lane"], s["window"])] = []
                    s.update(used=0.0, reset=s["reset"] + s["win_s"], start=0.0, owner=0.0, routed=0.0, t0=self.now)
                    for x in s.get("subs", ()):
                        x["used_pct"] = 0.0
                        x["reset_epoch"] = s["reset"]
                if "fable_reset" in s and self.now >= s["fable_reset"]:
                    self.window_ends.append((pid, "fable", s["fable_reset"], round(s["fable"], 1)))
                    self.hist[(s["lane"], "week (Fable)")] = []
                    s["fable"], s["fable_reset"] = 0.0, s["fable_reset"] + WEEK
            due = [lane for lane, at in self.due.items() if self.now >= at]
            for lane in due:
                self.due[lane] += self.interval[lane]
            if due:
                self.sample(due)

    def drain_step(self, t, dt_h):
        if self.a.policy != "v2" or not self.ctrl:
            return
        for p, d in self.ctrl.get("drain", {}).items():
            if d <= 0:
                continue
            e = d * dt_h
            if p == API:
                s = self.st[p]
                e = min(e, max(0.0, self.stop_usd - s["spent"]))
                s["spent"] += e
                s["used"] = 100.0 * s["spent"] / self.stop_usd
            else:
                self.add_used(p, e / self.k[p], "routed")
            self.drain_eq[p] += e
            self.drain_hours[p] += dt_h
            self.eq_by_pool_kind[(p, "drain")] += e

    # ------------------------------------------------------------ readings as the router sees them
    def sample(self, due=None):
        """Read the due lanes (None: every lane, the copied reading itself) into the reading the router sees."""
        sc, now = self.sc, self.now
        lanes = dict(self.reading["lanes"])
        if due is None:
            for lane in ("cursor", "local", "antigravity"):            # lanes of the copy this replay does not simulate
                if lane not in self.lanes:
                    v = dict(self.src["lanes"].get(lane) or {})
                    if lane == "cursor":
                        v["fetched_at"] = v["tried_at"] = now
                    lanes[lane] = v
        for lane in self.lanes if due is None else due:
            self.fetched[lane].append(now)
            if lane == API:
                lanes[lane] = self.grant_reading()
                continue
            wins = []
            for pid in self.lanes[lane]:
                s = self.st[pid]
                wins.append({**sc.window_view(s["window"], s["used"], s["reset"], s["win_s"], now), "pool": s["tag"]})
                self.hist[(lane, s["window"])].append((now, s["used"]))
                if "fable" in s:
                    wins.append({**sc.window_view("week (Fable)", s["fable"], s["fable_reset"], WEEK, now), "pool": "fable"})
                    self.hist[(lane, "week (Fable)")].append((now, s["fable"]))
                for x in s.get("subs", ()):
                    wins.append({**sc.window_view(x["window"], float(x["used_pct"]), float(x["reset_epoch"]), s["win_s"], now),
                                 "pool": x["pool"]})
            rec = {"windows": wins, "fetched_at": now, "tried_at": now, "error": None}
            if lane in self.cfg_dir:
                rec["config_dir"] = rec["login"] = self.cfg_dir[lane]
            lanes[lane] = sc.finish(lane, rec)
        self.reading = {"fetched_at": now, "lanes": lanes}
        self.samples += 1
        bucket = int(now // TRACE_S)
        fresh_bucket, self.trace_at = bucket != self.trace_at, bucket
        if fresh_bucket:                                               # the grant's spend path, every policy
            self.api_path.append((time.strftime("%m-%d %H:%M", time.localtime(now)), round(self.st[API]["spent"], 2)))
        if self.a.policy.startswith("v2"):
            self.control(fresh_bucket)
        else:
            self.observe(fresh_bucket)

    def grant_reading(self):
        api, now = self.st[API], self.now
        gw = self.sc.window_view("grant", api["used"], self.grant_end, self.grant_window_s, now)
        if self.a.api_history:
            # the live sampler writes the grant's window into scarcity-history.jsonl like any lane (every 5 min), so
            # recent_burn_rates learns its burn; --no-api-history reproduces the design doc's runs, which left it out
            self.hist[(API, "grant")].append((now, api["used"]))
        return self.sc.finish(API, {
            "windows": [gw], "fetched_at": now, "tried_at": now, "error": None, "stop_line_usd": self.stop_usd,
            "budget_usd": self.stop_usd / 0.95, "spent_usd": api["spent"], "lane_on": self.api_on()})

    def observe(self, trace):
        """before / equal-pace: the shipped allocation on this sample, for check 2 and the trace (routing computes its
        own, per decision, from the same readings)."""
        from cortados_router import scarcity_v2 as sv2
        pools, got = self.pools()
        al = sv2.allocate(pools, got["demand"]["flex_eq_h"], self.cfg)
        self.ticks.append((int(self.now // 3600), {p: {k: v[k] for k in ("kind", "cap", "F") if k in v}
                                                   for p, v in al["pools"].items()}))
        if trace:
            self.trace.append({"t": time.strftime("%m-%d %H:%M", time.localtime(self.now)), "L": al["L"],
                               "flex_eq_h": al["flex_eq_h"], "used": {p: round(s["used"], 1) for p, s in self.st.items()},
                               "alloc": al})

    def api_on(self):
        return self.now < self.grant_end and self.st["anthropic-api"]["spent"] < self.stop_usd - 0.5

    def burns(self):
        if self._burns[0] != self.samples:                             # moves only with a sample
            out = {}
            for k, pts in self.hist.items():
                while pts and pts[0][0] < self.now - 24 * 3600:
                    pts.pop(0)
                if len(pts) > 1 and (pts[-1][0] - pts[0][0]) / 3600 >= 6.0:
                    out[k] = max(0.0, pts[-1][1] - pts[0][1]) / ((pts[-1][0] - pts[0][0]) / 3600)
            self._burns = (self.samples, out)
        return self._burns[1]

    # ------------------------------------------------------------ v2 controller (docs/SCARCITY-V2.md §3)
    def hours_left(self, p):
        if p == "anthropic-api":
            return (self.grant_end - self.now) / 3600.0
        return (self.st[p]["reset"] - self.now) / 3600.0

    def control(self, trace):
        a = self.a
        # demand forecast: the last 24 h of routable work in base-model $-eq per hour, by kind
        while self.recent and self.recent[0][0] < self.now - 24 * 3600:
            self.recent.popleft()
        span = max(6.0, min(24.0, (self.now - a.start) / 3600.0)) if self.recent else 24.0
        flex = sum(x[3] for x in self.recent if x[1] in ("routed", "pin")) / span
        forced = collections.Counter()
        for x in self.recent:
            if x[1] == "degraded":
                forced[x[2]] += x[3] / span
        if not self.recent:
            flex, forced = a.prior_flex, collections.Counter({"codex": a.prior_forced_codex})
        pools = [p for p in POOLS if (self.api_on() if p == API else p in self.st)]
        f, H, owner_of = {}, {}, {}
        for p in pools:
            hl = max(0.25, self.hours_left(p) - 1.0)                  # never plan the last hour before a reset (floor.py)
            H[p] = hl
            used = self.st[p]["used"]
            owner_of[p] = self.owner.get(p, 0.0) * hl
            f[p] = used + owner_of[p] + forced[p] * hl / self.k[p]

        # The controller itself (#147 step 2): cortados_router/scarcity_v2.allocate, the module the router runs, not a
        # copy. Spend-down pools (budgets.json "spend_down": the API grant never refills) pace to their stop line first;
        # the rest are water-filled to one level L under the owner reserve (cap 95 − 0.5 × the owner's forecast).
        from cortados_router import scarcity_v2 as sv2
        sd = [p for p in pools if p in SPEND_DOWN and a.spend_down]
        al = sv2.allocate([{"pool": p, "sub": "all", "K": self.k[p], "H": H[p], "baseline_pct": f[p],
                            "owner_pct": owner_of[p], "spend_down": p in SPEND_DOWN,
                            "K_source": "grant" if p in SPEND_DOWN else "prior"} for p in pools],
                          flex, {"spend_down": a.spend_down})
        L = al["L"]
        rate = {p: al["pools"][p]["rate_eq_h"] for p in pools}
        cap = {p: al["pools"][p]["cap"] for p in pools}
        rest = [p for p in pools if p not in sd]
        end = {p: al["pools"][p]["F"] for p in rest}
        # a spend-down pool's forecast end: what it is actually absorbing (last 24 h, real models) carried to its end
        got = collections.Counter()
        for x in self.recent:
            got[x[2]] += x[4] / span
        for p in sd:
            end[p] = min(cap[p], self.st[p]["used"] + got[p] * H[p] / self.k[p])
        # burn-up (§4): a pool whose forecast end, at what it is ACTUALLY absorbing now (real models, last 24 h), stays
        # below the burn line runs its real work on the strongest model of the band window. Closed loop: the upgraded
        # calls raise the measured rate, the forecast crosses the line and burn-up switches off.
        burn = {}
        proj = {}
        for p in pools:
            proj[p] = min(100.0, f[p] + got[p] * H[p] / self.k[p]) if p not in sd else end[p]
            if a.policy == "v2-noburn":
                continue
            line = cap[p] - 1.0 if p in sd else min(a.burn_line, cap[p])
            if proj[p] < line and (p in sd or end[p] < line):
                burn[p] = 1.0
        # a Claude account's Fable week is its own quota: when it is forecast to lapse, Fable goes first in burn-up
        fable_burn = {}
        for p in CLAUDE_LANES:
            if p in pools and "fable" in self.st[p]:
                fg = sum(x[4] for x in self.recent if x[2] == p and x[5]) / span
                fproj = self.st[p]["fable"] + fg * H[p] / (self.k[p] * 0.5)
                fable_burn[p] = fproj < a.burn_line
        # drain: pools forecast to end below the drain line, inside the drain horizon, take queued backlog work
        drain = {}
        if a.policy == "v2":
            for p in pools:
                hl = self.hours_left(p)
                if p in sd:
                    pj, line, horizon = end[p], a.drain_line_sd, a.drain_horizon_sd_h
                else:
                    pj, line, horizon = max(proj[p], end[p]), a.drain_line, a.drain_horizon_h
                if p == "claude" and self.owner.get(p, 0.0) > 0:
                    continue                                  # never drain the account the owner is using (§6)
                if hl <= horizon and hl > 1.0 and pj < line and self.st[p]["used"] < cap[p]:
                    drain[p] = min(a.drain_max_eq_h, self.k[p] * (min(line, cap[p]) - pj) / H[p])
        self.ctrl = {"alloc": al, "L": L, "rate": rate, "f": f, "cap": cap, "end": end, "burn": burn, "drain": drain, "flex": flex,
                     "fable_burn": fable_burn, "proj": proj}
        if trace:
            self.trace.append({"t": time.strftime("%m-%d %H:%M", time.localtime(self.now)), "L": round(L, 1),
                               "flex_eq_h": round(flex, 1),
                               "used": {p: round(s["used"], 1) for p, s in self.st.items()},
                               "rate": {p: round(v, 1) for p, v in rate.items()},
                               "burn": sorted(burn), "proj": {p: round(v, 1) for p, v in proj.items()},
                               "fable_burn": sorted(k for k, v in fable_burn.items() if v),
                               "drain": {p: round(v, 1) for p, v in drain.items()}})


def grant_window(lanes):
    """The copied reading's grant window, None without a usable one (the grant ended or the lane is off)."""
    wins = (lanes.get(API) or {}).get("windows") or []
    g = wins[0] if wins else None
    return g if isinstance(g, dict) and g.get("reset_epoch") is not None and g.get("resets_in_h") is not None \
        and g.get("elapsed_pct") is not None else None


def history_lines(path):
    """(ts, lane, window name, used %) of every good row of a scarcity-history.jsonl copy. One line may hold one lane
    only (the per-lane scheduler)."""
    if not path:
        return
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                r = json.loads(line)
                ts, lanes = float(r["ts"]), (r.get("lanes") or {}).items()
            except Exception:
                continue
            for lane, v in lanes:
                for w in (v or {}).get("windows") or []:
                    try:
                        yield ts, lane, str(w[0]), float(w[1])
                    except (TypeError, ValueError, IndexError):
                        continue


def ledger_rows(sim, core, path, since):
    """(ts, pool id, $-eq) of the copied usage.db, priced and weighted as standard_usage does. By pool id rather than
    by lane, so an Antigravity turn explains its own group only."""
    con = open_db(path)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(usage)")}
        if not cols:
            return None
        lane = "lane" if "lane" in cols else "runtime"
        out = []
        for ts, ln, model, *tok in con.execute(
                f"SELECT ts, {lane}, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens "
                "FROM usage WHERE ts > ?", (since,)):
            pid = sim.pool_of(core, ln, model) if ln else None
            e = sim.su.eq_usd(PRICE.get(model) or CATALOG.get(model), sim.su.weighted_tokens(*tok))
            if pid and e is not None:
                out.append((float(ts), pid, e))
        return out
    finally:
        con.close()


def measure_owner(sim, core, a):
    """sim.owner (%/h per pool): measured by standard_usage.owner_direct_rates where the copied history has a span,
    else --owner-rate, else 0; every pool's source goes to sim.owner_rates and the notes."""
    pools = [p for p in sim.st if p != API]
    rates = {}
    ledger = ledger_rows(sim, core, a.usage_db, a.start - sim.su.OWNER_MAX_SPAN_H * 3600) if a.usage_db else None
    if ledger is None:
        sim.notes.append("no usage.db ledger: the owner's own use cannot be told from routed use, so no rate is measured")
    elif a.history:
        by_window = {(s["lane"], s["window"]): p for p, s in sim.st.items() if p != API}
        hist = [(ts, by_window[(lane, w)], w, used) for ts, lane, w, used in history_lines(a.history)
                if (lane, w) in by_window]
        rates = sim.su.owner_direct_rates(hist, ledger, {p: sim.k[p] for p in pools if sim.k.get(p)}, a.start)
    default, given = a.owner_rate.get(None), {p: v for p, v in a.owner_rate.items() if p}
    for p in pools:
        if p in rates:
            sim.owner_rates[p] = {"pct_per_h": rates[p], "source": "measured"}
        elif p in given or default is not None:
            sim.owner_rates[p] = {"pct_per_h": given.get(p, default), "source": "--owner-rate"}
        else:
            sim.owner_rates[p] = {"pct_per_h": 0.0, "source": "none"}
    sim.owner = {p: r["pct_per_h"] for p, r in sim.owner_rates.items()}

    def names(source):
        return ", ".join(f"{p} {r['pct_per_h']:g} %/h" for p, r in sim.owner_rates.items() if r["source"] == source)
    for source, text in (("measured", "owner rate measured from the history"),
                         ("--owner-rate", "owner rate from --owner-rate (no measurable span)"),
                         ("none", "owner rate 0: no measurable span and no --owner-rate")):
        if names(source):
            sim.notes.append(f"{text}: {names(source)}")
    ignored = sorted(p for p in given if p in rates)
    if ignored:
        sim.notes.append("owner rate: --owner-rate ignored for measured pools: " + ", ".join(ignored))


def check_paths(a):
    """The live-state guard (the shadow report's refuse_live) on every input and the output, before setup() drops the
    CORTADOS_* env; the output never goes into the copy's folders. Returns the reason to refuse, or None."""
    paths = [a.data, a.db, a.out] + [os.path.join(a.data, n) for n in ("scarcity.json", "unit-cost.json")] + [x for x in (a.history, a.api_ledger, a.usage_db, a.vendor_lanes) if x]
    for x in paths:
        why = refuse_live(Path(x))
        if why:
            return why
    out = Path(a.out).resolve()
    for d in {Path(a.data).resolve(), Path(a.db).resolve().parent}:
        if d == out.parent or d in out.parents:
            return f"--out {a.out} is inside the input folder {d}: the copy is read only, write the result elsewhere"
    for x in [a.db, os.path.join(a.data, "scarcity.json"), os.path.join(a.data, "unit-cost.json"), a.api_ledger,
              a.usage_db, a.vendor_lanes]:
        if not x:
            continue
        if not os.path.isfile(x):
            return f"no such file: {x}"
    return None


def open_db(path):
    """A copied database, read-only (mode=ro is right here: a separate process that never writes it, #99). A WAL-mode
    copy without a pending -wal is opened immutable, so sqlite leaves no -shm / -wal file in the copy's folder."""
    p = Path(path).resolve()
    wal = Path(str(p) + "-wal")
    still = "" if wal.exists() and wal.stat().st_size else "&immutable=1"
    return sqlite3.connect(p.as_uri() + "?mode=ro" + still, uri=True)


def setup(a):
    home = tempfile.mkdtemp(prefix="sv2-home-")
    for f in ("scarcity.json", "unit-cost.json"):
        shutil.copy(os.path.join(a.data, f), home)
    tables = tempfile.mkdtemp(prefix="sv2-tables-")
    shutil.copytree(os.path.join(a.repo, "tables"), tables, dirs_exist_ok=True)
    with open(os.path.join(tables, "accounts.json"), "w") as fh:
        json.dump({"claude": [{"id": "a", "config_dir": "/sim/acctA"}, {"id": "b", "config_dir": "/sim/acctB"}]}, fh)
    # The flag is set in the throwaway copy only. Shadow on otherwise: it changes no decision, and its controller runs
    # on the simulated pools (main), which tells the checks the pools with a qualifying route.
    rt = os.path.join(tables, "routing-table.json")
    with open(rt) as fh:
        t = json.load(fh)
    t["selection"].setdefault("scarcity_v2", {}).update(enabled=a.policy == "equal-pace", shadow=True)
    with open(rt, "w") as fh:
        json.dump(t, fh)
    for k in [k for k in os.environ if k.startswith("CORTADOS_")]:
        del os.environ[k]
    os.environ.update(CORTADOS_HOME=home, CORTADOS_ROUTER_TABLES=tables, CORTADOS_SCARCITY_REFRESH="off",
                      CORTADOS_API_CREDIT_CONFIG=os.path.join(home, "no-api-credit.json"),
                      CORTADOS_VENDOR_LANES_CONFIG=os.path.abspath(a.vendor_lanes) if a.vendor_lanes
                      else os.path.join(home, "no-vendor-lanes.json"))
    sys.path.insert(0, a.repo)


def tier_of(c, ref, use_case):
    t = 0
    for i, b in enumerate(BANDS[1:], start=1):
        r = (ref.get(b) or {}).get(use_case)
        if r is not None and c["index"] >= r:
            t = i
    return t


def keyed(values, flag, default_key, keys=None):
    """{key: number >= 0} of repeated [KEY=]NUMBER arguments; a bare number is default_key's."""
    out = {}
    for v in values or ():
        key, sep, num = v.rpartition("=")
        key = key if sep else default_key
        try:
            x = float(num)
        except ValueError:
            x = math.nan
        if not math.isfinite(x) or x < 0 or key == "" or (keys and key is not None and key not in keys):
            raise ValueError(f"{flag} {v}: needs [{'|'.join(keys) if keys else 'NODE'}=]NUMBER, a finite number >= 0")
        out[key] = x
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--compare", nargs="+", metavar="RESULT", help="print the per-pool table of these results; no replay")
    ap.add_argument("--repo")
    ap.add_argument("--data", help="folder with the copied scarcity.json and unit-cost.json")
    ap.add_argument("--db", help="the copied router.db (opened read-only)")
    ap.add_argument("--history", default=None,
                    help="scarcity-history.jsonl; default <data>/scarcity-history.jsonl when present, else none (noted)")
    ap.add_argument("--api-ledger", default=None,
                    help="api-credit-ledger.json; default <data>/api-credit-ledger.json when present")
    ap.add_argument("--policy", choices=("before", "equal-pace", "v2", "v2-nodrain", "v2-noburn"))
    ap.add_argument("--out")
    ap.add_argument("--start", type=float, default=None, help="epoch; default: the copied readings' fetch time")
    ap.add_argument("--end", type=float, default=None, help="epoch; default: the grant's last counting hour, or 7 days after --start when that is later")
    ap.add_argument("--demand-from", type=float, default=None, help="epoch; default: 7 days before --start")
    ap.add_argument("--k-claude", type=float, default=12.5, help="$-eq per 1 %% of a Claude Max 20x week")
    ap.add_argument("--k-codex", type=float, default=11.0, help="$-eq per 1 %% of the Codex week")
    ap.add_argument("--usage-db", default=None,
                    help="the copied usage.db ledger; default <data>/usage.db when present, else no owner rate is measured")
    ap.add_argument("--owner-rate", action="append", metavar="[POOL=]RATE",
                    help="the owner's own use in %% of the window per hour, only for pools without a measurable span in the "
                         "history (a bare RATE: every such pool); repeatable")
    ap.add_argument("--local-capacity-eq-h", action="append", metavar="[NODE=]EQ",
                    help="a local node as a capacity pool of EQ $-eq per hour (bare: node pro); repeatable")
    ap.add_argument("--vendor-lanes", default=None,
                    help="a COPY of vendor-lanes.json: which Cursor / Antigravity routes are served (default: none)")
    ap.add_argument("--stop-usd", type=float, default=None, help="default: the copied reading's stop_line_usd")
    ap.add_argument("--start-spent", type=float, default=None, help="grant $ spent at --start; default: the reading's")
    ap.add_argument("--burn-line", type=float, default=85.0)
    ap.add_argument("--drain-line", type=float, default=90.0)
    ap.add_argument("--drain-horizon-h", type=float, default=48.0)
    ap.add_argument("--drain-max-eq-h", type=float, default=15.0, help="$-eq per hour a pool's drain queue can run")
    ap.add_argument("--drain-line-sd", type=float, default=99.0, help="drain line of a spend-down pool (%% of its stop line)")
    ap.add_argument("--drain-horizon-sd-h", type=float, default=96.0)
    ap.add_argument("--no-spend-down", dest="spend_down", action="store_false")
    ap.add_argument("--no-api-history", dest="api_history", action="store_false",
                    help="leave the grant's window out of the simulated history (the design doc's 2026-11-24 runs)")
    ap.add_argument("--gap", type=float, nargs=2, default=None,
                    help="epochs of a hole in the copied route log to fill from two days earlier (default none)")
    ap.add_argument("--prior-flex", type=float, default=20.0)
    ap.add_argument("--prior-forced-codex", type=float, default=2.0)
    a = ap.parse_args()
    if a.compare:
        why = next((w for w in (refuse_live(Path(x)) for x in a.compare) if w), None)   # every input, before any open
        if why:
            print(why, file=sys.stderr)
            return 2
        print(compare([json.load(open(x)) for x in a.compare]))
        return 0
    missing = [n for n in ("repo", "data", "db", "policy", "out") if not getattr(a, n)]
    if missing:
        ap.error("needs " + ", ".join("--" + n for n in missing) + " (or --compare)")
    try:
        a.owner_rate = keyed(a.owner_rate, "--owner-rate", None,
                             ("claude", "claude#b", "codex", "cursor", "antigravity:gemini", "antigravity:claude-gpt"))
        a.local_capacity = keyed(a.local_capacity_eq_h, "--local-capacity-eq-h", "pro")
    except ValueError as exc:
        ap.error(str(exc))
    if a.gap and not any(a.gap):
        a.gap = None
    notes = []
    if a.history is None:
        d = os.path.join(a.data, "scarcity-history.jsonl")
        a.history = d if os.path.isfile(d) else ""
    if a.history and not os.path.isfile(a.history):
        print(f"no such file: {a.history}", file=sys.stderr)
        return 2
    if not a.history:
        notes.append("no scarcity-history.jsonl: readings from scarcity.json only (no burn rates before the first "
                     "simulated samples)")
    if a.api_ledger is None:
        d = os.path.join(a.data, "api-credit-ledger.json")
        a.api_ledger = d if os.path.isfile(d) else ""
    if a.usage_db is None:
        d = os.path.join(a.data, "usage.db")
        a.usage_db = d if os.path.isfile(d) else ""
    why = check_paths(a)
    if why:
        print(f"refused: {why}", file=sys.stderr)
        return 2
    src = json.load(open(os.path.join(a.data, "scarcity.json")))
    a.start = a.start or float(src["fetched_at"])
    g = grant_window(src["lanes"])
    a.end = a.end or max(a.start + WEEK, float(g["reset_epoch"]) if g else 0.0)
    if a.demand_from is None:
        a.demand_from = a.start - WEEK
    if a.stop_usd is None and g is not None and float(g["reset_epoch"]) > a.start:
        a.stop_usd = float(src["lanes"][API].get("stop_line_usd") or 0) or None
        if a.stop_usd is None:
            print("the copied reading has no stop_line_usd for the grant: pass --stop-usd", file=sys.stderr)
            return 2
    setup(a)

    real_time = time.time
    from cortados_router import core
    from cortados_router import scarcity_v2 as sv2
    from cortados_router import standard_usage as su
    from cortados_router.provider import routing as prouting
    CATALOG.update(su.prices_from_scores(core.model_scores()))
    sc = core._scarcity_module()
    sim = Sim(a, sc, core.scarcity_v2_cfg(), sc.unit_costs() or {}, notes)
    time.time = lambda: sim.now
    sc.current = lambda *x, **k: sim.reading
    sc.recent_burn_rates = lambda *x, **k: sim.burns()
    # Every policy's controller (routing or shadow) plans on the simulated readings; pick() also tells which pools had
    # a qualifying route. Both stay the shipped functions: only their input and a record of their call are added.
    core.standard_usage_pools = sim.pools
    shipped_pick = sv2.pick

    def recorded_pick(base_price, *x, **k):
        sim.qual[int(sim.now // 3600)].update(base_price)
        return shipped_pick(base_price, *x, **k)
    sv2.pick = recorded_pick
    measure_owner(sim, core, a)
    for n in notes:
        print("note: " + n, file=sys.stderr)
    served = prouting.served_routes(core)
    claude_models = sorted({m for p, m in served if p.split("#", 1)[0] == "claude-cli"})
    api_pairs = tuple(("anthropic-api", m) for m in claude_models)
    t = core.table()
    ref = core.model_scores()["reference_index"]

    con = open_db(a.db)
    have = {r[1] for r in con.execute("PRAGMA table_info(routes)")}
    more = [c for c in ("engine", "band_window", "office_run") if c in have]
    rows = con.execute("select turn_id, ts, band, degraded, lane, model, answers, tok_input, tok_output, "
                       "tok_cache_read, tok_cache_write" + "".join(", " + c for c in more) +
                       " from routes where ts >= ? and ts < ? order by ts",
                       (a.demand_from, a.demand_from + WEEK)).fetchall()
    con.close()
    week1 = a.demand_from + WEEK
    copied = list(rows)                                                # the week as logged, before any gap fill
    if a.gap:
        # The copied log has no rows at all from gap[0] to gap[1] (#143 audit). Fill it with the same hours two days
        # earlier, so the replayed week is not 27 % short; each copy is a distinct conversation (its own split key).
        g0, g1 = a.gap
        fill = [(r[0] + ":gapfill",) + (r[1] + 2 * 86400,) + tuple(r[2:]) for r in rows if g0 - 2 * 86400 <= r[1] < g1 - 2 * 86400]
        rows = sorted(rows + fill, key=lambda r: r[1])
    med = {}
    for r in rows:
        w = weighted(*r[7:11])
        if w:
            med.setdefault(r[2], []).append(w)
    med = {b: sorted(v)[len(v) // 2] for b, v in med.items()}
    shown = [p for p in POOLS] + [p for p in sim.st if p not in POOLS]
    actual = actual_share(copied, med, a, sim, core, shown)

    def log(ts, r, lane, model):
        sim.log_row(ts, lane, model, r[2], r[3], weighted(*r[7:11]) or med.get(r[2], 0), dict(zip(more, r[11:])))
    for r in copied:                                                   # the live demand forecast at --start: its last 24 h
        if a.start - 86400 <= r[1] < a.start and r[4]:
            log(r[1], r, sim.pool_of(core, r[4], r[5]) or r[4], r[5])
    sim.sample()
    start_pools = sim.pools()[0]
    stream = []
    for shift in (WEEK, 2 * WEEK):
        for r in rows:
            ts = r[1] + shift
            if a.start <= ts < a.end and (shift == WEEK or ts >= week1 + WEEK):
                stream.append((ts, shift, r))
    stream.sort(key=lambda x: x[0])
    t0 = real_time()
    out_calls = []
    for ts, shift, r in stream:
        sim.advance(ts)
        tid, _, band, degraded, lane, model, ans = r[:7]
        key = f"{tid}:{int(shift)}"
        w = weighted(*r[7:11]) or med.get(band, 0)
        if (lane or "").startswith("local"):                           # local-pro, local-pc: no subscription pool
            out_calls.append({"kind": "local", "band": band, "pool": "local", "model": model})
            sim.local_eq[sim.pool_of(core, lane, model)] += w * CATALOG.get(model, 0.0) / 2.0 / 1e6
            log(ts, r, lane, model)
            continue
        if band == "pin":
            fam = model or ""
            own = sim.pool_of(core, lane, fam)
            if own is not None and sim.st[own]["lane"] in ("cursor", "antigravity"):
                pool = own                                             # a vendor pin has one lane
            elif fam.startswith("claude"):
                pool = pick_pin_account(sim, core, a, fam, key)
                if pool is None:
                    out_calls.append({"kind": "pin", "band": "pin", "pool": None, "model": fam})
                    continue
            else:
                pool = "codex"
            sim.charge(pool, fam, w, "pin")
            log(ts, r, pool, fam)
            sim.recent.append((sim.now, "pin", pool, eq_usd(fam, w), eq_usd(fam, w), "fable" in fam))
            sim.mix[("pin", pool, fam)] += 1
            out_calls.append({"kind": "pin", "band": "pin", "pool": pool, "model": fam})
            continue
        if degraded:
            sim.charge("codex", "gpt-6.1-sol", w, "degraded")
            log(ts, r, "codex", "gpt-6.1-sol")
            sim.recent.append((sim.now, "degraded", "codex", eq_usd("gpt-6.1-sol", w), eq_usd("gpt-6.1-sol", w), False))
            sim.mix[("R2*", "codex", "gpt-6.1-sol")] += 1
            out_calls.append({"kind": "degraded", "band": "R2", "pool": "codex", "model": "gpt-6.1-sol"})
            continue
        answers = json.loads(ans)
        allowed = served + (api_pairs if sim.api_on() else ())
        if a.policy in ("before", "equal-pace"):
            res = core.resolve({"answers": answers, "degraded": False}, "interactive", input_fit={"input_tokens": 40000},
                               allowed_routes=allowed, execution=True, accounts_aware=True, split_key=key)
            ch = res["chosen"] or {}
            m = ch.get("model")
            pool = sim.pool_of(core, ch["lane"], m) if ch else None
            base_m = m
            rb = res["band"]
        else:
            res = core.resolve({"answers": answers, "degraded": False}, "interactive", input_fit={"input_tokens": 40000},
                               allowed_routes=allowed, execution=True, accounts_aware=True)
            pool, m, base_m, rb = v2_choose(sim, core, t, ref, a, res, answers, allowed, key)
        if pool is None:
            out_calls.append({"kind": "routed", "band": rb, "pool": None, "model": None})
            continue
        sim.charge(pool, m, w, "routed")
        log(ts, r, pool, m)
        sim.recent.append((sim.now, "routed", pool, eq_usd(base_m or m, w), eq_usd(m, w), "fable" in (m or "")))
        sim.mix[(rb, pool, m)] += 1
        out_calls.append({"kind": "routed", "band": rb, "pool": pool, "model": m, "base": base_m,
                          "D": res.get("D"), "work_kind": answers.get("work_kind")})
    sim.advance(a.end)
    for pid, s in sim.st.items():
        if pid != API:
            sim.window_ends.append((pid, "all (open at end)", sim.now, round(s["used"], 1)))
    pace, level = pace_of(sim, sv2, start_pools)
    result = {
        "policy": a.policy, "start": a.start, "end": a.end, "calls": len(stream), "elapsed_s": round(real_time() - t0),
        "params": {k: v for k, v in vars(a).items() if k not in ("repo", "data", "db", "out", "history", "api_ledger", "usage_db", "vendor_lanes",
                                                                   "compare")},
        "window_ends": [{"lane": l, "window": w, "at": time.strftime("%m-%d %H:%M", time.localtime(t_)), "used_pct": u}
                        for l, w, t_, u in sim.window_ends],
        "api_spent_usd": round(sim.st["anthropic-api"]["spent"], 2),
        "api_stop_usd": sim.stop_usd,
        "notes": notes,
        "actual_7d": actual,
        "replay_share": share_of(non_drain_eq(sim.eq_by_pool_kind), shown),
        "projected_end": projected_end(sim),
        "owner_rates": sim.owner_rates,
        "pace": pace,
        "level": level,
        "idle_room": idle_room(sim.ticks, sim.qual, sim.worked),
        "idle_evidence": idle_evidence(sim.ticks, sim.qual),
        "ticks": {lane: {"interval_s": sim.interval[lane], "samples": len(v), "fetched_at": v[:50]}
                  for lane, v in sim.fetched.items()},
        "pins_by": dict(sim.pins_by),
        "local_eq": {p: round(v, 2) for p, v in sim.local_eq.items()},
        "eq_by_pool_kind": {f"{p}|{k}": round(v, 1) for (p, k), v in sim.eq_by_pool_kind.items()},
        "calls_by_pool": dict(sim.calls_by_pool),
        "drain_eq": {p: round(v, 1) for p, v in sim.drain_eq.items()},
        "drain_hours": {p: round(v, 1) for p, v in sim.drain_hours.items()},
        "mix": [{"band": b, "pool": p, "model": m, "calls": n} for (b, p, m), n in sorted(sim.mix.items(), key=str)],
        "trace": sim.trace,
        "api_path": sim.api_path,
    }
    json.dump(result, open(a.out, "w"), indent=1)
    print(f"{a.policy}: {len(stream)} calls in {result['elapsed_s']} s -> {a.out}", file=sys.stderr)
    return 0


def non_drain_eq(by_kind):
    """$-eq per pool of the replayed calls (routed, pins, degraded), every kind summed; drain work left out."""
    eq = collections.Counter()
    for (p, k), v in by_kind.items():
        if k != "drain":
            eq[p] += v
    return eq


def share_of(eq, pools):
    """{pool: {"eq": $-eq, "share": % of these pools' total}}."""
    tot = sum(eq.get(p, 0.0) for p in pools)
    return {p: {"eq": round(eq.get(p, 0.0), 1), "share": round(100.0 * eq.get(p, 0.0) / tot, 1) if tot else None}
            for p in pools}


def actual_share(rows, med, a, sim, core, pools):
    """The copied week as it was actually routed: $-eq per pool. Subscription pools from the rows' own tokens (a row
    without tokens at its band's median, as the replay does); the grant from the API ledger's real spend over the same
    days when given (its routes rows carry no token counts), else from the rows like the others."""
    eq = collections.Counter()
    filled = 0
    for r in rows:
        lane, model = r[4], r[5]
        lane = lane if lane in POOLS else sim.pool_of(core, lane, model)
        if lane not in pools:
            continue
        w = weighted(*r[7:11])
        if not w:
            filled += 1
            w = med.get(r[2], 0)
        eq[lane] += eq_usd(model, w)
    out = {"pools": share_of(eq, pools), "median_filled_rows": filled, "api_from": "routes rows (median-filled)"}
    if a.api_ledger:
        days = json.load(open(a.api_ledger)).get("days") or {}
        lo = time.strftime("%Y-%m-%d", time.localtime(a.demand_from))
        hi = time.strftime("%Y-%m-%d", time.localtime(a.demand_from + WEEK))
        eq["anthropic-api"] = sum(float((v or {}).get("spent_usd") or 0.0) for d, v in days.items() if lo <= d <= hi)
        out["pools"] = share_of(eq, pools)
        out["api_from"] = f"API ledger, local days {lo} .. {hi}"
    return out


def projected_end(sim):
    """Each pool's used % where its current window ends in the replay: the first recorded reset inside the replay, else
    the value open at the replay's end; the grant: spent / stop line at the end."""
    out = {}
    for lane, w, _t, u in sim.window_ends:
        if w in ("all", "all (open at end)") and lane not in out:
            out[lane] = {"used_pct": u, "at": "reset" if w == "all" else "open at end"}
    if sim.has_grant:
        out[API] = {"used_pct": round(100.0 * sim.st[API]["spent"] / sim.stop_usd, 1), "at": "grant end"}
    hours = max(1e-9, (sim.now - sim.a.start) / 3600.0)
    for node, c in sorted(sim.local.items()):
        got = sim.local_eq.get("local:" + node, 0.0)
        out["local:" + node] = {"used_pct": round(100.0 * got / (c * hours), 1) if c > 0 else None,
                                "at": "share of its capacity (logged local calls)"}
    return out


def pace_of(sim, sv2, start_pools):
    """({pool: its window that projected_end reports, taken apart}, the reference water level).
      end_pct       used % at the window's end: recorded, or for a window still open at the replay's end its used % plus
                    the owner's rate and the last 24 h of routed work carried to its reset;
      owner_pct / routed_pct   points of the window the owner / routed work added (to end_pct);
      baseline_pct  owner only: where the window would end with no routed work at all (E-H's f).
    level["L"]: the shipped allocate on the readings at --start with the replay's MEAN flexible and forced demand (one
    figure for the whole run: the running L drops to 0 in quiet hours and would exclude every pool from check 1)."""
    hours = max(1e-9, (sim.now - sim.a.start) / 3600.0)
    kinds = collections.Counter()
    for (p, kind), v in sim.eq_by_pool_kind.items():
        forced = kind == "degraded" or (kind == "pin" and sim.su.base_lane(p) not in ("claude", API))
        kinds["" if kind == "drain" else p if forced else "flex"] += v
    ref = []
    for p in start_pools:
        if p.get("baseline_pct") is not None:
            o = sim.owner.get(p["pool"], 0.0) * p["H"]
            g = kinds[p["pool"]] / hours * p["H"] / p["K"] if p["K"] else 0.0
            p = {**p, "baseline_pct": p["used_pct"] + o + g}
        ref.append(p)
    al = sv2.allocate(ref, kinds["flex"] / hours, sim.cfg)
    qualified = set().union(*sim.qual.values()) if sim.qual else set()
    absorbing = sim.demand()["absorbing_eq_h"]
    out = {}
    for pid, s in sim.st.items():
        plan = al["pools"].get(pid)
        row = {"qualified": pid in qualified, "planned": plan is not None, "spend_down": pid == API,
               "cap": plan["cap"] if plan else None}
        if pid == API:
            if not sim.has_grant:
                continue
            end = 100.0 * s["spent"] / sim.stop_usd
            start = 100.0 * sim.start_spent / sim.stop_usd
            row.update(at="grant end", start_pct=start, end_pct=end, owner_pct=0.0, routed_pct=end - start,
                       baseline_pct=start)
        else:
            rate = sim.owner.get(pid, 0.0)
            w = sim.closed.get(pid)
            if w is not None:
                row.update(at="reset", start_pct=w["start"], end_pct=w["used"], owner_pct=w["owner"],
                           routed_pct=w["routed"], baseline_pct=w["start"] + rate * (w["t1"] - w["t0"]) / 3600.0)
            else:
                left = (s["reset"] - sim.now) / 3600.0
                routed = absorbing.get(pid, 0.0) / sim.k[pid] * left if sim.k.get(pid) else 0.0
                more = rate * left + routed
                fit = min(1.0, max(0.0, 100.0 - s["used"]) / more) if more > 0 else 0.0
                row.update(at="open at end, projected", start_pct=s["start"], end_pct=s["used"] + more * fit,
                           owner_pct=s["owner"] + rate * left * fit, routed_pct=s["routed"] + routed * fit,
                           baseline_pct=s["start"] + rate * (s["reset"] - s["t0"]) / 3600.0)
        out[pid] = {k: round(v, 2) if isinstance(v, float) else v for k, v in row.items()}
    return out, {"L": al["L"], "flex_eq_h": al["flex_eq_h"], "overflow_eq_h": al["overflow_eq_h"],
                 "excluded": al["excluded"]}


ROOM_PTS = 5.0                         # check 2: more than this under its cap is room
SPREAD_PTS = 5.0                       # check 1


def idle_room(ticks, qual, worked):
    """Check 2's hours, as the plan states it: a pool with a qualifying route in the hour and cap - F > 5 while any other
    pool was over its cap in the same hour. `over_took_work`: an over-cap pool also took a call in that hour (a pool the
    owner alone pushed over its cap, and the router left alone, reads False). Capacity pools have no cap."""
    room, over = collections.defaultdict(dict), collections.defaultdict(set)
    for hour, pools in ticks:
        for p, v in pools.items():
            if v.get("cap") is None or v.get("F") is None:
                continue
            left = v["cap"] - v["F"]
            if left > ROOM_PTS:
                room[hour][p] = max(left, room[hour].get(p, 0.0))
            if left < 0:
                over[hour].add(p)
    out = []
    for hour in sorted(room):
        for p, left in sorted(room[hour].items()):
            others = sorted(over[hour] - {p})
            if others and p in qual.get(hour, ()):
                out.append({"hour": hour * 3600, "pool": p, "room": round(left, 1), "over": others,
                            "over_took_work": bool(set(others) & set(worked.get(hour, ())))})
    return out


def idle_evidence(ticks, qual):
    """What check 2 had to look at: the readings taken, the pools with a qualifying route, the pools with a cap and a
    forecast end, and the hours in which such a pool had a qualifying route next to another measured one."""
    measured = collections.defaultdict(set)
    for hour, pools in ticks:
        measured[hour].update(p for p, v in pools.items() if v.get("cap") is not None and v.get("F") is not None)
    hours = [h_ for h_, m in measured.items() if len(m) >= 2 and m & set(qual.get(h_, ()))]
    return {"ticks": len(ticks), "qualified": sorted(set().union(*qual.values())) if qual else [],
            "measured": sorted(set().union(*measured.values())) if measured else [], "hours": len(hours)}


def hour_label(epoch):
    return time.strftime("%m-%d %H:00", time.localtime(epoch))


def check_spread(r):
    """Check 1 (plan stage 4, review round 1 E-H): (lines, verdict PASS | FAIL | n/a)."""
    L, ends, out = float((r.get("level") or {}).get("L") or 0.0), {}, []
    for p, v in r["pace"].items():
        why = None
        if v["spend_down"]:
            why = "spend-down, paced to its stop line"
        elif not v["planned"]:
            why = "not planned (no size)"
        elif not v["qualified"]:
            why = "no qualifying demand"
        elif v["baseline_pct"] >= min(L, v["cap"]):
            why = f"the owner alone brings it to {v['baseline_pct']:.1f} %, at or over the level {min(L, v['cap']):.1f} %"
        if why:
            out.append(f"{pool_name(p)} ({why})")
        else:
            ends[p] = v["end_pct"]
    head = f"check 1 ({r['policy']}), pools end within {SPREAD_PTS:g} points: "
    if len(ends) < 2:
        verdict = "n/a"
        line = head + "n/a (insufficient evidence: " + (f"only {pool_name(next(iter(ends)))} has" if ends else "no pool has") + \
            " qualifying demand to compare)"
    else:
        spread = max(ends.values()) - min(ends.values())
        verdict = "PASS" if round(spread, 2) <= SPREAD_PTS else "FAIL"
        line = head + ", ".join(f"{pool_name(p)} {e:.1f}" for p, e in ends.items()) + \
            f"; spread {spread:.1f} points: {verdict}"
    return [line] + (["  excluded: " + "; ".join(out)] if out else []), verdict


def check_idle(r):
    """Check 2 (plan stage 4): (lines, verdict). Every hour listed, one line per pool with room; nothing to look at is
    n/a, never a PASS."""
    idle, ev = r["idle_room"], r.get("idle_evidence") or {}
    head = f"check 2 ({r['policy']}), no unused pool while another was over its cap: "
    if not idle:
        why = ("no readings in the replay" if not ev.get("ticks") else
               "no qualifying demand" if not ev.get("qualified") else
               "no measurable pool (none with a cap and a forecast end)" if not ev.get("measured") else
               "only one measurable pool: " + pool_name(ev["measured"][0]) if len(ev["measured"]) < 2 else
               "no hour with a reading and qualifying demand on a measured pool" if not ev.get("hours") else None)
        if why:
            return [head + f"n/a (insufficient evidence: {why})"], "n/a"
        return [head + f"PASS ({ev['hours']} hours with qualifying demand)"], "PASS"
    lines = [head + f"FAIL ({len({x['hour'] for x in idle})} hours; in "
             f"{len({x['hour'] for x in idle if x['over_took_work']})} of them an over-cap pool also took routed work)"]
    for p in sorted({x["pool"] for x in idle}):
        mine = [x for x in idle if x["pool"] == p]
        lines.append(f"  {pool_name(p)} had room: " + ", ".join(
            f"{hour_label(x['hour'])} (over: {', '.join(pool_name(q) for q in x['over'])})" for x in mine))
    return lines, "FAIL"


def overall(verdicts):
    """FAIL on any finding; PASS only when every check had evidence and passed; n/a otherwise."""
    return "FAIL" if "FAIL" in verdicts else "PASS" if set(verdicts) == {"PASS"} else "n/a (insufficient evidence)"


POOL_NAMES = {"claude": "Claude A", "claude#b": "Claude B", "codex": "Codex", "anthropic-api": "API grant",
              "cursor": "Cursor", "antigravity:gemini": "Antigravity gemini",
              "antigravity:claude-gpt": "Antigravity claude-gpt"}


def pool_name(p):
    return POOL_NAMES.get(p, p)


def compare(results):
    """Per pool: the actual 7-day share, each policy's replay share and projected end; then the equal-usage checks of
    §9, and for today (`before`) and `equal-pace` the stage-4 table and its two checks (step 2: within ±2 points, step 3: v2 without drain within ±3). On a copy other than §8's, the §8 numbers
    themselves cannot be reproduced; the check is the one §0 states: B and Codex end within the band of each other."""
    by = {r["policy"]: r for r in results}
    first = results[0]
    cols = list(by)
    lines = [f"actual 7-day share: {first['actual_7d'].get('api_from')}; "
             f"{first['actual_7d'].get('median_filled_rows', 0)} rows without tokens filled at their band's median"]
    for r in results:
        for n in r.get("notes") or []:
            lines.append(f"note ({r['policy']}): {n}")
    head = f"{'pool':24s} {'actual 7d':>9s} " + " ".join(f"{c + ' share':>16s}" for c in cols) + "  " + \
        " ".join(f"{c + ' end %':>16s}" for c in cols)
    lines.append(head)
    fmt = lambda x: "-" if x is None else f"{x:.1f}"
    names = list(dict.fromkeys(p for r in results for k in ("replay_share", "projected_end") for p in r[k]))
    for p in names:
        act = (first["actual_7d"]["pools"].get(p) or {}).get("share")
        sh = [(by[c]["replay_share"].get(p) or {}).get("share") for c in cols]
        en = [by[c]["projected_end"].get(p, {}).get("used_pct") for c in cols]
        lines.append(f"{pool_name(p):24s} {fmt(act):>9s} " + " ".join(f"{fmt(x):>16s}" for x in sh) + "  " +
                     " ".join(f"{fmt(x):>16s}" for x in en))
    for c, band in (("v2", 2.0), ("v2-nodrain", 3.0)):
        if c not in by:
            continue
        e = by[c]["projected_end"]
        b, x = e.get("claude#b", {}).get("used_pct"), e.get("codex", {}).get("used_pct")
        if b is None or x is None:
            lines.append(f"check {c} ±{band:g}: n/a (a pool has no end)")
            continue
        lines.append(f"check {c}: Claude B {b:.1f} % vs Codex {x:.1f} % at their window ends, gap {abs(b - x):.1f} "
                     f"points: {'PASS' if abs(b - x) <= band else 'FAIL'} (±{band:g})")
    paced = [(label, by[c]) for label, c in (("today", "before"), ("equal-pace", "equal-pace"))
             if c in by and "pace" in by[c]]
    if paced:
        lines += ["", "end of window (% used; a window open at the replay's end is projected to its reset), of which points "
                  "added by the owner and by routed work in the replay:"]
        lines.append(f"{'pool':24s} " + "  ".join(f"{label + ' end %':>16s} {'owner':>6s} {'routed':>7s}" for label, _ in paced))
        for p in dict.fromkeys(p for _, r in paced for p in r["pace"]):
            vs = [r["pace"].get(p) or {} for _, r in paced]
            lines.append(f"{pool_name(p):24s} " + "  ".join(
                f"{fmt(v.get('end_pct')):>16s} {fmt(v.get('owner_pct')):>6s} {fmt(v.get('routed_pct')):>7s}" for v in vs))
        for _, r in paced:
            (l1, v1), (l2, v2) = check_spread(r), check_idle(r)
            lines += l1 + l2 + [f"overall ({r['policy']}): {overall((v1, v2))}"]
    return "\n".join(lines)


def pick_pin_account(sim, core, a, model, key):
    health = core.lane_health()
    fable = "fable" in model
    cands = []
    for i, lane in enumerate(CLAUDE_LANES):
        if lane not in sim.st:
            continue
        hrow = health.get(lane) or {}
        if fable and "fable" in (hrow.get("pools") or {}):
            hrow = hrow["pools"]["fable"]
        if not hrow.get("ok", True):
            continue
        cands.append((lane, i, hrow))
    if not cands:
        return None
    sim.qual[int(sim.now // 3600)].update(x[0] for x in cands)
    if a.policy == "equal-pace" and hasattr(core, "scarcity_v2_account_weights"):
        live = {x[0] for x in cands}
        accounts = [x for x in core._vendor_accounts("claude", "claude", "claude-cli") if x["lane"] in live]
        got = core.scarcity_v2_account_weights(model, accounts, key)
        if got.get("pick"):
            sim.pins_by["controller"] += 1
            return got["pick"]
        sim.pins_by["static rank: " + ("controller failed" if got.get("error") else "no planned pool")] += 1
    if a.policy in ("before", "equal-pace"):
        demote, expiring = core.static_thresholds()
        cands.sort(key=lambda x: core.static_scarcity_rank(x[2], demote, expiring) + (x[1],))
        return cands[0][0]
    # v2 (§5): the same controller as routed work; A gets a pin only by the share its rate earns
    rate = sim.ctrl.get("rate") or {}
    weights = {lane: rate.get(lane, 0.0) / price_of(model) for lane, _, _ in cands}
    pick = split_pick(key, weights)
    if pick:
        return pick
    end, cap = sim.ctrl.get("end") or {}, sim.ctrl.get("cap") or {}
    return min(cands, key=lambda x: (end.get(x[0], 0) - cap.get(x[0], 95), x[1]))[0]


def v2_choose(sim, core, t, ref, a, res, answers, allowed, key):
    band, D, req = res["band"], res.get("D"), res.get("required_index")
    use_case = None
    cands = core.scored_candidates(t, band, answers.get("work_kind"), True, api_lane=True)
    if not cands:
        ch = res["chosen"] or {}
        return ch.get("lane"), ch.get("model"), ch.get("model"), band
    use_case = cands[0]["use_case"]
    rows = []
    for c in cands:
        prov = "codex-cli" if c["provider"] == "openai-codex" else c["provider"]
        if (prov, c["model"]) not in allowed or c["lane"] not in POOLS:
            continue
        rows.append(dict(c, provider=prov))
    seen, uniq = set(), []
    for c in rows:
        if (c["lane"], c["model"]) not in seen:
            seen.add((c["lane"], c["model"]))
            uniq.append(c)
    rows = uniq
    health = core.lane_health()
    def ok(c):
        hrow = health.get(c["lane"]) or {}
        if "fable" in c["model"] and "fable" in (hrow.get("pools") or {}):
            hrow = hrow["pools"]["fable"]
        return hrow.get("ok", True)
    rows = [c for c in rows if ok(c)]
    if core.api_lane_refusal({"answers": answers, "degraded": False},
                             (t.get("selection") or {}).get("api_credit_lane") or {}):
        rows = [c for c in rows if c["lane"] != "anthropic-api"]
    floor_g = float(t["selection"].get("interactive_min_general_index", 0))
    if any(c["general"] >= floor_g for c in rows):
        rows = [c for c in rows if c["general"] >= floor_g]
    if req is None:
        req = 0.0
    target = req if any(c["index"] >= req for c in rows) else max((c["index"] for c in rows), default=0)
    q = [c for c in rows if c["index"] >= target]
    cw = t["selection"].get("ceiling_work") or {}
    if cw.get("require_frontier") and core.ceiling_work_applies(cw, use_case, D) and any(c.get("ceiling") for c in q):
        q = [c for c in q if c.get("ceiling")]
    if not q:
        return None, None, None, band
    by_pool = collections.defaultdict(list)
    for c in q:
        by_pool[c["lane"]].append(c)
    base = {p: min(cs, key=lambda c: (c["price"] or 99, -c["index"])) for p, cs in by_pool.items()}
    # The router's own pick (scarcity_v2.pick with core.split_pick on the conversation id), on the sim's allocation:
    # weights rate / base price, the all-zero fallback and its tie-break exactly as core.resolve runs them.
    from cortados_router import scarcity_v2 as sv2
    al = sim.ctrl.get("alloc")
    pk = sv2.pick({p: base[p]["price"] for p in by_pool}, key, al, core.split_pick) if al else None
    pick = pk["pool"] if pk else None
    if pick is None:                               # no allocation yet, or no planned pool: today's first route stands
        ch = res["chosen"] or {}
        return ch.get("lane"), ch.get("model"), ch.get("model"), band
    b0 = base[pick]
    m = b0
    if (sim.ctrl.get("burn") or {}).get(pick):
        # burn-up (§4): the strongest model of the band window (every candidate here already clears the requirement);
        # a model on a separately metered pool forecast to lapse (the account's Fable week) first
        bi = BANDS.index(band) if band in BANDS else 2
        fb = (sim.ctrl.get("fable_burn") or {}).get(pick, False)
        window = [c for c in by_pool[pick] if tier_of(c, ref, use_case) <= max(bi + 1, tier_of(b0, ref, use_case))]
        if window:
            m = max(window, key=lambda c: (fb and "fable" in c["model"], c["general"], c["price"] or 0))
    return pick, m["model"], b0["model"], band


if __name__ == "__main__":
    sys.exit(main())
