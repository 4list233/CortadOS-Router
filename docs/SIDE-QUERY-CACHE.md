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

- A tool-less session's note names the directory as `cortados-bridge-*`. Sessions with tools keep the exact path.
- `anthropic_wire.marked_side_query` sends the classifier the same text, cut at the client's own block boundaries, with
  one provider-owned marker on the action under review. It recognises the request by its `<transcript>` block and the
  client's own marker. Anything else is sent as before.
- The marker lasts 5 minutes, so the CLI of a tool-less session runs with the setting `promptCacheTtl: "5m"`. The API
  refuses a 1-hour marker after a 5-minute one.
- If the API refuses the marker, that call fails as any backend error does, and no marker is sent again until the
  provider restarts.

The model, the text it is shown and its verdict handling do not change. Vendor caches are per account.

## What is proven, and what is not

Proven with a recording fake CLI (`tests/test_side_query_cache.py`): consecutive calls share the system prompt and every
block up to the earlier marker. Read from the text of the installed CLI 2.1.336, without running it: it passes earlier
prompt blocks through unchanged, uses at most two system markers and one message marker in this mode (the API allows
four), and reads `promptCacheTtl` (also in 2.1.334 and 2.1.335).

Not proven: a real cache hit, which needs a live call.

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

Working: `cache_read` is well above `cache_write`. Still 0: see "not proven". A log line "refused the side query's cache
marker" means the fallback is active.
