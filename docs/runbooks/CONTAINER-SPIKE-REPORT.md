# Container spike report — stage 1

**Air pilot RUN 2026-12-03** (task t20261203173519-d2f8724e, linux/arm64). The final synthetic
spike passes; amd64/WSL2, the Pro and the Studio are NOT RUN. Independent verification and
review are pending. Sections from "Offline worker evidence" down are earlier records.

## Commands after owner setup

From this checkout on the Air, with Docker in PATH:

```sh
export PATH="$HOME/.docker/bin:/usr/local/bin:$PATH"
# Non-GUI session: the Keychain credential helper refuses; see build 3 below.
scripts/container_image.sh build cortados-task
# Review/commit the first-build table digest before distributing the image.
scripts/container_image.sh verify cortados-task
scripts/container_spike.sh /tmp/cortados-container-spike-20261201.txt
```

Use a new report filename on each attempt. Run on a dedicated/quiet Docker host:
the spike requires `docker ps -a` empty after removal; it never removes unrelated containers.
All spike containers/networks have `cortados.spike=1` and this invocation's unique
`cortados.spike.run=<id>`. EXIT/INT/TERM cleanup removes **only** containers and the network
carrying this run's label. Spike containers left by other runs are listed, never removed,
and make the spike fail if present at the end.
Cleanup enumeration/removal failures also make the spike fail;
a successful body cannot mask failed cleanup. Synthetic mount artifacts remain under
`~/CortadOS/active/container-spike.*` for ownership inspection.
No token is passed and no home/repository mount is used.
No proxy/learn mode or five-minute real prompt here: those are deferred to stage 3.

## Docker results — Air, 2026-12-03

Values are from [attempt 8](container-spike-results/20261203-attempt-8.txt), script at `3b4b0b2`,
exit 0. Raw files: [`container-spike-results/`](container-spike-results/).

| Check | Measured result | Evidence |
|---|---|---|
| Docker client/server version | PASS: 29.10.1 / 29.10.1, Docker Desktop 4.101.0, linux/arm64, cgroup v2, 8 CPUs, 8319696896 bytes | attempt 8; `docker info` |
| Image ID and registry digest / pins label | PASS: ID `sha256:735db724f3c0dc6c4ece0d75a09dcf663c429af45e08cd4136b223fac6fdffd2`; base `debian:12-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e`; pins `e0405247f26a688561211b8210e37920765e0d93146ade759477309b075cc0f2`; 1201028625 bytes (1.2 GB on disk, 328 MB content). Local image, not published | attempt 8; image inspect |
| Fake-child stdout under identical-path task/workspace mounts | PASS | attempt 8 |
| File owner through VirtioFS matches host uid | PASS: container uid 1000, host file uid 501 gid 20 | attempt 8 |
| Only named bind mounts visible; sentinel, SSH home, socket absent | PASS: exactly the two binds | attempt 8 |
| Internal network; curl example.com fails within 5 seconds | PASS: example.com exit 6 (no DNS), 1.1.1.1 exit 7 (no connection); ready in 0.194 s including both. Reachability of host services (gateway, `host.docker.internal`): NOT TESTED | attempt 8 |
| Detached setsid/env -i/nohup sleep alive before kill | PASS | attempt 8 |
| docker kill: host sleep absent; docker ps -a empty | PASS: state after kill `false 0 137`, zero containers. The macOS `ps` scan is also empty but cannot see inside the VM, so it is weak evidence | attempt 8 |
| Boot time <5 seconds | PASS: 0.153 s (clean attempts 2, 6, 7, 8: 0.177, 0.147, 0.146, 0.153) | `docker run -d` return, wall clock |
| docker stats --no-stream memory sample | 1.695 MiB of 768 MiB (synthetic `sleep` child, not a real task) | attempt 8 |
| cgroup memory.peak bytes | 9453568 (synthetic child, not a real task) | attempt 8 |
| Cleanup on success/failure | PASS: success leaves none (8); SIGTERM mid-run exits 143, no container or network left (4); another run's container is left running, listed, and the spike exits 1 (5) | attempts 4, 5, 8 |

