# A Docker container per child task: stage 2, part a

Status 2026-12-01: **building blocks only, switched off.** This is stage 2a of
`docs/PRD-HYBRID-HARNESS-CONTAINERS.md` (branch `prd-hybrid-harness-containers`). Nothing calls these modules yet:
part b (a later worker) wires them into `child_tasks.py` and `subagent_mcp.py`. **No live run happened**: Docker is not
installed on the Air yet (stage 0, an owner action). Every test runs against `tests/fixtures/fake-docker`.

Owner decisions of 2026-12-01 that replace the PRD's older text, and that this code follows:

- **Switch off by default.** A host's `container` block has `"enabled": false` unless the owner sets it. While it is
  off, or the block is absent, every container launch is refused with `container_disabled` and the host's effective
  isolation default stays `host`. Nothing in the repo flips a default.
- **No GitHub token in containers** (`GH_TOKEN`, `GITHUB_TOKEN` and the like are refused names). Containers hold no
  long-lived credentials.
- **Capacity is a request, not slots.** Each task reserves `{memory_mib, cpus}`; the container's caps equal the
  request; admission is against the host's budget through a FIFO ledger.

## What exists after part a

| File | What |
|---|---|
| `cortados_router/exec_hosts.py` | `Host.container` (`ContainerConfig`, the validated block), `Host.container_refusal()`, `Host.container_error`, `Host.isolation_default`, `Host.default_isolation()`, `parse_request` |
| `cortados_router/isolation.py` | every `docker` call: the switch check, the binary, version, image pins, the `docker run` argv, the env file, stop/kill/exists/inspect/terminate, list/prune by label; the fixed reasons; `CAPABILITY` |
| `cortados_router/container_capacity.py` | the admission ledger: requests, budget, `try_admit`, `wait_admit`, `release`, `snapshot`, runner liveness |
| `tables/container-requests.json` | the repo's default request per key (`claude`, `claude+stack`, `codex`, `cursor`, `agy`) |
| `tables/exec-hosts.example.json` | a `container` block per host, every one `enabled: false`, and `isolation_default: "host"` |
| `tests/fixtures/fake-docker` | the fake CLI; `tests/__init__.py` sets `CORTADOS_DOCKER_BIN` to it |
| `tests/test_isolation.py`, `tests/test_container_capacity.py`, `tests/test_exec_hosts.py` | the exam |

## The host block (`~/.config/cortados/exec-hosts.json`, per host)

```json
"container": {"enabled": false, "runtime": "docker-desktop", "docker": "/usr/local/bin/docker",
              "vm_memory_mib": 8192, "vm_cpus": 7, "vm_overhead_mib": 512, "egress_reserve_mib": 128,
              "cpu_overcommit": 1.0, "max_containers": null, "queue_max_s": 3600,
              "subnet": "10.77.0.0/24", "host_alias": "host.docker.internal",
              "requests": {"claude": {"memory_mib": 1024, "cpus": 1.0}}},
"isolation_default": "host"
```

