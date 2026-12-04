"""Tokens per percent of each subscription pool, learned from our own data (Forest 2026-09-26: plans are not normalised; route on tokens left).

Every 15-30 min scarcity.py records each window's % used (scarcity-history.jsonl). The usage ledger records every token we sent per lane
and model. Between two readings of the same window with no reset in between, tokens_per_pct = Σ ledger tokens on that pool / Δ% used.
Pooled over the last 14 days with intervals weighted by their Δ% (noisy 1-point moves count little). Output ~/.cortados/unit-cost.json:
  {pool: {"tokens_per_pct", "capacity_tokens" (=100×), "remaining_tokens" (from the latest reading), "intervals", "confidence"}}
Refreshed daily by the nightly job and whenever the sampler runs with --learn. The router uses remaining_tokens to prefer the pool with the
most ABSOLUTE room among the underused ones, and the readout shows "≈ N M tokens left" next to the percentage.

Pools are per account: the bare lane keeps the old name (claude:all), another Claude account lane claude#b gets claude#b:all, so
two logins never share one tokens_per_pct. Ledger rows carry `lane` (written by cortados_router/usage_ledger.py from the
provider); rows without it (the old Hermes ledger) are charged to the bare lane's pool, as before.

Caveat (2026-11-03): the ledger sees only turns run through the provider. Interactive use of the same login elsewhere (the
Claude app, a direct `claude` / `codex` session) also moves the % but adds no tokens here, so tokens_per_pct is a LOWER BOUND
until other usage sources are added. confidence is therefore capped at "rough" ("lower-bound" in the record says why)."""
from __future__ import annotations

# This file is also loaded by path (Hermes plugin loader, s1/, tests, `python core.py`): make its package importable.
import sys as _compat_sys
from pathlib import Path as _CompatPath
_compat_root = str(_CompatPath(__file__).resolve().parents[1])
if _compat_root not in _compat_sys.path:
    _compat_sys.path.insert(0, _compat_root)

from cortados_router.compat import getenv as _env_get

import json
import os
import sqlite3
import time
from collections import defaultdict
from pathlib import Path

STATE = Path(_env_get("CORTADOS_HOME") or Path.home() / ".cortados")
OUT = STATE / "unit-cost.json"
# ledger runtime/model → the pool its tokens are charged to
def _acct(base: str, lane: str | None) -> str:
    """The pool prefix for an account lane: claude#b -> 'claude#b'; no lane or the bare lane -> the vendor name."""
    if lane and "#" in lane:
        return base + "#" + lane.split("#", 1)[1]
    return base


def pool_of(runtime: str, model: str, lane: str | None = None) -> str | None:
    p = _pool_of(runtime, model)
    if p is None:
        return None
    vendor, _, rest = p.partition(":")
    return f"{_acct(vendor, lane)}:{rest}"


def window_pool(lane: str, window: str) -> str | None:
    """Pool for a scarcity-history window of `lane` (claude, claude#b, codex …): WINDOW_POOL on the base lane, account kept.
    The window name is matched without case (#143: the map said "week (fable)" while the usage screen, and so the
    history, says "week (Fable)", so claude:fable was never learned)."""
    base = lane.split("#", 1)[0]
    p = _WINDOW_POOL_CI.get((base, (window or "").lower()))
    if p is None:
        return None
    vendor, _, rest = p.partition(":")
    return f"{_acct(vendor, lane)}:{rest}"


def _pool_of(runtime: str, model: str) -> str | None:
    m = (model or "").lower()
    if runtime == "claude":
        return "claude:fable" if "fable" in m else "claude:all"
    if runtime == "codex":
        return "codex:all"
    if runtime == "agy":
        # by the inventory, not a substring (#144); a model it does not list is charged to no pool (None), never a default
        from cortados_router import scarcity
        try:
            return "antigravity:" + scarcity.agy_pool(model)
        except scarcity.UnknownAgyModel:
            return None
    if runtime == "cursor":
        return "cursor:cursor-models" if any(k in m for k in ("grok", "composer", "auto")) else "cursor:other-models"
    return None


WINDOW_POOL = {("claude", "week (all models)"): "claude:all", ("claude", "week (fable)"): "claude:fable", ("codex", "week"): "codex:all",
               ("antigravity", "week (gemini)"): "antigravity:gemini", ("antigravity", "week (claude-gpt)"): "antigravity:claude-gpt",
               # Cursor's included month is the pool both its model sub-pools draw on: the lane's main pool (#170,
               # standard_usage.MAIN_INFO_LANES), learned as cursor:all from its own meter
               ("cursor", "month (included, both pools)"): "cursor:all",
               ("cursor", "month (Cursor models: Grok, Composer, Auto)"): "cursor:cursor-models", ("cursor", "month (other models: Claude, GPT, Gemini …)"): "cursor:other-models"}
