# Issue #138 Linux suite recovery handback

## Identity and candidate

- Worker task: `t20261202231117-a51222c7`; cstack 0.2.0, feature / built-to-last.
- Bundle digest: `105621741f548d5871ebdb494f6624e16cd802bfca3689c7a77b5249c5da8ea9`.
- Branch: `wip-138-linux-suite`.
- Recovery base: `b56e20083124cd5a02022b37810d459974b3951c`.
- Implementation candidate: `09c467bc9967dbea8e479b1a52ebef36dabc76aa`.
  The subsequent handback commit changes documentation only; final local HEAD is in the task report.
- Push was blocked by cstack worker policy despite the brief’s push authorization. No retry or
  workaround was attempted; the integrator must push the saved branch.
- Status: **no longer blocked on the `/tmp` setting** (updated 2026-12-03, task
  `t20261203174213-7857bcb9`, branch `feat-138-linux-suite-r2`). The owner approved removing `noexec`
  from this one mount ([issue #138](https://github.com/4list233/CortadOS-Router/issues/138#issuecomment-7394443322));
  it is now `exec` and the focused module passes: 13 run, 13 OK. Independent review, the full suite
  and the live Linux pilot are still outstanding. This is not an integration-ready claim.

The sections below record the 2026-12-02 recovery; notes marked "Resolved" were updated since.

## Recovered and repaired

Read saved commits `93ec73c` / `b56e200`, existing runbook, AGENTS/CLAUDE, standards 00/01
(located at `/Users/4list/CortadOS/repos/Ai-Coding-std-workflow/standards/`), and installed
cstack LIFECYCLE. No issue-138-specific saved handback was present in this branch.

Extend the existing launcher, not a second runner or host admission controller:
validate all image tags against stage-one pins, reject pending bases, run the inspected immutable
image ID with no implicit pull, isolate host Python imports, initialize private state, expose the
stage-one Node path, and make IPC isolation explicit. Tests use only fake Docker and stage-one API
fixtures; bootstrap is exercised with a fake Python executable, not the full suite.

Changed owned paths: `scripts/container_suite.sh`, `tests/test_container_suite.py`,
`docs/runbooks/CONTAINER-SUITE.md`, and this handback.

## Red-first history and focused evidence

| Revision/check | Result |
|---|---|
| `2ec254b`: filesystem/environment regressions against saved launcher | 8 run; 3 pass, 5 failures, 0 errors/skips; exit 1 |
| `1a82d20`: image override / pending-base red tests, with local filesystem repair | 10 run; 8 pass, 2 failures, 0 errors/skips; exit 1 |
| Candidate `09c467b`: complete focused launcher module | **13 run; 12 pass, 1 failure, 0 errors/skips; exit 1** |
| `bash -n scripts/container_suite.sh` | exit 0 |
| `git diff --check` and `git diff b56e200 --check` | exit 0 |
| Isolated `python3 -B cortados_router/core.py table` | `table v 25 ok`; exit 0 |
| `python3 -B scripts/tracker_check.py` | clean, exit 0, at candidate `09c467b` |
| Full suite | **NOT RUN**, explicitly reserved for the separate serialized reviewer |
| Live Docker / Linux / WSL2 / concurrency | **NOT RUN** |
| Static types | N/A: no configured static type checker; no type-check pass claimed |

Focused command (throwaway home, not live router state):

```sh
CORTADOS_HOME=/tmp/cortados-138-home.MFcHlq CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_container_suite
```

Remaining failure at `09c467b` (Resolved 2026-12-03 by the approved change):

```text
FAIL: test_tmp_allows_suite_fake_executables
AssertionError: 'noexec' unexpectedly found in
['/tmp:rw', 'noexec', 'nosuid', 'nodev', 'size=512m', 'mode=1777']
Ran 13 tests
FAILED (failures=1)
```

The permission system denied committing removal of `noexec`. The attempted change was restored and
that candidate kept the control, pending explicit owner approval. Resolved 2026-12-03: the owner
approved it for this private, size-bounded tmpfs only. The regression is deliberately retained, not skipped or
weakened. A transient uncommitted executable-tmp candidate passed all 13 focused tests, but that
is **not** evidence for the committed HEAD. Other initialization and image repairs are committed.

## Dependency ordering and tracker

Read-only stage-one dependency inspected: `origin/wip-138-stage1` =
`94de6a5ef3f6b3fb54f25f69c953679dcbd69cd5`.
Its API is `container_images.load_table/expected_label`; Node is installed under
`/opt/cortados/node/bin`. This branch does not contain the stage-one module/table. No merge,
cherry-pick or dependency-file edits were performed.

Order: independent stage-one verification/review → authorized integration of dependencies →
explicit executable-tmp approval and bounded repair (Resolved 2026-12-03) → separate serialized full regression and
review of the composed SHA → owner-authorized live image build/verify and Linux pilot.
Windows means WSL2 Linux, not a native PowerShell launcher.

Tracker was read-only and clean; no #184 drift was reproduced at the recorded candidate.
`origin/main` observed: `5603669dc5bc72b5a5de896b55c13c8687abbdc8`.
No #60 edits or issue comments. No new host cap: existing `task_admission.guard` owns admission.

## Choices, deviations, and residual risks

- [BOUNDED] Extend the existing launcher/tests; use an isolated stage-one API fixture because
  the dependency is not merged. This proves API wiring, not the real image.
- [BOUNDED] Require identical pins for custom tags and execute the inspected ID to avoid tag
  replacement and accidental registry pulls.
- [FIXED] Preserve `noexec` after the permission denial; no workaround or alternate executable
  writable mount was added.
- Deviation: full green acceptance was blocked by that approval (Resolved 2026-12-03), and
  full-suite execution is intentionally deferred by the owner's brief. No independent review was self-performed.
- The 512 MiB tmpfs and inherited per-container resource defaults are unmeasured pilot settings;
  full Linux capacity, architecture behavior, source permissions, cleanup and namespace behavior
  still need live evidence.
- Existing read-only source mount is preserved; `-B` avoids bytecode writes, private HOME/state
  is initialized, and fake executables run from the approved executable `/tmp`.
- No Docker installation, runtime startup, terms acceptance, deployment, merge, delegation,
  model pin, or GitHub token in a container occurred.

## Owner live pilot checklist

See [CONTAINER-SUITE.md](CONTAINER-SUITE.md#dependency-order-and-owner-live-pilot) for runnable order.
Before live testing: integrate verified stage one, serialize full
regression/review, and use an already authorized host with a credential-free checkout.
Build and verify the pinned image, review/commit its first-build digest, then run the suite and
retain exact SHA/image ID/pins/platform/resource settings/counts/skips/exit. Check unchanged source,
private writable state, fake execution, cleanup and failure propagation. Only then authorize two
concurrent containers to prove independent state, loopback ports and process trees. No live result
is claimed by this handback.
