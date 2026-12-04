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
| Let a new family take more than its nightly share | `python3 -B scripts/band_refresh.py accept <family>` |

**One revision.** A run first takes the commit the checkout is on (refused when tracked files differ from it) and
exports it with `git archive` into a private folder (mode 0700), with the checkout's untracked machine-local
configuration (`tables/accounts.json`, `s1-endpoints.json`, `resources.json`, `manual-resets.json`,
`sensitive-keywords.txt`). The build, the replays, the checks and the publication all run from that export, with no
`PYTHON*` variable passed on, so a deploy during the run cannot mix code versions. The launcher in the checkout only
exports, starts the exported copy and waits.

**A run.** `bin/refresh-tiers.sh` builds into `~/.cortados/table-refresh/last-run/stage`. The set is published only if:

- every source is fresh, or carried forward and at most 180 days old, and none lost more than half its rows;
- the tables are valid, every band has its label and quality references, `tiering.quality_references` names catalog
  models (they cap the hardest-task bar, live and in the replay), and no bar is reachable only by unpriced models;
- up to 3,000 decisions of the last 24 hours, replayed on copies with both table sets, move no lane by more than 10
  points, raise estimated cost by at most 10 %, and lose no route or price;
- the chosen models keep their quality, measured on the CURRENT set's scale (so a source that inflates a weak family
  cannot pass it off): the mean chosen index falls by at most 2 points, at most 5 % of decisions lose more than 5 points,
  at most 25 % of decisions change model family, and no chosen family's index rises more than 10 points beyond the
  median move of all families (a uniform rescale is not a jump; a larger fall is reported, and the checks before it
  see where that family's traffic goes);
- the same quality holds per use case and band, so a small group (a rare use case, the top band) cannot collapse
  unseen in the total: a decision collapses when its new model is more than 10 points below the current set's bar for
  it (the band's quality reference for that use case, or the earlier pick when that was lower; R0 has no reference and only the
  totals see it). A group is refused when 2 of its decisions collapse, or its only one. A cheaper model that still clears
  the bar is not a collapse, and a single outlier in a large group does not refuse the night. A use case and band with no
  recent decision is checked on a standard task shape per band (`PROBE_SHAPES`), replayed for every use case on both
  sets, by the same rule;
- a family the current set does not know takes at most 15 % of decisions. Its quality is placed on the current scale by
  the median move and must pass the checks above. Beyond 15 % the night keeps the tables and names the family;
  `accept <family>` lifts only the share limit, never the quality checks;
- against a fixed baseline, the same replay and quality checks hold with wider limits (20 lane points, 20 % cost, 4
  points mean quality, 10 % of decisions losing more than 5 points, 50 % family changes, 40 % new families, 20 points
  jump, 20 points below the bar per use case and band). The baseline is the set in use when it was taken and is taken again after 28 days, so small nightly moves add
  up to at most that much per 28 days;
- the checkout is still on the exported commit and clean, and the running provider runs from this checkout and started
  after its router code (`cortados_router/**/*.py`) last changed. Older code misreads newer tables. The job never
  restarts the provider; it waits for the next restart;
- no rollback hold is set.

Otherwise the current tables stay. Reasons: `status`, or `~/.cortados/band-refresh.out`. The report also lists band moves
and new models, the exported revision and the baseline's date. A new model gets traffic only through the normal rules:
ranked, priced, and on a lane that is switched on.

**Working copies.** The copied state (scarcity readings, ledgers, a backup-API copy of `usage.db` and the decisions
without request text), the replay results, the code export and the table copies are deleted when the run ends, however
it ends, dry run included. `last-run/` (or a dry run's folder) keeps only the report, the logs and the staged set.

**Publishing** first refuses a tables folder holding anything but the generated tables (`paths.GENERATED_TABLES`), for
example a hand-written `routing-table.json`, `accounts.json` or `budgets.json`: nothing is changed and the reason is
recorded. It then swaps `~/.cortados/tables` with the new set in one rename. Right after the swap the checkout and the
provider are checked again; a change, or a rollback hold, swaps the old set back. Only then is the swap confirmed
(the set's `.pending` mark removed) and the old set kept as `tables.previous`. A crash before the confirmation is undone
by the next run or rollback. Every file and folder involved is flushed to disk (`F_FULLFSYNC`) before the step that
depends on it. The router reads the folder on every decision, so no restart is needed, and one decision reads one
generation of model scores: the provider's request (`routing.choose`), `execution_routing.select` and `core.resolve`
pin the first set they read (`core.one_generation`), so the candidate universe and every resolve of one request agree. The checkout is never written. After the first
publish, a rollback returns to the committed seed. A committed seed with a later build time still wins
(`paths.generated_table`).

**Limits**

- The full-suite slot is advisory only: the job waits until `suite_slot.py status` is free before the build and before
  the replay, but takes no reservation, so a suite may start during a step; the job then continues at background
  priority. It ends by 06:00 at the latest.
- The replay leaves out pins, local routes, the API credit lane, prompt size and live cool-downs.
- Nightly limits apply against the tables in use; the baseline limits bound what adds up over 28 days, not more.
- The checks around the swap close the race with a deploy that changes the checkout; a deploy that changes the checkout
  after the confirmation finds published tables built by the previous commit, as every deploy does.
- LiveBench (its address returns 404) and Artificial Analysis (no key on the Air) are carried from 2026-10-13. Both pass
  180 days in April 2027; every night then says "keep" until the source is repaired or removed in a reviewed change.
