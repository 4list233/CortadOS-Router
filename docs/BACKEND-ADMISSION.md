# Backend admission: one owner for the provider's resident backends

Issues #103, #107, #166; `docs/MULTIHOST-BACKENDS.md` slice S1. On 2026-12-02 about 49 headless Claude and 74 Codex
backends were resident on the Air. The provider's only limit (`CORTADOS_PROVIDER_MAX_SESSIONS`, 128) counted held
conversations: one-shots, side queries, searches, vendor turns, rebuild overlap and closing backends were outside it.
The limit stays the one admission owner (`Registry`); `provider/admission.py` holds its numbers. Child task caps are
another owner (feat-host-toggle-cap) and untouched.

Out of scope: the listen backlog and the shim's retries (fix-provider-backlog-shim), and serving side queries ahead of
poll traffic at the HTTP layer. The reserved lane is independent of polls for **backend capacity** only: a poll takes no
slot, but it still shares the accept queue, the GIL and the handler threads.

## What is counted

| resident | counted as | weight (MB) |
|---|---|---|
| Claude CLI backend + its MCP shim, conversation or one-shot | conversation / transient | 255 |
| Codex app-server, conversation or one-shot | conversation / transient | 103 |
| search lane CLI (no shim) | transient | 244 |
| vendor CLI turn (Cursor, agy) | transient | 255 (not measured: the heaviest known) |
| local, API and vendor **bindings** | not counted: no process | 0 |

Measured in the post-mortem, section 4: Claude 244 + shim 11, Codex 103 (RSS, so an upper bound).

- **Opening**: reserved before routing, so its kind is not known yet: 255 until the backend starts. A conversation that
  turns out local gives it back then. So at a full cap a conversation that would have been routed local is refused
  too, as before this change.
- **Closing**: a backend that left the registry (dropped, reaped, retired, failed, run ended) keeps its count and weight
  until its process tree is gone, not until `close()` was called. Every spawn site already reports its process
  (`run_procs.track`); admission reads the same call. The tree of every backend is watched, in a run or not (a run's end
  still ends only that run's processes, docs/RUN-ENDED.md). Every count checks each remembered helper again (pid there,
  same start time; system calls only, no `ps` under the lock), so one that exited since the watcher's last look is not
  counted. What cannot be told counts. A helper that was started and orphaned between two looks is not found.
- **Retired for room**: an admission waits up to `HELPER_EXIT_S` (5 s) after the retired root's exit for its helpers (an
  MCP shim ends moments after its CLI); one that stays is counted and the opening refused.
- **Rebuild overlap**: old and new backend are both counted.

## The cap: what 128 means

In one sentence: **both, from one number, whichever is reached first**: weight, which is the resident budget and covers
every backend, and the old count of conversations, kept so that an existing value never means more conversations than it
did. While only conversations are resident the count is the one that binds, because the weight budget is N of the heaviest.

`CORTADOS_PROVIDER_MAX_SESSIONS = N` (default 128, unchanged) is read two ways from the one number:

1. **Conversations** held, opening or closing: at most N. This is the variable's existing meaning.
2. **Weight** of everything in the table: at most N x 255 MB (N of the heaviest backend).

Reading 1 binds whenever only conversations are resident, since none weighs more than 255. Reading 2 binds only through
transients. Unset: 128 conversations and 32,640 MB. The incident's peak (49 + 74) is 123 conversations and 20,117 MB,
so an unset deployment is refused at no load ever seen. The differences at unset are:
local and API bindings no longer use a slot (looser); a transient is refused only when all residents would pass 32.6 GB
(tighter, beyond the memory of any host of the fleet); a closing backend is counted for the seconds it needs to exit.

**[ESCALATE 1]** Counting in weight units alone (N = 40 would then admit 99 Codex servers) would change the variable's
meaning, so it is not done. The backward-compatible reading above was chosen.
Consequence: local/API bindings are bounded by the idle limits only, no longer by N.

**Minimum 4**: a parent waiting on a worker, the worker, that worker's subagent, and one transient (a search or a
one-shot) are resident together without retiring anything. A smaller or unreadable value stops the provider at startup
with an error naming the variable. Values 1 to 3 used to start.

## Order of admission for a new backend

1. Free-memory floor (below). 2. Fits: admitted. 3. Pressure retirement (existing): idle, recoverable conversations, longest idle
first, until it fits. 4. For a **child run's** opening only: conversations idle at least
`PRESSURE_MIN_IDLE_S` (120 s) that wait on a tool result, or have no rebuild left. 5. Refused. Nothing is retired when
even all of it would not make room. The retired backends are closed before the opening proceeds; if one will not
die, the opening is refused, so retirement never adds a resident.

### Parents and workers

A wait-for edge starts at a conversation that waits on a tool result (or is idle between turns): one in a turn waits on
nothing here and ends within the turn timeout. A worker's opening may retire such a waiting conversation (step 4), so a
cap full of waiting parents cannot stop their workers. The parent's next request carries the tool results; it is
recovered on its own route (the existing recovery path, results as text). That recovery is an opening like a worker's, so it can
make room the same way. Each step therefore needs only conversations idle for 120 s, which every waiting cycle contains,
and refused clients retry. While it holds its slot, a parent's continuation needs no admission at all.

- Such a recovery is **not charged** to the rebuild budget (`REBUILD_MAX`) and needs none left: the provider caused it,
  and a budget used up by retirements would leave the conversation unretirable. Its record outlives ordinary ones.
