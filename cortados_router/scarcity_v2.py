"""Scarcity v2 step 2 (docs/SCARCITY-V2.md §3, issue #147) under equal pace (#170, docs/SCARCITY-V2.md "Equal pace"):
the equal-usage controller. Pure and stdlib.

allocate(pools, flex_eq_h, cfg) finds the one water level L that the forecast flexible demand can lift every pool to,
and gives each pool a RATE: the $-eq per hour it must absorb to end its window at L (its own cap if lower).

  1. Spend-down pools first (the API grant never refills): r_s = K_s × (cap_s − f_s)⁺ / H_s, the pace that reaches its
     stop line exactly at its last counting hour, limited to the demand its lane may serve (`takes_eq_h`) and to
     SPEND_DOWN_MAX_SHARE of all flexible demand (B1: an expiring grant never starves the other pools).
  2. Water-fill the subscription pools: Σ_p K_p × (min(L, cap_p) − f_p)⁺ / H_p = max(0, R − Σ r_s), solved by bisection
     (the left side is monotone in L). r_p = K_p × (min(L, cap_p) − f_p)⁺ / H_p, forecast end F_p = max(f_p, min(L, cap_p)).
  3. cap_p is uniform (#170, owner 2026-12-01; [ESCALATE E1] built as recommended): cfg["cap_pct"] (CAP_PCT, 95: the
     provider floor's stop line) for every subscription pool, 100 for a spend-down pool (its 100 % already is the stop
     line). No owner reserve: the owner's own use is in the baseline f_p (u + o + g), never in the cap. A pool whose K
     is neither an owner prior, the plan's included dollars nor a confident learned value plans 10 points lower (§2.4).
  4. Overflow (#170 item 4, [ESCALATE E5] built as recommended): the demand the subscription pools cannot absorb at
     their caps, max(0, R_rest − Σ_p K_p (cap_p − f_p)⁺ / H_p), is offered to the CAPACITY pools (a local node: no
     window, a capacity in $-eq/h) in proportion to their capacity, each taking at most its capacity.

Expiry pressure is the 1 / H_p in the rate: the same gap needs 6× the hourly rate with 24 hours left as with 6 days.

pick(...) turns rates into one pool for one conversation: among the pools with a qualifying route, weight
w_p = r_p / (price(base model of p) × cost_factor_p) (its rate in conversations of this kind per hour), drawn by core.split_pick on the
conversation id (deterministic: the same id gets the same pool while the weights hold). A pool behind its 5-hour gate
weighs 0 for that sample (owner item 8: gates only). Every weight 0 (no forecast demand, or every pool at or above its
cap), among the open (ungated) pools:
  - an open capacity pool with capacity left first, ONLY when there is overflow or every open subscription pool is
    over its cap (review round 1, E-A: never because demand is merely absent);
  - else the pool with the most room under its cap, or the least over it: max(cap − F), negatives included;
  - a tie by the conversation hash, never by configured order.
Never None while an open planned pool has a qualifying route (the controller never refuses for overflow). Every
qualifying pool gated: no pick ({"pool": None, "why": ...}); with the flag on, core.resolve takes the gated pools'
routes out of today's ranking and refuses the turn retryably (gate_blocked, HTTP 429 with Retry-After) when no other
qualifying route is left.

This module decides nothing on its own: core.resolve calls it in shadow (logged next to today's pick) and, only with
selection.scarcity_v2.enabled, uses its pick as the ranking among routes that already cleared every hard rule.
"""
from __future__ import annotations

import hashlib
from typing import Any, Callable

CAP_PCT = 95.0                    # #170 E1: the uniform cap, = the provider floor's stop line (table cap_pct)
UNSIZED_CAP_PENALTY = 10.0        # §2.4 (standard_usage.UNKNOWN_K_CAP_PENALTY)
CONFIDENT_K_SOURCES = ("grant", "prior", "derived", "learned", "plan")   # E-F: the plan's included dollars too
BISECT_STEPS = 60
CAPACITY = "capacity"             # the kind of a capacity pool (standard_usage.capacity_pool: a local node)
SPEND_DOWN_MAX_SHARE = 0.5        # B1: the most of all flexible demand the spend-down pools may plan on together
MAX_TAKE = 0.95                   # B1: the most of the conversations it may serve that a spend-down pool is given


