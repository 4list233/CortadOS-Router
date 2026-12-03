# Multi-host CortadOS: one stack, distributed execution

**Status: DESIGN ONLY — proposal, not permission to deploy.** Author task
`t20261202205718-33937c7c`, 2026-12-02; source baseline
`5603669dc5bc72b5a5de896b55c13c8687abbdc8`. No code, credentials, live configuration,
other-host access, or service restart is part of this change.

**Amendment 1 (task `t20261202212528-a11c4717`, 2026-12-02)** answers the independent
review `t20261202212108-d72c1d24` (REQUEST_CHANGES), recorded verbatim in
[MULTIHOST-BACKENDS-REVIEW-1.md](MULTIHOST-BACKENDS-REVIEW-1.md). Every finding 1–19 is
answered in §13 (change made, or rebuttal with a code reference); each claim was checked
against the code at `5603669` before it was accepted. The amendment also incorporates
[POSTMORTEM-AIR-OVERLOAD-2026-12-02.md](POSTMORTEM-AIR-OVERLOAD-2026-12-02.md) (branch
`postmortem-air-overload-20261202@575be3c`, not yet merged) into §9 and §11. Owner
decisions of 2026-12-02 that this amendment records and does not reopen: Air child-task
cap **8** (being set on `feat-host-toggle-cap`); Studio **on, cap 1**; every machine can
host; deliver-then-wipe; Docker kept for the PC. Where the review disagreed with one of
them, the disagreement is kept as a risk with its evidence for the owner to revisit
(§12 "Recorded risks"), not as a change.

## 1. Outcome, authority and acceptance

**[FIXED, owner 2026-12-02, including scope expansion]** Every machine can install
and run the same CortadOS stack as the Air. Enabling hosting lets spare compute on
the Studio, Pro and Windows PC take load. The Air remains the main/default host;
the Studio must stay capped to protect S1. Keep Docker for the heterogeneous fleet:
the PC (32 GB RAM, RTX 3060 with 12 GB VRAM) runs the stack in Linux/Docker using
the same image family as #138. This is not three unrelated router installations.

A **task runner** runs the coding agent and its tools. A **conversation backend**
runs the vendor CLI that supplies model answers to that agent. A task can create
many conversations (including classifier/side queries), and a conversation can own
several OS processes. Task count, conversation count and process count are not
interchangeable units. Moving only task runners cannot fix Air backend overload.

Proposal: identical deployable software, with configurable roles, **one active
control authority on the Air and backend/task execution on enabled hosts**. A host's
own provider process, where one runs, is a **regional provider** (option (a′), §2): it
owns its backends and conversation registry but takes every routing and accounting
decision from the Air. The "forwarding facade" role of the first draft is dropped:
`provider_url` already points the Pro and the Studio at the Air (`tables/exec-hosts.example.json`,
`child_tasks._apply_host_env`), so a forwarding hop would add latency and no capacity
(review finding 1). This delivers duplicate installations and distributed compute, not
active-active control-plane availability. If “duplicate” means autonomous routing
during an Air outage, that is decision E1 below; this proposal does not quietly
promise it.

Before any of the architecture below, the cheaper relief that exists in today's code
comes first (§11 slices R and B): the post-mortem found that the 2026-12-02 overload
was CPU starvation and a provider accept backlog of 5, not memory, and that the
provider already has a backend admission owner (`MAX_SESSIONS`, §5.1) with named
gaps. This design extends those; it does not start with a new platform.

Acceptance for this document (from the worktree, no live state):

```sh
test -s docs/MULTIHOST-BACKENDS.md
git diff --check
env -u CORTADOS_CHILD_TASK -u CORTADOS_WHOLE_SESSION -u CORTADOS_DELEGATE_BUDGET \
  CORTADOS_HOME=$(mktemp -d) CORTADOS_TASKS_DIR=$(mktemp -d) \
  CORTADOS_SCARCITY_REFRESH=off python3 -B cortados_router/core.py table
```

Independent review must check options, state, logins, switches/caps, dependencies,
security, migration/acceptance and estimates, including the Windows expansion.
These are document acceptance checks, not proof of an implemented scheduler.
Implementation slices follow the engineering standard's spec → focused tests →
full regression → separate verifier/reviewer chain; this worker cannot approve them.

### Inputs and conflicting contracts

- Current [provider contract](PROVIDER-PLAN.md), [router design](ROUTER-DESIGN.md),
  [nested-task rules](NESTED-TASKS.md), [README](../README.md) and AGENTS.md.
- `feat-host-toggle-cap@95fe8390f40fa8c23a3cdc21481f805fe54fcd12`,
  `docs/HOST-TASK-ADMISSION.md` and `cortados_router/task_admission.py` (in review,
  not present on this baseline): host-local flock, persistent switch, task counting,
  **refuses, never queues or redirects** (`task_admission.guard`). Three facts of that
  branch bear on Air load (review finding 10): its example leaves the Air at
  `max_concurrent_tasks: null` (uncapped), its doc changes nested workers' default host
  from the implicit `here` to the configured default (the Air), and its “Air sole
  powerhouse / Studio local-model only” wording conflicts with the later owner decision
  above. The owner has since set the **Air cap to 8** on that branch (fix round in
  flight, 2026-12-02); the nested-default change stays recorded as a risk in §12. Do
  not reinterpret its existing fields silently.
- `design-107-restart-survival@410ed8f407332785cb44997cd4b67ca938b5f58b`: not only a
  contract (review finding 17). The branch contains `cortados_router/provider/recovery.py`
  (slice 1a, durable between-turn recovery, **off by default**), the SIGTERM drain
  (slice 1b, flag on only), `tests/test_restart_survival.py` with the
  `tests/fixtures/restart_provider.py` fixture, and `docs/RESTART-SURVIVAL-107.md`. Its
  slice 1 is a buildable, test-covered dependency awaiting review/merge; the broader
  architecture in its document is not approved.
