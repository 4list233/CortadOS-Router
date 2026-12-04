"""Scarcity v2 step 1 (docs/SCARCITY-V2.md §2, issue #147): one standardized usage figure per pool.

The live split (selection.standard_usage_split: core.standard_usage_split, room_per_h) and the v2 controller in shadow
(scarcity_v2.py) read it; `python3 -B cortados_router/core.py
standard` prints it. Pure functions take their inputs as arguments; the `inputs()` reader is cache-only (it never opens
a vendor CLI, never writes, and reads router.db / usage.db through read-only connections).

A POOL is one quota that resets as a unit. Its standardized usage is in % of its binding long window, and its size is
in one currency, $-eq (API list-price dollars), so pools of different vendors and window lengths compare:

  $-eq of a call  weighted tokens × the model's blended $/1M ÷ 2, weighted = input + 5 × output + 0.1 × cache read +
                  1.25 × cache write (Anthropic's list price for Claude models; the same convention for Codex models).
  K_p             the pool's size in $-eq per 1 % of its window. The API grant: its stop line / 100 (no estimate).
                  A subscription: the table's prior (owner 2026-11-24: 12.5 per Claude account, 11 for Codex), or a
                  learned value (unitcost.py `eq_per_pct`) when that is not a lower bound, or is a lower bound above the
                  prior (the prior is then too small).
  u_p             used % now (the vendor's own reading; the grant: 100 × spent / stop line).
  H_p             hours until the pool stops being usable for planning: its reset minus the hour the provider's quota
                  floor already forbids (floor.STOP_HOURS_BEFORE_RESET), at least 0.25.
  o_p             the owner's own use forecast until the reset (%): his direct use of the login (the % the pool moved
                  beyond what the provider's ledger explains) plus his routed orchestrator sessions, forecast over the
                  pools of their band window (owner 2026-11-24 evening, item 9: not tied to one account).
  g_p             forced demand forecast until the reset (%): work that may run only on this pool (degraded S1 traffic
                  and Codex pins: Codex).
  f_p             baseline forecast u + o + g: where the pool ends if the router sends it nothing more.
  projected_pct   where it ends at what it is actually absorbing now: f plus the FLEXIBLE routed $-eq it took over the
                  last 24 h (routed work that is not already in o or g: the owner's routed sessions and forced work are
                  in f once, never counted again; #147 review round 1).

Windows: every long window (week, month, the grant) enters only through H. A 5-hour window is a GATE, never a target
(owner item 8): at >= 95 % used the pool takes no new conversation until it rolls.
A stale, failed or other-login reading takes the pool out (`excluded` says why); it never gets a guessed figure. A
HELD reading (a failed try within the hold of its last good reading, the reading_state contract) is planned on that
reading's figures and marked `held` (#170: a failed probe never makes an account look better). Every reading is
charged for the work the provider's ledger shows sent since it (`sent_pct`: ledger_index / sent_since, ÷ K), fresh
ones too (polls are 30-65 minutes apart), and the live split's room is measured over the reading's own horizon
(room_per_h), so an old reading never gains room as its reset nears. The live split weighs room to the router's own
stop lines (stop_line: manual_resets.spent's 99 %, 100 % with a held manual reset credit; the grant's 100 %).

Equal pace (#170, docs/SCARCITY-V2.md "Equal pace"): Cursor's included month is the lane's main pool `cursor`, sized by
the plan's included dollars; Antigravity's two groups are planned as two pools when the lane has no main window, each
behind its own 5-hour gate; a local node is a CAPACITY pool (capacity_pool), the overflow sink.
"""
from __future__ import annotations

import bisect
import json
import math
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

FIVE_HOUR_GATE_PCT = 95.0          # owner item 8: a 5-hour window at or above this takes no new conversation
STOP_HOURS_BEFORE_RESET = 1.0      # = provider/floor.py STOP_HOURS_BEFORE_RESET (tests pin the two equal)
MIN_PLANNING_H = 0.25              # never divide by a vanishing horizon: a pool at its reset plans over 15 minutes
COST_HOURS = 72.0                  # trailing window of cost_factors
COST_MIN_ROWS = 20                 # conversations a vendor needs before its own cost per conversation is used
DEMAND_HOURS = 24.0                # trailing window of the demand and absorption forecasts (§3.1)
OWNER_MAX_SPAN_H = 7 * 24.0        # the owner's direct-use rate is measured over the window so far, at most a week
OWNER_CARRY_H = 24.0               # B4: the previous window's rate counts until the new one has this many hours
FORCED_HOURS = 72.0                # B5: the trailing window of the forced-demand forecast, in blocks of FORCED_BLOCK_H
FORCED_BLOCK_H = 4.0
SPEND_DOWN_LANES = ("anthropic-api",)   # budgets.json lanes.anthropic-api.spend_down: the grant never refills
API_STOP_FRACTION = 0.95           # api_credits.STOP_FRACTION, for a reading written before it carried stop_line_usd
UNKNOWN_K_CAP_PENALTY = 10.0       # §2.4: a pool sized by neither an owner prior nor a confident learned K plans 10 lower
LONG_CONFIDENT = ("rough", "good")  # unitcost confidences a learned, non-lower-bound K is trusted at

# Owner-set priors (issue #147, 2026-11-24): $-eq per 1 % of a window, by the vendor's base pool key. The table's
# selection.scarcity_v2.k_prior_eq_per_pct overrides these; the Fable week of an account is ratio × its all-models K
# (selection.pool_size_from_pool: 1 % of the Fable week ≈ 0.5 % of the all-models week).
DEFAULT_K_PRIOR = {"claude:all": 12.5, "codex:all": 11.0}


def weighted_tokens(i: Any, o: Any, cr: Any, cw: Any) -> float:
    return float(i or 0) + 5.0 * float(o or 0) + 0.1 * float(cr or 0) + 1.25 * float(cw or 0)


def eq_usd(price_1m_blended: float | None, weighted: float) -> float | None:
    """$-eq of a call: weighted tokens × blended $/1M ÷ 2 ÷ 1e6. None for an unpriced model (never a guessed price)."""
    if price_1m_blended is None or price_1m_blended <= 0:
        return None
    return weighted * float(price_1m_blended) / 2.0 / 1e6


def base_lane(lane: str) -> str:
    return (lane or "").split("#", 1)[0]


def is_five_hour(w: dict[str, Any]) -> bool:
    return str(w.get("window", "")).lower().startswith("5-hour")


def window_kind(w: dict[str, Any]) -> str:
    name = str(w.get("window", "")).lower()
    if name.startswith("5-hour"):
        return "5-hour"
    for k in ("week", "month", "grant"):
        if name.startswith(k):
            return k
    return "other"


