# Container spike report — stage 1

**NOT RUN — Docker Desktop not installed on the Air (owner action, see
[CONTAINER-HOST-SETUP.md](CONTAINER-HOST-SETUP.md)).**

No Docker commands, installs, real children or provider calls were executed by the worker.
Offline definitions are not evidence of a successful image build or containment.

## Commands after owner setup

From this checkout on the Air, with Docker in PATH:

```sh
export PATH="$HOME/.docker/bin:/usr/local/bin:$PATH"
scripts/container_image.sh build cortados-task
# Review/commit the first-build table digest before distributing the image.
scripts/container_image.sh verify cortados-task
scripts/container_spike.sh /tmp/cortados-container-spike-20261201.txt
```

Use a new report filename on each attempt. Run on a dedicated/quiet Docker host:
the spike requires `docker ps -a` empty after removal; it never removes unrelated containers.
All spike containers/networks have `cortados.spike=1`; EXIT/INT/TERM cleanup targets
every spike-labelled container (including leftovers), plus this invocation's named network. Synthetic mount artifacts remain under
`~/CortadOS/active/container-spike.*` for ownership inspection.
No token is passed and no home/repository mount is used.
No proxy/learn mode or five-minute real prompt here: those are deferred to stage 3.

## Docker results — pending

| Check | Measured result | Evidence |
|---|---|---|
| Docker client/server version | | |
| Image ID and registry digest / pins label | | |
| Fake-child stdout under identical-path task/workspace mounts | | |
| File owner through VirtioFS matches host uid | | |
| Only named bind mounts visible; sentinel, SSH home, socket absent | | |
| Internal network; curl example.com fails within 5 seconds | | |
| Detached setsid/env -i/nohup sleep alive before kill | | |
| docker kill: host sleep absent; docker ps -a empty | | |
| Boot time <5 seconds | | |
| docker stats --no-stream memory sample | | |
| cgroup memory.peak bytes | | |
| Cleanup on success/failure | | |

The stats sample is instantaneous, not a peak. The script separately reads cgroup v2
`memory.peak`; both must be retained. Boot is measured through detached docker run's
return; readiness includes the deliberate network timeout and is reported separately.

## Real Air capacity sample — 2026-12-01

Command: `python3 -B scripts/host_capacity_measure.py` (read-only sysctl/ps/lsof).
This is not a Docker measurement. Measurement policy: macOS base 2 GiB plus rounded
bridge/provider Codex RSS; Python is excluded by the brief's formula.
Children are excluded because they migrate into the VM.
RSS counts shared pages more than once; inaccessible cwd readings reduce classification accuracy.

```json
{
  "as_of": "2026-12-02T02:22:48.282087+00:00",
  "total_memory_bytes": 17179869184,
  "total_cpus": 8,
  "rss_by_role": {
    "bridges": {"count": 21, "rss_bytes": 3266183168},
    "provider_codex": {"count": 32, "rss_bytes": 1631535104},
    "children": {"count": 67, "rss_bytes": 4191715328},
    "python": {"count": 58, "rss_bytes": 979599360},
    "other": {"count": 700, "rss_bytes": 7522533376}
  },
  "cwd_unavailable_count": 304,
  "swap_used_bytes": 1257504768,
  "proposal": {
    "reserve_bytes": 7516192768,
    "vm_bytes": 9663676416,
    "vm_cpus": 7,
    "max_containers": {"claude": 12, "stack_claude": 6},
    "note": "Memory-only upper bounds, not admission settings; leave VM overhead and measure pilot."
  },
  "caveats": "RSS is not unique physical memory; inaccessible/exited cwd processes may be misclassified. Wired memory is included only in the base allowance."
}
```

Sample taken local 2026-12-01 (2026-12-02 UTC above). The current proposal is
**7 GiB reserve / 9 GiB VM**, versus D5's owner-approved
**8 GiB reserve / 8 GiB VM / 7 vCPU**. This is a newer point sample, **not authority to
change D5**. The setup runbook uses D5: 8 GiB reserve, 8 GiB VM, 7 vCPU.
Owner should remeasure after reducing the bridge pool before allocating
more VM memory. Memory-only slot counts above are not safe admission recommendations;
the Pro remains default 1 (range 1–2), Studio 2 after trial.

