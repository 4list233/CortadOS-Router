# Scarcity v2 → equal pace: build plan (stages 2–4)

Stage 1 (this document and the "Equal pace (owner decision 2026-12-01, #170)" section of `docs/SCARCITY-V2.md`) is
the design delta. Planner task t20261201142438-b1b8e07f, branch `sv2-equal-pace-design` from main `6da66bc`. Read
`docs/SCARCITY-V2.md` first: this plan only says what each build task changes, owns and must prove.

Standards every stage follows (owner rule 2026-11-28): `standards/00-ENGINEERING-STANDARD.md`, `standards/01-QA-GATES.md`
(4list233/Ai-Coding-std-workflow) and `cstack/LIFECYCLE.md` (4list233/cortados-stack). Gates, named so a child that
cannot see the chat still works to them: spec with the acceptance command below → failing tests committed first
(COD-03, red-then-green pair) → focused tests → the full suite → review by a task other than the builder. Stdlib
only (a dependency is an [ESCALATE]). Never the real `~/.cortados` (tests: `CORTADOS_HOME=$(mktemp -d)`); never a vendor
CLI opened by a test; never a service restarted by a task. The flag `selection.scarcity_v2.enabled` stays **false** in
every stage; the hard rules in `core.resolve` (outward floor → R3, degraded scorer never Claude) are not touched.

Acceptance command of every stage (the stop gate runs it; the verifier re-runs it from a clean checkout):

```
env -u CORTADOS_CHILD_TASK -u CORTADOS_WHOLE_SESSION -u CORTADOS_DELEGATE_BUDGET CORTADOS_HOME=$(mktemp -d) \
  CORTADOS_TASKS_DIR=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest discover -s tests -t . \
&& CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B cortados_router/core.py table \
&& python3 -B scripts/tracker_check.py
```

plus the stage's own focused module (`python3 -B -m unittest tests.<module>`) and, for stages 3/3b, the
`.claude/skills/verify-router/SKILL.md` evidence block. `tracker_check.py` exits 1 on tracker drift that is not the
task's (today: branch `fix-160-codex-cli-version-range`, #174); a task reports that in its handback rather than
touching #60 (the top-level orchestrator is #60's only writer).

## Stage map and ownership

| Stage | Goal | Owned paths (disjoint between 2 and 3) | Depends on |
|---|---|---|---|
| 2 | Polling cadence, scheduler, failed-probe hold, `held`/age in the readings | `cortados_router/scarcity.py`, `cortados_router/reading_state.py` (new), `cortados_router/scarcity_poll.py` (new), `cortados_router/provider/server.py`, `cortados_router/provider/usage.py`, `tables/budgets.json`, `tests/test_scarcity_poll.py` (new), `tests/test_reading_state.py` (new), `docs/SCARCITY-V2.md` §"Equal pace" readings sub-section only, `README.md` "Live view"/scarcity paragraph | — |
| 3 | Equal-pace controller: uniform cap, Cursor/Antigravity/local pools, least-over fallback, exclusions test, `reading_age_s` | `cortados_router/scarcity_v2.py`, `cortados_router/standard_usage.py`, `cortados_router/core.py`, `tables/routing-table.json`, `tests/test_scarcity_v2.py`, `tests/test_standard_usage.py`, `tests/test_scarcity_v2_flag.py`, `tests/test_scarcity_v2_equal_pace.py` (new), `docs/SCARCITY-V2.md` §"Equal pace" controller sub-section only | contract of stage 2's `reading_state` (below); merge after stage 2 |
| 3b | Pins by the controller (step 5) | `cortados_router/provider/routing.py` (`choose_pinned` only), `cortados_router/core.py` (one new helper, `scarcity_v2_account_weights`), `tests/test_scarcity_v2_pins.py` (new), `tests/test_provider_routing.py` | stage 3 merged |
| 4 | Replay with the new pools, per-account human use, per-lane ticks, `--policy equal-pace`, compare table | `scripts/scarcity_v2_replay.py`, `scripts/scarcity_v2_shadow_report.py`, `tests/test_scarcity_v2_replay.py`, `docs/SCARCITY-V2.md` §8 addendum | stages 2 and 3 merged |

Stages 2 and 3 run in parallel on disjoint paths. Stage 3 codes against the **contract** of stage 2's
`cortados_router/reading_state.py` (its tests use a fake callback). Review round 1 (E-D below): stage 3 does **not**
import `reading_state` (its branch would not pass its own suite); the one-line `core.standard_usage_pools` wiring that
passes `reading_state(...)` as the `state` callback is **stage 3c**, a small task after stages 2 and 3 are both merged.
`reading_age_s` needs only the cached reading's `fetched_at` and stays in stage 3. The `tests/test_provider_routing.py`
case moves to stage 3b (its owner). Stage 3b follows 3 (same `core.py`); stage 4 follows 2, 3 and 3c.

## Review round 1 corrections (2026-12-01, reviewer t20261201162132-50665059: PASS WITH CHANGES)

These override the stage texts below where they differ. The builders read this section first.

- **E-A (stage 3, high).** `allocate` gives every rate 0 also when the forecast flexible demand is 0 (`L = 0`,
  pools under cap). The local capacity pool is taken first in `pick` **only** when `overflow_eq_h > 0` or every open
  subscription pool has `cap − F < 0`; with `flex = 0` and room under the caps the pick is a subscription pool. Test:
  `flex = 0`, pools at 40 % and 30 %, local open → a subscription pool, `why` names most room.
- **E-B (stage 2, high).** Hold **until the reading's `reset_epoch`**, not 3 × `POLL_INTERVAL` (E7 as amended).
  `s1/outcome/quota.py:126` consumes `lane_scarcity(max_reading_age_s=3600)` and refuses on `scarcity None`: a held
  figure would make that gate more permissive. Holding is **opt-in**: `lane_scarcity(..., hold=False)` keeps today's
  None; the routing view (`core.lane_health`) opts in; `quota.py` stays strict. Both tested. The design doc's "95 % cap
  test" means: a held reading keeps its used % for the controller's `cap_of` comparison and `refusing` for the gates.
