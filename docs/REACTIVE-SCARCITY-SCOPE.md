# Reactive scarcity: how routing tracks each account's live usage today, and how to make it react

Analysis and design for the owner, 2026-12-01 (task t20261201124838-ba3e9bfe). Read-only: no vendor CLI was opened, no
service restarted, nothing under `~/.cortados` or `~/.config` written. Evidence comes from the code on `main`
(2d1ef18), the live `~/.cortados/scarcity.json` and `scarcity-history.jsonl` on the Air, a read-only snapshot of
`router.db` (`.router-air-snapshot.db`, 12:46), `unit-cost.json`, `provider.out`, `/tmp/claude_probe_tb.log`, and the
two account config dirs' `.claude.json` (keys and percentages only; no identity was copied). Times are the Air's local
time. Nothing here is built; §5 is a staged proposal with acceptance checks, and every owner choice is marked
[ESCALATE] in §6.

**Short version.** The reading *does* include the owner's own use (the vendor's `/usage` is the account total). What
failed on 11-27→11-30 was not the meter but (1) the **pin path's account ranking**, which collapses scarcity to one bit
(`demote_above 0.5`) and then falls back to configured order, so when B's pace also tipped past 0.5 a 69 %→97 % account A
won every tie; (2) **no owner reserve is enforced anywhere** (`reserve_for_forest_interactive_pct: 30` is read by no
code; scarcity v2's `cap = 95 − 0.5·o_p` is shadow-only; A carries no `reserve` flag); (3) **sampling is lazy** (a probe
only when a decision finds the reading > 20 min old; gaps of 4–11 h when the router is idle; 6 h tolerated as "fresh"),
the scarcity scale is **flat at 0.8 from 90 % to 98.9 %**, and a **failed probe makes a 97 % account look neutral**.
Recommendation: a small v21 fix now (per-account routed cap + a continuous tie-break + fail-closed on a failed probe),
then live per-account readings and the owner's burn rate carried by the Pro's existing 60-second heartbeat, then fold
both into scarcity v2's controller rather than a parallel mechanism.

---

## 1. What is sampled today, how often, what triggers it, how stale it can be

### 1.1 The sampler

`cortados_router/scarcity.py`: one method for every subscription (owner ruling 2026-09-21): open the vendor's own CLI
in a PTY in an empty probe folder, type its usage command, parse the screen. Claude: `claude --strict-mcp-config` +
`/usage`, one process per configured account (`tables/accounts.json`: `claude` = `~/.claude-acctA`, `claude#b` =
`~/.claude-acctB`, each with `CLAUDE_CONFIG_DIR` set so the reading is that login's). The probe takes 15–100 s (the
per-model panel is rate-limited by the vendor and gets two "r to retry" presses); all due lanes run in parallel threads
joined at 240 s. Each good sample appends one line to `scarcity-history.jsonl` and merges into `scarcity.json`.

| lane | command | windows captured now | MIN_INTERVAL |
|---|---|---|---|
| `claude` (A), `claude#b` (B) | `claude` `/usage` | `week (all models)` (pool `all`), `week (Fable)` (pool `fable`) | 900 s |
| `codex` | `codex` `/status` | `week` | 900 s |
| `cursor` | `cursor-agent` `/usage` | month, 3 pools | 1800 s |
| `antigravity` | `agy` `/usage` | none (sign-in refused since 11-24) | 1800 s |
| `anthropic-api` | self-metered ledger, no CLI | `grant` | 300 s |
| `local` | node telemetry, no CLI | none (memory/GPU) | 60 s |

**The 5-hour session window is not captured for Claude, and has not been since 2026-10-30 18:32** (last history line
holding `5-hour session` for `claude`/`claude#b`). This is not a parser regression: the vendor removed the panel for
these accounts (noted by the owner 2026-11-03 in `s1/outcome/quota.py` `DROPPABLE_GENERAL`; today both accounts'
`.claude.json` `cachedUsageUtilization.utilization.five_hour` is `null` and their `limits` list holds only `weekly_all`
and `weekly_scoped` Fable). Consequences: scarcity v2's 5-hour gate (§2.3 of its design, `FIVE_HOUR_GATE_PCT 95`) is
dormant for Claude; `window_view`'s 5-hour branches and `_roll`'s "5-hour never hides a week" rule have no input. The
Codex reading today also carries only `week`. Only **weekly** windows feed Claude decisions.

