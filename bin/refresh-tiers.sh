#!/bin/bash
# Weekly: what can we reach (inventory) → what do public benchmarks say (scores.csv) → which band is each model in (tiers.generated.json).
# The router hot-reads model-scores.generated.json; if any step fails the previous file stays in place.
# Output goes to the machine-local generated-tables dir (cortados_router/paths.py generated_dir(): $CORTADOS_ROUTER_GENERATED,
# else ~/.cortados/tables), never into this checkout, so a refresh never blocks `git pull --ff-only` (#80). The router reads
# a file there when it exists, else the copy committed under tables/ (the seed). Reads below follow the same rule.
set -u
cd "$(dirname "$0")/.." || exit 1
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"
GEN=$(python3 -B -m cortados_router.paths generated-dir) && [ -n "$GEN" ] || { echo "cannot resolve the generated-tables dir"; exit 1; }
export CORTADOS_ROUTER_GENERATED="$GEN"   # every step below (inventory, fetch, build) writes to the same place
mkdir -p "$GEN/benchmarks" "$GEN/inventory" || { echo "cannot create $GEN"; exit 1; }
newest() { if [ -f "$GEN/$1" ]; then echo "$GEN/$1"; else echo "tables/$1"; fi; }   # refreshed copy, else the committed seed
lines() { { wc -l < "$1"; } 2>/dev/null || echo 0; }
echo "generated tables: $GEN"
[ "${CORTADOS_REFRESH_INVENTORY:-on}" = off ] || bin/refresh-inventory.sh   # off: a dry run that may open no vendor CLI
cp "$(newest benchmarks/scores.csv)" "$GEN/benchmarks/scores.prev.csv" 2>/dev/null
( cd tables/benchmarks && python3 fetch_benchmarks.py ) || echo "fetch failed: keeping previous scores"
[ "$(lines "$GEN/benchmarks/scores.csv")" -gt 1000 ] || { cp "$GEN/benchmarks/scores.prev.csv" "$GEN/benchmarks/scores.csv"; echo "scores.csv looked truncated: restored previous"; }
cp "$(newest tiers.generated.json)" "$GEN/tiers.prev.json" 2>/dev/null
python3 tables/benchmarks/build_tiers.py > "$GEN/benchmarks/last-build.txt" || { cp "$GEN/tiers.prev.json" "$GEN/tiers.generated.json"; echo "tier build failed: restored previous"; exit 1; }
python3 - "$GEN" <<'PY'
import json, sys
a, b = (json.load(open(f"{sys.argv[1]}/{n}.json")) for n in ("tiers.prev", "tiers.generated"))
band = lambda d: {x["family"]: x["band"] for x in d["families"]}
moves = {f: (band(a).get(f), v) for f, v in band(b).items() if band(a).get(f) != v}
print("band changes:", moves or "none")
PY
