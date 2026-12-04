# A Docker container per child task: stage 2

Status 2026-12-02: **offline lifecycle wiring built, switched off; not live-ready.**
Stage 2a primitives now have a stage 2b adapter in `container_runner.py`, called by
`child_tasks.py` and exposed through `subagent_mcp.py`'s `isolation` argument.
**No live Docker/vendor run happened.** Every Docker test uses `tests/fixtures/fake-docker`.
The serialized full suite and independent reviewer remain required; see
[stage 2 handback](CONTAINER-STAGE2-HANDBACK.md) for evidence and explicit remaining scope.
Stage 3's network/provider relay and stage 4's Linux Stack integration are not built here.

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
| `vm_memory_mib`, `vm_cpus` | int in [1, 1048576], number in (0, 256] | the VM's size. Required when enabled |
| `vm_overhead_mib` | int in [0, 65536], 512 | the VM's own use |
| `egress_reserve_mib` | int in [0, 65536], 128 | held for the egress proxy (stage 3) |
| `cpu_overcommit` | number in (0, 8], 1.0 | |
| `max_containers` | int in [1, 241], absent or `null` | an extra cap on the count (241: one address each, `.10`–`.250`) |
| `queue_max_s` | number in (0, 21600], 3600 | the longest queue wait (6 h: the sub-orchestrator's cap) |
| `subnet` | private IPv4 /24, `10.77.0.0/24` | task addresses `.10`–`.250` |
| `host_alias` | host name, `host.docker.internal` | how a container names the host (Colima: `host.lima.internal`) |
| `requests` | `{key: {memory_mib, cpus}}`, `{}` | per-host overrides of `tables/container-requests.json` |

Budget: memory `vm_memory_mib − vm_overhead_mib − egress_reserve_mib`; CPUs `vm_cpus × cpu_overcommit − 0.25` (the
egress share). A block whose budget is ≤ 0 is invalid. `isolation_default` ∈ `host` \| `container`, default `host`; any
other value is a `HostError` for the whole host, like every other host field.

**Absent versus null.** A field left out takes its default (and `runtime`, `docker`, `vm_memory_mib`, `vm_cpus` may be
left out of a disabled block). An explicit `null` is a value: only `max_containers` accepts it (no count cap); `null`
anywhere else is invalid, enabled or not. Every number must be a finite JSON number of the right kind (no bool, NaN or
±Infinity) inside the range above.

**How the switch works.** The block never fails the host: an unknown key, a wrong type, an invalid null, a non-finite
or out-of-range number or a missing required field disables containers on that host only, with the fixed reason
`container_config_invalid` (`Host.container_error` names the field; no secrets are ever in it), also when the block
says `enabled: false`. `ContainerConfig` raises `HostError` for each of these itself; `Host` additionally turns an
unforeseen `TypeError`/`ValueError`/`ArithmeticError` from the block into the same reason, so host loading survives. No block, or `enabled: false`, gives `container_disabled`. `Host.default_isolation()`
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
- `docker_bin(block=None) -> str` — `CORTADOS_DOCKER_BIN`, else `block.docker`. Under unittest only
  `tests/fixtures/fake-docker` itself (resolved path), else `AssertionError("test isolation: ...")`.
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
  None` (None: cannot tell, never read as gone); `container_gone_check(block) -> container_gone(task_id) -> True |
  False | None` (True only when docker says `cortados-<id>` does not exist; the check the capacity ledger takes); `inspect(name, block) -> {running, exit_code, oom_killed, status} |
  None`; `terminate(name, grace, block) -> "stopped" | "killed" | "gone" | "error"` (stop, then kill if it still runs:
  `_stop_group` and `_recover` in part b); `list_by_label(label, block) -> [names]`;
  `prune(label, older_than_s, block, now=None) -> [removed names]` (the daily cleanup).
- `CAPABILITY = "isolation-container"` — part b adds it to the host capabilities and requires it of a remote start
  with `isolation: "container"`, as `STACK_CAPABILITY`.

### `container_capacity`

- `Request(memory_mib, cpus)`, `Budget(memory_mib, cpus, max_containers=None, subnet="10.77.0.0/24")`
- `load_requests(path=None) -> {key: Request}`; `request_for(host_or_block, key) -> Request` (host override, then the
  table; `container_request_unknown` otherwise); `budget_for(host_or_block) -> Budget`
`container_gone` below is always `isolation.container_gone_check(block)` in part b: `container_gone(task_id) -> True
| False | None`; only True (confirmed gone) frees a reservation. Left out, every answer is "unknown" and nothing is
reclaimed (fail-safe).

- `try_admit(root, task_id, request, budget, now=None, runner=None, alive=None, container_gone=None) ->
  Admitted(task_id, request, ip_index, ip) | Queued(task_id, position, enqueued_at) | Refused(reason, detail)` —
  `Refused(container_reclaim_pending)` when `task_id`'s own reservation is reclaim_pending (never admitted twice).
- `wait_admit(root, task_id, request, budget, max_s, poll=1.0, on_progress=None, clock=time.time, sleep=time.sleep,
  runner=None, alive=None, should_stop=None, container_gone=None) -> Admitted | Refused` — before **every** attempt it
  checks `should_stop()` (→ `queue_cancelled`) and then the deadline (→ `queue_timeout`, even when capacity has just
  freed); the ticket is withdrawn in both. Right after an admission it checks `should_stop()` once more: a cancel that
  raced the admission releases the new, never-launched reservation and answers `queue_cancelled`. Once it returns
  `Admitted` the caller owns the reservation (see the handoff below). `on_progress(Queued)` runs after every queued
  poll (part b refreshes `queued_s` in `meta.json` from it at its own pace).
- `release(root, task_id, container_gone=None, now=None) -> bool` — without `container_gone`: removes the reservation
  and ticket outright, **only** for a task whose container never started. With `container_gone`: removes it only when
  the container is confirmed gone; otherwise marks it reclaim_pending (kept, counted, address held) and returns False.
  Idempotent.
- `reclaim(root, container_gone, alive=None, now=None) -> {"reclaimed": [ids], "pending": [ids]}` — one reclaim pass
  without admitting (the daily prune, after removing containers).
- `snapshot(root, runner_state=None) -> {reservations, queue, used}` — read-only, for status and the live view. Each
  reservation carries `runner`: `live` (pid and start time match) | `unknown` (the pid exists but its identity cannot be
  proven: ps failed, or no start was recorded) | `gone`; `used` has `memory_mib`, `cpus`, `containers` and
  `reclaim_pending` (pending reservations are counted in the sums).
- `process_start(pid)`, `runner_state(pid, start) -> "live" | "unknown" | "gone"`, `runner_alive(pid, start)` (not
  gone), `this_runner()`.

`root` is the execution host's tasks root (`child_tasks.tasks_dir()`). The ledger is `<root>/container-capacity.json`
under the flock `<root>/container-capacity.lock` (both 0600); its rules are in the module docstring. The `runner`
recorded is the task's runner process (`(pid, ps lstart)`); part b calls `try_admit`/`wait_admit` **from the runner**.

### Ledger schema (version 2)

`{"version": 2, "seq": <int>, "reservations": {<task id>: {memory_mib, cpus, ip_index, runner_pid, runner_start,
since, reclaim_pending}}, "queue": [{task_id, seq, request: {memory_mib, cpus}, runner_pid, runner_start,
enqueued_at}]}`. `reclaim_pending` is `null` for a live reservation, else the time it was marked. Version 1 (part a
before fix round 1, never deployed) does not validate and refuses with `capacity_ledger_corrupt`.

### A dead runner's reservation (review B1, fix round 1)

A container is a separate process: it can outlive its runner. So a reservation whose runner is gone (no such pid, or
another start time) is **never** freed on that ground alone. The next lock holder marks it `reclaim_pending`; it stays
counted in the budget and keeps its address (its `--ip`, later its egress identity), so nothing can over-commit the VM
or reuse a live container's address. Every lock holder (each `try_admit`, `release`, `reclaim`) asks `container_gone`
about every pending reservation and frees one only on True. False (still there) and None (unknown: daemon down, any
docker error, a check that raises) keep it.

Who removes the container, so the check can turn True: **the dead runner's recovery** (part b's `_recover` of that task,
which terminates `cortados-<id>` by name) or **the daily prune** (`isolation.prune` by label, then `reclaim`). Each
removes by name; the next lock holder then reclaims. Until one of them succeeds the capacity stays held: a stuck
container is visible (`snapshot`'s `reclaim_pending`, `runner`) and costs queue time, never an over-commit.

### Intended part b sequence (runner side)

`require_enabled` → `version` → `image_pins_ok` → `request_for` + `budget_for` → `wait_admit(...,
should_stop=<cancel marker>, container_gone=container_gone_check(block))` (phase `queued`) → **check the cancel
marker again; if cancelled, `release(root, task_id)` (never started) and stop** → write the env file →
`Popen(run_command(...))` (the `max_s` deadline starts here) → on cancel/timeout `terminate(name, grace)` →
`inspect(name)` for `exit_code`/`oom_killed` → `release(root, task_id, container_gone=container_gone_check(block))`.

The release rule: **a runner releases unconditionally only when its container never started** (refused, timed out or
cancelled in the queue, or cancelled between admission and `Popen`, or `Popen` itself failed before docker created the
container — only if `exists` says False). Once `docker run` may have created the container, the runner releases only
with `container_gone`, i.e. only after the container is confirmed gone; a `finally` that releases without the check is
wrong. If the check cannot confirm, the reservation stays reclaim_pending and the recovery or the daily prune finishes
it.

## Fixed reasons

`isolation.REASONS`: `container_disabled`, `container_config_invalid`, `container_runtime_unavailable`,
`image_missing`, `image_pins_mismatch`, `resources_exceed_host`, `queue_timeout`, `queue_cancelled`,
`capacity_ledger_corrupt`, `container_request_unknown`, `mount_outside_root`, `env_name_refused`,
`env_value_refused`, `container_reclaim_pending`. The brief's nine are all there; the five extra ones
(`container_config_invalid`, `queue_cancelled`, `container_request_unknown`, `env_value_refused`, and from fix round 1
`container_reclaim_pending`: a task asking again for a reservation that awaits proof its container is gone) name cases
the nine did not cover.

## Tests never run a real docker

`tests/__init__.py` sets `CORTADOS_DOCKER_BIN` to `tests/fixtures/fake-docker` (set, not setdefault). While unittest is
loaded, `isolation.docker_bin` accepts only that file (an identity check on the resolved path: a symlink to the fake is
accepted, any other executable, in a temp dir or anywhere, is not) and raises `AssertionError` for an unset value or
anything else (`/usr/local/bin/docker`, a bare `docker`, a script in a temp dir): asserted in
`tests/test_isolation.py` (`DockerBinTests`). The fake records each argv to `$FAKE_DOCKER_LOG` and answers from
`$FAKE_DOCKER_STATE` (format in its docstring).

## Stage 2b adapter and boundaries

- `start_task(isolation="host"|"container")`, MCP schema and remote start carry the choice. Absent choice uses
  `Host.default_isolation()`; disabled/invalid container blocks still default to host. An explicit container request
  refuses before a runner is spawned if disabled, incompatible, over budget, runtime/pins unavailable, or the
  pre-provisioned `cortados-tasks` network is not internal with the configured single subnet. It never falls back.
- `task_admission.guard`, selectively adopted from `origin/feat-host-toggle-cap` at `9592ab74`, owns the one host
  session cap for BOTH launch kinds. Example limits: Air 8, Pro 2, Studio 1. No live config was edited.
  Queued container runners consume a session slot. The separate capacity ledger accounts only memory/CPU/IP.
- The runner prepares the workspace on the host, validates again, records the request/pins, waits FIFO, checks cancel
  again, filters env, writes the env file, and launches the image's `claude` (not the host executable).
  Its execution deadline begins at Docker Popen, after admission. Status exposes `queued` / `queued_s`.
- Cancel/timeout stop then kill by container NAME. CLI termination alone never proves container absence. Normal exit,
  failed Popen and runner recovery all release with a confirmed-gone check once a run was attempted.
  Unknown cleanup retains the memory/CPU/IP reservation, host session slot, settings, active workspace and raw logs.
  The runner leaves no terminal result; later status/recovery retries cleanup under `runner.lock`.
  `container-result.json` preserves timeout/cancel metadata for that recovery.
- `--container-init <taskdir> -- <argv>` forwards TERM/INT to the agent group and reaps adopted children.
  Only PID 1's init command is an ancestry marker; a claim env alone still cannot manufacture depth 0.
- Export carries `launch: container`, `isolation`, `harness: claude`, image pins, request and admitted IP index.
  Settings and env files are removed after confirmed cleanup. The daily archive command prunes stale labelled
  containers using the existing 14-day task retention, excluding live/unknown runner reservations, then reclaims.
- New fixed refusals: `container_incompatible` (chrome/connectors/delegate), `container_stack_unavailable`
  (stage 4 not built), `egress_unavailable` (network missing/unverified). Timeout records `container_timeout`.

### Explicit remaining scope / live blockers

This is NOT full PRD stage 2 acceptance or a deployment approval.

1. Stage 3 must provision the internal network and provider/egress relay; this adapter only verifies the network.
   Provider URLs/host loopback are not translated yet, so the Air's `127.0.0.1:8432` cannot serve a real container.
2. Stack container tasks fail closed pending stage 4. Native harnesses and connectors remain later stages.
3. Per-task provider credential (#195, docs/CONTAINER-CREDENTIALS.md): the runner mints one `task:model` credential
   per container task from the provider, writes it (never the owner token) into the mounted settings file, refuses the
   launch (`owner_token_exposed`) if any launch token is in the argv, env or task dir, and revokes it on every exit;
   `_recover` revokes for a dead runner. No GitHub/cloud credential is copied into the env file or settings env.
4. Docker `--rm` may remove inspect state before the runner reads it. OOM is classified when state is observable;
   robust OOM evidence across that race is unfinished (nonzero exit still fails, never becomes success).
5. Image UID 1000 versus the execution host's private 0700/0600 bind mounts, Linux hook execution, actual
   PID-namespace orphan termination, timing/RSS and the real watcher path still need the authorized owner pilot.
   Never weaken credential-file modes to make the live pilot pass.
6. No full suite or independent review has run in this preparation task. No runtime was installed/started or enabled.

## Settings handoff from stage 2a

- `ANTHROPIC_CUSTOM_HEADERS` is newline-separated and a docker env file cannot hold a newline
  (`env_value_refused`); the provider token (`ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_API_KEY`) is a refused name. Part b
  passes both the way host children already get them: the 0600 settings file in the mounted task dir. Since #195 the
  value there is the task's own credential, never the owner token.
- `isolation_default: "container"` on a host whose block is off silently means `host` (owner decision); part b may
  want to record that in the start reply.
