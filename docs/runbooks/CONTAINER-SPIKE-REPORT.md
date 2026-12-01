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
only this invocation's names. Synthetic mount artifacts remain under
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
bridge/provider/Python RSS; children are excluded because they migrate into the VM.
RSS counts shared pages more than once; inaccessible cwd readings reduce classification accuracy.

```json
{
  "as_of": "2026-12-01T22:40:28.122423+00:00",
  "total_memory_bytes": 17179869184,
  "total_cpus": 8,
  "rss_by_role": {
    "bridges": {"count": 27, "rss_bytes": 4221173760},
    "provider_codex": {"count": 38, "rss_bytes": 2046885888},
    "children": {"count": 102, "rss_bytes": 3502587904},
    "python": {"count": 53, "rss_bytes": 823083008},
    "other": {"count": 673, "rss_bytes": 7348600832}
  },
  "cwd_unavailable_count": 274,
  "swap_used_bytes": 1282670592,
  "proposal": {
    "reserve_bytes": 9663676416,
    "vm_bytes": 7516192768,
    "vm_cpus": 7,
    "max_containers": {"claude": 9, "stack_claude": 4},
    "note": "Memory-only upper bounds, not admission settings; leave VM overhead and measure pilot."
  },
  "caveats": "RSS is not unique physical memory; inaccessible/exited cwd processes may be misclassified. Wired memory is included only in the base allowance."
}
```

The current proposal is **9 GiB reserve / 7 GiB VM**, versus D5's earlier owner-approved
**8 GiB reserve / 8 GiB VM / 7 vCPU**. This is a newer point sample, **not authority to
change D5**. Owner should remeasure after reducing the bridge pool before allocating
more VM memory. Memory-only slot counts above are not safe admission recommendations;
the Pro remains default 1 (range 1–2), Studio 2 after trial.

## Offline worker evidence

Red-first commit: `b48c96a` (new modules absent, import/file-not-found failure).
Focused acceptance:
`python3 -B -m unittest tests.test_container_images tests.test_host_capacity_measure`.
Full suite and independent verification/review receipts are reported in the handback.
Tracker baseline at start: exit 1, #125 branch already merged (pre-existing drift).
Static type checking: N/A, this stdlib repository configures no static type checker.