| Field | Type, default | Meaning |
|---|---|---|
| `enabled` | bool, `false` | the switch |
| `runtime` | `docker-desktop` \| `colima` \| `engine` \| `engine-wsl2` | a label (heartbeat, runbook); the CLI contract is the same. Required when enabled |
| `docker` | absolute normalised path | the docker CLI. Required when enabled |
| `vm_memory_mib`, `vm_cpus` | int > 0, number > 0 | the VM's size. Required when enabled |
| `vm_overhead_mib` | int ≥ 0, 512 | the VM's own use |
| `egress_reserve_mib` | int ≥ 0, 128 | held for the egress proxy (stage 3) |
| `cpu_overcommit` | number in (0, 8], 1.0 | |
| `max_containers` | int ≥ 1 or absent | an extra cap on the count |
| `queue_max_s` | number in (0, 21600], 3600 | the longest queue wait (6 h: the sub-orchestrator's cap) |
| `subnet` | private IPv4 /24, `10.77.0.0/24` | task addresses `.10`–`.250` |
| `host_alias` | host name, `host.docker.internal` | how a container names the host (Colima: `host.lima.internal`) |
| `requests` | `{key: {memory_mib, cpus}}`, `{}` | per-host overrides of `tables/container-requests.json` |

Budget: memory `vm_memory_mib − vm_overhead_mib − egress_reserve_mib`; CPUs `vm_cpus × cpu_overcommit − 0.25` (the
egress share). A block whose budget is ≤ 0 is invalid. `isolation_default` ∈ `host` \| `container`, default `host`; any
other value is a `HostError` for the whole host, like every other host field.

**How the switch works.** The block never fails the host: an unknown key, a wrong type or a missing required field
disables containers on that host only, with the fixed reason `container_config_invalid` (`Host.container_error` names
the field; no secrets are ever in it). No block, or `enabled: false`, gives `container_disabled`. `Host.default_isolation()`
is `container` only when `isolation_default` is `container` **and** the block is valid and enabled; otherwise `host`.
An explicit `isolation: "container"` on a host that refuses is refused, never run on the host.

Example numbers (all `enabled: false`): the Air, measured 2026-12-01 (hw.memsize 16 GiB, hw.ncpu 8; the host keeps
8 GiB + 1 CPU): VM 8192 MiB / 7 CPUs, budget 7552 MiB / 6.75 CPUs. The Studio (Colima): VM 4096 / 2,
`max_containers` 2, budget 3456 / 1.75. The Pro: `max_containers` 1, VM numbers placeholders (no runtime there).

## The API part b calls

### `exec_hosts`

- `Host.container_refusal() -> None | "container_disabled" | "container_config_invalid"`
- `Host.default_isolation() -> "host" | "container"` (a start without `isolation`)
- `Host.container: ContainerConfig | None` — fields as above plus `memory_budget_mib`, `cpu_budget`
- `parse_request(key, obj) -> (memory_mib, cpus)`

### `isolation`

- `require_enabled(host) -> ContainerConfig` — `IsolationError(container_disabled | container_config_invalid)`.
  The first check of `_start_task` for `isolation: "container"`.
- `docker_bin(block=None) -> str` — `CORTADOS_DOCKER_BIN`, else `block.docker`. Under unittest only a fake under
  `tests/fixtures` or the temp dir, else `AssertionError("test isolation: ...")`.
- `version(block) -> str` — `IsolationError(container_runtime_unavailable)` when the daemon is down, the answer is not
  a version, or the major is outside `SUPPORTED_MAJORS` (24–30).
- `image_pins_ok(image, block, expected=None) -> True` — compares the image's `cortados.pins` label with
  `cortados_router.container_images.expected_label(image)` (stage 1's module, imported lazily). `image_missing` /
  `image_pins_mismatch` (also: label absent, the repo pins no such image, the module is missing) /
  `container_runtime_unavailable`.
- `RunSpec(task_id, image, network, ip, memory_mib, cpus, cwd, task_dir, workspace, router, tasks_root, ws_root,
  argv_tail, harness="claude", repo_dir=None, pack=None)`; `env_file` defaults to `<task_dir>/session-container-env`.
- `mounts(spec) -> [(path, "rw"|"ro")]` and `run_argv(spec) -> list` (after the binary) / `run_command(block, spec)`
  (with it). The argv, exactly:

  ```
  run --rm --name cortados-<id> --label cortados.task=<id> --label cortados.harness=<h>
    --network <net> --ip <ip> --memory <m>m --memory-swap <m>m --cpus <c> --pids-limit 512
    --cap-drop ALL --security-opt no-new-privileges --read-only --tmpfs /tmp:rw,size=1g --tmpfs /run
    --user 1000:1000 --workdir <cwd>
    -v <taskdir>:<taskdir> -v <ws>:<ws> [-v <repos/name>:<repos/name>] -v <router>:<router>:ro [-v <pack>:<pack>:ro]
    --env-file <taskdir>/session-container-env
    <image> python3 -B <router>/cortados_router/child_tasks.py --container-init <taskdir> -- <argv tail>
  ```

  Mount rules (`mount_outside_root` otherwise): every path absolute, normalised, without `:` `,` or NUL; the task dir is
  exactly `<tasks_root>/<task id>`, the workspace exactly `<ws_root>/active/<task id>`, `cwd` inside the workspace, the
  repo clone exactly `<ws_root>/repos/<name>`, each also checked with symlinks resolved; the router and the pack must
  not be `/` nor contain the home, the tasks root or the workspace root. Bad ids, image, network, IP, request or argv
  tail raise `ValueError` (programming errors, not refusals).
- `container_env(prepared) -> dict` — the allowed names of an env the caller built; nothing from `os.environ`.
- `write_env_file(path, values)` — 0600, `O_CREAT|O_EXCL|O_NOFOLLOW`, sorted `NAME=value` lines;
  `env_name_refused` for any name outside `CONTAINER_ENV` / the `LC_`, `CSTACK_`, `PACK_` prefixes, and always for API
  keys, auth tokens, the provider token, GitHub tokens, `SSH_AUTH_SOCK`, `AWS_`/`GOOGLE_`/`AZURE_` names;
  `env_value_refused` for a value with a newline, CR or NUL. Nothing is written on a refusal.
- `container_name(task_id) -> "cortados-<id>"`
- `stop(name, grace, block) / kill(name, block) -> "ok" | "gone" | "error"`; `exists(name, block) -> True | False |
  None` (None: cannot tell, never read as gone); `inspect(name, block) -> {running, exit_code, oom_killed, status} |
  None`; `terminate(name, grace, block) -> "stopped" | "killed" | "gone" | "error"` (stop, then kill if it still runs:
  `_stop_group` and `_recover` in part b); `list_by_label(label, block) -> [names]`;
  `prune(label, older_than_s, block, now=None) -> [removed names]` (the daily cleanup).
- `CAPABILITY = "isolation-container"` — part b adds it to the host capabilities and requires it of a remote start
  with `isolation: "container"`, as `STACK_CAPABILITY`.

### `container_capacity`

- `Request(memory_mib, cpus)`, `Budget(memory_mib, cpus, max_containers=None, subnet="10.77.0.0/24")`
- `load_requests(path=None) -> {key: Request}`; `request_for(host_or_block, key) -> Request` (host override, then the
  table; `container_request_unknown` otherwise); `budget_for(host_or_block) -> Budget`
- `try_admit(root, task_id, request, budget, now=None, runner=None, alive=None) -> Admitted(task_id, request,
  ip_index, ip) | Queued(task_id, position, enqueued_at) | Refused(reason, detail)`
- `wait_admit(root, task_id, request, budget, max_s, poll=1.0, on_progress=None, clock=time.time, sleep=time.sleep,
  runner=None, alive=None, should_stop=None) -> Admitted | Refused` — `queue_timeout` after `max_s`,
  `queue_cancelled` when `should_stop()`; the ticket is withdrawn in both. `on_progress(Queued)` runs after every
  queued poll (part b refreshes `queued_s` in `meta.json` from it at its own pace).
- `release(root, task_id) -> bool` — at the end of every container task (and after a refusal); idempotent.
- `snapshot(root) -> {reservations, queue, used}` — read-only, for status and the live view.
- `process_start(pid)`, `runner_alive(pid, start)`, `this_runner()`.

`root` is the execution host's tasks root (`child_tasks.tasks_dir()`). The ledger is `<root>/container-capacity.json`
under the flock `<root>/container-capacity.lock` (both 0600); its rules are in the module docstring. The `runner`
recorded is the task's runner process (`(pid, ps lstart)`); part b calls `try_admit`/`wait_admit` **from the runner**
so that a crashed runner's reservation is reclaimed by the next admission.

Intended part b sequence (runner side): `require_enabled` → `version` → `image_pins_ok` → `request_for` +
`budget_for` → `wait_admit` (phase `queued`) → write the env file → `Popen(run_command(...))` (the `max_s` deadline
starts here) → on cancel/timeout `terminate(name, grace)` → `inspect(name)` for `exit_code`/`oom_killed` →
`release(root, task_id)` in a `finally`.

## Fixed reasons

`isolation.REASONS`: `container_disabled`, `container_config_invalid`, `container_runtime_unavailable`,
`image_missing`, `image_pins_mismatch`, `resources_exceed_host`, `queue_timeout`, `queue_cancelled`,
`capacity_ledger_corrupt`, `container_request_unknown`, `mount_outside_root`, `env_name_refused`,
`env_value_refused`. The brief's nine are all there; the four extra ones (`container_config_invalid`,
`queue_cancelled`, `container_request_unknown`, `env_value_refused`) name cases the nine did not cover.

## Tests never run a real docker

`tests/__init__.py` sets `CORTADOS_DOCKER_BIN` to `tests/fixtures/fake-docker` (set, not setdefault). While unittest is
loaded, `isolation.docker_bin` accepts only a binary under `tests/fixtures` or the temp dir and raises
`AssertionError` for an unset value or anything else (`/usr/local/bin/docker`, a bare `docker`): asserted in
`tests/test_isolation.py` (`DockerBinTests`). The fake records each argv to `$FAKE_DOCKER_LOG` and answers from
`$FAKE_DOCKER_STATE` (format in its docstring).

## Open for part b and the owner

- `ANTHROPIC_CUSTOM_HEADERS` is newline-separated and a docker env file cannot hold a newline
  (`env_value_refused`); the provider token (`ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_API_KEY`) is a refused name. Part b
  passes both the way host children already get them: the 0600 settings file in the mounted task dir.
- `isolation_default: "container"` on a host whose block is off silently means `host` (owner decision); part b may
  want to record that in the start reply.
