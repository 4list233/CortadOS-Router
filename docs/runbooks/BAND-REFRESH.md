# Nightly benchmark and model-band refresh

`scripts/band_refresh.py` runs on the Air at 03:17 as `com.cortados.band-refresh`. It replaces the "Proposed nightly
refresh" in `docs/MODEL-BANDS-REFRESH-20261204.md`. Nothing is installed by a merge.

| | Command, from `~/cortados-router` |
|---|---|
| See what would be installed | `scripts/install_band_refresh.sh --dry-run` |
| Install | `scripts/install_band_refresh.sh` |
| Uninstall | `scripts/install_band_refresh.sh --uninstall` |
| Last decision and its reasons | `python3 -B scripts/band_refresh.py status` |
| Back to the previous tables | `python3 -B scripts/band_refresh.py rollback` |
| Allow publishing again after a rollback | `python3 -B scripts/band_refresh.py resume` |
| Decide now, publish nothing | `python3 -B scripts/band_refresh.py run --dry-run` (`--skip-inventory`: no vendor CLI) |

**A run.** `bin/refresh-tiers.sh` builds into `~/.cortados/table-refresh/last-run/stage`. The set is published only if:

- every source is fresh, or carried forward and at most 180 days old, and none lost more than half its rows;
- the tables are valid, every band has its references, and no bar is reachable only by unpriced models;
- up to 3,000 decisions of the last 24 hours, replayed on copies with both table sets, move no lane by more than 10
  points, raise estimated cost by at most 10 %, and lose no route or price;
- the running provider started after the checkout's router code last changed. Older code misreads newer tables. The job
  never restarts the provider; it waits for the next restart;
- no rollback hold is set.

Otherwise the current tables stay. Reasons: `status`, or `~/.cortados/band-refresh.out`. The report also lists band moves
and new models. A new model gets traffic only through the normal rules: ranked, priced, and on a lane that is switched on.

**Publishing** swaps `~/.cortados/tables` with the new set in one rename and keeps the old one as `tables.previous`. The
router reads the folder on every decision, so no restart is needed. The checkout is never written. After the first
publish, a rollback returns to the committed seed. A committed seed with a later build time still wins
(`paths.generated_table`).

**Limits**

- It waits for the full-suite slot before the build and before the replay, but a suite may start during a step; the job
  then continues at background priority. It ends by 06:00 at the latest.
- The replay leaves out pins, local routes, the API credit lane, prompt size and live cool-downs.
- Limits apply per night, against the tables in use. Small moves over many nights can add up.
- LiveBench (its address returns 404) and Artificial Analysis (no key on the Air) are carried from 2026-10-13. Both pass
  180 days in April 2027; every night then says "keep" until the source is repaired or removed in a reviewed change.