## Offline worker evidence

Red-first commit: `b48c96a` (new modules absent, import/file-not-found failure).
Focused acceptance:
`python3 -B -m unittest tests.test_container_images tests.test_host_capacity_measure`.
### Worker handback — task t20261201173455-c398e914

Role: Stack worker, built-to-last / feature, cstack 0.2.0.
Base `dca2ee6`; tested code candidate `802adcf` on `stage1-container-image`.
Commits: red exam `b48c96a`; implementation `98ea421`; verified Debian
revision correction `5c25964`; orphan-byte parser correction `802adcf`.
This evidence-only documentation update does not change tested code.

**Local status: task acceptance PASS; full regression FAIL; independent verification
and review PENDING. Not approved for integration.**

- Task acceptance (shell syntax, both nonempty runbooks, JSON validity and both focused
  test modules): exit 0, **6 tests, OK**, final rerun after full suite.
- `git diff --check`: exit 0. Embedded Python in the Dockerfile and shell scripts
  is compiled by the focused tests without executing host/container commands.
- `core.py table` on throwaway state: exit 0, **table v 24 ok**.
- Tracker: initial exit 1 (#125 merged branch drift); final recheck **exit 0, clean**,
  72 open issues, Live status dated 2026-12-01. The worker made no issue edits.
- Static type checking: **N/A**; no static type checker is configured for this stdlib-only
  project. This is not type-check evidence.
- Full suite: **5516 collected / 5516 accounted for / 5499 executed / 17 skipped**;
  **5498 passed, 1 failed**, exit **1**, **3506.979 seconds**. No errors or expected failures.
  Earlier exploratory suite attempts were cancelled after pin/script corrections;
  only the complete frozen-candidate run is counted here.

Full command (fresh temporary directories were allocated separately and passed literally
because the Stack shell hook refused command-substitution plus output redirection):

```sh
env -u CORTADOS_CHILD_TASK -u CORTADOS_WHOLE_SESSION -u CORTADOS_DELEGATE_BUDGET \
  CORTADOS_HOME=/var/folders/0w/77g8bc_926bgn26dfr79jt5m0000gn/T/tmp.4pUhksal4O \
  CORTADOS_TASKS_DIR=/var/folders/0w/77g8bc_926bgn26dfr79jt5m0000gn/T/tmp.LJpzDyfAOh \
  CORTADOS_SCARCITY_REFRESH=off \
  python3 -B -m unittest discover -s tests -t .
```

Raw log: `/tmp/container-stage1-802adcf-suite.log`.
SHA256: `c80bdfa7195b23f19a62411535154828657bb0fe4640e46e754c06d9ef160c9e`.

```text
FAIL: test_chrome_opt_in_and_queue (tests.test_child_tasks.ChildTaskTests)
tests/test_child_tasks.py:883
self.assertFalse(os.path.exists(os.path.join(ct.task_path(tid2), ct.QUEUED_MARKER)))
AssertionError: True is not false
Ran 5516 tests in 3506.979s
FAILED (failures=1, skipped=17)
```

Isolated rerun on new throwaway state:
`python3 -B -m unittest tests.test_child_tasks.ChildTaskTests.test_chrome_opt_in_and_queue`
→ **1 test in 2.873s, OK**. This suggests an intermittent queue/readiness race but does
**not** establish its cause or erase the full-suite failure. No child-task implementation
or existing tests were modified: those paths belong to another worker.
The top-level orchestrator must track/disposition the failure and arrange a clean independent
full-suite run. The router verification skill requires an OK full suite first, so its
`verify.py` evidence is **BLOCKED / NOT RUN**, not silently waived.

### Choices, deviations and residual risks

- [BOUNDED] Signed Anthropic apt rather than npm: official docs now supply a signed
  repository; exact CLI version 2.1.333 corresponds to package **2.1.333-1**.
- [BOUNDED] Base digest **pending-first-build**: allowed by the brief; the attempted
  anonymous lookup was blocked by the shell policy. The first authorized build records it.
- [BOUNDED] Memory evidence includes both the required instantaneous Docker stats sample
  and cgroup peak bytes. Neither has been measured yet.
- [BOUNDED] Synthetic mount directories are writable to uid 1000 even where the Mac owner
  uid is 501; the test still requires created files to be owned by the host user.
- Direct Debian packages and artifacts are pinned, but transitive apt packages are not
  a historical snapshot. Rebuilds fail rather than relax missing direct pins.
- Docker image build, ownership mapping, networking, cleanup and ORPHAN containment
  remain **NOT RUN**. All live spike cells above intentionally remain empty.
- No separate `decisions.tsv` was written because it is outside the explicitly owned paths;
  consequential decisions are recorded here for the orchestrator to append to its ledger.

### Fix round 1 handback — t20261201211646-15cb457a

Role: Stack worker / feature / built-to-last, cstack 0.2.0;
bundle digest 105621741f548d5871ebdb494f6624e16cd802bfca3689c7a77b5249c5da8ea9.
Branch `stage1-container-image-r2`; baseline stage 1 `979c147` integrated
as requested; red exam `7e52fe5`, implementation `23223eb`.
Separate reviewer/verification remains required; the builder does not approve.

- Extended the existing proposal primitive: excludes Python RSS, with a 6 GiB Python
  fixture proving it. Extended existing cleanup trap: sweeps all IDs enumerated with
  `docker ps -aq --filter label=cortados.spike=1`, safely quoted per-ID force removal,
  retaining named-network cleanup and final listing. Source-level regression covers it.
- Red: focused modules ran 7 tests, exactly 2 failures (reserve and missing label sweep).
  Green: same command ran 7 tests in 0.046s, OK (includes shell syntax checks).
- Full overlay suite on committed code `23223eb`: **5538 collected/accounted,
  5521 executed, 17 skipped; 5520 passed, 1 error**, exit 1, 3787.567s.
  Command: `env -u CORTADOS_CHILD_TASK -u CORTADOS_WHOLE_SESSION -u CORTADOS_DELEGATE_BUDGET CORTADOS_HOME=<temporary-home> CORTADOS_TASKS_DIR=<temporary-tasks> CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest discover -s tests -t .`
  Literal temporary homes were allocated separately because the safety hook refuses
  command substitution combined with log redirection.
- Sole error: `tests.test_agy_lane.ProbeHonesty.test_slow_start_up_does_not_eat_the_boot_window`,
  `SubscriptionUnproven: agy's start-up banner shows no personal Google AI subscription tier; refused`.
  Isolated rerun: **1 test in 11.765s, OK**. Known flake; no agy/child-task code or tests edited.
  Full-suite failure is not erased by the rerun.
- Raw full log: `/tmp/container-r2-suite.log`;
  SHA256 `bb2fb2bbfbc05145e9a325aa4143e89760fa5de9f5b9791eacc7948af91e2f86`.
- `core.py table` with isolated state: **table v 24 ok**.
  `git diff --check`: clean. Type checking **N/A**, none configured; not type-check evidence.
- Tracker initially clean; final check exit 1: unrelated unmentioned branch
  `tiebreak-integrate`. No tracker edits made.
- Router verification skill: **BLOCKED / NOT RUN**, prerequisite full-suite OK absent.
  No Docker, installs, manual pushes, issue edits or messages performed.
- Capacity sample above is real, recorded UTC 2026-12-02 02:22:48 (local December 1):
  7 GiB reserve / 9 GiB VM / 7 vCPU proposal; **runbook retains D5 8/8/7**.
- [BOUNDED] No new policy decisions or dependencies. Cleanup intentionally removes
  spike-labelled leftovers, never unrelated containers. Live Docker evidence remains NOT RUN.
  No separate decisions ledger written outside owned paths.
