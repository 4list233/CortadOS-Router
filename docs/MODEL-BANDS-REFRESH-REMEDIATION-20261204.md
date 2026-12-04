# Model-band refresh: independent-review remediation

Worker task `t20261204111926-39038bbb`, base `e574f9e`, 2026-12-04.

**Candidate only; not installed or release-approved.** This supersedes the Sonnet-only calibration and install recommendation in [the original report](MODEL-BANDS-REFRESH-20261204.md). Scope: regression-first tests, focused/adjacent tests and copied-state replay. Independent task review, full-suite and release verification remain separate gates.

## Changes per finding

1. **Measurable frontier / unpriced sole route.** With `standard_usage_split` enabled, unpriced cloud candidates are ineligible even in fallback or sole-candidate paths. Local routes are exempt. The best knot is recomputed from allowed, available, intact-input-fitting, host-admitted routes with positive measurable remaining request capacity: the same pool keys, size eligibility, price, cost factor, horizon, stop line and tighter sub-pool as the split. No measurable route or a read failure retains the catalog requirement/fallback, but cannot revive an unpriced cloud route. Split-off behavior is unchanged. Bands, outward/blast-radius rules, degraded-scorer policy and pins are unchanged. Allocation remains proportional to standardized remaining requests/hour (maximum room without a conversation key), never raw percent used.

   **Published Gemini prices:** `tables/benchmarks/published-prices.json` records Google's [Standard paid-tier rates](https://aistudio.google.com/docs/pricing), checked 2026-12-04. Input/output including thinking, USD/million: Neon **3/15**, Carbon **4/20**, Argon **4/20**, Hydrogen **1.5/7.5**. Existing 3:1 blended accounting gives **6, 8, 8, 3**. Reviewed primary-source rates override carried AA prices; generated rows retain URL/check date. No Batch/Flex/cache discount or invented price. These are list-price equivalents, not a claim about Cursor billing. Google says Argon redirects to Carbon at Carbon rates effective 2026-12-15.

2. **Face-floor status quo, not a Luna exception.** Pin every seed family's general index (2026-11-24). At configured floor F, use the smaller of calibrated F and the weakest current general index among still-scored families whose seed general index was >= F. Every still-present legacy-admitted family stays admitted, regardless of vendor; absent families are not resurrected. New families clear the same floor. Result: **36.7**, derived from the whole cohort, not typed as a knob. Both resolve and the picker use `index_scale.face_floor`. Other policies retain ensemble scaling.

3. **Ensemble and explicit refusal.** Factors are the median current/seed index ratio across all eight band-reference families: Haiku 4.5, Sonnet 5, Terra 5.6, Opus 5, Sol 5.6, Sol 6.1, Fable 5.1, Astra 6. General factor: **0.7585175038**. Every family/use-case pair is required and finite/positive. Missing Sonnet or use-case evidence returns a descriptive `policy calibration refused` error before either output is written; a test verifies both previous files byte-for-byte. The single-anchor API remains for compatibility/tests, not this build. Median calibration prevents one changed anchor dominating every floor. **Correlated source loss can still move the fit:** the April 2027 carry-forward expiry requires replay/review before promotion, not automatic installation. Missing band-reference evidence blocks publication.

4. **Documentation and traceability.** The old 59%→93% Cursor result is explicitly labeled a no-usage fallback-only synthetic experiment, not a live prediction. DeepSeek's alias joins LMArena **20260910 (Max)** to Cursor **1017-high**: both snapshot and effort differ under the existing family rule. SWE-bench's stored `model_display` (“DeepSeek V3.2”) omits the `name` effort (“DeepSeek V3.2 (high)”). Neither is evidence of equal-effort/equal-snapshot performance. Policy knobs remain strict finite JSON numbers; numeric strings are invalid.

## Copied-state replay

The reviewer's scripts/state were copied to a fresh scratch directory. Refresh off; no request text. All variants use identical copied accounts/resources/endpoints/vendor switches, usage/ledger state, 5,067 shapes, avoid lists and tool availability. Clock fixed at **2026-12-04 15:46:38.573337 UTC**, the review baseline output time, to prevent sequential-run aging. The copied script reads the actual `hard_rules` result key for provider avoid-list relaxation. A is the reviewer's old code/old tables; B current code/old tables; C current code/safe2. No stickiness, live cooldown or API selection is simulated.

| Lane | Old | Repaired | Change |
|---|---:|---:|---:|
| Codex | 3,116 / 61.496% | 3,023 / 59.661% | -1.835 pp |
| Claude, both accounts | 1,941 / 38.307% | 2,022 / 39.905% | +1.598 pp |
| Cursor | 10 / 0.197% | 22 / 0.434% | +0.237 pp |

All picks priced; no live-shaped lane moves 10 points. At a common 51,000 tokens with 3:1 blended rates, price-equivalent totals: **$1,474.8435 → $1,546.77135 (+4.88%)**. This fixed-token illustration is not the reviewer's cache-weighted estimate or a bill.

### Intentional old-table exceptions, fix 1 only

- Live-shaped: **3/5,067** result objects differ; zero aggregate lane-share change. At zero-based offsets 215, 489, 493, D=10 code with recorded avoid lists now accepts available Fable 5.1 (index 84), instead of demanding catalog-best 100 then relaxing avoidance back to Opus 5.5.
- Stress, 91%: **0/1,680** result-object differences.
- Stress, 99%: **60/1,680** differences, all D=10 writing, spent Cursor Gemini 3.8 Flash → Claude Fable 5.1. This closes the review's old-table sole-route flaw.
- The secondary-source test fixture now explicitly prices its synthetic models; native-first assertions are unchanged. The unpriced-pruning test now expects the priced route with the capacity split on, intentionally retiring its unsafe fallback expectation.

