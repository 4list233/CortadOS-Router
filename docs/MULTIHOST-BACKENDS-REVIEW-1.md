# Review: docs/MULTIHOST-BACKENDS.md @ 8ed142c

**Verdict: REQUEST_CHANGES** (design document; needs an amendment, not a rewrite)

The principles are sound: one accounting authority, the host grants the reservation, an ambiguous start is never re-placed, undelivered work is never wiped, and the Docker socket is never exposed.

Three things block it:
- It starts with a new platform although cheaper relief exists in today's code, which it never mentions.
- It rejects only a weak form of the per-host provider option.
- Its Pro, PC and wipe plans miss facts already in the repo.

## 1. Is the recommendation right?

One control authority on the Air is right. Streaming every backend turn through the Air (S2–S3) is not yet justified.

**Missing option (a′): regional provider with a central authority.**
- Each host runs today's `server.py`, including its own `Registry`, bridge, shim, tool waits and replay.
- Routing and accounting already enter `Registry` through 11 callbacks, set in the constructor and in `serve()` (`server.py:5255-5290`): `router`, `executed`, `log_outcome`, `log_tokens`, `floor_turn`, `floor_search`, `floor_release`, `refusal_route`, `local_recheck`, `sensitive_cloud`, `route_note`. Those become RPCs to the Air.
- API-credit and local lanes stay on the Air: they are proxied, and the Air stays the only spender.
- The objection in §2(a), "continuation breaks when clients move", does not apply to a child task. It keeps one `provider_url` for life (`child_tasks.py:5992`). "Scarcity spent twice" is solved by the central decision.
- It removes the remote turn/event/tool-result protocol and its buffers. An Air restart need not kill remote conversations.
- It is not free. Work left: direct `core` calls outside the callbacks (`server.py:835,1042`), the search lane, `vendor_lanes_config`, run records/Office/Live aggregation, absolute `config_dir`/`codex_home` in routes, idempotent accounting, and what happens to a turn when the Air is unreachable.
- My rough estimate is 7–11 days against 11–18 for S2–S4. The document should compare both properly.

**Cheaper first step: yes, do it first, with a limit.** Moving runners alone moves the client processes and suites, not the backends. The Air's backends need their own cap. Both are in the two slices below.

## 2. Findings

### Blocking

1. **§2, §11: option (a′) is missing.** Fix: add it and compare it honestly. Drop the facade role, or justify it: `provider_url` already points the Pro and Studio at the Air, so a facade adds a hop and no capacity.

2. **§5, §11 S1: the existing backend cap is never mentioned.**
   - `MAX_SESSIONS` (env `CORTADOS_PROVIDER_MAX_SESSIONS`, default 128, `server.py:82`) reserves before routing. It retires recoverable sessions idle over 120 s, then returns a 503 (`1109-1168`). Doc: PROVIDER-PLAN.md:58.
   - The incident's roughly 123 processes may have sat just under 128, though processes are not sessions.
   - S1 must extend this owner, not add a second one. These gaps need naming:
     - One-shot and side queries are never counted (`keep=not one_shot`, `3439`, `3490`).
     - The search lane spawns separately.
     - Local, API and vendor sessions do count, although they hold no resident CLI.
     - A superseding rebuild skips the cap check (`1621`).
     - Tool-waiting sessions are never retired.
     - Each pressure retirement can cost one of `REBUILD_MAX=5`; a session with none left is not retired.

3. **§5: residency, a likely main multiplier, is not analysed.**
   - A finished run's backends wait out `IDLE_S` (30 min). Nothing in the reaper releases them at run end.
   - A tool-waiting backend gets 3 h **even if its run has ended or been cancelled** (`1934`: `awaiting or child`).
   - "Ended" is read only from the Air's own `child-tasks.jsonl` (`938-945`). **So moving tasks to the Pro or Studio today makes backends stay on the Air longer**: idle ones get up to 3 h instead of 30 min.
   - Fix: an authenticated, idempotent "run ended" release from the runner or host, as the first code slice.

4. **§6, §11 S3: the Pro is not reachable.** The Pro has no `ssh` entry ("nothing ssh-es into the laptop", `exec-hosts.example.json`; `exec_hosts.py:14-16`). It also sleeps, travels and runs on battery. S3 enrolls it first with no transport, and automatic task placement from the Air would be refused. Fix: worker-initiated outbound connections, or an explicit owner decision to allow inbound access. Pilot elsewhere if neither.