def _binding_long_window(wins: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The long window that binds a pool: the least headroom, the earlier reset on a tie. Windows without a reset or a
    used % cannot be planned on and are left out."""
    usable = [w for w in wins if not is_five_hour(w) and w.get("used_pct") is not None and w.get("reset_epoch") is not None]
    if not usable:
        return None
    return min(usable, key=lambda w: (100.0 - float(w["used_pct"]), float(w["reset_epoch"])))


# Cursor's `month (included, both pools)` window is scarcity's `info` pool (scarcity.pool_for, _roll and
# provider/usage.py keep excluding it). Equal pace (#170) promotes it to the lane's MAIN pool here, and only here: it is
# the dollars both model sub-pools draw on, so a Cursor route counts against `cursor`.
MAIN_INFO_LANES = ("cursor",)
LOCAL_LANE_PREFIX = "local-"       # provider/local_lane.LANE_PREFIX: a local node's route lane is local-<node>
LOCAL_REPORT_MAX_AGE_S = 120.0     # the polling table's local row: an older gate report sizes nothing (plan risk b)


def pool_key(lane: str, sub: str) -> str:
    """The pool's id: the lane itself for its general ("all") windows (claude, claude#b, codex, anthropic-api; Cursor's
    `info` month, #170), else lane:sub (claude#b:fable, cursor:cursor-models, antigravity:gemini)."""
    if sub == "info" and base_lane(lane) in MAIN_INFO_LANES:
        return lane
    return lane if sub == "all" else f"{lane}:{sub}"


def local_pool_id(lane: str) -> str | None:
    """The capacity pool id of a local route lane (local-pro → local:pro), None for any other lane."""
    if lane and lane.startswith(LOCAL_LANE_PREFIX) and len(lane) > len(LOCAL_LANE_PREFIX):
        return "local:" + lane[len(LOCAL_LANE_PREFIX):]
    return None


# The lane-level reasons pools_from_reading excludes a reading for: its figures (a 5-hour gate too) are not known now.
UNTRUSTED_READING = ("last reading failed", "stale reading", "reading is for another login", "reading carries an error")


def gated_lanes(pools: list[dict[str, Any]], now: float) -> dict[str, float | None]:
    """{POOL ID: its 5-hour gate's reset epoch (None when the reading has none)} for every pool whose 5-hour window is
    at or above FIVE_HOUR_GATE_PCT (owner item 8: it takes no new conversation until the window rolls). Keyed by pool
    id (review round 1 of #170, E-H): a pool's gate is the highest of the lane's general 5-hour window and its own
    group's 5-hour window, so an account's general gate holds for its Fable sub-pool too, while Antigravity's gemini
    gate never blocks its claude-gpt pool. (The name is kept from #147, when the gate was the lane's.) Left out: a pool
    whose reading is not trusted (UNTRUSTED_READING: its gate is not known now, and today's availability rules judge
    it), and a gate whose window has already rolled by its own reset time (it gates nothing any more)."""
    out: dict[str, float | None] = {}
    for r in pools:
        g = r.get("gate") or {}
        if not g.get("gated") or r.get("excluded") in UNTRUSTED_READING:
            continue
        if g.get("reset_epoch") is not None and float(g["reset_epoch"]) <= now:
            continue
        out[r["pool"]] = g.get("reset_epoch")
    return out


gated_pools = gated_lanes


def route_pool(lane: str, sub: str | None, planned: Any) -> str:
    """The pool id a ROUTE on `lane` drawing on sub-pool `sub` (a candidate's `pool`: fable, other-models; None or
    "all" for the lane's general windows) counts against in the controller's allocation (`planned`: the allocation's
    pool ids). Review round 2 of #147: routes are keyed by pool id, never by bare lane.
      - a local node's route (lane local-<node>): its capacity pool, local:<node>;
      - its own pool (pool_key(lane, sub)) when the allocation plans it;
      - else the lane's main pool (pool_key(lane, "all")) when planned: a sub-pool route also draws on its account's
        general windows, and the Fable week never takes a share on its own (docs/SCARCITY-V2.md §2.3: Fable is a
        model choice inside the account), so R4's Fable on claude#b is claude#b's; a Cursor route on either model
        sub-pool is `cursor`'s (#170: its included month is the lane's main pool);
      - else its own pool id, which the allocation does not hold: the controller has no rate for it and pick() leaves
        it out (Antigravity's groups stay apart: gemini and claude-gpt are two pools, never merged)."""
    loc = local_pool_id(lane)
    if loc:
        return loc
    own = pool_key(lane, sub or "all")
    if own in planned:
        return own
    main = pool_key(lane, "all")
    return main if main in planned else own


def _unit_key(lane: str, sub: str) -> tuple[str, str]:
    """(this lane's own unit-cost key, the vendor's base key): claude#b:all and claude:all for account B (#132)."""
    base = f"{base_lane(lane)}:{sub}"
    own = f"{lane}:{sub}" if "#" in lane else base
    return own, base


def pool_size(lane: str, sub: str, reading: dict[str, Any], unit_costs: dict[str, Any], cfg: dict[str, Any]
              ) -> dict[str, Any]:
    """K_p and where it came from: {"K", "source": grant|prior|learned|derived|none, "confidence"}."""
    if base_lane(lane) in SPEND_DOWN_LANES:
        stop = reading.get("stop_line_usd")
        if stop is None and reading.get("budget_usd") is not None:
            stop = float(reading["budget_usd"]) * API_STOP_FRACTION
        if not stop or float(stop) <= 0:
            return {"K": None, "source": "none", "confidence": "none"}
        return {"K": float(stop) / 100.0, "source": "grant", "confidence": "exact"}
    plan_usd = (cfg.get("k_plan_included_usd") or {}).get(base_lane(lane)) if sub == "all" else None
    # #170 E2: a plan that includes API-priced dollars a month (Cursor Pro: $20) is sized by them, 1 % = $/100. The plan
    # is that pool's PRIOR (review round 1 of the live split, finding 4): its measured size (unitcost: cursor:all, the
    # included month both model sub-pools draw on) replaces it on the same terms as an owner prior below — a confident
    # value that is not a lower bound, or a lower bound above the plan that is not weak; otherwise the plan stands.
    plan = (float(plan_usd) / 100.0 if isinstance(plan_usd, (int, float)) and not isinstance(plan_usd, bool)
            and plan_usd > 0 else None)
    priors ={**DEFAULT_K_PRIOR, **(cfg.get("k_prior_eq_per_pct") or {})}
    derive = (cfg.get("k_from_pool") or {"claude:fable": {"of": "all", "ratio": 0.5}})
    own, base = _unit_key(lane, sub)
    rec = (unit_costs.get(own) or unit_costs.get(base) or {}) if isinstance(unit_costs, dict) else {}
    learned = rec.get("eq_per_pct") if isinstance(rec.get("eq_per_pct"), (int, float)) and rec.get("eq_per_pct") > 0 else None
    prior = plan if plan is not None else priors.get(base)
    prior_source, prior_confidence = ("plan", "plan") if plan is not None else ("prior", "owner prior")
    if prior is None and base in derive:
        d = derive[base]
        parent = pool_size(lane, d["of"], reading, unit_costs, cfg)
        if parent["K"]:
            prior = float(d["ratio"]) * parent["K"]
            if learned is None or rec.get("lower_bound"):
                k = max(prior, learned or 0.0)
                return {"K": k, "source": "derived" if k == prior else "learned", "confidence": parent["confidence"]}
    if learned is not None and not rec.get("lower_bound") and rec.get("confidence") in LONG_CONFIDENT:
        return {"K": float(learned), "source": "learned", "confidence": rec.get("confidence")}
    if prior is not None:
        if learned is not None and rec.get("lower_bound") and learned > prior and rec.get("confidence") != "weak":
            return {"K": float(learned), "source": "learned", "confidence": f"lower-bound above {prior_source}"}
        return {"K": float(prior), "source": prior_source, "confidence": prior_confidence}
    if learned is not None:
        return {"K": float(learned), "source": "learned", "confidence": rec.get("confidence") or "weak"}
    return {"K": None, "source": "none", "confidence": "none"}


def pools_from_reading(reading: dict[str, Any], now: float, *, unit_costs: dict[str, Any] | None = None,
                       cfg: dict[str, Any] | None = None, owner_pct_h: dict[str, float] | None = None,
                       owner_band_eq_h: float = 0.0, forced_eq_h: dict[str, float] | None = None,
                       absorbing_eq_h: dict[str, float] | None = None,
                       flex_absorbing_eq_h: dict[str, float] | None = None,
                       state: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
                       other_login: set[str] | frozenset[str] = frozenset(),
                       local: Callable[[], list[dict[str, Any]]] | None = None,
                       ledger_eq: dict[str, tuple[list[float], list[float]]] | None = None,
                       api_eq_h: float | None = None, cost_factor: dict[str, float] | None = None
                       ) -> list[dict[str, Any]]:
    """Every pool of a scarcity reading (scarcity.current()'s shape) as one standardized record, in lane order.

    owner_pct_h      per pool id, the owner's DIRECT use in % of the window per hour (owner_direct_rates);
    owner_band_eq_h  the owner's routed orchestrator sessions in $-eq per hour, forecast over the band window's pools
                     (every subscription pool that is not spend-down: Claude accounts and Codex, whose R3 models are
                     Opus 5.5 and Sol 6.1), in proportion to their K so each gets the same %;
    forced_eq_h      per pool id, $-eq per hour that may run only there (degraded traffic, Codex pins);
    absorbing_eq_h   per pool id, $-eq per hour actually routed onto it over the last DEMAND_HOURS (all of it; shown);
    flex_absorbing_eq_h  per pool id, the flexible part of that (demand_from_routes' split): the only part projected_pct
                     adds to f, because the owner's routed sessions and the forced work are already in o and g;
    state            the reading_state contract (docs/SCARCITY-V2-EQUAL-PACE-PLAN.md): state(lane, v) -> {fresh,
                     failed, held, age_s, fetched_at, spent_hold}. A HELD reading (its last try failed, its last good
                     reading's own binding window has not reset) is planned on its figures and marked `held`; otherwise a failed one is
                     excluded `last reading failed` and a stale one `stale reading`. None: every reading fresh, its age
                     from the lane's own fetched_at (tests, and the replay);
    other_login      lanes whose cached reading was sampled from a different login than the configured account;
    local            a callable returning the local nodes' gate reports (core.local_gate_reports; capacity_pool's
                     input), injected so this function stays pure. None: no capacity pools;
    ledger_eq        ledger_index of the provider's ledger: each sized pool's record gets `sent_pct`, the $-eq the
                     ledger shows sent to it after the reading's own sample time ÷ K (sent_since), what the reading
                     cannot show yet. None or no rows: 0.
    api_eq_h, cost_factor  demand_from_routes' figures: the spend-down pool's `takes_eq_h` (B1) and each lane's measured
                     cost of a conversation (B3).
    Every record carries `plannable` (a pool the controller may plan: a main pool, a sub-pool of a lane with no main
    window such as Antigravity's two groups, a capacity pool), `age_s` (None without a reading) and `held`."""
    cfg = cfg or {}
    unit_costs = unit_costs or {}
    owner_pct_h = owner_pct_h or {}
    forced_eq_h = forced_eq_h or {}
    absorbing_eq_h = absorbing_eq_h or {}
    flex_absorbing_eq_h = flex_absorbing_eq_h or {}
    lanes = (reading or {}).get("lanes") or {}
    out: list[dict[str, Any]] = []
    for lane in sorted(lanes):
        v = lanes[lane]
        if not isinstance(v, dict) or lane == "local":
            continue
        from cortados_router.manual_resets import project, stop_pct
        v = project(lane, v, now)
        wins = [w for w in (v.get("windows") or []) if isinstance(w, dict)]
        if base_lane(lane) in MAIN_INFO_LANES:
            wins = [{**w, "pool": "all"} if w.get("pool") == "info" else w for w in wins]
        if not wins:
            continue
        subs = {w.get("pool", "all") for w in wins} - {"info"}
        has_main = "all" in subs
        for sub in sorted(subs, key=lambda s: (s != "all", s)):
            mine = [w for w in wins if w.get("pool", "all") == sub]
            excluded = None
            held = False
            fa = v.get("fetched_at")
            fetched_at = float(fa) if isinstance(fa, (int, float)) and not isinstance(fa, bool) else None
            if state is not None:
                # Adapt each independent pool to the canonical reading rule. Never inherit another pool's
                # binding reset or cached tightest/refusal (ENG-03); no second hold algorithm lives here.
                view = {**v, "windows": [{**w, "pool": "all"} for w in mine],
                        "tightest": None, "refusing": False}
                st = state(lane, view) or {}
                age_s = st.get("age_s")
                fetched_at = st.get("fetched_at", fetched_at)
                held = bool(st.get("held"))
                if not held and st.get("failed"):
                    excluded = "last reading failed"
                elif not held and not st.get("fresh"):
                    excluded = "stale reading"
            else:
                age_s = round(max(0.0, now - fetched_at), 1) if fetched_at is not None else None
            if excluded is None and lane in other_login:
                excluded = "reading is for another login"
            if excluded is None and v.get("error") and not held:
                excluded = "reading carries an error"
            bw = _binding_long_window(mine)
            pid = pool_key(lane, sub)
            # A pool's 5-hour gate: the highest of the lane's general 5-hour window and its own group's (E-H).
            five = [w for w in wins if is_five_hour(w) and w.get("pool", "all") in ("all", sub)
                    and w.get("used_pct") is not None]
            # a window the vendor refused gates whatever its last meter says
            gate = max(five, key=lambda w: (bool(w.get("manual_reset_blocked")), float(w["used_pct"])), default=None)
            rec: dict[str, Any] = {"pool": pid, "lane": lane, "sub": sub, "excluded": excluded,
                                   "spend_down": base_lane(lane) in SPEND_DOWN_LANES and sub == "all",
                                   "plannable": sub == "all" or not has_main, "age_s": age_s,
                                   "fetched_at": fetched_at, "held": held}
            if (cost_factor or {}).get(lane):
                rec["cost_factor"] = cost_factor[lane]
            if rec["spend_down"] and api_eq_h is not None:
                rec["takes_eq_h"] = api_eq_h
            if gate is not None:
                rec["gate"] = {"window": gate.get("window"), "used_pct": float(gate["used_pct"]),
                               "gated": float(gate["used_pct"]) >= stop_pct(gate, FIVE_HOUR_GATE_PCT)
                               or bool(gate.get("manual_reset_blocked")),
                               "reset_epoch": (float(gate["reset_epoch"]) if gate.get("reset_epoch") is not None
                                               else None)}
            if bw is None:
                rec["excluded"] = excluded or "no long window with a reset"
                out.append(rec)
                continue
            if bw.get("stale") and rec["excluded"] is None:
                rec["excluded"] = "window carried forward from an earlier read"
            size = pool_size(lane, sub, v, unit_costs, cfg)
            factor = bw.get("capacity_factor", 1)
            used = min(100.0, max(0.0, float(bw.get("pacing_used_pct", bw["used_pct"]))))
            if bw.get("manual_reset_blocked") and rec["excluded"] is None:
                rec["excluded"] = bw.get("manual_reset_status") or "vendor limit reached"
            if "manual_resets_remaining" in bw:
                rec.update(manual_resets_remaining=bw["manual_resets_remaining"],
                           manual_reset_status=bw.get("manual_reset_status"), capacity_factor=factor)
            hours_left = (float(bw["reset_epoch"]) - now) / 3600.0
            H = max(MIN_PLANNING_H, hours_left - STOP_HOURS_BEFORE_RESET)
            K = size["K"] * factor if size["K"] is not None else None
            sent = sent_since(ledger_eq, pid, fetched_at) if ledger_eq and fetched_at is not None else 0.0
            rec.update(window=bw.get("window"), kind=window_kind(bw), used_pct=round(used, 2),
                       elapsed_pct=bw.get("elapsed_pct"), reset_epoch=float(bw["reset_epoch"]),
                       hours_left=round(hours_left, 2), H=round(H, 3), K=K, K_source=size["source"],
                       K_confidence=size["confidence"], sent_pct=round(sent / K, 3) if K else 0.0)
            if hours_left <= 0 and rec["excluded"] is None:
                rec["excluded"] = "reading is from before the reset"
            out.append(rec)
    # The owner's routed sessions are spread over the band window's pools (subscription, not spend-down, sized) in
    # proportion to K, so each such pool is forecast the same % of it per hour.
    band_pools = [r for r in out if r.get("K") and r["sub"] == "all" and not r["spend_down"] and r["excluded"] is None]
    k_sum = sum(r["K"] for r in band_pools)
    band_pct_h = (owner_band_eq_h / k_sum) if owner_band_eq_h > 0 and k_sum > 0 else 0.0
    band_ids = {r["pool"] for r in band_pools}
    for r in out:
        if r.get("K") is None or "H" not in r:
            continue
        H, K = r["H"], r["K"]
        if r["spend_down"]:
            o = 0.0                                      # the grant is self-metered: no use outside the provider
        else:
            o = max(0.0, float(owner_pct_h.get(r["pool"], 0.0))) * H / r.get("capacity_factor", 1)
            if r["pool"] in band_ids:
                o += band_pct_h * H
        g = max(0.0, float(forced_eq_h.get(r["pool"], 0.0))) * H / K
        f = r["used_pct"] + o + g
        got = max(0.0, float(absorbing_eq_h.get(r["pool"], 0.0)))
        flex_got = max(0.0, float(flex_absorbing_eq_h.get(r["pool"], 0.0)))
        r.update(owner_pct=round(o, 2), forced_pct=round(g, 2), baseline_pct=round(f, 2),
                 absorbing_eq_h=round(got, 3), flex_absorbing_eq_h=round(flex_got, 3),
                 projected_pct=round(min(100.0, f + flex_got * H / K), 2))
    if local is not None:
        try:
            reports = list(local() or [])
        except Exception:                        # a reader that fails gives no capacity pools, never a guessed one
            reports = []
        for rep in reports:
            if isinstance(rep, dict) and rep.get("node"):
                rec = capacity_pool(rep)
                rec["absorbing_eq_h"] = round(max(0.0, float(absorbing_eq_h.get(rec["pool"], 0.0))), 3)
                out.append(rec)
    return out


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def capacity_pool(report: dict[str, Any]) -> dict[str, Any]:
    """One local node as a CAPACITY pool (#170 item 4, E5: the overflow sink): no window, no used %, no reset; its size
    is what the node can absorb now, in $-eq per hour:
        capacity_eq_h = (limit − inflight) × tokens_per_s × 3600 / 1e6 × blended $/1M ÷ 2
    `report`: {node, limit, inflight (the gate's capacity report), tokens_per_s (the deployment's measured figure, else
    the model's catalogue figure), price (blended $/1M), age_s (of the gate report)}. No limit (no governor), no
    tokens/s or no price → unsized (excluded, never a guessed capacity); a report older than LOCAL_REPORT_MAX_AGE_S
    sizes nothing for this sample. A full node (inflight ≥ limit) has capacity 0."""
    node = str(report["node"])
    limit, inflight = report.get("limit"), report.get("inflight")
    tps, price, age = _num(report.get("tokens_per_s")), _num(report.get("price")), _num(report.get("age_s"))
    rec: dict[str, Any] = {"pool": f"local:{node}", "lane": LOCAL_LANE_PREFIX + node, "sub": "all", "kind": "capacity",
                           "plannable": True, "spend_down": False, "excluded": None, "held": False,
                           "age_s": round(age, 1) if age is not None else None, "limit": limit, "inflight": inflight,
                           "tokens_per_s": tps, "price": price}
    if age is None or age > LOCAL_REPORT_MAX_AGE_S:
        rec["excluded"] = "stale gate report"
    elif _num(limit) is None or _num(inflight) is None:
        rec["excluded"] = "unsized: the gate reports no admission limit"
    elif tps is None or tps <= 0:
        rec["excluded"] = "unsized: no tokens/s figure"
    elif price is None or price <= 0:
        rec["excluded"] = "unsized: no price"
    else:
        spare = max(0.0, float(limit) - float(inflight))
        rec["capacity_eq_h"] = round(spare * tps * 3600.0 / 1e6 * price / 2.0, 6)
    return rec


def prices_from_scores(ms: dict[str, Any] | None) -> dict[str, float]:
    """{model id as routes and the ledger name it: blended $/1M} from model-scores.generated.json (every reach row's
    model, plus the family name). Models without a published price are absent (callers count them as unpriced)."""
    out: dict[str, float] = {}
    for m in (ms or {}).get("models") or []:
        p = m.get("price_1m_blended_usd")
        if not isinstance(p, (int, float)) or isinstance(p, bool) or p <= 0:
            continue
        if m.get("family"):
            out.setdefault(str(m["family"]), float(p))
        for r in m.get("reach") or []:
            if r.get("model"):
                out[str(r["model"])] = float(p)
    return out


def load_prices() -> dict[str, float]:
    """prices_from_scores of the model-scores.generated.json the router reads (paths.generated_table, #80); {} when it cannot be read."""
    try:
        from cortados_router.paths import generated_table
        return prices_from_scores(json.loads(generated_table("model-scores.generated.json").read_text()))
    except Exception:
        return {}


# ------------------------------------------------------------------ measured inputs (pure)
def owner_direct_rates(history: list[tuple[float, str, str, float]], ledger: list[tuple[float, str, float]],
                       sizes: dict[str, float], now: float, max_span_h: float = OWNER_MAX_SPAN_H,
                       min_span_h: float = 6.0) -> dict[str, float]:
    """Per pool id, the owner's DIRECT use in % per hour: over the window so far (since the last reset seen in the
    history, at most max_span_h), the % the pool moved beyond what the provider's ledger explains
    (Δused − ledger $-eq / K), ÷ the span. history rows: (ts, pool id, window name, used %); ledger rows: (ts, pool id,
    $-eq). A pool without K, or a span under min_span_h, is left out (no measurement, not 0). Never negative.
    B4: a reset does not change the owner's habits, so the last measurable window's rate fills what the new one lacks
    of OWNER_CARRY_H (a whole day: a quiet night is not a rate); a full day of new readings replaces it."""
    series: dict[str, list[tuple[float, float]]] = {}
    for ts, pid, _w, used in history:
        if now - max_span_h * 3600 <= ts <= now:
            series.setdefault(pid, []).append((float(ts), float(used)))
    out: dict[str, float] = {}
    for pid, pts in series.items():
        K = sizes.get(pid)
        if not K:
            continue
        pts.sort()
        segs = [[pts[0]]]                                # one list of readings per window
        for prev, pt in zip(pts, pts[1:]):
            if pt[1] < prev[1] - 0.5:
                segs.append([])                          # the window reset here
            segs[-1].append(pt)

        def measured(seg: list[tuple[float, float]]) -> tuple[float, float]:
            """(hours, the % the ledger does not explain) of one window's readings."""
            moved = max(0.0, seg[-1][1] - seg[0][1])
            explained = sum(row[2] for row in ledger if row[1] == pid and seg[0][0] < row[0] <= seg[-1][0]) / K
            return (seg[-1][0] - seg[0][0]) / 3600.0, max(0.0, moved - explained)
        span_h, own = measured(segs[-1])
        known = next((o / h for h, o in map(measured, reversed(segs[:-1])) if h >= min_span_h), None)
        if known is not None and span_h < OWNER_CARRY_H:
            own, span_h = own + known * (OWNER_CARRY_H - span_h), OWNER_CARRY_H
        if span_h >= min_span_h:
            out[pid] = round(own / span_h, 4)
    return out


def _demand_kind(r: dict[str, Any]) -> str:
    """forced (only its own pool may take it) | owner (his routed main loop) | flex, of one subscription routes row."""
    pin = r.get("band") == "pin" or r.get("engine") == "pin"
    if r.get("degraded") and not pin:
        return "forced"
    if pin and base_lane(r["lane"]) not in ("claude", "anthropic-api"):
        return "forced"                                  # a Codex pin has one login: only that pool can take it
    return "owner" if r.get("band_window") and not r.get("office_run") and not pin else "flex"


def _row_weight(r: dict[str, Any]) -> float:
    return weighted_tokens(r.get("tok_input"), r.get("tok_output"), r.get("tok_cache_read"), r.get("tok_cache_write"))


def forced_forecast(rows: list[dict[str, Any]], prices: dict[str, float], now: float) -> dict[str, float]:
    """B5: the STEADY forced demand per pool in $-eq per hour, from FORCED_HOURS of routes rows. The 4-hour blocks are
    capped at their 75th percentile, so work that recurs (all day, or 8 hours of every day) counts in full and a burst
    in under a quarter of the blocks does not become a rate for the rest of the week (its use is already in used %)."""
    since = now - FORCED_HOURS * 3600
    rows = [r for r in rows if r.get("ts") is not None and since <= float(r["ts"]) <= now and r.get("lane")]
    if not rows:
        return {}
    span_h = (now - min(float(r["ts"]) for r in rows)) / 3600.0      # a young log is not diluted by empty days
    n = max(6, math.ceil(span_h / FORCED_BLOCK_H))
    blocks: dict[str, list[float]] = {}
    for r in rows:
        if r["lane"].startswith("local") or _demand_kind(r) != "forced":
            continue
        e = eq_usd(prices.get(str(r.get("model") or "")), _row_weight(r))
        if e:
            i = min(n - 1, int((now - float(r["ts"])) / 3600.0 / FORCED_BLOCK_H))
            blocks.setdefault(r["lane"], [0.0] * n)[i] += e
    out = {}
    for lane, b in blocks.items():
        top = sorted(b)[math.ceil(0.75 * n) - 1]
        out[lane] = round(sum(min(x, top) for x in b) / (n * FORCED_BLOCK_H), 4)
    return out


def cost_factors(rows: list[dict[str, Any]]) -> dict[str, float]:
    """B3: {lane: weighted tokens one conversation takes there ÷ the average pool's} from flexible routes rows. Compared
    within the same band and shape (one turn or more), over the same mix for every vendor, because harder work goes to
    some pools only; a thin cell is drawn to its average. Accounts of one vendor share a figure. A vendor with under
    COST_MIN_ROWS conversations is left out (its list price stands)."""
    cells: dict[tuple[Any, bool], dict[str, list[float]]] = {}
    lanes: dict[str, set[str]] = {}
    for r in rows:
        v = base_lane(r["lane"])
        lanes.setdefault(v, set()).add(r["lane"])
        c = cells.setdefault((r.get("band"), (r.get("tok_turns") or 1) > 1), {}).setdefault(v, [0.0, 0.0])
        c[0] += 1
        c[1] += _row_weight(r)
    total = sum(w for by in cells.values() for _n, w in by.values())
    out: dict[str, float] = {}
    for v, ids in lanes.items():
        if total <= 0 or sum(by[v][0] for by in cells.values() if v in by) < COST_MIN_ROWS:
            continue
        expected = 0.0
        for by in cells.values():
            n = sum(c[0] for c in by.values())
            mean = sum(c[1] for c in by.values()) / n
            mine = by.get(v, [0.0, 0.0])
            expected += n * (mine[1] + COST_MIN_ROWS * mean) / (mine[0] + COST_MIN_ROWS)
        for lane in ids:
            out[lane] = round(min(4.0, max(0.25, expected / total)), 4)
    return out


def ledger_index(rows: list[tuple]) -> dict[str, tuple[list[float], list[float]]]:
    """{pool id: (timestamps ascending, running $-eq totals)} of ledger rows (ts, lane, $-eq[, model]): a row counts
    against its lane's main pool, and a Fable row against the account's Fable week too (that work moves both meters).
    sent_since reads it in O(log n) per decision."""
    by: dict[str, list[tuple[float, float]]] = {}
    for row in rows:
        ts, lane, e = float(row[0]), str(row[1]), float(row[2])
        model = str(row[3]) if len(row) > 3 and row[3] is not None else ""
        for pid in [pool_key(lane, "all")] + ([f"{lane}:fable"] if "fable" in model.lower() else []):
            by.setdefault(pid, []).append((ts, e))
    out: dict[str, tuple[list[float], list[float]]] = {}
    for pid, pts in by.items():
        pts.sort()
        total, cum = 0.0, [0.0]
        for _ts, e in pts:
            total += e
            cum.append(total)
        out[pid] = ([ts for ts, _e in pts], cum)
    return out


def sent_since(index: dict[str, tuple[list[float], list[float]]] | None, pid: str, since: float) -> float:
    """$-eq of pool `pid`'s ledger rows sent AFTER `since` (a reading's fetched_at), from ledger_index. 0 for a pool the
    ledger has no rows for (Cursor: a stateless vendor lane writes none; it is sized from its routes rows instead)."""
    got = (index or {}).get(pid)
    if not got:
        return 0.0
    ts, cum = got
    k = bisect.bisect_right(ts, float(since))
    return max(0.0, cum[-1] - cum[k])


def stop_line(p: dict[str, Any]) -> float:
    """The router's own stop line for a pool, in % of its window, the one the live split weighs room to (review round
    1 of the split: never a line of its own, so the pools it leaves without room are exactly the ones the router's
    availability rules refuse). A spend-down pool's reading makes 100 % its stop line (api_credits.window_numbers);
    every other pool stops where manual_resets.spent does: SURELY_FULL (99 %), or 100 % while the owner holds a manual
    reset credit for it (owner 2026-12-02, manual_resets.stop_pct)."""
    if p.get("spend_down"):
        return 100.0
    from cortados_router.manual_resets import SURELY_FULL, stop_pct
    return stop_pct({"manual_resets_remaining": p.get("manual_resets_remaining")}, SURELY_FULL)


def _routed_freely(r: dict[str, Any]) -> bool:
    """A subscription row the router chose the pool of (not a pin, not degraded, not local) and that has tokens."""
    return bool(r.get("lane") and not r["lane"].startswith("local") and not r.get("degraded")
                and r.get("band") != "pin" and r.get("engine") != "pin" and _row_weight(r) > 0)


def room_per_h(p: dict[str, Any], price: float, cost_factor: float, stop_pct: float) -> float:
    """How many average requests a pool can still afford per hour until its reset (owner 2026-12-03):
        share = % of the pool one request uses = its $-eq on the model this pool would run it on ÷ K
        room  = (stop line − used %) ÷ share ÷ hours to reset
    `p` is a pools_from_reading record. Only the ratio between pools matters, so the request is one million weighted
    tokens on the average pool, `cost_factor` times that here. 0 past the stop line or behind a 5-hour gate.
    The used % is the reading's plus what the ledger shows sent since it (`sent_pct`), and the hours are the reading's
    OWN horizon (its reset minus its sample time, less the stop hour; never shorter than the current one): the room a
    reading proves is the room at its time less what we sent since, so a held or old reading never gains room as its
    reset nears (review round 1 of the split, finding 2)."""
    if (p.get("gate") or {}).get("gated"):
        return 0.0
    share = (eq_usd(price, 1e6) or 0.0) * cost_factor / p["K"]
    if share <= 0:
        return 0.0
    used = float(p["used_pct"]) + float(p.get("sent_pct") or 0.0)
    hours = float(p["H"])
    fetched, reset = p.get("fetched_at"), p.get("reset_epoch")
    if isinstance(fetched, (int, float)) and not isinstance(fetched, bool) and reset is not None:
        hours = max(hours, MIN_PLANNING_H, (float(reset) - float(fetched)) / 3600.0 - STOP_HOURS_BEFORE_RESET)
    return max(0.0, stop_pct - used) / share / hours


def paced_share(lane: str, needed_eq_h: float, demand: dict[str, Any]) -> float | None:
    """The share of the flexible conversations `lane` needs to absorb `needed_eq_h` (owner 2026-12-03: the API grant's
    plan), None when no work was measured. With COST_MIN_ROWS conversations there in the last 24 h: the share it had,
    scaled by how far its $-eq fell short (what lands there can cost a tenth of the average conversation, so the average
    would never catch up). Before that: the plan's $-eq over all the flexible $-eq."""
    rows = demand.get("flex_rows") or {}
    mine, got = rows.get(lane, 0), float((demand.get("flex_absorbing_eq_h") or {}).get(lane) or 0.0)
    if mine >= COST_MIN_ROWS and got > 0:
        return mine / sum(rows.values()) * needed_eq_h / got
    # Base-price demand belongs to v2 only; the live split paces against work actually served.
    total = float(demand.get("served_flex_eq_h", demand.get("flex_eq_h")) or 0.0)
    return needed_eq_h / total if total > 0 else None


def demand_from_routes(rows: list[dict[str, Any]], prices: dict[str, float], now: float,
                       hours: float = DEMAND_HOURS,
                       api_takes: Callable[[dict[str, Any]], bool] | None = None) -> dict[str, Any]:
    """The controller's demand forecast from routes rows of the last `hours` (§3.1), all in $-eq per hour.
    Row keys: ts, lane, model, band, degraded, engine, band_window, office_run, tok_input/output/cache_read/cache_write,
    tok_turns, answers, v2_pick.
      flex_eq_h        S1-routed work plus Claude pins (either account may take them), not the owner's own sessions;
      owner_band_eq_h  the owner's routed orchestrator main loop (a band window set, not a child task);
      forced_eq_h      per pool, work only that pool may take: degraded traffic and pins on Codex;
      absorbing_eq_h   per pool, everything actually routed onto it;
      flex_absorbing_eq_h  per pool, the flexible part of it (the rows counted in flex_eq_h): what projected_pct adds,
                       since owner_band and forced are already in the baseline;
      flex_rows        per pool, how many conversations those were (paced_share);
      api_eq_h         the part of flex_eq_h the API credit lane may serve (`api_takes(row)`, never a pin); None without
                       the rule;
      cost_factor      cost_factors of the flexible rows (pins left out);
      rows / unpriced  counts (an unpriced model's tokens are left out and counted, never priced by a guess).
    flex_eq_h is priced at the base model as far as the log knows it (B2): the cheaper of the model that served and the
    controller's recorded pick (`v2_pick`, its pool's base model; both qualified for that request). Everything a pool
    absorbed stays at the model that served."""
    since = now - hours * 3600
    span = hours
    flex = owner = api = 0.0
    routed: list[dict[str, Any]] = []
    forced: dict[str, float] = {}
    absorbing: dict[str, float] = {}
    flex_abs: dict[str, float] = {}
    flex_rows: dict[str, int] = {}
    n = unpriced = 0
    for r in rows:
        ts = r.get("ts")
        if ts is None or not since <= float(ts) <= now:
            continue
        lane, model = r.get("lane"), r.get("model")
        if not lane:
            continue
        w = _row_weight(r)
        if w <= 0:
            continue
        loc = local_pool_id(lane) or ("local" if lane == "local" else None)
        if loc:
            # Review round 1, E-G: a local row counts as ABSORBING only (what local took, for the shadow report),
            # never as flexible, forced or owner demand: no routes row carries its bind reason yet (sensitive /
            # prefer / auto), and a sensitive turn could never have gone to a subscription pool. Outside rows/unpriced.
            e = eq_usd(prices.get(str(model or "")), w)
            if e is not None:
                absorbing[loc] = absorbing.get(loc, 0.0) + e
            continue
        e = eq_usd(prices.get(str(model or "")), w)
        n += 1
        if e is None:
            unpriced += 1
            continue
        absorbing[lane] = absorbing.get(lane, 0.0) + e
        kind = _demand_kind(r)
        if kind == "forced":
            forced[lane] = forced.get(lane, 0.0) + e
        elif kind == "owner":
            owner += e
        else:
            flex_abs[lane] = flex_abs.get(lane, 0.0) + e
            flex_rows[lane] = flex_rows.get(lane, 0) + 1
            base = min(e, eq_usd(prices.get(str(r.get("v2_pick") or "").partition("/")[2]), w) or e)
            flex += base
            if not (r.get("band") == "pin" or r.get("engine") == "pin"):
                routed.append(r)
                if api_takes is not None and api_takes(r):
                    api += base
    return {"flex_eq_h": round(flex / span, 4), "owner_band_eq_h": round(owner / span, 4),
            **({"served_flex_eq_h": round(sum(flex_abs.values()) / span, 4)}
               if round(sum(flex_abs.values()) / span, 4) != round(flex / span, 4) else {}),
            "api_eq_h": round(api / span, 4) if api_takes is not None else None, "cost_factor": cost_factors(routed),
            "forced_eq_h": {k: round(v / span, 4) for k, v in forced.items()},
            "absorbing_eq_h": {k: round(v / span, 4) for k, v in absorbing.items()},
            "flex_absorbing_eq_h": {k: round(v / span, 4) for k, v in flex_abs.items()}, "flex_rows": flex_rows,
            "rows": n, "unpriced": unpriced, "hours": hours}


# ------------------------------------------------------------------ cache-only readers
_cache: dict[str, Any] = {"key": None, "value": None}
_cache_lock = threading.Lock()


def _ro(path: Path) -> sqlite3.Connection:
    """A read-only reader of a router.db / usage.db. mode=rw + query_only, never mode=ro: the provider process that
    calls this also writes router.db, and a mode=ro connection there breaks the WAL readers (#99, router_db.reader)."""
    from cortados_router import router_db
    return router_db.reader(path, timeout=2)


def _routes_rows(db: Path, since: float) -> list[dict[str, Any]]:
    if not db.exists():
        return []
    c = _ro(db)
    try:
        cols = {r[1] for r in c.execute("PRAGMA table_info(routes)")}
        if not cols:
            return []
        want = ["ts", "lane", "model", "band", "degraded", "engine", "band_window", "office_run",
                "tok_input", "tok_output", "tok_cache_read", "tok_cache_write", "tok_turns", "answers", "v2_pick"]
        sel = ", ".join(k if k in cols else f"NULL AS {k}" for k in want)
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute(f"SELECT {sel} FROM routes WHERE ts >= ?", (since,))]
    finally:
        c.close()