def cost_factor(p: dict[str, Any]) -> float:
    """The pool's measured cost of a conversation against the average pool's (standard_usage.cost_factors), else 1."""
    return float(p.get("cost_factor") or 1.0)


def cap_of(p: dict[str, Any], cfg: dict[str, Any] | None = None) -> float:
    """The highest % routed work may bring the pool to: uniform (#170). `reserve_base_pct` is read for one table
    version when `cap_pct` is absent; `owner_pct` and `reserve_owner_factor` are not read any more."""
    cfg = cfg or {}
    if p.get("spend_down") or p.get("manual_resets_remaining", 0) > 0:
        return 100.0
    cap = float(cfg.get("cap_pct", cfg.get("reserve_base_pct", CAP_PCT)))
    if p.get("K_source") not in CONFIDENT_K_SOURCES or p.get("K_confidence") in ("weak", "none"):
        cap -= UNSIZED_CAP_PENALTY
    return max(0.0, cap)


def is_capacity(p: dict[str, Any]) -> bool:
    return p.get("kind") == CAPACITY


def plannable(p: dict[str, Any]) -> bool:
    """standard_usage's `plannable` flag (a main pool, a sub-pool of a lane with no main window, a capacity pool); a
    record without it (a replay's hand-made pool) is plannable when it is a main ("all") pool, as before #170."""
    return bool(p.get("plannable", p.get("sub") == "all"))


def eligible(p: dict[str, Any]) -> bool:
    """A pool the controller plans on: plannable, not excluded, and either a capacity pool with a known capacity or a
    sized pool with a planning horizon and a baseline."""
    if not plannable(p) or p.get("excluded") is not None:
        return False
    if is_capacity(p):
        return p.get("capacity_eq_h") is not None
    return bool(p.get("K")) and "H" in p and "baseline_pct" in p


def _why_excluded(p: dict[str, Any]) -> str:
    if p.get("excluded"):
        return p["excluded"]
    if is_capacity(p):
        return "unsized"
    return "unsized" if not p.get("K") else "no planning horizon"


