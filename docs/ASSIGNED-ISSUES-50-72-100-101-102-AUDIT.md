# Assigned-issue audit / worker handback — 2026-12-02

## Identity and scope

- Task: t20261202174910-ddf92e68; role worker; profile built-to-last; playbook bug-fix.
- Branch: task/t20261202174910-ddf92e68.
- Base: 5603669dc5bc72b5a5de896b55c13c8687abbdc8. Both origin/main and
  `git ls-remote origin refs/heads/main` named that commit during this audit.
- Candidate implementation of the FIRST pass: a8b829a (stale; see "Third pass").
- Stack: 0.2.0; digest
  105621741f548d5871ebdb494f6624e16cd802bfca3689c7a77b5249c5da8ea9.
- Self-reported status: bounded fixes implemented; remaining acceptance BLOCKED / NOT RUN.
  This is not an independent review or a claim that all five issues are resolved.

Read all five issue bodies using `gh issue view --repo 4list233/CortadOS-Router`.
The requested ~/code standards paths do not exist on this host. Read the same standards from
/Users/4list/CortadOS/repos/Ai-Coding-std-workflow/standards/00-ENGINEERING-STANDARD.md and
01-QA-GATES.md, and the pinned Stack pack's cstack/LIFECYCLE.md instead.

No excluded issue or Cursor/Studio capacity lane was modified. No merge, close, tracker edit,
deployment, restart, live configuration change, token rotation or live cache deletion was done.
Full suite deliberately NOT RUN: the parent requested serialization after independent review.
The full-suite stop gate and verify-router evidence remain pending, not waived.

## Third pass — t20261203004832-ec612056 (supersedes the per-issue conclusions below)

The independent review failed the earlier candidate; the brief authorized the missing non-live implementations.
The earlier "Candidate implementation: a8b829a" line is stale. Red tests: 7fdcd32; the implementation is the commit
after it (`git log` on this branch). The sections below are kept as the record of the earlier passes.

| Issue | State now | Where | Not done |
|---|---|---|---|
| #100 | A cleanup run archives a held worktree that passes settle's whole proof and that nothing uses, and frees its branch | `workspaces._release_held`, `child_tasks.held_in_use`; `tests/test_held_release.py` | Not run on the live host. Owner's 2026-11-28 note (recovery refs alone should count as kept) not adopted: see [ESCALATE] |
| #102 | `start_task` `files`: an overlap with a running task's reservation on that host is refused before anything starts, naming the holder. A resumed session's cortados-route server tells it (MCP `instructions`) to call `list_tasks` `mine: true`, which returns every unfinished task and one `watch_command` | `child_tasks._reserving`, `session_tasks`, `subagent_mcp.recovery_note`; `tests/test_file_reservations.py` | Live resume in a real session. A task that declares no `files`, and a direct editor, are not covered |
| #50 | `isolation: "worktree"` is routed in its own git worktree, foreground and background; other isolation is refused before a child runs | `register.ts` `WT_SETUP_SH` / `WT_FINISH_SH`; `register.test.ts`, `tests/test_mod_worktree.py` | Live routed isolated call, live run past 10 min |
| #72 | Hook and limits named; the refusal says whether the parent cancelled or the timer fired | `register.ts` `runChild` catch; mod README | Why the parent cancelled at ~220 s on 2026-11-08; the live > 220 s run |
| #101 | Unchanged: compose-time reminder | `register.ts` `prompt.compose` | Live first-try check |

### #72 root cause investigation
Read from the installed Claude Code 2.1.335 binary (read-only; offsets 334084200, 319356197, 319288765, 319290848):
- `$.process.run` throws `aborted: still running after <n>ms` when its own timer fires (cap 600000 ms) and a bare
  `aborted` only when the calling dispatch's signal aborts. A child that exits by itself throws neither.
- The `tool.call` event's operations may be held for `opHoldMs` 1200000. No 220 s limit was found on this path.
- The recorded error, `HooksError: $.process.run(claude) aborted`, is the bare form: the parent session cancelled the
  `tool.call(Agent)` dispatch; the child did not end it and no timer did.