5. **§6–7, §11 S6: the PC plan contradicts recorded facts.** PC-RTX3060-ENROLLMENT.md says:
   - WSL was removed by the owner; reinstalling is `[ESCALATE]`.
   - With Strata's 35B loaded, 18.75 GiB sits in host RAM and **0.4 GiB was free**, so session capacity is about zero.
   - The PC was asleep or off when checked.
   - sshd's job object kills runners when the ssh call ends.
   - It recommends against making the PC an execution host.

   The later owner goal supersedes that last advice, but not the physics. Fix: cite the runbook; add WSL reinstall and "Strata loaded **or** hosting tasks" as owner questions; add distro keep-alive, wake/sleep and Tailscale-in-WSL. 3–5 days for S6 is not credible.

6. **§10: wiping breaks contracts keyed on the task directory.**
   - The requested id's directory existing is what makes a start replay idempotent (also `task_admission.guard`). Wipe it, and a delayed start can **launch the task twice**.
   - `review_of` reads the builder's `meta.json`/`result.json` on the same host and refuses otherwise (`788-812`). A wiped builder cannot be reviewed.
   - Status, watch, cancel tombstones and parent records have the same problem. The journal in step 6 is deleted after the ACK.
   - Fix: keep a small durable id tombstone with terminal state and `builder_models`, held centrally and on the host for longer than any retry.

7. **§9, §11: no slice limits full suites.** There were 13 concurrent suites on 8 cores. The text says "serialize per host", but no slice builds it, and instructions alone did not hold. #110's r2 branch is only a WIP commit (ef5d319, "unfinished work"), so it is not close to fixed. Fix: a host-wide suite lock in slice 1, and no full suites on the Studio.

### Major

8. **§4 accounting:** `core.log_tokens` is additive with no event key (`core.py:2170-2197`), so a retried RPC double-counts. `log_outcome` and `log_execution` need the same audit. Fix: make the idempotency schema and migration a named prerequisite. Define a quota-floor reservation held by a partitioned host: expire, hold or reconcile.

9. **§5 manifest rollout:** `Host` rejects unknown fields (`exec_hosts.py:73-82`), and all hosts share one file. Adding fields before every checkout is upgraded makes starts fail on the old ones. Fix: code first, config second, or a separate file.

10. **§1 conflict with `feat-host-toggle-cap`:** the branch leaves the **Air uncapped** (`null`) and changes nested workers' default from `here` to the configured default (the Air). Both raise Air load. It also refuses rather than queues. The document notes only the "sole powerhouse" wording. Fix: require a finite Air cap and revisit the nested default before merge.

11. **§8 credentials:** "no owner bearer on workers" is a target, not today's state. The Studio already holds a token accepted on an owner-only view (STUDIO-ENROLLMENT.md), and hosts read the provider token for children. Fix: state this, and make scoped per-host/run tokens a slice **before** the PC or any new machine. Estimate it; none does now.

12. **§5 and E4, Studio S1:** #116 records the latency guard failing to trigger, with 63% of decisions degraded, and swap in use. Its fix branch is recorded as awaiting review. More subagents also mean more S1 scoring, which no capacity model covers. Fix: no Studio tasks until a real `/score` p90 guard is proven; then 1 light task, no suites, no backends, low QoS, respecting the trainer lock. Add S1 throughput to S0.

13. **§9 sizing evidence is ignored.** The linked PRD §4.1 measured the Air on 2026-12-01: 28 Claude bridges = 5.3 GiB and 13 Codex app-servers = 1.1 GiB. Scaled to 49 and 74, that is roughly 9 + 6 = **15–16 GiB on a 16 GiB machine** (RSS double-counts shared pages; illustrative only). PRD §10(b) already asks for this bridge-pool cap. Fix: use both for a conservative interim cap instead of waiting for the post-mortem.