def allocate(pools: list[dict[str, Any]], flex_eq_h: float, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """{L, flex_eq_h, flex_rest_eq_h, overflow_eq_h, pools: {id: {rate_eq_h, cap, f, F, H, K, gated, spend_down, age_s,
    held} | capacity pools {rate_eq_h, capacity_eq_h, kind "capacity", gated, age_s, held}}, excluded: {id: why}}.
    Plannable pools that are not `eligible` are listed in `excluded` with the reason (rate 0, never a guessed rate)."""
    cfg = cfg or {}
    local_cfg = cfg.get("local_capacity") or {}
    use = [p for p in pools if eligible(p)]
    excluded = {p["pool"]: _why_excluded(p) for p in pools if plannable(p) and not eligible(p)}
    caps_on = local_cfg.get("enabled", True) is not False
    cap_pools = [p for p in use if is_capacity(p)]
    if not caps_on:
        for p in cap_pools:
            excluded[p["pool"]] = "local capacity off"
        cap_pools = []
    use = [p for p in use if not is_capacity(p)]
    spend_down = cfg.get("spend_down", True)
    sd = [p for p in use if p.get("spend_down") and spend_down]
    rest = [p for p in use if p not in sd]
    cap = {p["pool"]: cap_of(p, cfg) for p in use}
    f = {p["pool"]: float(p["baseline_pct"]) for p in use}
    flex = max(0.0, float(flex_eq_h or 0.0))
    rate: dict[str, float] = {}
    take: dict[str, float] = {}
    room = flex * float(cfg.get("spend_down_max_share", SPEND_DOWN_MAX_SHARE))
    for p in sd:
        # B1: the pace to the stop line, at most the demand its lane may serve (in the lane's own cost), and never more
        # than its share of all demand, so a grant near its date cannot take every other pool's work.
        pid, cost = p["pool"], cost_factor(p)
        may = room if p.get("takes_eq_h") is None else min(room, max(0.0, float(p["takes_eq_h"])))
        rate[pid] = min(p["K"] * max(0.0, cap[pid] - f[pid]) / p["H"], may * cost)
        room -= rate[pid] / cost
        if p.get("takes_eq_h"):
            take[pid] = rate[pid] / (float(p["takes_eq_h"]) * cost)
    flex_rest = max(0.0, flex - sum(rate[p["pool"]] / cost_factor(p) for p in sd))

    def absorb(L: float) -> float:
        return sum(p["K"] * max(0.0, min(L, cap[p["pool"]]) - f[p["pool"]]) / p["H"] for p in rest)
    lo, hi = 0.0, 100.0
    at_caps = absorb(hi)                         # L = 100 is every pool at its own cap
    if not rest or at_caps <= flex_rest:
        L = hi if rest else 0.0
    else:
        for _ in range(BISECT_STEPS):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if absorb(mid) < flex_rest else (lo, mid)
        L = (lo + hi) / 2
    overflow = max(0.0, flex_rest - at_caps)
    for p in rest:
        rate[p["pool"]] = p["K"] * max(0.0, min(L, cap[p["pool"]]) - f[p["pool"]]) / p["H"]
    out: dict[str, dict[str, Any]] = {}
    for p in use:
        pid = p["pool"]
        end = (min(cap[pid], f[pid] + rate[pid] * p["H"] / p["K"]) if p in sd
               else max(f[pid], min(L, cap[pid])))
        out[pid] = {"rate_eq_h": round(rate[pid], 4), "cap": round(cap[pid], 2), "f": round(f[pid], 2),
                    "F": round(end, 2), "H": p["H"], "K": p["K"], "spend_down": p in sd,
                    "gated": bool((p.get("gate") or {}).get("gated")), "age_s": p.get("age_s"),
                    "fetched_at": p.get("fetched_at"), "held": bool(p.get("held")), "cost_factor": cost_factor(p),
                    "take": take.get(pid)}
    total_cap = sum(float(p["capacity_eq_h"]) for p in cap_pools)
    for p in cap_pools:
        c = float(p["capacity_eq_h"])
        share = overflow * c / total_cap if total_cap > 0 else 0.0
        out[p["pool"]] = {"rate_eq_h": round(min(c, share), 4), "capacity_eq_h": round(c, 6), "kind": CAPACITY,
                          "gated": False, "age_s": p.get("age_s"), "held": False}
    return {"L": round(L, 2), "flex_eq_h": round(flex, 4), "flex_rest_eq_h": round(flex_rest, 4),
            "overflow_eq_h": round(overflow, 4), "pools": out, "excluded": excluded}


def _hash01(key: str) -> float:
    return int.from_bytes(hashlib.sha256(str(key).encode()).digest()[:8], "big") / 2.0 ** 64


def _by_hash(tied: list[str], key: str | None) -> str:
    tied = sorted(tied)
    return tied[min(len(tied) - 1, int(_hash01(key or "") * len(tied)))] if len(tied) > 1 else tied[0]


def pick(base_price: dict[str, float | None], key: str | None, alloc: dict[str, Any],
         split_pick: Callable[[str, list[tuple[str, float]]], str | None]) -> dict[str, Any] | None:
    """One pool for one conversation. `base_price`: {pool id: blended $/1M of that pool's base model (its cheapest
    qualifying route)} for the pools that have a qualifying route. Returns {pool, weights, why[, over_by]} or None when
    no pool with a qualifying route is in the allocation (the caller keeps today's ranking). `over_by`: the points the
    picked pool's forecast end is over its cap (only in the least-over fallback)."""
    planned = alloc.get("pools") or {}
    pools = [p for p in sorted(base_price) if p in planned]
    if not pools:
        return None
    weights = {}
    for p in pools:
        a = planned[p]
        price = base_price[p]
        # A route without a published price (rare: the scored candidates carry the catalog's price) is weighed at
        # $1/1M, said here because it is a default; prices under $0.10 are floored so one near-free model cannot
        # take every conversation by division alone. A capacity pool's rate is its share of the overflow, 0 below the
        # caps (overflow only, E5), so it has no weight while the subscription pools have room.
        # B3: the price is scaled by the pool's measured tokens per conversation (cost_factor, 1 when not measured).
        w = 0.0 if a["gated"] else a["rate_eq_h"] / (max(0.1, float(price) if price else 1.0) * cost_factor(a))
        weights[p] = round(w, 6)
    for p in pools:
        # B1: a spend-down lane sees only the work it may serve, so it needs `take` of THOSE conversations, not its
        # share of all demand: w / (w + the others) = take.
        t = planned[p].get("take")
        others = sum(w for q, w in weights.items() if q != p)
        if t and weights[p] > 0 and others > 0:
            t = min(MAX_TAKE, t)
            weights[p] = round(others * t / (1.0 - t), 6)
    live = [(p, w) for p, w in weights.items() if w > 0]
    if live:
        if key:
            got = split_pick(key, live)
        else:                                    # no conversation id (core.decide): the largest weight, then by name
            got = max(live, key=lambda x: (x[1], x[0]))[0]
        total = sum(w for _, w in live)
        return {"pool": got, "weights": weights, "why": "rates: " + ", ".join(
            f"{p} {100.0 * w / total:.0f}%" for p, w in live)}
    open_ = [p for p in pools if not planned[p]["gated"]]
    if not open_:
        # Every qualifying pool is behind its 5-hour gate: the gate holds (owner item 8, review round 1 of #147 found
        # the old `or pools` reinstating them). The controller has no pick; the caller (core.resolve, flag on) keeps
        # today's ranking among the routes not behind a gate, or refuses retryably when none is left (review round 2).
        return {"pool": None, "weights": weights,
                "why": "every qualifying pool is behind its 5-hour gate (" + ", ".join(pools) + ")"}
    subs = [p for p in open_ if planned[p].get("kind") != CAPACITY]
    room = {p: planned[p]["cap"] - planned[p]["F"] for p in subs}
    spare = [p for p in open_ if planned[p].get("kind") == CAPACITY and (planned[p].get("capacity_eq_h") or 0) > 0]
    if spare and (float(alloc.get("overflow_eq_h") or 0) > 0 or all(r < 0 for r in room.values())):
        got = _by_hash(spare, key)
        return {"pool": got, "weights": weights, "why": f"every rate 0: overflow: local capacity ({got})"}
    if not subs:
        # Only capacity pools qualify and none has a free slot: no pick, today's ranking stands (local's own gate
        # answers a full node as busy).
        return {"pool": None, "weights": weights, "why": "every rate 0: no open pool has capacity left"}
    best = max(room.values())
    got = _by_hash([p for p, r in room.items() if abs(r - best) < 1e-9], key)
    if best >= 0:
        return {"pool": got, "weights": weights, "why": f"every rate 0: most room under its cap ({best:.1f} points)"}
    return {"pool": got, "weights": weights, "over_by": round(-best, 2),
            "why": f"every rate 0: least over its cap ({-best:.1f} points)"}


def _age(v: Any) -> int | None:
    return int(round(float(v))) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def summary(alloc: dict[str, Any]) -> dict[str, Any]:
    """The allocation as compact log metadata (no request text): L, demand, overflow and each pool's
    [rate, cap, forecast end, reading fetched_at (epoch s)] (a capacity pool: [rate, "capacity", capacity $-eq/h, gate
    report age s]), followed by "gated" / "held" when they apply. The reading's time, not its age: the record must not
    change with the wall clock between two decisions on the same reading (tests.test_api_pacing's byte-identical
    flag-off check); the age at decision is routes.ts − fetched_at, and routes.reading_age_s holds the chosen lane's."""
    pools = {}
    for p, a in sorted((alloc.get("pools") or {}).items()):
        if a.get("kind") == CAPACITY:
            row = [a["rate_eq_h"], CAPACITY, a["capacity_eq_h"], _age(a.get("age_s"))]
        else:
            row = [a["rate_eq_h"], a["cap"], a["F"], _age(a.get("fetched_at"))]
        pools[p] = row + (["gated"] if a.get("gated") else []) + (["held"] if a.get("held") else [])
    return {"L": alloc.get("L"), "flex": alloc.get("flex_eq_h"), "overflow_eq_h": alloc.get("overflow_eq_h", 0.0),
            "pools": pools, **({"excluded": alloc["excluded"]} if alloc.get("excluded") else {})}