Failed and superseded attempts (kept):

- **Builds 1 and 2 FAILED** ([1](container-spike-results/20261203-build-1-failed-keychain.log),
  [2](container-spike-results/20261203-build-2-failed-keychain.log)): `docker pull` calls the Keychain
  credential helper, which refuses in a non-GUI session. Build 2 used an empty client config, but the
  client auto-detects the helper on PATH. The Keychain was not touched.
- **Build 3 PASS**, 38.88 s: anonymous pull. `DOCKER_CONFIG` held only `cliPluginsExtraDirs`,
  `DOCKER_HOST` was the Desktop socket and PATH held `docker` but no helper. No Docker setting or
  pin changed. Node checksum `OK`; Anthropic key fingerprint and exact apt version enforced.
  Log sha256 `ce2cc7f5442c97b6c9257f5f6c9345d1542833123420e3ea2438afc5889619f2` (not committed).
- **Attempt 1 INVALID though exit 0:** `boot_seconds=-0.0002` (Python 3.9's monotonic clock is per
  process here), and the network check accepted any curl failure. Fixed in `15e8fd8`.
- **Attempt 2** exit 0, superseded: its bare `[[ ]]` checks could not fail.
- **Attempt 3** expected failure, wrong detail: with another run's container present it exited 1 but
  printed `ORPHAN=PASS` first. macOS bash 3.2 ignores `set -e` for a bare `[[ ]]`. Fixed in `7c28e9f`.
- **Attempts 6 and 7** exit 0, superseded by 8: they saved the host process list. Fixed in `3b4b0b2`.

Base digest: `application/vnd.oci.image.index.v1+json` with linux/amd64 and linux/arm64/v8
(`docker buildx imagetools inspect`). The amd64 **build** is still unproven.

Tools under the spike's lockdown flags with `--network none` all start: Claude Code 2.1.333,
Node v22.23.5, Python 3.11.2, git 2.39.5, ripgrep 13.0.0. `/tmp` measured
`tmpfs rw,nosuid,nodev,noexec`; nothing in this synthetic pilot needed an executable `/tmp`.
**BLOCKED (owner decision pending):** running anything from a temporary mount; `noexec` stays.

Host: free disk 19 → 16 GiB (`df`, host-wide). Docker: images 1.203 GB, build cache 1.137 GB
(overlapping). Process RSS seen: com.docker.sailor 401280 KiB, com.docker.backend 133792 KiB.
The VM process was not identified, so total VM memory use is NOT MEASURED.
Docker's default bridge network was recreated at 22:42:04Z, around build 3; cause unknown
(this task did not restart Docker or change settings).