- **E-C (stage 2).** Stage 2 **does change routing with the flag off**: held scarcity and `refusing` feed the v21
  ranking and availability. Intended by the owner's polling rule; no `core.resolve` hard rule is touched. The handback
  states it and carries the verify-router evidence block with a flag-off decision diff.
- **E-D (stage map).** As amended above (stage 3c; `test_provider_routing.py` to 3b).
- **E-F (labels).** E1's 95 is built as recommended; `plan` joins `CONFIDENT_K_SOURCES` (Cursor's cap is 95, tested);
  E5 (local as overflow sink) and E6 (retire `reserve_for_forest_interactive_pct`) are built as recommended and
  reverted if the owner decides otherwise.
- **E-G (stage 3).** No `local_bind` column exists. Local rows in `demand_from_routes` count as **absorbing only**
  (never flexible) until a stage adds the bind reason to the routes row; the doc says so.
- **E-H (tests).** Stage 2: `Scheduler.tick()` under `CORTADOS_SCARCITY_REFRESH=off` never calls `sample`; the health
  test goes through `core.health()` / `candidate_health` on a FakeSc; named tests for the hung-probe bound and the
  top-level stamp. Stage 3: the nine-pool shadow record under `V2_SHADOW_MAX`; the `flex = 0` fallback; the five-hour
  gate keyed **by pool id** in `standard_usage.gated_lanes` and in `core.resolve` (today both key by lane, so a gemini
  gate would also block claude-gpt routes) with a resolve-level test. Stage 3b: `test_pin_account_follows_the_rates`
  asserts B's share within ±5 points of `w_B / (w_A + w_B)` over 1,000 ids. Stage 4: check (1) excludes pools whose
  owner-only baseline `f ≥ L`.
- **Risks** added under "Risks across stages": polling host, long locks, per-lane history lines, Cursor's `info`
  promotion confined to `standard_usage`, the floor's refusals unchanged.

### The `reading_state` contract (stage 2 provides, stage 3 consumes)

```
reading_state(lane: str, v: dict, max_age_s: float, now: float) -> dict
  {"fresh": bool,        # a good reading younger than max_age_s and the last try did not fail (= reading_freshness[0])
   "failed": bool,       # the last try failed after the last good reading (= reading_freshness[1])
   "held": bool,         # failed and the last good reading is younger than max_age_s: use its figures, say so
   "age_s": float|None,  # now − fetched_at of the last good reading; None without one
   "fetched_at": float|None,
   "spent_hold": bool}   # the last good reading said spent/refusing and its reset_epoch has not passed: keep that bit
```

`scarcity.reading_freshness` keeps its `(fresh, failed)` shape and callers (`provider/floor.py`, `core.headroom_pct_for`,
`provider/usage.py`, the agy tests) are unchanged. `reading_state` is the one canonical rule (ENG-03); `scarcity.py`,
`provider/usage.py` and `standard_usage.py` call it, none re-implements it.

---

## Stage 2 — polling cadence, scheduler, failed-probe hold

**Goal.** Readings are taken on a per-lane schedule whether or not the router is routing; a failed probe never improves
an account's standing; every reading carries its age. Nothing in routing's choice changes in this stage (the gates
and the ranking merely stop losing their input after a failed try).

**Files and functions.**

