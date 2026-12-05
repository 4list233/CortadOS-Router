# Scarcity v2: one standardized usage, equal end-of-window use, expiry pressure, burn-up and drain work

## API pacing target override (step 4, 2026-12-02)

`api-credit.json` accepts optional per-grant `spend_by` (ISO 8601 with offset,
after granted and no later than expires minus one hour). `api_credits.window_numbers`
owns the pacing window used by `core.api_pace`, scarcity and the v2 controller's
expiry-pressure terms: the earliest counting grant's spend-by replaces the real
last counting hour. Omitted means the old last-counting-hour target. The binding
percentage remains max(grant usage/grant limit, monthly usage/monthly limit),
normalized to the configured stop fraction, so monthly headroom still binds.

A passed spend-by is not an expiry: keep a rolling one-hour urgent pacing horizon,
never beyond the real counting cutoff. This avoids zero share from a past reset
while still refusing work at the actual expiry boundary. Legacy expiry preference
also uses spend-by. Real expiry metadata and reservation admission remain unchanged;
changing a pacing target does not invalidate a Console accounting baseline.
The rolling hour limits numerical urgency without adding an admission exception.

December recommendation: `2026-12-16T20:16:00-05:00`, org limit unchanged at $200,
monthly stop line $190. See README “API credit lane” for the $143-headroom calculation,
turn-cost sensitivity and the distinction between budget share and routing share.