Left on the host: eight `~/CortadOS/active/container-spike.*` folders (0700, under 1 MB each).
Six (`MdefKC QmstFT dYc5TX cVW5Pa NPbDAw VEFm6C`) hold `host-ps.txt`, a full host process list written
by the old script. Deleting them was refused (outside this task's worktree): an orchestrator action.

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
8 GiB reserve / 8 GiB VM. This is a newer point sample, **not authority to
change D5**. The setup runbook uses 8 GiB reserve, 8 GiB VM and **8 vCPU**
(owner decision 2026-12-03: all 8 cores, replacing the 7 vCPU plan).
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

## Recovery handback — t20261202231042-351d333e (2026-12-02)

Role: worker; profile built-to-last / feature; cstack 0.2.0,
bundle `105621741f548d5871ebdb494f6624e16cd802bfca3689c7a77b5249c5da8ea9`.
Recovered branch `wip-138-stage1`, base
`94de6a5ef3f6b3fb54f25f69c953679dcbd69cd5`.
**BLOCKED at commit/push:** committed HEAD is red-test commit
`4f1cd383930a98a2722081bfbc28c964eac8c8e4`. The green fix and this handback
remain **uncommitted** in the four paths listed by `git status`; the focused
green evidence below is for that dirty candidate, not for HEAD alone.
**Resolved 2026-12-03:** the orchestrator decided on invocation-only cleanup; task
t20261203173519-d2f8724e implements it. The rest of this section is the historical record.
The commit command was denied by the permission classifier because the existing
spike contract sweeps labelled leftovers from prior invocations. No workaround,
retry or push was attempted. The owner/orchestrator must resolve authorization
for that specific cleanup contract before committing and pushing; do not silently
weaken it to invocation-only removal. This is not an integrated or published fix.

### Offline evidence and scope

- Read saved stage-one commits, both handbacks, prior review `96d8fec`,
  AGENTS/CLAUDE, standards 00/01 from
  `~/CortadOS/repos/Ai-Coding-std-workflow/standards/` (the documented
  `~/code/` checkout is absent), and the configured Stack pack's
  `cstack/LIFECYCLE.md` / handback template.
- Adopted the existing pin owner, Dockerfile and scripts; no competing image or
  capacity implementation. Prior fixes remain: Python excluded from reserve;
  all spike-labelled containers swept; exact Claude apt revision separated from
  CLI version; orphan cmdline NUL bytes normalized.
- Fixed an additional offline defect: the cleanup trap previously ignored
  enumeration/removal failures and could exit 0 despite failed cleanup.
  Capture Docker command status, attempt the remaining cleanup, verify zero
  labelled containers, and retain a pre-existing nonzero exit.
  Track whether this invocation created its network so an earlier failure does
  not attempt removal of an uncreated network.
- Red commit `4f1cd38`: focused command ran **8 tests, 4 failing subtests**
  (enumeration, container removal, network removal, leftovers). All Docker calls
  in this regression are a shell function, not the Docker executable.
- Green: `CORTADOS_HOME=<throwaway> CORTADOS_TASKS_DIR=<throwaway>
  CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest
  tests.test_container_images tests.test_host_capacity_measure`:
  **8 collected / 8 executed / 8 passed / 0 skipped**, including shell syntax,
  embedded Python compilation, schema/hash and reserve fixtures.
  `git diff --check`: exit 0. Isolated `core.py table`: **table v 25 ok**.
- Tracker at the recovery base above: **exit 0, clean**, 77 open issues,
  Live status 2026-12-02. No tracker edits; #184 drift, if reported later,
  belongs to the orchestrator rather than this worker.
- **Full suite NOT RUN by explicit preparation instruction**; a separate task
  must serialize it on the final head. Earlier failing runs above are historical,
  not evidence for this candidate. Static type check N/A (none configured).
  Router verification skill NOT RUN: its full-suite prerequisite is unmet.
- **Independent verification/review PENDING.** Prior reviewer
  `t20261202183848-5239e287` died; there is no approval from that task.
  Not approved for integration. No merges, installs, runtime startup, licence
  acceptance, Docker execution, provider calls, issue comments or #60 edits.
- [BOUNDED] Extended the existing trap and offline tests only; no dependency,
  routing policy, pin update or host allocation change. No separate decisions
  ledger outside the assigned artifact scope. No live build/containment claim.

### Owner recommendation: Docker Desktop versus Colima

**Keep the approved choice: Desktop on the interactive Air for the first pilot;
Colima on the headless Studio only after a separate approval.** Desktop gives
the owner a supported macOS/Windows UI and documented WSL2 integration. Colima
avoids the Desktop subscription/app layer and is a better operational fit for
a headless Mac, but its VM, startup service, CLI/context and file-sharing settings
need their own installation and acceptance; it is not a drop-in verified host.

- [Docker Desktop licensing](https://docs.docker.com/subscription/desktop-license/)
  permits free personal, educational and qualifying noncommercial open-source use;
  small-business use requires **both fewer than 250 employees and less than
  US$10 million annual revenue**. Larger-enterprise professional use and government
  use require a paid subscription. The recorded personal-use posture is eligible,
  not a blanket entitlement for future commercial work.
  The owner must review the current
  [subscription agreement](https://www.docker.com/legal/docker-subscription-service-agreement/)
  and accept applicable terms themselves; no agent has done so.
- [Colima's official project](https://github.com/abiosoft/colima) supports Intel
  and Apple-silicon macOS and Linux, with Docker among its runtime choices.
  Its [MIT licence](https://github.com/abiosoft/colima/blob/main/LICENSE) has no
  Desktop-style subscription requirement. This covers Colima itself, **not**
  a waiver of licences/terms for its dependencies, images or Claude.
  Choosing Colima does not require Docker Desktop; installing Desktop alongside
  it still subjects Desktop use to Desktop's terms.
- On Windows RTX3060 use **Linux amd64 containers with the WSL2 backend**, not a
  Windows-container variant of this image. Colima is not the Windows recommendation.
  See [official WSL2 integration](https://docs.docker.com/desktop/features/wsl/).
  The RTX3060 is irrelevant to this CPU-only task-image spike: no GPU flag or model
  server is needed. Future GPU workloads are separate scope; Docker documents
  [NVIDIA/WSL2 GPU prerequisites](https://docs.docker.com/desktop/features/gpu/),
  including compatible current NVIDIA drivers and an updated WSL kernel.
- **One image recipe/pin contract, two Linux architectures:** use this Dockerfile
  and the same reviewed table on Apple-silicon Macs (`linux/arm64`) and WSL2
  (`linux/amd64`). Node selects architecture-specific checksums; apt selects the
  platform catalog. These are distinct architecture-specific image binaries/IDs,
  not one byte-identical image or a claimed published multi-platform manifest.
  First-build base digest must be checked as a multi-platform index supporting
  both architectures before reuse; a single-platform digest blocks the other host.
  Direct Debian pins were previously catalog-checked on arm64 only; **amd64 build
  success remains unproven**. Do not relax unavailable pins or infer build success
  from label equality.

### Owner live pilot checklist — not executed

1. Review licensing and approve installation/runtime work separately. Follow
   [owner setup](CONTAINER-HOST-SETUP.md); preserve D5 Air **8 GiB reserve /
   8 GiB VM / 8 vCPU** (8 cores: owner 2026-12-03). Remeasure Pro independently; Studio remains later scope.
2. On a quiet, dedicated Docker host, record client/server versions, active context,
   Linux architecture and VM resources. Require no unrelated containers. Never
   expose the Docker socket or pass/mount GitHub tokens, SSH home or private home.
3. Run the build/verify commands at the top of this report. Review/commit the
   resolved base digest and pins label; record image ID/platform and verify base
   index support for both arm64 and amd64. Stop if any exact package is unavailable.
4. Run the synthetic spike with a fresh results path. Preserve stdout, timings,
   inspected mounts, host UID mapping, internal-network refusal, detached-orphan
   proof before kill, host scan after kill, instantaneous stats and cgroup peak.
   Require final zero containers plus successful cleanup; a failed/unknown Docker
   operation is a failure, not an empty successful reading.
5. Repeat native build/verify and the applicable synthetic checks on Linux amd64
   under WSL2 before declaring cross-platform acceptance. Use WSL Linux filesystem
   paths and confirm uid 1000 ownership mapping; do not assume macOS VirtioFS
   semantics hold on Windows bind mounts.
6. Attach actual measurements to the still-empty result cells above, without
   replacing failed attempts. Obtain separate exact-head full-suite verification
   and independent review. Real credentials/proxy/learn-mode and real task pilot
   remain stage 3 and need their own authorization; do not enable routing here.
