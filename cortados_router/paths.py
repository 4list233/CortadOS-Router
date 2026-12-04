"""Where the router finds its shipped data. Owner of the tables directory and the scorer's promotion file.

Runtime state (router.db, scarcity.json, unit-cost.json, reviews.db) lives under CORTADOS_HOME / CORTADOS_HERMES_HOME
(default ~/.cortados). Older modules resolve it themselves; new code uses state_dir() below.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from cortados_router.compat import getenv

ROUTER_ROOT = Path(__file__).resolve().parents[1]


def tables_dir() -> Path:
    """Routing tables, budgets, benchmark scores and inventories: $CORTADOS_ROUTER_TABLES, else this repo's tables/."""
    return Path(getenv("CORTADOS_ROUTER_TABLES") or ROUTER_ROOT / "tables")


# What the benchmark/tier refresh (bin/refresh-tiers.sh) rewrites, relative to the tables directory (#80). The repo ships a
# committed copy of each as the seed; the refresh writes generated_dir() instead, so a run never dirties the checkout.
GENERATED_TABLES = (
    "model-scores.generated.json", "tiers.generated.json", "tiers.prev.json", "community-sentiment.json",
    "benchmarks/scores.csv", "benchmarks/scores.prev.csv", "benchmarks/last-build.txt",
    "inventory/agy.txt", "inventory/codex.txt", "inventory/cursor.txt", "inventory/ollama.txt",
)


def generated_dir() -> Path:
    """Where the refresh writes GENERATED_TABLES (#80): $CORTADOS_ROUTER_GENERATED; else, when $CORTADOS_ROUTER_TABLES names a
    tables directory other than this checkout's, that directory (an explicit tables dir keeps everything in one place);
    else <state_dir()>/tables (~/.cortados/tables). Never this checkout unless CORTADOS_ROUTER_GENERATED names it (the
    reviewed seed rebuild), so a refresh never blocks `git pull --ff-only`. Read at call time."""
    explicit = getenv("CORTADOS_ROUTER_GENERATED")
    if explicit:
        return Path(explicit).expanduser()
    if getenv("CORTADOS_ROUTER_TABLES") and tables_dir().resolve() != (ROUTER_ROOT / "tables").resolve():
        return tables_dir()
    return state_dir() / "tables"


@lru_cache(maxsize=16)
def _stamp(path: str, mtime_ns: int, size: int) -> str:
    """The "generated" time of a JSON table ("YYYY-MM-DD HH:MM", so text order is time order); "" when it has none."""
    try:
        return str(json.loads(Path(path).read_text()).get("generated") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def _generated_at(path: Path) -> str:
    try:
        st = path.stat()
    except OSError:
        return ""
    return _stamp(str(path), st.st_mtime_ns, st.st_size)


def generated_table(rel: str, seed: Path | None = None) -> Path:
    """Read path of a generated table: the refreshed copy in generated_dir() when it exists, else the committed seed in
    `seed` (default tables_dir()). A machine that never ran a refresh reads the seed, exactly as before #80. A seed
    stamped later than the refreshed JSON wins (a reviewed rebuild must not be shadowed by a refresh older than it), and
    so does a stamped seed over a corrupt or unstamped refresh."""
    fresh = generated_dir() / rel
    committed = (seed if seed is not None else tables_dir()) / rel
    if not fresh.exists():
        return committed
    if rel.endswith(".json") and fresh != committed and _generated_at(committed) > _generated_at(fresh):
        return committed
    return fresh


def state_dir() -> Path:
    """The router's runtime state directory: $CORTADOS_HOME, else $CORTADOS_HERMES_HOME, else ~/.cortados (read at call
    time, so a test's throwaway CORTADOS_HOME applies)."""
    return Path(getenv("CORTADOS_HOME") or getenv("CORTADOS_HERMES_HOME") or Path.home() / ".cortados")


def s1_current() -> Path:
    """The promoted CortadOS Router S1 adapter record. Fixed at s1/current.json: s1/serve.py loads it, s1/evaluate.py
    grades against it and s1/nightly.sh writes it, so it has no override that only some of them would honour."""
    return ROUTER_ROOT / "s1" / "current.json"


if __name__ == "__main__":   # `python3 -B -m cortados_router.paths generated-dir`: the refresh scripts ask here, so shell and Python agree
    import sys
    if sys.argv[1:] != ["generated-dir"]:
        sys.exit("usage: python3 -m cortados_router.paths generated-dir")
    print(generated_dir())
