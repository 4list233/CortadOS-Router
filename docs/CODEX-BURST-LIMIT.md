# Codex's short-term limit, and the one-shot that waited 29 minutes

Codex has a request-rate limit separate from its weekly allowance. When it hits, the Codex CLI reports a mid-turn
error it will retry itself and the provider's request waits for those retries. Claude Code's auto-mode safety checks
(one-turn, tool-less requests) are routed to Codex too, and in a bad period one of them waited up to 29 minutes for
a verdict the client had long stopped waiting for. This note records what was measured on 2026-12-03, what the
provider now does about it, and the limits chosen with their reasons.

## What was measured

Read-only, from a copy of `router.db` (`.backup`) and `provider.out`, the 36 hours to 2026-12-03 20:23 local.

**The errors.** 196 mid-turn `error` notifications with `httpStatusCode: 429` ("exceeded retry limit, last status:
429 Too Many Requests"), 1 "Selected model is at capacity", 5 TLS `BadRecordMac` stream disconnects; every one
`willRetry=True`. The app-server reports them as `Reconnecting... n/5`; `2/5` is usually the first one seen, so the
first retry is silent.

**The retry cadence is the CLI's, and it is why the waits end on 10-minute marks.** The gaps between consecutive 429
lines of one conversation are 63-71 s (47 of them) and 599-602 s (67). 116 of the 196 lines fall in the first 30 s of
a 10-minute mark (`:x0:36`-`:x0:45`): every stalled conversation retries at the same instant and most are refused
again. A one-shot can therefore wait 65 + 600 × k seconds; the longest seen was 1 727 s.

**Per model on the measured account, not a request count on our side.** Cross-account coupling was not measured.

| period (local) | gpt-6-astra | gpt-6.1-sol | gpt-5.6-luna |
|---|---|---|---|
| 12-03 02:30-05:00 | 86 requests, avg 573 s, 58 over 60 s | 21 requests, avg 350 s, 10 over 60 s | 203 requests, avg 4.7 s, max 20 s, none over 60 s |
| 12-02 19:00-19:25 | - | 70 requests, avg 120 s, 28 over 60 s | 1 request |

During the astra episode the provider sent astra **one request a minute** (6 per 10 minutes) and every one stalled for
100-1 700 s, while luna on the same account answered 203 in 4.7 s. The same day sol took **101 requests in one
10-minute window** (4.7 M input tokens, 23.6 M cache reads) with no stall, and stalled at 19:10 with 39 requests and
1.5 M tokens in the window. Across the 36 hours: sol's busiest stall-free minute had 16 requests, its quietest minute
with a stall had 1; astra's 4 and 1. So the stalls do not follow our request rate or token rate, and a per-window
cap on new Codex requests would not have prevented them: the evidence does not support one and none was added. What it
does look like is a per-model throttle on the vendor's side (astra for two and a half hours, sol for twenty-five
minutes) whose only observable here is the 429 and the 600 s retry wait.

**Normal times** (Codex one-shots, 36 h): luna 585 of 802 within 5 s, none over 32 s; sol 1 217 of 1 316 within 15 s,
43 in 15-30 s, 11 in 30-60 s, 45 over a minute; astra 103 of 174 within 15 s, 62 over a minute. Claude one-shots in
the same period averaged 2.6-10 s.

## What the client waits

Read from the installed Claude Code 2.1.336 (the binary as data; nothing was run):

- **First stage: 60 s per attempt** (`deadlineMs`, scope `per_attempt`) for up to 50k tokens, plus 10 s for each further
  50k begun, at most 120 s: `min(120000, 60000 + ceil((tokens - 50000) / 50000) * 10000)`. Tokens is the larger of the
  check's own estimate and the main loop's context.
- It retries: up to 4 times, whole stage at most 300 s. Each retry is a **new request to the provider**.
- **Second stage: 120 s for the whole call**, each attempt 60 s or the first stage's limit if longer.
- The retry count can be changed remotely by the vendor; the deadlines are constants in this version.

