"""POST /v1/cortados/spend (#137): recorded $-eq per child task run, from router.db, for the runners' spend caps
(cost_controls). Owner token only. Metadata only: run ids in, sums and row counts out; no request column is read.
Read from disk on every call, so a provider restart loses nothing (the in-memory run totals would)."""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Callable

from cortados_router.standard_usage import LOCAL_LANE_PREFIX, eq_usd, load_prices, weighted_tokens

PATH = "/v1/cortados/spend"
RUN_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")     # server._RUN_ID_RE
RUNS_MAX = 2000      # a day of one host's tasks is dozens; more is not a spend question, and the answer stays small


def is_local(lane: Any) -> bool:
    return str(lane or "").startswith(LOCAL_LANE_PREFIX) or lane == "local"


def parse(body: dict[str, Any]) -> tuple[list[str], float] | None:
    runs, since = body.get("runs"), body.get("since")
    if not (isinstance(runs, list) and 0 < len(runs) <= RUNS_MAX
            and all(isinstance(r, str) and RUN_ID_RE.fullmatch(r) for r in runs)):
        return None
    if type(since) not in (int, float) or not math.isfinite(since) or since < 0:
        return None
    return runs, float(since)


def by_run(db: Path, runs: list[str], since: float, prices: dict[str, float],
           local_run: Callable[[str], bool]) -> dict[str, dict[str, Any]]:
    """{run: {"usd", "recorded", "unpriced", "local"}} over its routed conversations since `since`. usd is None when
    nothing was recorded for the run (unknown, not 0), unless the provider's own run record says it is on a local node
    (local lanes cost nothing and record no tokens). An unpriced row is counted, never guessed. Raises on an
    unreadable ledger."""
    from cortados_router.provider import usage
    out = {r: {"usd": None, "recorded": 0, "unpriced": 0, "local": 0} for r in runs}
    c = usage._ro_connect(Path(db), router=True)
    try:
        for run, lane, model, i, o, cr, cw in c.execute(
                "SELECT office_run, lane, model, tok_input, tok_output, tok_cache_read, tok_cache_write FROM routes "
                "WHERE ts >= ? AND office_run IS NOT NULL AND tok_turns IS NOT NULL", (since,)):
            rec = out.get(run)
            if rec is None:
                continue
            rec["recorded"] += 1
            rec["usd"] = rec["usd"] or 0.0
            if is_local(lane):
                rec["local"] += 1
                continue
            w = weighted_tokens(i, o, cr, cw)
            e = eq_usd(prices.get(str(model or "")), w)
            if e is not None:
                rec["usd"] += e
            elif w > 0:                                  # a turn with no tokens costs nothing whatever its model
                rec["unpriced"] += 1
    finally:
        c.close()
    for r, rec in out.items():
        if rec["usd"] is None and local_run(r):
            rec["usd"] = 0.0
    return out


def collect(runs: list[str], since: float, records: Any) -> dict[str, Any]:
    """The endpoint's answer. `records`: the registry's RunRecords. Raises when the ledger or the prices cannot be read."""
    from cortados_router import paths
    prices = load_prices()
    if not prices:
        raise RuntimeError("no model prices")

    def local_run(r: str) -> bool:
        s = records.summary(r)
        return bool(s and s.get("models")) and is_local(s.get("provider"))
    return {"runs": by_run(paths.state_dir() / "router.db", runs, since, prices, local_run)}
