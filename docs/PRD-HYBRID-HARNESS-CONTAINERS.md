# PRD: hybrid harness and a Docker container per child task

Status: **PRD and staged build plan; nothing built.** Written 2026-12-01 by planner task `t20261201141541-a4b482bc`
from the owner's (Forest's) approval of 2026-12-01 of two linked features. Supersedes the runtime recommendation of
`docs/CONTAINER-PER-TASK-SCOPE.md` (branch `scope-t20261201124837-f21b35e5`, which chose Apple `container`): **the
owner chose Docker**, so one set of images runs on the Macs and on his home Windows/Linux PC. Everything else that scope
document established (how a child runs today, the task sample, the mounts, the push rule) is reused here and cited as
"scope §n". Issues: #138 (sandbox every child), #40 (containment limit, closed), #37 (cursor lane parked, closed), #161
(Stack push), #144 / #78 (stateless vendor lanes), #133 (Stack stage 1).

Reader's map: §1 problem · §2 goals and non-goals · §3 user-visible behaviour · §4 design (containers) · §5 design
(native harnesses and the per-turn tool rule) · §6 security model · §7 staged build plan · §8 pilot on the Air ·
§9 risks · §10 `[ESCALATE]` · §11 sources.

---

## 1. Problem

1. **No OS-owned boundary around a child task.** A child that `exec`s with an empty environment, its own session and
   `cwd=/` survives every userspace cleanup (kill-by-pgid, workspace sweep); the Stack's hooks stop shell commands but
   cannot contain interpreters, archives or computed commands (#138's nine corpus gaps). Today's boundary is a set of
   conventions (env stripping, boundary hook, Seatbelt for the vendor lanes), not ownership of the process tree, the
   filesystem view or the network.
2. **The vendor harnesses are unusable for real work.** Codex CLI, cursor-agent and Antigravity (`agy`) each have a
   complete agent loop with their own tools, billed to subscriptions the owner already pays for. The router can use
   them only as *text-only models behind Claude Code's tools* (the stateless lanes, `docs/STATELESS-VENDOR-LANES.md`),
   because their own tools cannot be governed by our hooks (#37: cursor-agent cannot deny glob/grep). Whole tasks
   therefore all run in Claude Code, which concentrates load on the Claude and Codex pools and leaves the Cursor and
   Antigravity windows under-used (the routing table's "use it or lose it" rule has nothing to send them).
3. **The stateless lanes are offered turns they are bad at.** A stateless vendor turn renders the whole conversation and
   a tool catalogue into one prompt and parses one JSON reply. For Claude Code's main loop (15–40 tools, a tool loop in
   flight) the reply-format failure and re-route rate is high and every re-route costs a cloud turn with the full
   history. The lanes are good at tool-less or near-tool-less turns (titles, summaries, classifiers, subagents with a
   two-tool catalogue) and bad at multi-step tool turns.

One mechanism answers all three: **a container per child task.** It is the OS-owned boundary (1); it is the only place
a native harness may run, since inside it the harness's own tools can do no harm the container does not bound (2); and
with whole tasks available as the home for multi-step work, the per-turn lanes can be narrowed to the turns they fit (3).

## 2. Goals and non-goals

### Goals

- G1 Every routed child task can run inside a Docker container with: only the task's own paths mounted, at identical
  absolute paths; an egress allow-list (provider, GitHub, the harness's vendor endpoints); a memory and CPU cap;
  cancel, timeout and recovery by container name. Default per host, opt-in per task first.
- G2 `start_task(harness: "claude" | "codex" | "cursor" | "agy" | "auto")`: a whole task in a vendor's native harness,
  **only inside a container**, with the Stack's acceptance checked by the runner after the agent ends (pass → push by
  the #161 rules; fail → held), steering refused honestly, usage accounted to the vendor's pool, the harness's transcript
  kept with the task.
- G3 Routing per task: S1 scores the task once; the cheapest capable harness+model for the band wins (same scarcity
  ordering as `route-options`), subject to an eligibility rule that names which tasks may leave Claude Code.
- G4 Per-turn rule: the Cursor and Antigravity stateless lanes take only turns with no tools or very few tools; a tool
  loop in flight never moves to them automatically. Pins stay the client's choice.
- G5 One `docker` CLI contract, pinned images and pinned vendor CLI versions, so the Air, the Studio and the owner's PC
  run the same thing; every runtime call in one module with a fake for tests (as `claude` and `launchctl` are faked).
- G6 Nothing silent: no fallback from container to host, no fallback from a refused harness to another, every refusal a
  fixed reason in the task's events and export.

### Non-goals (stage 1 of this PRD)

- Containers for `chrome: true`, `connectors`, sub-orchestrators (`delegate: true`) or a `cwd` outside the task root:
  they stay on the host (scope §3, §7.7) and keep today's controls. Their *workers* may be containers.
- Changing the provider's per-turn routing between Claude and Codex inside Claude Code (`bridge.py`, `codex_bridge.py`),
  the hard rules in `core.resolve`, the Seatbelt profiles of the stateless lanes, the router-side push, S1's model.
- Turning a per-turn request into a whole task: the provider never does this; the orchestrator (the owner's session or a
  sub-orchestrator) decides to call `start_task`.
- Steering a native harness mid-run (no hook point exists; §5.6 says what happens instead).
- A registry: images are built on each host from pinned Dockerfiles; no GHCR credentials.
- Running containers on the Pro or the PC in this PRD's stages: the design covers them (§4.1), the pilot does not.
- Lifting `ceiling_tokens.antigravity` from 0 (owner decision outside this PRD): `agy` runs by pin only until then.

## 3. User-visible behaviour

### 3.1 `start_task` (cortados-route MCP, `subagent_mcp.py`; `child_tasks._start_task`)

| New field | Values | Rules |
|---|---|---|
| `isolation` | `"container"` \| `"host"`; default: the execution host's `isolation_default` (`"host"` until stage 8) | `container` refused with a fixed reason when the host has no `container` block, when `chrome`, `connectors` or `delegate` is set, when `cwd` lies outside `<root>/active`, when the runtime is down or the image's pins mismatch. **Never a fallback to the host.** |
| `harness` | `"claude"` (default) \| `"codex"` \| `"cursor"` \| `"agy"` \| `"auto"` | Anything but `claude` **forces** `isolation: "container"` (an explicit `isolation: "host"` is refused). Each native harness must be enabled in `~/.config/cortados/harnesses.json` (fail-closed, like `vendor-lanes.json`): `pins: true` lets a task name it; `auto: true` lets `"auto"` choose it. `auto` is refused for a task that fails the eligibility rule (§5.8) and names the first failing criterion. |

Interaction with existing fields: `orchestrator` pins the model *of the chosen harness* (a Codex model id for `codex`, a
cursor-lane id for `cursor`, an agy machine id for `agy`; `"cortados"` lets S1 pick); `permission_mode` must be unset or
`auto` for a native harness (the container is the permission boundary; the harnesses have no classifier; `plan` →
refused); `allowed_tools` refused for native harnesses (no tool filter exists there); `review_of` / `exclude_models`
work (excluded models are removed from the candidates; a pin naming one is refused as today); `profile/playbook/role`
work with the post-hoc gate (§5.5) for roles in `stack.HARNESS_ROLES` = worker, reviewer, scout, planner; others
refused; `acceptance` is **required** with a profile on a native harness (no stop gate can ask for it later);
`local` refused (a native harness is cloud by definition); `steer_task` refused for native harnesses (§5.6).

The reply gains `isolation`, `harness`, `harness_model` (the decided model), `queued` (true when the task waits for a
slot) and keeps `watch_command`.

### 3.2 Configuration (owner-edited files; this repo ships examples only)

`~/.config/cortados/exec-hosts.json`, per host:

```json
"container": {"runtime": "docker-desktop", "docker": "/usr/local/bin/docker",
              "memory": "1280m", "cpus": 2, "slots": 4, "vm_memory": "6g",
              "subnet": "10.77.0.0/24", "host_alias": "host.docker.internal"},
"isolation_default": "host"
```

`runtime` ∈ `docker-desktop | colima | engine | engine-wsl2` (labels for the heartbeat and the install runbook; the
CLI contract is the same). `~/.config/cortados/harnesses.json`:

```json
{"codex":  {"pins": true,  "auto": false, "cred_dir": "/Users/4list/.config/cortados/harness-cred/codex"},
 "cursor": {"pins": false, "auto": false},
 "agy":    {"pins": false, "auto": false}}
```

Unknown keys, wrong types, a `cred_dir` that is not an absolute 0700 directory owned by the user → that harness off,
reason recorded (`harness_config.state()` exposes switches and fixed reasons, never paths).

### 3.3 Task states, views, export

- New phase `queued` (waiting for a slot) before `running`; `task_status`, `list_tasks`, the Office and the live view
  show it with `queue_position` and `queued_s`. The `max_s` deadline starts when the container starts.
- `meta.json` / events / `task-runs.jsonl`: `launch: "container"`, `isolation`, `harness`, `harness_version`,
  `harness_model`, `container: {image_pins, memory, cpus, exit_code, oom_killed, queued_s, egress_refused}`,
  `acceptance: {mode: "stop-gate" | "post-hoc", verdict, head}`.
- Live heartbeat host card: runtime up/down, running containers, VM memory in use, image pins present.
- Dashboard Tasks tab: harness and launch columns (metadata only, as everything there).

### 3.4 Scripts (owner-run)

- `scripts/container_image.sh build|verify [base|codex|cursor|agy]`: builds the pinned images on this host, labels
  them with the pin hash, verifies the label matches `tables/container-images.json`.
- `scripts/harness_login.sh codex|cursor|agy`: one-time vendor login inside a throwaway container into the harness's
  `cred_dir` (device-code or browser flow; the browser runs on the Pro). Prints what was stored (file names only).
- `scripts/container_spike.sh` (stage 1 only) and `scripts/container_trial_report.py` (stage 8).

## 4. Design: the container (feature 2)

### 4.1 Runtime per OS

The router talks to **one thing: the `docker` CLI** (`docker version --format '{{.Server.Version}}'` checked against a
supported major at start; every call in `cortados_router/isolation.py`). What provides the daemon differs per host.

| Host / OS | Choice | Why | Rejected |
|---|---|---|---|
| **Air** (macOS 26, no Homebrew, `gui: true`, always on) — the pilot | **Docker Desktop** (signed `.dmg`, Apple Virtualization framework + virtiofs; VM memory fixed in Settings → Resources; auto-update **off**; start at login on). Licence: free for personal use and for small businesses (< 250 employees **and** < US$10M revenue); the owner is an individual ([ESCALATE] 1 records the posture). Needs no Homebrew; the daemon runs in the login session the Air already has; `docker` from an ssh session works through `~/.docker/run/docker.sock` while the app runs. `host.docker.internal` built in. | OrbStack: US$8/user/month for commercial use, otherwise equivalent; Colima: needs Homebrew (absent) or hand-installed Lima + Colima + docker CLI binaries, a headless user launchd job — the right choice where no GUI session exists. |
| **Studio** (macOS 27, Homebrew present, `gui: false`) | **Colima** (MIT; Lima `vz` driver + virtiofs; `colima start --cpu 2 --memory 4 --vm-type vz --mount-type virtiofs`; `brew services` keeps it up; docker CLI from Homebrew). No GUI app needed. | Docker Desktop wants a desktop session. |
| **Pro** (owner's laptop) | none in this PRD (`isolation_default: host`, zero tasks today) | — | — |
| **Linux PC** | **Docker Engine** from Docker's apt repository (Apache-2.0), **rootless** mode (container root ≠ host root; bind-mounted files stay the user's). `--add-host host.docker.internal:host-gateway` on the egress container. | Podman: a second CLI contract to keep. |
| **Windows PC** (Strata node) | The exec host **is the WSL2 Ubuntu distro** (the host-side code is POSIX: `fcntl`, `ps`, `flock`); Docker Engine inside WSL2 as on Linux. Paths are the distro's (`/home/<user>/CortadOS/...`), so identical-path mounts hold. | Docker Desktop for Windows: works (personal licence) but adds a GUI daemon the node policy must also manage; not needed. |

Shared kernel is accepted (owner's choice) and compensated in §6: no privileged containers, `--cap-drop ALL`,
`no-new-privileges`, Docker's default seccomp, non-root user, read-only rootfs, pids limit, memory cap.

Memory model (ENG-10, every limit has a reason): the VM's memory is a fixed reservation on the host; containers inside
it cost RSS plus their cgroup cap at worst. Air: VM **6 GiB / 4 vCPU** (the Air has 16 GiB; ~9 GiB are the provider,
bot gateway, desktop and today's host children, which move into the VM as they become containers; 1 GiB margin for
macOS). **4 slots × 1280 MiB** hard cap (measured Claude Code RSS 250–340 MiB; `git`, Node hooks and this repo's
`unittest` need headroom; an OOM-kill is a task failure `oom`, never a host problem). Studio: VM **4 GiB / 2 vCPU, 2
slots** (its RAM is for S1 and models). All numbers are configuration; the pilot (§8) settles them.

### 4.2 Images (`integrations/container/`)

| Image | Contents | Used by |
|---|---|---|
| `cortados-task` | `debian:12-slim`; Claude Code from Anthropic's signed apt repo, **pinned to the host's version** (2.1.333 today); Node 22 at `/opt/cortados/node` (pinned tarball + sha256, by `TARGETARCH`); `python3` (Debian 3.11, stdlib only); `git` ≥ 2.39; `ripgrep`; `ca-certificates`; `gh` (only useful with [ESCALATE] 2); unprivileged user `cortados` (uid 1000); **no entrypoint script with privileges**: PID 1 is the router's own init (§4.6). | Claude Code tasks; the egress proxy container; the post-hoc gate container |
| `cortados-harness-codex` | `cortados-task` + `@openai/codex` pinned (0.163.0, the version `codex_bridge.SUPPORTED_CLI_VERSIONS` already pins) | `harness: codex` |
| `cortados-harness-cursor` | `cortados-task` + cursor-agent pinned (2026.11.22-e9042b2 today) by its installer's version + the artifact's sha256 recorded in the table on first build | `harness: cursor` |
| `cortados-harness-agy` | `cortados-task` + agy pinned (1.5.20; Linux glibc ≥ 2.28 is satisfied by Debian 12); its self-updater disabled by config and by the read-only rootfs | `harness: agy` |

Pins live in `tables/container-images.json` (one entry per image: base, package versions, artifact sha256s). The build
script labels each image `cortados.pins=<sha256 of its table entry>`; **the runner computes the same hash and refuses to
launch when the local image's label differs** (fail closed: the host runs exactly what the repo pins). Updates are a PR
that bumps the table (reviewed like any change), then `container_image.sh build` on each host (owner or the daily job).
Both architectures (arm64 Macs, amd64 PC) build from the same Dockerfiles. Image provenance: Debian's and Anthropic's
signed repositories, npm's registry for Codex, the vendors' installers for cursor-agent and agy — all downloaded at build
time only, with checksums pinned after the first build.

### 4.3 Mounts (identical paths inside and outside; nothing else)

| Mount | Claude Code task | Native harness task | Mode | Why |
|---|---|---|---|---|
| `<taskdir>` (`~/.config/cortados/tasks/<id>`) | yes | **no** (only `<taskdir>/home` and `<taskdir>/ctl`) | rw (`ctl` ro) | settings, steer files, `cstack/state`, logs; a native harness needs none of them and must not see `prompt.txt`'s neighbours |
| `<taskdir>/home` = `HOME` | yes | yes | rw | `~/.claude`, `~/.codex`, `~/.cursor`, `~/.gemini`: transcripts and the copied login stay with the task (scope [ESCALATE] 10, recommended there and here) |
| `<root>/active/<id>` | yes | yes | rw | the workspace (`cwd`) |
| `<root>/repos/<name>` | yes (repo tasks) | yes (repo tasks) | **rw** | the worktree's `.git` file points into the clone and commits write objects there. Stage 1 keeps the shared clone and every workspace invariant (worktree registry, branch exclusivity, settle, recovery refs, `push_task_branch`) unchanged; this is the same exposure a host task has today. §9 R6 revisits the standalone-clone-with-alternates idea after the trial. |
| `<router>` | yes | no | ro | hook scripts, `subagent_mcp.py`, the init |
| `<pack_home>` | yes (Stack tasks) | no | ro | Stack hooks and briefs |
| `<cred_dir>` of the harness | no | yes, at `/cred` | ro | the staged login (§5.4) |
| `/tmp`, `/run` | yes | yes | tmpfs | scratch; rootfs is read-only |

Docker Desktop's file sharing must include `/Users/<owner>` (default). Node for the Stack: `CSTACK_NODE` (and
`PACK_NODE`) are set to `/opt/cortados/node/bin/node` for container tasks (`stack.container_env`); if `stack.materialize`
turns out to hard-code the host node path into hook commands, the Linux node directory is bind-mounted ro over that path
instead (scope §7.3's trick) — the stage 4 builder reads `materialize` and picks; both keep `cstack/` files unchanged.

### 4.4 Network: an internal network and a router-owned egress proxy

Docker has no per-container egress policy; the boundary is built from three parts the agent cannot touch:

1. `docker network create --internal --subnet 10.77.0.0/24 cortados-tasks`: **no route out**. Task containers attach
   only here, each at a **static IP by slot** (`10.77.0.(10+slot)`, `--ip`), so the proxy knows which task is talking
   before the container starts. (10.77/24 is a private range unlikely to clash with the tailnet's 100.64/10 or a home
   LAN's 192.168/16; configurable.)
2. `cortados-egress`: one container per host from the `cortados-task` image, attached to `cortados-tasks` (at
   `10.77.0.2`) **and** to the default bridge, running `python3 -B <router>/cortados_router/egress_proxy.py` (stdlib
   `http.server` + threads): HTTP `CONNECT host:443` for an allow-listed host (TLS stays end-to-end; the proxy sees the
   CONNECT target only), and a plain-HTTP relay of `http://cortados-egress:8432/...` to the host's provider
   (`host.docker.internal:8432` on the Air; the host's `provider_url` elsewhere, TLS to the Air). The allow-list per
   **profile** is `tables/egress-allowlist.json` (`claude`: provider + `github.com`, `api.github.com`,
   `codeload.github.com`, `objects.githubusercontent.com`, `raw.githubusercontent.com`; `codex`, `cursor`, `agy`: the
   `claude` list plus that vendor's endpoints, **learned in the stage 1 spike and pinned**, §8). The runner writes
   `<egress state>/clients/10.77.0.<n>.json = {task_id, profile}` under the slot lock before `docker run` and removes it
   at the end; the proxy reads it per request (mtime cache); an unknown client IP is refused. Refusals are logged as
   `(task_id, host, port)` — hostnames only, never URLs or bodies — and counted into the task's export.
3. The task's environment: `HTTPS_PROXY=HTTP_PROXY=http://cortados-egress:3128`, `NO_PROXY=cortados-egress`,
   `ANTHROPIC_BASE_URL=http://cortados-egress:8432`, and Claude Code's quiet switches (`DISABLE_AUTOUPDATER=1`,
   `DISABLE_TELEMETRY=1`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`). The internal network's embedded DNS resolves
   container names only; external names do not resolve, so even a client that ignores the proxy variables gets nothing.

The boundary hook keeps working (it POSTs to `ANTHROPIC_BASE_URL/v1/cortados/boundary/check`, relayed like every
provider call). The proxy holds no credential; the provider token travels in the client's own headers over the internal
network (the same trust level as today's loopback). A `--learn` mode (allow all, log all) exists for the spike script
only; `isolation.py` refuses to start an egress container with it.

### 4.5 Launch, lifecycle, cancel, recovery, settle (`isolation.py` + `child_tasks.py`)

`cortados_router/isolation.py` (stdlib; the `docker` binary path from the host's block; a **fake `docker`** in tests):
`ensure_network()`, `ensure_egress()` (start or verify the proxy, under `<egress state>/egress.lock`), `image_pins_ok(image)`,
`run_argv(spec) -> list`, `stop(name, grace)`, `kill(name)`, `exists(name)`, `inspect(name)` (running, exit code,
`OOMKilled`), `prune(label, older_than)`, `version()`.

The runner's one `Popen` (scope §2: `child_tasks._run`) becomes, for `isolation == "container"`:

```
docker run --rm --name cortados-<id> --label cortados.task=<id> --label cortados.harness=<h>
  --network cortados-tasks --ip 10.77.0.<10+slot>
  --memory 1280m --memory-swap 1280m --cpus 2 --pids-limit 512
  --cap-drop ALL --security-opt no-new-privileges --read-only --tmpfs /tmp:rw,size=1g --tmpfs /run
  --user 1000:1000 --workdir <cwd>
  -v <taskdir>:<taskdir> -v <ws>:<ws> [-v <repos/name>:<repos/name>] -v <router>:<router>:ro [-v <pack>:<pack>:ro]
  --env-file <taskdir>/session-container-env   (0600; an ALLOWLIST built by child_env-style rules, never the runner's inherited environment)
  <image> python3 -B <router>/cortados_router/child_tasks.py --container-init <taskdir> -- <the same claude argv tail, argv[0] = the image's claude>
```

with the same `stdin=prompt.txt`, `stdout=stdout.log`, `stderr=stderr.log` as today (the docker CLI streams them).
`child.json` records the container name beside the CLI's pgid. The loop (poll, steering deliveries, cancel marker,
deadline) is unchanged; `_stop_group` becomes `docker stop --time <grace>` → `docker kill` → then the CLI's group as
today. `_recover` (dead runner) calls `exists()`/`kill()` by name. `_child_group_alive` (settle's `writers_alive`) asks
`inspect().running`. Settle, recovery refs, `_stack_push`, the run export and `index.jsonl` are unchanged: they run on
the host after the container is gone. The daily cleanup prunes `cortados.task` containers older than the task cap and
`clients/*.json` files whose task has ended. `capabilities` gains `isolation-container`; `--remote start` carries
`isolation`/`harness`; the requester checks the capability before sending (as for `stack`).

### 4.6 PID 1 inside the container: `child_tasks.py --container-init`

Why not `tini`: `caller_identity()` finds the nearest runner's `meta.json` through the caller's **process ancestry**
(`ps`), never an env var (`docs/NESTED-TASKS.md`). Inside a container the host runner is not an ancestor, so
`route_task` from a Claude Code child would be refused. The container's PID 1 is therefore router-owned:
`--container-init <taskdir>` (a) reaps zombies and forwards SIGTERM/SIGINT to the agent's process group, (b) is the
ancestry marker `caller_identity` recognises (kind `container-init`, argv names the task dir whose `meta.json` it reads
— inside the container only our processes exist, and nothing can become PID 1 after start), (c) runs the agent as its
child with the given argv. `check_depth` is unchanged: a depth-1 plain child's `start_task` stays refused, its
`route_task` allowed; a sub-orchestrator never runs in a container in stage 1 (§2).

### 4.7 Capacity and queueing

Per host `slots` lock files `<root>/container-slots/<n>.lock` (flock, as the chrome lock). `_prepare` on the execution
host tries each slot non-blocking; none free → phase `queued` (event `queued`, `queue_position`), re-tried every 5 s,
`queued_s` refreshed in `meta.json` every 60 s so the watch's change detector sees life; the stall timer does not run
while queued; a queue wait over `queue_max_s` (default 3600 s: longer and a sub-orchestrator's own 6 h cap is eaten by
waiting) fails the task `queue_timeout`. The `max_s` deadline starts at `docker run`. **At the cap the task waits; it is
never run on the host instead** (scope [ESCALATE] 3, recommended: queue).

### 4.8 Stack inside a Claude Code container

Hooks run in the container on the image's Linux Node 22 and Python 3; `CSTACK_*` env is unchanged except `CSTACK_NODE`;
acceptance commands run in the container; `cstack/state/acceptance.json` lands in the mounted task dir and `_stack_push`
reads it on the host exactly as now. `stack.json` gains `pack_node_linux` (or the mount trick, §4.3). The existing fact
that a worker can write its own task dir (and so its acceptance record) is unchanged by containers and noted in §6.

## 5. Design: native harnesses and the per-turn rule (feature 1)

### 5.1 The harness contract (`cortados_router/harness.py`)

One module, one class per harness, no vendor code imported into the runner's loop:

```
class Harness:
    name, image, profile (egress allow-list key), lane (scarcity pool: codex | cursor | antigravity)
    version_argv()                 -> argv printing the CLI version (recorded as harness_version at start)
    argv(model, cwd, max_s)        -> the agent command (prompt on stdin: prompt.txt as today)
    env()                          -> the ALLOWLIST of variables the CLI gets (HOME, PATH, proxy vars, vendor-specific
                                      flags that disable update checks / telemetry); API-key variables are REFUSED by name
    credential_files()             -> relative paths under HOME the staged login provides (copied from /cred by the init,
                                      deleted by the runner at the end); their contents' fingerprints join the redactor
    parse_event(line) -> Event|None  normalized: text | tool_use(name) | usage(input, output, cache_read, cache_write) | model | error(kind)
    final_message(home, stdout)    -> the last assistant message, or None
    refusal_patterns()             -> fixed patterns for not-signed-in / rate-limited / model-unavailable (stderr or a non-JSON stdout)
    steerable = False
```

| | `codex` | `cursor` | `agy` |
|---|---|---|---|
| Agent command | `codex exec --json -C <cwd> -m <model> --skip-git-repo-check --output-last-message <HOME>/last.md -` (prompt on stdin); sandbox flag decided by the spike: `--sandbox workspace-write` where Landlock/seccomp work under Docker, else `--sandbox danger-full-access` (the container is the boundary; Codex's own sandbox is defence in depth, never the boundary); approvals are off in `exec` by construction | `cursor-agent -p --output-format stream-json --force --trust --sandbox disabled --model <model> "<prompt>"` (its Seatbelt sandbox does not exist on Linux; `--force` lets it edit without a prompt; the stateless lane's spike verified `-p`, `--output-format`, `--trust`, `--sandbox disabled`) | `agy -p "<prompt>" --output-format stream-json --model <model> --mode auto --print-timeout <max_s>s --settings '{"plugins":{"swarm":{"enabled":false}}}'` (swarm off: no fan-out; `--mode auto` lets it edit; never `--remote-agent`, `acp`, `mcp`) |
| Login files (under HOME) | `.codex/auth.json` (ChatGPT login; `codex login --device-auth` in `harness_login.sh`) | `.cursor/auth.json` (+ `cli-config.json` with `authInfo`) | `.gemini/` credential files: **names verified in the stage 6 spike** (on macOS the login is in the Keychain; Linux storage must be read from a Linux login) |
| Usage event | `turn.completed`: `input_tokens`, `cached_input_tokens`, `output_tokens`, `reasoning_output_tokens` | final `result` object: `usage.inputTokens/outputTokens/cacheReadTokens/cacheWriteTokens` (observed 2026-11-30) | final object: `usage.input_tokens/output_tokens/thinking_tokens/cache_read_tokens` (observed 2026-11-30) |
| Transcript kept | `~/.codex/sessions/**.jsonl` in the task's HOME + redacted `stdout.log` (the `--json` event stream) | `~/.cursor/chats/<id>/` + redacted `stdout.log` | `~/.gemini/antigravity-cli/conversations/` + redacted `stdout.log` |
| Refused by env | `CODEX_API_KEY`, `OPENAI_API_KEY`, `OPENAI_BASE_URL` (would bill an API account, not the subscription scarcity meters) | `CURSOR_API_KEY`, `--api-key`, `-e/--endpoint` | `GEMINI_API_KEY`, `GOOGLE_API_KEY` |

The event parsers never persist vendor text beyond `stdout.log` (redacted per line as Claude's stream is today; a line
that cannot be redacted structurally is replaced by the existing placeholder event).

### 5.2 Routing at start (per task, once)

The execution host asks the provider (one new owner-token endpoint, so S1 access and router.db writes stay in the one
process that owns them, `router_db.py`'s rule): `POST /v1/cortados/harness-decision` with `{task_text (redacted),
harness, pin, exclude_models, stack_role, flags}` → `{harness, lane, model, band, route_id, decision}`. Inside:

1. S1 scores the task text through the same path `core.py decide` uses (band, difficulty terms, `outward`).
2. Candidates: for a **named** harness, the models of its lane that clear the band's reference (the `route-options`
   logic: cached readings only, never a vendor CLI probe at start), minus `exclude_models`; a `pin` must be one of them
   (else `model-unavailable`, refused at start). For `harness: "auto"`: the `claude` harness (Claude Code; its per-turn
   routing decides the models later, so its candidate is the band's cheapest Claude/Codex pair) plus each native harness
   with `auto: true` that passes §5.8; the cheapest capable pair by the same scarcity ordering wins. `agy` never wins
   `auto` while `ceiling_tokens.antigravity` is 0 (core's fit gate, unchanged).
3. The decision is logged as a `routes` row: `turn_id = <task_id>`, `client = harness:<name>`, model, band, S1 reason,
   `office_*` from the start's origin, so the dashboard, `tasks.py`, scarcity v2's shadow and the unit-cost learner see
   it exactly as a routed turn. At the end the runner posts `POST /v1/cortados/harness-usage {route_id, usage}` →
   `core.log_tokens` (cached input → `tok_cache_read`). Pool-level truth stays the PTY probes (`scarcity.py`): the
   vendor's own `/status`, `/usage` numbers include whatever a native run spent, so `used_pct`, pace and allowance need
   nothing new. A rate-limit refusal observed by the harness is reported to the same endpoint as `refused`, which
   `scarcity` records as it records a lane refusal today (scarcity 1.0 for the window).

### 5.3 The launch for a native harness

`docker run` as §4.5 with the harness image, `--network cortados-tasks` + slot IP, HOME = `<taskdir>/home`, mounts per
§4.3 (no task dir, no router, no pack), `--container-init` present in the image's `/opt/cortados/init.py` (a copy of the
init installed at image build, since the router checkout is not mounted) with `--cred /cred` → it copies
`credential_files()` from `/cred` into HOME (0600), then execs the harness argv with the prompt on stdin. The prompt is
`prompt.txt` as today, with the Stack brief prepended as text for Stack tasks (§5.5). Claude Code's directives
(`CHILD_DIRECTIVE`) are not used; a short `HARNESS_DIRECTIVE` states the facts the harness lacks: no steering will
arrive, commit your work on the current branch, the acceptance command that will be run after you end, the owned paths.

### 5.4 Credentials inside the container, and how they are protected

- **What**: the vendor's own subscription login, as files, staged once by the owner per vendor into
  `~/.config/cortados/harness-cred/<vendor>/` (0700) by `scripts/harness_login.sh`, which runs the CLI's login inside a
  throwaway container (device-code or browser flow; Linux file-based storage — the Keychain problem of
  `docs/STATELESS-VENDOR-LANES.md` finding 1 does not exist in a Linux container).
- **Why not API keys or device tokens**: an API key bills an API account the router does not meter; the subscription is
  what scarcity reads. Device tokens are what the login files hold. Nothing else exists.
- **How they reach the task**: `cred_dir` mounted **read-only** at `/cred`; the init copies the named files into the
  task's HOME (so the CLI may refresh its access token in its own copy); the runner **deletes** those files from the
  task's HOME when the container has ended, before export and settle; their fingerprints are in the redactor so a log
  line that carried them is masked. **No write-back** to `cred_dir` in stage 1: a rotated refresh token is lost at the
  end of the task, the staged login stays as the owner left it; the pilot measures how long a staged login lasts. If
  expiry shows up as `not-signed-in` failures, stage 6 adds a compare-and-swap write-back (write only if `cred_dir`'s
  file is byte-identical to what was copied in) — not before the data says it is needed.
- **Exposure**: the agent can read its own copy. It can send it only to allow-listed hosts: its own vendor (which issued
  it), GitHub (read-only token or none: no write surface), the provider (ours). The host's Keychain, the owner's
  `~/.codex`/`~/.cursor`/`~/.gemini`, the provider's config dir and other tasks' directories are not mounted.
- **The provider token**: as today (env + 0600 settings file), relayed by the proxy.
- **GitHub**: [ESCALATE] 2. Recommended: a fine-grained PAT, read-only (Contents, Issues, Metadata) on the three repos,
  file `~/.config/cortados/github-readonly-token` (0600) on the host, injected as `GH_TOKEN` through the env allow-list.
  Without it `gh`-based acceptance commands (`scripts/tracker_check.py` runs `gh issue list`) are BLOCKED in containers.
  The push credential never enters a container (`_PushSandbox`, router side, unchanged).

### 5.5 The post-hoc Stack gate (`stack.post_hoc_gate`)

For a Stack task on a native harness the stop gate cannot run (no hooks). After the container has ended, on the host,
the runner:

1. Requires a clean tree in the workspace (`git status --porcelain` empty); otherwise verdict `FAIL:uncommitted` (the
   tested commit must be the pushed commit; #161's `head` rule).
2. **Owned-paths audit**: `git diff --name-only <base>..HEAD` ⊆ `owned_paths` and ∩ `acceptance_paths` = ∅, where
   `<base>` is the branch tip recorded at start (`workspace.json`); a violation is `FAIL:owned_paths` naming the paths.
   This replaces the `protect-verifier-specs` hook's in-loop refusal with an after-the-fact refusal of the whole result.
3. Runs the task's `acceptance` command **in a fresh container** (`cortados-task` image, workspace mounted rw, `--network
   none`, no credentials, no task dir, `--memory/--cpus` as the task, timeout `acceptance_max_s` default 1200 s), then
   the profile's required commands (overlay `lint`, `typecheck`, `full_suite`) the same way — the worker's code never
   runs on the host. Exit 0 all → PASS.
4. Writes `cstack/state/acceptance.json` in the stop gate's shape (`verdict`, `head` = the tested commit + tree,
   `mode: "post-hoc"`), so `_stack_push` and `read_acceptance` are unchanged: PASS → push by the #161 rules → archive;
   anything else → held with the reason in `workspace.json` and the export.

A native-harness Stack task gets the brief the SessionStart hook would have printed, obtained by running that hook's
command once on the host before launch and prepended to the prompt; `cstack/bundle.json` and `task.json` are written
by `stack.materialize` as today (for the record and the gate), unseen by the harness.

### 5.6 Steering, cancel, watch, export per harness

| | `claude` (host or container) | `codex` / `cursor` / `agy` |
|---|---|---|
| `steer_task` | unchanged: PostToolUse hook reads `steer.jsonl` in the mounted task dir, delivered at the next tool boundary | **refused** with `harness_no_steer` ("this task runs in the <h> harness, which has no hook point; cancel and restart with the note in the task"); `meta.steer = false`; nothing is queued. [ESCALATE] 6 records the alternative (one follow-up `resume` turn after the run). |
| `cancel_task` | marker + SIGTERM to the runner → `docker stop --time <grace>` → `docker kill` | same |
| timeout | `max_s` from container start → same stop path; `timed_out` in result | same; agy also gets `--print-timeout` so it ends itself first |
| `watch` | unchanged (task files, `last_output_at` from `stdout.log` growth); `queued` is a visible phase | same |
| export | `launch: container`, `isolation`, `container{}`; harness `claude` | plus `harness`, `harness_version`, `harness_model`, `usage`, `acceptance{mode: post-hoc, verdict}`, `egress_refused` |
| Office / live | `launch` and `harness` labels on the room | same |

### 5.7 Failure modes (fixed reasons; every one an event and an export field)

| Reason | When | Effect |
|---|---|---|
| `container_runtime_unavailable` | `docker version` fails or the daemon is down | start refused; **never** a host run |
| `image_pins_mismatch` / `image_missing` | label ≠ table hash / no image | start refused, naming `container_image.sh build` |
| `egress_unavailable` | the proxy container cannot be started or is unhealthy | start refused |
| `queue_timeout` | no slot within `queue_max_s` | task failed |
| `oom` | `inspect().OOMKilled` | task failed; memory cap named |
| `harness_disabled` / `harness_not_eligible:<criterion>` | switch off / `auto` criterion failed | start refused |
| `harness_auth` | refusal pattern not-signed-in (stderr or non-JSON stdout) within the first turn | task failed fast; live view flags `<vendor> login expired`; owner re-runs `harness_login.sh` |
| `model-unavailable`, `rate-limited`, `vendor-error`, `too-large` | the lane's existing fixed kinds, from the event stream | task failed; `rate-limited` also reported to scarcity |
| `harness_exit:<code>` | non-zero exit without a classified reason | task failed; redacted stderr tail |
| `FAIL:uncommitted`, `FAIL:owned_paths`, `FAIL:acceptance`, `BLOCKED:no_acceptance_command` | post-hoc gate | held, nothing pushed |
| `harness_no_steer` | steer on a native harness | the steer call is refused; the task continues |

### 5.8 Which tasks S1 may send to a native harness (`harness: "auto"` eligibility; also checked for a pin where marked ★)

1. S1 not degraded (a degraded scorer never defaults anywhere but the hard rules allow: unchanged invariant).
2. Band R0–R2 and `outward == false`. R3 ("hard": the table wants an Opus-class orchestrator with 3–5 subagents and a
   verifier) stays in Claude Code unless the orchestrator pins a native harness explicitly.
3. ★ No `chrome`, `connectors`, `delegate`, `local`, `allowed_tools`; `permission_mode` unset/auto; `cwd` inside
   `<root>/active` (repo or folder workspace).
4. ★ Stack role ∈ {worker, reviewer, scout, planner} or no Stack; with a profile, an `acceptance` command is present.
5. The harness's lane: `auto: true` in `harnesses.json`; last probe state signed-in; cached scarcity < 0.8 for the
   window; at least one inventory model clears the band's reference; `ceiling_tokens.<lane>` > 0.
6. ★ Task text within the harness's prompt limit (agy: the 180,000-byte guard; cursor and codex: measured in the spike).
7. Not a review of a task whose builder models are the whole candidate set of that lane (`exclude_models` would empty it).

The orchestrator's brief is the one input S1 sees; a brief that needs Claude-Code-only features (MCP connectors,
steering, the boundary hook's path rules, subagents) should not say `auto`. The provider never converts a per-turn
request into a whole task (§2).

### 5.9 Per-turn rule: the stateless lanes take only tool-less or few-tool turns

In `provider/routing.py`, where `vendor_lanes_config` adds a lane's pairs for `auto` and the shared admission gate
removes pairs (non-degraded S1, `outward` false, `blast_radius` ≤ 1), add one more predicate, `tool_fit(body, cfg)`:

- `len(body.get("tools") or []) <= cfg["max_tools"]` — `max_tools` is a new per-lane integer in `vendor-lanes.json`
  (0–16, **default 2**: the text bridge gets one corrective retry, which covers a mis-formatted call against a two-tool
  catalogue; against Claude Code's main-loop catalogue (15–40 tools) the observed outcome is bad-output plus a cloud
  re-route with the whole history, i.e. a turn paid twice); and
- the latest user message holds **no `tool_result` block** (a tool loop in flight stays where it started: the lane must
  never take over mid-loop, where its one-reply format is weakest and the history largest).

A turn that fails `tool_fit` has the lane's pairs removed before selection, note `vendor lane: tool-heavy turn`; Claude
Code's main loop (always tool-heavy) therefore keeps routing between Claude and Codex as today, while side queries,
summaries, classifiers and small-catalogue subagents remain lane candidates. Pins (`sub/cursor:`, `sub/agy:`) are the
client's explicit choice and are **not** filtered (the corrective retry and the fixed error kinds still apply).
Unchanged: Antigravity's zero ceiling, `/v1/messages` only, every other admission rule.

### 5.10 What stays on the host in stage 1

`chrome: true` (Keychain, real Chrome, the `gui/<uid>` LaunchAgent path), `connectors` (OAuth tokens in the login
Keychain), sub-orchestrators (`caller_identity` ancestry and the cortados-route server; their workers may be containers),
host-operating tasks started with `isolation: "host"` (launchd, GUI capture, install scripts), tasks on a `cwd` outside
the task root. Everything else (≈ 9 in 10 recent tasks, scope §3) can move.

## 6. Security model

**Assets**: the owner's home and Keychain; the provider token; the staged vendor logins; the read-only GitHub token (if
granted); the shared clones and other tasks' workspaces and task dirs; the host's processes and network (tailnet, LAN);
subscription quota.

**Boundaries, in order of trust**: (1) the container: PID/mount/network namespaces, cgroup caps, Docker's seccomp,
`--cap-drop ALL`, `no-new-privileges`, non-root user, read-only rootfs, pids limit — the process tree, filesystem view
and network of the task are owned by the host, not by convention; (2) the internal network + egress proxy: only
allow-listed hosts, per task, logged; (3) the env allow-list (a fixed list, not the runner's inherited environment:
closes the trust gap scope §2 noted); (4) inside Claude Code containers, today's controls stay as defence in depth
(permission classifier, boundary hook, Stack hooks); (5) the runner's post-hoc gate for native harnesses runs the
worker's code only inside a credential-less, network-less container.

| Threat | Mitigation | Residual |
|---|---|---|
| Orphan compute after cancel (the #40 gap) | everything the task started is in the container's PID namespace; `docker kill` ends it | none |
| Reading the owner's files / Keychain / other tasks | not mounted; separate mount namespace | the shared clone (rw) of the task's own repo |
| Exfiltration | internal network has no route; the proxy allows named hosts only; DNS resolves container names only | data can go to the vendor serving the task, to GitHub (reads only), to the provider |
| Credential theft | only the task's own copies; deleted at end; fingerprints redacted; read-only GitHub token; no push credential | the staged login can be sent to its own vendor |
| Forged acceptance record | native harness: the runner writes `acceptance.json` after the agent is gone; the gate runs in a fresh container | Claude Code tasks: the worker can write its task dir today; unchanged (pre-existing, tracked in #161's review notes) |
| Image supply chain | pinned versions and checksums in a reviewed table; label hash checked before every launch; built on the host from signed repos | the vendors' installers at build time |
| Proxy bypass | the proxy is router code with no credential; the task container cannot reach the Docker API (no socket) or change networks | a proxy bug |
| Memory/CPU exhaustion of the host | per-container caps, pids limit, VM reservation, slots | the VM's reservation is paid even when idle |
| Kernel escape (shared kernel) | accepted by the owner's Docker choice; no privileged containers, default seccomp, rootless Engine on Linux | reaches the other tasks' containers and the VM, not the Mac directly |
| Prompt text and code leaving to a vendor | as today for the stateless lanes and Codex-backed turns; the harness runs on the vendor's cloud | by design |

Invariants kept: the hard rules of `core.resolve`; stdlib only in the router package (the proxy, the init and
`isolation.py` are stdlib); no dependency added (COD-09); the router never writes `~/.codex`, `~/.cursor` or `~/.gemini`
(only `harness-cred/`, by the owner's script).

## 7. Staged build plan

Every stage follows the standard (`00-ENGINEERING-STANDARD.md`, `01-QA-GATES.md`) and the Stack lifecycle: spec with
the acceptance check (this section) → the exam committed **red first** (COD-03: the stage's first commit is its failing
test) → focused tests → the full suite (`python3 -B -m unittest discover -s tests -t .`) → review by a separate task
(LIFECYCLE REVIEW, D-14) → verified branch merged through the queue. **Tests never open a real `docker`, vendor CLI or
network**: the binary paths are configuration and the fakes live under `tests/fixtures/` as `fake-claude` and the fake
`launchctl` do; `tests/__init__.py` sets `CORTADOS_DOCKER_BIN` to a fake and the module refuses an unset value under
unittest. Owned paths of stages that may run in parallel are disjoint (LIFECYCLE §6 ownership); AGENTS.md's layout
paragraph and README sections are updated by each sequential stage for its own modules (ENG-07, the searchable map).
Roles: worker builds, verifier re-runs acceptance on a clean checkout, reviewer reads brief + diff + verify receipt.

| # | Stage | Scope | Owned paths | Acceptance command (verifier-run, on the Air) | Exam (red first) and live evidence |
|---|---|---|---|---|---|
| 0 | Prerequisites (**owner**) | Decide §10; install Docker Desktop on the Air (VM 6 GiB / 4 CPU, file sharing `/Users/4list`, auto-update off, start at login); `docker` from an ssh session works | — | `ssh air docker run --rm debian:12-slim uname -r` prints a kernel and `ssh air docker ps -a --filter label=cortados.task -q` is empty | runbook `docs/runbooks/CONTAINER-HOST-SETUP.md` written by stage 1 from what was done |
| 1 | Spike (no router change) | `Dockerfile` for `cortados-task`; `scripts/container_image.sh`; `scripts/container_spike.sh`: identical-path mounts, a throwaway proxy in `--learn` mode, a 5-minute routed prompt; **orphan test** (`setsid env -i nohup sleep 100000 &` then `docker kill`); boot time, RSS at cap, turn latency vs host; learned vendor endpoints for codex (cursor/agy if logins exist) | `integrations/container/**`, `scripts/container_image.sh`, `scripts/container_spike.sh`, `docs/runbooks/CONTAINER-SPIKE-REPORT.md`, `docs/runbooks/CONTAINER-HOST-SETUP.md`, `tables/container-images.json`, `tests/test_container_images.py` | `bash -n scripts/container_spike.sh && test -s docs/runbooks/CONTAINER-SPIKE-REPORT.md && python3 -B -m unittest tests.test_container_images` | exam: the table's schema and the pin-hash function (pure); live: after the kill `ps -ax` on the host shows no `sleep`, `docker ps -a` is empty, boot < 5 s, peak RSS recorded |
| 2 | Launch kind | `isolation.py`; `exec_hosts.Host` `container` block + `isolation_default`; `_start_task`/`_prepare` validation and refusal matrix; `_run` branch; `--container-init`; `_stop_group`/`_recover`/`_child_group_alive` by name; slots + `queued`; env allow-list; capability `isolation-container`; `--remote` field; `subagent_mcp` `isolation`; export fields; daily prune | `cortados_router/isolation.py`, `cortados_router/exec_hosts.py`, `cortados_router/child_tasks.py`, `cortados_router/subagent_mcp.py`, `tests/test_isolation.py`, `tests/test_child_tasks.py`, `tests/test_exec_hosts.py`, `tests/test_task_watch.py`, `tests/fixtures/fake-docker`, `docs/CONTAINER-PER-TASK.md`, `tables/exec-hosts.example.json` | `python3 -B -m unittest tests.test_isolation tests.test_child_tasks tests.test_exec_hosts tests.test_task_watch` then the full suite | exam: `docker run` argv built exactly (mounts, caps, static IP, env file, init argv); refusal matrix (chrome/connectors/delegate/outside cwd/no block/pins mismatch/runtime down → fixed reasons, never a host spawn); cancel → `stop` then `kill` by name; dead-runner recovery kills by name; 5th task queues, deadline starts at run; `caller_identity` accepts the init marker and still refuses a claim env; live: a real `isolation: container` task on the Air ends `succeeded`, settles to `archive/`, is in `task-runs.jsonl`; a mid-run cancel leaves no container and no process; `watch_command` exits 0/1 right |
| 3 | Network policy | `egress_proxy.py`; `tables/egress-allowlist.json`; `ensure_network`/`ensure_egress`; clients registry; refusal log and export count; quiet-traffic env; `--learn` refused by the launcher | `cortados_router/egress_proxy.py`, `tables/egress-allowlist.json`, `cortados_router/isolation.py` (ensure_*: sequential after 2), `tests/test_egress_proxy.py`, `scripts/install_live_heartbeat.sh` (host card fields), `cortados_router/live_heartbeat.py` | `python3 -B -m unittest tests.test_egress_proxy tests.test_isolation tests.test_live_heartbeat` then the full suite | exam: a real stdlib proxy on 127.0.0.1 with a test allow-list: CONNECT to an allowed host reaches a local listener, a denied host gets 403 and a log line `(task, host, port)`, an unknown client IP is refused, the provider relay passes headers unchanged; live: inside a task `curl -m 5 https://example.com` fails at once, `git ls-remote https://github.com/4list233/CortadOS-Router` works, the boundary hook answers, the provider log shows the task's turns via the proxy |
| 4 | Stack in containers | Linux Node in the image; `stack.container_env` / `pack_node_linux` (or the mount); a `built-to-last` worker end to end; `tests/test_stack_push.py` for a container task | `cortados_router/stack.py`, `tests/test_stack.py`, `tests/test_stack_push.py`, `integrations/container/Dockerfile` (node layer), `docs/STACK.md` | `python3 -B -m unittest tests.test_stack tests.test_stack_push` then the full suite | exam: the container env carries `CSTACK_NODE` = the image path and no host path; hooks resolve; live: a `built-to-last` worker on a throwaway branch reaches PASS in the container and the runner pushes it |
| 5 | Codex harness (pins) | `harness.py` (contract + `codex`); `harness_config.py`; `Dockerfile.codex`; `scripts/harness_login.sh`; `/opt/cortados/init.py` `--cred`; provider endpoints `harness-decision` / `harness-usage` (named harness only); `stack.post_hoc_gate` + `HARNESS_ROLES`; `steer` refusal; export fields; `subagent_mcp` `harness` | `cortados_router/harness.py`, `cortados_router/harness_config.py`, `cortados_router/provider/harness_api.py` (+ its route in `server.py`), `cortados_router/stack.py` (post_hoc_gate), `cortados_router/child_tasks.py` (harness branch; sequential after 2–4), `cortados_router/subagent_mcp.py`, `scripts/harness_login.sh`, `integrations/container/Dockerfile.codex`, `tests/test_harness.py`, `tests/test_harness_api.py`, `tests/test_post_hoc_gate.py`, `tests/fixtures/fake-codex`, `docs/HYBRID-HARNESS.md` | `python3 -B -m unittest tests.test_harness tests.test_harness_api tests.test_post_hoc_gate tests.test_child_tasks` then the full suite | exam: argv/env allow-list (an `OPENAI_API_KEY` in the runner's env never reaches the file); `turn.completed` → `log_tokens` mapping; `harness_auth` from the fixed pattern; credential files copied in and deleted at end, fingerprints redacted; post-hoc gate: clean/dirty tree, owned-paths violation, acceptance pass/fail → `acceptance.json` shape `read_acceptance` accepts, push only on PASS; steer refused with `harness_no_steer`; live: a `harness: codex` worker with a trivial acceptance reaches PASS and is pushed; one with a failing acceptance is held; a steer is refused |
| 6 | `auto` + cursor + agy | `harness-decision` for `auto` (§5.2 step 2, §5.8 criteria); `cursor` and `agy` classes, images, login script branches, their egress lists from a learn run; stage-6 spike for agy's Linux credential files | `cortados_router/harness.py`, `cortados_router/provider/harness_api.py`, `integrations/container/Dockerfile.cursor`, `integrations/container/Dockerfile.agy`, `tables/egress-allowlist.json`, `tests/test_harness.py`, `tests/test_harness_api.py`, `tests/fixtures/fake-cursor-agent`, `tests/fixtures/fake-agy`, `docs/HYBRID-HARNESS.md` | `python3 -B -m unittest tests.test_harness tests.test_harness_api` then the full suite | exam: every §5.8 criterion refuses with its name; `auto` never returns `agy` with a zero ceiling; `auto` prefers the cheaper capable harness given fixed cached readings; cursor/agy usage objects map to `log_tokens`; live: one pinned turn per new harness on a throwaway branch |
| 7 | Per-turn tool rule (**parallel with 2–6**) | `tool_fit` in `routing.py`; `max_tools` in `vendor_lanes_config` (0–16, default 2); note text; docs | `cortados_router/provider/routing.py`, `cortados_router/provider/vendor_lanes_config.py`, `tests/test_vendor_tool_fit.py`, `docs/STATELESS-VENDOR-LANES.md` | `python3 -B -m unittest tests.test_vendor_tool_fit tests.test_provider_routing tests.test_cursor_vendor_lane tests.test_agy_vendor_lane` then the full suite | exam: a 20-tool turn never gets a vendor pair in auto; a 0-tool and a 2-tool turn do (switch on, admission otherwise met); a `tool_result` continuation never; `max_tools: 0` admits tool-less only; a `sub/cursor:` pin on a 20-tool turn is still served; a bad `max_tools` fails the lane closed |
| 8 | Default flip + trial | `isolation_default: container` on the Air (owner edit); 7-day trial; `scripts/container_trial_report.py` over `task-runs.jsonl` (success rate, duration p50/p90, OOM, queue wait, failure kinds, $-eq per task via `standard_usage`) vs the host baseline | `scripts/container_trial_report.py`, `tests/test_container_trial_report.py`, `docs/runbooks/CONTAINER-TRIAL-2026-12.md` | `python3 -B -m unittest tests.test_container_trial_report && test -s docs/runbooks/CONTAINER-TRIAL-2026-12.md` | exam: the report over a fixture export; outcome: owner decision to keep, widen (Studio, Pro) or revert (`isolation_default: host`, no restart) |

Dependencies: 0 → 1 → 2 → 3 → 4 → 5 → 6 → 8; 7 independent. Difficulty (for the orchestrator's briefs): 2 and 5 are
R3-class (many invariants of `child_tasks.py` touched; name the start SHA and the refusal matrix in the brief); 3, 4, 6,
7 R2; 1, 8 R1–R2. Each brief names: goal, start SHA, owned paths above, the acceptance command, the exam's assertions,
the gates, the role, and that no live `docker`/vendor call happens in tests.

## 8. Pilot plan on the Air

1. **Stage 0 (owner, one sitting)**: install Docker Desktop; Settings → Resources: 6 GiB / 4 CPU / 64 GB disk, file
   sharing `/Users/4list`, auto-update off, start at login; confirm `docker version` from `ssh air`; nothing else changes
   on the Air (the provider, bot gateway and host children keep running).
2. **Stage 1 spike (one builder task, `isolation: host` of course)**: build `cortados-task` on the Air; run the spike
   script; record in `CONTAINER-SPIKE-REPORT.md`: boot time, RSS at cap for a routed 5-minute Claude Code prompt, turn
   latency vs a host task, the orphan test result, the learned endpoint list for Codex (`chatgpt.com` backend, OpenAI
   auth hosts) and, where a staged login exists, cursor and agy; file-ownership check of files written into the
   workspace through virtiofs.
3. **Stages 2–4**: opt-in only (`isolation: "container"` named by the orchestrator); the first real tasks are this
   repo's own build tasks for stages 3–5, so the pilot eats its own output. Watch: `egress_refused` counts (an allow-list
   hole shows up as a refused host, never as a silent success), OOM kills, queue waits.
4. **Stage 5**: `harnesses.json` `codex.pins: true`; the first codex tasks are reviews (role reviewer: read-only output)
   on throwaway branches, then one worker with a trivial acceptance; staged-login lifetime observed.
5. **Stage 8**: flip the default on the Air; 7 days; report; owner decision. Rollback at any point: `isolation_default:
   host` and `harnesses.json` switches off, read on the next start (no restart); `docker rm` of leftovers; the task dirs
   and workspaces are the same files a host task would have left.

Capacity during the pilot: the Air keeps running host children (chrome, connectors, sub-orchestrators, anything not yet
moved) beside at most 4 containers; the Studio takes no containers until stage 8's report says the Air is stable.

## 9. Risks

| # | Risk | Likelihood / impact | Mitigation |
|---|---|---|---|
| R1 | Docker Desktop's VM takes 6 GiB on a 16 GiB Air; the provider and bot gateway feel it | medium / medium | host children move into the VM as they become containers; `vm_memory` is configuration; the trial report measures swap and load |
| R2 | virtiofs is slower for `git status` and `unittest` than native APFS | high / low | measured in the spike; accepted as Anthropic's own devcontainer accepts it; tests' timeouts are the repo's, not the container's |
| R3 | A vendor's endpoint list changes; the allow-list blocks the harness | medium / medium | refusals are logged by host name; the fix is a table PR; the task fails visibly (`vendor-error`), never silently |
| R4 | Staged logins expire or rotate refresh tokens on use | medium / medium | `harness_auth` fails fast and is flagged in the live view; compare-and-swap write-back in stage 6 if the data says so |
| R5 | Native harnesses ignore `owned_paths` during the run | high / low | the post-hoc audit refuses the whole result; roles limited to worker/reviewer/scout/planner; the container bounds everything else |
| R6 | The shared clone mounted rw lets a task damage other tasks' refs/objects | low / medium | `protect_clone` as today; recovery refs; revisit standalone clone + ro alternates after the trial if any incident |
| R7 | `codex exec`'s own sandbox fails under Docker's seccomp (Landlock) | medium / low | spike decides `workspace-write` vs `danger-full-access`; the container is the boundary either way |
| R8 | Docker Desktop updates change CLI behaviour | low / medium | auto-update off; `isolation.py` checks the server major; every CLI call in one module |
| R9 | The Air's ssh session cannot reach the Desktop socket | low / high for the pilot | stage 0 acceptance checks exactly this; Colima is the fallback runtime on the Air too |
| R10 | Queueing hides a capacity shortfall as latency | medium / low | `queued_s` in every export and the live view; the trial report's p90 queue wait is a go/no-go number |
| R11 | S1 scores a whole-task brief differently from a per-turn request | medium / medium | `auto` limited to R0–R2 and `outward` false; the routes row records band and reason; the shadow comparison in the trial report |
| R12 | A worker-writable `acceptance.json` in Claude Code containers (pre-existing) | low / medium | unchanged by this PRD; the native-harness path shows the runner-written alternative that a later change can adopt for all tasks |

## 10. `[ESCALATE]` — owner decisions still open (recommendation first)

1. **Docker Desktop on the Air under its free tier** (personal use, or a business under 250 employees and US$10M).
   Recommend: yes, record "personal use" in the host runbook; Colima (MIT) is the drop-in alternative if the posture
   changes or a GUI app on the Air is unwanted.
2. **A read-only GitHub token inside containers** (fine-grained PAT: Contents, Issues, Metadata read on CortadOS-Router,
   cortados-stack, Ai-Coding-std-workflow; `GH_TOKEN` through the env allow-list). Recommend: yes — without it every
   `gh`-based acceptance (`tracker_check.py`) is BLOCKED in containers and private-repo tasks cannot fetch. The push
   credential stays router-side regardless.
3. **Vendor logins staged as files and copied into each task** (no API keys; read-only staging dir; no write-back in
   stage 1). Recommend: yes; the staged login's lifetime is a pilot measurement, write-back only if needed.
4. **Which native harness first, and `auto`**: recommend Codex by pin in stage 5 (documented non-interactive mode, JSON
   events with token usage, pinned version already known to the repo); cursor and agy by pin in stage 6; `auto: true`
   for Codex only after one week of pinned runs; agy auto stays impossible while `ceiling_tokens.antigravity` is 0
   (that lift is a separate owner decision).
5. **Capacity numbers**: Air VM 6 GiB / 4 CPU, 4 slots × 1280 MiB / 2 CPU; Studio 4 GiB / 2 slots after the trial; Pro
   none; queue at the cap (never a host fallback). Recommend as written; all are configuration.
6. **Steering a native harness**: recommend refuse (honest, simple). Alternative: queue notes and deliver them as one
   follow-up `codex exec resume` / `cursor-agent --resume` turn after the main run, before the gate — a stage-6 add-on
   if the owner wants it.
7. **Default flip timing**: recommend `isolation_default: container` on the Air only after stage 8's 7-day report
   (opt-in through stage 7), then the Studio.

## 11. Sources

- This repository: `docs/CONTAINER-PER-TASK-SCOPE.md` (branch `scope-t20261201124837-f21b35e5`), `docs/STATELESS-VENDOR-LANES.md`
  (spike findings 2026-11-29/30: cursor-agent and agy headless flags, observed usage objects, Keychain finding),
  `docs/STACK.md`, `docs/STEER-TASK.md`, `docs/NESTED-TASKS.md`, `docs/AGY-LANE.md`, `cortados_router/child_tasks.py`
  (`_start_task`, `_prepare`, `_prepare_run`, `_run`, `_stop_group`, `_stack_push`, export), `workspaces.py`,
  `session.py` (`launcher_env`), `stack.py`, `exec_hosts.py`, `provider/routing.py` (vendor-lane admission),
  `provider/vendor_lanes_config.py`, `provider/vendor_lane.py`, `provider/text_tools.py`, `provider/codex_isolation.py`,
  `scarcity.py`, `core.py` (`log_route`, `log_tokens`), `tables/routing-table.json`; issues #37, #40, #138, #161.
- Standards: `docs/standards/00-ENGINEERING-STANDARD.md` (ENG-07 map, ENG-08 failure at the owning boundary, ENG-10
  every limit has a reason, ENG-11/12 tests and whole-candidate proof), `01-QA-GATES.md` (QA-01…QA-08),
  `cstack/LIFECYCLE.md` (roles, REVIEW D-14, ownership, PROACTIVITY).
- Docker Desktop licence terms: https://docs.docker.com/subscription/desktop-license/ (free for personal use, education,
  non-commercial open source and businesses under 250 employees and US$10M revenue). Colima: https://github.com/abiosoft/colima
  (MIT; default VM 2 CPU / 2 GiB / 100 GiB; `--vm-type=vz`; Lima dependency; docker CLI separate). OrbStack licensing:
  https://docs.orbstack.dev/licensing. Docker Engine (Moby) remains open source under its existing licence.
- Codex non-interactive mode: https://learn.chatgpt.com/docs/non-interactive-mode (`codex exec --json`,
  `--sandbox read-only|workspace-write|danger-full-access`, `--output-last-message`, `--skip-git-repo-check`,
  `--ephemeral`, `codex exec resume`; `turn.completed` carries `input_tokens`, `cached_input_tokens`, `output_tokens`,
  `reasoning_output_tokens`; `CODEX_API_KEY` per invocation for CI — not used here; `~/.codex/auth.json` is sensitive).
- Antigravity CLI: https://antigravity.google/docs/getting-started?tab=cli (install script, `agy -p`, Linux glibc ≥ 2.28).
- Claude Code network and sandboxing docs as cited in the scope document (quiet-traffic variables, devcontainer firewall).
