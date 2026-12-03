# Linux container suite

`scripts/container_suite.sh` is the owner-run launcher for the complete router stdlib suite in the
stage-1 `cortados-task` Linux image. It uses the Docker CLI only; Docker Desktop, Colima, and
Docker Engine expose the same CLI contract. The launcher does not install, start, or configure a
runtime.

## Owner command

From a clean checkout with Docker already enabled:

```sh
scripts/container_suite.sh
```

Live Docker verification is **NOT RUN** in this recovery task; runtime availability was not
probed. Do not install Docker, accept terms, start/restart a service, or enable host configuration
as part of offline verification. A missing CLI, image or daemon blocks the command rather than
silently running the suite on the host.

The default `cortados-task` image must be built and verified by the stage-1 launcher first. Its
`cortados.pins` label is checked against `tables/container-images.json` through
`cortados_router.container_images`; a missing stage-1 module, missing image, or stale label fails
closed, including an unresolved `pending-first-build` base digest. Alternate tags supplied with
`--image` must have the same canonical pins label; this option is not a verification bypass.
After inspection, the launcher uses the immutable image ID and `--pull never`, avoiding tag
movement between verification and launch and preventing implicit registry pulls.

The clean checkout is mounted at `/workspace`, read-only. Use a disposable, credential-free
checkout: the entire directory is visible, including untracked files and Git metadata. Never put a
GitHub token, host home, Docker socket or private configuration there. A read-only mount prevents
writes, not reads. The stage-1 image supplies Linux Python and Node (the launcher's PATH includes
`/opt/cortados/node/bin`). No dependencies are installed by the suite launcher.

## Isolation contract

Each invocation uses a unique container name and an explicit resource request (defaults: 1536 MiB
memory, 1.5 CPUs, 512 PIDs). It also applies:

- `--network none` and no inherited credentials or vendor environment;
- `--read-only`, a separate size-bounded `/tmp` tmpfs, explicit `TMPDIR=/tmp`, and throwaway
  `HOME`, `CORTADOS_HOME`, and `CORTADOS_TASKS_DIR`, created before discovery;
- Docker's private PID and network namespaces (no host PID mode, published ports or shared
  network), and explicit private IPC. Each container can bind the same loopback ports without
  sharing them with another suite. Tests' own fake processes stay in that container;
- `--cap-drop ALL`, `no-new-privileges`, uid/gid `1000:1000`, and the image's normal seccomp;
- the existing suite safety switches (`CORTADOS_SCARCITY_REFRESH=off` and
  `CORTADOS_VENDOR_LANES_CONFIG=/nonexistent`) so tests never open vendor CLIs.

The complete command is `python3 -B -m unittest discover -s tests -t /workspace`; the shell
bootstrap creates only the private state directories and then execs Python. The container exit
code is returned unchanged. No host fallback is provided. Python's `-B` avoids bytecode writes
to source. Suite-created executables and Git repositories belong in temporary storage, not the
source mount. **The suite requires executable temporary storage**: fake CLIs and hooks are run
from tempfile directories, which a `noexec` tmpfs prevents.

**Owner approval (Forest, 2026-12-03,
[issue #138](https://github.com/4list233/CortadOS-Router/issues/138#issuecomment-7394443322)):**
`noexec` is removed from the `/tmp` tmpfs mount in `scripts/container_suite.sh`, for that reason.
The mount says `exec` explicitly because Docker's tmpfs default is `noexec`. `nosuid`, `nodev`, the
512 MB size cap, the mode and every other restriction stay. The approval does not cover any other
mount, the task container, `scripts/container_spike.sh` or any host setting. The Linux suite itself
is still unverified until the live pilot below runs.

## Host compatibility and runtime recommendation

This launcher is for Linux containers. The exact Docker invocation is portable across Linux and
macOS hosts, but bind-mount permissions, uid 1000 availability, Docker Desktop file sharing, and
VM resource settings must be checked on each host. Windows support means the configured WSL2 Linux
execution host, not PowerShell path semantics. A real Linux run and its test count must be recorded
by the owner; this macOS worker has not claimed Linux success.

For the Air, Docker Desktop is the current read-only recommendation because it works without
Homebrew and exposes Docker over the existing GUI login session. Colima is the open-source
alternative (and avoids Docker Desktop licensing) when a headless or Homebrew-managed setup is
preferred. Both preserve this launcher and image contract; only the host runtime configuration
differs. This launcher adds **no host admission cap**. Existing `task_admission.guard` owns
whole-task admission; the owner must serialize manual suite pilots with other heavy work.
Container memory/CPU/PID limits bound one run, not aggregate host consumption. The defaults and
512 MiB tmpfs are pilot requests, not measured proof that the complete Linux suite fits.

## Dependency order and owner live pilot

1. Independently verify/review stage 1, then integrate it through the authorized integrator.
   Recovery inspected `origin/wip-138-stage1` at
   `94de6a5ef3f6b3fb54f25f69c953679dcbd69cd5`, read-only; no merge was performed.
   This branch alone lacks `container_images.py` and the image table and must fail closed.
2. Have the separate reviewer serialize the full native regression suite on the final candidate.
   Offline launcher tests alone are not full regression acceptance.
3. Executable private temporary storage: approved 2026-12-03 (see "Isolation contract"). Only the
   owner may perform any separately authorized runtime installation, startup or terms acceptance.
4. On an already authorized Linux Docker host (Windows: WSL2 **Linux** host), use a clean
   credential-free checkout of the composed candidate. Follow stage 1's owner setup, then run
   `scripts/container_image.sh build cortados-task` and
   `scripts/container_image.sh verify cortados-task`. Review/commit the resolved base digest
   before reproducing on other hosts. Never forward a GitHub token into the container.
5. Run `scripts/container_suite.sh`; retain host/architecture, candidate SHA, image ID, pins
   label, resolved digest, resource settings, full output and exact unittest counts/skips/exit.
   Check source stays unchanged and state/fake executables remain in private temporary storage.
6. After a single pilot fits, authorize a two-container isolation pilot: names/state must differ,
   identical internal loopback ports must coexist, and each process tree must be private.
   Check failure propagation and cleanup after a failed/interrupted run; inspect for orphan
   containers. Record memory/tmpfs/PID exhaustion instead of skipping tests or claiming success.
7. Run independent verification/review on the composed SHA before any separately approved merge
   or rollout. There has been **no live Docker, Linux suite, or concurrency verification** here.

## Fake-only tests

`tests/test_container_suite.py` uses a fake Docker executable and checks the argv security and
resource contract, argument validation, and failure propagation. It never invokes Docker. The
focused command is:

```sh
python3 -B -m unittest tests.test_container_suite
```
