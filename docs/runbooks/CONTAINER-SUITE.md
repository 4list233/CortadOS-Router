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

The command is intentionally **BLOCKED** on this macOS worker because Docker is not installed or
running here. Do not install Docker, accept a licence, start/restart a service, or enable host
configuration as part of verification. A missing daemon is reported as a blocking outcome rather
than silently running the suite on the host.

The default `cortados-task` image must be built and verified by the stage-1 launcher first. Its
`cortados.pins` label is checked against `tables/container-images.json` through
`cortados_router.container_images`; a missing stage-1 module, missing image, or stale label fails
closed. The repository is mounted at the identical absolute container path `/workspace` and is
read-only. The image supplies Linux Python and the test dependencies.

## Isolation contract

Each invocation uses a unique container name and an explicit resource request (defaults: 1536 MiB
memory, 1.5 CPUs, 512 PIDs). It also applies:

- `--network none` and no inherited credentials or vendor environment;
- `--read-only`, a separate size-bounded `/tmp` tmpfs, and throwaway `HOME`, `CORTADOS_HOME`, and
  `CORTADOS_TASKS_DIR` under that tmpfs;
- `--cap-drop ALL`, `no-new-privileges`, uid/gid `1000:1000`, and the image's normal seccomp;
- the existing suite safety switches (`CORTADOS_SCARCITY_REFRESH=off` and
  `CORTADOS_VENDOR_LANES_CONFIG=/nonexistent`) so tests never open vendor CLIs.

The complete command is `python3 -B -m unittest discover -s tests -t /workspace`; the container
exit code is returned unchanged. No host fallback is provided.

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
differs. Keep the host's configured `max_concurrent_tasks`/parallel-suite cap (currently being
built separately) aligned with available VM memory and CPU so concurrent suites cannot starve the
host.

## Fake-only tests

`tests/test_container_suite.py` uses a fake Docker executable and checks the argv security and
resource contract, argument validation, and failure propagation. It never invokes Docker. The
focused command is:

```sh
python3 -B -m unittest tests.test_container_suite
```