Limits of this: the 2026-11-08 CLI was another version, no longer installed here; its transcripts are not on this
host (only later quotations of the message are). What cancelled six dispatches near 220 s (a cancelled turn, a closed
session, a mod reload) is therefore still unknown.

### Choices
- [BOUNDED] #100: the proof is settle's own; a release needs `lsof` and the task records to say the folder is unused,
  twice. Unknown keeps it held. Nothing in held/ is deleted; archive's three days start at the release.
- [BOUNDED] #102: refusal, not a warning (the issue allows either); explicit paths only, the prompt is never parsed;
  no lease, a reservation ends when the task and its process group are gone; a worker may take its sub-orchestrator's.
- [BOUNDED] #50: Claude Code's own worktree layout; removed only when exactly as made and the child ended by itself.
- [BOUNDED] `files` is forwarded by the bot gateway (dropping it would let a bot's task overwrite a held file).
- [ESCALATE] #100, owner's comment of 2026-11-28: count commits kept only by recovery refs as publishable. They expire
  after 30 days, so archiving on them would delete unpublished work later; the retention decision is the owner's.

### Live acceptance not run (no live change was allowed)
#50 routed isolated call and a run past 10 min; #72 a routed Agent call past 220 s; #101 first-try delegation; #102 a
real resumed session; #100 the daily job on a host with a releasable folder.

## Resume evidence — t20261202230911-aefcde4f

Resumed saved branch `wip-sweep-workspaces` at
`cae88e47a4c65a5b916ef1c9d506901ba87ea390`. Read saved commits, this handback,
all five current issue bodies, standards 00/01 from the host's repository copies,
and the installed pinned Stack lifecycle. No new owner decision resolving the
#100/#102 contract conflicts was supplied; their dependent changes remain BLOCKED.
No finished implementation was repeated.

Fresh focused verification on the unchanged implementation, with literal throwaway
`CORTADOS_HOME=/tmp/sweep-home.tNQ2zF`,
`CORTADOS_TASKS_DIR=/tmp/sweep-tasks.G1OWeY` and refresh off:
- The 55-test Python selection in evidence item 2 plus the five origin tests in item 3:
  **60 run, OK**, no skips (43.792 s).
- `claude plugin test integrations/claude-mod/cortados-routed-subagents`:
  **217 pass, 0 fail**, four files.
- `python3 -B scripts/tracker_check.py`: **clean**, exit 0.
- Initial test invocations using shell substitutions for throwaway directories were
  blocked before execution; allocated paths separately and used them literally as
  the hook instructed.

The owner authorized pushing this saved branch. One attempt,
`git push origin wip-sweep-workspaces`, was refused by
`custom.cstack-outward-git/git-push`: **Workers do not push; hand back to the integrator.**
This is a role block, not tracker drift #184. No retry or workaround.
The saved candidate already matched the local origin tracking ref before this
documentation update; no fresh remote publication is claimed.

Full suite and verify-router remain NOT RUN pending the owner's explicit suite
token. No live checks, independent acceptance/review, ready comment, #60 edit,
merge, deploy, restart or live-state/configuration change was performed.
The bounded code candidate is available for independent inspection, not accepted
as resolving all five issues.

## Per issue

### #72 — Agent hook abort near 220 seconds: diagnosis improved, historical cause unresolved

Already on origin/main:
- 32c8526a73b1534495cd77de1df2b3f44300cccc refuses top-level Agent delegation and names start_task.
- f07b758686edd4833cc08b9e1916dc3ad226781c pins the known foreground host timeout to at most 600000 ms.
- 8145c2077ba01404281cf5aed5ef3339bfc22c57 preserves partial transcript evidence on failure.

Owning hook: integrations/claude-mod/cortados-routed-subagents/hooks/register.ts,
the `tool.call` hook matching Agent; its foreground `runChild` calls `$.process.run`
with `subagentTimeoutMs` (default/maximum 600 s). Its catch previously returned the raw
exception and partial transcript, without distinguishing an early failure from this deadline.

New fix a8b829a names the hook, process seam, configured deadline and detached start_task alternative
when the exception arrives early. It explicitly says the cause is unconfirmed rather than inventing a
220 s timer. No native replay is performed. The fake checks that the provider token is scrubbed.

Regression: 8543c06 initially attempted to replace Date.now, which the test host freezes.
That was a fixture failure, not defect evidence. c03fce0 corrects it to an immediate process rejection;
the corrected test is red for the missing diagnostic (216 pass / 1 fail), then green (217 / 0).
It does NOT simulate a real 220 s elapsed run.

Remaining: the historical error string alone does not prove whether the parent hook cancelled or
the child failed. No source/evidence naming a separate 220 s timeout was found. Need the incident's
host hook/runner cancellation logs (not present in this task's evidence). No live >220 s test was run.
Do not close #72 on this diagnostic improvement.

### #100 — transient settle: already fixed in part; held cleanup conflicts with current policy

Already on origin/main:
- 0eb5911123e1a9a891ef17c4d0fd950ded71bbce excludes regenerable ignored caches and empty
  ignored directories, records held_paths, and rechecks leftover files after 2 and 5 s.
- Later review work (including a67fdc6) preserves operation state, recovery refs and writer quiescence.

Owning component: cortados_router/workspaces.py, CACHE_DIR_NAMES / assess / settle.
Existing SettleLeftoverTests pin empty ignored directories, caches, a disappearing temp file,
persistent files, ignored owner data, nested repos and unpushed commits. Reused, not reimplemented.
The focused run also covers BranchReleaseTests.

Remaining: _require_branch_free still refuses held holders; cleanup_archive does not automatically
reclassify a now-clean held worktree. This acceptance criterion is NOT already fixed.
[ESCALATE] Current module policy says held work is never automatically deleted and branch release
is for proven archives; AGENTS.md says only archive is cleaned. Choose whether to authorize
a non-destructive held reassessment / branch-release path, with the same publication, operation-state,
recovery-ref and quiescence proofs, before modifying this policy. Do not treat matching HEAD or clean
git status alone as sufficient. No held workspace was edited or released by this audit.

### #102 — writer collision and resume/watch recovery: gaps confirmed, not implemented

Already on origin/main:
- 5efe96ba071daccd961e45f0b7d5adadc9fdeb30 records origin_session on tasks, listings and events.
- bb9c90c adds linkage/salt correctness fixes. Linkage is not watcher recovery or a file lock.

Audited owners: child_tasks._start / _start_task, subagent_mcp start_task schema,
stack.request, and the mod session.start hook.
owned_paths is a Stack task-file scope (repo-relative globs), not a host-wide atomic reservation.
The start schema has no general local-file reservation contract. The mod session.start starts its
background-Agent sweep and heartbeat; it does not recover start_task watch processes.
list_tasks is a bounded recent listing (default 20, maximum 200), not an exhaustive
session-scoped recovery inventory. Do not claim that calling it once recovers every child.

[ESCALATE] A safe implementation needs an approved contract for local absolute-path declarations
versus Stack globs; aliases/symlinks/directories; warnings versus refusal; release only after writers
stop; participation of directly editing main sessions; and exhaustive session-scoped resume discovery.
The issue offers alternatives, not a selected cross-session locking contract. LIFECYCLE.md explicitly
marks durable atomic ownership as not built. No speculative lock/parser or lease policy was added.

Five existing fake tests passed for local/remote session linkage, unknown origins, origin indexing
and inherited parent origin. They establish the reusable prerequisite, NOT collision protection
or automatic watcher reattachment. Both requested behaviors remain unimplemented.

### #101 — main session drafts refused edits: reminder implemented, live compliance not checked

Already on origin/main: 5a36eb2 / 4f839dd establish zero edit budget and session-memory / plan-file exemptions;
a7e314a improves refusal guidance. None supplied the short compose-time first-try reminder.

New fix 4bf253a extends the existing prompt.compose owner, not a parallel permission mechanism.
Each composition for a plan-only orchestrator with its effective gate on adds a short reminder:
do not compose Edit/Write/MultiEdit for project files; delegate the goal immediately, host "here"
and cwd for local files. It restates the own-memory and active-plan exemptions.
Mode off, gate off, teammates, positive edit budget and routed children do not get that reminder.
No tools were hidden and no exemptions/permissions were changed.

Regression 2966e60: missing reminder fails before implementation; green afterward.
Existing memory/plan and gate tests remain green.
Remaining: no live first-try model-compliance check. Prompt guidance cannot guarantee behavior.

### #50 — isolated Agent bypass and long tasks: fail-closed mitigation, native routing still absent

Already on origin/main:
- f07b758 documents/clamps the foreground 600 s host cap.
- 8145c20 reports timeout and partial results clearly.
- c41d720b0b5e7ecc34da3f07d4e1ffc17e7fa184 routes background calls through a detached
  launcher with a 2 h default / 3 h maximum watchdog, not the foreground process cap.

New fix 4bf253a replaces the default isolated-call silent native pass-through with an explicit
refusal and the routed start_task repo/branch worktree alternative. Both foreground and background
worktree/remote calls are covered; no process or native fallback runs.
Explicit native paths (fork, routed child settings disabling this mod, routeBackground false)
retain their existing semantics.

Regression 2966e60: isolated call reaches nativeNeverRuns before implementation; green afterward.
Existing timeout / partial-result tests and two real-shell fake-launcher checks passed.
Remaining: native isolated Agent routing is NOT implemented; this is a fail-closed mitigation,
not satisfaction of that checkbox. No live >10 min routed check was run. Do not close #50.

## Evidence and commands

All runtime verification used throwaway state:
`CORTADOS_HOME=/tmp/ddf92-home.vQNBf0 CORTADOS_TASKS_DIR=/tmp/ddf92-tasks.JYW7M7 CORTADOS_SCARCITY_REFRESH=off`.
Tests use fake processes/services, not subscription probes.

1. `claude plugin test integrations/claude-mod/cortados-routed-subagents`:
   - first regression run: 214 pass / 2 fail / 216 total (missing reminder, isolation bypass);
   - after first fix: 216 pass / 0 fail;
   - corrected early-abort regression: 216 pass / 1 fail / 217 total;
   - final implementation: **217 pass / 0 fail / 217 executed**, four files.
   Raw final log: /tmp/ddf92-plugin-final.log; corrected red: /tmp/ddf92-abort-valid-red.log.
2. `python3 -B -m unittest tests.test_workspaces.SettleLeftoverTests
   tests.test_workspaces.BranchReleaseTests tests.test_mod_directive tests.test_mod_manifest
   tests.test_orchestrator_gate`: **55 run, OK**, no skips.
3. Five explicit tests under tests.test_child_tasks.ChildTaskTests:
   test_origin_session_on_the_record_both_events_and_the_listing,
   test_origin_without_a_salt_or_a_session_id_is_null_never_guessed,
   test_remote_task_records_its_origin_on_the_host,
   test_a_tagged_remote_stub_is_indexed_by_its_session_only,
   test_nested_task_without_an_origin_inherits_its_parents:
   **5 run, OK**, fakes only.
4. `python3 -I -B integrations/claude-mod/cortados-routed-subagents/hooks/launcher_test.py timeout`
   and the same command with `early`: both exit 0, "launcher cleanup verified".
   Only fake children and their disposable captures are cleaned, no live caches.
5. Offline `python3 -B cortados_router/core.py table`: **table v 25 ok**.
6. `python3 -B scripts/tracker_check.py`: **clean**, exit 0.
7. `git diff --check`: clean. No configured static type checker: N/A, not type-check evidence.

Delivery: pushing task/t20261202174910-ddf92e68 was attempted once and BLOCKED by Stack rule
custom.cstack-outward-git/git-push: "Workers do not push; hand back to the integrator."
No retry or workaround was attempted. The branch is committed locally and must be published by an authorized
integrator. This was a role restriction, not tracker drift (the tracker check was clean).

The full accumulated suite, independent task review, verify-router post-suite checks and all live
acceptance checks are NOT RUN here. The parent owns the serialized review/full-suite sequence.
No acceptance receipt or independent PASS is claimed.

## Choices and risks

- [BOUNDED] Reuse existing settle regressions and session linkage instead of rewriting fixes already on main.
- [BOUNDED] Preserve isolation by refusal rather than running routed tools in an unisolated current folder.
- [BOUNDED] Guidance supplements but never relaxes the existing write gate.
- [ESCALATE] Held cleanup / release policy (#100) and cross-session writer/recovery contract (#102), above.
- No #148-related change was made. Owner escalation remains required if subsequent work reaches it.
