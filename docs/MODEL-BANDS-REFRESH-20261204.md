# Model bands refresh, 2026-12-04

The benchmark scores and bands were rebuilt from public data on 2026-12-04. The tables in use were the committed
seed, built 2026-11-24 from scores fetched 2026-10-13. The new tables are **not installed**: they were written to a
separate staging directory (`CORTADOS_ROUTER_GENERATED`, outside the checkout and outside `~/.cortados`). Read
the scale-safety follow-up below before installing. The original staging directory is unsafe with legacy runtime policy; the `band-refresh-20261204-safe` bundle also failed independent review. The candidate is now `band-refresh-20261204-safe2`; see [review remediation](MODEL-BANDS-REFRESH-REMEDIATION-20261204.md). It is not release-approved.

## What was run

```
export CORTADOS_ROUTER_GENERATED=<staging directory>
bin/refresh-inventory.sh                               # cursor + codex refreshed; agy not refreshed (below)
(cd tables/benchmarks && python3 -B fetch_benchmarks.py)
python3 -B tables/benchmarks/build_tiers.py > $CORTADOS_ROUTER_GENERATED/benchmarks/last-build.txt
```

The seed inventories `agy.txt` and `ollama.txt` were copied into the directory unchanged, so it is complete.

| Output (sha256, first 12) | |
|---|---|
| `model-scores.generated.json` | `77971fd01dfb` |
| `tiers.generated.json` | `72b0942d1bad` |
| `benchmarks/scores.csv` (12,341 rows) | `a45eff8797d4` |
| `tiers.prev.json`, `model-scores.prev.json` | copies of the seed (the "before") |

## Sources

| Source | Status 2026-12-04 | Rows |
|---|---|---|
| Epoch AI ECI CSV, `https://epoch.ai/data/eci_benchmarks.csv` (CC BY) | fetched | 3,003 + 147 carried |
| LMArena `lmarena-ai/leaderboard-dataset` (text, text style control, webdev, agent), Hugging Face | fetched | 427 / 427 / 163 / 77 |
| SWE-bench Verified leaderboard JSON | fetched | 180 |
| Aider polyglot leaderboard YAML | fetched | 138 |
| LiveBench `LiveBench/new-livebench` | **404**, the repository is gone. The public `livebench.github.io` tables stop at 2026-06-25, older than our copy | 1,540 carried from 2026-10-13 |
| Artificial Analysis API | **skipped**: no API key was available to this run | 6,239 carried from 2026-10-13 |