Design 2026-11-24 (branch `scarcity-v2-design`, on top of #143). The replay script is `scripts/scarcity_v2_replay.py`;
it runs offline on a read-only copy of the router's state.

Manual-reset credits (2026-12-02): [MANUAL-RESETS.md](MANUAL-RESETS.md) documents the live per-pool config, remaining enlarged capacity, observed consumption, raw vendor stop line and unapplied Air config draft. Both static pacing and this controller use the same projection; the controller flag remains off.

**Build status (2026-11-29, branch `scarcity-v2-controller`, routing table v24; equal-pace stage 3 built 2026-12-01,
branch `sv2-equal-pace-controller`, routing table v25, flag still off: see "Equal pace" → "What changes in the
controller").** Step 4 shipped earlier. Steps 1–3:
- **1, the metric** (`cortados_router/standard_usage.py`; `python3 -B cortados_router/core.py standard` on a copied
  home). `unitcost.learn` also learns `eq_per_pct`; `tokens_per_pct` is unchanged. Not yet in the live view or the
  dashboard (step 8).
- **2, the controller in shadow** (`cortados_router/scarcity_v2.py`, `selection.scarcity_v2.shadow: true`). On every
  scored decision, `core.resolve` returns the controller's pick as `scarcity_v2`. router.db keeps it in `v2_pick` and
  `v2_shadow`, and `scripts/scarcity_v2_shadow_report.py` compares it with today's pick on a copy of router.db. The
  replay calls `scarcity_v2.allocate`.
- **3, routing by the controller**, behind **`selection.scarcity_v2.enabled`** (default **false**). With the flag on,
  its pick goes first among the routes that cleared every rule, and the underuse split, the switching margin and
  `ceiling_underuse` are skipped for that decision. The hard rules are unchanged. With the flag off, routing is
  exactly as without the block.

Where the build differs from the text below, and why:
- **The shadow never calls the host's admission check (`hold_ok`).** A shadow must not touch the host, so its pick may
  name a route the client's quota floor would refuse (its record says `admission: not checked`). With the flag on,
  the check applies.
- **A degraded decision is never routed by the controller**, even with the flag on. v21's ranking and the no-Claude
  rule stay as they are.
- **The owner's forecast `o_p` has two parts** (item 9):
  - his direct use of the login, measured as Δused minus the ledger's $-eq / K over the window so far;
  - his routed orchestrator main loop: rows with a band window and no child-task run. Its $-eq/h is spread over the
    subscription pools in proportion to K and left out of the flexible demand R.
- **The "10 points lower" cap** (§2.4) applies only to a pool sized by neither an owner prior nor a confident learned
  K. The owner's priors (12.5 / 11) count as confident.
- **Demand is priced at the chosen model, not the base model** (the log does not keep the base model yet), and comes
  from the trailing 24 h only, with no same-hours-last-week blend yet.
- **Every qualifying pool behind its 5-hour gate: no controller pick, and the gate still holds** (review rounds 1
  and 2). The gate holds in the all-weights-0 fallback too: that fallback takes the open pool with the most room,
  never a gated one. When none is open (flag on only):
  - every route on a gated lane is taken out of today's ranking (`skipped`: `5-hour window at its limit (scarcity v2
    gate) until …`), and today's ranking stands among the rest, lanes the controller does not plan (local, Cursor, a
    lane without a reading) included. Rule: `scarcity v2: every qualifying pool is behind its 5-hour gate (…); today's
    ranking stands among the routes not behind a 5-hour gate`.
  - with no qualifying route left, the turn is **refused, retryably**. §2.3 says a gated pool "takes no new
    conversation until it rolls" and nothing more about the case where every pool is gated, so the rule chosen in
    review round 2 is to wait for the earliest roll: resolve returns no route and `gate_blocked` (`reset_epoch`: the
    earliest gate reset, `lanes`), and the provider answers **HTTP 429** `rate_limit_error` with `Retry-After` set to
    the seconds until that reset (left out when no reading carried it). Rule: `scarcity v2: every qualifying pool is
    at its 5-hour limit; refused, retry after <UTC time>`. A route onto a gated pool is never taken silently.
  - a gate whose own reset has passed gates nothing, and a lane whose reading is stale, failed, from another login or
    carries an error has no known gate (standard_usage.gated_lanes): today's rules judge it.
- **Routes are keyed by pool id** (review round 2): a qualifying route counts against the allocation's pool it draws
  on (standard_usage.route_pool). The controller plans main pools only, so a sub-pool route (Fable on an account, its
  Fable week a sub-pool, §2.3) counts against its account's main pool (`claude#b`), and routes on two unplanned pools
  of one lane (Cursor's `cursor-models` and `other-models`) stay apart instead of being merged under the lane.
- **`projected_pct` adds only flexible routed work** (review round 1): `f` already holds the owner's routed sessions
  (in `o`) and the forced work (`g`), so the projection is `f + flexible absorption × H / K`
  (`demand_from_routes` returns `flex_absorbing_eq_h` per pool next to the total `absorbing_eq_h`).
- **Stickiness with the flag on** (review round 1): when the controller routed the decision, a session stays on its
  route only inside the pool the controller picked (the per-conversation hash already keeps one conversation on one
  pool while the weights hold). A near-tie sticky route on another pool gives way (`session moves off …: scarcity v2
  picked …`). A browser/desktop pin stays the one exception, as today.
- **Not built in steps 1–3:**
  - K is not learned with the owner's heartbeat tokens;
  - pins are not routed by the controller (step 5);
  - no burn-up (6), no drain (7), no dashboard or live view (8).

## Turn-on blockers (2026-12-03 evaluation, #147 #170)

Built on 2026-12-03; the flag stays off. Tests: `tests/test_scarcity_v2_blockers.py`.

| # | Was | Now |
|---|---|---|
| B1 | A grant near its date paced above all demand, so every other rate was 0. | Its pace is limited to the demand the API lane may serve (`api_eq_h`: logged S1 answers judged by `core.api_lane_refusal`, never a pin) and to half of all flexible demand. `pick` gives it that fraction of the conversations it may serve. The stop line still ends it. |
| B2 | Demand was priced at the model that served it. | The cheaper of that model and the controller's logged pick (`v2_pick`). **Gap:** the log keeps the picked pool's base model, not the cheapest base model over all pools. |
| B3 | Weights assumed cost follows list price. | Price × `cost_factor`: weighted tokens per conversation by vendor, within the same band and shape, over the last 24 h. **Gap:** no controlled comparison exists (the same task on two pools), so harder work inside one band still biases it. |
| B4 | The owner's rate was lost at a reset. | The last window's rate fills what the new window lacks of 24 h; a full day of new readings replaces it. |
| B5 | The last 24 h of forced demand was projected to the reset. | 72 h in 4-hour blocks, capped at their 75th percentile. |
| B6 | Draft credits for used resets; a bad entry was silent. | Configure only owner-confirmed unused credits; a bad entry gives nothing and says why (MANUAL-RESETS.md). |

## Equal pace (owner decision 2026-12-01, #170)

**Status: design delta, not built.** The build plan is `docs/SCARCITY-V2-EQUAL-PACE-PLAN.md` (stages 2–4; this
section is stage 1). It supersedes, in this document: §3.1 step 3 (the owner-reserve cap), §5's "A is protected by the
owner reserve", §7 "The owner's reserve", §10 items 2 and 9, and the overflow fallback as discussed on #170. Each
superseded passage carries a one-line note pointing here; the text stays as history. Everything else in §0–§11 stands.

### The owner's rule (#170, 2026-12-01, condensed)

There is never overflow and never an unused pool. Every subscription's used % rises at a similar, steady rate until its
reset, counting BOTH the owner's own human use and CortadOS routing, from live readings. Routing chooses the band (S1 +
tables); within a band the pool whose used % is lowest relative to its pace wins: Claude A, Claude B, Codex, Cursor,
Antigravity and local models all compete. Example: the owner's own use puts A and B at 80 %; R3 work then goes to
Codex / Cursor / Antigravity (whatever clears R3) until they too reach ~80 %, then Claude again. No fixed reserve on A:
equal pace leaves the owner his share. Cross-family only when a task asks for it (`review_of` / `exclude_models`, the
existing `x-cortados-avoid-model` mechanism). The hard rules of `core.resolve` (outward floor → R3; a degraded scorer
never defaults to Claude) stay invariant; any change there is an [ESCALATE], not part of this delta.

### What changes in the controller

1. **One uniform cap.** `cap_p` is the same for every subscription pool: **95 %** (the provider floor's stop line,
   `reserve_base_pct`; the value is [ESCALATE E1], built as recommended), **100 %** for a spend-down pool (its 100 %
   already is the stop line). The owner-reserve term
   `− 0.5 × o_p` is gone (`reserve_owner_factor` retired; `cap_of` no longer reads `owner_pct`). The §2.4 "unsized K"
   10-point penalty stays. Every pool that receives work is therefore forecast to end its window at the same level
   `L`, and `L` can reach 95 for all of them at once: that is "similar, steady rate until its reset".
2. **Human use stays in the baseline.** `f_p = u_p + o_p + g_p` is unchanged: `u_p` is the vendor's live reading
   (which already includes the owner's own sessions on that login), `o_p` the owner's forecast until the reset
   (`standard_usage.owner_direct_rates` + his routed orchestrator sessions), `g_p` the forced demand. That is
   "counting both": the owner's use raises `f_p`, so a pool he is spending on needs less routed work to reach `L`, and
   none once `f_p ≥ L`. No reserve is needed for his share: his forecast is already in the water level.
3. **The fallback is "lowest forecast end relative to its cap".** Every rate is 0 in two cases (review round 1,
   2026-12-01): when the forecast flexible demand is 0 (`allocate` then solves `L = 0` while the pools still have
   room: a fresh history, a quiet night), and when every eligible pool's baseline is at or above its cap. In both,
   and whenever a pool is over its cap, the pick among the pools with a qualifying route is the one with the **most
   room, or the least over**, its cap: `max(cap_p − F_p)`, negatives included; a tie by the conversation hash, never
   by configured order. The local capacity pool (item 4) goes first **only** when `overflow_eq_h > 0` or every open
   subscription pool is over its cap — never because demand is merely absent. This reads the owner's "lowest used %
   relative to its pace" as "the same forecast end level `L` at each pool's own reset" (water-fill with expiry
   pressure `1 / H_p`): pools in different phases of their windows are compared by the rate each needs, not by raw
   used % ([ESCALATE E13], with a worked example in the plan). It means the controller **never refuses a turn for
   overflow** while any planned pool has a qualifying route (the 5-hour gate of §2.3 is the one remaining
   controller refusal, retryable; the provider floor's 95 % stop and the last-hour rule still refuse as today). A
   route onto a pool over its cap is recorded as such in the rule text (`over its cap by N points`).
4. **Pools.** Everything the router can send work to is a pool, including lanes with no provider backend today (a pool
   with no qualifying route simply has no weight in `pick`; its rate still shapes `L`):
   - **Cursor** as one pool, `cursor`: its main window is the reading's `month (included, both pools)` (pool key
     `info` today, promoted to the lane's main pool for the controller); `cursor-models` and `other-models` stay
     sub-pools that draw on it (as the Fable week draws on its account), so `route_pool` counts a Cursor route against
     `cursor`. `K_cursor` = the plan's included dollars ÷ 100: Cursor Pro includes $20 of API-priced usage a month →
     **0.20 $-eq per %** (source `plan`, added to `scarcity_v2.CONFIDENT_K_SOURCES` so the −10 unsized penalty
     does not apply to it; [ESCALATE E2] confirms the amount). The reading's value has not
     moved in 140 samples (1 % used): under equal pace Cursor will take work as soon as a route qualifies there (the
     stateless Cursor lane's switches, #175), which is the rule's intent.
   - **Antigravity** as TWO pools, `antigravity:gemini` and `antigravity:claude-gpt`: each group has its own week and
     five-hour window; the five-hour gate applies per pool. `eligible` no longer requires `sub == "all"`: a lane whose
     reading has no `all` window plans each sub-pool that has a long window and a K. K priors are the owner's
     ([ESCALATE E3]); until set, the pools are `unsized` and not planned. `ceiling_tokens.antigravity = 0` still holds
     the auto lane off ([ESCALATE E4]); the pools are planned regardless, so the day the lane is lifted nothing else
     changes.
   - **Local** as a **capacity pool**: no window, no used %, no reset. Its rate is what the node can absorb:
     `r_local = spare admissions × tokens/s × 3600 × blended $/1M ÷ 1e6 ÷ 2` in $-eq/h (spare admissions = the gate's
     `limit − inflight`; tokens/s from the deployment's `measured_tokens_per_second` first,
     then the model's catalogue figure; no figure → unsized, not planned). It competes only for the bands its
     models clear, and only as the **overflow sink** (recommended, [ESCALATE E5]; this departs from the literal
     "local models all compete" and is built as recommended, reverted if the owner decides otherwise): demand the
     subscription pools cannot
     absorb at `L = cap` (R exceeds Σ_p K_p (cap_p − f_p)/H_p plus the spend-down paces) is offered to local, and in
     the all-zero fallback an open local pool with spare capacity is taken before a subscription pool over its cap.
     In $-eq a local hour is worth cents, so letting it compete at every level would make it negligible anyway (its
     weight `r / price` with the $0.10 price floor); as the sink it serves "never overflow". The existing local
     bindings (sensitive, `prefer`, R0 `auto_route`, the refusal fallback, the index route) run before the controller
     and are untouched, and `provider/effect_boundary.py` is untouched.
5. **Pins** (step 5, stage 3b): a Claude pin's account is chosen by the controller's rates under the same flag
   (`w_a = r_a / price(model)`, `split_pick` on the conversation id); all weights 0 → most room under its cap (least
   over), tie by hash. `static_scarcity_rank` + configured order stay only for the unscored fallback path and for the
   flag off. A Fable pin needs the account's Fable sub-pool unexcluded. `accounts.json "reserve": true` keeps its
   meaning as an explicit override. Why this matters: on 11-27→11-30, 3,336 pins went to account A by configured
   order while B had room (`docs/REACTIVE-SCARCITY-SCOPE.md` §3 on branch `scope-t20261201124838-ba3e9bfe`).
6. **Cross-family only on request.** No new mechanism: `x-cortados-avoid-model` / `exclude_models` remove routes before
   `core.resolve` sees them, so the controller never picks one. An acceptance test pins that.
7. **The flag stays OFF** (`selection.scarcity_v2.enabled: false`) through every stage; the shadow record and
   `scripts/scarcity_v2_shadow_report.py` compare.

**Built (stage 3, 2026-12-01, routing table v25; tests `tests/test_scarcity_v2_equal_pace.py`).** Items 1–4 and 6 as
written above, with these build facts:
- `scarcity_v2.cap_of` reads `cap_pct` (95); `reserve_base_pct` is read only when `cap_pct` is absent (one version);
  `plan` is a confident K source. `eligible` follows standard_usage's `plannable` flag (a record without it is
  plannable when it is a main pool, as the replay builds them).
- `allocate` returns `overflow_eq_h` and, per capacity pool, `rate_eq_h` (its share of the overflow, at most its
  capacity), `capacity_eq_h` and `kind: "capacity"`; every planned pool carries `age_s` and `held`. `pick` adds
  `over_by` when it takes the least-over pool, and the flag-on rule then reads `scarcity v2: <lane>/<model> for this
  conversation (over its cap by N points; least over)`. Only capacity pools qualifying and all full: no pick, today's
  ranking stands.
- The shadow record's pools are `[rate, cap, F, reading fetched_at (epoch s)]` (a capacity pool `[rate, "capacity",
  capacity $-eq/h, gate report age s]`) followed by `gated` / `held`, plus `overflow_eq_h`; a nine-pool record stays
  under `V2_SHADOW_MAX`. The reading's time rather than its age, so two decisions on one reading log the same record
  (the flag-off byte-identity check); the age is `routes.ts − fetched_at`.
- Cursor's `info` month is promoted to the main pool `cursor` in `standard_usage` only (`scarcity.pool_for`, `_roll`
  and `provider/usage.py` keep excluding it). Antigravity's groups are plannable when the lane has no `all` window and
  have no K until the owner sets `k_prior_eq_per_pct["antigravity:gemini" / "antigravity:claude-gpt"]`, so today they
  are listed as `unsized` in `excluded`.
- The 5-hour gate is keyed by **pool id** (review round 1, E-H): a pool's gate is the higher of its lane's general
  5-hour window and its own group's; `standard_usage.gated_lanes` returns pool ids and `core.resolve` takes a route out
  when the pool it counts against (`route_pool`) is gated, so a gemini gate never blocks claude-gpt routes.
- Local: `core.local_gate_reports` reads each node's in-process gate report (`provider/local_lane.gate_report`, no
  network) and injects it into `pools_from_reading(local=...)`; tokens/s comes from the deployment's measured
  figure first, then the catalogue's `local_models` entry; price comes from the catalogue. Missing throughput or
  price leaves the local pool `unsized`, never guessed. A local route counts against `local:<node>`; local rows in the routes log count as
  absorbing only, never flexible (E-G: no routes row carries a bind reason yet).
- Held readings: `pools_from_reading(state=...)` takes the `reading_state` contract; `core.standard_usage_pools` passes
  stage 2's canonical `reading_state` (stage 3c). Each pool is evaluated against its own binding reset; expired
  holds are excluded, while usable held figures are planned and marked.
- `routes.reading_age_s` (REAL, added through `core.EXTRA_COLUMNS`) is written by `log_route` from the chosen lane's
  cached `fetched_at`; NULL for a lane without a reading.

### What changes in the readings (polling)

The provider now owns a 60-second timer (`scarcity_poll.Scheduler`) independent of routing decisions. Cadences:
Claude A/B and Codex 16 min (20 until 2026-12-02; start offsets A +0, B +10, Codex +5 min), Cursor 35 min (+15), Antigravity 35 min
(+25), API 5 min, local telemetry 60 s unchanged. `tables/budgets.json` `lanes.<lane>.poll_interval_s` tunes
these values; loading a value below `MIN_INTERVAL` raises. The provider needs **one owner-run restart** to start
the scheduler; until then the lazy path continues. Fixed-model providers start no scheduler.

1. **A per-lane `POLL_INTERVAL` is the cadence; `MIN_INTERVAL` stays as the never-faster floor.** Values and sources
   in the plan's "Polling" table. Owner formula: just behind the vendor's own limit (30 min → 31–35; 1 h → 1 h 05);
   never faster than the vendor allows, never hours old. Where the binding limit is the probe's cost rather than the
   vendor (Claude: the CLI re-fetches at ≥ 60 s but each probe is two `claude` TUI processes for 15–100 s on the 16 GB
   Air) the value is cost-bound and labelled so.
2. **A scheduler independent of decisions**: a timer thread in the provider process (`provider/server.py` startup)
   ticks every 60 s and runs `sample()` for the lanes past their `POLL_INTERVAL`, **one probe at a time**, lanes
   staggered by a start offset so at most one vendor CLI is open. One tick still clears a whole multi-lane backlog
   (after a sleep) serially, but as **one `sample()` call per lane**, not one call naming the whole backlog
   (review round 1, risk "long locks"): each call fully acquires and releases both the cross-process `scarcity.lock`
   and the in-process scheduling lock on its own, so neither is ever held across the whole backlog — only while
   deciding what is due, and per lane while that lane's probe is in flight. `CORTADOS_SCARCITY_REFRESH=off` disables
   the scheduler's own calls (`Scheduler.tick()` checks the switch itself: `sample()` does not). The lazy trigger in
   `current()` stays for processes without a scheduler and is skipped where one runs. Needs one provider restart
   (owner-run).
3. **A failed probe never makes an account look better.** Today `reading_freshness` → `lane_scarcity` publishes
   `scarcity None` for a lane whose last try failed, `core._health_row` reads None as "unknown: routed on price only"
   (ok True), and `standard_usage` excludes the pool: both improve the account's standing. New (review round 1
   correction, E-B/E7 amended, 2026-12-01): the lane **holds its last good reading** (`held: true`) **until that
   reading's own BINDING window `reset_epoch` passes** — used % cannot fall before a reset, so the figure stays a
   safe lower bound for however long that takes, not for a fixed age. While held, the gates and the ranking
   (`scarcity`, `tightest`, `refusing`, `pools`) use the held figures, the expiring credit is 0 (a credit would
   improve it), and `standard_usage` plans the pool on them (`held: true`, `age_s` in its record) instead of
   excluding it. A separate, purely cosmetic `stale` flag (age ≥ 3 × `POLL_INTERVAL`: Claude/Codex 48 min, Cursor/agy
   105 min, API 15 min) marks the display state only — a reading can be both `held: true` and `stale: true` at once
   (old, but its window has not reset yet); `stale` never clears a hold on its own. Only the reset passing does: past
   it, `scarcity` goes `None`, the pool is excluded as `stale reading`, exactly as before this change. Managed local
   keeps its separate 120-second telemetry expiry (never held).

   **Which window binds, and per pool (round 3, review t20261202103830-7e298131).** The binding window is chosen by
   the ONE rule the roll itself uses (`reading_state.select_binding`, shared with `scarcity._roll`): the tightest
   window, unless it is ≤ 0.3 and some window is negative — then the lowest (the expiring credit) binds. It is chosen
   first and its `reset_epoch` read second: a week at −0.9 binds over a five-hour window at 0, so the hold ends with the
   week's reset; a binding window with no `reset_epoch` gives no hold. Under hold the figures are re-rolled from the
   windows that have **not** reset: the lane's `scarcity`/`tightest` from its general windows, else its default routing
   pool (Cursor's cursor-models, Antigravity's gemini), exactly as `finish` rolls the fresh figure. This window set is
   shared through `reading_state.binding_windows`; display-only `info` never contributes, even when it is the only
   window (round 4, review t20261202125546-2a6411c1). `refusing` comes from its own unreset spent windows only. Each pool is evaluated on
   its own windows (the general ones plus its own), against its own binding window's reset and its own spent windows'
   resets, independently of the lane's hold: a Fable week that reset is never still published spent on the cached
   figure while the all-models week is held (it re-rolls to the general figure it still draws on), and an unreset spent
   Fable week is never dropped — or published fresh — because the all-models week reset (it stays `spent: true`,
   `scarcity: None`, until its own reset). A hold never outlives a reset and never improves a standing (`expiring_pct`
   is 0 while held). A pool with no unreset windows remains published as independent unknown health
   (`scarcity: None`, `spent: false`, `expiring_pct: 0`, `tightest: {}`, `held: false`), so a reset group never
   inherits a sibling group's lane refusal. An unreset general window still contributes to every pool drawing on it.

   **Holding is opt-in** (`scarcity.lane_scarcity(..., hold: bool = False)`): the default stays today's behaviour
   byte for byte, because `s1/outcome/quota.py`'s quota door (`lane_scarcity(max_reading_age_s=3600)`, refuses on
   `scarcity None`) must stay strict — a held figure there would make the quota gate *more* permissive than today,
   which is not this change's intent. Only the routing view (`core.lane_health`, one line: `sc.lane_scarcity(refresh=
   refresh, hold=True)`) opts in. This means **stage 2 does change routing with the `scarcity_v2` flag off**: held
   `scarcity`/`refusing` feed the existing v21 ranking and availability through `core.lane_health` →
   `candidate_health`, same as any other reading would. This is intended (the owner's polling rule), and touches no
   `core.resolve` hard rule.
4. **The reading's age is recorded per decision**: `routes.reading_age_s` (seconds since the chosen lane's last good
   reading at decision time; NULL for a lane without one), added through `core.EXTRA_COLUMNS`, and per pool `age_s`
   and `held` in the v2 record (`v2_shadow`).
5. **The 5-hour gate has no Claude input today.** The vendor dropped the 5-hour panel for these accounts on
   2026-10-30 (last history line with `5-hour session`; `cachedUsageUtilization.utilization.five_hour` is null). §2.3's
   gate stays for the day it returns; the Codex reading today also carries only `week`. Antigravity's groups do
   carry a five-hour window, so the gate is live there once the lane is planned.

#### Vendor limits and the chosen intervals (2026-12-02)

| Lane | Vendor limit (source) | Interval | Reason |
|---|---|---|---|
| claude, claude#b | **No documented interval.** The [docs](https://code.claude.com/docs/en/costs) say the usage endpoint can be rate limited; `/usage` then shows bars up to 60 min old. Community reports, not vendor statements: about 5 requests per access token before 429 and lasting 429s at 10-min polling; one tool implemented a jittered 15 min interval (not evidence of successful polling); that same issue also reports regular 429s at 30-min intervals ([#31637](https://github.com/anthropics/claude-code/issues/31637)); 30/60/120 s always 429 ([#30930](https://github.com/anthropics/claude-code/issues/30930)). The CLI's own cache is 60 s (plan, binary scan) | **16 min** per account (was 20) | **EXPERIMENTAL**, not a demonstrated safe interval. The owner's own sessions share the token. Backoff (to 2×) and per-probe result logging will measure it; widen the interval if 429 or "last-known" readings appear |
| codex | `/status` reads live. The CLI itself re-reads every **60 s** (30/15/5 s at 75/90/99 % used): [`rate_limits.rs`](https://raw.githubusercontent.com/openai/codex/main/codex-rs/tui/src/chatwidget/rate_limits.rs). No server-side limit found | **16 min** (was 20) | **floor-bound, not vendor-bound**: `MIN_INTERVAL` 900 s plus a margin. About 65 s would be just behind the CLI's cadence; lowering the floor is an owner decision (one CLI at a time on the 16 GB Air) |
| cursor | **Unknown** for `cursor-agent /usage`. The team Admin API reportedly asks for at most one poll per hour; that is a different endpoint, seen only in a search summary ([page](https://cursor.com/docs/account/teams/admin-api) redirects off-site, not followed) | 35 min (unchanged) | assumed 30-min refresh (E9). No rate-limit text in the log |
| antigravity | **Unknown.** Opening `/usage` triggers a fresh backend check ([docs](https://www.antigravity.google/docs/cli/commands/usage)); no limit stated | 35 min (unchanged) | assumed (E9); no successful reading to measure from in the log |
| anthropic-api | None: a local ledger, no endpoint is called. (The [Usage and Cost API](https://platform.claude.com/docs/en/manage-claude/usage-cost-api), not used here: one poll a minute, data about 30 min behind) | 5 min (unchanged) | own ledger |
| local | None (node telemetry) | 60 s (unchanged) | |

**Why probes failed** (`provider.out`, 2026-11-08 22:27 to 2026-12-02 15:16). 147 failure lines: local 88 (all "Too many
open files", 11-24, #146), cursor 28, antigravity 18, codex 8, claude 3, claude#b 2. A line is written only when a lane's
failure *kind changes*, and successes are not written at all, so these are lower bounds and no success rate can be
computed from this log. (Two lines of one kind in a row for a lane do imply a success between them.)
None of the 147 lines carries 429, "rate limit" or "try again" text, so the log shows no vendor rate limit; it cannot
exclude one (a screen tail is cut to 200 characters, and last-known bars used to count as a good reading). What the
Cursor tails show: empty 11; `/usage` left or doubled in the composer 7 (including `/usage ^[/usage`, a terminal still
echoing); a selector, key prompt or command approval 6; a model answering the text 3; a menu still loading 1. Claude:
"pasted twice" and "type /usage by itself". Codex: half-painted `Weekly limit:` 3, empty boot 2, reset text 2, no version
line 1. The doubled and answered cases are explained by the code: the probe typed before the CLI read input, then typed
the command again on top, which becomes a prompt and spends quota. The empty and half-painted ones fit an early read but
the log cannot prove it.

**Design.** (1) claude, codex and cursor type nothing until the CLI's terminal is in raw mode, no key dialog is the
latest thing on screen and painting has paused; the read ends on its end marker plus a stable screen (at most 6 s more).
The command is never typed twice. (2) An incomplete screen gets one retry per poll with a fresh CLI, 5 s later, inside
one deadline (watchdog 150 s less 15 s to close). Rate limits, unsupported versions and auth/config/exec exits are not
retried. The Claude `r` press is one, none on the retry. agy keeps its own in-session repeat and deny-all rules, and gets
no second start. (3) Failures back off per lane: interval, then 2 x interval (the cap), reset by a success
(`failures` in the record, `scarcity.next_poll_s`, used by the scheduler and by `sample`). The hold is unchanged. Claude's
last-known bars count as `rate-limited`, not as a fresh reading. (4) Each vendor probe logs one
`usage probe lane=… result=…` line, so success rates can be counted from now on.

### Superseded passages (kept as history, each marked below)

| Passage | Was | Now |
|---|---|---|
| §3.1 step 3 | `cap_p = 95 − 0.5 × o_p` | uniform 95 (spend-down 100), §Equal pace item 1 |
| §5 last paragraph | A gets pins only under its owner reserve | A gets pins by the same rates as any pool; its own use is in `f_A` |
| §7 "The owner's reserve" | half the owner's forecast kept as slack; `reserve_for_forest_interactive_pct` a hard limit | no reserve term; `reserve_for_forest_interactive_pct` is read by no code and is retired ([ESCALATE E6]) |
| §10 item 2 | decide the 0.5 factor, the 2-hour owner-active window, `reserve: true` on A | the factor is gone; owner-active (2 h) stays for drain and burn-up only (§6, §7); `reserve: true` stays an explicit override |
| §10 item 9 | apply the reserve formula to B? | moot: no pool has a reserve; every pool ends at the same `L` |
| #170 overflow discussion | all-zero → most room; no pick when nothing planned qualifies | least over its cap, local sink first, never a refusal for overflow (item 3) |

## 0. Summary

**The owner's goal (2026-11-24, condensed):**
- use every expiring credit;
- no fixed account order;
- one standardized usage figure across all subscriptions, so every pool ends each window at about the same level;
- burn expiring pools on bigger models, never weaker than the task needs;
- a pipeline of backlog "drain" work for quota that would otherwise lapse;
- the $200 API grant spent (to the $190 stop line) before it expires on 12-02 at 19:00.

**The design in one paragraph.** Every pool gets one number: its **standardized usage**, the % of its binding window
it is forecast to have used at its reset, including the owner's own use and work that can only run there. A
**controller** runs after every usage sample (20 min). It finds the single **water level L** that the forecast routable
demand can lift every pool to, and gives each pool a **rate**: the API-price dollars per hour it must absorb to end its
window at L. It does this with every pool's size in one currency, **$-eq**: API list-price dollars, the vendor-neutral
unit the meters roughly track. A pool resetting soon has fewer hours, so its rate rises as the reset nears; that is
the expiry pressure. The API grant never refills, so it is paced to its stop line first.

S1, the band, the required index, the outward floor and every gate stay exactly as they are and decide which routes
qualify. Among them, conversations are split across pools in proportion to their rates.

Inside the chosen pool:
- **burn-up** puts real work on the strongest model of the band window while the pool is forecast to end below 85 %;
- a **drain queue** takes backlog work in the last 48 hours of a window forecast to end below 90 %.

Pins choose their account by the same rates, so account A is no longer first by configured order. A carries the
owner's own sessions, and its owner reserve keeps routed work off it.
*(Superseded 2026-12-01: no owner reserve; A's own use is in its baseline `f_A`. See "Equal pace (owner decision
2026-12-01, #170)" above.)*

**Headline replay numbers.** Same S1 answers and token counts, 2026-11-23 23:40 → 12-02 18:00, 16,925 conversations;
details in §8.

| | #143 (v21, today) | v2 | v2 without drain |
|---|---|---|---|
| **API grant spent by 12-02 18:00** | **$41** (≈ $30 without the log-gap fill) | **$188** of $190 | $185 |
| Claude B, full week ending 12-02 07:00 | 57 % | **89 %** | 78 % |
| Codex, full week ending 12-02 11:41 | 61 % | **89 %** | 76 % |
| Claude B, week ending 11-25 07:00 (36 % used at start) | 50 % | 84 % | 47 % |
| Codex, week ending 11-25 11:41 (18 % used at start) | 32 % | 85 % | 44 % |
| Claude A, week ending 11-30 14:00 | 97 % | 88 % (≈ 87 % is the owner's own use) | 88 % |
| Claude B Fable week ending 12-02 | 0.5 % | 41 % | 52 % |
| Pins and routed work on A ($-eq) | 274 | 29 | 29 |
| Drain work run ($-eq; hours) | 0 | B 633 (69 h), Codex 659 (77 h), API 47 (70 h) | 0 |
| Frontier models at R3 | 95 % | 84 % | 89 % |

**Without the drain queue**, v2 alone spreads real work so that B and Codex end the week within 2 points of each
other (78 % / 76 %), against 57 % / 61 % today. It also spends the grant ($185). **The drain queue** lifts both to
89 %. For scale, the drain is three to four weeks of this week's pinned child-task volume on Claude.

Every [ESCALATE] decision is collected in §10.

---

## 1. Why #143 is not enough

#143 made the API lane a scored candidate, split work among underused pools in proportion to their expected loss, and
made the frontier reachable. The replay below runs its code (`core.resolve` of `83d2197`) through the next nine days,
with usage evolving as the work lands. It shows the structure is still a sum of credits, not a target:

1. **The API grant gets a weight, not a deadline.** Its cost term is `weight × (1 − expected loss)`, which is near 0
   while the grant is forecast to lapse. A near-zero cost wins only the calls where it beats every other near-zero
   credit, so the grant takes about 5 % of S1-routed conversations (438 of 8,878) and ends at **$41** (§8). It needs a pace to the stop line
   by the expiry, not a discount.
2. **The underuse credit is per call, not per window.** `−80 × expected loss` says how much a pool would lose. It does
   not say how much work the pool must take, per hour, to stop losing it. The split shares calls by expected lost
   tokens, but those tokens are measured in each pool's own learned `tokens_per_pct`, a lower bound off by about 2.7×
   for Claude (#143 audit §4). Pools still end far apart (B 57 %, Codex 61 %, A 97 %).
3. **Pins are outside the ranking.** `choose_pinned` uses `static_scarcity_rank` and then configured order. A is
   first until its capped scarcity reaches 0.5, and `window_view` holds a fresh week at ≤ 0.3 until 25 % is used. Pins
   took 229 $-eq of A's quota in the replay. A is the account the owner works in.
4. **Expiry is two unrelated switches.** `expiring_soon_points` (only past 85 % of a window) and the API's
   `prefer_within_days: 3` (local-bound work only). Neither grows smoothly as the reset nears.

---

## 2. A standardized usage metric per pool

### 2.1 Pools and the one currency

A **pool** is one quota that resets as a unit:
- `claude` (account A) and `claude#b` (account B), each a "week (all models)";
- each account's **Fable week**, a sub-pool;
- `codex` (the week);
- `anthropic-api` (the grant, up to its stop line).

Cursor and Antigravity have no provider backend (#143 audit §5) and stay out until they do.
*(Superseded 2026-12-01: Cursor (one pool), Antigravity (two pools) and local (a capacity pool) are planned; see
"Equal pace" item 4 above.)*

Vendors meter in their own units: Claude's % counts Opus heavier than Sonnet, and Codex's % has its own weights. v2
keeps each vendor's % as the measurement. To compare and move work between pools, it expresses each pool's size in
one currency:

> **$-eq** of a call = weighted tokens × the model's blended $/1M ÷ 2, with weighted tokens = input + 5 × output +
> 0.1 × cache read + 1.25 × cache write. For Claude models that is exactly Anthropic's API list price. For Codex
> models it is the same blended-price convention the router already uses for burn.
>
> **K_p** = the pool's size in $-eq per 1 % of its window.

It is the same idea as today's burn weight (`price ÷ pool size`), made into a unit: 1 % of a pool is K_p dollars of
API-priced work, whichever vendor it is. The API grant needs no estimate: K_api = stop line / 100 = **$1.90 per %**.

**Calibration from the #143 audit's copy** (clean intervals with no reset, no route-log gap and readings at both ends):

| Pool | Interval | Δ used | $-eq in the ledger | K (per 1 %) | Week in $-eq |
|---|---|---|---|---|---|
| Claude B | 11-22 15:10 → 11-23 23:35 | 14 → 36 % | 260 | 11.8 | ≈ 1,180 |
| Claude A | 11-23 14:00 → 23:35 (incl. owner sessions, from the orchestrator scan) | 0 → 25 % | ≈ 330 | ≈ 13 | ≈ 1,300 |
| Codex | 11-22 15:10 → 11-23 23:35 | 2 → 18 % | 175 | 10.9 | ≈ 1,090 (lower bound: direct Codex use is not in the ledger) |
| Codex | 11-18 12:30 → 11-20 17:00 | 0 → 2 % | 18 | 9.2 | (short) |
| API grant | by definition | | | 1.90 | 190 |

The replay uses **K = 12.5 for each Claude account and 11 for Codex** (sensitivity: 16 for Codex, §8.4). In $-eq, the
two Claude accounts and Codex are about the same size. In `tokens_per_pct` they looked 1.5–3× apart, because
"all tokens" counts cache reads, which dominate Claude Code sessions but cost almost nothing.

### 2.2 Definition

For pool p at time t:

- `u_p` = its **used %** now, from the latest reading: the vendor's own %, read from its usage screen. For the grant,
  `100 × spent / stop line`. A model that draws on two pools (Fable: its Fable week and the all-models week) is
  charged to both, and is as available as the tighter one, as today.
- `H_p` = **hours until the pool stops being usable** for planning: its reset (the grant: its last counting hour),
  minus the hour `floor.STOP_HOURS_BEFORE_RESET` already forbids.
- `o_p` = the **owner's own use** forecast until the reset (%): work on that login that the provider never saw. It is
  measured as the % the pool moved beyond what the provider's ledger explains (Δu − ledger $-eq / K_p). The live
  view's `work_split` already has the owner's orchestrator tokens per window, which cross-checks it. Rate: an EWMA over
  the window so far, by hour of week once a few weeks are recorded.
- `g_p` = **forced demand** forecast until the reset (%): work that may run only on this pool. Today that is S1's
  degraded traffic (hard rule: never Claude, so it is Codex's) and Codex pins.
- **Baseline forecast** `f_p = u_p + o_p + g_p`: where the pool ends if the router sends it nothing more.
- **Standardized usage at reset**: `F_p = f_p + (routed $-eq it will absorb) / K_p`. This is the one number the ranking
  equalizes, and the dashboard shows it per pool.

### 2.3 Windows of different lengths and phases

- **Long windows** (Claude weeks with different reset days, the Codex week, the grant's ~34 days, Cursor's month once
  served) all enter through `H_p`. A window that resets in 6 hours and one that resets in 6 days are compared by the
  rate each needs: `K_p × (L − f_p) / H_p` dollars per hour. There is no conversion between window lengths.
- **5-hour session windows** renew too fast to lose anything (as `scarcity._roll` already says). They are **gates,
  not targets**: a pool whose 5-hour window is ≥ 95 % used takes no new conversation until it rolls. Its rate is held,
  not given away, and the split skips it for that sample. *(Note 2026-12-01: the gate has no Claude input today; the
  vendor dropped the 5-hour panel on 2026-10-30. See "Equal pace", readings item 5.)*
- **The Fable week** is a sub-pool with its own `u`, `H` and `f`. It never takes a share of conversations on its own:
  Fable is a model choice inside the account (§4). Its forecast decides whether Fable goes first in burn-up.

### 2.4 Confidence

- `u_p` is measured by the vendor every ~20 minutes and needs no model. The controller is **closed-loop**: each sample
  replaces the forecast. A wrong K_p, owner rate or demand forecast changes how fast a pool converges, not where it
  ends.
- **K_p** is learned the way `unitcost.py` learns `tokens_per_pct`, but in $-eq and with the owner's tokens added
  (work_split heartbeats), so it is no longer a pure lower bound. It carries the same confidence (intervals, %
  covered). While confidence is "weak" or "none", K_p is the table's prior and the pool's target is capped 10 points
  lower.
- **A stale, failed or other-login reading** (the rules of `reading_freshness` and `_reading_for_other_login`) takes
  the pool out of the controller for that sample: rate 0, no burn-up, no drain. It never gets a guessed rate.
  Conversations already on it continue as today.

---

## 3. The ranking: one "use this pool now" figure

### 3.1 The water level

Let **R** be the forecast **flexible demand** in $-eq per hour, priced at the cheapest qualifying model per call:
S1-routed work, plus pins on Claude, which may go to either account. It is the trailing 24 hours of what the provider
routed, blended with the same 24 hours one week earlier once the history holds it. Let `S` be the spend-down pools
(the API grant; `budgets.json` already marks it `"spend_down": true`) and `P` the other pools.

1. **Spend-down first.** For each s in S: `r_s = K_s × (cap_s − f_s) / H_s`, the pace that reaches its stop line exactly
   at its expiry.
2. **Water-fill the rest.** Find L in [0, 100] such that

   `Σ_{p ∈ P} K_p × (min(L, cap_p) − f_p)⁺ / H_p = max(0, R − Σ_s r_s)`

   (monotone in L; bisection). Then each pool's rate is `r_p = K_p × (min(L, cap_p) − f_p)⁺ / H_p`, and its forecast
   end is `F_p = max(f_p, min(L, cap_p))`.
3. `cap_p` is the owner reserve of §7: `95 − 0.5 × o_p` for a subscription, 100 for the grant (its 100 % already is
   the 95 % stop line).
   *(Superseded 2026-12-01: `cap_p` is a uniform 95 for every subscription pool, 100 for a spend-down pool; see
   "Equal pace" item 1.)*

This is the "equal standardized usage" rule. Every pool that receives work is forecast to end at the same L, and a
pool already above L (its own baseline, e.g. A with the owner's week) receives nothing. A pool with more room in
dollars (larger K_p) or more hours takes proportionally more work. If demand can fill everything, L reaches the caps.
Otherwise L is as high as demand allows, and the shortfall below the burn and drain lines is what §4 and §6 fill.

### 3.2 Expiry pressure

Expiry pressure is the `1 / H_p` in the rate. The same gap (L − f_p) needs 6× the hourly rate with 24 hours left as
with 6 days left, so a pool's share of new conversations rises smoothly as its reset nears. It falls back once the
pool catches up. Nothing switches on at 85 % of a window, and no separate "expiring soon" bonus is needed. A pool that
has fallen behind gets a growing share each sample because its `f_p` stays low while its `H_p` shrinks.

For the grant the effect is direct: $190 over 209 hours is $0.91 per hour on 11-23; the same $190 with 3 days left is
$2.6 per hour. The replay's spend path is $30 by 11-27, $89 by 11-29, $148 by 11-30, $176 by 12-02 01:00 and **$188** by the
last counting hour (§8).

### 3.3 From rates to a route

Per conversation (new conversations only; continuations stay on their route as today):

1. `core.resolve` runs unchanged up to qualification: S1's answers, the outward floor, band, D, required index, input
   fit, health, the interactive floor, `ceiling_work`, native-first, `api_lane_refusal` and the host's `hold_ok`
   (client floor). It yields the **qualifying routes**, grouped by pool.
2. For each pool p with a qualifying route, its **base model** `m_p` is the cheapest qualifying model there (today's
   selection inside a pool).
3. The **weight** of p for this call is `w_p = r_p / price(m_p)`: its rate in conversations of this kind per hour.
   Pools without a qualifying route drop out, and the rest are renormalised. A pool whose rates are all 0 (L below
   everyone's baseline) falls back to the pool with the most room under its cap, `cap_p − F_p`.
4. The pool is picked by `split_pick(conversation id, weights)`, the deterministic hash of #143. The same conversation
   id gets the same pool while the weights hold, and a small change of weights moves only conversations near a
   boundary.
5. The model inside the pool is `m_p`, unless burn-up applies (§4).

**How today's terms map in.** All of them are replaced by this one controller:

| Today (v21) | v2 |
|---|---|
| capped scarcity (`scarcity_points × max(s, 0)`) | `f_p` vs `cap_p`: a pool forecast over its cap has rate 0 |
| expected loss credit (`expiring_credit_points × loss`) | `(L − f_p)`: the gap to the common level |
| underuse split by expected lost tokens | split by `r_p`, in one currency |
| unit cost / burn weight (`price ÷ pool size`) | `w_p = r_p / price(m_p)`; K_p converts % ↔ $-eq |
| capacity credit (most tokens left) | `K_p` and `cap_p` in the water level |
| `expiring_soon_points` past 85 % | `1 / H_p` |
| API `weight × (1 − loss)` and `prefer_within_days` | spend-down pacing `r_s` |
| `ceiling_underuse` | burn-up within the band window (§4) |
| switching margin | the conversation hash (deterministic per conversation) |

Unchanged: `scarcity ≥ 1.0` (spent or refusing) skips a pool, and `ceiling_work` keeps hard planning, research and
code on a frontier model.

### 3.4 Worked example: the audit's reading, 2026-11-23 23:40

Inputs (rounded):
- A: 25 % used, 157 h left, owner ≈ 0.39 %/h. So o_A = 61 %, f_A = 86 %, cap_A = 95 − 30.7 = 64 %.
- B: 36 % used, 30 h left, f_B = 36 %.
- Codex: 18 % used, 35 h left, plus degraded demand ≈ $3/h. So f_C = 18 + 3 × 35 / 11 = 27.5 %.
- API: $0 spent, 209 h left, cap 100.
- Flexible demand R ≈ $9/h.

1. **API pace:** r_API = 1.90 × 100 / 209 = **$0.91/h**. That leaves $8.09/h for A, B and Codex.
2. **A:** f_A 86 % is above cap_A 64 %, so A gets no routed work.
3. **Water level:** solve 12.5 × (L − 36) / 30 + 11 × (L − 27.5) / 35 = 8.09, so **L = 43.5 %**.
   r_B = 12.5 × 7.5 / 30 = **$3.08/h**; r_C = 11 × 16 / 35 = **$5.01/h**.
4. **An R2 code call** whose base model is $4 on each pool (Sonnet 5 on B, Sol 6.1 on Codex, Sonnet 5 on the API) is
   split **B 34 % · Codex 56 % · API 10 %**. #143 routed this one 100 % to whichever pool had the larger credit.
5. **Burn-up:** L = 43.5 % is far below the 85 % burn line, so B and Codex run burn-up (§4).
6. **Drain:** both end inside 48 hours below 90 %, so the drain queue opens for both at its cap. In the replay, B ends
   that week at 84 % and Codex at 85 %, against 50 % and 32 % under #143.

---

## 4. Model choice inside a pool under burn

**Burn-up is on for pool p** when its forecast end, at what it is actually absorbing now (real models, last 24 h,
plus `o_p` and `g_p`), stays below the **burn line** (85 %; for a spend-down pool, its stop line). It switches itself
off: upgraded calls raise the measured rate, the forecast crosses the line, and the next sample turns it off. The
replay showed no oscillation at the 20-minute sample.

When burn-up is on, the model for a call routed to p is, among the qualifying routes on p:

1. **Bounded by the requirement:** every candidate already clears the task's required index. Nothing weaker than the
   task needs is ever chosen. The base model (the cheapest qualifier) is the floor.
2. **Bounded by the band window:** the model's tier is at most one band above the call's band, or the base model's own
   tier if that is higher. A model's tier is the highest band whose reference index it clears for the use case
   (`model-scores.reference_index`). So R0/R1 may go up to R2-class models (Sonnet 5, Sol 6.1), R2 up to R3-class
   models (Opus 5, Sol 5.6), and R3 to any frontier model. No trivial turn ever runs on Astra.
3. **Separately metered quota first:** a model on a sub-pool forecast to lapse (the account's Fable week) goes first.
4. **Then the strongest:** the highest general index, then the higher price.

Unchanged around it:
- the **outward floor**: band and blast radius are computed before any of this;
- the **interactive floor** (general ≥ 50);
- the client's **quota floor** (`x-cortados-min-left-pct`, `hold_ok`): a burn-up model the floor would refuse is not
  picked.

In the replay, burn-up moves R2 work from Luna (1,475 → 621 calls) to R3-class models (0 → 1,624). It puts 719 calls
on Fable on B, whose Fable week otherwise ends at 0.5 % used, and keeps Astra on Codex at R3 (703 → 759). Frontier
share at R3 goes from 95 % to 84 %: the routes that lose it are R3 code calls at D 8, where Sol 6.1 qualifies while
Codex is not in burn mode. `ceiling_work` still forces a frontier model for planning/research at D ≥ 7 and code at
D ≥ 9 [ESCALATE 7].

---

## 5. Pins

`choose_pinned` drops `static_scarcity_rank` and the configured order. A Claude pin (`sub/claude-*`) has a fixed model,
so only the account is chosen:

1. **The usual gates first:** fit, the client's quota floor, spent/refusing, reserve accounts while a non-reserve
   sibling has the model, and a stale or other-login reading.
2. **The controller's weights over the accounts that pass:** `w_a = r_a / price(model)`, picked by `split_pick` on the
   conversation id. For a Fable pin, the account's Fable sub-pool must also be available.
3. **All weights 0:** the account with the most room under its cap (`cap_a − F_a`). A tie is broken by the conversation
   hash, not by configured order.

So a pin lands where routed work would, and A, which carries the owner's sessions, gets pins only when its forecast
leaves room under its reserve. *(Superseded 2026-12-01: under its uniform cap, like every pool; see "Equal pace"
items 1 and 5.)* In the replay, pins and routed work on A fall from 274 to 29 $-eq, and A ends its week
at 88.5 % instead of 96.7 %. At the owner's measured pace, 87 % of A's week is his own use. Codex pins stay on the one
Codex login.

`accounts.json` `"reserve": true` keeps its meaning as an explicit override. The default ordering no longer needs it.

---

## 6. Drain work

### 6.1 What exists

- **S1 labelling** (`s1/label.py`): already goes through the provider with `sub/` pins, resumable, stops below
  `--min-left-pct`, exit 3 with a reason. It used 1,625 calls and 28 M weighted tokens in the audit week.
- **The S1 outcome loop** (`s1/outcome/`, `quota.py`): spends a pool until its projected use reaches 95 %, never in
  the last hour, never on a stale reading. It is already use-it-or-lose-it work with its own quota door.
- **`s1/overnight.py --continuous`** runs `nightly.sh` cycles under a latency guard. Benchmark/tier builds
  (`tables/benchmarks/build_tiers.py`) are local compute, not quota; model-provider comparisons (`s1/evaluate.py`)
  do spend quota.
- **Child tasks** (`child_tasks.py`, `start_task`) can run any backlog item on any host with a pinned or routed model,
  in a worktree, unattended.

What is missing is a single place that says how much each pool may drain right now, and a runner that pulls backlog
work only then.

### 6.2 The drain budget (provider side)

After each sample the controller also computes, per pool, the **drain rate** `d_p` in $-eq per hour:

- `d_p > 0` only when all hold:
  - the pool is inside its **drain horizon** (48 h before the reset; 96 h for a spend-down pool);
  - its forecast end **with burn-up** is below the **drain line** (90 %; 99 % of the stop line for the grant);
  - the pool is not **owner-active** (§7);
  - the reading is fresh;
  - more than an hour is left.
- `d_p = min(drain cap, K_p × (drain line − forecast end) / H_p)`; the replay's cap is $15/h per pool.
- The budget is a **token bucket per pool** in $-eq, in the same flock'd ledger style as `floor.reserve` and
  `api_credits`. A drain call reserves its upper-bound $-eq before it runs and settles after. An empty bucket refuses
  with 429 and `retry-after`.

It is published as `GET /v1/cortados/drain` (owner token; `live:read` for the dashboard):
- per pool: `d_p`, bucket level, forecast end with and without drain, H_p, and the stop reason when 0;
- per job kind: running, queued, done.

### 6.3 The queue and the runner

- **Backlog:** `$CORTADOS_HOME/drain/queue.jsonl`, append-only, one job per line:
  `{id, kind, repo, prompt or command, pools allowed, model family, max $-eq, outward: false|true, added_by}`.
- **Job kinds:**
  - `s1-label`: Claude teachers only, so Claude accounts and the API;
  - `s1-outcome`: Claude and Codex, through its own quota door;
  - `provider-compare`: `s1/evaluate.py` on a fixed set;
  - `backlog-build`: a child task on a GitHub issue the owner labelled for drain work;
  - `experiment`.
- **The runner:** `cortados_router/drain.py`, one launchd job on the always-on host, every 5 minutes. It reads
  `GET /drain`. For each pool with bucket > 0, it takes the oldest job whose kind may run there and starts it:
  - `s1-label` with `--drain <pool>`;
  - a child task with the pool's burn-up model pinned.

  Drain traffic carries `x-cortados-workload: drain` and `x-cortados-drain-pool: <pool>`. The provider charges the
  pool's bucket, and **refuses a drain call on any other pool**: drain work never decides where it runs.
- **What is eligible:** only resumable or idempotent work (a refused or stopped drain call must lose nothing).
  - **On the API grant:** no outward effect, blast radius ≤ 1, and no tools beyond the client tools #114 allows. That
    makes S1 labelling, provider comparisons and analysis prompts eligible, and no child tasks that push.
  - **Outward work** (pushing a branch) is never drain-eligible: drain changes cost, not authority. [ESCALATE 4]

### 6.4 Stop rules

A pool's drain stops at once when any of these holds; each is a recorded stop reason:

1. its forecast end with drain reaches the drain line, or its bucket is empty;
2. less than one hour to its reset (the floor's rule);
3. the reading is older than an hour, failed, or from another login (fail closed);
4. the owner's own use on that login was seen in the last 2 hours;
5. real demand rose: `d_p` is recomputed every sample from the forecast that includes real work, so rising real
   traffic shrinks the bucket's refill. A drain call is also refused when the pool's real-work rate in the last 20
   minutes is above twice its forecast;
6. the pool moved more than 5 points above its forecast in a sample (meter surprise);
7. the kill switch `drain.enabled: false` in the table, or the file `$CORTADOS_HOME/drain/stop`;
8. **for the grant: every #114 rule, unchanged.** That covers the 95 % stop line, upper-bound reservation, the expiry
   margin and fail-closed.

### 6.5 Interaction with real traffic

Real work is never queued behind drain:
- drain only gets what the forecast says real work will **not** use, recomputed every 20 minutes;
- each drain call is small (one labelling batch, one child-task turn), so stopping costs at most one turn;
- the runner limits concurrency to 2 drain children per pool;
- the S1 latency guard still pauses `overnight.py` work when the scorer slows.

The routes table records drain rows with `workload = 'drain'` (the existing column), so the dashboard and S1's
datasets can separate them.

### 6.6 Observability

- **Dashboard "Drain" panel:** per pool, the forecast end at real work only, with burn-up, and with drain against the
  drain line; drain $-eq per hour (budget vs used); jobs running, queued and done by kind; the last stop reason.
- **Live view:** a `drain` section with the same metadata.
- **Work split:** a fourth source next to orchestrator, routed and pinned.

### 6.7 What plugs in first

1. **S1 labelling on B and the API** (Claude teachers):
   - already provider-routed and resumable;
   - needs only `--drain <pool>` (send the two headers, stop on a drain refusal) and enough unlabelled rows;
   - at this week's rate it is ~$69 $-eq a week, a small share of the ~$1,300 the replay drains.
2. **The S1 outcome loop on Codex and B:** already gated at projected 95 %; switch its gate to the drain bucket.
3. **Provider comparisons** (`s1/evaluate.py` on a fixed request set across models): fits the API well.
4. **Backlog builds as child tasks:** the volume needed to drain ~$1,300 per week. Owner-labelled issues only.
   [ESCALATE 4]

The benchmark tier build is local compute and needs no drain budget.

---

## 7. Safety

- **Hard rules unchanged:**
  - the outward floor (blast radius 3, R3) is applied by `resolve` before any of this;
  - a degraded scorer never defaults to Claude: degraded traffic is forced Codex demand (`g_codex`), and the API lane
    refuses it (`api_lane_refusal`), as today.
- **The owner's reserve:** a subscription's cap for routed work is `95 − 0.5 × o_p`. The pool must keep half of the
  owner's forecast remaining use as slack on top of the forecast itself, plus the 5 % floor. With A's measured owner
  pace (≈ 61 % of the week still to come at its start), routed work cannot use A at all until late in its week. The
  floor's existing 95 % stop and `reserve_for_forest_interactive_pct` (30, budgets.json) stay as hard limits.
  *(Superseded 2026-12-01: no reserve term; the cap is a uniform 95 and the owner's forecast is in `f_p`.
  `reserve_for_forest_interactive_pct` is read by no code and is to be retired. See "Equal pace" item 1 and
  [ESCALATE E6] in the plan.)*
- **Owner-active pools:** a login with owner use seen in the last 2 hours gets no drain and no burn-up. Its rate is
  computed at `cap − 10`.
- **The client floor** (`x-cortados-min-left-pct`) and every continuation recheck are unchanged; v2 never picks a route
  the floor would refuse.
- **API money (#114) unchanged:**
  - promotional credit only;
  - 95 % stop;
  - upper-bound reservations under a file lock;
  - a grant stops counting an hour before expiry;
  - fail closed;
  - no sensitive, local-only, outward, blast radius > 1 or degraded work, opening or continuing.

  v2 changes only how much eligible traffic is offered to it.
- **No silent fallbacks:** a pool without a fresh reading has rate 0. A missing K_p uses the table prior, with a lower
  cap and a log line. A controller that cannot run (exception) leaves `resolve`'s v21 ranking in place for that sample
  and says so in the route's hard rules and the live view.

---

## 8. Replay

### 8.1 Method

`scripts/scarcity_v2_replay.py` (stdlib; never touches a live `~/.cortados`, never opens a vendor CLI):

- **Data:** the #143 audit's read-only copy of the always-on host's state, taken 2026-11-23 23:37:
  - `router.db` (28,004 rows);
  - `scarcity.json` and `unit-cost.json`;
  - the tail of `scarcity-history.jsonl`.

  Nothing was re-read from the host.
- **Time:** 11-23 23:40 (the readings' fetch time) → 12-02 18:00 (the grant's last counting hour), on a simulated clock
  (`time.time` patched).
- **Demand:** every routes row of the audit week (11-16 23:36 → 11-23 23:36) replayed one week later, and the first
  1.8 days again two weeks later. Each keeps its weekday and hour, S1 answers, band and tokens.
  - The log has **no rows at all from 11-20 17:08 to 11-22 14:57**. That hole is filled with the same hours two days
    earlier, as distinct conversations.
  - Without the fill, #143's grant spend is **$30**, matching its own estimate of $25–30.
  - 16,925 conversations in total: 8,878 S1-routed, 4,702 degraded, 2,973 pins, 372 local.
- **Usage:** each call charges its pool `$-eq / K_p` (Fable also its Fable week at twice that, the table's ratio).
  - The owner's own sessions add **0.39 % per hour** to account A. That is the audit's previous A week, 67 % owner by
    weighted tokens ≈ 62 % of the week.
  - Windows reset 7 days after their last reset. A reading is "sampled" every 20 minutes and the router only sees the
    latest sample (burn rates from the simulated history, as `recent_burn_rates`).
- **Policies:**
  - **#143**: the checked-out `core.resolve`, exactly as the provider calls it (execution, accounts aware, served
    routes + the API lane's pairs while the grant has room, conversation id as split key). Pins use
    `static_scarcity_rank`, then configured order. Degraded calls go to Codex Sol 6.1.
  - **v2**: `core.resolve` for band, D and the required index (all hard rules), then §3–§6 as written: K = 12.5 per
    Claude account, 11 for Codex; burn line 85 %, drain line 90 %, 48 h horizon (grant 99 %, 96 h), $15/h drain cap
    per pool.
  - **v2 no drain** and **v2 no burn** separate the effects.
- **Not modelled** (all affect both policies alike, or are noted):
  - token counts are fixed per conversation whatever model runs it;
  - local-pro rows stay local;
  - 5-hour windows are not simulated;
  - the owner's pace is constant;
  - Codex has no owner use;
  - S1 is never degraded beyond the logged rows.

Reproduce (fix round 1 of #147: every input named; the db opened read-only; paths in the live `~/.cortados` refused;
the result written outside the copy's folder; a missing history degrades to the readings alone, noted in the result):
```
A="--gap 1795212516 1795377471 --demand-from 1794890212"      # the §8 runs; the defaults now: no gap, 7 days before --start
python3 -B scripts/scarcity_v2_replay.py --repo . --data <copy> --db <copy>/router-audit-143.db $A --policy before --out /tmp/r/before.json
python3 -B scripts/scarcity_v2_replay.py --repo . --data <copy> --db <copy>/router-audit-143.db $A --policy v2 --out /tmp/r/v2.json   # also v2-nodrain, v2-noburn
python3 -B scripts/scarcity_v2_replay.py --compare /tmp/r/before.json /tmp/r/v2.json   # per-pool shares, ends and the ±2/±3 checks
```
Each run takes ~30–45 s. The v2 policies pick with the router's own `scarcity_v2.pick` on the simulated allocation.

### 8.2 Standardized usage at each window end, and the API by 12-02

| Pool | Window ends | Used at start | #143 | v2 | v2 no drain | v2 no burn |
|---|---|---|---|---|---|---|
| Claude B | 11-25 07:00 | 36 % | 49.5 | **84.1** | 47.1 | 43.6 |
| Codex | 11-25 11:41 | 18 % | 31.8 | **85.2** | 43.7 | 28.9 |
| Claude A | 11-30 14:00 | 25 % | 96.7 | **88.5** | 88.5 | 86.9 |
| Claude B | 12-02 07:00 | 0 (full week) | 57.3 | **89.3** | 78.2 | 55.3 |
| Codex | 12-02 11:41 | 0 (full week) | 60.9 | **89.4** | 76.3 | 44.3 |
| Claude B, Fable week | 11-25 06:59 | 4 % | 4.0 | 10.8 | 10.6 | 4.0 |
| Claude B, Fable week | 12-02 06:59 | 0 | 0.5 | **41.4** | 52.5 | 1.4 |
| Claude A, Fable week | 11-30 13:59 | 6 % | 7.7 | 6.0 | 6.0 | 6.0 |
| **API grant spent by 12-02 18:00** | | $0 | **$41** | **$188** | $185 | $156 |

A's week is the owner's: at his pace it ends at ≈ 87 % with nothing routed to it, which is v2's result.

### 8.3 Where the work went ($-eq, the whole replay)

| | #143 | v2 | v2 no drain | v2 no burn |
|---|---|---|---|---|
| routed on Claude A | 45 | 9 | 9 | 0 |
| routed on Claude B | 570 | 574 | 582 | 232 |
| routed on Codex | 673 | 932 | 966 | 448 |
| routed on the API grant | 41 | 141 | 185 | 156 |
| pins on Claude A | 229 | 20 | 20 | 0 |
| pins on Claude B | 340 | 550 | 549 | 570 |
| pins and degraded on Codex | 162 | 162 | 162 | 162 |
| drain on Claude B (hours open) | — | 633 (69 h) | — | — |
| drain on Codex (hours open) | — | 659 (77 h) | — | — |
| drain on the API grant (hours open) | — | 47 (70 h) | — | — |

The drain is **≈ $1,340 $-eq over 8.8 days**. That is three to four weeks of this week's pinned child-task work on
Claude ($374 $-eq), or ~20 weeks of S1 labelling at this week's rate ($69). The backlog has to be that large for the drain line to be
reached; with less, drain stops at the queue's end and pools end between the "no drain" and "v2" columns.

**Band and model mix** (the 8,878 S1-routed conversations):

| Band | Model class | #143 | v2 | v2 no drain |
|---|---|---|---|---|
| R0–R1 | small (Luna 5.6) | 345 | 579 | 580 |
| R0–R1 | R2-class (Sonnet 5, Sol 6.1) | 451 | 223 | 222 |
| R0–R1 | frontier | 6 | 0 | 0 |
| R2 | small (Luna 5.6) | 1,475 | 621 | 334 |
| R2 | R2-class (Sonnet 5, Sol 6.1, Terra) | 2,720 | 2,155 | 2,322 |
| R2 | R3-class (Opus 5, Sol 5.6, GPT-5.5) | 0 | 1,624 | 1,699 |
| R2 | frontier (Opus 5.5, Fable, Astra) | 1,870 | 1,665 | 1,710 |
| R3 | R2-class (Sol 6.1) | 104 | 324 | 230 |
| R3 | frontier (Opus 5.5, Fable, Astra) | 1,907 | 1,687 | 1,781 |

| Band | Pool | #143 | v2 | v2 no drain |
|---|---|---|---|---|
| R0–R1 | A / B / Codex / API | 21 / 374 / 345 / 62 | 2 / 134 / 579 / 87 | 3 / 87 / 580 / 132 |
| R2 | A / B / Codex / API | 161 / 3,081 / 2,447 / 376 | 52 / 1,437 / 3,552 / 1,024 | 49 / 1,256 / 3,503 / 1,257 |
| R3 | A / B / Codex | 110 / 1,094 / 807 | 39 / 889 / 1,083 | 38 / 885 / 1,088 |

The frontier models specifically:

| Model | #143 | v2 |
|---|---|---|
| Fable 5.1 on A | 95 | 0 |
| Fable 5.1 on B | 0 | 719 (R2 350, R3 369) |
| Opus 5.5 on B at R3 | 1,094 | 520 |
| Astra on Codex (R2 + R3) | 1,177 | 1,054 |

**Pins:** Sonnet 5 pins moved from A (1,432) to B; all 246 Opus 5 pins (S1's holdout teacher) moved to B.

The bands themselves are identical in every column: band, D and the required index come from the same `resolve` with
the same hard rules.

### 8.4 Sensitivity

| | #143, Codex K 16 | v2, Codex K 16 | #143, owner 0.5 %/h | v2, owner 0.5 %/h |
|---|---|---|---|---|
| Claude B week ending 12-02 | 52.9 | 89.1 | 62.4 | 89.3 |
| Codex week ending 12-02 | 48.2 | 88.1 | 63.3 | 89.3 |
| Claude A week ending 11-30 | 96.8 | 86.9 | **100** | **100** |
| API by 12-02 | $33 | $188 | $77 | $188 |

- A **larger Codex** (K 16, if the owner's direct Codex use is a third of it) changes nothing at the targets. The loop
  reads the vendor's %.
- A **heavier owner** fills A by himself under both policies. v2 then sends A nothing, while #143's pins keep landing
  on A until its scarcity crosses 0.5.

### 8.5 Caveats

- One week of demand, replayed. The 46-hour gap is filled from two days earlier.
- K comes from two clean intervals per pool. The owner's model mix on A is assumed Opus-priced.
- The demand forecast in the replay is a trailing 24 hours, so nights pull L down (the trace shows L near 0 for a few
  night hours when the grant's pace alone takes all demand). Production should blend in the same hours one week
  earlier (§3.1).
- Token counts do not change with the model. In reality a stronger model often uses fewer turns, so burn-up spends
  somewhat less than the replay says.

---

## 9. Build plan

Each step is a separate branch and review (Codex adversarial review for 3, 5, 6 and 7: routing, money, concurrency).
Each runs the full suite and the verify-router evidence block.

1. **The metric, shadow only.** New `cortados_router/standard_usage.py` (pure, stdlib): pools, `u`, `H`, `o`, `g`, `f`;
   K_p learned in $-eq with confidence (extends `unitcost.learn` with the work_split owner tokens; the old
   `tokens_per_pct` stays). Live view and dashboard show per pool `u`, forecast end, K and confidence.
   - *Accept:* unit tests on fixed readings (the §3.4 numbers); `python3 -B cortados_router/core.py standard` on a
     copied home prints the table; nothing in routing changes (suite green, routes identical on a replay).
2. **The controller, shadow only.** `allocate(readings, demand) → {L, r_p, cap_p, F_p, burn_p, d_p}`, pure, with the
   spend-down step. Logged per sample to the live view; each routed conversation logs the pool v2 would have picked.
   - *Accept:* tests for the water level, spend-down, caps and the all-zero fallback; a 24-hour shadow on the host
     shows the predicted shares; the replay script imports this module instead of its own copy and reproduces §8
     within ±2 points.
3. **Routing by the controller** behind `selection.scarcity_v2.enabled` (table v22). `resolve` qualifies as today, then
   splits by `w_p`; it replaces the credit terms, `underuse_split` and `ceiling_underuse` while on. The flag off is
   exactly v21.
   - *Accept:* the suite plus new tests: hard rules (outward → R3, degraded → never Claude; the existing verify-router
     checks), the client floor respected, the same conversation id → same pool, and v21 when off. The replay shows
     "v2 no drain" numbers within ±3 points.
4. **API spend-down pacing.** *Built 2026-11-24 as the narrow change (branch `scarcity-v2-api-pacing`, routing table v22
   `selection.api_pacing`; README "Paced to its stop line"): the grant's pace feeds v21's terms, with no special weight.*
   This is the time-critical piece. The grant is paced to its stop line (§3.1 step 1);
   `prefer_api_credit`'s 3-day rule is retired. It could ship before 3 as a narrow change: an API weight computed from
   `r_api` inside v21's cost. [ESCALATE 5]
   - *Accept:* verify-router's API checks unchanged (sensitive, outward, degraded refused; stop line); the replay
     reaches ≥ $180 by 12-02; the #114 tests unchanged.
5. **Pins by the controller.** `choose_pinned` uses the rates (§5); `static_scarcity_rank` stays only for the unscored
   fallback path.
   - *Accept:* tests: no configured-order preference; a reserve account still spared; the floor still applies; a Fable
     pin needs the Fable sub-pool. Replay: pins on A < 10 % of today.
6. **Burn-up.** The band window, the tier helper and the Fable-first rule; closed loop by the forecast.
   - *Accept:* tests: never below the required index; never beyond band + 1 (or the base tier); off when the forecast
     reaches the line; the outward floor and interactive floor unchanged. Replay: R3 frontier share ≥ 80 %.
7. **Drain budget and runner.** The bucket ledger, `GET /v1/cortados/drain`, the `workload: drain` admission, the
   runner (`cortados_router/drain.py`, launchd), `label.py --drain`, the queue file.
   - *Accept:* tests with fakes (no vendor CLI, no real launchctl): each stop rule of §6.4; a drain call on another pool
     refused; an empty bucket → 429; the grant's #114 rules unchanged. On the host, one labelling drain run on B
     stopping at its line.
8. **Dashboard and live view.** The Drain panel, the per-pool standardized usage and forecast end, and the work split's
   drain source.
   - *Accept:* the dashboard renders from a fixture snapshot; metadata only (no request text).

---

## 10. [ESCALATE] decisions

1. **Replace the credit-sum ranking with the controller.** This changes every routed decision: v21's scarcity points,
   expected-loss credit, capacity credit, underuse split, expiring-soon bonus and `ceiling_underuse` give way to the
   water level and rates. It sits behind a table flag, with the flag off = v21.
2. **Pins follow the ranking; account A is protected by the owner reserve** (`cap = 95 − 0.5 × owner forecast`), not by
   configured order or a `reserve` flag. To decide:
   - the factor 0.5;
   - the 2-hour "owner-active" window;
   - whether A should also stay `reserve: true` as a belt-and-braces override.

   *(Superseded 2026-12-01 by the owner's decision on #170: pins follow the rates, no reserve on A, the factor is
   gone; the 2-hour owner-active window stays for drain and burn-up only; `reserve: true` stays an explicit override.
   See "Equal pace" item 5.)*
3. **Burn-up:**
   - burn line 85 %;
   - band window = one band up (or the base model's tier);
   - Fable first when its week would lapse;
   - "strongest, then priciest" inside the window.

   On the API this puts Opus 5.5 / Opus 5 / Fable ($10/$50) on eligible R2 work while the grant lags its pace.
4. **Drain:**
   - drain line 90 % (99 % for the grant), horizon 48 h (96 h for the grant), cap $15/h per pool, 2 concurrent children;
   - which job kinds are eligible, and which GitHub label marks a backlog issue as drain work;
   - that drain is never outward (no pushes);
   - the scale: ≈ $1,300 $-eq of drain over 8.8 days in the replay. Is there that much backlog, and should a lower
     weekly cap apply?
5. **API spend-down pacing replaces `prefer_within_days`.** The grant takes ~10 % of eligible flexible demand from
   day 1, rising as it lags, instead of only local-bound work in its last 3 days. Should it ship as a narrow change
   before the full controller, given the 12-02 expiry? The #114 money rules do not change.
6. **The $-eq currency and K values:** K = 12.5 per Claude Max 20x account and 11 for Codex, learned in $-eq with the
   owner's heartbeat tokens added. This is the assumption that a vendor's % is roughly proportional to API list price
   across its models. The closed loop tolerates error in K, but the split between vendors starts from it.
7. **Frontier share at R3** falls from 95 % to 84 % in the replay: D 8 code on Sol 6.1 when Codex is not burning.
   `ceiling_work` is unchanged. Keep `ceiling_underuse` as well (more frontier, less equalization), or accept?
8. **5-hour windows as gates only**: no new conversation on a pool at ≥ 95 % of its 5-hour window; never a target.
9. **Equal usage vs spare for the owner across accounts:** with B and Codex filled to ~89 %, the owner has little B left
   late in a week if he switches his own sessions to B. Should the reserve formula also apply to B, or only to the
   account his sessions run on (A today)?

   *(Superseded 2026-12-01: moot under equal pace; no pool has a reserve and every pool ends at the same `L`. His
   own use on whichever account raises that account's baseline and keeps routed work off it. See "Equal pace".)*

---

## 11. Files

- `scripts/scarcity_v2_replay.py`: the replay (offline, stdlib, takes the data directory as an argument).
- This document. The replay's JSON results and summary tables stay in the owner's notes folder, next to the #143 audit
  data (not in the repository: they derive from the private route log).