def _ledger_rows(db: Path, since: float, prices: dict[str, float]) -> list[tuple[float, str, float, str]]:
    """(ts, lane, $-eq, model) of the provider's ledger rows after `since` that have a priced model."""
    if not db.exists():
        return []
    c = _ro(db)
    try:
        cols = {r[1] for r in c.execute("PRAGMA table_info(usage)")}
        if not cols:
            return []
        lane = "lane" if "lane" in cols else "runtime"
        out = []
        for ts, ln, model, i, o, cr, cw in c.execute(
                f"SELECT ts, {lane}, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens "
                "FROM usage WHERE ts > ?", (since,)):
            e = eq_usd(prices.get(str(model or "")), weighted_tokens(i, o, cr, cw))
            if e is not None and ln:
                out.append((float(ts), str(ln), e, str(model or "")))
        return out
    finally:
        c.close()


def _history_rows(path: Path, since: float, tail_bytes: int = 4 << 20) -> list[tuple[float, str, str, float]]:
    """(ts, pool id, window, used %) of the long general windows in scarcity-history.jsonl (its tail only)."""
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > tail_bytes:
                f.seek(size - tail_bytes)
                f.readline()
            lines = f.read().decode("utf-8", "replace").split("\n")
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
            ts = float(row["ts"])
        except Exception:
            continue
        if ts < since:
            continue
        for lane, v in (row.get("lanes") or {}).items():
            for w in (v or {}).get("windows") or []:
                try:
                    name = str(w[0])
                    if name.lower().startswith("5-hour") or "(" in name and "all models" not in name.lower():
                        continue                         # the long general window only (Fable and per-model weeks: sub-pools)
                    out.append((ts, lane, name, float(w[1])))
                except (TypeError, ValueError, IndexError):
                    continue
    return out


