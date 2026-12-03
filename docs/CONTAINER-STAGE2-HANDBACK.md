# #138 stage 2 preparation handback

## Stop-hook follow-up — supersedes earlier NOT RUN statements below

The builder did not launch a full suite. On the first handback, the installed Stop hook **automatically ran it**
despite the preparation restriction. Its actual report: **5847 run, 1 failure, 17 skipped**, 2924.677 seconds.
The failure was `tests.test_bot_gateway.GatewayTest.test_every_advertised_start_argument_is_forwarded_or_refused`:
the newly advertised `isolation` argument was not in the gateway's forwarding/refusal sets.
The parent reported that an attempted SIGINT was denied; it did NOT interrupt this run. No interruption is claimed.

Focused repair only: added a red forwarding regression (`7b4c5fb`: 2 tests, 1 error + 1 failure), then forwarded
`isolation` through the existing `START_PASSTHROUGH` owner. No policy checks, exam or acceptance gate was weakened.
The explicit container choice now reaches `child_tasks` rather than silently taking the host default.

- Repair executable revision: `3b2dd911f630eddf9f67536337ee4df73c38dd63` (green commit after `7b4c5fb`).
- Focused command: isolated `python3 -B -m unittest tests.test_bot_gateway tests.test_container_lifecycle
  tests.test_container_runner tests.test_container_child_integration tests.test_container_network`.
- Actual result: **88 collected/run, 88 passed, 0 failures/errors/skips**, 18.366 seconds;
  local raw log `/tmp/c138-gateway-repair.log`.
- `git diff --check`: clean.
- **No further full suite started by the builder.** The previous full-suite failure is repaired by focused evidence,
  not a claim that the full suite now passes. The independent reviewer must serialize the next full suite.
- Push remains blocked by worker policy; no retry or workaround. No deployment or runtime setup.
- Earlier counts/revisions below describe pre-repair evidence, not verification of the gateway repair.


## Identity and revision

- Worker task: `t20261202231105-844f6034`; routed `cortados` session; no delegates or model pins.
- Stack: 0.2.0, feature / built-to-last, digest
  `105621741f548d5871ebdb494f6624e16cd802bfca3689c7a77b5249c5da8ea9`.
- Assigned branch: `wip-138-stage2`.
- Saved base: `a8e4e105759dfd913bd5ab9c8424b09e8d00607d`.
- Canonical admission dependency read at `origin/feat-host-toggle-cap` =
  `9592ab74b93192a6193a2182f344518be9e015bb`; selectively adopted, **no merge**.
- Self-reported status: **offline lifecycle implemented; BLOCKED for full PRD acceptance/live pilot**.
  Full regression and independent review belong to the serialized reviewer, not this builder.
- Frozen executable/test candidate: `0d331d511c44ae68936fa2ab6b9395f2f213b0cf`; subsequent handback-only commit does not change executable/test inputs.
- Final focused-test receipt: appended below after the serialized run.

## What changed / reuse disposition

Adopted `task_admission.guard` and validated host fields, not a competing session cap.
Both host and container launches use its task-record-based admission lock. Example caps are Air 8 / Pro 2 /
Studio 1; no real host config changed. Existing container memory/CPU/IP capacity remains a separate resource ledger.

Extended `child_tasks` / `subagent_mcp` with the isolation argument, remote capability/field, run branch,
PID-1 ancestry marker, recovery, status/event/export metadata and daily cleanup. Built the small
`container_runner` adapter over the existing `isolation` and `container_capacity` owners; no additional runtime
dependency, Docker API client, slot ledger, merge or deployment.

Fake-only integration covers MCP launch → real detached runner → fake Docker → terminal status, archive/export,
watch exit 0; cancel → stop/kill by name → resource release → watch exit 1; and execution timeout.
Recovery retains resources/settings/workspace while Docker absence is unknown, then releases after confirmed removal.
A runner stopped before admission no longer waits forever for an already absent reservation.
Queued time does not spend the execution deadline. Pending cleanup preserves timeout/cancel metadata.

## Evidence and gate accounting

Commands use throwaway home/tasks roots and `CORTADOS_SCARCITY_REFRESH=off`. No live router/scarcity state,
vendor subscription session, real Docker daemon, runtime install/start, terms acceptance or secret credential
was used in verification.