Epoch's ECI file no longer lists **HLE, SWE-Bench verified, DeepSWE, Lech Mazur Writing and ScienceQA**, which it
listed on 2026-10-13 (they are now only in Epoch's per-benchmark `benchmark_data.zip`). HLE, SWE-Bench verified,
DeepSWE and Lech Mazur Writing are use-case benchmarks in `tables/use-cases.json`.

**Carry-forward (new in `fetch_benchmarks.py`).** A source that fails, or a benchmark a working source stops listing,
keeps its previous rows **unchanged, with their own `date_fetched`** (2026-10-13 here), for up to 180 days. Before
this change, a failed source silently dropped every model it covered out of the fit: the first run today, without it,
lost all LiveBench and Artificial Analysis rows (4,415 rows instead of 12,341), which would have moved bands because
of outages, not evidence. No number was typed in by hand. Every row traces to a downloaded file.

No vendor claim was added. Every Gemini 4 model has third-party results (Epoch AI and LMArena), so none was needed.

## Gemini 4

All four families are scored from Epoch AI (17–23 benchmarks each, effort variants `_low` … `_xhigh`) and the four
LMArena boards. Argon also has 7 Artificial Analysis rows (2026-10-13, carried). A family's score is its **best
published configuration** (build_tiers rule 1), here mostly xhigh/high. The routed ids are Cursor `-high` and
Antigravity `-medium`, so the routed effort is at or below the scored one.

| Family (ids) | Band | Ceiling | general | code | ops | research | planning | writing | Benchmarks |
|---|---|---|---|---|---|---|---|---|---|
| gemini-4-neon (`gemini-4-neon-{low,medium,high,xhigh}`) | R4 | yes | 89.2 | 78.6 | 80.0 | 73.0 | 94.6 | 98.2 | 23: Epoch 19, LMArena 4 |
| gemini-4-carbon (`gemini-4-carbon-{low,medium,high}`) | R4 | yes | 81.5 | 77.9 | 76.6 | 70.9 | 88.7 | 96.1 | 23: Epoch 19, LMArena 4 |
| gemini-4-argon (`gemini-4-argon-{low,medium,high}`) | R4 | yes | 71.7 | 63.3 | 70.6 | 63.9 | 80.5 | 89.8 | 29: Epoch 23, LMArena 4, AA |
| gemini-4-hydrogen (`gemini-4-hydrogen-{low,medium,high,xhigh}`) | R4 | no | 67.5 | 63.4 | 63.0 | 63.3 | 76.1 | 71.7 | 21: Epoch 17, LMArena 4 |
| gemini-pro-orchestrator{,-neon,-argon} | unscored | | | | | | | | see "Unscored" |

Reach: Cursor (`other-models` pool) and Antigravity (`gemini` pool). Antigravity still carries no routed work
(`budgets.json` `ceiling_tokens.antigravity` = 0, #144), so in practice Gemini 4 routes through Cursor.
Neon, Carbon and Hydrogen have no price in our data (no AA key), so their route weight falls back to the general index.

## Band changes (old = seed 2026-11-24, new = this refresh)

Floors (θ): R2 1.425 → 1.224, R3 2.855 → 2.526, R4 3.683 → 3.315. All θ fell by about 0.3: more and stronger
models entered the per-benchmark min-max ranges. Bands are relative to the reference models, so the drop is not a
change by itself.

| Family | Old | New | Note |
|---|---|---|---|
| gemini-4-neon / -carbon / -argon / -hydrogen | – | R4 | new (above) |
| gpt-6-2-astra | – | R4 (ceiling) | new on Cursor; general 80.5 |
| gpt-6-2-sol | – | R4 (ceiling) | new on Cursor; general 71.1 |
| claude-sonnet-5-5 | R3 | **R4** | θ 3.324 against the R4 floor 3.315: by 0.009, inside the fit's noise; not a ceiling model |
| gpt-6-1-terra | – | R3 | new on Codex and Cursor |
| muse-wonder-1-0 | – | R3 | new on Cursor |
| deepseek-v4-1-flash | – | **R3** | new on Cursor (`deepseek-v41-flash-1017-*`, via alias); $0.525/1M |
| gemini-3-8-flash | R2 | **R3** | θ 2.589 against the R3 floor 2.526 |
| gpt-5-6-terra | R2 | **R3** | an **R2 reference**, now 0.007 above the R3 floor (the floor sits midway between the lowest R2 reference, Sonnet 5, and the lowest R3 one) |
| claude-opus-4-5 | unranked | R2 | Cursor's `claude-4.5-opus-*`, now joined to its benchmarks (alias) |
| claude-sonnet-4-5, claude-sonnet-4 | R1 (as `claude-4-5-sonnet`, `claude-4-sonnet`, 3–7 benchmarks) | R1 | the same Cursor ids, now on the full benchmark family |
| claude-sonnet-4-6, claude-opus-4-6 | R2 (Antigravity only) | R2 | now also reached through Cursor's `claude-4.6-*` ids (alias); the Antigravity routes are gone from agy's 1.5.16 list |
| gemini-3-6-flash, gemini-3-7-flash | R2 | – | Cursor no longer lists them |

Every other family kept its band. Indexes fell for all of them (see "Surprises" 1).

## What changes in routing (shadow, nothing changed)

Synthetic decisions through the real `core.resolve`, the same answers on the old and the new tables
(`CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off`, no usage readings, so no subscription split):

| Request (band, use case) | Old route | New route |
|---|---|---|
| R0 conversation (D 0) | cursor claude-haiku-5-5 ($0.2) | **codex gpt-6.1-sol** (face floor, Surprise 1) |
| R1 code (D 2) / R1 code (D 4) / R1 writing (D 3) | cursor claude-haiku-5-5 | **cursor deepseek-v41-flash-1017-high** |
| R2 code (D 7) | cursor muse-spark-1.3-high | cursor deepseek-v41-flash-1017-high |
| R2 planning (D 7) | claude claude-opus-5-5 | claude claude-opus-5-5 |
| R2 research (D 6) | cursor claude-haiku-5-5 | codex gpt-6.1-sol |
| R3 code (D 10) | claude claude-opus-5-5 | claude claude-opus-5-5 |
| R3 planning (D 11) | codex gpt-6-astra | **cursor gemini-4-neon-high** |
| outward ops (R3, D 6) | cursor claude-sonnet-5-5-high | codex gpt-6.1-sol |

Band candidate lists (`tiers.generated.json` `bands`): R4 default and planning now lead with Gemini 4 Neon (Cursor,
then Antigravity) and Carbon; R3 default gains gpt-6.1-terra, deepseek and Gemini 3.8 Flash; R2 loses
gpt-5.6-terra and Gemini 3.x Flash to R3 and is now led by Kimi K3, Opus 4.8, Grok 4.6 and GPT-5.4.

`core.py table` → `table v 27 ok` on both table sets. The verify-router script with S1 up, after the two scenario
updates below: old and new tables give the same result. Its one FAIL on both, the live-home check, came from a
service already running on the host changing its own state during the check (a first run on the old tables passed
it); no verification child wrote outside its throwaway home and no vendor CLI probe opened. The full suite was not
run (not part of this task's brief).
Two scenarios were updated because they pinned old data: the friendly pin `GPT 6.1` (now ambiguous, Codex added
gpt-6.1-terra; the check uses `GPT 6.1 Sol`) and the R4 code bar (hard-coded 78.5, now read from the tables: 73.2).

## Surprises

1. **The index scale moved, and two absolute knobs did not.** Index 100 is the best published model on that use case,
   reachable or not. The new top is **Claude Fable 5.2** (θ 5.07, 24 benchmarks), which we cannot route (below), so
   every index fell by about a quarter: Opus 5.5 general 99.8 → 76.0, Sonnet 5 52.8 → 39.6, Haiku 5.5 50.5 → 43.1.
   Required indexes are read from the same file's reference models, so they move with it. But:
   - `selection.interactive_min_general_index` = 50 (the face floor, "never below a Sonnet-class model") now
     excludes **Sonnet 5 itself (39.6)**, Haiku 5.5, GPT-5.6 Luna and GPT-6 Luna from face turns. In the shadow test
     a trivial chat moved from Haiku 5.5 ($0.2/1M) to gpt-6.1-sol ($4/1M).
   - `review_policy.minimum_general_index` = 50 and `comparable_index_gap` = 20 are on the same scale.
   - the price/weight scale against `scarcity_points` 30 and `expiring_soon_points` 250 is unchanged (weights are
     price-based), but a route with no price weighs its general index, which is now smaller.
   **Owner decision before installing** (not changed here): lower the face floor to the R2 reference (≈ 39.6 on these
   tables), or make the knob name a band reference instead of a number so a rescale cannot move it.
2. **A cheap model jumps a band.** DeepSeek V4.1 Flash ($0.525/1M, 48 benchmarks) is R3 and wins R1/R2 code and
   writing in the shadow test; Gemini 3.8 Flash moved R2 → R3. Both are by margin of the data, not by alias.
3. **An R2 reference left R2.** gpt-5.6-terra is 0.007 above the R3 floor. That makes R2's upper knot thin.
4. **Gemini 4 Neon is the strongest reachable model** on general, planning, writing and conversation, ahead of
   Opus 5.5 and GPT-6 Astra; its writing index rests on one writing benchmark (LMArena style control).
5. **Community nudges aged out.** `fold_sentiment.py` keeps the last 30 days of claims and the newest are from
   October, so all nudges (up to 8 points, e.g. Opus 5.5 code +4.5) are gone. That is the designed behaviour.
6. **A mapping bug, fixed.** The Antigravity route of a family is meant to be its `-medium` id. The filter knew only
   `-low`/`-high`, so `gemini-4-neon-xhigh` and `gemini-4-hydrogen-xhigh` (listed before `-medium`) became the routes,
   and for Gemini 3.8 Flash the dotted id hid the `-medium` check (route was `-high`). Now: `-medium` for all.

## Unscored, with the reason

| Id(s) | Reason |
|---|---|
| `composer-2.5`, `composer-2.5-fast` (Cursor) | No row in any fetched feed. Independent results exist but outside our data path: FrontierCode 25.6 % (Cognition, in Epoch's per-benchmark zip only) and the Artificial Analysis Coding Agent Index (needs the AA key). Cursor's own claims (Terminal-Bench 2.0 69.3 %, SWE-Bench Multilingual 79.8 %) were **not** added: they are vendor claims on harnesses no other feed of ours shares, and a benchmark needs 8 models on one scale. It would be scored once the Artificial Analysis source runs with its key. |
| `gemini-pro-orchestrator`, `-neon`, `-argon` (Antigravity) | A pairing, not a model: Gemini 4 Neon plans and Gemini 4 Hydrogen executes (Google Antigravity blog, 2026-11-18). No public benchmark of the pairing; not proxied, because the repository's only proxy rules are Cursor-branded Grok and local quantised models. |
| `claude-fable-5-2-*` (Cursor) | Scored in the fit (top, θ 5.07) but not routed: Cursor marks Fable ids NO ZDR (excluded by rule, unchanged). The claude lane's list in `build_tiers.reach()` names Fable 5.1, Opus 5.5, Opus 5, Sonnet 5 and Haiku 4.5 only; whether Claude Code's Fable 5.2, Sonnet 5.5 and Haiku 5.5 join it is an owner decision. |
| `codex-auto-review`, `gpt-reserve`, Cursor `auto`, `*-fast` | Not separate models (excluded by design; `-fast` is a price tier of the same model). |
| Ollama | `ollama.txt` was not refreshed (empty seed); the local variants (`qwen-27b`, `qwen-27b-think`) keep their proxy index from `local-models.json`. |

The Antigravity and Ollama inventories were not refreshed: the agy launch path refused (no agy binary configured
on the refresh host), so `agy.txt` is the committed 2026-11-24 list (agy 1.5.16). The check was not bypassed.

## Code and mapping changes (branch `feat-model-bands-refresh`)

- `tables/benchmarks/fetch_benchmarks.py`: carry-forward of failed sources and vanished benchmarks (dated, 180-day cap).
- `tables/benchmarks/build_tiers.py`: `family()` applies `tiering.family_aliases`; the Antigravity `-medium` rule
  covers `minimal/xhigh/max` and dotted ids.
- `tables/routing-table.json` v27: `tiering.family_aliases` (8 exact renames). No routing knob changed.
- `.claude/skills/verify-router/verify.py`: the two scenarios above read the tables instead of old constants.
- `tests/test_build_tiers.py`: aliases, Antigravity route choice, carry-forward.

The committed seed (`tables/*.generated.json`, `tables/benchmarks/scores.csv`) is **not** updated.

## Original install procedure — superseded

Do **not** use the original staging bundle or the old sequence below. It is retained as historical context; the final procedure in the scale-safety follow-up replaces it.

The router reads `generated_dir()`: `$CORTADOS_ROUTER_GENERATED`, else `~/.cortados/tables`, and hot-reloads by
mtime. A host without that directory reads the seed. On each host that should use the new tables:

```
SRC=<staging directory>
DST=$HOME/.cortados/tables            # or that host's CORTADOS_ROUTER_GENERATED
mkdir -p "$DST.new" && cp -R "$SRC"/. "$DST.new"/ && rm -f "$DST.new"/model-scores.prev.json
[ -e "$DST" ] && mv "$DST" "$DST.bak-$(date +%Y%m%d%H%M)"
mv "$DST.new" "$DST"
CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B cortados_router/core.py table
```

The original alias-only change allowed either deployment order. **That is no longer true:** the scale-safety runtime must be deployed and its long-running processes restarted before installing scale-aware tables.

**Rollback:** preserve the new directory by renaming it, then restore the backup directory. Do not delete the installed data. A seed stamped later than the installed JSON wins anyway (`paths.generated_table`).

## Proposed nightly refresh (not installed)

`bin/refresh-tiers.sh` writes straight into the directory the live router reads, and nothing ran it on this host
since 2026-11-24. Because a refresh can move bands (this one did, and an absolute knob broke), the proposal stages it:

`~/Library/LaunchAgents/com.cortados.band-refresh.plist` (not created), 03:17 nightly:

```
<key>ProgramArguments</key><array>
  <string>/bin/bash</string><string>-lc</string>
  <string>cd &lt;router checkout&gt; &amp;&amp; CORTADOS_ROUTER_GENERATED=&lt;nightly staging dir&gt; bin/refresh-tiers.sh
          &gt; &lt;nightly staging dir&gt;/run.log 2&gt;&amp;1</string>
</array>
<key>StartCalendarInterval</key><dict><key>Hour</key><integer>3</integer><key>Minute</key><integer>17</integer></dict>
```

It writes a staging directory only (plus the git-ignored `tables/benchmarks/raw/` downloads in the checkout);
`refresh-tiers.sh` already prints the band moves. Promotion stays a reviewed
copy (the install steps above). Prerequisites: the Artificial Analysis key, a LiveBench source (the old one is
gone), and the agy binary configured if agy.txt should refresh. Promotion could be automated later once the
absolute knobs are scale-free.


## Scale-safety follow-up (worker, 2026-12-04)

### Contract and choice

Acceptance: old catalog decisions remain identical; refreshed Sonnet 5 clears the face floor; a synthetic hello
uses the cheap ladder; focused tests pass. No hard-rule changes, no new dependency, no installed tables, no full
suite (explicit task scope). Independent task review found two issues (legacy mixed-price grouping and incomplete
metadata validation); both were fixed and rechecked. This is not full-suite/integration approval.

Use **Sonnet 5 policy units**, not a newly selected best reachable model. Best-reachable normalization would
still drift when Neon enters, differs by use case, and would not by itself preserve all old policy values.
`tiering.policy_index_anchor` pins Sonnet 5's eight seed indices (general 52.8). `index_scale.calibrate` emits
`policy_index_scale[u] = current unnudged Sonnet index[u] / pinned seed index[u]`. Thresholds and gaps are
converted into catalog units at their consumers; unpriced cost estimates are converted back into policy units.
The index display, fit, band references, ceilings, and local proxy comparisons stay in the catalog's native units.
This is a reference-family calibration, not a claim that the refresh is a uniform mathematical rescaling.

Missing metadata deliberately means factor 1 (old catalogs retain the validated numeric policies). Present
metadata must have finite positive factors for general and every declared use case; malformed/partial values
raise rather than silently becoming legacy. Missing or nonpositive build-anchor evidence refuses the build.
No arbitrary clamp to 100 is applied to policy weights: those are costs, not capability indices.

New general factor is 0.75, so the face and review floors are **37.5**, Sonnet 5 is **39.6**, and the general
20-point gaps become **15**. This preserves the old floor's 50/52.8 relation to Sonnet instead of raising the
legacy floor to Sonnet's exact score (which would have excluded old Haiku 5.5 at 50.5).

A second bug exposed by the new unpriced families: Muse Wonder's estimated weight was treated as the same
price class as priced Haiku, pruning the latter before cost selection. Scale-aware catalogs compare the
20-point proxy class only when **both** prices are unknown; priced pairs keep the existing 25% rule. Old
catalogs retain their original grouping too, so even skipped lists and alternatives remain identical.

### Complete fixed-number audit

| Rule / owner | Meaning | Affected by index-scale change? / disposition |
|---|---|---|
| `selection.interactive_min_general_index` 50; `core.resolve`, `provider.route_options.cloud_section` | Face quality floor, including R0; picker warning uses the same floor | Yes; multiply by general factor |
| `review_policy.minimum_general_index` 50; `reviews.plan` | Reviewer floor capped at author's general index | Yes; general factor |
| `review_policy.comparable_index_gap` 20 | Samantha's maximum use-case distance from author | Yes; use-case factor |
| `reviews.plan` distance bucket 5 | Capability ties before scarcity tie-break | Yes; use-case factor |
| `selection.same_price_band` 20; `core.resolve` | General-index proxy for equal price class when prices unavailable | Yes; general factor, separate unknown/known price classes for new catalogs |
| Unpriced `weight = general` | Proxy cost mixed with normalized price/burn and credit points | Yes; divide by general factor, not change credits |
| Community nudge max 8; `fold_sentiment.fold`, `build_tiers.index` | Bounded additive capability adjustment | Yes; multiply nudge by use-case factor before clipping; no current nudges survive the 30-day window |
| Index 0..100, `build_tiers.index`; empty best fallback 100 and R0 floor 0 in `core.required_index` | Display normalization bounds and empty/zero sentinels | No; these define native scale, not a model-class threshold |
| D knots 3/6/8/9/10 to R1/R2/R3/R4/best | S1 difficulty interpolation | No: D is not an index; knot values already come from same catalog references |
| Required index per band: lowest reference index; R4 max with R3; best available fallback | Hard-band capability floor and fail-up | No fixed capability numbers; unchanged |
| Tier midpoint floors; ceiling = lowest R4 reference ability | Generated band labels / frontier class | No fixed index threshold; recomputed in theta space, unchanged |
| Ceiling work D7 planning/research, D9 code; ceiling-underuse D8 and scarcity -0.3 | Frontier work and unused-pool preference | No: difficulty / scarcity units, not index points |
| Local proxy deductions (fractions), local >= required; route picks >= band reference | Local qualification and manual-pick escalation | No: multiplicative/current-catalog comparisons; unchanged |
| 25% priced-class tolerance and sticky 2x price ceiling | Price comparison, not ability | No |
| Scarcity 30, expiring credit 80, expiring-soon 250, capacity credit 20 | Normalized cost credits | No: price/burn scale remains 100; corrected unpriced fallback restores compatible units |
| Switch margin 3, sticky slack 15 | Cost stability, not model-index distance | No, same reason |
| Burn/price normalization 100; API weight cap 100 | Cost-unit reference/cap | No |
| Fit min 3 family benchmarks, min 8 models per benchmark, ridge 1.5, probability clip .02/.98 | Evidence sufficiency/regularization, not index comparisons | No; do not confuse these with model-class floors |

### Borderlines and evidence policy

Sonnet 5.5 at theta 3.324 crosses R4's 3.315 midpoint by 0.009; Terra 5.6 at 2.533 crosses R3's 2.526
by 0.007. These are valid outputs of the existing rule but **not evidence of a meaningful capability jump**.
Terra's being an R2 reference does not cap its band: the R2 reference is the *lowest* reference, and the
band boundary is the midpoint to the next lowest reference. Sonnet's R4 label does not give it frontier status:
its theta is below the R4 reference ability 3.586. Normal scored routing uses per-use-case indices, not these
labels; labels affect fallback candidate lists. Do not hand-pin either model back down.

No numerical hysteresis is introduced without an uncertainty estimate: a fixed theta epsilon would recreate
this task's scale problem. If stability is required, evaluate bootstrap/leave-one-source-out uncertainty and
reference-relative hysteresis across refreshes. The existing 3-benchmark floor and shrinkage already apply;
raising a global minimum to fix these two well-covered models would not address near-boundary noise.
The concrete evidence risk is Neon writing resting on one writing benchmark: consider a general per-use-case
confidence gate with a specified fallback, not a one-model exception. That policy needs a separately tracked
owner decision; no new margin/minimum is silently installed here.

DeepSeek V4.1 Flash has **48 total benchmarks**, **8 code / 5 writing** (general 50.1, code 63.0, writing 54.8),
not a thin single-benchmark promotion. At $0.525/1M blended it is a reasonable eligible R1/R2 code/writing choice
under the current quality/cost rules; best-published effort scoring still does not prove the routed high effort
matches max-effort results. It routes as **cursor-cli / deepseek-v41-flash-1017-high**, Cursor **other-models**,
spending the Cursor included allowance (shared vendor pool), not a separate DeepSeek subscription or API grant.
Cursor's unknown measured month uses its configured $20 included-month sizing prior. No allowance increase or
pay-as-you-go enablement is part of this change. Antigravity remains zero-capacity. The provider defaults to
Claude/Codex; Cursor additionally needs its vendor-lane `auto` enablement and request eligibility. Thus an all-lane
core shadow is not a prediction that the default provider will suddenly send work to DeepSeek.

The staged Cursor inventory does not mark DeepSeek NO ZDR; Fable remains explicitly excluded. Our route has
no DeepSeek-specific privacy exception. [Cursor's data-use policy](https://cursor.com/data-use), checked
2026-12-04, says Privacy Mode prevents Cursor training and has ZDR provider agreements, with abuse-investigation
exceptions and explicit opt-in for non-ZDR models. It does **not** identify DeepSeek's specific hosting chain.
Therefore no different retention rule is evidenced for this route, but we cannot certify identical downstream
hosting or jurisdiction. This is Cursor cloud, not a direct DeepSeek API call; verify Privacy Mode and the current
provider/subprocessor terms before sensitive use. This change does not alter sensitive routing or enable a lane.

### Reproducible synthetic comparison

`tests.band_shadow` uses the real resolve/cost path, no scorer/model calls, no real request text, no cached usage,
no learned pool sizes, and isolated machine config. Seven use cases x five requested bands x two unit kinds x six
context/parallelism/parts variants = **420 decisions per lane regime**. Hard rules remain active, so actual bands
are R0 56, R1 56, R2 140, R3 84, R4 84. A second run restricts routes to native Claude/Codex (840 paired decisions
total). Loading baseline core from `99925ae` against the *old* tables yields **0/840 full decision differences**,
including chosen, alternatives, skipped and rules. This is bounded synthetic evidence, not a claim about all inputs.

```sh
git show 99925ae:cortados_router/core.py > /tmp/band-refresh-baseline-core.py
CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m tests.band_shadow \
  --baseline-core /tmp/band-refresh-baseline-core.py \
  --new-scores "$HOME/CortadOS/band-refresh-20261204-safe/model-scores.generated.json"
# repeat with --native-only
```

| All-lane model (lane) | Old count | New count |
|---|---:|---:|
| Opus 5.5 (Claude) | 84 | 24 |
| GPT-5.6 Luna (Codex) | 12 | 4 |
| GPT-6 Astra (Codex) | 48 | 0 |
| GPT-6 Luna (Codex) | 4 | 0 |
| GPT-6.1 Sol (Codex) | 24 | 0 |
| Haiku 5.5 (Cursor) | 148 | 136 |
| Gemini 3 Flash (Cursor) | 10 | 0 |
| Gemini 3.8 Flash (Cursor) | 36 | 24 |
| Muse Spark 1.3 (Cursor) | 54 | 12 |
| DeepSeek V4.1 Flash (Cursor) | 0 | 88 |
| Gemini 4 Argon (Cursor) | 0 | 72 |
| Gemini 4 Neon (Cursor) | 0 | 60 |

**Historical no-usage synthetic experiment, NOT a prediction of live lane shares.** With no readings the standardized-capacity split cannot operate. Counts divided by 420 give model share. In that artificial fallback-only experiment: Cursor **59.05% -> 93.33%**, Codex **20.95% -> 0.95%**,
Claude **20.00% -> 5.71%**. At 3,000 input + 1,000 output tokens per decision (matching blended 3:1 prices),
old list-price-equivalent cost is **$7.7482**. New known-price subtotal is **$2.4608 for 360 calls**, plus
**60 unpriced Neon calls**: total **$2.4608 + 0.24 x Neon's blended $/1M**. Do not claim a percentage saving or
impute zero cost to Neon. These are list-price equivalents, not incremental subscription bills.

| Native-only model | Old count | New count |
|---|---:|---:|
| Fable 5.1 (Claude) | 12 | 12 |
| Opus 5.5 (Claude) | 84 | 120 |
| GPT-5.6 Luna (Codex) | 76 | 8 |
| GPT-6 Astra (Codex) | 60 | 48 |
| GPT-6 Luna (Codex) | 60 | 60 |
| GPT-6.1 Sol (Codex) | 128 | 172 |

Native-only lane shares: Codex **77.14% -> 68.57%**, Claude **22.86% -> 31.43%**. All 420 prices known;
list-price-equivalent **$10.6808 -> $11.4544 (+7.24%)**. The refresh changes relative capability and removes aged
nudges, not only normalization; restoring units does not promise identical new-catalog routes or cheaper totals.

### Previous installation procedure (superseded by review remediation; not executed)

1. Deploy this branch's runtime **first**, restart long-running router/provider processes under normal operator
   control, and run the full regression/integration gate before promotion (not run in this worker's scoped task).
2. Use the rebuilt sibling bundle `$HOME/CortadOS/band-refresh-20261204-safe`, not the original staging bundle.
   It contains scale metadata; committed seeds are unchanged. Rebuilding is offline:
   `CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off CORTADOS_ROUTER_GENERATED=<safe-stage> python3 -B tables/benchmarks/build_tiers.py`.
   Keep scores.csv and inventories together; do not mix a newly scaled cloud file with old local proxy entries.
3. Before promotion run the focused command/evidence below, the shadow comparison, and verify-router with
   `CORTADOS_ROUTER_GENERATED=<safe-stage>`. Check the artifact hashes below. No lane switches are changed.
4. On each host, with explicit operator approval, copy into a *new, unique sibling* of its generated directory;
   validate there using a throwaway home, preserve the old directory as a timestamped backup, then rename the
   prepared directory into place. Example (these are deployment instructions, not commands run by this task):

```sh
SRC="$HOME/CortadOS/band-refresh-20261204-safe"
DST="$HOME/.cortados/tables"   # use that host's actual CORTADOS_ROUTER_GENERATED if set
STAMP=$(date +%Y%m%d%H%M%S)
NEXT="$DST.new-$STAMP"
mkdir "$NEXT" && cp -R "$SRC"/. "$NEXT"/
CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off CORTADOS_ROUTER_GENERATED="$NEXT" \
  python3 -B cortados_router/core.py table
# Proceed only when validation and the pre-promotion gates passed.
if [ -e "$DST" ]; then mv "$DST" "$DST.bak-$STAMP"; fi
mv "$NEXT" "$DST"
```

The two renames are not a filesystem transaction; between them readers may see the committed seed. That is
safe for this runtime (legacy identity path), but coordinate the short cutover. Roll back by renaming the new
installed directory aside and moving the saved backup back, without deleting evidence. If rolling back runtime
code too, restore old tables **first**: old code cannot interpret policy_index_scale.

Safe-stage SHA256 (timestamps mean a subsequent rebuild changes JSON hashes):
- model-scores.generated.json: `78cc9b8814a7eaa40e0c366e771b331178f68cc2379c8a899284336cca7a9997`
- tiers.generated.json: `052efb2e1f6e5497ee0ff105ceccb9e0dc0be39b1137aae0e8f2c1c1aaefb3d6`
- benchmarks/scores.csv: `a45eff8797d4a059800edc9a36f3ad8a7e01a3fc050605b05d36978cd6a4e2c7`

### Verification evidence

```text
CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest \
  tests.test_index_scale tests.test_router tests.test_build_tiers tests.test_generated_tables \
  tests.test_provider_local_index tests.test_router_reviews tests.test_route_pick \
  tests.test_route_pick_views tests.test_route_options tests.test_verify_router
Ran 278 tests; OK (0 skipped).
Full suite: NOT RUN, explicitly excluded by this task.
Shadow: 420 all-lane + 420 native-only paired decisions; old-catalog full-object differences 0/840.
Regression-first: rescaled-face test failed before consumer integration, then passed.
```


Entrypoint evidence (safe staged tables, system Python 3.9.6, S1 /health 200):
```text
CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off \
  CORTADOS_ROUTER_GENERATED=$HOME/CortadOS/band-refresh-20261204-safe \
  python3 -B .claude/skills/verify-router/verify.py
PASS table v 27 ok
PASS synthetic hello -> cursor/claude-haiku-5-5-thinking-high, $0.2/1M
PASS all routing/hard-rule/local/API scenarios
PASS no child wrote outside throwaway CORTADOS_HOME (0/20 homes)
PASS no vendor CLI probe opened (20 homes checked)
FAIL live ~/.cortados untouched: scarcity-history.jsonl, scarcity.json changed during first run;
     scarcity.json changed during second run.
overall: FAIL on both runs; NOT an all-green verification verdict.
```
This repeats the concurrent-live-state limitation observed earlier in this document. The checker cannot attribute
those live service changes; do not waive it or claim proof of an untouched live home. No verification child used
the live state directory or opened vendor probes. Promotion remains blocked on a clean verification/integration
run under operator-controlled conditions. The worker did not stop services or alter the checker to hide the failure.