### 1.2 What triggers a sample, and the resulting cadence

Nothing samples on a timer. `core.lane_health()` (called by every `core.resolve`, scored or static, and by the
provider's pin path `routing.choose_pinned`) calls `scarcity.current(max_age_s=1200)`: it returns what is **on disk**
and, if the top-level `fetched_at` is older than 20 min and no refresh is running, starts a background `sample()` of
the lanes whose own `tried_at` is past their `MIN_INTERVAL`. The decision that triggered the refresh is itself routed on
the old reading ("never blocks a turn"). So:

- while decisions flow, Claude is sampled about every **20–22 minutes** (history 11-28: 00:13, 00:33, 00:53, …);
- while the router is idle there are **no samples**: 11-29 03:17 → 07:00 → 12:05 (a 5 h gap while A went 89 → 92 %),
  11-30 22:10 → 12-01 00:45 → 11:09 (10 h);
- the first decision after a gap uses the gap-old reading; `lane_scarcity(max_reading_age_s=6 h)` calls anything under
  **6 hours** fresh (the provider's quota floor, header clients only, tolerates 1 h: `floor.MAX_READING_AGE_S`).

A learn pass (`unitcost.learn`) runs after a sample at most every 6 h; the local lane refreshes on its own thread every
60 s without touching the subscription stamp.

### 1.3 What a reading says and how it is consumed

Per window (`window_view`): `used_pct`, `elapsed_pct`, `projected_pct_at_reset` (= used ÷ elapsed share), headroom,
allowance %/h, `reset_epoch`, and **`scarcity`**: `(projected − 70) / 60` clamped to 0.9, pulled negative for
underused long windows, **forced ≥ 0.8 at `used ≥ 90`**, and **1.0 at `used ≥ 99`** (spent). Lane scarcity = its
tightest general window; the Fable pool is rolled with the general windows (`finish`/`_roll`).

Consumers:
- **Scored path** (`core.resolve`, S1 bands): `cost = burn weight + 30 × max(s, 0) − 80 × underuse − expiring − capacity
  credit`; s = 0.8 adds 24 points to a route's cost; only `s ≥ 1.0` (or `refusing`) removes a route (`candidate_health`
  → `ok False`). The reserve-account rule (`accounts.json "reserve": true`) spares an account while a non-reserve
  sibling has the same model with room; no account is flagged today.
- **Pin path** (`routing.choose_pinned`, `sub/claude-*`) and the static/fallback path: `core.static_scarcity_rank`
  → `(0 if expiring ≥ 10 and s < 0.5 else 1, 1 if s ≥ demote_above 0.5 else 0)` + **configured order**. Two bits, then
  A before B.
- **Client quota floor** (`provider/floor.py`, header `x-cortados-min-left-pct`): per-account check and durable
  per-run reservation, reading ≤ 1 h old required, never in the last hour before a reset. Only clients that send the
  header (the S1 outcome loop); the owner's child tasks do not.
- **Scarcity v2** (`standard_usage.py`, `scarcity_v2.py`): standardized usage per pool, the owner's direct-use rate
  `o_p` (Δused − ledger-explained, over ≥ 6 h), cap `95 − 0.5·o_p`, equal-usage controller — **shadow only**
  (`selection.scarcity_v2.enabled false`); pins are not covered (its step 5 is unbuilt).

### 1.4 How stale a reading is when a decision is made

Typical: 0–22 min plus the probe's own 15–100 s. After an idle stretch: hours (6 h tolerated). After a failed try: see
§2.3(6). The reading's age is not recorded on the `routes` row (`scarcity` holds the health view, not `fetched_at`).

---

## 2. Does the reading include the owner's own use? Yes. What is missing is around it.

### 2.1 It does

`/usage` shows the account's total utilization, whatever surface spent it. Two direct confirmations:
- `cachedUsageUtilization.seven_day_breakdown` in A's `.claude.json` today splits the week's use by surface: Claude
  Code 84 %, Cowork 16 %, Chats 0 % (B: 98 / 2 / 0). The router's children are one part of "Claude Code".
- History 11-28 06:00 → 11-29 23:16: A rose **83 → 97 %** while the router sent A ~260 calls in 41 h (almost all small
  pins; B took the scored Claude work). That climb (~0.34 %/h) is the owner's own sessions. The v2 design measured the
  same pace (≈ 0.39 %/h; "87 % of A's week is his own use").

`unitcost.py` already knows this (its `tokens_per_pct` is marked `lower_bound` because direct use moves the % without
ledger tokens), and `standard_usage.owner_direct_rates` estimates the owner's share from exactly that difference.

### 2.2 So A's 96 % is read correctly, and still routed to. Why

Because with the weekly windows only, **the number the ranking sees stops moving at 90 %**: `window_view` forces
`s ≥ 0.8` at `used ≥ 90`, the pace term caps at 0.9, and 1.0 needs `used ≥ 99`. History: A's scarcity read **0.8 on
every sample from 11-29 12:05 (92 %) to 11-30 09:12 (98 %)**, then 1.0 at 09:32 (99 %). The pin path then reduces 0.8
to one bit (`≥ 0.5` = demoted) and compares it with B's bit: B's pace projection crossed 0.5 repeatedly (0.40–0.57
that day), and every time B read ≥ 0.5 **both** were demoted, the ranking tied, and configured order chose A.

### 2.3 What is actually missing

1. **Sampling lag and gaps** (§1.2): lazy trigger, 20-min cadence, multi-hour gaps, 6 h tolerance, the triggering
   decision itself routed on the old reading.
2. **A saturated, then binary, signal.** 90–98.9 % reads the same (0.8); the pin/static ranking sees one bit and
   breaks ties by configured order (A first). Root cause of the pins on A on 11-28 night and 11-30 morning (§3).
3. **No owner reserve is enforced.** `budgets.json policy.reserve_for_forest_interactive_pct: 30` is read by **no
   code** (grep of `*.py`: only `docs/SCARCITY-V2.md` §7 cites it as a "hard limit"). v2's cap is shadow. A has no
   `reserve: true`. Nothing stops routed work at 90, 95 or 98 %; only 99 % (spent) does.
4. **No rate-of-change in availability.** `scarcity.recent_burn_rates` (24 h window, ≥ 6 h span) feeds only the
   expected-loss credit of *underused* pools (`core._expected_loss_pct`). `window_view` projects with the whole-window
   average pace, which for a 92 %-used window at 85 % elapsed says "on pace for 108 %" but adds nothing to the
   availability decision. Nothing projects `used` forward between samples; the floor's per-run assumption (0.5 %/run)
   applies to header clients only.
5. **No knowledge of which account the owner's live sessions are on, nor their burn.** The Pro's heartbeat
   (`live_heartbeat.py`, every 60 s) carries `orchestrator` tokens per session for fixed 24 h / 7 d windows and no
   account identity (`orchestrator_usage.py` scans one `projects` dir). v2's `o_p` is inferred after the fact from the
   % the meter moved beyond the ledger, over ≥ 6 h.
6. **A failed probe makes the account look neutral.** `reading_freshness` marks a lane whose last try failed as not
   fresh; `lane_scarcity` then publishes `scarcity None, refusing False`; `_health_row(None, …)` → `ok True`
   ("unknown: routed on price only"). A 97 % account whose probe hiccups is available again until the next good sample.
   It happened: 11-29 22:57, A at 96–97 %, `RuntimeError: no '% used' lines … "usage isn't a valid command, probably
   because it got pasted twice"` (`/tmp/claude_probe_tb.log`); the next good sample came 23:16.
7. **Pins are the dominant Claude traffic and use the coarsest ranking.** Since 11-28 00:00: A 3,562 rows, **3,560
   pins**; B 2,876 rows, 1,637 pins + 1,239 scored. Everything the router sent to A in three days was a `sub/claude-*`
   pin (child tasks started with a pinned orchestrator model, Stack workers' pins).
8. **The 5-hour gate v2 relies on has no input** (§1.1). Not a cause here, but the v2 text should say so.

---

## 3. Reconstruction, 2026-11-27 → 11-30 (account A's week: reset 11-23 14:00 → 11-30 14:00)

| when (local) | A reading (used @ elapsed → s) | B reading | router → A | router → B | what decided |
|---|---|---|---|---|---|
| 11-27 23:00 – 11-28 06:00 | 69 % @ 63 % → 0.65 … 83 % @ 67 % → 0.90 | 40–42 % @ 39–42 % → **0.55–0.60** | **3,336 pins** (2,422 Opus 5.5 from one task run `e1c0f093…`, 781 Sonnet 5, 133 Opus 5; 21.9 M fresh + 47 M cache-read tokens) | **0 pins** | both accounts "demoted" (B's pace projected 103 %) → tie → configured order → A. A climbed 14 points in 6 h; the burst explains most of it (v2 replay: routed work ≈ 9 of A's 97 points). |
| 11-28 06:00 – 11-29 12:05 | 83 → 92 % | 42 → 58 % | ~230 calls, mostly 11-28 13–14 h (218 pins while B read 0.54–0.56 ≥ 0.5) | scored Claude work + most pins | owner's own use drives A (+0.34 %/h); the ranking still ties whenever B ≥ 0.5 |
| 11-29 12:05 – 11-30 09:12 | **92 → 98 %, s = 0.8 on every sample** | 58 → 73 %, s 0.40–0.57 | **112 pins** (103 Sonnet 5, 9 Opus; 84 of them 07:30–09:32 from the owner's orchestrator's child tasks, origin `bbdd07…`, A at 98 %) | 1,399 pins + 115 scored | pins went to A exactly in the hours B read ≥ 0.5 (11-29 14:43 0.51, 11-30 07:29 0.51, 08:11 0.50, 09:12 0.51) and to B when B read < 0.5 (11-29 13–14 h: 0.40–0.46 → 442 pins to B, 3 to A) |
| 11-29 22:57 | probe failed ("pasted twice") | | | | A "unknown → neutral" until the 23:16 sample |
| 11-30 09:32 – 13:59 | **99 % → s 1.0 (spent)** | 73 → 78 % | 0 | all | `skipped: week (all models) 99.0% used, resets 2026-11-30 14:00` — the only gate that fired |
| 11-30 14:01 → | reset: 0 % | | 612 calls 14–17 h | | new week; `used < 25` caps s at 0.3 while the early pace is noise |

The owner saw "96 %" on 11-29 evening (20:51–22:36 readings). By then the router's avoidable contribution that day
was small (the 112 pins are a point or two at most; the owner's own pace accounts for the 92 → 99 climb). The
avoidable damage was earlier: **the 11-27/28 night burst (~9–10 points) onto the account that was already the fuller
one and that the owner would need for two more days**, plus the absence of any reserve that would have left him room.

**What a reactive design would have done**
- 11-28 00:13: A 69 % (31 points left, 62 h to reset), B 40 % (60 left, 55 h). A continuous rank or v2's rates sends
  the 3,336 pins to B (or splits them). A ends the night at ~70 %, not 83 %.
- 11-29 12:05: A 92 %, owner pace 0.34 %/h, 50 h to reset → forecast 92 + 17 = 109 %: **the owner alone will exhaust
  A**. A per-account cap (90 %) or v2's `f_A > cap_A` sends every later pin to B. 112 pins saved; more importantly, A
  is not touched while the owner is working on it.
- 11-29 22:57: the failed probe holds A's last good reading (97 %) for the gates instead of resetting to neutral.
- 11-30 07:30–09:32: with a cap, or with a 1-hour-fresh reading rule for pins (as the floor already has), the 84 pins
  at 98 % do not run on A.
- Throughout: a heartbeat saying "owner active on A, ~0.3 %/h" would have marked A owner-active from 11-28 morning;
  under v2 §7 ("owner-active pools") routed work keeps off it.

What no design could have done: give the owner back the points his own sessions spent. A reserve protects headroom;
it does not create it. B, meanwhile, had room the whole time (it ends its week 12-02 07:00 at ~80 %).

---

## 4. Design options

| option | what it buys | what it costs / misses |
|---|---|---|
| **A. Shorter / adaptive PTY sampling** (e.g. 300 s when any account ≥ 80 % or burn > 1 %/h; a timer so idle periods still sample every 30 min) | lag 20 → 5 min in the hot zone; no gaps | each Claude sample = two `claude` TUI processes for 15–100 s on the 16 GB Air (the provider host; #146's file-descriptor exhaustion was here); the vendor rate-limits the per-model panel; still polling, still blind to a burst until the next probe |
| **B. Live per-account readings and the owner's burn rate from the Pro's heartbeat** | the owner's live sessions refresh their config dir's `cachedUsageUtilization` (the vendor's own figures: `weekly_all` %, Fable %, `resets_at`, `fetchedAtMs`, `five_hour` when it exists); the Pro posts it every 60 s with an account identity hash and per-account session tokens → the provider knows A's % and the owner's %/h within a minute, **no CLI opened** | a new heartbeat block + validator (fixed keys, fail closed, as today); the cache is an undocumented CLI file (its schema may change: parse fail-closed, PTY stays the baseline); its refresh cadence inside an interactive session is to be measured (stage 1 reports it); headless `claude -p` does **not** refresh it (verified today: a bridge child on A at 13:02 left `fetchedAtMs` at 12:51, the probe's), so the Air gains nothing from reading its own dirs |
| **C. Configurable owner reserve per account** (`accounts.json` `"routed_cap_pct"`: routed work never takes an account whose binding weekly window is at or above it) | one gate, one place (`candidate_health`), applies to pins, scored and static paths alike; readable in `skipped`; what the owner asked for ("keep X % of A") | static; a cap that is too low idles paid quota (the equal-usage goal) — hence a floor for v2's dynamic cap, not a replacement |
| **D. Burn-rate projection between samples** (`u_now = used + rate × age`, rate from the last 1–3 h of samples and the heartbeat, for the gates only) | a 20-min-old 89 % reading with 0.5 %/h is treated as 89.2 %, a 5-hour-old one as 91.5 %: the gates react to age | needs the short-window rate (today's `recent_burn_rates` is 24 h / ≥ 6 h span); must never feed the *credits* (an overestimate would starve a pool) |
| **E. Hard stop above a threshold** | = C in its simplest form | same |
| **F. Integration with scarcity v2** rather than a parallel mechanism | v2 already defines the owner forecast `o_p`, the cap `95 − 0.5·o_p`, "owner-active pools", and pins by rates (step 5); B's heartbeat rate and D's `u_now` are exactly its missing inputs; the controller is closed-loop and already in shadow with a report script | v2 is flag-off and its pin step is unbuilt; it cannot be the first fix; the 5-hour gate text needs a note |

Options A and D alone keep polling a meter that already shows the owner's use; they shorten the lag but do not say
*who* is spending or protect anything. C/E protect but do not react. B gives the reaction the owner asked for with no
CLI cost. F is where C, D and B belong long-term.

---

## 5. Recommendation: three stages, each with a runnable acceptance check

### Stage 0 — stop the bleeding in v21 (small, this week)

0a. **Per-account routed cap.** `tables/accounts.json`: `{"id": "a", "config_dir": …, "routed_cap_pct": 90}`
    (absent = no cap). `core.candidate_health` marks the candidate `ok False, why "owner reserve: week (all models)
    96% used ≥ routed cap 90%"` when the account's freshest general weekly window is at or above the cap. One place,
    so `choose_pinned`, the scored path and the static path all honour it. Not a hard-rule change (the outward floor,
    the band, the degraded rule are untouched) but it changes routing: [ESCALATE 1] for the values.
0b. **Continuous tie-break in the pin/static ranking.** `static_scarcity_rank` keeps its two classes but, inside a
    class, orders by headroom of the binding window (most room first), then configured order. Two demoted accounts
    no longer resolve to "A first". Shared with core's static path by design (one rule). [ESCALATE 4]
0c. **A failed probe never improves availability.** In `lane_scarcity`, when the last try failed but a good reading
    under 6 h exists, the *gates* (`refusing`/spent, the cap of 0a) keep that reading's figures; only the credits
    (expiring, underuse, capacity) drop as today. [ESCALATE 5]
0d. **Available today without code** (interim, [ESCALATE 7]): set `"reserve": true` on A. Effect: A is spared while
    B has the pinned model with room; A is used once B is spent. Blunt, and the opposite of equal usage, but it would
    have prevented all of §3.

Acceptance (all with `CORTADOS_HOME=$(mktemp -d)`): new unit tests from history fixtures — A 96 %/B 73 % → the pin
goes to B; A 69 %/B 40 % both ≥ 0.5 → B first; A at 99 % with a later failed try → still skipped; cap present →
`skipped` names it. A replay of `routes` 11-28 → 11-30 on a copy of the snapshot: pins to A after the cap = 0. Full
suite `python3 -B -m unittest discover -s tests -t .`; `.claude/skills/verify-router/SKILL.md` evidence block.

### Stage 1 — live per-account readings and the owner's rate (the "reactive" part)

1a. **Heartbeat `accounts` block** (sender `live_heartbeat.py`, config: a list of config dirs to scan, default
    `~/.claude`): per dir, from its `.claude.json`: `account` = sha256("cortados-account:" + `oauthAccount.accountUuid`)
    [:16] (never the uuid, email or path), `fetched_at` (`cachedUsageUtilization.fetchedAtMs`), `windows` =
    `[{kind: weekly_all|weekly_scoped|five_hour, pct, resets_at, scope display name}]`. The `orchestrator` block's
    session rows gain `account` (the tag of the dir they were read from) and a `1h` window (validator version bump;
    an older provider refuses the block and the sender retries without it, the existing `check_fit` pattern).
1b. **Provider merge.** The provider hashes the Air's `accounts.json` config dirs' own `accountUuid` the same way and
    maps tag → lane; no match → the block is ignored and logged once (fail closed). When a heartbeat reading is newer
    than the lane's PTY reading, `scarcity.current()` publishes it in the same `window_view` shape with
    `source: "claude usage cache via heartbeat <host>"` and the lane's `login`/`config_dir` stamps (identity proven by
    the uuid, which is stronger than the path the floor compares today). The PTY probe stays the baseline and the
    cross-check; the two never both write the same stamp. [ESCALATE 2, 3]
1c. **Owner rate and owner-active per account**, in `standard_usage.inputs`: `owner_pct_h[lane]` from successive
    heartbeat readings (Δ% minus routed $-eq/K over ≥ 30 min) with the session-token rate (1h window → $-eq/h ÷ K) as
    the immediate estimate; `owner_active[lane]` = a session on that account with `last_at` in the last 15 min.
1d. **Observability.** The `routes` row records the reading's age and source; the dashboard's accounts panel shows
    per account: used %, reading age, source, owner %/h, owner-active, cap. A one-line daily report of the
    distribution of reading age at decision time.

Acceptance: fake-heartbeat tests (identity mismatch ignored; newer reading replaces the PTY one; older does not;
malformed block → 400 naming the field; sender retries without it). On the hosts (owner-run): with a main session
open on A on the Pro, the live view shows A's `source` switch to the heartbeat within 60 s of the session refreshing
its cache; the daily report shows median reading age at decision < 2 min while the owner is active (today ~10 min,
hours after idle). The owner's cache refresh cadence is read off `fetched_at` deltas in the first week.

### Stage 2 — fold into scarcity v2 (no parallel mechanism)

- `o_p` takes the stage-1 rate when present (the Δused − ledger estimate stays as the fallback); `cap_of` =
  `max(routed_cap_pct floor, 95 − 0.5·o_p)` → the static cap becomes v2's hard floor, v2's dynamic cap does the rest;
  the §7 "owner-active" rule (no drain, no burn-up; rate at `cap − 10`) extends to **pins** on that account.
- `u_now` projection for the gates (option D) in `standard_usage.pools_from_reading`, from the short-window rate.
- v2 step 5 (pins by rates, `choose_pinned` drops `static_scarcity_rank`) replaces 0b.
- `docs/SCARCITY-V2.md` §2.3: note that the 5-hour gate has no Claude input today (vendor dropped the panel 2026-10-30);
  the gate stays for the day it returns.
- Turn the flag on after a 48 h shadow (`scripts/scarcity_v2_shadow_report.py`) shows pins to A under its cap and B
  and Codex converging.

Acceptance: the v2 tests plus: owner-active account gets no pin while B has the model; cap floor respected; shadow
report numbers; full suite; verify-router evidence.

### Stage 3 — backstop only if stage 1 leaves gaps

Adaptive PTY cadence (option A): 300 s while any Claude account is ≥ 80 % or its rate > 1 %/h, a 30-min timer while
idle. Only for sessions on hosts without a heartbeat. Measure the Air's CPU and file-descriptor headroom first.
[ESCALATE 9]

---

## 6. [ESCALATE] — owner decisions

1. **Cap values** (`routed_cap_pct`): A (the owner's account) 85–90 %? B (used by the owner sometimes) 95 %? Apply to
   scored S1 work as well as pins (recommended: both; one gate) or pins only?
2. **A second reading source.** The CLI's `cachedUsageUtilization` is the vendor's own figure written by the vendor's
   own CLI, read from a file instead of a screen, but it is an undocumented file and departs from the 2026-09-21 "one
   method: the PTY screen" ruling. Allow it (PTY stays the baseline and cross-check), or not?
3. **Account identity on the wire**: sha256 of `accountUuid`, 16 hex, per heartbeat; per-session account tags; a `1h`
   window. Nothing else about the account leaves the Pro.
4. **Tie-break change** in `static_scarcity_rank` (headroom inside a class): affects the pin path and core's static
   fallback path.
5. **Failed-probe asymmetry**: hold the gates on the last good reading (≤ 6 h) instead of today's neutral.
6. **`reserve_for_forest_interactive_pct: 30`** is dead: retire it from `budgets.json` and v2 §7, or implement it as
   the cap (then it means cap 70 %, far stricter than 1).
7. **Interim**: set `"reserve": true` on A today (no code), accepting that A then takes no routed Claude work until B is
   spent?
8. **Owner-active rule for pins**: no pins on an account the owner used in the last N min (15? v2 §7 uses 2 h for drain
   and burn-up).
9. **Adaptive PTY cadence** on the Air (stage 3): the CPU/process cost versus the gap it closes.
10. **Reserve on B too** (v2 §10 item 9): per-account caps (1) answer it; confirm the owner wants B capped at all.

---

## Appendix — evidence pointers

- History: `~/.cortados/scarcity-history.jsonl` (898 lines; per-day sample counts 11-28: 49, 11-29: 37, 11-30: 44);
  last `5-hour session` line for Claude 2026-10-30 18:32.
- Routes (snapshot, local time): per-hour lane counts and token sums; A pins 11-27 23:00 – 11-28 06:00 by band/model;
  A rows 11-29 12:00 – 11-30 14:00: 112, all band `pin`, `scarcity` column `null` (the pin path records no health);
  B pins' `skipped` from 09:32: `week (all models) 99.0% used, resets 2026-11-30 14:00`.
- Code: `scarcity.window_view` (0.8 floor, 1.0 spent), `scarcity.current` (lazy trigger), `scarcity.reading_freshness`
  / `lane_scarcity` (failed → None), `core._health_row` (None → ok), `core.static_scarcity_rank` + `routing.choose_pinned`
  (two bits + configured order), `provider/floor.py` (header-only floor, 1 h), `standard_usage.owner_direct_rates`,
  `scarcity_v2.cap_of`, `s1/outcome/quota.py DROPPABLE_GENERAL` (the vanished 5-hour panel), `live_heartbeat.py` /
  `provider/live.py` `_HB_KEYS` (fixed heartbeat keys), `orchestrator_usage.py` (no account identity).
- Config dirs: `~/.claude-acct{A,B}/.claude.json` → `oauthAccount.accountUuid`, `cachedUsageUtilization` (`fetchedAtMs`,
  `utilization.five_hour null`, `limits[]`, `seven_day_breakdown`); refreshed by the PTY probe (12:51:12/13 today) and
  not by a headless bridge child (A's file changed 13:01, `fetchedAtMs` unchanged). The CLI binary (2.1.333) refreshes
  the cache only when `Date.now() − fetchedAtMs` exceeds an internal TTL and something asks for utilization (the
  `/usage` screen, a startup prefetch, the usage indicator), and discards it when the stored `accountUuid` is not the
  logged-in account's: the cache is always the current login's figure, never a stale other account's.
