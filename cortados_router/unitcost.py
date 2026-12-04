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
               ("cursor", "month (Cursor models: Grok, Composer, Auto)"): "cursor:cursor-models", ("cursor", "month (other models: Claude, GPT, Gemini …)"): "cursor:other-models"}
_WINDOW_POOL_CI = {(lane, window.lower()): pool for (lane, window), pool in WINDOW_POOL.items()}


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
            tokens[p].append((ts, int(tok)))
            # Fable draws on its own week AND the account's all-models week (#143), so its work explains both meters.
            on = [p, p[:-len("fable")] + "all"] if p.endswith(":fable") else [p]
            e = standard_usage.eq_usd(prices.get(str(model or "")), standard_usage.weighted_tokens(i, o, cr, cw))
            for q in on:
                if e is None:
                    unpriced[q] += 1
                else:
                    eqs[q].append((ts, e))
    out = {}
    for p, pts in series.items():
        pts.sort()
        num = den = eq = 0.0
        n = 0
        for (t0, u0), (t1, u1) in zip(pts, pts[1:]):
            d = u1 - u0
            if d <= 0 or d > 40 or t1 - t0 > 6 * 3600:      # reset, no movement, or a gap too long to attribute
                continue
            tok = sum(k for ts, k in tokens.get(p, []) if t0 < ts <= t1)
            if tok <= 0:
                continue
            num += tok; den += d; n += 1                    # weighted by Δ%: Σtokens / Σ%
        # The $-eq size counts EVERY interval of a window, also those where the meter (whole percents) did not move:
        # their work is what moves it next time. tokens_per_pct above leaves them out and so reads low, most for the
        # biggest pool; it stays as it was because the old ranking reads it. Movement with no work of ours in the
        # interval is direct use of the login and is left out.
        eq_moved = 0.0
        for (t0, u0), (t1, u1) in zip(pts, pts[1:]):
            d = u1 - u0
            if d < 0 or d > 40 or t1 - t0 > 6 * 3600:
                continue
            work = sum(e for ts, e in eqs.get(p, []) if t0 < ts <= t1)
            if work > 0:
                eq += work
                eq_moved += d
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
    OUT.write_text(json.dumps({"learned_at": time.strftime("%Y-%m-%d %H:%M"), "days": days, "pools": out}, indent=1))
    return out


def fmt(n: float | None) -> str:
    return "?" if n is None else (f"{n / 1e9:.1f} B" if n >= 1e9 else f"{n / 1e6:.0f} M" if n >= 1e6 else f"{n / 1e3:.0f} k")


if __name__ == "__main__":
    for p, v in learn().items():
        print(f"{p:26} {fmt(v.get('tokens_per_pct'))}/pt  capacity ≈ {fmt(v.get('capacity_tokens'))} tokens  left ≈ {fmt(v.get('remaining_tokens'))}  ({v['confidence']}, {v['intervals']} intervals, {v.get('pct_covered', 0)} pts)")