| Gate | Actual evidence / status |
|---|---|
| Spec / QA-01 | Read saved 2a commits and docs, AGENTS/CLAUDE, engineering standard 00/01 (located under `CortadOS/repos/Ai-Coding-std-workflow/standards`) and Stack lifecycle (located at `CortadOS/repos/cortados-stack/pack/LIFECYCLE.md`). Scope is offline preparation, not integration acceptance. |
| Red-first | `8717eb4`: 5 tests, 2 failures + 3 errors (missing isolation argument, module and schema; schema attribute typo corrected in green commit). `c0e3e5d`: green lifecycle implementation. |
| Additional red-first boundaries | `bb4815a`: 4 errors, missing network validator; `49d910c`: green internal-network boundary. `6ad42c3`: 1 failure, disabled empty host opened Docker during daily cleanup; `0d331d5`: green (12 runner tests OK). No network provisioning performed. |
| Component / QA-03, QA-05 | Container/primitives focused run: 120 tests OK before the final recovery regression; final combined run recorded below. Four end-to-end fake-container tests exercise actual runner wiring, not mocked runner launch. |
| Existing regression | First broad focused run: 471 run, 5 failures, 5 skips. All failures were the newly adopted admission lock's persistent filename versus old empty-root assertions. Adopted the dependency's lock-aware assertions (strictly checking no task/launch files leaked). Failed cases rerun: 5 OK. Broad rerun: 471 run, OK, 5 skips, 412.597 seconds. |
| Diff/static / QA-02 | `git diff --check` clean; AST parse receipt below. No static type checker configured: N/A, not type-check evidence. |
| Router table | Throwaway-state `python3 -B cortados_router/core.py table`: `table v 25 ok`. No scorer or quota refresh. |
| Tracker | Start check at saved base: clean, Live status 2026-12-02, no drift findings. No #60/issue/comment edits. #184 was tracker-only authorization; no related code change. |
| Full regression / QA-04 | **NOT RUN by explicit preparation instruction**; independent serialized reviewer must run the full suite on the pushed head. No claim of full-suite pass. |
| Independent review / QA-08 | **NOT RUN**; no delegation allowed. Builder does not approve this candidate. |
| Live / QA-06, QA-07, QA-09 | **BLOCKED / NOT RUN**. Fake Docker proves local contracts, not Docker/provider/UID compatibility, performance, RSS or real PID-namespace isolation. |
| verify-router skill | **NOT RUN**: prerequisite full-suite pass is intentionally absent. Reviewer should follow it after their full suite. |

Raw local preparation logs: `/tmp/c138-focused.log` (initial broad failure),
`/tmp/c138-focused-final.log` (471 OK, 5 skips), `/tmp/c138-pinned-focused.log` (592 OK, 5 skips;
started at `44e6b35` before the final two-line disabled-host fix), `/tmp/c138-final-container.log`
(122 OK at `0d331d5`); final fresh union receipt below.
These are local evidence paths, not committed secret-bearing transcripts.

## Choices, deviations and risks

- [BOUNDED] Existing module owners retained: every Docker subprocess remains in `isolation` (the adapter's attached
  run uses its command/env seam); request admission remains `container_capacity`; session cap remains `task_admission`.
  `child_tasks.py` is existing oversized debt; wiring is call-site/branch work, not a wholesale module transplant.
- [BOUNDED] Explicitly refuse chrome/connectors/delegate for containers; refuse Stack until stage 4's Linux hook
  contract is built. Require an already provisioned, inspected internal single-subnet network, never a named
  external network or an automatic unrestricted bridge fallback.
- [BOUNDED] Daily stale-label cleanup uses existing 14-day task retention and excludes live/unknown runner
  reservations before reclaim. Unknown absence never frees an address, resource reservation or host session slot.
- [FIXED] No full suite during preparation, no independent self-approval, no live setup, no issues/comments, no
  #60 edit, no merge/deploy, no delegation or pin. Commit/push only on the assigned saved branch.
- Incomplete PRD scope: stage 3's network/proxy/provider URL relay, per-task scoped provider credential issuance and
  revocation, stage 4 Stack containers, robust OOM evidence across `--rm`'s inspect race, real UID/mount access and
  Linux hook compatibility, performance/RSS/real orphan and watcher evidence. The adapter uses existing routed
  settings' provider credential as the 2a handoff prescribed; that is **not** a scoped-token implementation.
- OOM is classified if inspect state survives; otherwise nonzero Docker exit fails the run without a fabricated OOM
  diagnosis. This limitation is not silently marked complete.
