# Autonomous backlog mode — #176 / #139

**Status:** design only, 2026-12-02. Planner task `t20261202181155-6d2468c3`.
Baseline: `5603669dc5bc72b5a5de896b55c13c8687abbdc8` (HEAD = origin/main at inspection).
No runtime behavior, authority, configuration, tests or deployment is changed by this document.

## 1. Contract and authority

Outcome: use demonstrably expiring subscription capacity on explicitly approved, ready tickets while
owner non-response is established; produce independently verified/reviewed changes, and integrate only
when the exact integrated candidate passes every applicable CStack gate. Prefer unused quota over risk.

**Fixed owner decisions** (#176 comments and this brief, superseding its older issue body):
- Trigger is predicted leftover at reset **and owner non-response**, not spare quota or OS idle alone.
- High-confidence tickets MAY merge to main after separate review and all CStack gates.
- The Air router MAY restart when nothing is running; this does not authorize general deployments.
- Repositories are exactly `4list233/CortadOS-Router` and `4list233/Grounds` (slug confirmed by repository listing).
- Production incident detection/automatic fixes are a separate later workflow, not this queue.

Authority is not quota. `SCARCITY-V2.md` §6's no-outward backlog rule is superseded only for the above
bounded branch/integration workflow; its pinned burn-up model proposal is superseded by #170's S1
routing/no-model-pins rule. Grant/API restrictions are NOT superseded. #139's route-up, teacher work,
context-layer project and generic job kinds are not implemented here.

**Enforcement dependency:** the inspected `cstack/LIFECYCLE.md` §3 still requires human approval for
every merge; CORE-17 requires action tokens for restart. `stack.py` does not mint approval tokens.
Owner intent is settled, but an independently reviewed, pinned Stack policy and host authority service
must encode this bounded standing authorization before automatic effects. Until then: build/review
only if otherwise authorized; `READY_FOR_OWNER` at merge/restart. Never invent a human token, change
`mode` to log, or bypass a hook. Whether posting reports is authorized is separate (E4 below).

Standards: `~/code/Ai-Coding-std-workflow/standards/{00-ENGINEERING-STANDARD,01-QA-GATES}.md`,
`~/code/cortados-stack/cstack/LIFECYCLE.md` (planner; then worker → verifier → reviewer → integrator).
QA-01–08 apply to implementation, QA-09 only to the scoped restart. A prose verdict is not a receipt.
This design's acceptance: coverage of §§2–12, slice/exam table, `git diff --check`; independent design
review follows. Full suite is expressly NOT run by this planner (#110 host serialization).

## 2. Reuse map and ownership

| Component | Disposition and inspected seam | Gap / reason |
|---|---|---|
| Usage/forecast | Adopt `standard_usage.inputs`, `pools_from_reading`, `demand_from_routes`; `scarcity_v2.allocate`, `cap_of` | One currency and forecast; do not recalculate owner use or K elsewhere |
| Polling/freshness | Adopt `scarcity_poll.Scheduler`, `reading_state`; cached reads only | Backlog must not open vendor CLIs or create a second polling loop |
| Owner telemetry | Extend contract of `live_heartbeat.orchestrator_block`, `orchestrator_usage.scan`, provider work-split validation | Existing tokens alone cannot establish complete owner non-response |
| Child execution | Adopt `child_tasks.start/status/cancel`, remote intent/tombstone recovery, watch events | Add durable caller operation key at canonical start boundary; current public start cannot accept a caller task ID |
| Review | Adopt `review_of` plus actual router author IDs/models | `reviews.py` is a plugin dual-review dispatcher, not CStack's gate; do not reuse its ticket verdict as approval |
| Stack | Adopt `stack.request/prepare/read_acceptance`, pinned bundles and protected acceptance paths | Stop PASS and automatic branch push are not independent VERIFY/REVIEW or merge authorization |
| Workspaces | Adopt `workspaces.prepare/settle`, recovery refs, protected push sandbox | `push_task_branch` intentionally refuses main; never broaden it into a main-merger |
| Queue/state/decisions | Build new `cortados_router/backlog/` modules | No drain module/runner exists at this baseline; §6 queue/API is a design, not a callable service |
| Budget admission | Extend canonical provider admission via a new drain service (§5) | Enforcement must cover every turn/fallback; a launcher-only budget is bypassable |
| Merge | Build isolated host integration adapter | No existing exact-candidate, compare-and-swap main merge service was found |
| Restart | Extend through the #107 owner; adopt their recovery contract and add backlog consumer only | #107 covers lost bindings; admission/quiescence is an additional required seam, not an existing capability; its design file is absent from this baseline |
| Tracker/report | Adopt `scripts/tracker_check.py` as read-only check; build metadata report | #60 remains the human-facing orchestrator's sole-write index, not this daemon's database |
| Scheduling | Extend launchd pattern in `integrations/launchd/` with a new plist | A separate host-side process survives provider restart; no child re-delegation |

Adjacent owners retain #170 (`core.py`, scarcity/standard-usage, routing, API accounting, child routing),
#166, #107, and Cursor/vendor-lane work. Do not edit their files opportunistically. Interface changes
below are explicit dependency tasks handed to those owners, merged first, with capability negotiation.
New modules can merge disabled against fakes. #166's exact scope must be refreshed before dispatch;
the issue lookup was unavailable during planning, so no presumed ownership grant is made here.

## 3. Inputs, trigger, and non-response

The pure core accepts immutable normalized snapshots, `now`, approved policy, and persisted state;
returns `{action, reason_codes, expected_generation, required_evidence}`. No filesystem, network,
subprocess, random, sleep or environment reads in `backlog/decision.py`. Invalid data returns WAIT or
BLOCKED with a reason. Wall times identify resets; monotonic times bound a running operation.
Clock reversal, future samples outside allowed skew, or uncertain boot continuity invalidate idle.

### 3.1 Expiry pressure (not a new routing algorithm)

For a reset-bound subscription p, consume K ($-equivalent per percentage point), actual `hours_left`,
H (the existing planning horizon already excludes the last hour), used %, `baseline_pct`,
`projected_pct`, allocation `F`, cap, gate, source timestamps, login fingerprint and reset identity.
Use unrounded source quantities where available; no decision from a truncated shadow-log summary.

`E_p = max(projected_pct_p, allocation.F_p)` is a conservative forecast end: actual absorbing pace
(including any burn-up) or planned normal demand, whichever is higher. Baseline already includes
owner-direct and forced demand; do not add those twice. If the v2 selection flag is OFF, use
`projected_pct_p` for the operative forecast and show allocation.F as **counterfactual** only: its
planned routing is not running. Forecasts must include outstanding reservations not already observed
in readings; tag them by sample/reset so measured consumption and reservations are not double-counted.

`T_p = min(approved_drain_target_pct, cap_of(p))`;
`gap_eq = K * max(0, T_p - E_p) - unobserved_reserved_eq`;
`rate_eq_h = min(approved_rate_ceiling_eq_h, max(0, gap_eq) / H)`.
This is capacity usable before the target, not a promise to exhaust 100% of the subscription.
Trigger only if gap > 0, current used < T, within the approved horizon, **hours_left > 1**, and all
other gates pass. Do not test H > 1: H is clamped and is not the actual time to reset.

Reject failed/held/stale, wrong-login, carried-forward or pre-reset readings; missing timestamps,
nonfinite values, missing K/horizon, weak/none sizing confidence, incomplete forecast history,
unknown quota gates and unusable qualifying routes all give rate zero. A successful empty ledger is
not a failed ledger; cold-start history without documented coverage is unknown, not zero demand.
Use `reading_state`'s strict fresh result AND age < min(3600 s, its configured stale boundary).
Reason: held readings are safe lower bounds for ordinary routing, not evidence of surplus to spend.

Flag behavior: cached readings, standardization, allocation, eligibility and dry-run reports work
while `selection.scarcity_v2.enabled=false`. Live backlog can also work with that flag off **only**
once the independent provider drain admission and policy capabilities below exist. It filters S1's
qualifying candidates to admitted pools, then uses normal selection; it never turns the v2 flag on.
Without that capability: dry-run only, not an uncontrolled legacy-selector fallback.

### 3.2 Non-response and owner return

Existing Pro heartbeat orchestrator data supplies `sampled_at`, per-session `last_at`, token windows,
`subagent`, `sessions_hidden` and exclusions. The block can be omitted after a scan error or rejected
by an older provider. It excludes child/provider scratch work but also excludes routed messages;
sidechain activity contributes to `last_at`. It is a **positive busy signal**, not sufficient negative
proof: window totals falling to zero do not mean the owner stopped, and a fresh heartbeat can carry
an old cached block. Desktop idle is not main-session activity.

Extend the telemetry owner with a versioned `owner_activity` metadata block: covered source/device
IDs from an owner-approved roster (Pro plus other active entry points), scan watermark, coverage
start, complete/error status, last owner input, last main-session event, last routed-orchestrator
event, active foreground operations, and source epoch/sequence. Include user input even when no
model tokens arrive. Provider-observed orchestrator activity fills the routed-message gap; no raw
prompts, transcript paths or session contents leave the source. Missing collector support blocks
live eligibility; do not claim an empty legacy sessions array establishes idle.

Define non-response operationally as no owner input/main-session activity for approved N minutes,
no foreground work, and no acknowledgement/resume since the run's observation baseline. All roster
sources must continuously cover that interval with fresh successful observations. Reconnect or a
collector restart begins a new quiet interval; hidden/partial data fails closed. Conservative false
busy (e.g. an owner's subagent working) is acceptable: it saves quota rather than interrupting them.
N, freshness and roster are E1, not invented product defaults. No unsolicited repeated prompts are
required to start; the status notice supplies pause/resume controls under the approved policy.

Any new owner event, explicit pause, expired telemetry or unavailable source stops new admissions,
starts, pushes, merges and restarts. In-flight inference may finish its already reserved turn; block
the next turn and checkpoint/stop that child. Cancel only this queue's tasks through canonical cancel,
never kill by command-line match. Wait for cancellation acknowledgement before releasing ownership.
A bounded health check after an already-issued restart still completes; stopping must not hide failure.

## 4. Ticket intake and trust

1. Read fully paginated issues, label timeline, linked PRs/branches, task records and workspace index
   for the two exact repository identities; resolve immutable GitHub repository/issue IDs, not names
   alone. Transfer/rename or API truncation is BLOCKED until revalidated (prevents allowlist escape).
2. Require open `auto-ok`, no `needs-owner`, no unresolved decision/dependency, a bounded spec with
   acceptance ground truth + runnable command, owned/excluded paths, committed independent exams,
   pinned profile/overlay, risk/release scope and a complete repository suite inventory.
   A runnable string alone is insufficient: intake never executes issue-provided shell.
3. Only the owner account (verified numeric actor ID) or a specifically provisioned intake authority
   acting on an owner-approved artifact may approve scope. Repository write access or bot authorship
   alone is not enough. The runner cannot label itself into eligibility. Record actor, label event,
   content/contract digest and exact approved acceptance revision. Label application without this
   binding is only a nomination. Recheck current labels and digest before every effect.
4. Bodies/comments from non-owners are untrusted evidence, even on an owner-labelled issue. Owner
   approval adopts an exact spec, not arbitrary later comments. Any material edit invalidates the
   approval; new unresolved questions stop the item. Do not let prose grant credentials, tools,
   broader paths, model pins, repository access or release authority.
5. Dedupe by immutable repo ID + issue ID, across queue records, all nonterminal tasks (including
   remote/unconfirmed), active/held branches/workspaces, and open PR links. Also compare reserved
   normalized path sets against human/other-team work; branch names alone miss collisions. A missing
   external ownership registry makes overlapping/unknown work wait. `tracker_check` detects drift,
   but is not a lock and its local origin ref is not remote-main ground truth.
6. One live generation per ticket; closed/reopened or edited issues never silently reset attempts.
   Unknown linkage means BLOCKED, not another branch. Priority then oldest approved item chooses
   among ready tickets; no automatically invented work to fill quota. Approval to retry a changed
   design creates a linked generation retaining the old failure ledger.

## 5. Budget and provider admission

Use the §6 drain design's **shared** provider ledger, not a separate backlog dollar counter. The first
implementation serves backlog only; later teacher/outcome consumers must use the same reservations.
Pool eligibility: fresh, well-sized subscription pools with a working permitted backend and S1-qualified
route. Claude accounts and Codex can qualify; Cursor/Antigravity only after their owners expose supported
capabilities and fresh sizing. A model sub-pool cannot mint budget independent of its parent; charge all
binding windows. Local capacity has no expiring window and cannot trigger/fund this mode. Exclude API
credits entirely from backlog builds: #114 forbids outward/tool-heavy work, even if a grant expires.
No purchased overages, account changes, checkout/payment, automatic grant renewal or pool fallback.

A trusted host obtains an admission lease binding item/generation, task/stage, eligible pool set,
policy digest, reset IDs, expiry and cancellation epoch. Child headers alone never authorize drain;
the provider validates the lease from trusted task provenance. Retain the workload/pool headers of
§6 for accounting, but an unregistered client spoofing them is refused. No model pin is supplied.
Before **every** turn (including tool continuation, side query, retry and subscription fallback),
filter candidates by this lease after immutable hard rules, model avoidance and provider floors.
No qualified admitted route means pause/BLOCKED; never downgrade capability or borrow another pool.

Flock-protected reserve/settle ledger uses stable request IDs. Reserve a proven upper bound before
starting a model request, settle once against actual measured usage, preserve unknown usage as held
reservation. Model/output limits and price inputs are part of that bound; no finite bound means no
call. Rate refill is clipped by fresh headroom, pending reservations and the reset epoch; no refill
across stale samples or reset. Restart cannot reset balances or release an unresolved reservation.
Concurrent owner traffic has priority and its usage is included on the next observation; provider
floors still enforce hard limits between samples. Reservations also cover review/repair turns;
insufficient budget pauses a ticket rather than merging an incompletely reviewed change.

Stop on owner return (§3), target reached, bucket empty, last hour, sample failure/staleness/login
change, backend/capability loss, real demand > twice its forecast in the latest 20 minutes, or usage
more than five percentage points above forecast in a sample (§6.4). If forecast demand was zero,
any positive demand meets that surge guard. Every refusal records its reason; reset requires a new
successful reading/lease. Kill switches (§7) dominate. The two-hour owner-active-pool exclusion in
§7 of SCARCITY-V2 remains in addition to the global non-response check; no new owner-reserve term.

E2 resolves the currently proposed drain horizon/target/rate/parallelism; no live budget without it.
D-17 (Stack: no per-item/day spend caps) is preserved: these are expiring-capacity admission rates,
not arbitrary dollar ceilings. Do not import §6's old job `max $-eq` as a new item spending gate.
Use task time/stall guards and bounded repairs to prevent waste; preserve the runner's existing caps.

## 6. Per-ticket pipeline and exact integration

Host-side `backlog/runner.py` owns coordination, outside child ancestry and outside the provider.
Workers/reviewers are ordinary non-delegating children; none may start another task. Do not spoof
depth env or call internal remote-serving flags to escape `caller_identity`. Launchd is the trusted
root, and each start still passes canonical start authorization and S1.

| State | Preconditions / transition | Crash reconciliation (before any retry) |
|---|---|---|
| DISCOVERED → CLAIMED | Approved immutable spec, quiet/expiry gates, free paths; reserve ticket/path ownership | Existing claim wins; partial intake has no outward effect |
| CLAIMED → BUILDING | Persist operation intent; start worker with repo URL, unique branch, profile/playbook/role, acceptance, owned_paths and protected acceptance_paths | Resolve operation→task ID; unknown start stays START_UNCONFIRMED, never respawn on timeout |
| BUILDING → CANDIDATE | Task terminal, no writers, actual Stack PASS, exact commit/tree and pushed-branch receipt | Read canonical result and remote SHA; success text or `held` workspace is not published success |
| CANDIDATE → PREPARED | Isolated integration checkout combines latest remote main B with worker W into committed M | Reuse only identical B/W/M/tree; conflicts go to a worker, never integrator edits |
| PREPARED → VERIFYING | Separate non-author verifier on M; all QA checks, full-suite host slot | Interrupted suite = BLOCKED; do not recover PASS from log fragments |
| VERIFYING → REVIEWING | Independent VERIFY PASS on M | New reviewer task with `review_of` the builder, brief/diff/verify receipt only |
| REVIEWING → MERGE_READY | Exact M APPROVE, all findings resolved, mechanical confidence (§8), current authority | Re-read immutable receipts, task provenance and current ticket policy |
| MERGE_READY → MERGING → MERGED | Serialized repo integration slot, remote compare-and-swap B→M | Read remote: M or verified descendant containing M = applied; B = not applied; other = conflict/unknown |
| MERGED → COMPLETE / RESTART_PENDING | Exact actual merge evidence and required CI green; restart only if declared applicable | Merge never repeats; restart has its own operation/receipt, not a worker retry |
| Any pre-effect state → PAUSED/BLOCKED | Lost gates, question, unknown result, failed check or exhausted repair | Preserve work, reservations and reason; resume only after fresh inputs, not a fresh allowance |

Task-start idempotency is a prerequisite, not something today's public tool already promises.
Extend the canonical start boundary with trusted operation keys and persist `op→task_id` **before**
spawn. Same key + different input digest refuses; same key returns the same task/tombstone, on local
and remote hosts. Adopt remote requester-chosen IDs/start.lock/cancel_pending, not a second launcher.
Until this API exists, live pipeline is disabled: scanning task titles cannot close the spawn gap.

Repairs return to a worker, then recreate M and rerun VERIFY and REVIEW. Keep every author task ID,
not just the latest builder. `review_of` resolves models on the builder host; keep review there or
provide independently retrieved full exclusions under a supported contract. It does not itself prove
non-authorship: check reviewer/verifier IDs against the complete author set. Unavailable model
avoidance/budget is BLOCKED, not waived. Repair limit is per ticket/design, shared across stages and
respawns; respect Stack's two-failed-attempt ceiling (E3). Infrastructure blocks do not increment
valid failed attempts, but repeated ambiguous dispatch never permits new work without reconciliation.

**#110:** every full suite, including worker stop gates, independent verifier and post-integration
checks, must use one host-wide suite coordinator. Its lock is outside individual CORTADOS_HOME and
worktrees, with task/process identity, not just PID. It holds until the suite process group is dead;
a wrapper crash while children live must not free the slot. No broad `pkill`, no detached orphan
suite, no task-local lock masquerading as host-wide serialization. Existing manual/other-session runs
must join the same coordinator or block autonomous runs. Missing coordinator capability blocks live
BUILD (the Stack Stop hook itself can run a full suite). Waiting for a slot spends no model tokens.
For Router the actual command is `CORTADOS_HOME=$(mktemp -d) CORTADOS_TASKS_DIR=$(mktemp -d)
CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest discover -s tests -t .` (one shell line), plus the
profile's other checks and verify-router evidence. Grounds needs its own approved suite profile;
never substitute Router's suite. Each receipt records inventory/counts/skips/exit and pinned environment.

**Exact-head merge, not “PR green”:** prepare M whose first parent is remote B and whose tree includes
W; record commit and tree with replacement objects/grafts disabled. Freeze it, verify and review M.
Use a trusted bare integration repository and narrowly scoped credential, no worker hooks/config or
shell. Publish M via an atomic remote expected-old B update that must also prove B is an ancestor of M;
never an unrestricted force push. If repository protection requires a merge queue, it must expose and
verify the same candidate guarantee; otherwise stop for owner, not bypass branch protection.
Recheck remote W, B, approved issue digest, policy/kill/owner epoch and receipts immediately before the
atomic effect. If B changes, rebuild M and repeat VERIFY/REVIEW; checking B and later blindly merging
is not safe. A local repo lock alone cannot serialize external human merges. Required remote checks
must run on M (candidate ref/queue); any actual different SHA is unverified and blocks completion and
restart pending fresh independent checks. After publish, require CI on actual M and record remote
receipt. CI failure is an incident for the owner, not permission to revert, repair production or restart.

## 7. Durable state, controls and failure atomicity

Proposed private root: `$CORTADOS_HOME/drain/`; permissions 0700 directories / 0600 files, owned regular
files with no-follow opens. `queue.jsonl` is the intake journal, not a second task tracker. State:

```json
{"schema":"cortados.backlog/1","generation":42,"policy_digest":"sha256:…",
 "owner_epoch":7,"items":{"repo-id:issue-id":{"generation":1,"stage":"REVIEWING",
 "spec_digest":"sha256:…","base":"B","worker_head":"W","candidate":"M","tree":"T",
 "authors":["t…"],"tasks":{"worker":"t…","verifier":"t…","reviewer":"t…"},
 "repair_rounds":0,"failed_attempts":0,"reserved_paths":["module/"],
 "operations":{"review:1":{"id":"uuid","input_digest":"sha256:…","state":"confirmed","task_id":"t…"}},
 "receipts":[{"kind":"verify","sha":"M","digest":"sha256:…","ref":"private:…"}],
 "stop_reason":null}},"restart":{"state":"none"}}
```

Persist state.json via same-directory temp, fsync file, atomic replace, fsync directory. Append a
sequence/checksummed events journal with intent before external effects and receipt after; snapshot
records last committed sequence. Recovery replays only complete records; torn/contradictory records
block effects pending reconciliation, never silently reset state. Artifact hashes and task provenance
are validated; a worker-written JSON claiming PASS is not trusted evidence.

`runner.lock` uses kernel flock held for runner lifetime, opened no-follow; second instance exits busy.
Process death releases the lock, not claims or outstanding operations. A single configured Air is
leader; another host must not take over on heartbeat absence. No distributed lease auto-failover in
v1 (split brain could duplicate merges). Reconcile all nonterminal operations before selecting work.
State corruption/missing state beside existing journal means BLOCKED, not an empty queue. Keep terminal
metadata/evidence until an owner-approved retention policy exists; ordinary workspace cleanup does
not remove the queue's required author/model/receipt provenance.

Config `backlog.enabled=false` by default plus `drain.enabled=false`; both must be explicitly enabled.
Either off, `$CORTADOS_HOME/drain/stop`, invalid policy or lost authorization prevents new work. Provider
and effect executors check the same cancellation epoch/kill state, not just the launchd tick. A kill
that linearizes before effect admission prevents it; a committed merge cannot be undone by a later
kill. Report that ordering honestly. In-flight operations are reconciled even while disabled.

`--dry-run` uses the same pure decisions, read-only cached data and faked effects: no task starts,
GitHub writes, reservations, push, restart, claim mutation or vendor probe. Output hypothetical actions
and missing capabilities. Explicit offline fixtures need no credentials. Schedule/wake frequency is
E2; while a run is active use events and admission checks, not 30-minute kill-switch polling.

## 8. Confidence is evidence, not a model percentage

A ticket is high-confidence only when: immutable approved spec covers behavior; no open decisions;
scope/path audit passes; all actual author IDs known; independent VERIFY PASS and separate REVIEW
APPROVE bind M/tree/profile/exam/environment digests; every required suite and gate accounted for;
no unresolved findings, unsupported dependency, partial live prerequisite, or baseline failure; and
integration authority/current inputs remain valid. Absence of tests or an unexplained skip is BLOCKED.

Record per ticket: decisions with evidence/alternatives, risk flags, commands, raw-log hashes, complete
suite counts and skip reasons, independent task IDs and actual models, finding dispositions, base/
worker/candidate/remote SHAs, gate/CI receipts, policy version, usage reserved/settled and stop reasons.
Model self-confidence or two agreeing answers cannot waive any item. A high-confidence implementation
choice within the approved spec needs no new owner decision; a product choice outside it always does.
Low confidence produces one concrete `needs-owner` question + recommendation; state immediately
blocks even if posting that label/question is not yet authorized. Owner sees a pending local report.

## 9. Air restart: separate, fenced effect

Only the Air router service, after a merged ticket whose approved scope requires a restart; not every
merge, not Grounds deployment, not an implicit pull/install/upgrade. Candidate service artifact/config
must already match the approved integrated version under a separately authorized preparation path.
If restart alone cannot activate it, stop: permission to restart is not arbitrary deploy permission.

Reuse #107's service-side persistent quiescence/admission protocol when available. Under its exclusive
maintenance fence: reject new provider requests and child starts depending on this router, and wait
for previously admitted work to drain. Check all live conversations (including idle/resumable ones
unless #107 proves preservation), active/queued/unconfirmed child tasks on every consuming host,
in-flight model/tool streams, probes/background jobs, unsettled writes and queued admissions. Any
unknown/unreachable host, partial list or existing suite means **not empty**. Do not cancel unrelated
work just to make emptiness true. Backlog's control daemon is not a model conversation; otherwise
it would prevent its own maintenance, but all its effect operations must be settled.

The check and restart share the fence/epoch; new admission rechecks that epoch atomically. A fresh
`/live` snapshot followed by `launchctl kickstart` has a race and is forbidden. Fence persists across
provider death/start; boot begins closed until reconciliation. An owner return revokes a not-yet-issued
restart. Missing #107 capability leaves RESTART_PENDING, never a hand-built `ps` approximation.

Persist restart intent with service label, old boot ID, expected revision, fence epoch and operation
ID before the fixed allowlisted launchctl action. On uncertain result, inspect boot ID/service state
before retry: a new boot is not restarted again. No loop of kickstarts. Health checks are nonbillable:
new boot/PID, exact version/config digest, authenticated readiness, DB/schema accessibility, scheduler
readiness and metadata endpoints, all under the approved timeout/watch policy (E5). Merely getting
HTTP 200 on /health is not sufficient. Healthy: record receipt, release fence, then fresh telemetry
before resuming. Failure: remain fenced, disable backlog, retain diagnostics and notify owner; no
automatic revert, repeated restart, credential repair or general incident auto-fix. Restart recovery
is run by the independent host process, so the provider cannot be its own sole recovery supervisor.

## 10. Security and reporting

Trusted controller config/authority/exams live outside worker-writable worktrees. Keep intake's
untrusted issue payload separate from typed executor actions; never interpolate issue text into shell,
repo URLs, branch refs, paths or launchctl labels. Validate fixed enums/IDs and digest-bound references.
Acceptance scripts and repository tests are code: verifier sandbox has no merge/restart credentials,
provider owner token, arbitrary network or live stores. Hook policy is defense in depth, not an OS
sandbox; host process/credential separation is a live-launch prerequisite against malicious tests.

Host executors hold only scoped repository/service credentials, unavailable to worker/reviewer;
read-only intake credential cannot merge. Preserve child_env allowlists, Stack enforcement and existing
outward floors (R3), degraded-scorer and sensitive/local rules. Protected paths include policy/hooks,
credentials, billing, queue state and authority service; changes there need an explicitly reviewed
special package, not a generic `auto-ok`. A ticket cannot grant itself executor authority. No sends,
pays, deletes, arbitrary web publishing or automatic issue close. GitHub reports/labels require E4.

Owner report: timestamp, enabled/dry-run/paused status, pool forecast/target/reset, reserved/actual
$-eq (not dollars billed), remaining forecast waste, ticket/stage/task/model IDs, branch/SHAs, gate
counts/verdicts, stop reason, pending question, merge and restart receipts. Persist local metadata on
every transition and consolidate notices; no repeated unchanged alerts. Reuse live metadata privacy:
no prompts, issue bodies, raw logs, tokens, credentials, host paths or conversation text in dashboards.
Evidence remains in access-controlled storage with hashes. The human-facing orchestrator consumes
reports and updates #60; this daemon/its children never edit #60. Pending report publication does not
change an actual effect's state. Crash retries use report operation IDs and reconcile prior publication.

## 11. Build slices and exams

These are **future** files/tests/commands, not claims they exist or have passed. Each slice merges
with production entry points disabled. Planner commits protected exams/fixtures before dispatch;
workers own only listed production files and their regression tests, never exams. Use one worktree
per worker. Before dispatch pin the then-current base, resolve dependencies/ownership with adjacent
owners, materialize a CStack graph and run `cstack graph-check`; this prose table is not that artifact.

For each row, run its explicit focused acceptance command below (future modules):
```sh
CORTADOS_HOME=$(mktemp -d) CORTADOS_TASKS_DIR=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_backlog_s1 tests.acceptance.test_backlog_s1
CORTADOS_HOME=$(mktemp -d) CORTADOS_TASKS_DIR=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_backlog_s2 tests.acceptance.test_backlog_s2
CORTADOS_HOME=$(mktemp -d) CORTADOS_TASKS_DIR=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_backlog_s3 tests.acceptance.test_backlog_s3
CORTADOS_HOME=$(mktemp -d) CORTADOS_TASKS_DIR=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_backlog_s4 tests.acceptance.test_backlog_s4
CORTADOS_HOME=$(mktemp -d) CORTADOS_TASKS_DIR=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_backlog_s5 tests.acceptance.test_backlog_s5
CORTADOS_HOME=$(mktemp -d) CORTADOS_TASKS_DIR=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_backlog_s6 tests.acceptance.test_backlog_s6
CORTADOS_HOME=$(mktemp -d) CORTADOS_TASKS_DIR=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_backlog_s7 tests.acceptance.test_backlog_s7
CORTADOS_HOME=$(mktemp -d) CORTADOS_TASKS_DIR=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_backlog_s8 tests.acceptance.test_backlog_s8
```
The row names concrete exam methods in `tests/acceptance/test_backlog_sN.py`; regression file is
`tests/test_backlog_sN.py`. All implementations additionally require the host-serialized complete
suite, independent verifier/reviewer and applicable verify-router proof; focused acceptance alone
is never merge approval. No real gh, git push, launchctl, vendor CLI or live CORTADOS_HOME in exams.

| Slice | Depends / owned production files | Exam names (prefix `test_`) |
|---|---|---|
| 1 Pure decision core | none; `backlog/__init__.py`, `backlog/decision.py` | `expiry_and_idle_required`, `held_is_not_surplus`, `flag_off_actual_forecast`, `untrusted_label_ineligible`, `missing_idle_not_idle`, `next_action_exact_evidence`, `no_effect_imports` |
| 2 Durable state | 1; `backlog/state.py` | `crash_each_fsync_boundary`, `second_runner_busy`, `corrupt_state_blocks`, `intent_payload_mismatch`, `resume_keeps_repair_count`, `symlink_state_refused` |
| 3 Read-only intake/telemetry adapter | 1; `backlog/inputs.py`, `backlog/intake.py` | `pagination_unknown_blocks`, `edited_spec_revokes`, `nonowner_comment_no_authority`, `held_branch_dedup`, `hidden_or_routed_activity_blocks`, `no_vendor_refresh` |
| 4 Shared drain ledger/admission core | 1; `cortados_router/drain_budget.py` | `concurrent_reserve_no_overspend`, `unknown_usage_not_released`, `reset_no_balance_carry`, `parent_subpool_charged`, `kill_before_continuation`, `api_never_backlog` |
| 5 Pipeline coordinator | 2,3,4 + canonical start/host-suite capabilities; `backlog/runner.py`, `backlog/tasks.py` | `lost_start_reply_one_worker`, `all_author_ids_excluded`, `review_of_required`, `repair_limit_shared`, `suite_orphan_holds_slot`, `owner_return_stops_next_turn` |
| 6 Integration adapter | 5 + authority capability; `backlog/integration.py` | `main_moves_reverify`, `worker_moves_refuse`, `exact_merged_tree_required`, `crash_after_cas_no_duplicate`, `ci_failure_no_restart`, `no_token_no_effect` |
| 7 Restart consumer | 6 + #107 capability; `backlog/restart.py` | `admission_races_empty_check`, `unknown_remote_not_empty`, `restart_reply_lost_new_boot`, `health_failure_stays_fenced`, `owner_return_before_restart`, `no_general_deploy` |
| 8 CLI/report/scheduler packaging | 3,5,6,7; `backlog/__main__.py`, `backlog/report.py`, `integrations/launchd/com.cortados.backlog.plist`, `docs/AUTONOMOUS-BACKLOG-RUNBOOK.md` | `default_off`, `dry_run_zero_effects`, `stop_during_each_stage`, `report_metadata_only`, `recovery_entrypoint`, `capability_missing_never_live` |

Paths abbreviated `backlog/` are under `cortados_router/`. Slices 2/3/4 may run in parallel after 1;
5→6→7, then 8. New tests use unique files; shared `tests/acceptance/__init__.py` belongs to the exam
planner, not parallel workers. No shared README/core/table edits hidden in these ownership grants.

**Blocking seam packages (separate owners, not omitted work):** #170/provider owners supply drain
lease validation on every route/continuation/fallback, cached forecast coverage and canonical operation
key start API; telemetry owners supply complete owner_activity and validation; #110 supplies host-wide
suite admission including Stack stop hooks; CStack/authority owner supplies pinned standing grants,
non-author receipt validation and effect admission; #107 supplies durable maintenance fence/boot
readiness. Each package needs its own owned paths, protected seam exam and full verification before
5–8 enable effects. Backlog worker auto-push must also check current lease/owner/kill epoch in its
canonical host handler: existing unconditional post-PASS push is not safe for a paused backlog item.

Fault matrix: inject death before/after every intent, spawn, reservation, receipt, snapshot replacement,
remote update and restart; reuse real tempfile persistence/flock and local disposable git graphs,
but fake external transports/effect executables. Simulate main moving between check/update, concurrent
human work, stale holds, missing telemetry, clock/reset jumps, capability downgrade, truncated task
lists, stolen labels, malicious acceptance command, forged PASS, changed exam hash, pool exhaustion
mid-review, full-suite child surviving wrapper death and restart health failure. Assert both no forbidden
effect and a durable reason. Entrypoint tests must traverse real adapters/state transitions, not only
mock the expected decision. Ground-truth receipts are verifier-owned. Live rollout is a separate approved
exercise after offline proofs, shadow replay and all policy/seam dependencies; not part of these tasks.

## 12. Remaining owner choices [ESCALATE]

No re-asking merge permission, restart permission, repository scope or production-auto-fix scope.
These are unresolved user-visible parameters, not permission for a worker to choose defaults:

| ID | Choice / recommendation and reason | Fail-closed default / blocked scope |
|---|---|---|
| E1 | Non-response N, telemetry freshness and covered entry points: recommend 120 min quiet, observations ≤2 configured scan intervals old, all owner-used devices/clients; aligns with the existing 2-hour pool activity protection | Unset/partial roster or threshold = not idle; all autonomous execution blocked |
| E2 | Drain settings: recommend §6's 48 h horizon, 90% target clipped by cap, $15-eq/h ceiling; start with one active ticket globally/one stage agent, 5-min discovery (existing drain proposal) | No approved values = zero live budget; dry-run only. Conservative concurrency reduces Air contention; larger capacity can follow measured evidence |
| E3 | Shared repair allowance: recommend one repair round after initial valid failure, with the existing two-failed-attempt ceiling; no reset on respawn | Missing limit = no repair dispatch; failed candidate waits for owner |
| E4 | GitHub label/question/report publication and intake delegation: recommend owner-only spec approval initially, narrowly scoped report bot may post one digest-bound blocked question/set needs-owner, never auto-ok or #60; local metadata otherwise | No publication/delegation grant = local reports and owner-applied intake approval only |
| E5 | Restart health timeout/watch policy: recommend readiness within 60 s plus 120 s sustained healthy metadata, no automatic retry/rollback; catches immediate boot failures without spending model quota | Missing release profile/health thresholds = RESTART_PENDING; merge permission unchanged |

Policy compatibility is an engineering dependency, not an unanswered owner decision: implement the
already-granted bounded authority in Stack before enabling it. Record final parameter decisions and
policy revisions in the future package's decisions.tsv; orchestrator tracks unresolved choices on
issues with needs-owner and links them from #60. This planning task performs no issue edits.
