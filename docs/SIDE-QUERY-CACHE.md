# Prompt cache for the auto-mode classifier on Claude subscriptions

Claude Code's auto-mode classifier asks "may this command run?" in a one-turn, tool-less request. On a Claude
subscription the provider gives each request its own headless CLI. In the 24 h to 2026-12-03, 1,328 such calls on
`claude#b` / Opus 5.5 wrote 104.7 M cache tokens and read exactly 0.

## Cause

A cache hit needs an identical prefix up to a marker that an earlier call wrote. Three things prevented it:

1. **The system prompt differed on every call.** `bridge.py` added `SCRATCH_NOTE` with the CLI's random scratch
   directory. Everything after the system prompt missed too, which explains the reads of exactly 0.
2. **No marker sat on reusable text.** `anthropic_wire._blocks` drops the client's markers, on purpose: their TTLs
   collided with the CLI's on 2026-11-02. The CLI marks only the last block, which no later call repeats.
3. **The transcript became one text block** when the request had more than one message (CLAUDE.md plus transcript), in
   `anthropic_wire.one_shot_content`. The API looks for earlier entries only at block boundaries.

## Fix

- Every tool-less session's note names the directory as `cortados-bridge-<random>`. Sessions with tools keep the exact
  path.
- `anthropic_wire.classifier_prompt` sends the classifier the same text, cut at the client's own block boundaries, with
  one provider-owned marker on the action under review. It recognises the request by its `<transcript>` block and the
  client's own marker. Anything else is sent as before.
- The marker lasts 5 minutes, and the API refuses a 1-hour marker after it. The CLI's own markers already last 5 minutes
  by default. The setting `promptCacheTtl: "5m"`, on every tool-less session, only guards against that default changing.
- If a turn sent with the marker fails, it is retried once without it, whatever the error says, on a fresh CLI
  (`Registry.run_unmarked`), inside the turn's deadline. If the retry fails too, the client gets the 502. Refusals, rate
  limits, used-up quotas, billing errors and the API's policy blocks are never retried: `bridge.py` classifies them once
  (`QUOTA_ERRORS` ⊂ `LIMIT_ERRORS`, `LIMIT_STATUSES`, `POLICY_ERRORS`) as a `BridgeError`, never the `TurnError` the retry
  acts on, and a used-up quota the CLI reports only in words (`quota_move.exhausted`) is left alone as well. A used-up
  quota, on the first attempt or on the retry, reaches the quota fallback (`quota_move`, one move to another
  subscription with history) exactly as an unmarked turn's does. The retry's fresh CLI is admitted and tracked like a
  quota move's one-shot replacement (`Registry.moving`: the failed session's run, one transient admission record).
- If the retry works, that Claude account gets no marker for 15 minutes (`bridge.MARKER_PAUSE_S`), with a log warning.

The model, the text it is shown and its verdict handling do not change. Vendor caches are per account. Two clients on one
account can now share a cached prefix, but only if they send that text byte for byte.

## What is proven, and what is not

Measured on 2026-12-03 with the installed CLI 2.1.336 against a local stub (no vendor call, network limited to the stub):

- **The client marks the action under review.** Consecutive safety checks of one run carried `cache_control` on the last
  two transcript entries. The system prompt and all earlier blocks were identical from call to call. The recorded shape is
  `tests/fixtures/auto-mode-check-shape.json`, and the provider's marker lands on it.
- **The backend CLI forwards the marker** on the same block. It adds three of its own (two on the system prompt, one on
  its environment block), all with the default TTL. That makes four, the API's limit, so a CLI update that adds one would
  make the API refuse the request. This is why the retry exists.

Not proven: a real cache hit, which needs a live call.

**These requests may end.** The same CLI warns that sessions behind a gateway still use client-side classifier requests,
that "these classifier requests will end", and that actions needing a check will then be asked about or denied unless the
gateway implements <https://code.claude.com/docs/en/auto-mode-classifier-billing>. This fix does not cover that.

**Known limit.** The CLI adds its own environment block, which names the random working directory. Where the model takes
mid-conversation system messages the block follows the prompt (seen on Opus 5.5, 92 % of the calls on `claude#b`). On
other models the CLI moves it in front, and those calls probably still miss. A fixed working directory would cover them
too, but the CLI keeps per-project memory by working directory, so one client's content could reach another's judge.

## Expected saving

1,134 of 1,442 classifier calls on `claude#b` came within 5 minutes of the previous one of the same run and model. If
they hit as on the API lane (about 54k read and 4k written per call), each costs roughly 85 % less. That is up to about
two thirds of the classifier's cost on Claude. It is an upper bound, because parallel subagents of one run have separate
transcripts. A 1-hour TTL would catch more calls (1,318) but its writes cost 2× the input price instead of 1.25×; the two
came out within about 10 % of each other.

## Confirm it live

After the provider restarts on this code, replace `:start` with the restart's epoch seconds:

```sql
select lane, model, count(*) calls, sum(tok_cache_read) cache_read, sum(tok_cache_write) cache_write
from routes where ts > :start and lane like 'claude%' and tok_turns = 1 and instr(request, '<transcript>') > 0
group by 1, 2;
```

Working: `cache_read` is well above `cache_write`. Still 0: see "not proven". A log line "a side query failed
with its cache marker" means the 15-minute pause is active.