def inputs(home: Path, reading: dict[str, Any], prices: dict[str, float], unit_costs: dict[str, Any],
           cfg: dict[str, Any], now: float | None = None, max_age_s: float = 300.0,
           api_takes: Callable[[dict[str, Any]], bool] | None = None) -> dict[str, Any]:
    """The measured inputs (demand and the owner's direct-use rates) from `home` (CORTADOS_HOME): router.db,
    usage.db and scarcity-history.jsonl, read-only. Cached per home for one 5-minute clock tick (not on the files'
    mtimes: router.db changes with every logged route, so a file key would re-read 24 h of routes and a week of the
    ledger on every routing decision), so the provider reads them at most once per tick, under a lock (concurrent
    decisions wait for the one read instead of repeating it). Never raises: a read that fails gives empty inputs and
    names the error (`errors`), and the controller then plans on the readings alone."""
    now = time.time() if now is None else now
    home = Path(home)
    files = (home / "router.db", home / "usage.db", home / "scarcity-history.jsonl")
    key = (str(home), int(now // max_age_s), json.dumps(sorted(prices.items())) if len(prices) < 400 else len(prices))
    with _cache_lock:
        if _cache["key"] == key:
            return _cache["value"]
        value = _read_inputs(files, reading, prices, unit_costs, cfg, now, api_takes)
        _cache.update(key=key, value=value)
        return value


def _read_inputs(files: tuple[Path, Path, Path], reading: dict[str, Any], prices: dict[str, float],
                 unit_costs: dict[str, Any], cfg: dict[str, Any], now: float,
                 api_takes: Callable[[dict[str, Any]], bool] | None = None) -> dict[str, Any]:
    errors: list[str] = []
    costs: dict[str, float] = {}
    rows: list[dict[str, Any]] = []
    try:
        rows = _routes_rows(files[0], now - FORCED_HOURS * 3600)
        demand = demand_from_routes(rows, prices, now, api_takes=api_takes)
        demand["forced_eq_h"] = forced_forecast(rows, prices, now)
        costs = cost_factors([r for r in rows if _routed_freely(r)])
    except Exception as exc:
        errors.append(f"routes: {type(exc).__name__}")
        demand = demand_from_routes([], prices, now)
    owner: dict[str, float] = {}
    ledger_eq: dict[str, tuple[list[float], list[float]]] = {}
    try:
        since = now - OWNER_MAX_SPAN_H * 3600
        ledger = _ledger_rows(files[1], since, prices)
        # What each pool was sent after its reading (pools_from_reading). Cursor writes no ledger row (a stateless vendor
        # lane): its routes rows are the record, as in unitcost.
        from cortados_router.unitcost import ROUTES_TOKEN_LANES
        sent = [(r["ts"], r["lane"], eq_usd(prices.get(str(r["model"] or "")), _row_weight(r)), r["model"])
                for r in rows if base_lane(r["lane"] or "") in ROUTES_TOKEN_LANES]
        ledger_eq = ledger_index(ledger + [x for x in sent if x[2]])
        sizes = {}
        for lane, v in ((reading or {}).get("lanes") or {}).items():
            if isinstance(v, dict) and base_lane(lane) not in SPEND_DOWN_LANES:
                k = pool_size(lane, "all", v, unit_costs, cfg)["K"]
                if k:
                    sizes[lane] = k
        owner = owner_direct_rates(_history_rows(files[2], since), ledger, sizes, now)
    except Exception as exc:
        errors.append(f"owner: {type(exc).__name__}")
    return {"demand": demand, "owner_pct_h": owner, "errors": errors, "cost_factor": costs, "ledger_eq": ledger_eq}


def table_lines(pools: list[dict[str, Any]]) -> list[str]:
    """A plain-text table of the pools (core.py standard)."""
    head = f"{'pool':24s} {'window':22s} {'used':>6s} {'H':>7s} {'K $/%':>7s} {'K from':14s} {'owner':>6s} {'forced':>6s} " \
           f"{'base':>6s} {'proj':>6s}  note"
    out = [head]
    for r in pools:
        if "H" not in r:
            note = r.get("excluded") or (f"capacity {r['capacity_eq_h']:g} $-eq/h" if r.get("kind") == "capacity"
                                         else "")
            out.append(f"{r['pool']:24s} {'-':22s} {'':>6s} {'':>7s} {'':>7s} {'':14s} {'':>6s} {'':>6s} {'':>6s} {'':>6s}  "
                       f"{note}")
            continue
        k = f"{r['K']:.2f}" if r.get("K") else "?"
        note = [r["excluded"]] if r.get("excluded") else []
        if (r.get("gate") or {}).get("gated"):
            note.append(f"5-hour gate {r['gate']['used_pct']:g}%")
        if r.get("spend_down"):
            note.append("spend-down")
        out.append(f"{r['pool']:24s} {str(r.get('window'))[:22]:22s} {r['used_pct']:6.1f} {r['H']:7.1f} {k:>7s} "
                   f"{str(r.get('K_source')) + '/' + str(r.get('K_confidence')):14.14s} "
                   f"{r.get('owner_pct', 0):6.1f} {r.get('forced_pct', 0):6.1f} {r.get('baseline_pct', r['used_pct']):6.1f} "
                   f"{r.get('projected_pct', r['used_pct']):6.1f}  {'; '.join(note)}")
    return out
