# Multi-host CortadOS: one stack, distributed execution

**Status: DESIGN ONLY — proposal, not permission to deploy.** Author task
`t20261202205718-33937c7c`, 2026-12-02; source baseline
`5603669dc5bc72b5a5de896b55c13c8687abbdc8`. No code, credentials, live configuration,
other-host access, or service restart is part of this change.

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
control authority on the Air and backend/task execution on enabled hosts**. Local
provider entrypoints are forwarding facades, not independent routing authorities.
This delivers duplicate installations and distributed compute, not active-active
control-plane availability. If “duplicate” means autonomous routing during an Air
outage, that is decision E1 below; this proposal does not quietly promise it.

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
  no queue or redirection. Its “Air sole powerhouse / Studio local-model only”
  restriction conflicts with the later owner decision above and must be amended
  before automatic placement. Do not reinterpret its existing fields silently.
- `design-107-restart-survival@410ed8f407332785cb44997cd4b67ca938b5f58b`,
  `docs/RESTART-SURVIVAL-107.md`: only its leading **slice 1 build contract** is a
  buildable dependency; the broader architecture below it is not approved.
- [#103](https://github.com/4list233/CortadOS-Router/issues/103): backend memory
  pressure and separate Codex TLS issue; [#110](https://github.com/4list233/CortadOS-Router/issues/110):
  concurrent suite process ownership; [#138](https://github.com/4list233/CortadOS-Router/issues/138)
  and [hybrid container PRD](PRD-HYBRID-HARNESS-CONTAINERS.md), especially §§4.1,
  4.7, 10. The latter is the image, isolation and container-capacity owner.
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
| (a) Full independent provider per host; children use local provider | Small launch change (`exec_hosts.Host.provider_url` already exists); local traffic and local failure domains | Separate registries break continuation when clients move; independent scarcity controllers spend the same account more than once; API ledger cannot be copied safely; usage and Office fragment. Shared network SQLite/flock is not a fix. Requires distributed state/authority redesign before safe activation | Reject active-active for the first rollout |
| (b) One front provider with remote backend workers | Keeps current wire identity, scoring, accounting and tool-permission boundary; directly removes Air CLI residency; worker hosts can come/go | Requires a bidirectional, authenticated backend protocol, admission and recovery fencing; Air front remains a single point of failure | Recommend |
| (c) Same package everywhere: local provider facade + worker + task runner, one elected-by-configuration control role | Owner gets one install/config model and local entrypoint; (b)'s state guarantees, Windows support and later manual promotion are possible | Facade is not an offline autonomous provider; roles and unavailable states must be visible | Recommended deployment of (b), **not** consensus/election |
| (d) Move tasks to native vendor harnesses / containers only | #138 can remove some nested client/backend duplication and hard-bound task resources | Changes harness semantics, does not cover desktop clients or all routed/side-query calls, and containers alone do not distribute provider processes | Complement, not replacement |

The same router revision/package runs on each host. `control` is enabled on exactly
one host; `worker`, `task-runner`, `facade` are available on all eligible hosts.
The Studio also retains its existing `scorer` role. “Hosting off” gates **new
execution**, not administrative status, draining tools, or the Air control API.
Turning the Air off for hosting therefore does not disable the fleet's router.
No automatic control promotion, shared writable state volume, or round-robin HTTP
load balancer is introduced. A future promotion requires old authority fencing,
quiesced state transfer, credential scope rotation and independent recovery tests.

## 3. Execution boundary and wire protocol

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
| Air | Active control + worker + task-runner; preferred placement. Finite measured backend budget even when legacy task cap is null. Keep #138's approved host reserve until new measurements justify changing it |
| Studio | Same stack plus existing S1. Small finite task/backend ceilings, S1 memory/CPU reserve, no new work during unsafe scorer latency/training pressure. Admission branch recommends 1 task; container PRD permits 2 containers only after Air trial. These are different counts, not permission for 1 task plus unlimited backends |
| Pro | Same stack, native GUI/Keychain capability; owner activity/AC and memory protection. Existing admission recommendation 2 tasks is not a backend sizing measurement. Existing local gate and its switch remain independent |
| Windows PC | Same stack in Linux containers under WSL2, CPU/RAM task/backend worker. Windows-native policy reporter controls eligibility. GPU is optional local-model capacity, not a requirement for subscription backends |

**[ESCALATE E4]** Approve measured numeric backend caps, RAM/CPU reserves, Studio S1
latency budget and auto-placement tie-breaks; this design does not select arbitrary
safe numbers. Preserve #116's cited +1 s latency budget as a dependency to validate,
not a claim that a count of one proves it. Small caps can starve progress; large
ones reproduce OOM or scoring delay. Unknown samples refuse new allocations.

## 6. Duplicate install on macOS and Windows; login readiness

**macOS:** install the same pinned checkout, Python and supported vendor CLI
versions on Air/Studio/Pro. Run local facade/worker/runner as explicitly scoped
services in the appropriate user session when Keychain access is required. Use
host-local private data roots and scratch roots; do not rsync Air's writable home.
Start roles disabled until enrollment/preflight passes. #138 containerized tasks
remain an opt-in path until its trial gate; this document does not exempt native
tasks from #138's eventual sandbox requirement.

**Windows:** Windows owns interactive session/full-screen/GPU observations;
WSL2 Linux owns POSIX task processes, flock and Linux paths. Docker Engine in WSL2
is the existing #138 recommendation; do not pretend macOS launchd/Keychain or
native Windows `fcntl` works there. Build the #138 `cortados-task` image family for
linux/amd64 as well as arm64, pinned per-architecture digests. Add reviewed service
entrypoints using that **same image lineage** for facade/provider-worker and runner;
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
- Worker credential permits only that host's execution/status protocol; it cannot
  spend API credit, flip owner switches, alter routing tables or read unrelated
  conversations. Per-allocation capabilities bind tool events/results to the
  correct conversation and epoch. Current `BridgeSession.bridge_token` is the
  pattern: private shim token, not the provider owner credential.
- Local facade forwards authenticated identity without accepting arbitrary Office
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

**#107 first on the existing single front.** Its slice 1 commits anchors before
exposing reply bodies, records RUNNING_UNKNOWN before dispatch, preserves frozen
routes and rebuild budgets, and refuses lost replies/inflight-unknown states. It
covers CLI/Codex only, not arbitrary first-turn retries, local/API/vendor lanes or
orphan cleanup. Multi-host workers add a new orphan/fencing problem; slice 1 alone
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

**#110 before concurrent suite load qualification.** Fix process ownership and
prove two independent complete suites survive together, then use that test as a
fleet/container admission test. Until then serialize full suites per host; “another
machine” and “Docker” are not proof of a corrected cancellation implementation.
Do not use tonight's overloaded Air for unapproved stress experiments.

### Incident-sizing placeholder (not measured evidence)

The brief reports about **49 Claude + 74 Codex backend processes** and six backend
SIGKILL failures, including two sub-orchestrators, on the 8-core/16 GB Air on
2026-12-02. Those are process observations, not 123 independent tasks or an RSS
sum. SIGKILL alone is not proof of an OOM cause; preserve OS pressure/kill evidence
in the post-mortem. The branch `postmortem-air-overload-20261202` was not advertised
by origin when checked during this design. **Before sizing approval, incorporate
`docs/POSTMORTEM-AIR-OVERLOAD-2026-12-02.md` at its reviewed commit.** No safe cap is
claimed here without that report and per-host measurements.

Measure concurrently, without double-counting shared pages or already-reserved
memory: OS/wired baseline, owner workloads, S1 serving/training peak, Docker/WSL
baseline, local-model residency, front replay/registry cost, task+suite peaks,
and each backend process tree (startup, inference, idle and tool wait). Record
process identity, sample intervals, peak/P95 RSS or appropriate physical-memory
metric, CPU, swap growth and S1 latency. A conceptual budget is:

`usable host RAM − OS/owner/S1/model reserve − VM/service overhead − task reservations − backend reservations`.

A positive number is necessary, not sufficient: pressure/swap/latency guards can
still veto admission. Native macOS reservation is an estimate, not a kernel memory
limit; Docker memory/cgroup caps are enforcement but can kill an undersized task.
Refit backend requests and derive concurrency from the measured mix, not a mean
per-process RSS multiplied by a guessed number of tasks. The #138 8 GiB Air reserve
must not be reclaimed simply because some backends now run elsewhere.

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
login work and the #138 seven-day trial are additional elapsed time. Proposed test
module names below **do not exist yet**; each slice must add them and its independent
acceptance exam before BUILD. Every command runs with temporary `CORTADOS_HOME`
and `CORTADOS_TASKS_DIR`, `CORTADOS_SCARCITY_REFRESH=off`; vendor/network tests use
fakes unless explicitly enrolled for an approved live pilot.

| Slice / order | Scope and dependencies | Runnable acceptance to add / outcome | Effort |
|---|---|---|---|
| S0: ratify and size | Resolve E1–E7 as applicable; incorporate post-mortem; pin admission/#138/#107 contracts. Read-only measurements only by approved executor | `python3 -B -m unittest tests.test_host_manifest` — schema versions, rejected conflicting roles/caps, no secrets in metadata; reviewed sizing artifact links each cap to evidence | 1–2 d plus measurement window |
| S1: local backend admission | Extend host admission for Air workers first, all spawn paths including search/vendor/side query. No remote dispatch; retain existing wire behavior. Depends E2/E3/E4 | `python3 -B -m unittest tests.test_backend_admission tests.test_provider tests.test_task_admission` — concurrent last-slot race, off/replay/drain, spawn failure, idle residency, cap lowering, parent-progress case and cleanup confirmation | 3–5 d |
| S2: local worker seam | Move spawn ownership behind one in-process/loopback worker interface, keep control state unchanged. Journal and cancel by owned identity; integrate #107 extension | `python3 -B -m unittest tests.test_backend_worker tests.test_restart_survival` — duplicate open/turn, forged generation, unknown cancel, killed worker/front, no duplicated tool call or premature release | 4–6 d |
| S3: remote Mac worker | Versioned authenticated transport, logical credential mapping, per-host readiness and metadata events. Enroll Pro explicitly; auto placement still off | `python3 -B -m unittest tests.test_remote_backend tests.test_backend_accounting` — fake two-host endpoint, dropped open ACK, partition mid-tool, replayed usage once, wrong host/account/token, old version, bounded buffers. Approved pilot: one conversation/tool cycle per enabled lane on each host | 4–7 d |
| S4: safe automatic placement | Filter/rank/reserve + Live views. Studio only after S1 reserve/latency gate; preserve explicit task-host affinity and #138 queue | `python3 -B -m unittest tests.test_backend_placement tests.test_live tests.test_work_split` — Air fills then eligible host selected, no headroom → explicit capacity outcome, stale metrics, constrained task, shared account not multiplied, continuation stays bound | 3–5 d |
| S5: same-image Linux services | #138 image/egress/runner interfaces, amd64/arm64, scoped launch broker and login policy E5. No Windows shortcut bypass | `python3 -B -m unittest tests.test_backend_container tests.test_container_capacity` — real disposable Linux Docker fixture plus fake failure injection: no socket/host home, exact process cleanup, startup crash, reservation counted once. Run existing #138 sandbox corpus as well | 4–7 d |
| S6: Windows PC enrollment | Windows-native policy → Linux admission; WSL resource ceilings; same service image, CPU sessions first. E6 resolved | `python3 -B -m unittest tests.test_pc_host_policy tests.test_pc_node` — signed-in/out, reused session ID, fullscreen, stale verdict, spoofed container, own-GPU use, reboot recovery. Approved PC pilot proves full tool cycle and isolated suite in container | 3–5 d |
| S7: staged rollout and fault/load qualification | #110 fixed, #107 tested, #138 trial gates met; Air → Pro → capped Studio → PC. Roll out one host/lane at a time | `python3 -B -m unittest tests.test_multihost_acceptance` — real local subprocess/fake-vendor scenarios plus approved fleet pilot: two suites finish, turn/tool continuation and accounting survive controlled faults within promised scope, S1 meets agreed budget, no cross-task kill | 2–4 d plus trial |
| S8: disposable delivery/cleanup (required before fleet default) | E8, #138 containment, task/export/receiver contracts; dedicated clones and cache roots; migration of legacy held/archive/recovery refs | `python3 -B -m unittest tests.test_task_delivery tests.test_task_wipe` — dropped ACK, receiver crash/corruption, private refs/untracked output, offline requester, parent exit, cancel, symlink escape, crash at each transition; prove delivered artifacts survive and no task root/volume/cache remains. Real disposable Docker/native fixture required | 5–8 d |

Total incremental multihost work: **29–49 engineering days**, not a two-hour code
change; #107/#110/#138 implementation already owned elsewhere is not included.
S0 and protocol design can run alongside #138; S1 is useful without any remote
hosts. S2→S3→S4 is the native Mac path. S5→S6 is the Windows path after the shared
seam. S8 can develop after the admission identity contract alongside S3–S6, but must
pass before S7's fleet-default rollout; otherwise only an explicitly approved pilot
with acknowledged retention deviations is possible. S7 combines them. No slice
claims a missing live/hardware lane passed.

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

Initially feature-off uses today's local backend path **through slice S1's new admission
owner**, not an unlimited escape hatch. Disable automatic placement first; stop new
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

| ID | Required owner decision / recommended answer | What stays blocked |
|---|---|---|
| E1 [ESCALATE] | Confirm identical installed stack with one active Air authority, not autonomous active-active providers. Recommend this design's (b)/(c) hybrid | Dispatch of the multihost architecture if autonomous Air-outage service is required |
| E2 [ESCALATE] | One switch + aggregate resource budget with distinct task/backend units and measured progress headroom; do not overload existing task-count semantics | Admission schema and reservation contract |
| E3 [ESCALATE] | New backend open when fleet is full: bounded front queue vs immediate retryable capacity refusal. Recommend bounded queue with visible position/deadline, separate from #138's existing per-host FIFO; specify timeout/cancel/fairness and explicit-host behavior | Automatic placement and queue activation; no invented HTTP retry promise |
| E4 [ESCALATE] | Measured per-host caps, reserves, freshness thresholds, S1 latency trigger and placement ranking; retain current protective limits pending evidence | Live caps/Studio enablement and performance acceptance |
| E5 [ESCALATE] | Resolve #138 no-long-lived-container-credentials conflict for trusted provider workers, including refresh-token ownership | Windows container vendor lanes; native Mac seam remains designable |
| E6 [ESCALATE] | PC full-screen transition: graceful turn/task draining vs preemption; whether one owner shortcut toggles hosting and local inference. Recommend graceful/no implicit kill, explicit UI distinction | PC auto policy rollout |
| E7 [ESCALATE] | Approve transport/event-spool bounds and retention, plus promised partition/restart availability. Recommend no remote reattachment in first release, existing deadlines, unknown allocations held | Remote wire and outage acceptance contract |
| E8 [ESCALATE] | Delivery receiver/central inbox, held deadline/retry/storage budget, central-vs-execution-host retention distinction. Recommend durable central receipt before wipe; deadline never authorizes destroying undelivered work | Disposable-workspace lifecycle and fleet-default rollout |

[BOUNDED] Reuse `exec_hosts` inventory, admission/containers' owning primitives,
existing backend adapters, front Registry and account/resource identities: avoids
competing routers and duplicated spend authorities. Build only the missing transport
and Windows policy bridge, with test seams, once contracts are approved.

Residual risks: shared vendor refresh-token behavior; account-wide throttling even
with spare hardware; native macOS memory estimates not hard limits; stale/failing
Windows activity reporting; frontend memory/bandwidth bottlenecks after CLI offload;
control-plane outage still stops new work; dead-host reservations intentionally
reduce availability until reconciled. Per-run isolation is not supplied by today's
shared provider bearer or #107 slice 1. A worker service is trusted infrastructure,
not a safe place to execute arbitrary task tools. None of these risks is resolved
by simply installing another copy of the Air's configuration.
