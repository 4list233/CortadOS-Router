# Current models — 2026-12-04 candidate

Branch `feat-current-models`.
Base: repaired refresh `798ab917f9ab4d3c41397957d7f6087fdea5f1aa`, fast-forwarded after fetching origin.

**Candidate, not installed or release-approved. Native Claude additions have owner-confirmed authenticated serving proof.**
No full suite, installation, restart, CLI update, issue edit or live-state replay was performed.
The engineering standard and Stack worker lifecycle were read. Independent verification/review of this new change remains required.

## Contract and implementation

Acceptance: the focused modules below pass; `core.py table` passes; the branch is pushed;
the copied 24-hour replay uses overwhelmingly current models, preserves task quality, shares work by
standardized remaining requests/hour, uses Codex more than Claude, and costs at most 10% more.
No changes to hard rules in `core.resolve`, dependencies, raw-percent allocation, S1 labels or lane switches.

Reuse search: `required_index` already owns task requirements; `split_weighable_routes` already owns
positive standardized remaining request capacity. Extend both call sites rather than creating another
capacity calculation. The new pure `current_models.legacy_routes` owns only the reviewed succession preference.

- `tiering.band_references`: current-line-up **labels**, fitted midpoint floors; never hand placement.
- `tiering.quality_references`: the previous reference cohort, preserved for task knots, outward
  quality floors and frontier eligibility. Generated `quality_reference_index` is consumed by
  `required_index`; `reference_index` remains the label/picker reference. Policy scale anchors stay pinned.
- `selection.current_models.enabled`: **default ON**, but only for catalogs carrying
  `quality_reference_index`. Old catalogs keep old behavior. Set false for immediate preference rollback.
- Exact reviewed family successions live beside that flag, with successor and reason. No runtime version guessing.
  Claude's named older Sonnet/Opus/Haiku/Fable generations and older GPT standard/Sol/Terra/Luna generations
  are legacy. Codex's latest actually offered Sol 6.1 and Astra 6 remain current: Cursor-only 6.2 does
  not retire a native subscription tier that cannot serve it.
- On the scored path, only after exclusions, intact-input fit, health, face floor, native-source,
  reserve and frontier checks: if any qualifying admitted **current** route has measurable positive
  standardized room, legacy candidates become unavailable. The existing capacity split still chooses
  among remaining routes; no vendor weighting, model pins or raw-percent split was introduced.
- No current route with known room: legacy fallback remains, with an explicit decision rule.
  Explicit owner pins and independent reviewer selection do not call this preference. Excluding all
  current alternatives restores the legacy fallback. Unreadable capacity is reported, not assumed free.
- Native Claude reachability is now the explicit `tiering.native_claude_models` table, not a hard-coded
  tuple. New entries are enabled after owner-confirmed exact-model turns. Cursor Fable remains excluded.
- Codex inventory matches the installed CLI's model/list, removing no-longer-listed native ids.
  Existing API credit pricing already covers all new Claude models; it was not duplicated or changed.
  Context/output/default-effort specifications are recorded on native Claude entries as published metadata only. The subscription CLI keeps the proven 200k window for every native Claude model (only an explicit `[1m]` id gets 1M) until one large turn on the subscription proves more; other vendors retain their transport ceilings.
  API tier guards and Codex's refusal of auto-delegating effort settings remain unchanged.
- Native aliases now name Opus 5.5, Sonnet 5.5, Haiku 5.5 and Fable 5.2.
  Side-query fallback starts with Sonnet 5.5; search uses Haiku 5.5.
  Native static candidates and orchestrator defaults migrate too. Route picker and dashboard
  labels are derived from served model ids, not separately maintained model lists.
  Native CLI output and effort control remain CLI-owned (no provider output-cap flag);
  metadata is not a claim of enforced output caps. Codex auto-delegating efforts remain refused.

## Serving evidence and sources