1. `cortados_router/scarcity.py`
   - `POLL_INTERVAL = {...}` next to `MIN_INTERVAL` (values: the Polling table below), with `POLL_OFFSET` (start
     stagger per lane) and `HOLD_MAX_AGE_FACTOR = 3` (held max age = 3 × the lane's POLL_INTERVAL). Loaded from
     `tables/budgets.json` `lanes.<lane>.poll_interval_s` when present (owner-tunable), the constants as defaults.
     Invariant, tested: `POLL_INTERVAL[lane] ≥ MIN_INTERVAL[lane]` for every lane.
   - `_sample_locked`: `_interval(lane)` returns `POLL_INTERVAL` (the cadence). `force=True` bypasses `POLL_INTERVAL`
     but **not** `MIN_INTERVAL` ([ESCALATE E8]). New keyword `serial: bool = False`: run the due lanes one after
     another (each under its probe's own timeout) instead of parallel threads joined at 240 s; the scheduler passes
     `serial=True`, the lazy path keeps today's parallel run.
   - `current()`: unchanged behaviour, plus: when `scarcity_poll.running()` is true in this process the lazy
     background `sample()` is not started (the scheduler owns the cadence; the managed-local refresh is unchanged).
   - `lane_scarcity()`: calls `reading_state`. `held` → publishes the last good reading's `scarcity`, `tightest`,
     `refusing` and `pools` with `held: True`, `age_s`, and `expiring_pct: 0`. Not held and not fresh → as today
     (`scarcity None`, `pools {}`), **except** `refusing` stays True while `spent_hold` (the spent bit keeps the last
     good reading until its own `reset_epoch`). Rows gain `fetched_at`, `age_s`, `held`.
   - `reading_freshness`: body moves into `reading_state`; the function becomes a two-field view of it.
   - A history line is still appended only for a good sample (unchanged).
2. `cortados_router/reading_state.py` (new, pure, stdlib): `reading_state` as in the contract; `held_max_age_s(lane)`.
3. `cortados_router/scarcity_poll.py` (new): the scheduler. `Scheduler(sample=scarcity.sample, interval_s=60,
   clock=time.time, lanes=...)` with `start()` (daemon thread), `tick()` (pure step, tested without a thread: computes
   the due lanes from the cache's `tried_at` against `POLL_INTERVAL` and the start offsets, calls
   `sample(only=due, serial=True)`), `running()`. Disabled (no thread, `running()` False) when
   `CORTADOS_SCARCITY_REFRESH=off`, when `CORTADOS_HOME` is unset-and-tests (the suite sets a throwaway home), or when
   the provider runs `--fixed-model`. Lanes the sampler reports `not-configured` are skipped without a probe (as
   today). A `sample()` that cannot take `scarcity.lock` returns the cache (unchanged); the tick logs once and moves on.
4. `cortados_router/provider/server.py` `serve()`: after the reaper thread, `scarcity_poll.start_default()` when
   routing is on. A log line names the cadence table. No other change.
5. `cortados_router/provider/usage.py` `_one_lane`: `held` and `spent_hold` published next to `stale` (a held lane is
   shown with its figures and a `held` flag, not as empty/stale).
6. `tables/budgets.json`: `lanes.<lane>.poll_interval_s` for claude, codex, cursor, antigravity, anthropic-api, local
   (the table's values), with a `_doc` naming the owner rule and the Polling table; `policy.reserve_for_forest_interactive_pct`
   removed ([ESCALATE E6]: read by no code; a grep of `*.py` finds only the v2 doc's §7 citation).
7. Docs: `docs/SCARCITY-V2.md` readings sub-section gains the final values; `README.md` gets one paragraph ("Usage
   readings are polled on a schedule…"). The provider needs **one restart** to start the scheduler; until then the lazy
   path continues. The task never restarts it; the handback says so.

**Why a timer thread and not a launchd job (candidate B).** The thread adds no plist, no new process competing for the
flock, no second copy of the environment allowlist, and it reads the same `CORTADOS_AGY_BIN` / accounts config the
provider already holds; the existing `scarcity.lock` already serialises it against the Hermes plugin and ad-hoc CLI
samples. Its one cost is that it lives only while the provider does, which is exactly when readings are needed, and
that the provider must be restarted once. A launchd job would sample while the provider is down (no consumer) and
would open vendor CLIs from a second process on the Air.

**Cost bound on the Air.** One probe at a time (serial run), lanes staggered at start (claude +0, codex +5 min,
claude#b +10, cursor +15, antigravity +25), so under the table's cadences at most one vendor TUI is normally open and
after a laptop sleep the backlog runs serially (≤ 5 probes × ≤ 100 s). Memory: one `claude` TUI (not two) at a time.

**Acceptance tests.** `tests/test_scarcity_poll.py` and `tests/test_reading_state.py` (fakes only: a fake
`sample` recording calls, a fake clock, a throwaway `CORTADOS_HOME`; no vendor CLI, no thread needed for `tick()`):

- `test_poll_interval_never_below_min_interval`: for every lane, `POLL_INTERVAL ≥ MIN_INTERVAL`; the budgets.json
  values load and a value below `MIN_INTERVAL` raises at load (never silently clamped).
- `test_tick_samples_only_due_lanes_serially`: cache with `tried_at` per lane; a tick at t calls `sample(only=[the lanes
  past POLL_INTERVAL + offset], serial=True)` and nothing else; a second tick 60 s later calls none.
- `test_offsets_stagger_the_first_round`: from an empty cache, successive ticks sample claude at +0, codex at +5 min,
  claude#b at +10, cursor at +15, antigravity at +25 (one lane per tick), never two in one tick.
- `test_refresh_off_disables_the_scheduler`: with `CORTADOS_SCARCITY_REFRESH=off`, `start_default()` starts no thread,
  `running()` is False, and `current()` behaves exactly as today (the existing cache-only guarantee).
- `test_lazy_trigger_skipped_while_scheduler_runs`: with `running()` True, `current(max_age_s=0)` starts no background
  sample; with it False, it does (today's behaviour, pinned).
- `test_force_bypasses_poll_but_not_min_interval` ([ESCALATE E8] as recommended).
- `test_failed_probe_holds_the_last_good_reading`: a lane record with `error`, `tried_at > fetched_at`, `fetched_at`
  20 min old → `reading_state` gives `fresh False, failed True, held True, age_s ≈ 1200`; `lane_scarcity` publishes the
  old `scarcity` (e.g. 0.8 at 97 %), `refusing`, `pools`, `held True`, `expiring_pct 0`; `core._health_row` on that row
  gives `ok True` with `scarcity 0.8` (not None). Fixture: the 11-29 22:57 shape from `docs/REACTIVE-SCARCITY-SCOPE.md`
  §2.3(6) (A at 97 %, parser error).
- `test_held_beyond_max_age_expires_the_pace_but_keeps_spent`: the same record 4 h old → `held False`, `scarcity None`;
  a record whose last good reading said 99 % used with `reset_epoch` in the future → `spent_hold True` and
  `lane_scarcity[...]["refusing"] True`; with `reset_epoch` in the past → False.
- `test_a_failed_probe_never_improves_a_credit`: held row's `expiring_pct` is 0 even when the last good reading had a
  positive expiring credit.
- `test_usage_view_publishes_held`: `usage._one_lane` on a held record → `held True`, figures present, `stale False`;
  on an expired one → `stale True`.
- `test_reading_freshness_shape_unchanged`: `(fresh, failed)` for the three cases equals today's values (pins the
  callers' contract).
- Red-then-green: the hold tests are committed failing first (today they fail on `scarcity None`).

**Risks.** (a) The 240-s join is per thread today; a serial run must bound each probe by its own `tui_capture` timeout
or a hung CLI blocks the scheduler: test with a fake sampler that sleeps past the bound. (b) `covers_subscriptions`
stamps the top-level `fetched_at` only when every subscription lane was in `only`: the scheduler passes the due lanes,
so the top-level stamp must instead mean "the schedule is current" (set on every tick that found no lane overdue by
more than its POLL_INTERVAL): otherwise other processes' `current()` sees the top-level stamp old forever and starts
redundant lazy samples (the flock makes them harmless but costly). Tested. (c) A held reading older than the floor's
`MAX_READING_AGE_S` (1 h) is still refused by `provider/floor.py` for header clients: unchanged and correct.

---

## Stage 3 — the equal-pace controller

**Goal.** The controller's cap is uniform, every lane the router can reach is a pool, the fallback is "least over its
cap", the controller never picks an excluded route, and each decision records its reading age. Flag off throughout; the
shadow record changes shape only by additions.

**Files and functions.**

1. `cortados_router/scarcity_v2.py`
   - `cap_of(p, cfg)`: `cfg["cap_pct"]` (default `CAP_PCT = 95.0`) for a subscription pool, 100 for spend-down,
     `− UNSIZED_CAP_PENALTY` as today; `owner_pct` no longer read. `RESERVE_OWNER_FACTOR` removed;
     `RESERVE_BASE_PCT` renamed `CAP_PCT` (the table key `reserve_base_pct` is read as a fallback for one version,
     then dropped).
   - `eligible(p)`: `p.get("plannable")` (set by `standard_usage`, below) instead of `sub == "all"`: a main pool, or a
     sub-pool of a lane with no main window (Antigravity's two groups), or a capacity pool.
   - `allocate(pools, flex_eq_h, cfg)`: spend-down first (unchanged); water-fill the subscription pools (unchanged
     maths, new caps); then `overflow_eq_h = max(0, flex_rest − absorb(cap))`: the demand the subscription pools cannot
     take at their caps is offered to **capacity pools** in proportion to their `capacity_eq_h` (each gets
     `min(capacity, share)`); the result gains `overflow_eq_h` and per capacity pool `rate_eq_h`, `capacity_eq_h`,
     `kind: "capacity"`.
   - `pick(...)`: unchanged weights; the all-zero fallback becomes: an open capacity pool with `capacity_eq_h > 0` and
     a qualifying route first (ties by hash), else the open pool with `max(cap − F)` (negatives included, "least
     over"), ties by hash. `why` says `most room under its cap (N points)` or `least over its cap (N points)` or
     `overflow: local capacity`. Never `None` while a planned, ungated pool has a qualifying route.
   - `summary()`: pools gain `age_s` and `held` (from the pool record) and the record gains `overflow_eq_h`.
2. `cortados_router/standard_usage.py`
   - `pools_from_reading(..., state=None)`: the `freshness` callback is replaced by a `state` callback with the
     `reading_state` contract (None → every reading fresh, as today). `held` → not excluded; the record gains
     `held: True`. `age_s` on every pool record (None without a reading). `stale reading` / `last reading failed`
     exclusions apply only when not held (`UNTRUSTED_READING` keeps `"last reading failed"` for the unheld case).
   - **Cursor**: the `info` window is the lane's main pool: `pool_key("cursor", "info") == "cursor"`, `sub` recorded as
     `"all"`, kind `month`; `cursor-models` / `other-models` stay sub-pools (not plannable); `route_pool` then counts a
     Cursor route against `cursor`. `pool_size`: `K_source "plan"` from `cfg["k_plan_included_usd"]["cursor"]` ÷ 100
     (table: 20 → 0.20), confident.
   - **Antigravity**: `plannable` True for `antigravity:gemini` and `antigravity:claude-gpt` when the lane has no
     `all` window; each pool's own `week (...)` window binds; the five-hour gate per pool (`gate` taken from the
     group's own five-hour window, not the lane's). `pool_size` from `k_prior_eq_per_pct["antigravity:gemini"]` /
     `["antigravity:claude-gpt"]`; absent → `K None`, `unsized`, not planned ([ESCALATE E3]).
   - **Local**: `capacity_pool(local_lane_record, nodes, prices)` → one record per served local node with a fresh gate
     report: `pool "local:<node>"`, `kind "capacity"`, `plannable True`, `capacity_eq_h` = `(limit − inflight) ×
     tokens_per_s × 3600 / 1e6 × blended $/1M ÷ 2` (tokens/s: the deployment's `measured_tokens_per_second`, else the
     model's catalogue `tokens_per_s`; neither → `unsized`), `age_s` from the gate report's time. Inputs come from
     `local_lane.gate_report` through a callable injected by `core.standard_usage_pools` (no network in the pure
     function). `route_pool` for a local route is its node's pool.
   - `demand_from_routes`: rows on `local`/`local-pro` are no longer skipped: they count as `absorbing` for the
     capacity pool (so the shadow report can show what local took); they stay out of `flex_eq_h` only when the row's
     bind reason is sensitive/prefer/auto (`local_bind` column present) — otherwise flexible as any route.
     [BOUNDED: rows without a bind reason count as flexible.]
3. `cortados_router/core.py`
   - `standard_usage_pools()`: passes `state=lambda lane, v: reading_state(lane, v, held_max_age_s(lane), now)` and the
     local gate reader. `_scarcity_v2_pick`: unchanged shape; `why` text for the new fallbacks.
   - `EXTRA_COLUMNS += (("reading_age_s", "REAL"),)`; `log_route` writes `now − fetched_at` of the chosen lane's last
     good reading from `scarcity.current(refresh=False)` (NULL for a lane without one or a local route without a gate
     report). `_scarcity_v2_record` passes the per-pool `age_s`/`held` through.
   - The rule text for a controller route onto a pool over its cap: `scarcity v2: <lane>/<model> for this
     conversation (over its cap by N points; least over)`. Flag off: text only in the shadow record.
   - No change to the hard rules, `apply_reserve`, `static_scarcity_rank`, the degraded path or `gate_blocked`.
4. `tables/routing-table.json` (v25): `selection.scarcity_v2`: `cap_pct: 95` replaces `reserve_base_pct` /
   `reserve_owner_factor`; `k_plan_included_usd: {"cursor": 20}`; `k_prior_eq_per_pct` gains the two antigravity keys
   **only when the owner sets them** (E3); `local_capacity: {"enabled": true, "overflow_only": true}`; `_doc` updated;
   `updated_by` names #170. `enabled` stays false. `core.py table` → `table v 25 ok`.

**Acceptance tests.** `tests/test_scarcity_v2_equal_pace.py` (new; fixtures: `tests/test_routing_underuse_143.py`'s
`FakeSc`, `week`, `grant`, `health`, `MS`, `ACCOUNTS`; `tests/test_standard_usage.py`'s `audit_reading` extended with a
cursor lane (`month (included, both pools)` 1 %, the two sub-pool months, reset +225 h), an antigravity lane (two
groups, week + five-hour each, no `all` window, plan "Google AI Pro") and a local gate report
(`limit 2, inflight 0, tokens_per_s 40, price 0.2`)), plus updates named per test in the three existing modules:

- `test_cap_is_uniform_and_ignores_owner_use`: `cap_of({"owner_pct": 61, "K_source": "prior"}) == 95`; spend-down 100;
  unsized 85. (`tests/test_scarcity_v2.py::test_reserve_formula` is replaced by this; the change names #170.)
- `test_section_3_4_under_equal_pace`: the §3.4 inputs: A's baseline 86 < cap 95 → A now gets a rate; `L` solved over
  A, B and Codex; every pool's `F` equal to `L` (within 0.01) or its own `f` when above `L`.
- `test_owner_use_raises_the_baseline_not_the_cap`: two runs differing only in `owner_pct_h` for A: A's `f` rises,
  its rate falls, its `cap` is identical.
- `test_all_zero_picks_least_over_its_cap`: every pool's `f` above 95 (A 97, B 96, Codex 99) → the pick is B (least
  over), `why` says `least over its cap`; ties (A 96, B 96) by hash, both outcomes reachable with two keys; never
  `None` while a route qualifies.
- `test_overflow_goes_to_local_capacity_then_least_over`: subscription pools at cap with demand left → `overflow_eq_h
  > 0`, the local pool's rate = min(capacity, overflow); in the all-zero fallback an open local pool with capacity is
  picked before a pool over its cap; a local pool with `inflight == limit` (capacity 0) is not.
- `test_local_is_not_offered_below_the_caps`: with room under the caps, the local pool's rate is 0 and it has no weight
  (overflow-only, E5 as recommended).
- `test_cursor_is_one_pool_sized_by_its_included_dollars`: pool id `cursor`, `K 0.20`, `K_source "plan"`, kind
  `month`; `route_pool("cursor", "cursor-models", planned) == "cursor"`.
- `test_antigravity_plans_two_pools_without_an_all_window`: ids `antigravity:gemini`, `antigravity:claude-gpt`, each
  with its own `H` and gate; with no prior → both `unsized`, excluded, and `allocate` lists them in `excluded`.
- `test_five_hour_gate_is_per_antigravity_pool`: gemini's five-hour at 96 % gates `antigravity:gemini` only.
- `test_held_reading_is_planned_and_marked`: `state` returns held for Codex → the pool is eligible, `held True`,
  `age_s` set; expired → excluded `stale reading`.
- `test_reading_age_is_recorded_per_route`: `log_route` writes `reading_age_s ≈ now − fetched_at` for the chosen lane;
  NULL for a lane without a reading; the v2 record's pools carry `age_s`/`held`; the migration adds the column to an
  old db (`PRAGMA table_info`).
- `test_controller_never_picks_an_excluded_route`: `resolve` with `allowed_routes` lacking `claude#b/claude-opus-5-5`
  (what `x-cortados-avoid-model` / `exclude_models` do in `routing.choose`) → the shadow pick never names it even when
  its pool has the highest rate; and `tests/test_provider_routing.py` gains one case through `routing.choose` with
  `avoid_model` set and the v2 flag on in a test table: the served route is not the avoided model and
  `exclude_relaxed` is NULL.
- `test_hard_rules_unchanged`: outward → R3 and degraded → never Claude with the flag on (reuse
  `tests/test_scarcity_v2_flag.py`'s cases; they must stay green unchanged).
- `test_flag_off_routes_exactly_as_main`: the existing `FlagOff` test stays green; the checked-in table has
  `enabled: false`.
- Red-then-green: the cap, fallback, Cursor, Antigravity and `reading_age_s` tests committed failing first.
- Verification: `.claude/skills/verify-router/SKILL.md` evidence block in the handback.

**Risks.** (a) Promoting Cursor's `info` window changes `pools_from_reading`'s output for every reader
(`core.py standard` table, the shadow record): additive keys only, and the `info` promotion is confined to lane
`cursor`. (b) Local capacity depends on a gate report that may be seconds old: `age_s` is recorded; a report older than
the gate's own `max_age_s` makes the pool unsized for that sample (never a guessed capacity). (c) `demand_from_routes`
counting local rows raises `flex_eq_h` slightly: the shadow report shows the delta before the flag ever turns on.
(d) A uniform 95 cap with the owner's use already at 80 on A and B means routed work on Claude stops at 95, not 90:
that is the owner's rule (no reserve); the floor's 95 % stop and the 1-hour-before-reset rule are unchanged.

---

## Stage 3b — pins by the controller (step 5)

**Goal.** A `sub/claude-*` pin's account is chosen by the controller's rates under `selection.scarcity_v2.enabled`;
all-zero → most room / least over; `static_scarcity_rank` + configured order remain for the flag off and the unscored
fallback path. Bounded to Claude pins (Codex pins have one login; vendor pins have one lane).

**Files and functions.**

1. `cortados_router/core.py`: `scarcity_v2_account_weights(model, accounts, key) -> {"weights": {lane: w}, "alloc":
   summary, "pick": lane | None, "why"}`: pools + `allocate` as `_scarcity_v2_pick`, weights `r_a / price(model)` for
   the account lanes whose pool is planned and whose Fable sub-pool (for a Fable pin) is not excluded; `pick` by
   `split_pick(key)`; all-zero → `max(cap − F)`, hash tie. Returns `{"error": name}` on any exception (never raises).
2. `cortados_router/provider/routing.py` `choose_pinned`: after the fit, floor, reserve and health gates (unchanged),
   when the flag is on and `provider == "claude-cli"`: `live` is ordered by the controller's pick first (the rest by the
   static ranking), the routes row's `hard_rules` says `scarcity v2 pin: <lane> (rates …)` and the shadow columns
   are written as for a scored route. Flag off: exactly today. Controller error → today's ranking, rule says so.
   `spared_reserves` still runs before (an explicit `reserve: true` override is honoured).

**Acceptance tests.** `tests/test_scarcity_v2_pins.py` (new; the `ShadowBase` fixtures, a fake `floor`):

- `test_pin_account_follows_the_rates`: A 69 % / B 40 % (the 11-28 00:13 reading, both "demoted" today) → with the flag
  on the pin goes to B for the large majority of 1,000 conversation ids (B's rate ≫ A's), and A gets a share
  proportional to its rate, never by configured order.
- `test_all_zero_most_room`: A 96 / B 73 → B; both over the cap → least over.
- `test_reserve_account_still_spared`, `test_client_floor_still_applies`, `test_fable_pin_needs_the_fable_sub_pool`,
  `test_codex_pin_unchanged`, `test_flag_off_is_static_rank_then_configured_order` (pins today's behaviour),
  `test_controller_error_keeps_static_rank`.
- `tests/test_provider_routing.py`: the routes row of a controller-ranked pin carries `v2_pick`, `v2_shadow`,
  `reading_age_s`.
- Red-then-green: `test_pin_account_follows_the_rates` committed failing first (today it fails: configured order → A).

**Risks.** `choose_pinned` is called thousands of times a day; the allocation reads `standard_usage.inputs` (cached per
5-min tick) and the scarcity cache file. Measure one call (< 20 ms expected); if not, cache the allocation per tick in
`core` behind the same lock as `inputs`.

---

## Stage 4 — replay

**Goal.** `scripts/scarcity_v2_replay.py` shows, on a copied home, where every pool ends under today's routing and
under equal pace, with the new pools, per-account human use measured from the copied history, per-lane sample ticks
from the polling table, and the uniform cap. The live-home refusal stays.

**Files and functions** (`scripts/scarcity_v2_replay.py`):

- Pools from the copied `scarcity.json`: `claude`, `claude#b`, `codex`, `anthropic-api` as today plus `cursor` (its
  `info` month), `antigravity:gemini`, `antigravity:claude-gpt` (when the copy has them) and a `local:<node>` capacity
  pool from a `--local-capacity-eq-h` argument (the copy holds no gate report).
- Human use **per account from the copied history**: `standard_usage.owner_direct_rates` over the history and the
  copied `usage.db` ledger (a `--owner-rate` stays as an override for a pool without a measurable span; the result's
  `notes` say which pools used which).
- Sample ticks **per lane** from `scarcity.POLL_INTERVAL` (no fixed 20-min `TICK`; each lane's reading advances on its
  own cadence, so the router sees Claude at 20-min granularity and Cursor at 35).
- `--policy equal-pace`: `scarcity_v2.allocate` / `pick` as shipped by stage 3 (the replay imports the modules, as it
  does today), pins by `core.scarcity_v2_account_weights` (stage 3b) when present.
- `--compare`: a per-pool table "end-of-window used % today (before) vs equal-pace", with the owner's own share per
  pool, the routed share, and two checks: **(1) every pool that had qualifying demand ends within 5 points of the
  others** (`PASS`/`FAIL`, the spread printed); **(2) no pool left unused while demand exceeded its room** (a pool with
  a qualifying route and `cap − F > 5` while any other pool was over its cap in the same hour → `FAIL`, hours listed).
- `scripts/scarcity_v2_shadow_report.py`: prints `reading_age_s` percentiles and the `held` count per pool.

**Acceptance tests** (`tests/test_scarcity_v2_replay.py`, extended; synthetic copies only):

- `test_equal_pace_policy_runs_with_the_new_pools`: a synthetic copy with cursor and antigravity lanes → the result's
  `projected_end` has the new pool ids; the compare table prints them.
- `test_owner_rate_is_measured_per_account_from_the_history`: a synthetic history where A moves 0.4 %/h unexplained
  and B 0.1 %/h → the replay's owner rates per account match within 0.02 %/h; `--owner-rate` overrides only pools
  without a span, and the note says so.
- `test_lanes_tick_on_their_own_cadence`: the simulated readings' `fetched_at` advance by `POLL_INTERVAL[lane]`.
- `test_within_five_points_check_passes_on_a_balanced_synthetic_week_and_fails_on_an_unbalanced_one`.
- `test_no_unused_pool_check`: a pool with room while another overflows → `FAIL` naming the hours.
- `test_refuses_the_live_home_and_writing_into_the_copy` stays green unchanged.
- The §8 run cannot be reproduced on a synthetic copy; the owner runs the real copy and pastes the compare table into
  `docs/SCARCITY-V2.md` §8 addendum (metadata only, as §11 says).

**Acceptance target (owner-run on the real copy).** Every pool that had qualifying demand ends within 5 points of the
others; none left unused while demand exceeded another's room; the API grant's pacing unchanged.

---

## Polling

Owner formula: just behind the vendor's own limit; never faster than the vendor allows; never hours old. Readings taken
on schedule while the router is idle. Evidence: the Air's `scarcity-history.jsonl`, last 7 days (261 rows); the
orchestrator's read-only scan of the Claude Code 2.1.333 binary and of the public `openai/codex` source
(`codex-rs/tui/src/app/background_requests.rs`, `app_event.rs`, `codex-rs/tui/src/chatwidget/rate_limits.rs`, read
2026-12-01); the scope doc §1. No vendor CLI was opened for this plan. The Claude 60 s / 1 h constants are the CLI's
own cache rules, not the server's limit; "the figure moves within 20 min" is bounded by the sampling itself (nothing
sampled faster), so it is a lower bound on the vendor's cadence, not a measurement of it.

| Lane | Vendor limit / cadence (source) | Observed (Air history, 7 d) | `MIN_INTERVAL` today (floor, kept) | **`POLL_INTERVAL`** (recommended) | Held max age (3×) | Label |
|---|---|---|---|---|---|---|
| claude (A), claude#b (B) | The CLI caches `/api/oauth/usage` in `.claude.json` `cachedUsageUtilization` and will not re-fetch while the cache is younger than **60 s** (binary constant `sn = 60000` ms); it discards a cached figure older than **1 h** (`Ii = 3600000` ms). So the vendor allows a fresh general-panel read every ≥ 60 s. The per-model panel (Fable week) is server rate-limited (the probe presses `r` twice; interval unknown). TTL of the cache as the owner's formula would use it: **to confirm** against the handback's binary scan; the values above are what was found. | median gap 20.6 min, p90 55 min, max 10.4 h; the week figure changes between consecutive 20-min samples (shortest gap with a change 20.0 min) → the vendor figure moves at least every 20 min | 900 s | **20 min** per account (A +0, B +10 min offset: one `claude` TUI at a time, a Claude reading every 10 min across the two) | 60 min | **cost-bound, not vendor-bound**: each probe is two `claude` TUI processes for 15–100 s on the 16 GB Air; 20 min matches the observed change granularity and the active-hours cadence today |
| codex | `/status` is a `StatusCommand` read of `account/rateLimits/read` (backend `/wham/usage`): **live per probe** (`background_requests.rs`). The TUI's own periodic poll (`codex-rs/tui/src/chatwidget/rate_limits.rs` `rate_limit_refresh_interval`, read by the orchestrator 2026-12-01) is **every 60 s**, tightening to 30 s at ≥ 75 % used, 15 s at ≥ 90 %, 5 s at ≥ 99 %. Origins: `StartupPrefetch`, `StatusCommand`, `UsageMenu`, `ResetPicker`, `ResetConsume`, `Recovery`, `Periodic` (`app_event.rs`). **Vendor-side limit: ≥ 60 s** (the CLI's own cadence). | as claude: the week figure moves within 20 min | 900 s | **20 min** (offset +5 min) | 60 min | **cost-bound, not vendor-bound** (one `codex` TUI, ~10–30 s per probe); 20 min is 20× the vendor's own floor and matches the observed change granularity |
| cursor | No documented refresh cadence for `cursor-agent /usage` or the dashboard (Cursor help "Usage and limits" states none; forum reports of delayed dashboard updates). The `cursor.com/help/...` URL redirected to a third-party host on 2026-12-01 and was not followed. | 140 samples at median 42 min; the value **never changed** (1 % used of the included month, plan Cursor Pro, reset in 225 h) | 1800 s | **35 min** (offset +15 min) — just behind an **assumed** 30-min dashboard refresh | 105 min | **assumed vendor cadence; recommend** ([ESCALATE E9]) |
| antigravity | `agy /usage` shows "Refreshes in …" per group: that is the window reset, not the reading cadence. `docs/AGY-LANE.md` says the probe runs every 30 min. Vendor reading cadence unknown. Not signed in on the Air (9 samples, `signin_timeout`). | 9 samples, all failing | 1800 s | **35 min** (offset +25 min) | 105 min | **assumed; recommend**. Lifting `ceiling_tokens.antigravity = 0` and the Air sign-in are [ESCALATE E4] |
| anthropic-api | Self-metered ledger (`api_credits.py`), no CLI, no vendor limit | every sample | 300 s | **5 min** (unchanged) | 15 min | own ledger |
| local | Node telemetry / gate report, no window | own 60-s thread | 60 s | **60 s** (unchanged, its own thread) | 120 s (the gate's `max_age_s`) | telemetry |

Schedule cost: with the offsets above and the cadences (20/20/20/35/35 min) at most one vendor TUI is open at a time
in steady state; after a sleep the backlog runs serially. The Claude per-model panel's server rate limit is respected
by the existing two-press retry; the general panel's 60-s floor is 20× under the chosen interval.

---

## [ESCALATE] items (owner decisions; each with the planner's recommendation)

| # | Decision | Recommendation |
|---|---|---|
| E1 | **Uniform cap value**: 95 % for every subscription pool (= the provider floor's stop line), 100 for spend-down; unsized −10. | Adopt 95 / 100 / −10. 95 is already the floor's hard stop, so the controller aims exactly where the gate closes; a lower uniform value would idle paid quota, against "never unused pools". |
| E2 | **Cursor's K**: the plan's included dollars. Cursor Pro's included API-priced usage is taken as $20/month → K 0.20 $-eq per %. | Confirm the $20 from the owner's Cursor billing page; store as `k_plan_included_usd.cursor` (table). If the plan changes, the number changes in one place. |
| E3 | **Antigravity K priors** for `antigravity:gemini` and `antigravity:claude-gpt` ($-eq per % of each group's week). No calibration interval exists (the lane has never been read on the Air). | Set no prior now: the pools stay `unsized` and unplanned until the owner gives a figure or `unitcost.learn` has a confident learned value after the lane is signed in. Do not guess. |
| E4 | **Lift `ceiling_tokens.antigravity = 0`** (the 2026-10-04 containment) and sign agy in on the Air (#170 says "Antigravity to be signed in on the Air"). | Sign in first (quota reading only; no routing changes). Lift the ceiling only after the stateless agy lane (#175) is on and the byte guard is verified, as `budgets.json`'s own note requires. Not part of stages 2–4. |
| E5 | **Local as a pool**: L1 overflow sink (recommended) vs L2 competing at every level with its utilisation as its "used %". | L1. In $-eq a local hour is cents, so under L2 local's weight is negligible anyway; L1 serves "never overflow" directly and leaves the existing local bindings (sensitive, prefer, R0 auto_route, index route) as the only ways local is chosen below the caps. |
| E6 | **`budgets.json` `policy.reserve_for_forest_interactive_pct: 30`**: read by no code; retire or re-purpose as a cap. | Retire (stage 2 owns `budgets.json`). Re-purposing it as a cap (70 %) contradicts the no-reserve decision. |
| E7 | **Hold duration.** Review round 1: a failed probe holds the last good reading's scarcity, refusing, pools and tightest **until that reading's binding window `reset_epoch`** (used % cannot fall before a reset), marked `held` and `stale`; the 3 × `POLL_INTERVAL` age only marks the display state and keeps the expiring credit at 0. The earlier "expire the pace after 3 × POLL_INTERVAL" would have made a 97 % account look neutral again after an hour of failures. | Adopt the until-reset hold. The 6-hour `lane_scarcity` default stays as the outer bound for lanes without a reset in their reading. |
| E12 | **Claude and Codex poll values (20 min)** break the owner's formula literally: both vendors allow a read every ≥ 60 s (the CLIs' own cadence), so "just behind the limit" would be ~61 s. 20 min is **cost-bound** (each Claude probe is two `claude` TUI processes for 15–100 s on the 16 GB Air). | Adopt 20 min now (one TUI at a time, staggered). If the owner wants closer tracking, the cheap path is the reactive scope's heartbeat (`docs/REACTIVE-SCARCITY-SCOPE.md` stage 1: the Pro's sessions refresh `cachedUsageUtilization` and the heartbeat carries it), not faster PTY probes. |
| E13 | **"Lowest used % relative to its pace" is read as "the same forecast end level L at each pool's own reset"** (water-fill with expiry pressure `1 / H_p`), not as a comparison of raw used %. Worked example: A at 80 % resetting in 24 h and Codex at 20 % resetting in 6 days both take work: A's rate is `12.5 × (L − 80) / 23`, Codex's `11 × (L − 20) / 143`; with L = 95 that is $8.2/h to A and $5.8/h to Codex, so A still gets work in its last day while Codex, far behind, gets a steady share for six days. Under a raw-% comparison Codex would take everything and A's last 15 points would lapse at its reset — the "unused pool" the owner forbids. The owner's example (Codex/Cursor/agy first until ~80 %, then Claude) holds when the windows are in similar phases. | Adopt the water-fill reading; show the owner this example. |
| E8 | **`sample(force=True)`** (the CLI's `--force`): bypass `POLL_INTERVAL` only, or `MIN_INTERVAL` too (today's behaviour)? | Bypass `POLL_INTERVAL` only. "Never faster than the vendor allows" should hold for the owner's own `--force` too; a probe within `MIN_INTERVAL` is refused with a message naming the floor. |
| E9 | **Cursor and Antigravity poll values** (35 min) rest on an assumed 30-min vendor cadence. | Adopt 35 min and read the actual cadence off the first two weeks of history (the stage-4 shadow report prints per-lane change intervals); adjust the table then. |
| E10 | **Owner-active rule (2 h)** stays for drain and burn-up (§6, §7) but not for routing: should an account the owner used in the last N minutes also get no *pins* (scope doc E8)? | No: under equal pace his use raises the account's baseline and that is the whole protection the owner asked for ("no fixed reserve on A"). Revisit only if the shadow report shows pins landing on an account he is actively using above `L`. |
| E11 | **`tables/accounts.json` `reserve: true`** on A as a belt-and-braces override (scope doc E7). | Do not set it: it is the opposite of equal pace (A would take no routed Claude work until B is spent). |

## Risks across stages

- **Two cadences in one process** (scheduler + lazy trigger) sample twice: handled by skipping the lazy trigger while
  the scheduler runs and by the flock; tested.
- **Shadow record growth**: `age_s`/`held` per pool add ~30 bytes per pool; `V2_SHADOW_MAX` (4000) must still hold
  with nine pools: a NEW test builds a nine-pool record with `excluded`, `why`, `age_s` and `held` and asserts it is
  under 4000 and not cut (`test_long_record_is_cut` cuts a synthetic 5000-char blob and proves nothing about this).
- **Several providers**: `start_default()` runs in every provider process; today only the Air runs one (the Studio's
  and the Pro's `provider_url` point at the Air), so "one vendor CLI at a time" holds. The scheduler's log line names
  its host; a second provider host would need its own accounts and is out of scope.
- **Long locks**: the serial run must release `scarcity.lock` / `_lock` between lanes, or a synchronous `sample()`
  caller in another process blocks for the whole backlog (≤ 5 × 100 s).
- **History lines per lane**: each scheduled lane now writes its own history line; `unitcost.learn`, the 24-hour
  change readout and `scripts/scarcity_v2_replay.py` must not assume one line holds every lane (stage 2 checks and
  reports).
- **Cursor's `info` promotion** is confined to `standard_usage`; `scarcity.pool_for`, `_roll` and `provider/usage.py`
  keep excluding `info`.
- **The floor's 95 % stop and the last-hour rule** (`provider/floor.py`) still refuse header clients as today; "never
  refuses for overflow" is about the controller only.
- **Flag on by accident**: every stage's `test_checked_in_table_has_the_flag_off` stays; the table check prints the
  version.
- **The 5-hour gate**: no Claude input today; Antigravity's groups bring the first live five-hour gates. The
  `gate_blocked` refusal is unchanged and remains the only refusal the controller can cause.
- **Review independence**: each stage is reviewed by a task other than its builder (any model; LIFECYCLE.md REVIEW,
  D-14); the builder never approves its own work; the top-level orchestrator merges.
