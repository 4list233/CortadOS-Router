# Manual usage resets

Owner request, 2026-12-02: spend Claude A/B and Codex more aggressively before
their manual-reset credits expire. This is capacity for pacing, **not permission
to overflow a vendor meter**. The owner performs resets; the router never does.

## Configuration

The canonical live file is `tables/manual-resets.json` in `paths.tables_dir()`
(the same live tables directory as accounts.json). It is re-read on every
decision and usage/live view; it is not a generated table. No account login or
vendor executable is opened. An absent file preserves existing behavior.

Keys are the existing unit-cost identities, `lane:pool`: `claude:all`,
`claude#b:all`, `codex:all`, or an independently configured sub-pool such as
`claude#b:fable`. Account lane keys must match accounts.json; do not reorder or
reassign accounts while a reset grant is active. A sub-pool does not inherit a
main pool's manual credits. The unchanged general-window gate still constrains
every sub-pool drawing on it.

Each value has:

* `manual_resets`: nonnegative integer, the **initial available count for this
  expiry**, not a mutable remaining count. Leave it unchanged after a reset.
* `manual_resets_until`: timezone-aware ISO timestamp (UTC recommended; numeric
  epoch seconds also accepted), the end of this pool's current weekly window.

Malformed/missing settings grant no capacity. At expiry credits stop contributing
even without a new vendor reading. A later window is not credited by old config.
Five-hour windows are never enlarged. Set a new expiry/count to authorize another
window; do not edit the consumption record to replenish credits.

## Math and admission

With `r` unconsumed credits, the effective pool size is
`K_effective = K_vendor * (1 + r)`; standardized use is
`used_effective = used_vendor / (1 + r)`. This is the **remaining** enlarged
budget, not cumulative lifetime use: once a manual reset is observed, both the
vendor meter and the number of remaining credits fall. The last credit consumed
restores normal one-window math.

The static pace tie-break, scarcity window score, v2 shadow/controller and
cost/burn terms use these effective units. Direct-use forecasts and measured
burn are divided by the same factor; fixed dollar demand is not. The v2 flag
stays off unless separately enabled. Raw `used_pct` and `headroom_pct` remain
unchanged everywhere; raw telemetry and learned vendor unit costs are never
rewritten as effective samples.

At **95% raw use** a configured pool is unavailable, including after its last
credit is consumed (until the configured expiry). It is never routed through
its enlarged capacity past that stop line. If credit remains, its scarcity/
route skip reason and usage/live window say **`reset available: owner action`**.
The dashboard displays this fixed sentence. Failed/held readings never invent
new headroom. Normal provider quota/admission rules remain authoritative.

## Observed consumption and durable state

`manual_resets.observe` is called only by `scarcity._write_cache`, inside the
existing thread + flock write lock. Its projection state is embedded in each
lane of scarcity.json, saved with the reading by the existing atomic replace.
No second ledger, config write, request-side decrement, or vendor action exists.

A fresh, increasing sample reaching >=95% arms a credit. A later non-stale,
successful sample at <=10%, with the **same window name, reset epoch, pool and
login config_dir**, consumes exactly one credit and disarms it. Intermediate
readings retain the arm. Repeated samples, error/skip/stale readings, a changed
login, a natural reset (new epoch), and no reading never decrement. Installing
config after a full cached reading may use that real reading as the arm.
The 10% bound is the conservative interpretation of “near 0”: a larger drop or
a missed full reading does not prove a reset and needs operator investigation.
State retains consumed count, arm, sample time, expiry, reset epoch and login
identity. Same-expiry policy reloads and restarts preserve consumption. Do not
delete this state while a grant is active: missing history cannot prove that a
credit was already used. Configure reset grants before using them.

## Air change to apply — DRAFT ONLY, not applied

Create/merge the following object into the Air's live
`tables/manual-resets.json` after deployment; do not replace accounts.json:

```json
{
  "claude:all": {
    "manual_resets": 1,
    "manual_resets_until": "2026-12-07T19:00:00Z"
  },
  "claude#b:all": {
    "manual_resets": 1,
    "manual_resets_until": "2026-12-09T12:00:00Z"
  },
  "codex:all": {
    "manual_resets": 2,
    "manual_resets_until": "2026-12-09T04:47:00Z"
  }
}
```

These exact times came from a **read-only** inspection of ~/.cortados/scarcity.json
on the execution host, 2026-12-02. Its Codex reading says **December 9, 04:47 UTC**,
not the approximate December 8 in the brief. Re-check current weekly epochs and
account lane identities on the Air immediately before applying. Only general
weekly pools are authorized by this snippet; no independent Fable credit is
assumed. Nothing in this task applies live configuration.

## Ownership, reuse and checks

* New canonical owner: `cortados_router/manual_resets.py` — policy validation,
  consumption transition, read-only projection and capacity factor.
* Extended owners: scarcity's locked cache publication and routing roll;
  core's static rank / pool burn / expiry loss; standard_usage's standardized
  pool records; usage's allowlisted window metadata; live's subscriptions
  adapter and existing dashboard text rows. Hard rules in core.resolve unchanged.
* Search found existing pacing in `scarcity.window_view`, unit-cost size in
  `core._pool_size` and `standard_usage.pool_size`, and persistence in
  `scarcity._write_cache`; these are extended, not duplicated. Vendor reads,
  raw quota admission, generated score tables and dependencies are unchanged.
* Focused regression: `python3 -B -m unittest tests.test_manual_resets`.
  Full regression uses the repository's isolated-home discovery command.