The copy of `router.db` (5 days) agrees. Gaps between one client's repeated checks after a Codex one that did not answer
bunch at 90, 100, 110 and 120 s (13, 10, 11 and 10 gaps in those single seconds; the neighbouring seconds have 0-6): the formula's
steps plus the client's 0.5 s retry wait. Grouping was by the recorded first 8,000 characters, so a bunch is many
checks of a few runs. The 60 s step is in the code but only one clean 60.0 s gap was seen: the runs had large contexts.
The earlier "about 600 s", taken from docs/STATELESS-VENDOR-LANES.md, does not apply to these checks.

So the shortest wait is **60 s**, and that is what must be met.

## What the provider does now

1. **A movable turn is given up at the first 429 or capacity error, or after a silence** of 25 s for a safety check and
   90 s for any other (`codex_bridge`: `CodexThrottled`, a `bridge.ThrottledTurn`). A safety check is what
   `anthropic_wire.classifier_mark` recognises (docs/SIDE-QUERY-CACHE.md; `ClientTurn.safety_check`). Movable = a tool-less one-shot the client did not pin. The
   app-server process is closed (stdin EOF, SIGKILL after 5 s) and the server's existing quota fallback
   (`quota_move.move`, the batch B mechanism) serves the request **once** on the next route that qualifies: the
   refused account/model route is excluded from that one choice (other accounts serving the same model remain eligible), the client's own `x-cortados-exclude-model` /
   `x-cortados-avoid-model` are kept, and the old route's S1 band is passed as the band window so the replacement
   qualifies for the same band (a route pick's own window takes precedence). If nothing qualifies the client gets the
   same retryable 529 a full quota does. The replacement's answer is the reply; a failed replacement is a 502/529.
   Nothing is ever answered on the model's behalf. The move ends at the **client's own wait**, counted from the
   request's arrival (a safety check: `timeouts.client_wait_s`, the formula above on the request's chars / 4 estimate;
   any other one-shot: `timeouts.ONE_SHOT_WAIT_S`, 300 s): it covers the
   slot wait, the re-route, the replacement's start-up and its turn. Past it the replacement's process tree is stopped,
   its admission slot released and the retryable error returned; with no time left nothing is started, a child side
   query's subscription fallback included. Conversations with tools and pinned requests keep the provider's turn limit.
2. **Cool-down** (`provider/cooldown.py`): after a 429, a capacity error **or a stall** on (lane, model), new
   conversations and one-shots avoid that account/model route through `routing._choose`'s soft avoidance, the #95 `avoid_model`
   mechanism: left out while another route clears the band, taken when every qualifying route is cooling, recorded as
   `exclude_relaxed`. A pin is neither moved nor refused for it. It is a routing exclusion only: nothing touches
   `scarcity.py`'s usage cache. 429 / capacity: 120 s; stall: 60 s; doubled on a refusal after the window but within 20
   minutes of the last one, 600 s cap. Refusals *inside* a window are one episode: several turns stalling together
   count once. Process state; a restart starts clean.
3. **Waiters are given up together**: a safety check whose model refused or stalled another turn after it began is
   given up after 15 s of silence instead of 25 s (other one-shots keep their 90 s: 22 % of them take over 15 s). This
   shortened wait is not evidence and notes nothing.
4. **Recovery is one probe at a time**: when a window ends, one routing decision may return to the model; the others
   keep avoiding it until a turn that **began after the last refusal** completes cleanly, which clears the record. A
   failed probe starts the next, longer window; one that reports nothing is replaced after 60 s; one routed elsewhere
   is given back at once. A turn admitted before the refusal clears nothing, nor does one that answered after the CLI's
   own retry wait.
5. **Running tool-using conversations are not moved mid-turn**; the error is logged, the cool-down noted, and the CLI's
   own retries run as before. A pinned one-shot likewise.
6. **On record**: one `codex_burst: <kind> on <lane>/<model> (route …): the tool-less turn was served once on …` log
   line per move, and a `codex_burst:` note on both routes rows' `hard_rules` (the refused route's and the
   replacement's); the cool-down start is a `codex_burst:` warning too; a failed turn's record keeps the fixed
   category `codex_throttled` (`server._FAILURE_CATEGORIES`). Count moves with
   `select count(*) from routes where instr(hard_rules, 'codex_burst:') > 0 and ts > :start`.

## The limits, and why

- **Give up at the first 429 / capacity error**, not after the CLI's retries: its first retry comes at 65 s and the
  next every 600 s, while the replacement answers in 5-15 s; and a one-shot carries nothing a retry would preserve.