_WINDOW_POOL_CI = {(lane, window.lower()): pool for (lane, window), pool in WINDOW_POOL.items()}
# Stateless vendor lanes (provider/vendor_lane.py: Cursor) write no usage.db row; their tokens are the routes row's
# tok_* columns (core.log_tokens, per backend turn), read from router.db as if they were ledger rows.
ROUTES_TOKEN_LANES = ("cursor",)
# A pool whose work also moves the lane's main meter: Fable's week is inside the account's all-models week (#143), and
# both Cursor model sub-pools draw on the included month (#170).
ALSO_MAIN_SUBS = ("fable", "cursor-models", "other-models")


def learn(days: int = 14) -> dict:
    since = time.time() - days * 86400
    series: dict[str, list[tuple[float, float]]] = defaultdict(list)
    hist = STATE / "scarcity-history.jsonl"
    # A fresh home has no history until the first sample's append, which runs after this learn: no data, not an error.
    for line in (hist.read_text().split("\n") if hist.exists() else []):   # "\n" only: splitlines() also cuts at U+2028/U+2029/\x85 inside a JSON string
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r["ts"] < since:
            continue
        for lane, v in r["lanes"].items():
            for w in v.get("windows") or []:
                p = window_pool(lane, w[0])
                if p:
                    series[p].append((r["ts"], float(w[1])))
    rows: list = []
    db = STATE / "usage.db"
    if db.exists():          # no ledger yet (a machine whose provider never ran a turn) is no data, not an error
        c = sqlite3.connect(str(db))
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(usage)")}
            if cols:         # an empty table_info means no `usage` table yet: also no data
                lane_col = "lane" if "lane" in cols else "NULL"
                rows = c.execute(f"SELECT ts, runtime, model, input_tokens+output_tokens+cache_read_tokens+cache_write_tokens, {lane_col}, "
                                 "input_tokens, output_tokens, cache_read_tokens, cache_write_tokens FROM usage WHERE ts > ?",
                                 (since,)).fetchall()
        finally:
            c.close()
    rows.extend(_routes_token_rows(since))
    # Scarcity v2 step 1 (#147): the same intervals also learn each pool's size in $-eq per 1 % (standard_usage: API
    # list-price dollars of the weighted tokens), next to tokens_per_pct, which stays as it was. Unpriced models add
    # nothing to the $-eq sum (counted in eq_unpriced_rows), so eq_per_pct is a lower bound like tokens_per_pct.
    from cortados_router import standard_usage
    prices = standard_usage.load_prices()
    tokens: dict[str, list[tuple[float, int]]] = defaultdict(list)
    eqs: dict[str, list[tuple[float, float]]] = defaultdict(list)
    unpriced: dict[str, int] = defaultdict(int)
    for ts, rt, model, tok, lane, i, o, cr, cw in rows:
        p = pool_of(rt, model, lane)
        if p and tok:
            if str(lane or "").split("#", 1)[0] not in ROUTES_TOKEN_LANES:   # the old ranking never saw their tokens
                tokens[p].append((ts, int(tok)))
            # Work that also moves the lane's main meter (ALSO_MAIN_SUBS) explains both.
            acct, _, sub = p.partition(":")
            on = [p, acct + ":all"] if sub in ALSO_MAIN_SUBS else [p]
            e = standard_usage.eq_usd(prices.get(str(model or "")), standard_usage.weighted_tokens(i, o, cr, cw))
            for q in on:
                if e is None:
                    unpriced[q] += 1
                else:
                    eqs[q].append((ts, e))
    out = {}
    for p, pts in series.items():
        pts.sort()
        num = den = 0.0
        n = 0
        for (t0, u0), (t1, u1) in zip(pts, pts[1:]):
            d = u1 - u0
            if d <= 0 or d > 40 or t1 - t0 > 6 * 3600:      # reset, no movement, or a gap too long to attribute
                continue
            tok = sum(k for ts, k in tokens.get(p, []) if t0 < ts <= t1)
            if tok <= 0:
                continue
            num += tok; den += d; n += 1                    # weighted by Δ%: Σtokens / Σ%
        # The $-eq size is Σ work ÷ Σ movement over SPANS of consecutive readings bounded by resets (the meter fell),
        # unattributable jumps (over 40 points) and gaps over 6 h; within a span every reading counts, also those where
        # the whole-percent meter did not move, because the meter steps late: the work of one interval shows in a later
        # one. Per interval (as before the live split) the flat intervals' work was dropped and every pool read low; per
        # interval counting their work but dropping the later step with no work of ours in it (the split's first fix)
        # read high (review round 1 of the split, finding 3). Within a span only the work before the LAST observed step
        # counts: work after it has not moved the meter yet. Movement with no work of ours is the owner's direct use of
        # the login; counted in the movement, it keeps the figure a lower bound (`lower_bound`), never above the truth.
        # tokens_per_pct above stays per interval because the old ranking reads it.
        eq, eq_moved = _span_eq(pts, eqs.get(p, []))
        latest = pts[-1][1] if pts else None
        if den > 0:
            tpp = num / den
            out[p] = {"tokens_per_pct": round(tpp), "capacity_tokens": round(100 * tpp), "remaining_tokens": round((100 - latest) * tpp) if latest is not None else None,
                      "latest_used_pct": latest, "intervals": n, "pct_covered": round(den, 1), "confidence": "rough" if den >= 5 else "weak", "lower_bound": True,
                      # scarcity v2 (#147): $-eq per 1 % over the same intervals; a lower bound for the same reason
                      "eq_per_pct": round(eq / eq_moved, 3) if eq_moved > 0 else None, "eq_unpriced_rows": unpriced.get(p, 0)}
            # never "good": provider-only ledger, so tokens_per_pct undercounts (see the module caveat)
        else:
            out[p] = {"tokens_per_pct": None, "intervals": 0, "confidence": "none", "latest_used_pct": latest}
            if eq_moved > 0:                     # sized in $-eq only (Cursor): the live split reads it
                out[p].update(eq_per_pct=round(eq / eq_moved, 3), eq_unpriced_rows=unpriced.get(p, 0), lower_bound=True,
                              confidence="rough" if eq_moved >= 5 else "weak")
    OUT.write_text(json.dumps({"learned_at": time.strftime("%Y-%m-%d %H:%M"), "days": days, "pools": out}, indent=1))
    return out


