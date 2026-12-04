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

**Per model, not per account, and not a request count on our side.**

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

## What the provider does now

1. **A movable turn is given up at the first 429 or capacity error, or after 60 s of silence** (`codex_bridge`:
   `CodexThrottled`, a `bridge.ThrottledTurn`). Movable = a tool-less one-shot the client did not pin. The
   app-server process is closed (stdin EOF, SIGKILL after 5 s) and the server's existing quota fallback
   (`quota_move.move`, the batch B mechanism) serves the request **once** on the next route that qualifies: the
   refused model is excluded from that one choice, the client's own `x-cortados-exclude-model` /
   `x-cortados-avoid-model` are kept, and the old route's S1 band is passed as the band window so the replacement
   qualifies for the same band (a route pick's own window takes precedence). If nothing qualifies the client gets the
   same retryable 529 a full quota does. The replacement's answer is the reply; a failed replacement is a 502/529.
   Nothing is ever answered on the model's behalf.
2. **Cool-down** (`provider/cooldown.py`): after a 429 or capacity error on (lane, model), new conversations and
   one-shots avoid that model through `routing._choose`'s soft avoidance, the #95 `avoid_model` mechanism: left out
   while another route clears the band, taken when every qualifying route is cooling, recorded as `exclude_relaxed`
   with the fixed reason. A pin is neither moved nor refused for it. It is a routing exclusion only: nothing touches
   `scarcity.py`'s usage cache, so the weekly allowance is never marked. Gradual: 120 s on the first refusal, doubled
   on each refusal within 20 minutes of the last (240, 480, 600 s cap), cleared by a turn the model answered cleanly
   (a turn that answered only after the CLI's retry wait saw the limit itself and clears nothing). A stall starts no
   cool-down: it is no evidence of the kind. Process state; a restart starts clean.
3. **Running tool-using conversations are not moved mid-turn**; the error is logged, the cool-down noted, and the CLI's
   own retries run as before. A pinned one-shot likewise.
4. **On record**: one `codex_burst: <kind> on <lane>/<model> (route …): the tool-less turn was served once on …` log
   line per move, and a `codex_burst:` note on both routes rows' `hard_rules` (the refused route's and the
   replacement's); the cool-down start is a `codex_burst:` warning too; a failed turn's record keeps the fixed
   category `codex_throttled` (`server._FAILURE_CATEGORIES`). Count moves with
   `select count(*) from routes where instr(hard_rules, 'codex_burst:') > 0 and ts > :start`.

## The limits, and why

- **Give up at the first 429 / capacity error**, not after the CLI's retries: its first retry comes at 65 s and the
  next every 600 s, while the replacement answers in 5-15 s; and a one-shot carries nothing a retry would preserve.
- **`ONE_SHOT_STALL_S = 60`**: 99 % of normal Codex one-shots answer within 30 s (luna's longest 32 s); the CLI's
  silent first retry lands at about 65 s, so a turn quiet for a minute has most likely entered that wait. The
  replacement then still answers within about 75 s, inside the roughly 600 s Claude Code waits for a request
  (docs/STATELESS-VENDOR-LANES.md). Shorter would throw away slow legitimate answers and pay twice; the clock is reset
  by every event, so a streaming answer is never cut.
- **Cool-down 120 s → 600 s**: the first window outlasts the CLI's first retry, so the model is tried again only after
  the vendor would have let one retry through; the cap is the vendor's own 600 s cadence, since a longer window would
  only hide a recovered model. 20-minute memory (two caps) separates episodes.
- **No per-window request cap**: see the measurements. If a later log shows stalls that follow our request rate, the
  place for a cap is `routing._choose` next to the cool-down, with its reason on the routes row.

## Known limits

- The cool-down lives in the provider process; two providers on one account do not share it.
- The lane in the key is the route's lane (`codex`); a second Codex account would cool separately, which matches the
  evidence for a per-model limit but is unproven for a second account.
- What the client waits is read from docs/STATELESS-VENDOR-LANES.md (about 600 s), not measured here.
