# Scarcity evaluation, 2026-12-03 (Air, live data)

Status: research proposal (scout). Nothing was changed, restarted or applied.
Snapshot: router.db copied 2026-12-03 17:17:31 EST with the SQLite backup API from a `mode=rw` + `query_only` reader.
Windows end there (`:now` = 1796336251.3) unless stated.
Code: `7bf5361` (the live checkout's HEAD; its working tree also has an uncommitted 24-line change to `scarcity.py`).

**$-eq** is the repo's unit: (input + 5 × output + 0.1 × cache read + 1.25 × cache write) × blended $/1M ÷ 2
(`standard_usage.weighted_tokens`, `eq_usd`). It is an estimate, checked against the vendor meters in §4.
**Classifier** means a request row whose stored text contains `<transcript>`. That marker is an inference: 4,511 of the
4,532 one-turn rows have it, no multi-turn row does, and the prompts end with the auto-mode "before `<block>`" and
"Grade HARM ONLY" instructions (S1). Stored requests are cut at 8,000 characters.

## 1. Answers

1. **Why Claude burns.** In 24 h Codex got 50 % of routed rows and Claude 30 %, but Claude took 72 % of $-eq.
   - 61 % of Claude's routed $-eq (575 of 947) is Claude Code's **auto-mode safety classifier**, not work.
   - On Claude B each such call rewrites a ~78k-token context with **no cache read**, to produce ~7 output tokens.
   - S1 scores the quoted command as if it were the task, so 1,953 of 4,598 classifier rows became R3
     (1,512 by the outward floor, 1,248 under `ceiling_work`).
   - The rest is R3 work on Opus: 55 rows, $348, with cache-heavy turns.
   - The owner's own sessions are about 6 % of Claude burn (§4, estimate). Bands Codex cannot serve are ~3 % of rows (§5).
2. **Reset credit.** With Codex's one spare reset counted, v2's target share for Codex rises from **19 % to 37 %** of
   $-eq (R3 conversations 32 % → 54 %). As drafted, the config would do the opposite and cut Codex to **10 %** (§6).
3. **Is v2 ready? No.** Keep the flag off. The shadow ran without errors, but the replay fails both checks and there
   are six blockers (§7). At today's readings v2 without the credit favours the two freshly reset Claude pools.

## 2. Share of routed rows and tokens

24 h (Q1). 162 rows have no recorded tokens (75 Codex, 46 Cursor, 30 local, 9 B, 2 A).

| Lane | Rows | Row share | Backend turns | Weighted Mtok | $-eq | $-eq share |
|---|---|---|---|---|---|---|
| codex | 2,446 | 50.0 % | 9,247 | 160.9 | 321.9 | 24.5 % |
| claude#b | 1,403 | 28.7 % | 3,941 | 212.1 | 916.9 | 69.7 % |
| claude | 72 | 1.5 % | 178 | 9.6 | 29.7 | 2.3 % |
| cursor | 605 | 12.4 % | 559 | 31.0 | 36.3 | 2.8 % |
| anthropic-api | 334 | 6.8 % | 340 | 3.8 | 11.2 | 0.8 % |
| local-pro | 30 | 0.6 % | not recorded | — | — | — |

6 h (Q1b): codex 366 rows / $27.3; claude#b 154 / $114.9; claude 46 / $23.8; API 43 / $1.6; cursor 4 / $0.1.
72 h (Q1c): claude#b 4,763 / $1,899; claude 4,434 / $1,012; codex 2,589 / $463. Most of the Claude rows before
12-02 17:00 were pins; the regime changed when child pins became band hints (#170), so 72 h is not a baseline.

By band, 24 h (Q2; rows / $-eq):

| Band | Codex | Claude A+B | Cursor | API | Local |
|---|---|---|---|---|---|
| R0–R1 | 27 / 0.3 | 0 | 25 / 1.0 | 4 / 0.3 | 27 |
| R2 | 1,606 / 129.7 | 116 / 46.2 | 580 / 35.3 | 330 / 10.8 | 3 |
| R3 | 776 / 188.2 | 1,304 / 876.4 | 0 | 0 | 0 |
| pin | 37 / 3.6 | 55 / 24.1 | 0 | 0 | 0 |

### Classifier against work, 24 h, rows with tokens (Q12)

| Lane | Classifier rows | Classifier $-eq | Work rows | Work turns | Work $-eq |
|---|---|---|---|---|---|
| claude#b | 1,336 | 560.0 | 58 | 2,605 | 357.0 |
| claude | 62 | 15.4 | 8 | 116 | 14.3 |
| codex | 2,235 | 221.8 | 136 | 7,012 | 100.1 |
| cursor | 559 | 36.3 | 0 | 0 | 0 |
| anthropic-api | 319 | 10.5 | 15 | 21 | 0.7 |
| **All** | **4,511** | **844.0 (64 %)** | **217** | | **472.0** |

Cost of one classifier call, by model (S2; context and output are means, `ms` is the mean of `routes.turn_ms`):

| Lane / model | n | $-eq per call | Context | Output | ms |
|---|---|---|---|---|---|
| claude#b / claude-opus-5-5 | 1,249 | 0.391 | 78,204 | 7 | 3,507 |
| claude / claude-sonnet-5 | 41 | 0.189 | 75,739 | 2 | 9,591 |
| claude#b / claude-sonnet-5 | 13 | 0.152 | 60,799 | 2 | 13,995 |
| codex / gpt-6-astra | 173 | 0.524 | 53,658 | 59 | 216,906 |
| codex / gpt-6.1-sol | 1,259 | 0.097 | 50,069 | 50 | 17,645 |
| codex / gpt-5.6-luna | 797 | 0.010 | 47,006 | 128 | 4,859 |
| anthropic-api / claude-sonnet-5 | 174 | 0.022 | 63,832 | 78 | 2,043 |

Cache evidence (Q5, Q6):
- The 1,338 one-turn rows on B wrote 104.1 Mtok of cache and read 0.05 Mtok.
- Cache writes are 79 % of B's weighted tokens.
- The API lane, with the same calls, reads 54k and writes 4k per turn, so the prefix is cacheable.
- Codex's one-turn rows sent 106.0 Mtok uncached and 4.0 Mtok cached.

I did not trace why the subscription bridges get no cache hit. One fresh CLI process or thread per call is the likely reason.

## 3. Shadow pick against live pick

`scarcity_v2_shadow_report.py` on the copy (6 / 24 / 72 h): 63 % / 64 % / 63 % agree, 0 errors, 0 without a pick.
The 72 h figure has only 369 rows more than 24 h: shadow rows barely exist before 12-02 17:00.

| 24 h, 4,798 shadow rows | Live | v2 |
|---|---|---|
| codex | 2,409 (50 %) | 3,609 (75 %) |
| claude + claude#b | 1,420 (30 %) | 767 (16 %) |
| cursor | 605 | 19 |
| anthropic-api | 334 | 403 |
| local-pro | 30 | 0 |

Moves: Claude → Codex 826 rows; Codex → Claude 144; Cursor → Codex 437. Those Claude → Codex rows carried
$438 of $923 shadowed Claude $-eq (Q17: classifier 319, work 119).

By reading state (Q18):

| Period | Rows | Codex live → v2 | Claude live → v2 |
|---|---|---|---|
| before 09:07 | 4,154 | 2,013 → 3,054 | 1,219 → 692 |
| readings stale, 09:07–17:02 (mean age 347 min) | 562 | 396 → 522 | 144 → 27 |
| after 17:02 | 82 | **0 → 33** | 57 → 48 |

- **The 24 h figure does not predict tomorrow.** v2 preferred Codex because Claude B was at 46–92 % used in the first 6–20 %
  of its week. Both accounts are now at 1 %.
- **After 17:02 live routing sent Codex nothing** (92 rows: A 38, B 29, API 25): the underuse credit at scarcity −0.86 and
  −0.60 wins. Only 15 minutes of data, but the direction is by design.
- **612 of the 24 h rows (12-02 17:00–20:59) had every rate 0** (Q20): see blocker B1. Their v2 picks came from the fallback.

## 4. Pace and the owner's own use

Readings in the copied `scarcity.json`:

| Pool | Used | Elapsed | Gap to pace | Reset |
|---|---|---|---|---|
| Claude A | 1 % | 44.7 % | 43.7 behind | 12-07 14:00 |
| Claude B | 1 % | 20.3 % | 19.3 behind | 12-09 07:00 |
| Codex | 8 % | 8.6 % | 0.6 behind (4.6 with the reset counted: 4 %) | 12-10 02:26 |
| Cursor (included month) | 67 % | 76.0 % | 9 behind; "other models" 88 %, 12 ahead | 12-10 23:59 |
| API grant | 27.6 % | 22.8 % | 4.8 ahead | 12-16 20:16 target |

The resets came at A 97 %, B 92 %, and the previous Codex week at 26 % (12-03 02:23–02:44). Codex's reset also restarted
its window; the Claude resets did not (`elapsed` continued). Strictly by the owner's "furthest behind pace wins", **Claude A
and B are owed work this week**. The extra Codex reset is the one rule-based reason to send Codex more.

Meter against the ledger (S3):

| Pool | Segment | Used moved | Ledger $-eq | $-eq per % | Residual at prior K |
|---|---|---|---|---|---|
| claude#b | 12-02 07:00 – 12-03 08:45 | 92 | 1,414 | 15.4 | −21.1 |
| claude | 11-30 14:01 – 12-01 23:03 | 90 | 1,010 | 11.2 | +9.2 |
| claude | 12-01 23:03 – 12-03 08:45 | 7 | 7 | 1.0 | +6.4 |
| codex | 12-02 02:40 – 12-03 02:23 | 26 | 315 | 12.1 | −2.6 |
| codex | 12-03 02:44 – 16:36 | 8 | 94 | 11.7 | −0.5 |

- **Codex's prior K (11) is about right** (11.3–12.1 on the larger segments).
- **Claude's prior K (12.5) looks low on B** (15.4), and 1 % rounding plus the $-eq weights limit precision.
- **Owner's direct use.** On A, an almost unrouted stretch moved 6.4 points in 33.7 h: 0.19 %/h, 4.6 points/day,
  ~$57 $-eq/day at K 12.5. Against $947 routed on Claude that is **~6 %**. On B the residual is negative: no direct use is
  measurable. A range is safer than a point: A's residual for the whole period was ~16 points of 97 at K 12.5.
- **Orchestrator heartbeats were not read.** They live in the provider's memory behind the owner token. The local scan
  (`orchestrator_usage`) found 0 tokens on the Air; sessions on other machines are seen here only as the residual.

## 5. Bands Codex cannot take

No band is closed to Codex as a whole. Specific exclusions, 24 h (Q21, S4, catalogue in `model-scores.generated.json`):

| Case | Rows | Reason |
|---|---|---|
| R3 code at D ≥ 7 with required index near 100 | 110 of 142 R3 rows where v2 saw Claude but no Codex | `ceiling_work` refuses Sol and Luna; Astra's code index is 78.5 against Opus 5.5's 100.0 |
| R3 code, other high difficulty | 32 of the same 142 | Sol's code index is 66.2; Luna is under the face floor |
| Reviews avoiding a GPT builder | 47 R3 classifier and 3 R3 work rows carry any avoid rule, 21 for GPT | `exclude_models` / `review_of`, intended |
| Degraded S1 | 102 rows in 3 days | Goes **to** Codex (no-Claude rule), priced as forced Codex demand |

Opus's 100.0 and Astra's 78.5 are benchmark indexes; I did not test whether the gap is real on this workload.

## 6. Effect of the reset credit

`scarcity_v2.allocate` on the copied readings (S5), cap 95 (100 with credit). "R3 conv" uses Opus $8 and Sol $4 per 1M.

| Variant | A $-eq/h | B | Codex | Codex $-eq share | Codex R3 conv share |
|---|---|---|---|---|---|
| Today's code, no credit | 12.81 | 8.85 | 5.20 | 19 % | 32 % |
| Reset branch, correct Codex config (1, until 2026-12-10T07:26Z) | 12.81 | 8.85 | 12.79 | **37 %** | **54 %** |
| Same, demand 20 $-eq/h | 7.66 | 5.30 | 6.60 | 33 % | 50 % |
| Same, demand 12 $-eq/h | 4.76 | 3.29 | 3.52 | 29 % | 47 % |
| Reset branch with the **draft** config in MANUAL-RESETS.md | 27.12 | 18.74 | 5.20 | **10 %** | 18 % |
| No credit, K 15.4 / 11.7 | 15.78 | 10.91 | 5.60 | 17 % | 30 % |

- **The draft is wrong today.** It credits A and B a reset they used at 97 % and 92 %. `observe` counts a reset only after a
  100 % reading or an attributed refusal, so it would not notice. Its Codex date (12-09 04:47Z) is before the new reset
  epoch (12-10 07:26Z), so `policy` gives Codex nothing.
- These are **targets**. The pick weights are rate ÷ model price, but measured work per conversation was $5.69 on B / Opus
  (52 rows) against $0.67 on Codex / Sol (46 rows), 8.5× rather than 2×, partly because the tasks differ. The realised
  Codex $ share would start well under 37 % and only correct through later readings. Row share would be nearer 54 %.
- With the flag off, the credit still changes today's ranking (`core.static_scarcity_rank`, the burn terms), but A and B
  at 1 % stay far behind pace, so I expect a small effect. Not measured.

## 7. Is v2 ready? Blockers and gates

Offline replay (branch `sv2-replay-merge`, `bee0310`, not merged into this branch; run from an archive, owner rate on A
0.2 %/h, 65,539 calls; spare reset not simulated):

| | Actual 7 d | Today's ranking | Equal pace (v2) |
|---|---|---|---|
| Codex share | 20.7 % | 24.5 % | **25.7 %** |
| Claude A / B share | 24.4 / 51.2 % | 33.7 / 40.3 % | 32.5 / 40.2 % |
| End % A / B / Codex | — | 90.9 / 99.2 / 99.2 | 82.3 / 95.3 / 100.0 |
| Check 1: ends within 5 points | — | FAIL (8.3) | **FAIL (17.7)** |
| Check 2: no unused pool while another is over cap | — | FAIL (51 h) | **FAIL (76 h)** |

Limits: it replays the past week, when Claude pins dominated, and Cursor's measured 0.407 %/h "owner" rate alone puts
Cursor over its cap, which drives most check 2 hours. The result is weak evidence of harm and no evidence of readiness:
v2 moves Codex share by +1.2 points and widens the spread.

| # | Blocker | Evidence |
|---|---|---|
| B1 | An expiring spend-down pool starves every other pool. Its rate K × gap ÷ H reached 825 $-eq/h (demand ≤ 54), so `flex_rest` was 0 and all subscription rates 0. It is not limited to what the API lane may take. | Q20, S6: 612 rows; 12-02 17:00 all 519 rows had API rate > demand |
| B2 | Demand is priced at the model that happened to serve it. A classifier call costs 4× more on Opus than Sol, so `flex` (53.7 $-eq/h) includes the cost being fixed, and L sits at 100. | S2, Q20 |
| B3 | Weights assume cost per conversation is proportional to list price; measured 8.5× against 2×. | §6, Q15 |
| B4 | Owner rate is lost on reset: `owner_direct_rates` needs ≥ 6 h since the last drop, so A's 0.19 %/h (~17 points to 12-07) is planned as 0. | S3: returns only `codex: 0.0` |
| B5 | Forced Codex demand (mostly 94 degraded rows, one burst on 12-02, plus Codex pins) becomes 15.1 points to 12-10 (1.09 $-eq/h × 152 h), cutting Codex's rate. 12-03 had 2 degraded rows. | S5, Q22 |
| B6 | Reset credit is undeployed, its draft config is wrong, and its handback says full regression is still pending. | §6, `docs/MANUAL-RESETS.md` on that branch |

Gates before turn-on:
1. **Fix B1, B4, B5 and B6** with tests; re-estimate B2 and B3 (price demand at the band's base model; weight by measured
   $-eq per conversation per pool).
2. **Shadow:** 24 h with fresh readings (mean age < 20 min) after both the credit and the classifier change, no rate-0
   rows while demand > 0, no errors.
3. **Replay on post-12-02 demand only** (needs ~7 days, or a 24–48 h log tiled and labelled as such), simulating the
   spare reset: check 1 ≤ 5 points, check 2 passes with Cursor's rate corrected, and v2 no worse than today on both.
4. **Canary:** flag on for 6 h with the owner available, then 24 h. A per-run canary would need new code.
5. **Roll back** (`enabled: false`, redeploy) on any of: a pool over 95 % (100 % with credit) with another 10+ points
   behind its pace; 429/5xx or fallback rate over 1.5× the prior 24 h; a controller error rate over 0.5 %; readings held or
   older than 48 min for two polls; Codex rising more than 2 points/h for 3 h; R3 task failure rate over the prior 24 h by 5 points.

## 8. Recommendations (owner approval needed for each)

| # | Change | Expected effect | Risk |
|---|---|---|---|
| 1 | **Deploy reset pacing with a corrected file**: only `{"codex:all": {"manual_resets": 1, "manual_resets_until": "2026-12-10T07:26:00Z"}}`; no A or B entry. Re-check the epoch first. Use the reset near 100 %, before 12-10 02:26. | v2 target for Codex 19 → 37 % of $-eq. With v2 off: small, unmeasured. | Until the full suite and review pass, do not deploy. A reset that restarts the window ends the credit, so re-check the file afterwards. |
| 2 | **Stop scoring the classifier as the task.** Give side queries a fixed window R2–R2 (Sonnet reference as floor **and** ceiling), no Astra, Fable or Opus. **[ESCALATE]**: today the outward floor lifts 1,512 of them to R3 and is a hard rule. Alternative within today's rules: pin back to Sonnet (the #162 behaviour). | At Sonnet's measured $0.15–0.19 per call, Claude classifier cost falls from 575 to ~210–265 $-eq/day (−55 to −63 %). At Sol's $0.097: Claude −575, Codex +136 (~12 points of its week **per day**). | The verdict decides whether a command runs unattended; a weaker or non-Claude judge can be wrong. Needs a labelled agreement test of Sonnet / Sol against Opus first. Luna already judges 797 calls a day. |
| 3 | **Give side queries prompt caching**, or find why the bridges get none. | API lane shows 0.022 against 0.152–0.391 per call: up to ~85–90 % of classifier cost on Claude. Saves Claude quota without moving load. | Provider work; cause not traced. Cache scope across CLI processes is unproven. |
| 4 | Keep v2 off; fix B1–B6; then gates 2–5. | After the fixes, v2 is the mechanism that makes credit 1 bite. | On now, v2 can send all weight to an expiring grant. |
| 5 | Decide Cursor: v2 gives it 19 of 4,798 rows against 605 live because K 0.2 makes it a tiny pool. | Keeps or drops ~600 rows/day. | "Other models" is at 88 %, 12 ahead of pace. |
| 6 | Do **not** lower R3's `ceiling_work` to gain Codex now. | It would free 142 rows a day (~3 %). | Quality loss on hard code; the pool-choice gain is small. |

Order: 2 and 3 save the most Claude; 1 is the only change that gives Codex more within equal pace; 4 follows.
**Capacity warning:** yesterday's Codex load was $322 (~29 points of its week in a day). At that rate one reset credit is gone in
about 6.5 days, so more classifier calls on Sol would not fit; 2 and 3 should come before moving load.

## 9. Not checked, and contrary evidence

- The heartbeat `orchestrator` block, classifier verdict quality, cause of missing caching, replay with the reset simulated.
- `<transcript>` identifies classifiers by inference; a work request quoting that tag would be miscounted (none of the
  196 multi-turn rows has it).
- $-eq weights are Claude list-price conventions applied to Codex too; the Codex meter (11–12 $-eq per %) supports them,
  Claude's is looser (11–15).
- Strongest argument against "more Codex": on raw pace Claude A is 43.7 points behind and Codex 0.6, so sending work to
  Claude **now** follows the owner's rule. Only the spare reset, or the waste in §2, argues otherwise.
- 12-02 17:00 to 12-03 17:17 is one day, with a burst of 4,154 rows before 09:07. Weekday effects are not separated.
- Method: no vendor CLI was opened, no live file was written; databases and JSON were copied to a private `/tmp` folder.
  The unmerged branches were read from `git archive`.

## 10. Queries

Every figure above comes from the scripts below, run as `python3 -B <file>` on the copy. `eq()` and `wt()` are the repo's
own `standard_usage` functions with catalogue prices.

### Copy of the live databases (S0)

```python
import sqlite3, os, time
c = sqlite3.connect('file:' + os.path.expanduser('~/.cortados/router.db') + '?mode=rw', uri=True)
c.execute('pragma query_only=1')
d = sqlite3.connect('/tmp/sv-eval/copy/router.db')
c.backup(d)
d.close()
print('snapshot', time.time(), time.ctime())
```

### Ledger copy

```python
import sqlite3, os
c = sqlite3.connect('file:' + os.path.expanduser('~/.cortados/usage.db') + '?mode=rw', uri=True); c.execute('pragma query_only=1')
d = sqlite3.connect('/tmp/sv-eval/copy/usage.db'); c.backup(d); d.close()
```

### Shared reader, prices and functions

```python
"""Shared: open the snapshot read-only, prices, $-eq; run one SQL from argv and print an aligned table."""
import sqlite3, sys, json, os, datetime
sys.path.insert(0, '/Users/4list/CortadOS/active/t20261203171601-91bc3ad3')
sys.dont_write_bytecode = True
from cortados_router import standard_usage as su
from pathlib import Path
PRICES = su.prices_from_scores(json.loads(Path('/Users/4list/CortadOS/active/t20261203171601-91bc3ad3/tables/model-scores.generated.json').read_text()))
NOW = 1796336251.3
def con():
    c = sqlite3.connect('file:/tmp/sv-eval/copy/router.db?mode=rw', uri=True)
    c.execute('pragma query_only=1')
    c.create_function('eq', 5, lambda m, i, o, r, w: su.eq_usd(PRICES.get(str(m or '')), su.weighted_tokens(i, o, r, w)))
    c.create_function('wt', 4, lambda i, o, r, w: su.weighted_tokens(i, o, r, w))
    return c
def show(sql, args=()):
    cur = con().execute(sql, args)
    h = [d[0] for d in cur.description]
    rows = [[('%.2f' % x if isinstance(x, float) else str(x)) for x in r] for r in cur]
    print('| ' + ' | '.join(h) + ' |'); print('|' + '---|' * len(h))
    for r in rows: print('| ' + ' | '.join(r) + ' |')
if __name__ == '__main__':
    for q in open(sys.argv[1]).read().split(';'):
        if q.strip():
            print('\n--', q.strip().split('\n')[0]); show(q.replace(':now', str(NOW)))
```

### Q1–Q3: shares by lane, band and hour

```sql
-- Q1 lane share 24h
select lane, count(*) n, sum(tok_turns) backend_turns, sum(tok_input is null) no_tok, round(sum(tok_input)/1e6,2) in_M, round(sum(tok_output)/1e6,2) out_M,
 round(sum(tok_cache_read)/1e6,1) cr_M, round(sum(tok_cache_write)/1e6,2) cw_M, round(sum(wt(tok_input,tok_output,tok_cache_read,tok_cache_write))/1e6,2) wt_M,
 sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq_usd, sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write) is null and tok_input is not null) unpriced
 from routes where ts> :now-86400 group by 1 order by 2 desc;
-- Q1b lane share 6h
select lane, count(*) n, sum(tok_turns) backend_turns, round(sum(wt(tok_input,tok_output,tok_cache_read,tok_cache_write))/1e6,2) wt_M,
 sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq_usd from routes where ts> :now-21600 group by 1 order by 2 desc;
-- Q1c lane share 72h
select lane, count(*) n, sum(tok_turns) backend_turns, round(sum(wt(tok_input,tok_output,tok_cache_read,tok_cache_write))/1e6,2) wt_M,
 sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq_usd from routes where ts> :now-259200 group by 1 order by 2 desc;
-- Q2 band lane 24h
select band, engine, degraded, lane, model, count(*) n, sum(v2_shadow is not null) shadowed, sum(tok_turns) bt, sum(wt(tok_input,tok_output,tok_cache_read,tok_cache_write))/1e6 wt_M,
 sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq_usd from routes where ts> :now-86400 group by 1,2,3,4,5 order by 1,2,9 desc;
-- Q3 hourly
select strftime('%m-%d %H',ts,'unixepoch','-5 hours') h, count(*) n, sum(lane='codex') codex, sum(lane='claude#b') b, sum(lane='claude') a, sum(lane='cursor') cur, sum(lane='anthropic-api') api,
 sum(case when lane='codex' then eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write) end) codex_eq, sum(case when lane='claude#b' then eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write) end) b_eq, sum(case when lane='claude' then eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write) end) a_eq, avg(reading_age_s)/60 age_min
 from routes where ts> :now-72*3600 group by 1 order by 1;
```

### Q4–Q10: token shape

```sql
-- Q4 per-row token shape 24h
select lane, count(*) n, avg(tok_turns) turns_per_row, avg(request_chars) req_chars, avg(history_msgs) hist, avg(tok_cache_write) cw_row, avg(tok_cache_read) cr_row, avg(tok_input) in_row, avg(tok_output) out_row,
 sum(tok_cache_write)*1.0/sum(tok_turns) cw_turn, sum(tok_cache_read)*1.0/sum(tok_turns) cr_turn, sum(tok_input)*1.0/sum(tok_turns) in_turn, sum(tok_output)*1.0/sum(tok_turns) out_turn
 from routes where ts> :now-86400 and tok_turns>0 group by 1;
-- Q5 share of $-eq by token kind claude#b/codex
select lane, sum(tok_input)/sum(wt(tok_input,tok_output,tok_cache_read,tok_cache_write)) f_in, 5.0*sum(tok_output)/sum(wt(tok_input,tok_output,tok_cache_read,tok_cache_write)) f_out, .1*sum(tok_cache_read)/sum(wt(tok_input,tok_output,tok_cache_read,tok_cache_write)) f_cr,1.25*sum(tok_cache_write)/sum(wt(tok_input,tok_output,tok_cache_read,tok_cache_write)) f_cw from routes where ts> :now-86400 and tok_turns>0 group by 1;
-- Q6 turns per row histogram claude#b, codex
select lane, case when tok_turns=1 then '1' when tok_turns<=3 then '2-3' when tok_turns<=10 then '4-10' else '11+' end b, count(*) n, sum(tok_cache_write)/1e6 cw_M, sum(tok_input)/1e6 in_M, sum(tok_cache_read)/1e6 cr_M, sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq from routes where ts> :now-86400 and tok_turns>0 and lane in('claude#b','codex') group by 1,2;
-- Q7 office_via/workload/unit_kind/platform 24h
select office_via, office_origin, workload, unit_kind, platform, (office_run is not null) is_run, band_window, count(*) n, sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq, sum(case when lane like 'claude%' then eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write) end) claude_eq from routes where ts> :now-86400 group by 1,2,3,4,5,6,7 order by 8 desc limit 25;
-- Q8 per run: top runs
select office_run, count(*) n, count(distinct lane) lanes, count(distinct session_id) sess, sum(tok_turns) turns, sum(lane='codex') codex, sum(lane='claude#b') b, sum(lane='cursor') cur, sum(tok_cache_write)/1e6 cw, sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq from routes where ts> :now-86400 group by 1 order by n desc limit 25;
-- Q9 runs by lane mix
select lanes, count(*) runs, sum(n) conv_rows, sum(eq) eq from (select office_run, count(*) n, count(distinct lane) lanes, sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq from routes where ts> :now-86400 and office_run is not null group by 1) group by 1;
-- Q10 pins by day (72h+)
select strftime('%m-%d',ts,'unixepoch','-5 hours') d, band='pin' pin, lane, count(*) n, sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq from routes where ts> :now-6*86400 group by 1,2,3 having n>20 order by 1,2,4 desc
```

### Q11: call sequence

```sql
-- Q11 sequence in one claude#b-heavy run
select strftime('%H:%M:%S',ts,'unixepoch','-5 hours') t, substr(session_id,1,14) s, band, lane, model, request_chars rc, tok_turns tt, tok_input i, tok_output o, tok_cache_read cr, tok_cache_write cw, turn_ms ms, length(context) ctx, length(task_context) tctx from routes where office_run='t20261202200559-8fba8ad0' order by ts limit 50;
-- Q11b sequence mixed run
select strftime('%H:%M:%S',ts,'unixepoch','-5 hours') t, substr(session_id,1,14) s, band, lane, model, request_chars rc, tok_turns tt, tok_input i, tok_output o, tok_cache_read cr, tok_cache_write cw, turn_ms ms from routes where office_run='t20261202182... ' or office_run='t20261203154825-f79a0792' order by ts limit 70
```

### Q12–Q19: classifier against work, shadow direction

```sql
-- Q12 classifier vs work by lane 24h
select lane, case when instr(request,'<transcript>')>0 then 'classifier' else 'work' end kind, count(*) n, sum(tok_turns) turns, sum(tok_output) out_tok, sum(wt(tok_input,tok_output,tok_cache_read,tok_cache_write))/1e6 wt_M, sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq from routes where ts> :now-86400 and tok_turns>0 group by 1,2 order by 2,7 desc;
-- Q12a work rows with transcript but many turns (check of the marker)
select instr(request,'<transcript>')>0 marker, case when tok_turns=1 then '1' else '2+' end t, count(*) n, sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq from routes where ts> :now-86400 and tok_turns>0 group by 1,2;
-- Q13 classifier by band x lane x model 24h
select band, lane, model, count(*) n, sum(v2_pick like 'codex%') v2_codex, avg(tok_input+tok_cache_read+tok_cache_write) ctx, sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq from routes where ts> :now-86400 and instr(request,'<transcript>')>0 and tok_turns>0 group by 1,2,3 order by 7 desc limit 25;
-- Q14 classifier requests: demoted hint and 'outward' floor, by band
select band, count(*) n, sum(instr(hard_rules,'pin_demoted')>0) demoted, sum(instr(hard_rules,'outward effect')>0) outward, sum(instr(hard_rules,'ceiling_work')>0) ceiling, sum(instr(hard_rules,'avoided (built')>0) avoid, sum(instr(hard_rules,'underuse split')>0) split from routes where ts> :now-86400 and instr(request,'<transcript>')>0 group by 1;
-- Q15 real work by band x lane 24h
select band, lane, model, count(*) n, sum(tok_turns) turns, sum(v2_pick like 'codex%') v2_codex, sum(v2_pick like 'claude%') v2_claude, sum(wt(tok_input,tok_output,tok_cache_read,tok_cache_write))/1e6 wt_M, sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq from routes where ts> :now-86400 and instr(request,'<transcript>')=0 and tok_turns>0 group by 1,2,3 order by 9 desc limit 25;
-- Q16 classifier pins before #170, by day
select strftime('%m-%d',ts,'unixepoch','-5 hours') d, case when instr(request,'<transcript>')>0 then 'classifier' when band='pin' then 'other pin' else 'work' end k, case when lane like 'claude%' then 'claude' else lane end ln, count(*) n, sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) eq from routes where ts> :now-5*86400 and lane in ('claude','claude#b','codex') group by 1,2,3 order by 1,2,3;
-- Q17 v2 vs live, $-eq weighted direction (24h, rows with tokens)
select case when lane like 'claude%' then 'claude' else lane end live, case when v2_pick like 'claude%' then 'claude' else substr(v2_pick,1,instr(v2_pick||'/','/')-1) end v2, case when instr(request,'<transcript>')>0 then 'classifier' else 'work' end k, count(*) n, sum(wt(tok_input,tok_output,tok_cache_read,tok_cache_write))/1e6 wt_M, sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) live_eq from routes where ts> :now-86400 and v2_shadow is not null group by 1,2,3 order by 4 desc;
-- Q18 windows: v2 agreement by 4 epochs (before stale / stale / after)
select case when ts<1796306820 then '1 24h..09:07' when ts<1796335320 then '2 stale 09:07-17:02' else '3 after 17:02' end e, count(*) n, sum(v2_pick like 'codex%') v2_codex, sum(lane='codex') live_codex, sum(v2_pick like 'claude%') v2_claude, sum(lane like 'claude%') live_claude, avg(reading_age_s)/60 age_min from routes where ts> :now-86400 and v2_shadow is not null group by 1;
-- Q19 exclusions at R3 work: rows where codex is absent among v2 weights
select band, case when instr(request,'<transcript>')>0 then 'classifier' else 'work' end k, count(*) n, sum(instr(json_extract(v2_shadow,'$.why'),'codex')>0) codex_in_v2, sum(instr(json_extract(v2_shadow,'$.why'),'claude')>0) claude_in_v2, sum(instr(hard_rules,'avoided (built')>0) avoid_rule, sum(instr(hard_rules,'avoided (built the work under review): gpt')>0) avoid_gpt from routes where ts> :now-86400 and v2_shadow is not null and json_valid(v2_shadow) group by 1,2
```

### Q20–Q23: controller state and exclusions

```sql
-- Q20 controller state by hour
select strftime('%m-%d %H',ts,'unixepoch','-5 hours') h, count(*) n, round(avg(json_extract(v2_shadow,'$.alloc.L')),1) L, round(avg(json_extract(v2_shadow,'$.alloc.flex')),1) flex, round(avg(json_extract(v2_shadow,'$.alloc.overflow_eq_h')),1) ovf, sum(instr(json_extract(v2_shadow,'$.why'),'every rate 0')>0) rate0, sum(json_extract(v2_shadow,'$.alloc.excluded') is not null) excl, round(avg(json_extract(v2_shadow,'$.alloc.pools.claude#b[0]')),2) b_rate, round(avg(json_extract(v2_shadow,'$.alloc.pools.claude[0]')),2) a_rate, round(avg(json_extract(v2_shadow,'$.alloc.pools.codex[0]')),2) cod_rate, max(instr(v2_shadow,'"held"')>0) held, max(json_extract(v2_shadow,'$.alloc.excluded')) ex from routes where v2_shadow is not null and json_valid(v2_shadow) and ts> :now-86400 group by 1;
-- Q21 claude-only v2 rows: rules
select band, case when instr(request,'<transcript>')>0 then 'classifier' else 'work' end k, lane, count(*) n, sum(instr(hard_rules,'avoided (built')>0) avoid, sum(instr(hard_rules,'ceiling_work')>0) ceil, sum(instr(hard_rules,'band window R4')>0) r4, sum(instr(skipped,'codex')>0) skipped_codex from routes where ts> :now-86400 and v2_shadow is not null and json_valid(v2_shadow) and json_extract(v2_shadow,'$.why') like 'rates: claude%' and instr(json_extract(v2_shadow,'$.why'),'codex')=0 group by 1,2,3;
-- Q22 degraded
select strftime('%m-%d',ts,'unixepoch','-5 hours') d, sum(degraded=1) deg, count(*) n, sum(case when degraded=1 then eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write) end) deg_eq from routes where ts> :now-4*86400 group by 1;
-- Q23 why live chose claude at R3: chosen rule kinds
select lane, sum(instr(hard_rules,'underuse split')>0) split, sum(instr(hard_rules,'cheapest qualifying route')>0) cheapest, sum(instr(hard_rules,'switching margin')>0 or instr(hard_rules,'stays on')>0) sticky, count(*) n from routes where ts> :now-86400 and band='R3' group by 1
```

### S1: one-turn rows

```python
"""What are the one-turn rows? Structure only: no request text is printed beyond fixed marker counts."""
import sys; sys.path.insert(0, '/tmp/sv-eval')
from db import *
import collections, re
c = con()
rows = c.execute("select request, lane, band, model, tok_turns, tok_output, hard_rules, features, engine, degraded from routes where ts>? and tok_turns=1", (NOW-86400,)).fetchall()
pat = collections.Counter()
marks = ['<transcript>', 'classifier', '<block>', 'security monitor', 'User:', 'Err on the side', 'permission', '<severity', 'auto mode', 'safety']
for m in marks:
    pat[m] = sum(m.lower() in (r[0] or '').lower() for r in rows)
print(len(rows), dict(pat))
print('request prefix (first 60 chars, digits masked):')
for k, n in collections.Counter(re.sub(r'\d', 'N', (r[0] or '')[:60]) for r in rows).most_common(8): print(n, repr(k))
print('request suffix (last 70 chars):')
for k, n in collections.Counter(re.sub(r'\d', 'N', (r[0] or '')[-70:]) for r in rows).most_common(8): print(n, repr(k))
print('hard_rules:')
h = collections.Counter()
for r in rows:
    try:
        for x in json.loads(r[6] or '[]'): h[re.sub(r'\d+(\.\d+)?', 'N', str(x))[:110]] += 1
    except Exception: h['?'] += 1
for k, n in h.most_common(25): print(n, k)
```

### S2: per-call cost

```python
"""24h counterfactuals for classifier calls (<transcript> marker), priced on measured per-call token shapes."""
import sys; sys.path.insert(0, '/tmp/sv-eval')
from db import *
c = con()
Q = lambda s: c.execute(s, (NOW - 86400,)).fetchall()
E = "sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write))"
base = {l: (n, e) for l, n, e in Q(f"select lane,count(*),{E} from routes where ts>? and tok_turns>0 group by 1")}
cl = {l: (n, e) for l, n, e in Q(f"select lane,count(*),{E} from routes where ts>? and tok_turns>0 and instr(request,'<transcript>')>0 group by 1")}
tot = sum(e for n, e in base.values()); ctot = sum(e for n, e in cl.values())
claude = sum(base[l][1] for l in ('claude', 'claude#b')); cclaude = sum(cl[l][1] for l in ('claude', 'claude#b'))
print('total', round(tot, 1), 'classifier', round(ctot, 1), 'Claude', round(claude, 1), 'Claude classifier', round(cclaude, 1), 'n', sum(cl[l][0] for l in ('claude', 'claude#b')))
for l, m in (('claude#b', 'claude-opus-5-5'), ('claude#b', 'claude-sonnet-5'), ('claude', 'claude-sonnet-5'), ('codex', 'gpt-6.1-sol'), ('codex', 'gpt-5.6-luna'), ('codex', 'gpt-6-astra'), ('anthropic-api', 'claude-sonnet-5'), ('cursor', 'muse-spark-1.3-high')):
    r = c.execute(f"select count(*),{E}, avg(tok_input+tok_cache_read+tok_cache_write), avg(tok_output), avg(turn_ms) from routes where ts>? and lane=? and model=? and tok_turns=1 and instr(request,'<transcript>')>0", (NOW - 86400, l, m)).fetchone()
    print(l, m, 'n', r[0], 'eq/call %.3f' % ((r[1] or 0) / max(1, r[0])), 'ctx', round(r[2] or 0), 'out', round(r[3] or 0), 'ms', round(r[4] or 0))
print('per-hour eq work only (non classifier) by lane', {l: round((base[l][1] - cl.get(l, (0, 0))[1]) / 24, 2) for l in base if base[l][1] is not None})
print('distinct runs', Q("select count(distinct office_run) from routes where ts>?"))
# work: lane share with token counts
W = Q(f"select lane,band,count(*),sum(tok_turns),{E} from routes where ts>? and tok_turns>0 and instr(request,'<transcript>')=0 group by 1,2 order by 1,2")
for w in W: print('work', w)
# cold rebind: work rows per run (does the work conversation flap?)
print('work rows per run', Q("select count(*)*1.0/count(distinct office_run), count(distinct office_run) from routes where ts>? and instr(request,'<transcript>')=0 and tok_turns>0"))
# R2 vs R3: v2 pool list in why for work rows
import collections
k = collections.Counter()
for b, w, t in c.execute("select band, json_extract(v2_shadow,'$.why'), instr(request,'<transcript>')>0 from routes where ts>? and v2_shadow is not null and json_valid(v2_shadow)", (NOW - 86400,)):
    import re
    k[(b, 'classifier' if t else 'work', re.sub(r' \d+%', '', (w or '?'))[:90])] += 1
for x, n in k.most_common(18): print(n, x)
```

### S3: meter against ledger

```python
"""Vendor meter movement vs routed $-eq per pool segment (router.db rows AND usage.db ledger), + work split of the residual."""
import sys; sys.path.insert(0, '/tmp/sv-eval')
from db import *
import datetime as dt
hist = [json.loads(l) for l in open('/tmp/sv-eval/copy/scarcity-history.jsonl') if l.strip()]
def ser(lane):
    out = []
    for r in hist:
        for w in (r['lanes'].get(lane) or {}).get('windows') or []:
            if 'Fable' not in w[0] and not w[0].startswith('5-hour'): out.append((r['ts'], w[1]))
    return out
def ep(s): return dt.datetime.strptime('2026-' + s, '%Y-%m-%d %H:%M').timestamp()
u = sqlite3.connect('file:/tmp/sv-eval/copy/usage.db?mode=rw', uri=True); u.execute('pragma query_only=1')
cols = [r[1] for r in u.execute('pragma table_info(usage)')]
print('usage cols', cols)
led = [(ts, ln, su.eq_usd(PRICES.get(str(m or '')), su.weighted_tokens(i, o, r, w)), m) for ts, ln, m, i, o, r, w in
       u.execute('select ts,lane,model,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens from usage where ts>?', (NOW - 10*86400,))]
print('ledger rows', len(led))
c = con()
segs = [('claude#b', '12-01 11:09', '12-01 23:03'), ('claude#b', '12-02 07:00', '12-02 17:20'), ('claude#b', '12-02 17:20', '12-03 08:45'), ('claude#b', '12-02 07:00', '12-03 08:45'),
        ('claude', '11-30 14:01', '12-01 23:03'), ('claude', '12-01 23:03', '12-03 08:45'),
        ('codex', '12-02 02:40', '12-02 17:20'), ('codex', '12-02 17:20', '12-03 02:23'), ('codex', '12-03 02:44', '12-03 16:36'), ('codex', '12-02 02:40', '12-03 02:23')]
print('| pool | from | to | used d% | routes $-eq | ledger $-eq | unpriced ledger | ledger $-eq per % | residual % at prior K |')
print('|---|---|---|---|---|---|---|---|---|')
for lane, a, b in segs:
    A, B = ep(a), ep(b) + 60
    s = [x for x in ser(lane) if A - 60 <= x[0] <= B]
    d = s[-1][1] - s[0][1]
    r = c.execute('select sum(eq(model,tok_input,tok_output,tok_cache_read,tok_cache_write)) from routes where lane=? and ts>? and ts<=?', (lane, s[0][0], s[-1][0])).fetchone()[0] or 0
    L = [x for x in led if x[1] == lane and s[0][0] < x[0] <= s[-1][0]]
    l = sum(x[2] or 0 for x in L); un = sum(x[2] is None for x in L)
    K = 11.0 if lane == 'codex' else 12.5
    print(f'| {lane} | {a} | {b} | {d:.0f} | {r:.0f} | {l:.0f} | {un} | {l/d if d else 0:.2f} | {d - l/K:.1f} |')
# owner direct rate as v2 measures it
H = [(ts, lane, 'w', v) for lane in ('claude', 'claude#b', 'codex') for ts, v in ser(lane)]
print('owner_direct_rates %/h', su.owner_direct_rates(H, [(t, l, e) for t, l, e, _ in led if e is not None], {'claude': 12.5, 'claude#b': 12.5, 'codex': 11.0}, NOW))
```

### S4: why Codex is absent

```python
"""Why Codex is absent on Claude-only v2 rows, and the live ranking rule on R3 rows. Rule text only, numbers masked."""
import sys; sys.path.insert(0, '/tmp/sv-eval')
from db import *
import collections, re
c = con()
k = collections.Counter(); k2 = collections.Counter()
for b, sk, t in c.execute("select band, skipped, instr(request,'<transcript>')>0 from routes where ts>? and v2_shadow is not null and json_valid(v2_shadow) and json_extract(v2_shadow,'$.why') like 'rates: claude%' and instr(json_extract(v2_shadow,'$.why'),'codex')=0", (NOW - 86400,)):
    try: items = json.loads(sk or '[]')
    except Exception: items = [sk]
    if isinstance(items, dict): items = list(items.items())
    for s in items:
        s = json.dumps(s)
        if 'codex' in s: k[(b, re.sub(r'\d+(\.\d+)?', 'N', s)[:170])] += 1
for x, n in k.most_common(14): print(n, x)
print('--- R3 live: chosen text')
for ln, hr in c.execute("select lane, hard_rules from routes where ts>? and band='R3' and lane in ('claude#b','codex')", (NOW - 86400,)):
    for x in json.loads(hr or '[]'):
        if str(x).startswith('chosen'): k2[(ln, re.sub(r'\d+(\.\d+)?', 'N', str(x))[:230])] += 1
for x, n in k2.most_common(8): print(n, x)
```

### S5: allocation, argv[1] = code tree

```python
"""Controller allocation on the 17:16 readings (copy), by code tree argv[1], with variants. Pure: no live state, no CLI."""
import sys, json, os
tree = sys.argv[1]
sys.dont_write_bytecode = True
sys.path.insert(0, tree)
os.environ['CORTADOS_SCARCITY_REFRESH'] = 'off'
os.environ['CORTADOS_HOME'] = '/tmp/sv-eval/copy'
from pathlib import Path
from cortados_router import standard_usage as su, scarcity_v2 as sv2
NOW = 1796336251.3
P = su.prices_from_scores(json.loads(Path(tree + '/tables/model-scores.generated.json').read_text()))
rd = json.loads(Path('/tmp/sv-eval/copy/scarcity.json').read_text())
uc = json.loads(Path('/tmp/sv-eval/copy/unit-cost.json').read_text())
tab = json.loads(Path(tree + '/tables/routing-table.json').read_text())
def find(o):
    if isinstance(o, dict):
        if 'scarcity_v2' in o: return o['scarcity_v2']
        for v in o.values():
            r = find(v)
            if r: return r
cfg = find(tab)
got = su._read_inputs((Path('/tmp/sv-eval/copy/router.db'), Path('/tmp/sv-eval/copy/usage.db'), Path('/tmp/sv-eval/copy/scarcity-history.jsonl')), rd, P, uc, cfg, NOW)
d = got['demand']
print('demand', {k: d[k] for k in ('flex_eq_h', 'owner_band_eq_h', 'forced_eq_h', 'absorbing_eq_h', 'rows', 'unpriced')}, 'owner', got['owner_pct_h'], got['errors'])
def run(label, flex, c=cfg, kmul=None, over=None):
    pools = su.pools_from_reading(rd, NOW, unit_costs=uc, cfg=c, owner_pct_h=got['owner_pct_h'], forced_eq_h=d['forced_eq_h'], absorbing_eq_h=d['absorbing_eq_h'], flex_absorbing_eq_h=d['flex_absorbing_eq_h'])
    for p in pools:
        if over and p['pool'] in over: p.update(over[p['pool']])
    a = sv2.allocate(pools, flex, c)
    r = {k: v['rate_eq_h'] for k, v in a['pools'].items()}
    price = {'claude': 4.0 * 2, 'claude#b': 8.0, 'codex': 4.0}      # opus-5-5 vs sol blended (R3 base)
    w = {k: r[k] / price[k] for k in price if k in r}
    t = sum(w.values()); tt = sum(r.values())
    print(f"| {label} | {flex:.1f} | {a['L']} | {a['overflow_eq_h']:.1f} | " + ' | '.join(f"{r.get(k,0):.2f}" for k in ('claude', 'claude#b', 'codex', 'cursor', 'anthropic-api')) + f" | {100*r['codex']/tt:.0f}% | {100*w['codex']/t:.0f}% |")
    return pools
print('| variant | flex $-eq/h | L | overflow | A | B | Codex | Cursor | API | Codex $ share | Codex R3 conv share |\n|---|---|---|---|---|---|---|---|---|---|---|')
F = d['flex_eq_h']
ps = run('as is', F)
run('flex 30', 30); run('flex 20', 20); run('flex 12', 12)
cod = next(p for p in ps if p['pool'] == 'codex')
if 'manual_resets_remaining' not in cod:
    cr = {'codex': {'K': cod['K'] * 2, 'used_pct': cod['used_pct'] / 2, 'baseline_pct': cod['baseline_pct'] / 2, 'manual_resets_remaining': 1}}
    c100 = {**cfg}
    run('codex +1 reset (K x2)', F, over=cr); run('codex +1 reset flex 30', 30, over=cr); run('codex +1 reset flex 20', 20, over=cr); run('codex +1 reset flex 12', 12, over=cr)
k15 = {**cfg, 'k_prior_eq_per_pct': {'claude:all': 15.4, 'codex:all': 11.7}}
run('K measured 15.4/11.7', F, c=k15)
for p in ps:
    if p.get('plannable'): print({k: p.get(k) for k in ('pool', 'used_pct', 'H', 'K', 'K_source', 'owner_pct', 'baseline_pct', 'forced_pct', 'manual_resets_remaining', 'capacity_factor', 'excluded')})
```

### S6: API rate and indexes

```python
import sys; sys.path.insert(0, '/tmp/sv-eval')
from db import *
c = con()
print('API rate vs flex on rate-0 rows:', c.execute("select count(*), min(json_extract(v2_shadow,'$.alloc.pools.anthropic-api[0]')), max(json_extract(v2_shadow,'$.alloc.pools.anthropic-api[0]')), min(json_extract(v2_shadow,'$.alloc.flex')), max(json_extract(v2_shadow,'$.alloc.flex')) from routes where ts>? and json_valid(v2_shadow) and instr(json_extract(v2_shadow,'$.why'),'every rate 0')>0", (NOW-86400,)).fetchall())
print('API rate by hour', c.execute("select strftime('%m-%d %H',ts,'unixepoch','-5 hours'), round(avg(json_extract(v2_shadow,'$.alloc.pools.anthropic-api[0]')),2), sum(json_extract(v2_shadow,'$.alloc.pools.anthropic-api[0]')>json_extract(v2_shadow,'$.alloc.flex')) from routes where ts>? and json_valid(v2_shadow) group by 1 limit 6", (NOW-86400,)).fetchall())
R = c.execute("select ts, features, hard_rules, v2_shadow from routes where ts>? and band='R3' and json_valid(v2_shadow) and json_extract(v2_shadow,'$.why') like 'rates: claude%' and instr(json_extract(v2_shadow,'$.why'),'codex')=0 and instr(hard_rules,'ceiling_work')>0 limit 1", (NOW-86400,)).fetchone()
print([x[:160] for x in json.loads(R[2]) if 'context' not in x][:9])
ms = json.load(open('/Users/4list/CortadOS/active/t20261203171601-91bc3ad3/tables/model-scores.generated.json'))
for m in ms['models']:
    if any(r.get('model') in ('gpt-6-astra', 'gpt-6.1-sol', 'claude-opus-5-5', 'claude-fable-5-1', 'gpt-5.6-luna') for r in m.get('reach') or []):
        print(m.get('family'), m.get('price_1m_blended_usd'), {k: m.get(k) for k in ('index', 'indexes', 'use_cases') if k in m} if len(str(m.get('use_cases'))) < 600 else '', [r.get('lane') for r in m['reach']])
# post-17:02 live vs v2
print(c.execute("select lane, substr(v2_pick,1,instr(v2_pick,'/')-1) p, count(*) from routes where ts>1796335320 and v2_shadow is not null group by 1,2").fetchall())
# R3 v2 share by epoch for R3 only
print(c.execute("select lane, count(*) from routes where ts>1796335320 group by 1").fetchall())
```

### Meter history

```python
import json, datetime
rows = [json.loads(l) for l in open('/tmp/sv-eval/copy/scarcity-history.jsonl') if l.strip()]
print(len(rows), datetime.datetime.fromtimestamp(rows[0]['ts']), datetime.datetime.fromtimestamp(rows[-1]['ts']))
last = {}
for r in rows:
    for lane, v in r['lanes'].items():
        for w in (v or {}).get('windows') or []:
            k = (lane, w[0])
            if r['ts'] < 1796336251 - 5*86400: last[k] = w[1]; continue
            if lane not in ('claude','claude#b','codex'): continue
            if 'Fable' in w[0]: continue
            if last.get(k) != w[1]:
                print(datetime.datetime.fromtimestamp(r['ts']).strftime('%m-%d %H:%M'), lane, w[0], last.get(k), '->', w[1], 'elapsed', w[2:])
            last[k] = w[1]
```

### Commands

```sh
python3 -B scripts/scarcity_v2_shadow_report.py --db /tmp/sv-eval/copy/router.db --hours 6     # also 24, 72
python3 -B /tmp/sv-eval/db.py /tmp/sv-eval/q1.sql                                             # also q2 .. q5
python3 -B /tmp/sv-eval/alloc.py <this checkout>                                              # no credit
python3 -B /tmp/sv-eval/alloc.py /tmp/sv-eval/reset       # archive of wip-170-reset-pacing (b5bb131) + tables/manual-resets.json
CORTADOS_HOME=/tmp/sv-eval/home CORTADOS_SCARCITY_REFRESH=off python3 -B /tmp/sv-eval/replay/scripts/scarcity_v2_replay.py \
  --repo /tmp/sv-eval/replay --db /tmp/sv-eval/copy/router.db --data /tmp/sv-eval/copy --usage-db /tmp/sv-eval/copy/usage.db \
  --owner-rate claude=0.2 --policy before --out /tmp/sv-eval/out/before.json                  # also equal-pace -> ep.json
python3 -B /tmp/sv-eval/replay/scripts/scarcity_v2_replay.py --compare /tmp/sv-eval/out/before.json /tmp/sv-eval/out/ep.json
python3 -B -m cortados_router.orchestrator_usage                     # totals only
```