- **`CHECK_STALL_S = 25`**, safety checks only (was 60, which lost the check: the CLI's first retry is silent and its first visible 429 comes
  at about 65 s, after both the limit and the client's shortest wait). S1 4 + limit 25 + S1 again for the re-route 4 + both
  backends' starts 2 + replacement answer 15 = 50 s of 60. The 10 s left covers one slow S1 (95 % within 12.5 s), not
  two at once with a slow replacement (Claude checks: median 4 s, 95 % 15-27 s). **What it cuts off:** of 2,496 Codex
  checks in 5 days that answered within a minute, 26 took over 25 s (1.0 %: sol 21 of 1,470, astra 3 of 148, luna 2 of 853);
  30 s would cut 18 (0.7 %) and leave 5 s. These are whole-turn times, so an upper bound; some of the 26 were
  themselves throttled. Such a check is still answered, by the replacement. Every event resets the clock.
- **`ONE_SHOT_STALL_S = 90`**, every other movable one-shot (#191). Measured on 2026-12-03 from a copy of `router.db`: 15,082
  one-turn Codex requests that are not safety checks, whole-turn times (an upper bound on silence): median 6.6 s, 95 % within
  28 s, 1,150 over 25 s (7.6 %), 125 over 60 s, 56 over 90 s (0.4 %), 24 over 120 s. Answers of 4,000 tokens and more
  took a median of 102 s. The limit is past the CLI's first visible 429 (63-71 s), so a throttle is seen as one and moved then.
- **`ONE_SHOT_WAIT_S = 300`**: `route_task`'s own wait, the shortest known client limit of these requests. Two S1 calls at
  their timeout (30) + the limit (90) + both starts (2) + the slowest answer of 1,000 tokens or more measured (131) = 253 s.
- **`COOLING_STALL_S = 15`**: 96 % of sol's answers come within 15 s. Giving siblings up at once would let one slow answer
  cancel checks that are about to finish; the throttle is intermittent (a 17 s answer came amid the 20:36 stalls).
- **Stall cool-down 60 s**: a stall is weaker evidence than a 429, so a wrong one costs a healthy model at most a minute
  of *soft* avoidance, or less: one clean turn begun after it clears it. A real throttle fails its probe and goes
  60 → 120 → 240 → 480 → 600 s, at one check's 25 s each time.
- **429 / capacity cool-down 120 s → 600 s**: the first window outlasts the CLI's first retry; the cap is the vendor's own
  600 s cadence. 20-minute memory (two caps) separates episodes.
- **No per-window request cap**: see the measurements. If a later log shows stalls that follow our request rate, the
  place for a cap is `routing._choose` next to the cool-down, with its reason on the routes row.

## Known limits

- The cool-down lives in the provider process; two providers on one account do not share it.
- The lane in the key includes the account (`codex`, `codex#b`). Avoidance, the recovery probe lease, sibling-stall
  detection and clean-turn clearing all retain this key. The burst fallback strictly excludes only its
  `(provider, model)` route (`codex-cli#b`, model), preserving client model-wide exclusions separately. Another
  account's identical model stays eligible; no raw usage percentages choose between subscriptions. Cross-account
  coupling of vendor burst limits is unproven.
- The client's wait is read from version 2.1.336; a later version may differ. The retry count can be set by the vendor.
- A safety check sent without the client's cache marker (prompt caching switched off) is not recognised: it gets the 90 s.
- The client's wait uses the larger of its own estimate and the main loop's context; the provider sees the request only,
  so it can stop a replacement up to 60 s before the client would.
- A re-route given up at the deadline bounds every S1 attempt and retry backoff (`core.S1_UNTIL`): remaining time is
  recomputed before each attempt, including its server timeout header; no retry starts after expiry. Its route row may
  stay, nothing is started.
- A turn that sends an event and then goes quiet is timed from that event, so it can pass the client's wait.
- A clean turn ends the cool-down for everyone. In an intermittent throttle the model can be cooled and cleared
  repeatedly; each time costs the checks then waiting up to 25 s.
- A probe that becomes a long tool conversation, or a one-shot other than a safety check that stays silent, says nothing
  until its turn ends; the next probe goes after 60 s.
- A safety check that names a Claude model (`choose_side_query`) never goes to Codex and is unaffected.