- No GitHub credential is inserted into container env or settings env. No host login/config/home, Docker socket,
  broad home mount or push credential is mounted. The task-local home is private; mode weakening is not a workaround.
- Full-suite behavior outside the focused modules remains unverified. Production files changed during the earlier
  broad pass; the final pinned run below is the fresh focused evidence.

## Owner live pilot checklist — NOT executed, NOT authorization to enable

1. Have the separate reviewer serialize full regression and independent review at the pushed head; run the
   repository verify-router skill afterwards. Resolve findings before integration. No merge approval is implied.
2. Complete the missing provider relay + scoped-token lifecycle and OOM evidence contract before enabling real
   routed containers. Complete stage 4 separately before requesting a Stack container.
3. Owner alone installs/accepts Docker Desktop terms and configures Air VM 8 GiB / 7 vCPU, private file sharing and
   pinned image; follow `docs/runbooks/CONTAINER-HOST-SETUP.md`. This task did none of these.
4. Verify image pins and that UID 1000 can read/write the intended identical-path mounts while task dirs/settings
   remain 0700/0600; verify Linux hook interpreters and task-local HOME. Never expose the owner's home/login or loosen
   credential modes to bypass a UID problem.
5. Provision/verify internal `cortados-tasks` network and allowlisted egress/provider relay. Prove GitHub and arbitrary
   internet access are denied; no Docker socket, `gh` config, PAT, SSH agent or cloud key enters the container.
6. Keep `isolation_default: host`; retain Air 8 / Pro 2 / Studio 1 session caps. Only after readiness review, owner
   explicitly enables the Air's container switch for opt-in, non-Stack throwaway tasks.
7. Run a trivial opt-in task; record pins, request/caps/IP, status/export, archive outcome and watcher exit 0. Check
   provider receives it through the relay, not host loopback. Measure boot/RSS/turn latency and host-side bridges.
8. Cancel an active task containing detached/setsid descendants. Prove container and descendants gone, ledger/IP and
   host slot released, watcher exit 1. Repeat with execution timeout and queue cancellation.
9. Kill the host runner mid-task; verify by-name recovery, unknown-daemon retention, then confirmed-gone release
   after restoration. Verify no workspace settlement/log redaction while the container can still write.
10. Exercise FIFO/no backfill, no overcommit, OOM reporting, stale cleanup and switch-off behavior. Keep all live
    evidence separate from fake receipts; do not widen defaults or hosts without a subsequent owner decision.

## Final preparation receipt

- Frozen executable/test revision: `0d331d511c44ae68936fa2ab6b9395f2f213b0cf`.
- Fresh component run at that revision: **122 collected/run, 122 passed, 0 failures/errors/skips**, 13.325 seconds;
  raw local log `/tmp/c138-final-container.log`.
- AST parse: **10 changed/new Python files OK**. No configured static type checker: **N/A**, not a type-check pass.
- Whole-branch whitespace check against saved base: **clean**. Table check: **table v 25 ok**.
- The final union is serialized after the prior focused process, with the same isolated environment:

```sh
CORTADOS_HOME=/tmp/c138-home.xGHdJe \
CORTADOS_TASKS_DIR=/tmp/c138-tasks.J9z9lq \
CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest \
  tests.test_container_child_integration tests.test_container_runner \
  tests.test_container_lifecycle tests.test_container_network \
  tests.test_isolation tests.test_container_capacity tests.test_exec_hosts \
  tests.test_child_tasks tests.test_task_watch tests.test_nested_tasks \
  tests.test_review_avoid tests.test_stack tests.test_stack_push
```

- Independent loader count: **593 test identities across 13 focused modules**.
- Final union execution: **593 collected / 593 accounted for; 588 executed and passed, 5 skipped; 0 failures, 0 errors; exit 0**, 404.713 seconds. Raw local log `/tmp/c138-head-0d331d5-focused.log`. This is focused verification, not the full regression suite.
- Final handback commit is documentation-only; executable/test/table diff from the tested revision must be empty.
- **Push BLOCKED** by the installed Stack worker policy (`custom.cstack-outward-git/git-push`: workers do not push). The owner explicitly authorized the assigned-branch push, but the tool refused it before execution. No retry, workaround, peer push request, merge, deploy or issue/comment write was attempted. Work is committed locally for handback; no remote-head update is claimed.
- **Full suite NOT RUN; independent reviewer acceptance remains BLOCKED.** No live pilot or deployment is claimed.
