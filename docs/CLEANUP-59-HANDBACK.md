# Saved cleanup and designs: worker handback

Task: t20261202232134-5f705015, worker, feature / built-to-last.
Base: 72b77ac46f7e2f64ffd73c42d737d8094a9f5413, branch `wip-59-cleanup-designs`.
Prior authors: t20261202180648-f1626af2 (saved implementation/designs);
this task adds the history-integrity regression and repair.
Stack: 0.2.0, digest `105621741f548d5871ebdb494f6624e16cd802bfca3689c7a77b5249c5da8ea9`.

Status: candidate for independent verification/review, **not accepted or complete**.
No removal, deployment, restart, live configuration change, live routing check, model installation,
training, issue edit or full-suite run was performed. The owner has reserved the full-suite token;
the normal full-suite and verify-router gates remain pending, not waived.

## #59 implementation and contract

`scripts/cleanup_worktrees.py` is an opt-in maintenance CLI, not a scheduled service.
Default is a read-only report against local `origin/main`; it does not fetch.
Scratch paths are reported, never deleted. Task-runner trees are excluded, including indexed paths
outside the configured root. The current worktree and clone's main worktree are excluded.

Report:
```sh
python3 -B scripts/cleanup_worktrees.py --repo /absolute/clone --root /absolute/task-root
```

Deletion requires separate explicit approval for a named idle worktree. **Not run in this task**:
```sh
python3 -B scripts/cleanup_worktrees.py --repo /absolute/clone --root /absolute/task-root --apply --worktree /absolute/idle-worktree --expect-head FULL_COMMIT_ID
```

Apply fetches main, reassesses twice around snapshots and uses non-force `git worktree remove`;
it keeps the branch. A dirty, ignored-data-bearing, recent, locked, in-use, unknown, unmerged,
operation-bearing or recovery-bearing tree blocks. Replacement refs or grafts make the whole scan
fail closed: their apparent ancestry is not deletion evidence.

Reuse search: existing `workspaces.py` owns leftovers, operations, private refs, recovery candidates,
snapshots and history-integrity checks. This CLI adopts those primitives rather than reimplementing
them. The new fix adopts `_replace_problem` before either ancestry or recovery checks.
There is no runtime dependency addition and no change to routing rules.

Acceptance command for the component (with fresh literal temporary home/task paths):
```sh
CORTADOS_HOME=/tmp/cleanup-home.yiHwba CORTADOS_TASKS_DIR=/tmp/cleanup-tasks.CiCTlB CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_cleanup_worktrees
```
Those paths were disposable test fixtures, not reusable acceptance environments.

## Evidence

- Saved red-test commit: `1fce020`; saved implementation/designs: `72b77ac`.
- New red-test commit: `7813099`. Both replacement-history and graft-history cases failed with
  `AssertionError: CleanupError not raised` before the repair (2 tests, 2 failures).
- After repair: the focused cleanup module ran 34 tests in 12.333 s, OK, no skips.
- Combined focused run: `CORTADOS_HOME=/tmp/cleanup-home.yiHwba CORTADOS_TASKS_DIR=/tmp/cleanup-tasks.CiCTlB CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_cleanup_worktrees tests.test_workspaces`: 193 tests in 198.945 s, OK, no skips, exit 0.
- `git diff --check`: exit 0.
- Session-start `python3 -B scripts/tracker_check.py`: exit 0, clean; no #184 exception needed.
- Full regression, independent verifier and independent reviewer: **NOT RUN / pending**.
- No static type checker is configured for this stdlib-only project; no type-check pass is claimed.

## Designs retained, not redone

- #90: `AIR-EMBEDDING-DESIGN.md`. FTS-first recommendation and gated embedding phase.
  Measurements and passive observations are inherited from the saved task, not new measurements here.
  Runtime/model approval, resource-cap dependency and all enabling acceptance remain open.
- #49: `SUBAGENT-ROUTING-CHECK.md`. Passive evidence and live-check plan only.
  Live evidence, fork exception decision and agent-attribution gap remain open.
- #41: `S1-SOFT-OUTCOME-DESIGN.md`. Soft-label, tool-log and manual-training design only.
  Schema/training-weight choices, implementation and supervised Pro test remain open.
- These documents do not satisfy their issues' implementation/live-test checkboxes. Parent orchestrator
  owns tracking and any follow-up issue publication; this task did not edit #60 or post readiness.

## Choices, deviations and residual risk

- [BOUNDED] Fail closed on replacement refs/grafts, reusing the workspace owner's check, because
  synthetic ancestry cannot prove real commits are merged. No history is rewritten.
- [BOUNDED] Preserve the saved seven-day minimum and runner-root exclusion rather than widening deletion.
- Existing apply caveat: without exclusive human control, a writer can race the last snapshot and Git's
  removal. Open files whose process cwd is elsewhere are not detected by the cwd probe.
  Use apply only after confirming nobody uses the exact tree; do not automate it.
- #59 actual removals and scratch disposition remain unperformed; implementation is not issue closure.
- Full-suite/verify-router evidence must be added only after the owner grants the suite token.
- Push attempt at implementation HEAD `982e88844b7efe57bb71db2c007225d20e2ca474` was blocked by Stack Safety Net: `Workers do not push; hand back to the integrator.` No push occurred; no retry or workaround was attempted. This was a role restriction, not tracker drift #184. Parent/integrator must push the final branch HEAD, including this evidence update.
