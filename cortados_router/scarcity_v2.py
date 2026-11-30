"""Scarcity v2 step 2 (docs/SCARCITY-V2.md §3, issue #147): the equal-usage controller. Pure and stdlib.

allocate(pools, flex_eq_h, cfg) finds the one water level L that the forecast flexible demand can lift every pool to,
and gives each pool a RATE: the $-eq per hour it must absorb to end its window at L (its own cap if lower).

  1. Spend-down pools first (the API grant never refills): r_s = K_s × (cap_s − f_s)⁺ / H_s, the pace that reaches its
     stop line exactly at its last counting hour.
  2. Water-fill the rest: Σ_p K_p × (min(L, cap_p) − f_p)⁺ / H_p = max(0, R − Σ r_s), solved by bisection (the left side
     is monotone in L). r_p = K_p × (min(L, cap_p) − f_p)⁺ / H_p and the forecast end F_p = max(f_p, min(L, cap_p)).
  3. cap_p is the owner reserve (owner 2026-11-24): 95 − 0.5 × o_p for a subscription, 100 for a spend-down pool (its
     100 % already is the stop line). A pool whose K is neither an owner prior nor a confident learned value plans 10
     points lower (§2.4).

Expiry pressure is the 1 / H_p in the rate: the same gap needs 6× the hourly rate with 24 hours left as with 6 days.

pick(...) turns rates into one pool for one conversation: among the pools with a qualifying route, weight
w_p = r_p / price(base model of p) (its rate in conversations of this kind per hour), drawn by core.split_pick on the
conversation id (deterministic: the same id gets the same pool while the weights hold). A pool behind its 5-hour gate
weighs 0 for that sample (owner item 8: gates only). Every weight 0: the open (ungated) pool with the most room under
its cap (cap − F), a tie broken by the conversation hash, never by configured order. Every qualifying pool gated: no
pick ({"pool": None, "why": ...}); with the flag on, core.resolve takes the gated lanes out of today's ranking and
refuses the turn retryably (gate_blocked, HTTP 429 with Retry-After) when no other qualifying route is left.

This module decides nothing on its own: core.resolve calls it in shadow (logged next to today's pick) and, only with
selection.scarcity_v2.enabled, uses its pick as the ranking among routes that already cleared every hard rule.
"""
from __future__ import annotations

import hashlib
from typing import Any, Callable

RESERVE_BASE_PCT = 95.0           # owner 2026-11-24: routed work may bring a subscription to 95 − 0.5 × o_p
RESERVE_OWNER_FACTOR = 0.5
UNSIZED_CAP_PENALTY = 10.0        # §2.4 (standard_usage.UNKNOWN_K_CAP_PENALTY)
CONFIDENT_K_SOURCES = ("grant", "prior", "derived", "learned")
BISECT_STEPS = 60


def cap_of(p: dict[str, Any], cfg: dict[str, Any] | None = None) -> float:
    """The owner reserve: the highest % routed work may bring the pool to."""
    cfg = cfg or {}
    if p.get("spend_down"):
        return 100.0
    base = float(cfg.get("reserve_base_pct", RESERVE_BASE_PCT))
    factor = float(cfg.get("reserve_owner_factor", RESERVE_OWNER_FACTOR))
    cap = base - factor * float(p.get("owner_pct") or 0.0)
    if p.get("K_source") not in CONFIDENT_K_SOURCES or p.get("K_confidence") in ("weak", "none"):
        cap -= UNSIZED_CAP_PENALTY
    return max(0.0, cap)


def eligible(p: dict[str, Any]) -> bool:
    """A pool the controller plans on: a main ("all") pool, sized, with a planning horizon and a usable reading."""
    return p.get("sub") == "all" and bool(p.get("K")) and "H" in p and p.get("excluded") is None \
        and "baseline_pct" in p


