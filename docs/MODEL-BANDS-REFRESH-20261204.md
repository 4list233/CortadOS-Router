# Model bands refresh, 2026-12-04

The benchmark scores and bands were rebuilt from public data on 2026-12-04. The tables in use were the committed
seed, built 2026-11-24 from scores fetched 2026-10-13. The new tables are **not installed**: they were written to a
separate staging directory (`CORTADOS_ROUTER_GENERATED`, outside the checkout and outside `~/.cortados`). Read
Surprise 1 before installing: one absolute routing knob no longer means what it says on the new scale.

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

## Installing the new tables (after the owner decides Surprise 1)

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

The aliases in `routing-table.json` v27 are read only by the build, not by the router at run time, so merging this
branch and installing the tables can happen in either order.

**Rollback:** `rm -rf ~/.cortados/tables` (the router falls back to the committed seed at once), or move the
`.bak-*` copy back. A seed stamped later than the installed JSON wins anyway (`paths.generated_table`).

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