### Stress replay: 1,680 shapes per row

| Cursor other-models used | Claude | Codex | Cursor | Unpriced Cursor picks |
|---|---:|---:|---:|---:|
| 50% | 562 | 709 | 409 | 0 |
| 91% | 575 | 736 | 369 | 0 |
| 95% | 577 | 739 | 364 | 0 |
| 99% | 743 | 937 | 0 | 0 |

At 99%, **zero Cursor picks of any price**. At 91%, Cursor goes from old 68/1,680 (4.05%) to 369/1,680 (21.96%), **+17.92 pp**. This synthetic hard-work shift is **not capacity-caused**: now-priced Neon is the strongest eligible route for several hard tool-less use cases, and the highest-knot policy demands that quality. Thus the 10-point acceptance limit passes for real-decision replay but **fails if intended for every synthetic stress mix too**. This is disclosed, not relabeled as capacity balancing. A broader limit needs an owner decision on the hardest quality bar; no fabricated price or raw-percent workaround was used.

## Every Gemini family in safe2

| Family | Band |
|---|---|
| Gemini 4 Neon | R4 |
| Gemini 4 Carbon | R4 |
| Gemini 4 Argon | R4 |
| Gemini 4 Hydrogen | R4 |
| Gemini 3.8 Flash | R3 |
| Gemini 3.1 Pro | R2 |
| Gemini 3.5 Flash | R2 |
| Gemini 3 Flash | R2 |
| Gemini Pro Orchestrator / Orchestrator Neon / Orchestrator Argon | Unranked: pairings without public pairing benchmarks |

Gemini 4 routes remain Cursor high / Antigravity medium, scored from public benchmarks, not prices. Older 3.6/3.7 Flash are no longer inventoried. Antigravity remains off; no lane switches changed.

## Artifacts and verification

Candidate: `$HOME/CortadOS/band-refresh-20261204-safe2`. Original safe directory unchanged. Complete hashes in candidate `SHA256SUMS`; primary hashes:

- `model-scores.generated.json`: `28c7c8afdec51770cc2eb368447049f450f1f658032d16db2eb6dbc3156b0ac9`
- `tiers.generated.json`: `692045f4998bd915873acd682bc0cc6d57cd91b0b569fcec6e7e1b565c41809f`
- `benchmarks/scores.csv`: `a45eff8797d4a059800edc9a36f3ad8a7e01a3fc050605b05d36978cd6a4e2c7`

Regression-first: 1 failure + 4 errors on initial safety/anchor tests; sourced-price test separately failed with missing Neon before adding the source file. Subsequent failures caught an unstaged build fixture dependency and two test fixtures; all are retained in scratch logs, not hidden.

Verification command (all with throwaway home, vendor lanes `/nonexistent`, refresh off):

```sh
CORTADOS_HOME=$(mktemp -d) CORTADOS_VENDOR_LANES_CONFIG=/nonexistent CORTADOS_SCARCITY_REFRESH=off \
 python3 -B -m unittest tests.test_band_refresh_safety tests.test_index_scale tests.test_build_tiers \
 tests.test_generated_tables tests.test_route_options tests.test_router_reviews tests.test_provider_local_index \
 tests.test_router tests.test_standard_usage_live tests.test_standard_usage_r2 tests.test_routing_fixes \
 tests.test_routing_underuse_143 tests.test_api_pacing
```

Final focused + adjacent run: **330 tests, OK, 0 skipped** (101.450 s). Requested six modules plus safety regressions account for 142; adjacent routing/capacity modules add 188.

Full suite: **NOT RUN**, expressly prohibited in this worker brief. Post-full-suite verify-router: **BLOCKED**, deferred to the release task; no all-green release claim. `core.py table` on both seed and safe2: `table v 27 ok`. Separate-task review remains pending. No live-state writes, vendor CLI probes, installation, restarts or issue edits.

Deploy code before tables only after independent review, the full-suite and release verification pass. Preserve the old directory for rollback; restore old tables before rolling back code. Do not promote the superseded safe bundle.

### Complete candidate manifest

```text
131680e6e8b25393db840ef7f80b09448cd2d7165373262897e96edf6e62d3ea  benchmarks/last-build.txt
a45eff8797d4a059800edc9a36f3ad8a7e01a3fc050605b05d36978cd6a4e2c7  benchmarks/scores.csv
1adbbc1e525304bc8d15dc37dc7a4c0921c86d77b7e5646cad6a2e629feebc06  benchmarks/scores.prev.csv
15ad287da1383fb1a5f086924d2a7de71210815cfd96693013b6a0502e08f4df  community-sentiment.json
39310f8bf8e60f38cf8b0f19e749f02d2fa52f61a8993eef58c46bbaa9607b40  inventory/agy.txt
ef5ae781dd2f7c589f9911231432e7300cf5a8138c03472e0a7f7267740edf9b  inventory/codex.txt
31c32dd56675f6dd6ce77feba8d82f07689aa9e7022aee50f599f54e15635dff  inventory/cursor.txt
e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855  inventory/ollama.txt
28c7c8afdec51770cc2eb368447049f450f1f658032d16db2eb6dbc3156b0ac9  model-scores.generated.json
7aa04789cd7f658296cee00ef215393bea8d35752938b33d33f6ec9be955d529  model-scores.prev.json
692045f4998bd915873acd682bc0cc6d57cd91b0b569fcec6e7e1b565c41809f  tiers.generated.json
91327a91d510cde19bf984d9fef5b9877d10c775377b2adf5ea1fee1a64b469d  tiers.prev.json
```