- A main session's opening never retires a tool wait (existing rule and tests).
- No separate worker reserve: it would make existing deployments tighter, and the provider cannot tell a worker's run
  id from its parent's.
- Not retirable: a conversation without an identity (no real client sends none) and everything with `REBUILD_MAX` 0.
  Those are bounded by the tool-wait limit, as before.
- Cost: one uncached replay of the parent's history. A history that no longer fits its model is refused at that point
  (existing rule). **[ESCALATE 2]**: the owner may prefer refusing workers over that; it is last resort either way.

### Rebuild overlap

A rebuild that replaces a live conversation starts the new backend before closing the old (a failed start must leave the old one
untouched, so close-before-open is not safe). At a full cap at most `OVERLAP_MAX` (2) such rebuilds run over the cap;
one more gets the retryable refusal (no rebuild is charged for it) and its conversation stays as it is. The charge is
returned when the excess process is **gone**, not when the rebuild returns: the replaced backend that outlives `close()`, or
the one a failed start left behind, keeps it until it exits; so does a rebuilt vendor binding's first turn. So the
conversations' side of the cap is never passed by more than 2. A rebuild waits on no other admission while it holds the
charge, so it cannot deadlock; two processes that never die keep rebuilds at a full cap refused (retryably) until
something else frees a slot. Branches and recoveries are one more conversation, as before.
A continuation whose client changed its tools (#121) is such a replacement too, and is never charged to the rebuild budget.

### Side-query lane

Tool-less side queries of child runs (`routing.side_query_model`: the permission classifier) may use
`SIDE_LANE_SLOTS` (8, the proposed Air task cap: one classifier per task) slots **outside** the cap. With all in use such
a query takes ordinary room if there is any, else waits up to 15 s for a slot, then gets the retryable refusal. Never
used by a request with any tool declared, by a main session, or by a held conversation; at most 8, so never a bypass.
The memory floor does not apply. Worst case it adds 8 x 255 MB.

### Memory floor (secondary)

`CORTADOS_PROVIDER_MIN_FREE_MB` (default 0: off, behaviour unchanged). The post-mortem rules memory out as that day's limit,
so this is a second line behind the cap. Sampled by the reaper thread (every tick, about 20 s;
`hardware.parse_vm_stat`), never by a request. Below the floor a **new** backend is refused; turns, rebuilds,
recoveries, forks, conversations moved between lanes and the side-query lane are not. An unreadable or old (over 90 s) sample
admits, with a log line: a broken sensor must not stop the provider, and the cap still holds.

## Refusal

HTTP 503 `overloaded_error` with `Retry-After: 15` on both wires, before routing, so before any quota or floor
reservation. Counted by reason (`capacity`, `memory`, `overlap`, `side_lane`) since the provider started.

## Live

`GET /v1/cortados/live` `admission` (and a tile in the dashboard): cap, conversations, weight and its limit, residents
by kind (count and MB), tool-waiting, opening, closing, side lane in use / slots, refusals by reason since when, memory state. Numbers and
fixed words only. Not in the session view or the Office views.

## Proposed interim value for the Air (NOT applied)

    CORTADOS_PROVIDER_MAX_SESSIONS=40
    CORTADOS_PROVIDER_MIN_FREE_MB=1536

- What 40 means: at most 40 conversations **and** at most 40 x 255 = 10,200 MB of resident backends (side lane and
  overlaps beside it). The value follows from the count reading: the goal of 20 Claude + 20 Codex is 40 conversations,
  7,160 MB by weight, 70 % of its budget; the other 3,040 MB are what one-shots, searches and vendor turns can use. By
  weight alone that 7,160 MB would be N = 28 (28 x 255 = 7,140), which the count reading would turn into 28
  conversations of any kind: too few for the mix. A weight-only unit is ESCALATE 1.
- 40 conversations = the post-mortem's start of 20 Claude + 20 Codex: 20 x 255 + 20 x 103 = 7,160 MB by the weights
  (it says 6.9 GB without shims). The container PRD's section 4.1 saw 28 Claude bridges (5.3 GiB) + 13 Codex (1.1 GiB)
  = 41 on 2026-12-01, so an ordinary busy day fits after retiring one idle conversation.
- At the incident's mix (40 % Claude) 40 is 16 + 24 = 6,552 MB. Worst case, all Claude: 10,200 MB, plus 8 side queries
  and 2 overlaps 12,750 MB. That passes the post-mortem's 11.5 GB for backends, so an all-Claude, all-lanes-full moment is what
  the floor is for. By the PRD's 194 MB per Claude bridge the same worst case is about 9.7 GB.
- At the observed peak (49 + 74 = 123) it would have refused, or made room for by retiring, 83 conversations.
  The limit that day was CPU; at about 8 tasks (0.95 GB per task, 1.5 Claude + 2 Codex each = 28 conversations) 40 leaves 12.
- **Apply (owner):** both lines in the Air's `provider.env`, restart at a quiet moment.
- **Roll back:** remove both lines and restart: 128 and no floor again. No state is kept.

## Acceptance

    env -u CORTADOS_CHILD_TASK -u CORTADOS_WHOLE_SESSION -u CORTADOS_DELEGATE_BUDGET CORTADOS_HOME=$(mktemp -d) \
      CORTADOS_TASKS_DIR=$(mktemp -d) CORTADOS_VENDOR_LANES_CONFIG=/nonexistent CORTADOS_SCARCITY_REFRESH=off \
      python3 -B -m unittest tests.test_backend_admission tests.test_run_ended tests.test_provider \
      tests.test_provider_codex tests.test_provider_routing tests.test_live