Provider LaunchAgent executable paths resolve to the installed `claude` and `codex` binaries:
**Claude Code 2.1.336**, **Codex 0.163.0**. No CLI was updated (#190).

| Model | Native result |
|---|---|
| Claude Fable 5.2 | Owner-confirmed exact-model turn on 2026-12-04; native enabled |
| Claude Sonnet 5.5 | Same; native enabled |
| Claude Haiku 5.5 | Same; native enabled |
| GPT-6.1 Terra | One isolated, tools-disabled, low-effort turn: exact requested model, end_turn, “OK” |
| GPT-6.1 Sol / GPT-6 Astra / GPT-6 Luna | Listed by installed Codex model/list; existing routes, no new model call |
| GPT-6.2 Sol / GPT-6.2 Astra | Absent from installed Codex model/list: no Codex reach added; Cursor inventory only |

The earlier unauthenticated worker probes were shell-login failures, not serving failures.
The owner confirmed all three exact ids using Claude Code 2.1.336. No further model calls were made.
Codex metadata was queried through the provider's existing isolation command/environment; no tools
or additional model calls were made. Gemini/Cursor reach is inventory evidence from the repaired
refresh, **not a new successful per-model turn claim**.

Published standard prices, USD/million input/output (checked 2026-12-04):

| Model | Input / output | Blended 3:1 |
|---|---:|---:|
| Fable 5.2 | 8 / 40 | 16 |
| Sonnet 5.5 | 2 / 10 | 4 |
| Haiku 5.5, <=100k prompt | .1 / .5 | .2 |
| GPT-6.1 Terra | 1 / 5 | 2 |
| GPT-6.2 Sol | 2 / 10 | 4 |
| GPT-6.2 Astra | 8 / 40 | 16 |

Primary sources:
- https://platform.claude.com/docs/en/about-claude/pricing
- https://platform.claude.com/docs/en/models/overview — all three Claude models: 1M context on the API,
  128k max output, adaptive thinking; default efforts high/high/medium. The API window is not used as the
  subscription limit (see above).
- https://developers.openai.com/api/docs/pricing
- Existing Gemini standard rates and source remain as reviewed in the safe2 remediation.

Per-model source overrides in published-prices.json prevent attributing Claude/GPT prices to Google.
Haiku 5.5 bills a prompt over 100k input tokens (cache reads and writes included) at .5/2.5 for the whole request,
five times the standard rate (blended 1.0). `published-prices.json` records that tier as `long_prompt`;
`build_tiers.py` writes it to the catalog and `core.resolve` prices a Haiku route at it when the turn's input is
over 100k. The existing API credit guard reserves at that upper tier.
Subscription accounting retains its existing list-price-equivalent convention, not a billing claim.

## Fitted bands

Same benchmark CSV as safe2; unchanged SHA256
`a45eff8797d4a059800edc9a36f3ad8a7e01a3fc050605b05d36978cd6a4e2c7`.
No benchmark value or S1 training label was edited.

References: R1 Haiku 5.5 / GPT-6 Luna; R2 Sonnet 5.5 / GPT-6.1 Terra;
R3 Opus 5.5 / GPT-6.1 Sol (newest native Codex Sol);
R4 Fable 5.2 / GPT-6.2 Astra (newest publicly inventoried Astra).
A reference need not itself be reachable natively.

Midpoint theta floors: R2 **2.478**, R3 **3.354**, R4 **3.783**.
Reference minima: 1.734 / 3.222 / 3.486 / 4.079.

| Current family | Fitted band | Reach in candidate |
|---|---|---|
| Fable 5.2 | R4 | Claude; Cursor Fable excluded |
| Opus 5.5 | R4 | Claude, Cursor, Antigravity |
| Sonnet 5.5 | R2 | Claude, Cursor, Antigravity |
| Haiku 5.5 | R1 | Claude, Cursor |
| GPT-6.1 Terra | R2 | Codex, Cursor |
| GPT-6.1 Sol | R3 | Codex, Cursor |
| GPT-6 Astra | R4 | Codex, Cursor |
| GPT-6 Luna | R1 | Codex, Cursor |
| GPT-6.2 Sol | R3 | Cursor only |
| GPT-6.2 Astra | R4 | Cursor only |
| Gemini 4 Neon | R4 | Cursor, Antigravity |
| Gemini 4 Carbon | R4 | Cursor, Antigravity |
| Gemini 4 Argon | R3 | Cursor, Antigravity |
| Gemini 4 Hydrogen | **R3, not expected R2** | Cursor, Antigravity |

Antigravity remains disabled by the existing budget; no lane was enabled.
Argon theta **3.637**, Hydrogen **3.422**, Carbon **4.130**, Neon **4.523**.
Hydrogen clears R3's 3.354 floor by .068; the data disagree with the expected R2.
Opus 5.5 also clears the R4 midpoint; a model being an R3 reference does not force its
label to R3. No manual adjustment was made.

## Copied-state replay

Full evidence is kept privately, outside the repository.
No usage, pool sizes, projected pool loads, per-account figures or request volumes are published.
Baseline and candidate use identical copied decision shapes, usage and ledger state, frozen time,
recorded exclusions and live vendor switches (Cursor on, Antigravity off), with refresh off.
No stickiness, live cooldown or API selection simulation; no live state was changed.
**Replay acceptance: FAIL — Codex does not exceed Claude.** Legacy share falls to zero, but the
native-enabled candidate shifts the majority to Claude.
No quality threshold, capacity weight or vendor preference was tuned to force the requested split.
The owner must resolve this conflict before installation. Full figures remain in the private evidence.

## Review fixes (review of a4907e5)

- **Hardest-task bar (high).** The `best` knot (D 10) took the best model in the catalog, so adding Fable 5.2
  raised it to Fable's own index and only Fable cleared it. With a catalog carrying `quality_reference_index`,
  `core.required_index` now caps that knot, and the "best available route" bar, at the best model of the pinned
  `tiering.quality_references` cohort, as every other knot already is. No weight, pin or tuned number. Old
  catalogs keep the old meaning. On the same copied-state replay, Fable picks fell to the reviewer's level and
  none had a cheaper qualifying route; Opus 5.5 takes the hard code work back.
- **Unusable quality cohort.** With `quality_reference_index` in the catalog, `core.py table` and `build_tiers.py`
  refuse a `tiering.quality_references` that is missing, empty or matches no catalog model. A running router warns
  once and caps the hardest-task bar at the catalog's highest quality reference instead of removing the cap.
- **Context window (medium).** Plain Claude 5.5 and Fable 5.2 ids keep the proven 200k subscription window.
- **Rollback names (low).** Mid-rollback (previous tables, this code), `sub/sonnet`, `sub/haiku` and `sub/fable`
  fall back to the id each named before (`routing.SUB_ALIAS_PREVIOUS`) when the new one is not served.
- **Haiku notes and long-prompt price (low).** See the prices above.

Load balance between plans still follows the existing split: equal pace by standardized remaining capacity. The
two Claude accounts together hold most of the remaining capacity, so Codex can stay below both combined; each
account is compared with Codex on its own.

## Verification and outstanding gates

Regression-first initial run failed importing the not-yet-created current_models module.
New tests cover conditional succession, exhaustion/unknown capacity, resolver exclusion fallbacks,
separate task-quality references, serving-gated native reach, and per-vendor published prices.
The first broad focused run failed the output-location refresh fixture because its intentionally
old benchmark seed lacks today's references. That fixture now explicitly uses the pinned quality
cohort; production missing-reference refusal remains intact.

Final focused command (throwaway home, vendor lanes nonexistent, refresh off):

```sh
CORTADOS_HOME=$(mktemp -d) CORTADOS_VENDOR_LANES_CONFIG=/nonexistent CORTADOS_SCARCITY_REFRESH=off \
 python3 -B -m unittest tests.test_current_models tests.test_band_refresh_safety \
 tests.test_index_scale tests.test_build_tiers tests.test_generated_tables tests.test_route_options \
 tests.test_router tests.test_router_reviews tests.test_provider_routing tests.test_provider \
 tests.test_router_context tests.test_route_pick tests.test_dashboard
```

Final focused result after the review fixes: **756 tests, OK, no skips** (338 s), including `tests.test_provider`
and affected routing, picker, context and dashboard modules. `core.py table`: **table v 28 ok**
for seed and candidate selection. `git diff --check`: clean. A final comment-only cleanup was
followed by **126 routing tests, OK**. Test fixtures tied to shorthand/default models migrate
with that contract; explicit legacy-name compatibility fixtures remain unchanged.

```text
Full suite: NOT RUN — expressly prohibited; slot in use.
verify-router: BLOCKED / NOT RUN — full-suite prerequisite not available.
Independent review: PENDING — worker does not approve itself.
```

## Candidate, install and rollback

Candidate only, in a private candidate directory; the previous candidate is unchanged.
Artifact hashes are in that directory's regenerated SHA256SUMS.

**Do not install yet.** Resolve the failed vendor-share criterion first. After independent review,
full suite and verify-router pass on the exact
candidate: deploy code and restart the provider first, preserving old tables (old catalogs ignore
the new preference); stage a fresh copy of current generated tables, validate with a throwaway
home and the actual generated-directory override, then perform the coordinated table cutover.
Preserve the previous directory. The config ships in this branch; extra policy/serving JSON files
in the candidate are audit snapshots, not independent runtime configuration.

Quick rollback: `selection.current_models.enabled=false`; this disables only the preference.
Band labels can be rolled back separately by restoring the previous generated directory.
For code rollback restore old tables first, then old code and restart. Never run old code against
new calibration/quality metadata. No install or rollback command was executed here.

Open gates: independent new-task review, full suite and verify-router.
Hydrogen remains data-derived R3; no hand placement. The base review’s synthetic hard-tool-less
Cursor-share acceptance-scope question remains open.