def allocate(pools: list[dict[str, Any]], flex_eq_h: float, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """{L, flex_eq_h, flex_rest_eq_h, pools: {id: {rate_eq_h, cap, f, F, H, K, gated, spend_down}}, excluded: {id: why}}.
    Pools that are not `eligible` are listed in `excluded` with the reason (rate 0, never a guessed rate)."""
    cfg = cfg or {}
    use = [p for p in pools if eligible(p)]
    excluded = {p["pool"]: (p.get("excluded") or ("unsized" if not p.get("K") else "no planning horizon"))
                for p in pools if p.get("sub") == "all" and not eligible(p)}
    spend_down = cfg.get("spend_down", True)
    sd = [p for p in use if p.get("spend_down") and spend_down]
    rest = [p for p in use if p not in sd]
    cap = {p["pool"]: cap_of(p, cfg) for p in use}
    f = {p["pool"]: float(p["baseline_pct"]) for p in use}
    rate = {p["pool"]: p["K"] * max(0.0, cap[p["pool"]] - f[p["pool"]]) / p["H"] for p in sd}
    flex = max(0.0, float(flex_eq_h or 0.0))
    flex_rest = max(0.0, flex - sum(rate.values()))

    def absorb(L: float) -> float:
        return sum(p["K"] * max(0.0, min(L, cap[p["pool"]]) - f[p["pool"]]) / p["H"] for p in rest)
    lo, hi = 0.0, 100.0
    if not rest or absorb(hi) <= flex_rest:
        L = hi if rest else 0.0
    else:
        for _ in range(BISECT_STEPS):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if absorb(mid) < flex_rest else (lo, mid)
        L = (lo + hi) / 2
    for p in rest:
        rate[p["pool"]] = p["K"] * max(0.0, min(L, cap[p["pool"]]) - f[p["pool"]]) / p["H"]
    out = {}
    for p in use:
        pid = p["pool"]
        end = (min(cap[pid], f[pid] + rate[pid] * p["H"] / p["K"]) if p in sd
               else max(f[pid], min(L, cap[pid])))
        out[pid] = {"rate_eq_h": round(rate[pid], 4), "cap": round(cap[pid], 2), "f": round(f[pid], 2),
                    "F": round(end, 2), "H": p["H"], "K": p["K"], "spend_down": p in sd,
                    "gated": bool((p.get("gate") or {}).get("gated"))}
    return {"L": round(L, 2), "flex_eq_h": round(flex, 4), "flex_rest_eq_h": round(flex_rest, 4), "pools": out,
            "excluded": excluded}


def _hash01(key: str) -> float:
    return int.from_bytes(hashlib.sha256(str(key).encode()).digest()[:8], "big") / 2.0 ** 64


def pick(base_price: dict[str, float | None], key: str | None, alloc: dict[str, Any],
         split_pick: Callable[[str, list[tuple[str, float]]], str | None]) -> dict[str, Any] | None:
    """One pool for one conversation. `base_price`: {pool id: blended $/1M of that pool's base model (its cheapest
    qualifying route)} for the pools that have a qualifying route. Returns {pool, weights, why} or None when no pool
    with a qualifying route is in the allocation (the caller keeps today's ranking)."""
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
        # take every conversation by division alone.
        w = 0.0 if a["gated"] else a["rate_eq_h"] / max(0.1, float(price) if price else 1.0)
        weights[p] = round(w, 6)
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
    room = {p: planned[p]["cap"] - planned[p]["F"] for p in open_}
    best = max(room.values())
    tied = sorted(p for p, r in room.items() if abs(r - best) < 1e-9)
    got = tied[min(len(tied) - 1, int(_hash01(key or "") * len(tied)))] if len(tied) > 1 else tied[0]
    return {"pool": got, "weights": weights, "why": f"every rate 0: most room under its cap ({best:.1f} points)"}


def summary(alloc: dict[str, Any]) -> dict[str, Any]:
    """The allocation as compact log metadata (no request text): L, demand and each pool's rate, cap and end."""
    return {"L": alloc.get("L"), "flex": alloc.get("flex_eq_h"),
            "pools": {p: [a["rate_eq_h"], a["cap"], a["F"]] + (["gated"] if a["gated"] else [])
                      for p, a in sorted((alloc.get("pools") or {}).items())},
            **({"excluded": alloc["excluded"]} if alloc.get("excluded") else {})}