def _span_eq(pts: list[tuple[float, float]], work: list[tuple[float, float]]) -> tuple[float, float]:
    """(Σ $-eq of work, Σ meter movement) over the reset-bounded spans of `pts` (sorted (ts, used %) readings): a span
    ends where the meter fell, jumped more than 40 points or the readings are more than 6 h apart; within a span the
    movement is from its first reading to the last reading where the meter rose, and the work is every `work` row
    (ts, $-eq) sent in that stretch. A span whose meter never rose, or with no work of ours, adds nothing."""
    eq = moved = 0.0
    start = 0
    bounds = [i for i in range(1, len(pts)) if pts[i][1] < pts[i - 1][1] or pts[i][1] - pts[i - 1][1] > 40
              or pts[i][0] - pts[i - 1][0] > 6 * 3600] + [len(pts)]
    for end in bounds:
        span = pts[start:end]
        start = end
        last = max((j for j in range(1, len(span)) if span[j][1] > span[j - 1][1]), default=None)
        if last is None:
            continue
        sent = sum(e for ts, e in work if span[0][0] < ts <= span[last][0])
        if sent > 0:
            eq += sent
            moved += span[last][1] - span[0][1]
    return eq, moved


def _routes_token_rows(since: float) -> list:
    """The routes rows of ROUTES_TOKEN_LANES after `since`, in the ledger's row shape (ts, runtime, model, tokens, lane,
    input, output, cache read, cache write). No router.db, no routes table or no tok_* columns is no data; a database
    that cannot be read gives none either (the learner's secondary source: the pool then keeps its prior)."""
    db = STATE / "router.db"
    if not db.exists():
        return []
    from cortados_router import router_db
    out: list = []
    try:
        c = router_db.reader(db, timeout=2)
    except sqlite3.Error:
        return out
    try:
        cols = {r[1] for r in c.execute("PRAGMA table_info(routes)")}
        if not {"ts", "lane", "model", "tok_input", "tok_output", "tok_cache_read", "tok_cache_write"} <= cols:
            return out
        for ts, lane, model, i, o, cr, cw in c.execute(
                "SELECT ts, lane, model, tok_input, tok_output, tok_cache_read, tok_cache_write FROM routes "
                "WHERE ts > ? AND tok_input IS NOT NULL", (since,)):
            base = (lane or "").split("#", 1)[0]
            if base in ROUTES_TOKEN_LANES:
                i, o, cr, cw = (int(x or 0) for x in (i, o, cr, cw))
                out.append((ts, base, model, i + o + cr + cw, lane, i, o, cr, cw))
    except sqlite3.Error:
        pass
    finally:
        c.close()
    return out


def fmt(n: float | None) -> str:
    return "?" if n is None else (f"{n / 1e9:.1f} B" if n >= 1e9 else f"{n / 1e6:.0f} M" if n >= 1e6 else f"{n / 1e3:.0f} k")


if __name__ == "__main__":
    for p, v in learn().items():
        print(f"{p:26} {fmt(v.get('tokens_per_pct'))}/pt  capacity ≈ {fmt(v.get('capacity_tokens'))} tokens  left ≈ {fmt(v.get('remaining_tokens'))}  ({v['confidence']}, {v['intervals']} intervals, {v.get('pct_covered', 0)} pts)")