14. **§5 deadlock:** a cap that denies side queries can make Bash calls fail through the auto-mode classifier (#166). Sub-orchestrators also hold a tool-waiting backend while their workers need slots. Fix: a reserved side-query lane and parent headroom belong in the first cap, not E2 later.

15. **§10 transcripts:** child and backend transcripts live under the vendor login directory (`~/.claude/projects`, see `bridge.py` `SCRATCH_PREFIX`), which is meant to persist. Grounds capture and `orchestrator_usage` read them. Fix: delete by exact owned slug, only after capture is acknowledged.

16. **§10 and E8 complexity:** much loss prevention already exists in `workspaces.settle`. Split S8: (i) after proven push and export, remove the worktree and record immediately, and the clone when no other task, ref or hold needs it; (ii) artifact return and inbox for unpushed work. Strict "no leftovers" still needs #138.

### Minor

17. **§1, #107:** pinned 410ed8f is not only a contract. It contains `recovery.py`, the drain and tests, default off. Update the dependency status.
18. **E3:** the capacity refusal today is already a retryable 503. Say what changes.
19. **Tests:** `unittest` commands naming unwritten modules are placeholders, not runnable acceptance.

## 3. Slice order and estimates

The sum is right (29–49). It excludes #107, #110, #138, scoped tokens, the Pro transport, WSL and the accounting migration. I would plan **45–75 engineering days** for the full scope (judgement), or about 25–40 for Macs only using (a′). Reorder to: relief → residency → delivery/wipe (i) → (a′) pilot → Studio → PC. Wiping should not wait for the remote architecture, because tasks already run on other hosts.

## 4. Owner decisions

| ID | View |
|---|---|
| E1 | Right question; add (a′) as an option. Recommend one Air authority, with backends in regional providers |
| E2 | Agree: separate units. Must include the side-query reserve now |
| E3 | Agree with a bounded queue, but queue **task starts**. Keep a retryable 503 with `Retry-After` for model turns: holding HTTP requests risks client timeouts |
| E4 | Split it: conservative interim Air caps **now**, measured final caps later |
| E5 | Right; can wait until the PC |
| E6 | Agree with graceful drain; add an explicit "stop tasks now" control, since a suite can hurt a game |
| E7 | Needed only for (b); (a′) shrinks it to RPC spool bounds |
| E8 | Agree that preservation wins. Name the receiver: recommend the Air plus a backup, with a disk limit |

**Missing questions:** E9 inbound access to the Pro, or outbound only. E10 WSL reinstall, and Strata versus tasks on the PC. E11 scoped tokens before new hosts. E12 interim Air task/suite/backend limits. E13 whether the host toggle, off on the Air, also stops Air **backends** for tasks elsewhere.

## 5. Recommended first two slices

**Slice 1: stop the overload (about 2–4 days; part is config only).**
- Finish `feat-host-toggle-cap` with a **finite Air cap** (start at 5–6, owner-tunable), the Pro at 2 for tasks started there, and the Studio off.
- Host-wide full-suite lock (1 on the Air).
- Set a lower `CORTADOS_PROVIDER_MAX_SESSIONS` (interim 40–48, **only after** the task cap). At that cap, a full house of tool waits returns 503s, so watch them. The restart must wait until no child runs.
- *Acceptance:* 15 starts → only the cap runs and the rest are refused visibly; 13 suite requests → one at a time; no backend SIGKILL.

**Slice 2: correct backend admission and release (about 4–6 days).**
- "Run ended" release from every host, including cancel. Tool-waiting backends of an ended run close at once.
- One admission owner extending `reserve_opening`: count CLI/Codex by weight, one-shots and search included, local/API excluded, rebuild overlap covered, side-query and parent headroom, pressure check on free memory.
- Live shows resident, tool-waiting and refused counts.
- *Acceptance:* a remote or cancelled run leaves zero backends within a minute; last-slot race; a classifier succeeds at a full cap; a parent plus workers make progress.

Then decide (a′) versus (b) on Slice 2's measurements.

## What I did and did not verify

- **Read:** the whole document; the admission, reap, open and serve paths of `server.py`; `bridge.py`, `exec_hosts.py` and `vendor_lane.py` in full; relevant parts of `codex_bridge.py`, `workspaces.py`, `child_tasks.py`, `core.py`, `node_policy.py`, `docs/STACK.md`-related code, the container PRD and the PC/Studio runbooks; both branches' documents, and admission code for the toggle branch.
- **Not read in depth:** `api_credits.py` internals, `docs/NESTED-TASKS.md`, `docs/STACK.md`, most of `docs/LOCAL-RESOURCES.md`, the #107 implementation.
- **Ran:** the document's whitespace check (clean) and `core.py table` (`table v 25 ok`), both with throwaway state. I left `/tmp/rv-d72c1d24-home` and `/tmp/rv-d72c1d24-tasks`. No full suite: document-only, and the Air is overloaded.
- **Not available:** the post-mortem branch was not on origin; I have no incident process tree, so finding 3's share is an inference.
- **Not done:** no file edits, commits or pushes. The Stack `review/<SHA>/<attempt>.json` receipt was **not** written, because your rules make this read-only.
