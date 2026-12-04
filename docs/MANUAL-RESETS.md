# Manual usage resets

Owner request, 2026-12-02; amended during implementation: spend the held reset
credits this week. **While a reset remains, run to 100%, not 95%.** The owner
performs the reset. The router never triggers a vendor reset.

**Verification pending:** focused tests pass; full regression is BLOCKED by
shared-host suite overload and a stop-gate timeout. Do not deploy this candidate
without serialized full regression and an independent review.

## Canonical live configuration

`tables/manual-resets.json` in `paths.tables_dir()` (the same live tables
directory as accounts.json), re-read per decision and usage/live view.
It is not a generated table or login configuration. Absence preserves old behavior.
Keys use existing unit-cost identities `lane:pool`: `claude:all`,
`claude#b:all`, `codex:all`, or an explicitly authorized independent sub-pool.

* `manual_resets`: nonnegative integer, initial available count for this expiry.
  **Do not decrement this config after a reset**; consumption is persisted separately.
* `manual_resets_until`: timezone-aware ISO timestamp (UTC recommended), or epoch
  seconds, equal to the current weekly window end.

Missing/invalid policy grants no capacity. Expiry is enforced without requiring a
new reading; an old policy cannot credit the next weekly window. An entry that is
invalid, expired, or dated for another window (its date more than a minute before, or
an hour after, this window's end) gives no credit, and the usage view, live view and
dashboard say why (`manual_reset_note`, "reset credit ignored: …"). The note is display
only: no admission or routing code reads it. Not detected: a reset used before the meter
was seen at 100% (see "Consumption"), so never list an account whose reset is used. Keep account
lane identities stable during a grant; a changed config_dir invalidates old state.
A separate long sub-pool does not inherit a main pool's reset entitlement.
Short general windows use the corresponding long pool's remaining credit for
the owner's 100% override; they do not consume a second reset independently.

## Effective capacity versus vendor admission

For r unconsumed resets, `K_effective = K_vendor * (1 + r)` and
`used_effective = used_vendor / (1 + r)`. This is the remaining enlarged budget,
not cumulative lifetime use. Static scarcity/pace, v2, expiry-loss and cost/burn
terms share those effective units. Direct-use forecasts and measured burn are
scaled too; fixed dollar demand is not. The v2 flag remains off by default.

Raw `used_pct` and `headroom_pct` are never replaced. With credit left:
* Raw admission stops at **100%**, not at 95% or the old 99% spent shortcut.
* v2's cap is 100%, including its otherwise conservative weak-size penalty.
* The 5-hour gate is 100%; its near-full scarcity is paced against reset capacity.
* Client headroom floors, conservative in-flight reservations, projected quota
  stops and the last-hour reserve do not withhold the last 5%.
* Identity, freshness, missing-reading and independent-pool checks still apply.
* With the **weekly** meter at 100%, or a vendor quota rejection attributed to that
  weekly window, usage/live/dashboard and route skips say
  **`reset available: owner action`**. A 5-hour window waits for its own reset and
  never prompts.
* Credit needs a current meter. A failed, held, display-stale, carried-forward or
  future-dated reading gets none and keeps its ordinary 99% hold.

After the last credit is consumed, each existing stop/floor resumes unchanged.
At expiry, the grant ceases affecting all doors.

## Consumption and durable state

`manual_resets.observe` runs only inside scarcity._write_cache's existing
thread + flock write lock. The lane's `manual_reset_state` is atomically saved
with raw readings in scarcity.json; config is never rewritten.

An increasing successful, non-stale sample at 100% arms a credit; a later <=10%
sample consumes one and disarms it, only with the same long window, reset epoch,
pool and config_dir. A real vendor quota rejection also proves the full state.
Intermediate readings keep the arm. Duplicate/error/skipped/stale samples,
natural reset epochs, changed logins and no reading never consume a credit.
A real full cached reading can seed the arm if config was installed afterward.

“Near zero” is conservatively <=10%; a larger drop or missed full observation
does not prove a reset. Consumption survives same-expiry reloads and restart.
Do not delete consumption state during a grant: missing history cannot prove
past use. New expiry/count authorizes a new grant, not edits to the state ledger.

Vendor rejections are persisted as `vendor_exhausted` using compare-and-set on
the observed sample timestamp under that same lock, **without inventing a new
usage reading**. A successful fresh vendor sample replaces the rejection; a failed
or skipped probe republishing the same sample keeps it.

The vendor names no window, so the record is `{"blocked": [...], "window": key|null}`
(`attribute_refusal`): `window` is set only when, on a current reading where every
window the model draws on is readable, exactly one is at 95% or more and it is at
99% or more. Otherwise every window the model draws on is blocked, nobody is prompted
and no credit is armed. A block ends at that window's own reset. Only a near-zero
sample after a rejection attributed to the same weekly window consumes the credit.

## Conversation migration

`provider/quota_move.py` handles a structured Codex `usageLimitExceeded` or
Claude rate-limit error on a reset-eligible pool. Assistant prose alone cannot
trigger it. The failed turn has emitted no tools to the client; the backend has
no local built-ins. Its historical client results are replayed as transcript
text, not executed again.

Exactly one reroute/retry runs under the existing request deadline, preserving
pin/model exclusions, pick/window, stored quota floor and child identity policy.
`core.candidate_health` reports the exhausted lane unavailable for that retry's own
routing (`manual_resets.without_lanes`, in memory), so it is not reselected even when a
newer sample won the compare-and-set and the rejection was not stored (`mark` returns
False; no owner prompt then). Replacement is bound
only after an answer exists, with its turn lock held through history publication.
Both Messages and Responses, JSON and SSE, continue without a terminal error
when another permitted subscription route succeeds. No eligible fallback yields
a retryable unavailable answer, not a tombstone. Local/API/vendor fallback lanes
are not implemented by this bridge move; restrictive pins are never widened.

## Configuration guidance — no live policy included

Only configure credits that the owner confirms are still unused. Set
`manual_resets_until` to that pool's current weekly window end; do not reuse a
previous window's entry. A reset that restarts the week moves that end and makes
an old entry count for nothing, with a display-only explanation.

Format only, with made-up values (the date is a placeholder, not a real window end):

```json
{"codex:all": {"manual_resets": 1, "manual_resets_until": "2099-01-01T00:00:00Z"}}
```

Re-check the weekly epoch and lane identity before applying any policy. No
independent Fable reset entitlement is assumed. Live reset counts, account
identities and window timestamps are deliberately not published here.
No live file was changed by this task.

## Ownership and checks

New owner: `manual_resets.py` validates policy, tracks observed consumption,
projects capacity and defines shared spent/stop rules. Existing window math,
unit-cost learning and cache locking are extended, not duplicated.
Extended doors: scarcity roll/hold, reading_state, core static rank and cost,
standard_usage, scarcity_v2, provider/floor, S1 outcome/quota, resource readings.
Usage's allowlist, live adapter and existing dashboard text expose fixed metadata.
Provider bridge classifies structured exhaustion; quota_move owns the bounded
replacement; server retains wire, concurrency and history ownership.

No core.resolve hard rule or runtime dependency changed.
Focused tests: `tests.test_manual_resets`, `tests.test_manual_reset_full`,
`tests.test_manual_reset_quota`; broader evidence is in
`handback-manual-resets.md`. Full suite is still required.