- `fix-110-concurrent-suite-kill-r2`: its head `ef5d319` is a WIP commit ("unfinished
  work of t20261202175140-43ac45c2", a batch that died on a backend exit during the
  incident); the red tests for pid reuse and unbounded `_stop_group` waits (`871460e`)
  are in, the fix is not. [#110](https://github.com/4list233/CortadOS-Router/issues/110)
  is about suites killing each other, **not** a per-host suite limit; the limit is
  separate work (§9, §11 slice R).
- [#103](https://github.com/4list233/CortadOS-Router/issues/103): backend pressure
  (the post-mortem asks to retitle it: CPU and queueing, not only memory) and the
  separate Codex TLS issue; [#138](https://github.com/4list233/CortadOS-Router/issues/138)
  and [hybrid container PRD](PRD-HYBRID-HARNESS-CONTAINERS.md), especially §§4.1,
  4.7, 10. The latter is the image, isolation and container-capacity owner, and §4.1
  holds the only measured Air sizing (28 Claude bridges = 5.3 GiB, 13 Codex app-servers
  = 1.1 GiB on 2026-12-01).
- [POSTMORTEM-AIR-OVERLOAD-2026-12-02.md](POSTMORTEM-AIR-OVERLOAD-2026-12-02.md)
  (`postmortem-air-overload-20261202@575be3c`): findings, sizing model and ranked
  fixes, used in §9 and §11.
- [PC runbook](runbooks/PC-RTX3060-ENROLLMENT.md) (checked 2026-11-23/24): WSL was
  removed by the owner (reinstalling is `[ESCALATE]`); with Strata's 35B loaded
  18.75 GiB of experts sit in host RAM and **0.4 GiB was free**; the PC was asleep or
  off when checked; sshd's job object kills runners when the ssh call returns; it
  recommends against making the PC an execution host now. The later owner decision
  (every machine hosts, Docker kept for the PC) supersedes that recommendation, not the
  measurements (§7, E10).
- [Studio runbook](runbooks/STUDIO-ENROLLMENT.md): the Studio holds a provider token
  that is accepted on an owner-only view (§8). [#116](https://github.com/4list233/CortadOS-Router/issues/116):
  the S1 latency guard failed to trigger on 2026-11-14 (63 % of decisions degraded,
  swap in use); its fix branch `fix/s1-latency-contention` is live on the Studio with
  independent review pending.
- [Local resources](LOCAL-RESOURCES.md), `node_policy.py`, `local_gate.py` and
  `exec_hosts.py`: existing host identity, policy, refusal and transport patterns.
- Engineering standard `standards/00-ENGINEERING-STANDARD.md` §§1,2,4–6 and
  `standards/01-QA-GATES.md` §2 (documentation-only checks), from
  `~/code/Ai-Coding-std-workflow`; `~/code/cortados-stack/cstack/LIFECYCLE.md` §§2–3.

**Naming correction:** the current Pro local backend is Ollama/vllm-mlx; **Strata
is the Windows PC backend**, not the Pro's. Neither local-model lane is replaced
by the proposed conversation-worker service.

## 2. Options and recommendation

| Option | Benefits | Costs / failure modes | Decision |
|---|---|---|---|
| (a) Full independent provider per host, each with its own routing and accounting; children use the local provider | Small launch change (`exec_hosts.Host.provider_url` already exists); local traffic and local failure domains | Independent scarcity controllers spend the same account more than once; the API ledger cannot be copied safely; usage and Office fragment. Shared network SQLite/flock is not a fix | Reject |
| **(a′) Regional provider per host, one central authority on the Air** | Each host runs today's `server.py` unchanged in shape: its own `Registry`, bridge, shim, tool waits, replay and rebuild. Routing and accounting already enter `Registry` through **11 callbacks** set in `serve()` (`server.py:5255-5290`): `router`, `executed`, `log_outcome`, `log_tokens`, `floor_turn`, `floor_search`, `floor_release`, `refusal_route`, `local_recheck`, `sensitive_cloud`, `route_note`. On a regional host those become authenticated RPCs to the Air; the Air stays the only spender. The API-credit and local lanes are proxied to the Air. No remote turn/event/tool-result protocol and no event buffers; an Air restart need not kill regional conversations (their backends and histories are local) | Not free: direct `core` calls outside the callbacks (`_route_headroom` → `core.headroom_pct_for`, `server.py:835`; `core.account_row` at `server.py:1042`), the search lane's own floor path, `vendor_lanes_config`, run records / Office / Live aggregation, absolute `config_dir` / `codex_home` in routes (host-local resolution needed), idempotent accounting (§4), and the policy for a turn when the Air is unreachable (fail closed: no new route; a bound continuation may finish its dispatched turn). Scarcity readings are still sampled on the Air only | **Recommend** for backends on other Macs, after relief and residency (§11) |
| (b) One front provider with remote backend workers | Keeps one wire identity; worker hosts can come/go | Requires a bidirectional, authenticated turn/event/tool-result protocol, bounded event buffers, admission and recovery fencing (§3); the Air front is a single point of failure for every conversation and a per-turn CPU hop on the host the post-mortem found CPU-starved | Defer; decide against (a′) on slice B's measurements |
| (c) Same package everywhere, one elected-by-configuration control role | One install/config model | ~~Facade~~ dropped: `provider_url` already points the Pro and Studio at the Air, so a forwarding hop adds no capacity | Deployment shape of (a′) or (b), **not** consensus/election |
| (d) Move tasks to native vendor harnesses / containers only | #138 can remove some nested client/backend duplication and hard-bound task resources | Changes harness semantics, does not cover desktop clients or all routed/side-query calls, and containers alone do not distribute provider processes | Complement, not replacement |

**Why (a′) and not (b).** The first draft rejected (a) for "continuation breaks when
clients move" and "scarcity spent twice". Neither applies to (a′): a child task keeps
one `provider_url` for life (`child_tasks._apply_host_env`, set once from the host
entry when the runner starts), so a conversation never moves between regional
providers; and the Air's central decision is the single scarcity controller. What (a′)
leaves open is honest: a regional provider cannot route or account on its own, so an
Air outage stops new turns everywhere (same as (b)); a continuation already bound to a
local backend may finish the turn it has dispatched and must then refuse until the Air
answers. Effort (judgement, same basis as §11): (a′) **7–11 days** for the RPC
surface, the direct-call cleanup, idempotent accounting ingestion and the aggregation
views, against **11–18 days** for (b)'s S2–S4 (seam, remote protocol, placement) in the
first draft. (a′) also keeps the Office/Live/run-record aggregation cost, which (b)
would have too. What (b) buys that (a′) does not: one registry (no per-host `MAX_SESSIONS`
split) and placing a *backend* on a host other than the task's. Under (a′) a backend
runs where the task's provider runs, so backend placement **is** task placement; that
is acceptable because the post-mortem's sizing (§9) charges backends to the task's host
anyway ("where a backend runs is the provider's host, not the task's").

The same router revision/package runs on each host. `control` is enabled on exactly
one host; `regional-provider` and `task-runner` are available on all eligible hosts.
The Studio also retains its existing `scorer` role. “Hosting off” gates **new
execution**, not administrative status, draining tools, or the Air control API.
Turning the Air off for hosting therefore does not disable the fleet's router. Whether
"off on the Air" also stops Air **backends** for tasks running elsewhere is E13; the
recommendation is yes, by draining (no new conversation for a run whose task is not on
the Air), since those backends are the load the toggle exists to shed.
No automatic control promotion, shared writable state volume, or round-robin HTTP
load balancer is introduced. A future promotion requires old authority fencing,
quiesced state transfer, credential scope rotation and independent recovery tests.

## 3. Execution boundary and wire protocol

**Scope after amendment 1.** This section is the contract for option (b). It is kept
because (b) remains the fallback if (a′)'s pilot shows the regional split costs more
than it saves, and because its fencing rules (no second launch on an ambiguous start,
release only after confirmed exit) apply to (a′)'s run-ended release too. Under (a′)
the remote surface is smaller: the 11 `Registry` callbacks as authenticated RPCs
(request digest + idempotency key per call, §4), the proxied API-credit and local
lanes, a `run ended` release (§5.2) and the metadata feeds (run records, Office, Live).
No `turn`/`events`/`tool_result` operations cross hosts; tools run on the task's host,
which is also its provider's host.

Keep `server.Wire`, `Registry.find`/replay/rebuild/branch semantics and
`routing.py` at the front. Introduce a transport implementation of the existing
`BridgeSession` / `CodexSession` contract, rather than a second router inside each
worker. The local implementation uses the same interface; no separate unguarded
Air spawn path remains. Stateless Cursor/agy and `search_lane` also acquire worker
admission: side queries and WebSearch must not become cap bypasses.

The worker owns spawn, scratch directories, CLI pipes, shim, deadlines, exit
observation and process-tree cleanup. It accepts a **resolved** vendor/model/account
binding, not a prompt asking it to choose a model. Built-in project tools remain
disabled for provider backends. A tool request travels worker → front → original
client; its result returns by the exact tool-use ID. It never runs on the backend
host. The existing narrowly scoped WebSearch exception remains explicit.

Proposed versioned service (names below are contract vocabulary, not existing APIs):

| Operation | Required identity / result | Mutation and retry contract |
|---|---|---|
| `capabilities`, `readiness`, `status` | Host ID, boot ID, protocol, revision/image digest, policy revision, lane/account readiness, capacities, sample age | Metadata only; never probes vendor CLIs on each scheduling request |
| `reserve/open` | Front authority epoch, conversation ID, allocation ID, requested resource vector, binding, deadline, schema hash | Persist reservation under host admission lock before spawn; same ID + same digest returns same allocation; different digest refuses |
| `turn`, `tool_result` | Allocation generation, turn sequence, request digest, exact tool-call ID | One active turn per conversation. Duplicate input reconciles by ID; mismatched duplicates refuse, not dispatch twice |
| `events`, `ack` | Ordered event sequence and turn ID; reply/usage/exit events | Bounded flow control; front acknowledges only after its durable commit where #107 applies; reconnect never invents a successful reply |
| `close/cancel`, `inspect` | Allocation ID and generation; explicit terminal or unknown status | Tombstone unknown IDs; cancellation is idempotent; release only after actual process/container exit confirmation |

Never accept arbitrary executable, shell text, environment, callback URL or local
path from this protocol. Bindings refer to configured credential IDs and installed
binaries, resolved locally. Worker capability versions are negotiated **before**
reservation. A stale worker refuses, not executes an approximate protocol.

A launch timeout is ambiguous: inspect/cancel the same allocation on the same
host; do not launch a second one elsewhere. The front records host/allocation
before dispatch, and serializes ownership using its existing conversation locks.
Worker journals contain allocation identity, process identity (PID + start time,
process group / container ID), epoch and lifecycle, not a second conversation
registry. An incremented front epoch cannot seize a running allocation by merely
asserting a newer number: the worker must fence the old controller, confirm the
old process tree stopped, and acknowledge the fence before reallocation. Authority
authentication and generation checks are both necessary.

Initial release has **no remote process reattachment promise**. After a front
restart, #107 may rebuild a committed conversation only after its old allocation
is fenced and confirmed stopped. If the old host cannot confirm, continuation is
blocked/unknown, not duplicated. Native same-process reattachment needs a later
explicit contract. The worker continues bounded already-dispatched inference when
a control connection drops, but never executes client tools or starts another turn
without the current authority. Existing turn/tool deadlines bound cleanup; it
retains terminal metadata for reconciliation. Event buffers have explicit byte/time
budgets approved before implementation; overflow fails the turn, never truncates
it into a successful answer (E7).

## 4. State ownership — do not copy the Air's writable home

“Single-writer” here means one **logical owning service/host**, not a claim that
today's provider has only one thread or every store already has one OS writer.
Existing local locking remains necessary. Every new remote ingestion is validated,
idempotent and behind the owning interface; no worker directly mounts control data.

| Store / view | Classification and owner | Multi-host access and recovery |
|---|---|---|
| `router.db`: routes, outcomes, tokens | Canonical route/accounting history, Air control-side writers through existing `core`/`router_db` APIs | Front assigns route/turn IDs; workers submit usage/outcome events. Unique event keys make retries once-only. Existing local query-only readers remain; remote readers use authenticated views, never SQLite over a share |
| `scarcity.json`, standardized usage, v2 controller state | Usage observations/projections and controller state, Air sampler/controller | One scheduled probe owner per `(vendor, account, pool)`; host readiness is not another quota pool. A designated remote probe may report evidence to Air, never independently adjust quota state. Retain source/time/reset; stale/error stays unknown under existing routing policy |
| Unit-cost learning and subscription usage reservations/ledgers | Air accounting owner | Reserve before dispatch and settle once by route + turn + attempt. Same login on three hosts is **one** budget. Missing usage is explicitly unknown/held, not zero; reconciliation never guesses a refund |
| API-credit ledger and API keys | Canonical spend authority, Air `api_credits.py` | Keep reserve/settle/reconcile and API execution on Air initially. Local `flock` protects that single local ledger; it is not a distributed lock. No ledger copy or API key in workers. Outage fails closed; existing audited reconcile resolves uncertain holds |
| Conversation registry and #107 recovery DB | Front-only live canonical binding and durable recovery anchors | Worker placement extends binding with host/allocation/generation and logical credential ID. Client scope, wire, history/replay and rebuild budget remain front-owned. Back up only quiesced, consistent stores; never run two fronts on copies |
| Host admission / switch / allocation journal | Canonical per-host execution truth, that host's admission service | Front uses status to plan, but only host grants a reservation. Lost host is unknown. No remote requester can free its slot based on heartbeat expiry |
| Task metadata, workspace/export and child lifecycle | Executing host runner owns originals | Existing `exec_hosts`/`child_tasks` RPC, requester stubs, tombstones and recovery refs stay authoritative. Forward metadata with host + task ID; preserve depth/parent identity across placement |
| Codex transcripts and evidence | Append-only evidence, existing transcript owner retained at front | Front writes canonical redacted transcript from validated events, once per event; worker scratch is private/ephemeral and never treated as canonical transcript. Crash gaps are reported, not reconstructed as observed output |
| Office, Live, tasks view, work-split tokens | Read projections at Air | Join by existing origin/run/conversation/route IDs, add execution-host vs backend-host separately. Deduplicate worker and host-heartbeat reports; never count both as new tokens. Per-session scope remains enforced |

**Named prerequisite: idempotent accounting (review finding 8).** Today's writers are
additive with no event key. `core.log_tokens` (`core.py:2170-2197`) runs
`UPDATE routes SET tok_input = COALESCE(tok_input,0) + ? ... tok_turns = tok_turns + 1`,
so a retried RPC that reached the Air but whose reply was lost **double-counts** the
turn's tokens. `core.log_outcome` and `core.log_execution` need the same audit before
any remote caller exists. Required before (a′)'s first remote accounting call:
a `(turn_id, event_id)` uniqueness table (or an `accounting_events` journal keyed by
the caller-chosen event id) consulted inside the same write transaction, a migration
for `router.db`, and a per-host monotonic event sequence so the Air can detect a gap
(reported, never filled in). Estimate: 1–2 days, inside slice A (§11). The quota floor
(`floor_turn` / `floor_release`) has the same problem in the other direction: a floor
reserved for a regional host that then partitions must **expire** by its turn deadline
(`TURN_TIMEOUT_S` + `CALL_SLACK_S`) and be reconciled when the host reports the turn's
end, never held indefinitely and never released on a heartbeat guess.

Workers retain bounded unacknowledged **metadata** accounting events durably for
resend after connectivity returns. If that spool cannot accept another event,
stop new dispatch; do not lose billed usage silently. Transcript bodies/replies are
not made durable on workers by this proposal; durable replay payloads require the
separate #107 decision. Front outage makes new routing unavailable. Cached Live
views carry `as_of`, `status`, `errors`; stale host information never claims room.

Account and model choice remains S1 + existing scarcity, eligibility, review-model
exclusions, pin and hard-rule policies. Execution-host choice is a second dimension.
Capacity cannot promote a model below its required band or undo the degraded-S1
non-Claude invariant. Only routes with at least one eligible ready host are offered
for new selection; if that capacity races away, bounded reselection before dispatch
may try another eligible binding according to existing policy, with recorded reason.
After dispatch/continuation, the frozen binding and existing explicitly permitted
lane-move exceptions govern; no new silent cross-account fallback.

## 5. One host configuration and one admission owner

### 5.1 Today's backend admission owner: `MAX_SESSIONS`, and its gaps

The provider already caps held conversations (review finding 2): `MAX_SESSIONS` (env
`CORTADOS_PROVIDER_MAX_SESSIONS`, default 128, `server.py:82`; PROVIDER-PLAN.md "128").
`Registry.reserve_opening` (`server.py:1109-1119`) reserves a slot **before routing can
reserve quota** (`route_new`, `server.py:1197`); at the cap `_retire_for_room_locked`
retires recoverable conversations idle over `PRESSURE_MIN_IDLE_S` = 120 s, longest idle
first, and only when none can be retired it raises `UnservedProvider`, which the handler
returns as a **retryable 503 `overloaded_error`** (`server.py:3490-3491`). Any new
backend cap **extends this owner**; a second counter is refused by this design. Its gaps,
each a named work item of slice B (§11):

| Gap | Where | Effect today |
|---|---|---|
| One-shot and side queries are never counted | `keep=not one_shot` (`server.py:3439`, `3490`); `Registry.new` reserves only when `keep` | A classifier/side query spawns a CLI outside the cap; the cap cannot protect the host from them, and (the other way round) a cap that later counts them must keep a reserve or they deadlock Bash approval (#166, finding 14) |
| The search lane spawns separately | `search_lane.run` → `subprocess.Popen` (`search_lane.py:210`), its own slot lock, not `reserve_opening` | WebSearch CLIs are outside the cap |
| Local, API and vendor sessions count | `_new` creates `LocalSession` / API / vendor sessions under the same `keep` | A slot is spent on a conversation with no resident CLI; the cap over-counts them and under-counts CLIs |
| A superseding rebuild skips the cap check | `server.py:1621`: `self._opening += 1` "one-for-one replacement: the cap is not re-checked" | Old plus new backend coexist briefly above the cap |
| Tool-waiting sessions are never retired | `_retire_for_room_locked` excludes `awaiting_tool_result` | A full house of tool waits returns 503s to every new conversation |
| Pressure retirement spends rebuild budget | `_recovery_left_locked`: a lineage at `REBUILD_MAX` = 5 is never retired; a retired one's return costs a rebuild | The cap can neither make room from, nor fully protect, long lineages |
| The unit is a session, not memory or CPU | count only | The incident's ~123 processes may have sat under 128; processes are not sessions, so 128 bounded nothing that mattered |

### 5.2 Backend residency and the run-ended release

Residency is a likely main multiplier (review finding 3), confirmed in code:

- A finished run's backends wait out `IDLE_S` = 1800 s (`timeouts.py`); nothing in the
  reaper releases a conversation when its run ends.
- The reaper's TTL is `effective_tool_wait(idle_s, TOOL_WAIT_S)` = **3 h** when the
  session is `awaiting` a tool result **or** is a `child` run (`server.py:1934`:
  `if (awaiting or child)`). A tool-waiting backend therefore gets 3 h even after its run
  ended or was cancelled; the `awaiting` branch does not consult the run's state at all.
- `child` is true when the run id is not in the host's own `child-tasks.jsonl`
  (`_ended_runs_from_log`, `server.py:938-945`) and the conversation's first request is
  within `CHILD_RUN_MAX_S` = max(3 h, 6 h) = **6 h** (`server.py:147`). A task running on
  the Pro or Studio never appears in the Air's log, so **moving tasks to other hosts
  today makes their idle backends stay on the Air up to 3 h instead of 30 min**, for up
  to 6 h after the run's first request. The post-mortem's 21:24 sample (30 idle codex
  app-servers = 3.1 GB) is this effect.
- The hard bound is the child's own run cap (3 h, 6 h for a sub-orchestrator) plus 3 h
  idle: a backend can outlive its task by hours.

Fix, the first code slice after relief (slice B): an authenticated, idempotent
**`run ended`** release — `POST /v1/cortados/runs/<id>/ended` with the terminal state
and the host's identity — sent by the runner (`child_tasks.py`, which already knows
`CORTADOS_PROVIDER_URL` and the host's provider token) at every exit path including
cancel and the run-time cap, and by the daily reconciliation pass for runs whose runner
died. On receipt the registry closes every conversation carrying that `x-cortados-run-id`
(tool-waiting ones included: the task that would send the tool result is gone) and
records the id in `ended_runs` so a late request for it gets the existing terminal
"conversation no longer held" 400, never a rebuild. Duplicate posts are no-ops; a post
for an unknown run id is recorded and answered 200 (the run may be on another regional
provider). Until scoped tokens exist (§8) the call uses the host's provider token;
scoping it is slice T. Acceptance: a remote or cancelled run leaves zero backends within
one reaper period (60 s). Codex idle residency also needs its own shorter life (post-mortem
fix 7): an app-server with no conversation turn for `IDLE_S` is retired regardless of
run state.

### 5.3 Interim caps from measured evidence, and what the first cap must hold

The owner has set the **Air child-task cap to 8** (`feat-host-toggle-cap`). Backends
need their own cap on the same host, because a task cap elsewhere does not count the
Air's backends. Evidence for an interim backend cap (E12), none of it a measurement of
the peak: PRD §4.1 (2026-12-01: 28 Claude bridges = 5.3 GiB ≈ 190 MiB each, 13 Codex
app-servers = 1.1 GiB ≈ 85 MiB each); the post-mortem's 21:24 sample (claude backend
244 MB RSS, codex 103 MB, idle CPU ≈ 0); scaled to the incident's 49 + 74 that is
≈ 9 + 6 ≈ **15–16 GiB on a 16 GiB machine** (RSS double-counts shared pages, so an upper
bound). The post-mortem proposes **about 20 claude + 20 codex live backends** (6.9 GB by
RSS) and notes `MAX_SESSIONS` = 128 bounds nothing at that scale. Recommendation for
E12: set `CORTADOS_PROVIDER_MAX_SESSIONS` to **40–48 only after** the task cap is live
and the run-ended release exists (at 40 a full house of tool waits returns 503s, so
watch the refusal count in Live), then replace the count with slice B's weighted
admission. The restart that applies it waits until no child task runs.

The first cap (slice B) must contain two things or it creates a deadlock the incident
already showed (review finding 14; #166: 166 Bash/tool denials on 2026-12-02 when the
auto-mode classifier timed out): a **reserved side-query lane** (a small count, say 4,
that only one-shot classifier/side queries may take, so a full house of conversations
cannot deny a Bash approval), and **parent headroom** (a sub-orchestrator holds a
tool-waiting backend while its workers each need a slot; admission must keep room for
at least one worker conversation per waiting parent or refuse the parent's workers
with a visible reason, never silently). Both belong in the first cap, not in E2 later.

### 5.4 Manifest rollout order

`exec_hosts.Host` rejects unknown fields (`exec_hosts.py:73-82`:
`unknown field(s) ...; known: ...`) and every machine installs the **same** file. Adding
a field to the shared file before every checkout is upgraded makes `start_task` fail on
the old hosts (review finding 9). Rule: **code first, config second** — merge and deploy
the reader on every host, then add the field; or put new fleet fields in a separate file
the old reader never opens. `feat-host-toggle-cap` already follows the pattern for its
own fields through the `host-task-admission` capability (an older host is refused, not
trusted); the new fields below use the same capability check.

### 5.5 The fleet manifest

Extend `exec-hosts.json` as the canonical **nonsecret fleet manifest**, not a second
host inventory. Existing local-model configuration still owns model identity,
context/KV policy and GPU settings; reference its node ID instead of copying it.
A schema-versioned extension would describe, per host:

- stable ID, native OS / Linux runtime, architecture and installed image/revision;
- roles, control endpoint, worker endpoint, existing task RPC locator and capabilities;
- existing `hosting_enabled` and host-owned persistent switch override;
- `max_concurrent_tasks` (existing meaning), proposed `max_resident_backends`,
  `max_active_backend_turns`, aggregate memory/CPU budget and protected host reserve;
- task/container resource requests, backend-family resource requests, linked local
  node and owner-activity policy; credential **references**, never secret bytes.

These are proposed schema fields, not a copy-paste live config. Manifest digest
and policy revision are advertised. A different revision, absent required cap,
unreadable switch or stale resource sample removes eligibility. No default
“uncapped everywhere” is inferred from the old null Air task cap.

**[ESCALATE E2] Cap semantics.** Recommend one host-owned admission coordinator,
one switch and aggregate byte/CPU budget, with separate task/backend counters.
Do not reinterpret `max_concurrent_tasks` to count CLI children: a task holding the
last slot could deadlock waiting for its first backend. A literal combined slot cap
needs a new approved unit and migration. Keep old fields stable until decided.

Extend/adopt `task_admission.guard` and #138's reservation primitives, not another
uncoordinated lock/counter. Existing task records remain the task-count truth;
backend allocation records own backend counts; the coordinator owns the aggregate
reservation transaction. #138's container ledger remains the container budget
owner under it. Define one lock order (host admission before container admission),
never hold either during network calls, and make reserve/launch/rollback/reconcile
idempotent. A containerized backend is counted once as backend memory and once in
its relevant count cap, **not twice** in the aggregate memory sum. Gate containers
inherit their task reservation as #138 specifies.

Resident backends, including idle/tool-waiting ones, consume memory/count until
confirmed retired. Active-turn CPU reservations are additional pressure checks,
not permission to forget idle RSS. Reserve for warm startup, shims, app-server
children, search and safety side queries. Do not reserve merely “one PID”. A
rebuild may temporarily need old plus new reservations; retire-confirm-first when
both do not fit. API/local sessions consume front resources but not a phantom
vendor backend slot; local inference continues to use its existing governor.

Turning hosting off or lowering a cap drains existing allocations and blocks new
ones; it never kills admitted tasks as a side effect. Existing same-allocation turns
may continue within their reservation and policy. PC full-screen policy differs
as described below. Do not promise immediate resource release from an off switch.
Emergency cancel is separate and explicit. No automatic eviction of a tool-waiting
conversation to make capacity: existing safe reaping/recovery eligibility still
applies, with remote exit confirmation before release.

### Capacity-based placement

1. Honor explicit `host` / `here` for task placement. Browser, connectors, local
   files, OS and worktree requirements constrain eligible hosts. A Pro-only file
   task cannot silently move to Linux. Backend placement can be independent because
   its project tools stay on that task's host.
2. For auto placement, filter by switch, owner policy, fresh health, protocol,
   installed capabilities, credential readiness and fitting resource requests.
3. Prefer Air **while it has measured headroom**, not until the OS swaps or kills.
   Then choose among eligible Studio/Pro/PC by normalized remaining memory/CPU
   headroom after reserves; retain existing placement for continuations. Log the
   candidate reasons and selected backend host separately from selected model.
4. Request a host-owned reservation. Stale advisory room is not a grant. A definite
   pre-spawn refusal permits trying another eligible host; an ambiguous start does
   not. Keep a bounded attempt/deadline budget; never ping-pong forever.
5. If none fits, expose `capacity_unavailable`/queued status, not `backend_exited`.
   **E3** must settle frontend waiting policy before activation. #138's approved
   per-host strict-FIFO queue and explicit task-host refusal are not silently changed
   by an automatic fleet backlog. Once queued/reserved at a host, don't enqueue the
   same operation on a second host.

A sub-orchestrator waiting on workers keeps its resident allocation. Admission must
account for downstream backend needs and report blocked dependencies; it cannot
let waiting parents occupy all budget while children or mandatory safety queries
need that same budget to proceed. E2 includes reserved progress headroom or an
explicit parent-concurrency limit established by measurement. No hardcoded unlimited
classifier bypass. Preserve nested depth/pin restrictions on every host, including
container broker calls where process ancestry cannot cross the namespace boundary.

### Host-specific policy, not host-name special cases

| Host | Proposed deployment / protection |
|---|---|
| Air | Active control + regional provider + task-runner; preferred placement. **Task cap 8 (owner 2026-12-02)**, one full suite at a time (post-mortem: at most 6 tasks while a suite runs), interim backend cap per §5.3. Keep #138's approved 8 GiB host reserve until new measurements justify changing it. The reviewer's 5–6 is a recorded risk (§12) |
| Studio | Same stack plus existing S1. **On, task cap 1 (owner 2026-12-02)**, backends 0 beyond that task's own, **no full suites** (post-mortem sizing: 1 / 0). S1 protection is a dependency, not proven by the count of one: #116's guard failed to trigger on 2026-11-14 (63 % degraded, swap in use) and its fix branch awaits review; until a real `/score` p90 guard is proven, that one task must be light (no suite, no backend-heavy sub-orchestrator), run at low QoS and respect the trainer lock. More subagents also mean more S1 scoring, which no capacity model here covers: S1 throughput is added to S0's measurements. The reviewer's "off until proven" is a recorded risk (§12) |
| Pro | Same stack, native GUI/Keychain capability; owner activity/AC and memory protection. Task cap 2 on the branch (post-mortem sizing says 4 / 1 but "keep 2 until measured"). **Not reachable from the Air today** (§6, E9): tasks start only from the Pro itself. Existing local gate and its switch remain independent |
| Windows PC | Same stack in Linux containers under WSL2 (to be reinstalled: E10), CPU/RAM task/backend worker; post-mortem sizing 8 / 2 with suites in containers **only if Strata's 35B is not resident** (§7). Windows-native policy reporter controls eligibility. GPU is optional local-model capacity, not a requirement for subscription backends |

**[ESCALATE E4, split]** (i) **Interim caps now**: the Air task cap 8 (decided), one
suite per host, the interim `MAX_SESSIONS` of §5.3, Studio 1 / 0, Pro 2 / 1. (ii)
**Measured final caps later**: numeric backend weights, RAM/CPU reserves, Studio S1
latency budget and auto-placement tie-breaks from slice B's measurements; this design
does not select arbitrary safe numbers for (ii). Preserve #116's cited +1 s latency
budget as a dependency to validate, not a claim that a count of one proves it. Small
caps can starve progress; large ones reproduce the overload or scoring delay. Unknown
samples refuse new allocations.

## 6. Duplicate install on macOS and Windows; login readiness

**macOS:** install the same pinned checkout, Python and supported vendor CLI
versions on Air/Studio/Pro. Run the regional provider and runner as explicitly scoped
services in the appropriate user session when Keychain access is required. Use
host-local private data roots and scratch roots; do not rsync Air's writable home.
Start roles disabled until enrollment/preflight passes. #138 containerized tasks
remain an opt-in path until its trial gate; this document does not exempt native
tasks from #138's eventual sandbox requirement.

**The Pro is not reachable (review finding 4).** Its `exec-hosts` entry has no `ssh`
("nothing ssh-es into the laptop", `tables/exec-hosts.example.json`; `exec_hosts.py:14-16`:
an entry without `ssh` is reachable only from the machine it names, refused from
anywhere else). It also sleeps, travels and runs on battery. Automatic placement from
the Air onto the Pro is therefore refused by today's code, and the first draft's S3
"enroll the Pro first" had no transport. The Pro does accept one inbound tailnet
connection already: its local gate (`local_gate.py`, token-checked, `<tailscale-ip>:11435`,
LOCAL-RESOURCES.md), so "no inbound" is a policy the owner chose for tasks, not a
network fact. Two shapes, **E9**: (i) **outbound-only worker** — the Pro's runner polls
the Air for tasks addressed to it (long-poll with the host's scoped token), reports
status by the same channel, and the Air's `start_task` returns `queued-for-host` until
the Pro picks it up or the deadline passes (the stub is settled `start_failed`, never
re-placed); or (ii) an explicit owner decision to allow inbound ssh (or a second
token-checked door beside the gate) to the Pro. Pilot (a′) elsewhere (the Studio, or the
Air itself under a feature flag) if neither is decided.

**Windows:** Windows owns interactive session/full-screen/GPU observations;
WSL2 Linux owns POSIX task processes, flock and Linux paths. Docker Engine in WSL2
is the existing #138 recommendation; do not pretend macOS launchd/Keychain or
native Windows `fcntl` works there. **WSL is not installed**: the owner removed it
(PC runbook §2.1), and reinstalling it is `[ESCALATE]` (E10). The runbook's B3 row lists
the operating work that comes with it: keep the distro alive between calls (systemd,
`vmIdleTimeout`, unverified on this build), mirrored networking or Tailscale inside
WSL, a second OS to patch, and the WSL VM's memory limit competing with Strata's
18.75 GiB of host-RAM experts. Runners started over Windows sshd die with the ssh
session (sshd's job object, runbook §4); with WSL the runner lives inside the distro and
the Linux `sshd` or a resident service, not Windows sshd, starts it. The PC was asleep
or off when checked (runbook §2.1): `powercfg` standby/hibernate off on AC, Tailscale
"run unattended", and wake/sleep reconciliation (a task on a host that slept is
`unknown` until the host reports) are enrollment steps, not assumptions. Build the #138 `cortados-task` image family for
linux/amd64 as well as arm64, pinned per-architecture digests. Add reviewed service
entrypoints using that **same image lineage** for the regional provider and runner;
role-specific mounts/egress differ, not a divergent Windows fork. Use Linux volumes
for state/workspaces to preserve locks, permissions and identical-path mounts;
Windows host files and browser automation require explicit separate capabilities.

The trusted launcher outside untrusted task containers owns Docker. Do not put a
Docker socket in any task or backend container. A containerized runner/controller
needs a narrowly scoped host launch broker (or trusted outer WSL service) instead
of Docker-in-Docker or a privileged socket mount. This is a #138 interface extension,
not an implementation already supplied by its child-container stages. Suites run
inside their task's container; service credentials, state and control APIs are not
mounted there. Resource accounting measures Windows host headroom **and** WSL VM
limits; 32 GB physical RAM is not a 32 GB Docker budget. Shutdown/reboot reconciliation
must wait for exact container/process absence before releasing reservations.

### Vendor readiness matrix

| Lane | Per-host requirement | What is refused |
|---|---|---|
| Claude A/B | Separate configured login homes / supported credential mechanism; prove each executing identity maps to the same fleet account ID, not merely the same model | Missing A cannot become B/default silently; inherited OAuth token cannot override an explicit account; no Air-specific path sent to another host |
| Codex | Host-local dedicated `CODEX_HOME`, supported CLI/config and subscription account identity, functioning TLS roots | Wrong account, API-key login, missing/bad home, unsupported binary or TLS failure removes lane readiness; never disable TLS verification |
| Cursor | Supported binary, subscription login and working isolation/preflight for that OS | No assumption that macOS Keychain credentials work in Linux; missing sandbox or login means unavailable |
| agy | Allowed binary version, verified subscription tier, real configuration allowlists/deny-all and fresh-workdir dotenv checks via existing isolation path | No copying arbitrary home/config; first-run/missing settings, wrong tier, unexpected version refuse. Zero auto context ceiling and auto/pin switches remain unchanged |

A host can participate with a subset of ready lanes; enrollment reports each
missing lane and why. Inventory/preflight is cached with bounded freshness; secret
values, account emails and raw homes never enter Live. Routine readiness reads do
not open vendor CLIs. Explicit enrollment/refresh tests perform login and one
routed inference only with approval to spend quota; success proves that **host +
account + lane + version**, not all siblings. Authentication refresh writers must
be serialized locally; copied refresh credentials across hosts may invalidate one
another and need vendor-specific proof. Same fleet account means one shared quota,
not extra entitlement because another machine is logged in.

**[ESCALATE E5, security blocker for Windows vendor workers]** #138 D2 says no
long-lived credentials in containers; D3 allows staged vendor login files, with
that conflict explicitly unresolved. A provider-worker container also needs a
subscription login, so the old native-harness exception would not automatically
cover it. Recommend a named exception for tightly scoped trusted service containers,
separate credential volumes per account, no task mounts, no image-layer secrets,
plus vendor-specific refresh ownership. Alternatively keep authentication/backend
execution outside those containers, which would revise the owner's full-stack-in-
Docker requirement. Do not implement either interpretation without the decision.
Cloud API keys are not a substitute for subscription auth.

## 7. PC owner policy and RTX 3060

**Facts first ([PC runbook](runbooks/PC-RTX3060-ENROLLMENT.md), checked 2026-11-23/24;
review finding 5).** Windows 11 Home, 32 GB DDR4, RTX 3060 12 GB, WSL removed. With
Qwen3.6-35B loaded through Strata, 4.40 GiB of tensors sit on the GPU and **all 18.75 GiB
of experts in host RAM; free RAM measured 0.4 GiB** with the owner's apps open. Session
capacity while that model is resident is therefore about zero; the post-mortem's
"8 tasks / 2 suites" for the PC assumes Windows + Docker ≈ 8 GB and **no resident
model**. The runbook recommended against making the PC an execution host now (a 2–4
week Windows port, or a WSL2 shim the owner removed) and against running Strata and
tasks together. The owner's later decision (every machine hosts, Docker kept for the PC)
supersedes the recommendation, not the physics: **E10** asks the owner to choose, per
period, between Strata resident (local-model node, no tasks) and tasks hosted (Strata
unloaded, `off -FreeGpu`), or a smaller model that leaves the task budget free. CPU
worker budgets subtract whatever local-model RAM is resident at admission time, read
from Strata's own `/v1/vram` and process RSS, never assumed.

Adopt `node_policy.py`'s validated Windows session observations; do not infer
“idle” from WSL `/proc` or a Linux container's lack of a desktop. A privileged,
Windows-native reporter validates each signed-in session's ID/user/logon-bound
activity record, power and GPU observations, then supplies an authenticated,
short-lived **policy verdict** to the Linux admission service. Validate version,
host identity, boot/generation and freshness; stale/missing/forged verdict refuses
new work. A task container cannot write the reporter's evidence or turn hosting on.

Current `windows-idle` is **not** “no keyboard input”: `idle_after_s` is null; it
allows ordinary owner activity and refuses full-screen or another program's GPU
load. Keep those semantics unless changed explicitly. Mirror that policy for
session-host eligibility, including gaming/full-screen refusal. Do not have a
second independent GPU probe misclassify the local model's own work as a game:
the existing gate's quiet-window/unknown rules must be retained or extended in one
owner for multiple consumers, not copied as unconditional checks.

**[ESCALATE E6]** When a game starts, recommend stop new task/backend admissions
and stop new model turns after the current turn, keeping committed conversation
state recoverable; do not kill a coding task or migrate it mid-command. This can
leave an admitted CPU-heavy suite running, so it does not promise immediate game
performance. Owner must choose graceful draining vs explicit cancel/preemption and
whether the PC serving shortcut flips both hosting and local-model switches. Keep
the Pro's local-model switch untouched either way. Instant off/free-GPU for Strata
continues to be a separate existing operation, not a task cancellation API.

The RTX 3060 adds **no GPU benefit to cloud subscription CLI inference**; CPU/RAM
alone make the PC useful for sessions and suites. Its 12 GB VRAM can optionally
serve a fitting, benchmark-qualified quantized local model with context/KV budget
through the existing Strata gate. Do not infer suitability from parameter count
alone; benchmark quality, RAM offload, context and concurrent VRAM consumption.
No GPU passthrough for ordinary backend containers. Local model admission, model
switches and sensitive-route/effect policy remain canonical in the existing local
lane; hosting on is not permission to load a model. CPU worker budgets subtract
any local-model RAM residency and leave game/OS headroom.

## 8. Security and failure containment

- Tailscale ACLs restrict front-to-worker and policy-reporter paths to enrolled
  identities; bind service endpoints to loopback or the intended tailnet interface,
  never public wildcard exposure. Tailnet membership alone is not authorization.
- Use authenticated transport (TLS with verified peer identity over the tailnet or
  an equivalently authenticated fixed tunnel) plus separate host-bound worker
  credentials. Do not forward the owner bearer token to workers, backends, task
  containers or shims. Token rotation/revocation is explicit, logged without bytes.
  **This is a target, not today's state (review finding 11):** the Studio already holds
  a provider token that is accepted on an owner-only view (STUDIO-ENROLLMENT.md
  checklist: "the Studio's provider-token is accepted (200 on an owner-only view)"), and
  every execution host reads the provider token for its children
  (`~/.config/cortados/provider-token`, `exec-hosts.example.json`). Scoped tokens are
  therefore a slice of their own (**slice T**, §11) that lands **before the PC or any new
  machine is enrolled** (E11). The primitive exists: `provider/clients.py` keeps
  per-client tokens with named scopes (`office:read`, `live:read`, `live:heartbeat`
  bound to one `host`, `live:session`). Add scopes `run:ended` (bound to a host: it may
  end only runs that host started), `task:start` for a host's runner traffic, and under
  (a′) `regional:route` / `regional:account` (bound to a host and checked against the
  run's recorded host). Estimate 2–4 days including the enrollment runbooks' rotation
  steps; the owner token stays unchanged and is never installed on a new host.
- Worker credential permits only that host's execution/status protocol; it cannot
  spend API credit, flip owner switches, alter routing tables or read unrelated
  conversations. Per-allocation capabilities bind tool events/results to the
  correct conversation and epoch. Current `BridgeSession.bridge_token` is the
  pattern: private shim token, not the provider owner credential.
- A regional provider forwards authenticated identity without accepting arbitrary Office
  tags as authorization. Metadata heartbeat tokens retain their existing narrow
  scopes; they never become start-work credentials. Cross-host task calls retain
  verified parent/depth identity and review exclusions; a claimed header isn't proof.
- Continue `child_env.py`'s allowlist, `claude_env`, `codex_isolation`, Cursor sandbox
  and `agy_isolation` at the final spawn host. Configured extras are validated, not
  a remote env dictionary. No SSH agent, GitHub token, provider token or API key
  leaks to a backend; cloud base URLs cannot loop the worker back into CortadOS.
- Preserve `effect_boundary.py` and the client-side `boundary_hook.py` checks.
  Backend host placement does not move tool execution or waive the sensitive/local
  boundary. `#138` sandbox/network policy is a separate task-container wall, not a
  replacement for the local model effect boundary or backend no-built-in-tools rule.
- Prompts/tool results traverse front and worker and are private data. Protect
  temporary files, bound transport bodies, redact logs and avoid prompt-bearing
  health endpoints. No source code or secrets in enrollment telemetry.
- Fail closed on bad store, old protocol, wrong account, unknown process ownership
  or stale policy. Never `pkill` by name/command substring; terminate only an owned
  process tree/container with verified identity. This is essential to #110.

## 9. #107, #138, #110 and incident sizing

**#107 on the existing single front.** Status (review finding 17): branch
`design-107-restart-survival@410ed8f` holds `provider/recovery.py` (slice 1a, durable
between-turn recovery, **default off**), the SIGTERM drain (slice 1b, flag on only),
`tests/test_restart_survival.py` and its fixture; it awaits review and merge. Its slice 1
commits anchors before exposing reply bodies, records RUNNING_UNKNOWN before dispatch,
preserves frozen routes and rebuild budgets, and refuses lost replies/inflight-unknown
states. It covers CLI/Codex only, not arbitrary first-turn retries, local/API/vendor
lanes or orphan cleanup. The post-mortem ranks it 14th: it recovers conversations after
a kill or restart; it does not prevent them. Multi-host workers add a new orphan/fencing problem; slice 1 alone
cannot solve it. Extend the frozen binding using logical credential IDs plus the
recorded original host; never apply that host's absolute config path on another.
Cross-host recovery is blocked until old allocation death and account-equivalence
are proven. Broader payload replay/reattachment remains separate design work.

**#138 remains the priority containment work.** Reuse its image, egress broker,
per-task mounts, PID1 ownership, request-sized reservations and trial gates. Do not
wait for the whole fleet scheduler to land a safe Air container slice. Conversely,
containerizing task runners does not cap the provider's native backend fleet.
A host backend cap is a complementary early #103 slice. Windows rollout depends
on Linux compatibility, the Windows policy bridge and credential decision E5;
it cannot be declared ready because an arm64 Mac image built once.

**#110 and the suite limit are two different things (review finding 7).** #110 is
about concurrent suites killing each other (exit 144); its `-r2` branch holds red tests
and a WIP commit, not a fix. **No slice of the first draft built a per-host suite
limit**, and the post-mortem shows instructions alone did not hold: tasks waited on
`/tmp/cortados-air-unittest.lock` or a `pgrep` loop "by convention only, and `pgrep`
matched their own shells". Slice R builds a **host-wide full-suite lock**: one `flock`'d
slot per host with a queue and a recorded owner (pid + start time), taken by workers'
own suite runs **and** by the Stack stop gate, with the wait not consuming the gate's
timeout; **no full suites on the Studio** (its slot count is 0). Prove two independent
complete suites survive together (#110) before any host gets a second slot. “Another
machine” and “Docker” are not proof of a corrected cancellation implementation.

### What the post-mortem found (POSTMORTEM-AIR-OVERLOAD-2026-12-02.md @ 575be3c)

Labels as in the post-mortem: [M] measured, [D] deduced, [I] inferred. Peak
17:36–20:50 EST, provider up throughout, no reboot.

1. **Memory did not kill anything** [M]. All 988 kernel kill records are `idle-exit` of
   Apple daemons; available memory never read below 6.3 GB; no JetsamEvent report.
   #103's "out of memory" explanation does not fit this incident. **CPU was the limit**:
   load 76 / 64 / 47 at 18:37 on 8 cores (fanless, `ThermalPressure 2`), the provider a
   single saturated Python process (one GIL, ≈ 1 core).
2. **The nine `-9` deaths most likely came from our own shim** [D]: `mcp_shim._forward`
   fails closed — one failed loopback `POST /bridge/call` asks the provider to abort,
   and if that fails too it SIGKILLs its claude CLI. The provider listens with a
   **backlog of 5** (`ProviderServer` sets no `request_queue_size`; `local_gate.py:479`
   sets 128); a full backlog made new loopback connections fail after ~7 s in a test
   [M]. The shim tries once, with no retry.
3. **The load came from suites multiplying** [M]: the Stack stop gate runs a full suite
   with a 3600 s limit; under load a suite took 3531–4365 s, so every worker's gate
   timed out and re-ran it (up to 3 attempts) — a feedback loop. Timed-out gate suites
   may linger (`subprocess.run(shell=True, timeout=…)` kills the shell only) [I].
4. **Classifier timeouts** [M]: 166 tool calls denied in 17 tasks (124 Bash) because the
   auto-mode classifier's side query timed out; side queries now pass through S1
   (+6 s median, +12 s p90 in the 18:00 hour); 60 `BrokenPipe` replies to clients that
   had left; 3452 abandoned `/live/session` replies and 3607 "node pc unreachable" lines
   added load to the one provider process.
5. **Per-process cost** (90 s sample at load ≈ 4) [M]: claude backend 244 MB RSS,
   ≈ 0 CPU idle; claude child task 375 MB, 0.24 core; codex app-server 103 MB (30 idle
   ones kept = 3.1 GB); provider 200 MB, 0.7–1.0 core; grounds-capture ≈ 1.1 core in
   total, permanently; `$TMPDIR` holds 1,144,755 entries, mostly test `mkdtemp` leftovers.
6. **Two claims of the brief did not hold** [M]: the "orphan suites" were #110's idle
   canary processes; the peak load was 76, not 50. Two task ids had no directory on the
   Air: they ran on another host with their model traffic on the Air's provider — the
   residency effect of §5.2.

### Sizing model (post-mortem §6; [I] unless cited)

    RAM_tasks = (RAM − OS_reserve − fixed) / per_task      per_task ≈ 0.375 child + 1.5 × 0.244 backends + 2 × 0.10 codex + 0.02 ≈ 0.95 GB
    CPU_tasks = (cores − fixed_cores) / c_task             c_task   ≈ 0.25 core while active
    suites    = max(1, floor((cores − fixed_cores) / 4))   and never above 1 where the provider or S1 runs
    tasks     = min(RAM_tasks, CPU_tasks) − 2 × suites

| Host | Fixed cost | RAM bound | CPU bound | Proposed tasks / suites |
|---|---|---|---|---|
| Air 8c / 16 GB | OS 4 GB, provider 0.2, grounds 0.24; 1.0 core provider, 1.1 grounds, 0.5 Spotlight | (16 − 4.5) / 0.95 = 12 | (8 − 2.6) / 0.25 = 21; ≈ 10 at 4–5 sustained fanless cores | **8 / 1** (at most 6 tasks while a suite runs) — matches the owner's cap 8 |
| Pro M5 Max, 48 GB | OS 6, local model 15 + cache ≈ 8; owner's interactive use | (48 − 29) / 0.95 = 20 | not measured | **4 / 1**; branch default 2: keep 2 until measured |
| Studio | S1 within its latency budget (#116) | not limiting [I] | S1 first | **1 / 0** — matches the owner's cap 1, no suites |
| Windows PC 32 GB, Linux containers | Windows + Docker ≈ 8 GB, **no resident model** | (32 − 8) / 0.95 = 25 | core count unknown | **8 / 2**, suites in containers; 0 while Strata's 35B is resident (§7) |

Backends run on the provider's host, not the task's: a task moved to the Pro still
leaves its backends on the Air under today's single provider, so a task cap elsewhere
does not protect the Air. Cap **live backends** there too: start at about **20 claude
+ 20 codex** (6.9 GB by RSS). Memory was not the limit on 12-02; caps chosen on RAM alone
would have missed this incident, so the first cap counts CPU-active turns as well as
resident processes. The `per_task` 0.95 GB is "not conservative" (the peak was ≈ 1.2 GB
by RSS); the suite charges (2 tasks, 4 cores) are guesses to measure.

Measure concurrently in slice B, without double-counting shared pages or
already-reserved memory: OS/wired baseline, owner workloads, S1 serving/training peak,
Docker/WSL baseline, local-model residency, front replay/registry cost, task+suite
peaks, and each backend process tree (startup, inference, idle and tool wait). Record
process identity, sample intervals, peak/P95 RSS or appropriate physical-memory
metric, CPU, swap growth, S1 latency **and S1 throughput** (scores per minute under a
given task count). A conceptual budget is:

`usable host RAM − OS/owner/S1/model reserve − VM/service overhead − task reservations − backend reservations`.

A positive number is necessary, not sufficient: pressure/swap/latency guards can
still veto admission. Native macOS reservation is an estimate, not a kernel memory
limit; Docker memory/cgroup caps are enforcement but can kill an undersized task.
Refit backend requests and derive concurrency from the measured mix, not a mean
per-process RSS multiplied by a guessed number of tasks. The #138 8 GiB Air reserve
must not be reclaimed simply because some backends now run elsewhere.

### The post-mortem's ranked fixes, placed in this plan

| PM # | Fix | Where in §11 |
|---|---|---|
| 1 | `request_queue_size = 128` on `ProviderServer` | Slice R (one line; the demonstrated failure mode) |
| 2 | Shim: retry connect-stage failures with backoff before SIGKILL, keep fail-closed | Slice R, after review (changes a safety invariant) |
| 3 | Log the killer: shim reason in a kept file, `close()` logs its SIGKILL | Slice R |
| 4 | One suite slot per host, `flock` with queue and owner, used by workers and the stop gate | Slice R |
| 5 | Stop gate: own process group, kill the group on timeout, accept a recorded PASS for the same commit and tree, no retry of an unchanged timeout | Slice R (cortados-stack side; a dependency this repo reports, CORE-13) |
| 6 | Host task cap, **Air = 8** | `feat-host-toggle-cap` (owner decision; fix round in flight) |
| 7 | Backend admission on the provider: cap live backends, shorten idle codex life | Slice B (§5.1–5.3) |
| 8 | Side queries: own small lane ahead of poll traffic, bounded S1 with fallback, stage timings in `routes` | Slice B (the side-query reserve of §5.3) |
| 9 | Cheap polls: longer pulse interval, shared cached `/live/session` body, back off on an unreachable node, end `database is locked` retries | Slice R (config and small code) |
| 10 | Merge the #110 reaper fix | #110 (`-r2` branch; precondition for any second suite slot) |
| 11 | Test temp dirs: one suite-level temp root, owner-approved `$TMPDIR` cleanup | Slice R (tests only) |
| 12 | Backends on more than one host; suites on the PC in Linux containers | Slices P (a′ pilot), S, PC |
| 13 | Why two grounds-capture processes use ≈ 1 core | Reported to the orchestrator (Grounds repo; not this design) |
| 14 | Restart survival | #107 (merge its slice 1) |

## 10. Disposable tasks: DELIVER, then WIPE

**[FIXED, owner scope expansion 2026-12-02]** Every fleet machine can execute work,
but a completed task leaves no lasting repository clone, worktree, task folder or
task-created cache on its execution host. First deliver results and redacted run
evidence to the requester or central record; destroy only after confirmed delivery.
Vendor authentication is per-host infrastructure and survives. This applies in all
directions, not only Pro → Air, and also to task-associated backend scratch on a
different machine. A stopped process is not a successfully delivered task.

### Replace retention, preserve loss prevention

| Today (`workspaces.py`) | Proposed replacement and reason |
|---|---|
| Persistent shared `repos/<name>` bare clone on each host | Fresh private clone inside each allocation's disposable root; destroy it after delivery. No hidden object/reference clone cache. This increases clone bandwidth/startup time but satisfies no leftover second repo copy |
| `archive/<task_id>` kept three days | No successful-task archive on execution host. Confirm delivery, then destroy immediately through a crash-recoverable cleanup operation |
| `held/<task_id>` kept indefinitely | Explicit delivery-blocked state with owner-visible deadline, destination, retry history and accountable orchestrator. Retain undelivered bytes, but automatic retry/escalation prevents silent indefinite abandonment |
| Recovery refs retained 30 days in shared clone | Include otherwise-unreachable commits/refs and unfinished-operation evidence in the delivery bundle before deleting the clone. Central/requester retention replaces host retention; never drop those refs merely because branch tip pushed |
| Host-local export and run logs remain | Transfer redacted run record/export exactly once and confirm central/requester receipt before wiping task-local originals. Update export ownership contract; Grounds must read the canonical delivered export rather than require a permanent host copy |

### What a wipe must not break: contracts keyed on the task directory

Several contracts read the task's directory on its execution host, and the first draft
would have wiped them (review finding 6, each checked):

- **Idempotent start.** A requester-chosen id whose directory already exists is what
  makes a replayed start a no-op (`child_tasks` remote start; `task_admission.guard`:
  "Replay of an existing requester-chosen task id bypasses the capacity test and reaches
  the existing idempotency/depth checks"). Wipe the directory and a delayed or retried
  start **launches the task twice**.
- **`review_of`.** `child_tasks.review_builders` (`child_tasks.py:788-812`) reads the
  builder's `meta.json` / `result.json` on the same host and refuses otherwise ("no task
  … on <host> (unknown, or its record was cleaned up); pass exclude_models instead"). A
  wiped builder cannot be reviewed with model independence.
- **Status, watch, cancel tombstones and parent records.** `task_status` / `--watch` /
  `cancel_task` of an unknown id tombstone it; a sub-orchestrator's `children/` records
  and the requester's stubs expect the host to answer by id. The journal of step 6 below
  is deleted after the ACK, so nothing would remain to answer.

Rule: the wipe removes the **workspace** (clone, worktree, task-created caches, backend
scratch, logs after export), never the **identity record**. A small **durable id
tombstone** stays on the host for longer than any retry window (the requester's start
deadline, the watch stall limit of 30 min, and the 3-day archive window at least; owner
sets the retention, recommend 30 days like the recovery refs) **and** centrally in the
Air's run record: task id, parent id, host, terminal state, times, `builder_models`,
the delivered manifest digest and the export receipt. `review_of` reads
`builder_models` from the tombstone when `result.json` is gone (today it already falls
back to `GET /v1/cortados/runs/<id>`, `child_tasks.py:791`); a replayed start of a
tombstoned id is answered with its terminal state, never launched; status and cancel
answer from it. The tombstone holds no prompt text and no secrets. Allocation ids and
paths are never reused, so a tombstone can never name a live directory.

These replace today's retention defaults only in a later reviewed implementation.
Existing archives/shared clones may contain other tasks' undelivered work and must
not be swept during enrollment. Inventory and migrate legacy material separately,
with delivery receipts per item; leave it held if proof is missing. Do not label a
host clean while those legacy exceptions remain.

### Delivery and cleanup transaction

Proposed lifecycle:
`running → quiescing → delivering → delivery_confirmed → wiping → wiped`.
A failure before delivery confirmation becomes `held_delivery`; a failure after
confirmation becomes `cleanup_pending`. Both are visible in Live and task status,
with deadline/retry metadata. Task execution success is separate from delivery and
cleanup success. A failed/cancelled task also delivers its recoverable artifacts
and redacted failure record before cleanup.

1. Stop the task and associated backend writers, wait for their owned process trees
   and file handles to close, then inventory the entire disposable root. Preserve
   uncommitted/untracked/ignored work unless it is proven regenerable cache; capture
   reflog-only/ORIG_HEAD commits, stashes and interrupted operations. Follow existing
   `workspaces.py` loss-prevention checks rather than reducing them to “git clean”.
2. Produce a manifest and content digests from the quiesced inventory. Deliver an
   authorized pushed branch with exact remote commit verification **or** transfer
   files/git bundle back to the requesting machine's managed task directory. A
   pushed tip alone does not cover untracked files, private refs or run evidence:
   send those in the artifact bundle. Never push automatically outside the runner's
   existing authorization/Stack acceptance conditions; file return is the alternative.
3. Receiver validates task/host identity, sizes and hashes, writes to a temporary
   destination, fsyncs and atomically publishes it, then returns an authenticated
   receipt bound to the manifest digest. Duplicate delivery IDs return the same
   receipt; mismatched manifests refuse. A network ACK or sender's successful copy
   command is not proof that the receiver has durably published the artifacts.
4. Deliver the redacted run record and `task-runs.jsonl` event using a globally
   unique event ID; receiver deduplicates by ID, not by task title. The result
   manifest references exact delivered artifacts/commit IDs and export receipt.
   Redact telemetry, not source artifacts; transmit private source only to the
   authorized requester/central artifact store, never the public usage endpoint.
5. Persist delivery receipt in the trusted cleanup journal outside the disposable
   root, then request wipe of that exact allocation. With Docker, remove the
   stopped task/backend containers **and their exclusive volumes/bind-mounted
   disposable roots**; `docker rm` alone does not erase volumes, host clones or
   build caches. Without Docker, quarantine/rename then delete only the exact
   owned workspace root, with no-follow/symlink checks and a repeated inventory
   validation. Never run a global Docker prune or recursive deletion of a shared
   parent.
6. Confirm container/root/cache absence, send a final `wiped` attestation to the
   canonical manifest owner, receive its ACK, then compact/delete the local cleanup
   journal. If that final ACK is lost, retry the metadata event, not deletion of a
   newly reused path. Allocation IDs/paths are never reused. Cleanup is autonomous
   after restart and does not depend on a conversation staying open.

The central/requester manifest records task/parent identity, source revision,
execution and backend hosts, runtime/image, times, outcomes, delivered hashes/
remote commits, redacted export ID, cleanup targets and final wipe confirmations.
It contains no secrets or full prompt text. While cleanup is incomplete, a small
host-owned operational journal is an explicit temporary exception—not a hidden
task archive. Successful completion includes delivery AND wipe confirmation.

All task-writable locations must be enumerated before launch: HOME, TMPDIR,
XDG/pip/npm caches, git config/objects, vendor task-session scratch, test temp
roots, container writable layers/volumes and logs. Redirect them into the task
root or an exclusive registered volume; enforce filesystem allowlists. No warm
task-created cache persists between tasks. Immutable preinstalled image/toolchain
layers and host login state are infrastructure, not a license to retain repository
objects or task output. Backend login refresh writes remain in restricted
infrastructure stores; per-task transcripts/config copies are cleaned. A native
workspace deletion without a sandbox cannot guarantee that an arbitrary tool
wrote nothing elsewhere; #138 containment (or equivalent enforced native write
allowlist) is a prerequisite for the strict no-leftovers guarantee.

**Transcripts (review finding 15).** A child task's own Claude Code transcript and the
provider's bridge/search-lane transcripts live under the vendor login directory,
`~/.claude/projects/<slug of the cwd>/<session>.jsonl` (`bridge.py:46-48`,
`orchestrator_usage.py:4-19`), which the vendor CLI means to persist. Two readers depend
on them: Grounds capture (`task-runs.jsonl` and the capture producers) and
`orchestrator_usage` (which excludes the `cortados-bridge-*` / search scratch slugs by
`PROVIDER_SCRATCH_PREFIXES`). The wipe therefore deletes transcripts **only by the exact
owned slug** of that task's worktree / scratch directory (never a glob over `projects/`),
and **only after the Grounds capture has acknowledged** the run's export (the receipt of
step 4 names the transcript ids it covers). A transcript whose capture is not
acknowledged is held with the run's other undelivered evidence, not deleted by deadline.

**Two deliverables, not one (review finding 16).** Much of the loss prevention already
exists in `workspaces.settle` (archive-or-held, recovery refs, autostash and stopped
operations detection). Split the work:

- **Wipe (i) — proven delivery, then remove.** After the runner's existing push
  (`workspaces.push_task_branch`, Stack PASS only) and the run export are both proven
  (remote tip equals the tested commit; export line written and, where Grounds capture
  is on, acknowledged), remove the **worktree** and write the tombstone immediately;
  remove the shared **clone** only when no other task, recovery ref or hold refers to it
  (the reference count the workspace index already gives). Anything `settle` would hold
  today stays held. This is a change to `workspaces.settle`'s archive branch, not a new
  platform; it applies to tasks on every host as they run today, so it does **not** wait
  for (a′) or (b).
- **Wipe (ii) — artifact return and inbox for unpushed work.** The bundle, receiver,
  receipt and central inbox of steps 2–6 and E8, for work that cannot be pushed. This is
  the larger piece and depends on E8.

Strict "no leftovers" (an arbitrary tool wrote nowhere else) still needs #138's
containment; (i) and (ii) deliver "no repository copy and no task directory remains on
a successful task", which is what the owner asked for.

**[ESCALATE E8]** Set delivery deadline, bounded retry/backoff/retention policy and
the requester/central destination when the requester is offline or itself a
disposable parent task. Recommend a central durable artifact inbox keyed by task,
with the requester receiving its receipt; artifacts then survive parent exit.
A held deadline triggers automatic redelivery and escalation, not deletion of
undelivered work. If all receivers remain unavailable, “wipe by deadline” and
“never wipe undelivered work” cannot both hold: preservation wins, host reports
held and can refuse new tasks when held storage reaches an approved limit. The
owner must resolve the hold or authorize a separate disposal; never silently
claim the task left nothing. This is the unavoidable failure exception.

Per-host infrastructure includes installed software/images, vendor auth, host
policy and admission service state; canonical delivered records live only at the
designated receiver. If the execution host is also the designated central receiver,
its artifact store is deliberate delivered storage, not a second workspace/cache.
Approve that distinction under E8. Raw task logs and backend scratch are not
infrastructure. This cleanup contract replaces earlier host-original export
retention in §4 after confirmed transfer; the receiver becomes the durable owner.

Cost: fresh clones (including submodules/LFS when required) repeat network and disk
work; removed caches repeat dependency installs. Prefer a prebuilt pinned #138
image for stable tools/dependencies, not a forbidden per-repo host cache. Measure
clone/install/delivery/wipe time and bytes in the pilot. Docker makes isolation and
root destruction simpler, not delivery verification or external-volume cleanup
automatic. No performance optimization may leave task data behind unnoticed.

## 11. Migration slices, acceptance and rough effort

Estimates are engineering days for build + focused verification, assuming reviewed
contracts and one builder per slice; independent review, owner decisions, live
login work and the #138 seven-day trial are additional elapsed time. **Test module
names below are proposals, not runnable acceptance** (review finding 19): the modules
that exist today are `tests.test_provider`, `tests.test_task_admission` (on the toggle
branch), `tests.test_restart_survival` (on the #107 branch), `tests.test_live`,
`tests.test_work_split`, `tests.test_workspaces`, `tests.test_child_tasks`; every other
name must be created by its slice, with its independent acceptance exam written before
BUILD. The acceptance of *this document* is the three commands in §1. Every command
runs with temporary `CORTADOS_HOME` and `CORTADOS_TASKS_DIR`,
`CORTADOS_SCARCITY_REFRESH=off`; vendor/network tests use fakes unless explicitly
enrolled for an approved live pilot.

**Order (amendment 1): relief → residency → wipe (i) → (a′) pilot → Studio → PC.**
Wiping does not wait for the remote architecture, because tasks already run on other
hosts today. The first draft's S2–S4 (option (b)) are kept as a fallback track after the
(a′) pilot's measurements.

| Slice / order | Scope and dependencies | Acceptance to add / outcome | Effort |
|---|---|---|---|
| **R: relief** (post-mortem fixes 1, 3, 4, 5, 9, 11; interim config) | `request_queue_size = 128`; shim and `close()` log their kills; **host-wide full-suite lock** (one `flock` slot per host, queue, recorded owner; taken by workers and the stop gate; Studio 0); stop gate process group + accept recorded PASS (cortados-stack: a dependency reported, not built here); cheap polls; suite temp root. Config: Air task cap 8 (owner), Studio 1, Pro 2; interim `MAX_SESSIONS` only after the task cap and slice B's release (§5.3). No restart while a child runs | `tests.test_provider` (backlog setting), new `tests.test_suite_lock` — 13 suite requests run one at a time, a crashed holder frees the slot, the gate's wait is not charged to its timeout; existing `tests.test_task_admission`. Live: 15 starts → 8 run, the rest refused visibly; no backend SIGKILL under a repeated 12-02 load shape | 2–4 d (part config only) |
| **B: residency and correct backend admission** (PM 7, 8) | `run ended` release from every host, cancel and cap included (§5.2); extend `reserve_opening` as the **one** admission owner: CLI/Codex counted by weight, one-shot and search included, local/API excluded, rebuild overlap covered, **side-query reserve and parent headroom**, pressure check on free memory **and CPU-active turns**; idle codex life shortened; Live shows resident / tool-waiting / refused counts; stage timings for side queries in `routes` | new `tests.test_backend_admission` + `tests.test_provider` — last-slot race, off/replay/drain, spawn failure, idle residency, cap lowering, a classifier succeeds at a full cap, a parent plus workers make progress, a remote or cancelled run leaves zero backends within 60 s | 4–6 d |
| **W(i): wipe after proven delivery** | `workspaces.settle` archive branch: remove the worktree after proven push + acknowledged export, clone when unreferenced; durable id tombstone on host and in the Air run record; `review_of` / replay / status / cancel answer from it; transcript deletion by owned slug after capture ACK. Legacy archives/held untouched | `tests.test_workspaces`, `tests.test_child_tasks` + new `tests.test_task_tombstone` — replayed start of a wiped id does not launch, `review_of` of a wiped builder still excludes its models, status/cancel answer, a wrong slug is never deleted, unacknowledged capture holds | 3–5 d |
| **A: idempotent accounting** (prerequisite of P) | Event-keyed `log_tokens` / `log_outcome` / `log_execution`, migration, per-host sequence with gap reporting; floor expiry for a partitioned host (§4) | new `tests.test_accounting_idempotent` — a replayed event adds once, a gap is reported, a floor expires and reconciles | 1–2 d |
| **T: scoped tokens** (before any new machine, E11) | `clients.py` scopes `run:ended`, `task:start`, `regional:*` bound to a host; runbook rotation steps; the owner token leaves the Studio | `tests.test_clients` (exists for scopes) + new cases — a host token ends only its own runs, is refused on owner views, rotation | 2–4 d |
| **P: (a′) pilot** (E1 confirmed, E9 for the Pro) | One regional provider (Studio or Air-under-flag first), the 11 callbacks as RPCs with idempotency keys, direct `core` call cleanup, proxied API/local lanes, run records / Office / Live aggregation, host-local `config_dir` / `codex_home` resolution, Air-unreachable policy (fail closed) | new `tests.test_regional_provider` — fake Air, every callback replayed once, Air down → no new route / bound turn finishes, wrong host token refused, aggregation joins by run id. Approved pilot: one task per lane on the regional host, zero Air backends for it | 7–11 d |
| **S: Studio under the pilot** | Cap 1 (owner), light tasks only, no suites, low QoS, trainer lock respected; real `/score` p90 guard (#116 fix merged) proven **before** a second task is ever discussed | `tests.test_live` S1 section + measured p50/p90 during the pilot against the baseline; S1 throughput recorded | 1–2 d plus measurement |
| **PC: Windows PC enrollment** (E5, E6, E10) | WSL2 reinstall (owner), same-image Linux services (#138 image, amd64), scoped launch broker, Windows-native policy → Linux admission, Tailscale-in-WSL, keep-alive, wake/sleep reconciliation, Strata-resident budget rule | new `tests.test_pc_host_policy` — signed-in/out, reused session id, fullscreen, stale verdict, spoofed container, own-GPU use, reboot recovery; approved PC pilot proves a tool cycle and an isolated suite in a container | 8–14 d (the first draft's 3–5 d was not credible: WSL ops, job objects and E5 were missing) |
| **W(ii): artifact return and inbox** (E8) | Bundle, receiver, receipt, central inbox, held deadlines and escalation for unpushed work | new `tests.test_task_delivery` — dropped ACK, receiver crash/corruption, private refs/untracked output, offline requester, parent exit, cancel, symlink escape, crash at each transition | 4–6 d |
| **Fallback track (b): S2–S4 of the first draft** | Only if P's measurements show (a′) cannot hold: in-process worker seam, remote protocol, automatic placement | as in the first draft | 11–18 d, not in the total below |

Total for the Mac fleet under (a′), **R through S**: **20–34 engineering days**; with
the PC and W(ii), **32–54**. The review's judgement of 45–75 for the full scope stands
once #107 review/merge, #110, #138's stages, the stop-gate changes in cortados-stack, the
Pro transport (E9) and WSL ops are counted; none of those is in this total. R is useful
on its own tonight; B is useful without any remote host; W(i) applies to every host as
tasks already run; P is the first slice that needs E1 and E9. No slice claims a missing
live/hardware lane passed.

For each code candidate also run the repository's complete suite:

```sh
CORTADOS_HOME=$(mktemp -d) CORTADOS_TASKS_DIR=$(mktemp -d) \
  CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest discover -s tests -t .
```

Then follow `.claude/skills/verify-router/SKILL.md`, with independent verifier and
reviewer tasks and exact revision evidence. Changes to routing behavior need a real
entrypoint scenario. In the current design-only task, no runtime behavior or
executable policy changes; a red/green bug-test pair is not applicable.

### Rollback and observability

Initially feature-off uses today's local backend path **through slice B's admission
owner** (the extended `reserve_opening`), not an unlimited escape hatch. Disable automatic placement first; stop new
allocations on the target host, let its existing conversations drain, and retain
its journal/credentials until all allocations reconcile. Keep the remote adapter
installed until the last binding ends. Do not flip a global transport flag and
strand remote conversations, or delete recovery state to force fresh routing.
If Air cannot fit returning demand, report unavailable/queued under E3, never
remove its cap. Rollback does not migrate a live tool wait.

Live/Office should distinguish execution host, backend host, account alias, allocation
state (`reserved`, `starting`, `resident`, `in_turn`, `waiting_tool`, `draining`,
`reclaim_pending`, `exited`, `unknown`), capacity refusal reason and sample age.
Keep these as sanitized projections. Alert on unknown allocations, ledger ingestion
failure, pressure/swap growth, queue age, S1 latency and backend signal exits; counts
of “running tasks” alone cannot diagnose the original problem.

## 12. Decision register and remaining risks

The top-level orchestrator files/links action items and owner decisions in #60;
this worker neither edits that tracker nor creates a second operational todo list.
These IDs are design questions, not invented issue numbers. Transcribe decisions
into the lifecycle's `decisions.tsv` when ownership for that artifact is granted;
this task owns only this document.

**Decided 2026-12-02 (recorded, not reopened):** every machine can host; deliver-then-wipe;
Docker kept for the PC; Air child-task cap 8 (on `feat-host-toggle-cap`); Studio on with
cap 1.

| ID | Required owner decision / recommended answer | What stays blocked |
|---|---|---|
| E1 [ESCALATE] | Confirm identical installed stack with one active Air authority, not autonomous active-active providers. Recommend **(a′)**: one Air authority, backends in regional providers; (b) as the fallback track | Slice P; dispatch of any multihost architecture if autonomous Air-outage service is required |
| E2 [ESCALATE] | One switch + aggregate resource budget with distinct task/backend units; do not overload existing task-count semantics. **Must include the side-query reserve and parent headroom in the first cap (slice B)**, not later | Admission schema and reservation contract |
| E3 [ESCALATE] | What changes from today: a new conversation at the cap already gets a **retryable 503 `overloaded_error`** (`server.py:3490`) after pressure retirement. Recommend: **queue task starts** (bounded, visible position/deadline, separate from #138's per-host FIFO) and keep the retryable 503 for model turns, adding `Retry-After`; holding HTTP requests open risks client timeouts (the shim's call deadline) | Automatic placement and queue activation; no invented HTTP retry promise |
| E4 [ESCALATE, split] | (i) Interim caps now: Air 8 / 1 suite (decided), Studio 1 / 0, Pro 2 / 1, interim `MAX_SESSIONS` per §5.3. (ii) Measured final caps, reserves, freshness thresholds, S1 latency trigger and placement ranking from slice B | (ii) only: final caps and performance acceptance |
| E5 [ESCALATE] | Resolve #138 no-long-lived-container-credentials conflict for trusted provider workers, including refresh-token ownership. Can wait until the PC | Windows container vendor lanes; native Mac work is unblocked |
| E6 [ESCALATE] | PC full-screen transition: graceful turn/task draining vs preemption; whether one owner shortcut toggles hosting and local inference. Recommend graceful drain **plus an explicit "stop tasks now" control**, since an admitted suite can hurt a game | PC auto policy rollout |
| E7 [ESCALATE] | Needed in full only for (b). Under (a′) it shrinks to the RPC spool bounds (how many unacknowledged accounting events a regional host may hold before it stops dispatching) and the Air-unreachable policy (fail closed) | Slice P's spool bound |
| E8 [ESCALATE] | Delivery receiver/central inbox, held deadline/retry/storage budget, central-vs-execution-host retention distinction. Recommend the **Air plus one backup receiver, with a disk limit**; durable receipt before wipe; a deadline never authorizes destroying undelivered work | W(ii) only; W(i) needs no receiver beyond today's push and export |
| **E9 [ESCALATE, new]** | The Pro: **inbound access** (ssh or a second token-checked door beside the local gate) or an **outbound-only worker** that polls the Air for tasks addressed to it. Recommend outbound-only: it matches the laptop's sleep/travel/battery reality and today's "nothing ssh-es into the laptop" rule | Any task placed on the Pro from another host; the (a′) pilot on the Pro |
| **E10 [ESCALATE, new]** | **WSL2 reinstall** on the PC (the owner removed it), and **Strata resident vs tasks hosted**: with the 35B loaded 0.4 GiB was free, so the two cannot share the machine; choose per period, or a smaller model, or unload for task windows | PC enrollment (slice PC) |
| **E11 [ESCALATE, new]** | **Scoped tokens before any new machine** (slice T): confirm no new host gets the owner token, and that the Studio's current owner-accepted token is rotated to a scoped one | PC enrollment; the (a′) pilot's regional credentials |
| **E12 [ESCALATE, new]** | **Interim Air limits**: confirm 1 suite slot, `MAX_SESSIONS` 40–48 after the task cap and run-ended release, and the post-mortem's "about 20 claude + 20 codex" as slice B's first weighted target | Slice R's config step |
| **E13 [ESCALATE, new]** | Whether the host toggle **off on the Air** also stops Air **backends** for tasks running elsewhere (recommend yes, by drain: no new conversation for a run whose task is not on the Air) | The toggle's meaning once a second provider host exists |

### Recorded risks (the review's disagreements with owner decisions, kept as evidence)

| Decision (owner 2026-12-02) | Review's view | Evidence to weigh | Status |
|---|---|---|---|
| Air child-task cap **8** | Start at **5–6**, owner-tunable | Post-mortem sizing gives 8 / 1 with "at most 6 tasks while a suite runs" and ≈ 10 at the fanless machine's sustained 4–5 cores; the 12-02 peak had 20–23 tasks and 13 suite requests; `per_task` 0.95 GB is "not conservative". 8 with one suite leaves ≈ 1.1 GB headroom by the model, none if two suites slip through before the lock exists | Recorded; revisit after slice R's lock and one week of Live counts |
| Studio **on, cap 1** | **Off** until a real `/score` p90 guard is proven | #116: the guard did not trigger on 2026-11-14 (63 % degraded, 6 GB swap); fix branch `fix/s1-latency-contention` live on the Studio, independent review pending; 26 explicit Studio starts on 2026-12-01 competed with S1; more subagents mean more S1 scoring | Recorded; the one task is light (no suite, low QoS, trainer lock) until the fix merges and the guard is measured |
| Nested workers default to the **Air** (toggle branch, `c5d1065`) | Raises Air load; the previous implicit `here` kept a sub-orchestrator's workers on its own host | Two task ids of the incident had no directory on the Air (ran elsewhere, backends on the Air); a sub-orchestrator on the Pro now sends its workers to the Air by default | Recorded for the owner; no change here |

[BOUNDED] Reuse `exec_hosts` inventory, `MAX_SESSIONS` admission, `task_admission.guard`,
`clients.py` scopes, `workspaces.settle`, the existing backend adapters, the front `Registry`
and account/resource identities: avoids competing routers and duplicated spend authorities.
Build only what is missing (the suite lock, the run-ended release, the tombstone, the
regional RPC surface, scoped tokens and the Windows policy bridge), with test seams, once
contracts are approved.

Residual risks: shared vendor refresh-token behavior; account-wide throttling even
with spare hardware; native macOS memory estimates not hard limits; stale/failing
Windows activity reporting; frontend memory/bandwidth bottlenecks after CLI offload;
control-plane outage still stops new work; dead-host reservations intentionally
reduce availability until reconciled. Per-run isolation is not supplied by today's
shared provider bearer or #107 slice 1. A worker service is trusted infrastructure,
not a safe place to execute arbitrary task tools. None of these risks is resolved
by simply installing another copy of the Air's configuration.

## 13. Review response (amendment 1)

Independent review `t20261202212108-d72c1d24`, verbatim in
[MULTIHOST-BACKENDS-REVIEW-1.md](MULTIHOST-BACKENDS-REVIEW-1.md). Each claim was checked
against the code at `5603669` (and the named branches) before it was accepted; where
this amendment adds a precision or disagrees, the row says so with the reference.

| # | Finding (short) | Verified? | Response |
|---|---|---|---|
| 1 | Option (a′) missing; facade unjustified | Yes: the 11 callbacks are set in `serve()` (`server.py:5255-5290`: `router`, `executed`, `log_outcome` in the constructor; `floor_turn`, `floor_search`, `floor_release`, `refusal_route`, `local_recheck`, `log_tokens`, `sensitive_cloud`, `route_note` after it); a child's `provider_url` is set once by `child_tasks._apply_host_env` | **Changed.** §2 adds (a′) with its work left (direct `core` calls at `server.py:835` and `1042`, search lane, `vendor_lanes_config`, aggregation, absolute `config_dir`/`codex_home`, idempotent accounting, Air-unreachable policy) and the effort comparison 7–11 vs 11–18 days; (a′) is the recommendation, (b) the fallback track. The facade role is dropped (§1, §2). Precision added: what (b) buys that (a′) does not is backend placement on a host other than the task's; §9's sizing charges backends to the provider's host anyway, so this is accepted |
| 2 | `MAX_SESSIONS` never mentioned; its gaps | Yes: `server.py:82`, `reserve_opening` `1109-1119`, `_retire_for_room_locked` `1121-1147`, `PRESSURE_MIN_IDLE_S` 120, `route_new` `1197`, 503 at `3490`; `keep=not one_shot` at `3439`/`3490`; `_opening += 1` without re-check at `1621`; `awaiting_tool_result` excluded from retirement; `_recovery_left_locked` | **Changed.** §5.1 names the existing owner and tabulates each gap; slice B extends `reserve_opening`, never a second counter. Precision: "processes may have sat just under 128" stays a hypothesis; the post-mortem shows memory did not kill and the cap's unit (sessions) was not what mattered |
| 3 | Residency not analysed; 3 h tool-wait retention; remote tasks keep backends longer | Yes: `IDLE_S` 1800 and `TOOL_WAIT_S` 10800 (`timeouts.py`); `server.py:1934` `if (awaiting or child)`; `_ended_runs_from_log` `938-945` reads only this host's `child-tasks.jsonl` | **Changed.** §5.2 analyses residency and adds the authenticated, idempotent `run ended` release as slice B's first item. Precision: the `child` window is `CHILD_RUN_MAX_S` = max(3 h, 6 h) = **6 h** since the run's first request (`server.py:147`), within which the idle TTL is 3 h; the review's "up to 3 h instead of 30 min" is the TTL and is correct. The post-mortem's 30 idle codex app-servers (3.1 GB) at 21:24 is measured support for the share the review called an inference |
| 4 | The Pro is not reachable | Yes: no `ssh` in the Pro's entry (`tables/exec-hosts.example.json`); `exec_hosts.py:14-16` refuses it from elsewhere | **Changed.** §6 states it; E9 (inbound vs outbound-only worker, recommend outbound-only); the pilot goes to the Studio or the Air under a flag if E9 is undecided. Precision: the Pro already accepts one inbound tailnet connection, its token-checked local gate (`local_gate.py`), so the rule is policy, not a network fact |
| 5 | PC plan contradicts the runbook | Yes: runbook §1 and §2.1 (WSL removed; 18.75 GiB experts in host RAM, 0.4 GiB free; asleep or off; sshd job object; recommends against an exec host now); B3 row lists WSL ops | **Changed.** §1 inputs, §6 (WSL reinstall `[ESCALATE]`, keep-alive, Tailscale-in-WSL, wake/sleep, job objects), §7 facts first, E10. Slice PC re-estimated 8–14 d; the 3–5 d is withdrawn |
| 6 | Wipe breaks contracts keyed on the task directory | Yes: `task_admission` doc "replay … bypasses the capacity test and reaches the existing idempotency/depth checks"; `review_builders` `child_tasks.py:788-812` refuses when `meta.json` is gone; status/cancel tombstones by id | **Changed.** §10 "What a wipe must not break": the wipe removes the workspace, never the identity record; a durable id tombstone (host + Air run record, recommend 30 days) answers replay, `review_of` (`builder_models`), status and cancel. Precision: `review_builders` already falls back to `GET /v1/cortados/runs/<id>` (`child_tasks.py:791`), which the tombstone feeds |
| 7 | No slice limits full suites; #110 r2 is WIP | Yes: `fix-110-concurrent-suite-kill-r2@ef5d319` "wip: unfinished work"; post-mortem §5: waits were by convention and `pgrep` matched own shells | **Changed.** Slice R builds a host-wide `flock` suite slot used by workers and the stop gate, Studio 0; §9 separates #110 (kills) from the limit |
| 8 | `log_tokens` additive; retried RPC double-counts | Yes: `core.py:2170-2197` `UPDATE … + ?` with no event key | **Changed.** §4 names idempotent accounting as a prerequisite (slice A: event key, migration, per-host sequence, floor expiry for a partitioned host) |
| 9 | Manifest rollout order | Yes: `exec_hosts.py:73-82` raises on unknown fields; one file on every machine | **Changed.** §5.4: code first, config second, or a separate file; the `host-task-admission` capability is the pattern |
| 10 | Toggle branch leaves the Air uncapped, moves nested default to the Air, refuses rather than queues | Yes: example `air.max_concurrent_tasks: null`; doc "Nested workers now use that same default"; `guard` refuses ("nothing was redirected or queued") | **Partly changed.** The owner has set the Air cap to **8** (decided 2026-12-02; the review's 5–6 is a recorded risk, §12). Nested default: recorded as a risk for the owner, not changed here. Refuse vs queue: E3 recommends queuing task starts and keeping a retryable 503 for turns |
| 11 | "No owner bearer on workers" is a target, not today | Yes: STUDIO-ENROLLMENT.md checklist (Studio's token accepted on an owner-only view); hosts read `provider-token` for children | **Changed.** §8 states today's state; slice T (scoped tokens via `clients.py`, 2–4 d) before any new machine; E11 |
| 12 | Studio: #116 guard failed; no Studio tasks until proven | Yes: #116 open, fix branch `fix/s1-latency-contention` live, review pending | **Partly changed.** The owner decided Studio **on, cap 1**; "off until proven" is a recorded risk (§12). Adopted: light task only, no suites, no backend-heavy sub-orchestrator, low QoS, trainer lock, S1 throughput added to S0's measurements, a real `/score` p90 guard before any second task |
| 13 | Sizing evidence ignored (PRD §4.1) | Yes: PRD §4.1 lines 186-187, R1, R13 | **Changed.** §5.3 uses 28 bridges = 5.3 GiB, 13 codex = 1.1 GiB and the scaled 15–16 GiB upper bound for an interim cap (E12); §9 now also carries the post-mortem's measurements and sizing table |
| 14 | Cap can deadlock side queries and sub-orchestrators | Yes: #166 (166 denials on 12-02); one-shots uncounted today means a cap that starts counting them needs a reserve | **Changed.** §5.3: side-query reserve and parent headroom are in the first cap (slice B), not E2 later |
| 15 | Transcripts under `~/.claude/projects` | Yes: `bridge.py:46-48`, `orchestrator_usage.py:4-19`, `PROVIDER_SCRATCH_PREFIXES` | **Changed.** §10: delete by exact owned slug only, after Grounds capture acknowledges |
| 16 | Split S8; `workspaces.settle` already prevents loss | Yes: `settle`'s archive/held, recovery refs, autostash and stopped-operation checks | **Changed.** §10 and §11: W(i) proven delivery then remove (worktree at once, clone when unreferenced) and W(ii) artifact return/inbox; strict no-leftovers still needs #138 |
| 17 | #107's pinned commit is more than a contract | Yes: `recovery.py`, drain, `tests/test_restart_survival.py`, default off | **Changed.** §1 inputs and §9 updated |
| 18 | E3: today's refusal is already a retryable 503 | Yes: `server.py:3490-3491` `overloaded_error` | **Changed.** E3 says what changes: queue task starts; keep the 503 for turns, add `Retry-After` |
| 19 | Test commands name unwritten modules | Yes: only `test_provider`, `test_live`, `test_work_split`, `test_workspaces`, `test_child_tasks` exist on main; `test_task_admission` and `test_restart_survival` on their branches | **Changed.** §11 labels them proposals; the document's acceptance is §1's three commands |
| §3 | Slice order and 45–75 days | — | **Changed.** §11 reorders to relief → residency → wipe (i) → (a′) pilot → Studio → PC; totals 20–34 (Macs, (a′)) / 32–54 (with PC and W(ii)); 45–75 accepted for the full scope once the excluded dependencies are counted |
| §4 | Owner-decision views; missing E9–E13 | — | **Changed.** §12: E1–E8 revised as the review suggests where no owner decision stands; E9–E13 added |
| §5 | First two slices | — | **Changed.** Slices R and B are the review's slices 1 and 2 with the post-mortem's fixes placed in them; the Air cap is 8 (owner), not 5–6 |
