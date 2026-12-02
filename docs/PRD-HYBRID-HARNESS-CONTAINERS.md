# PRD: hybrid harness and a Docker container per child task

Status: **PRD amended with the owner's decisions of 2026-12-01; nothing built.** The decisions D1–D8 and what stays
open are §10 (`Decided 2026-12-01`); every section below was brought in line with them by worker task
`t20261201173409-60923ae4`. Written 2026-12-01 by planner task `t20261201141541-a4b482bc`
from the owner's (Forest's) approval of 2026-12-01 of two linked features. Supersedes the runtime recommendation of
`docs/CONTAINER-PER-TASK-SCOPE.md` (branch `scope-t20261201124837-f21b35e5`, which chose Apple `container`): **the
owner chose Docker**, so one set of images runs on the Macs and on his home Windows/Linux PC. Everything else that scope
document established (how a child runs today, the task sample, the mounts, the push rule) is reused here and cited as
"scope §n". Issues: #138 (sandbox every child), #40 (containment limit, closed), #37 (cursor lane parked, closed), #161
(Stack push), #144 / #78 (stateless vendor lanes), #133 (Stack stage 1), #76 (connector broker: approved, not built;
the only GitHub and connector path out of a container, D2 / D8), #171 (suite isolation, on main as 0635ce0).

Reader's map: §1 problem · §2 goals and non-goals · §3 user-visible behaviour · §4 design (containers; §4.9 the
interface #76 must meet) · §5 design (native harnesses and the per-turn tool rule) · §6 security model · §7 staged
build plan · §8 pilot on the Air · §9 risks · §10 decisions (D1–D8) and what is still `[ESCALATE]` · §11 sources.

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
  absolute paths; an egress allow-list (the provider, the harness's vendor endpoints and, from stage 10, the #76
  connector broker — **never GitHub directly**, D2); a memory and CPU cap equal to the task's declared request (D5);
  cancel, timeout and recovery by container name. Default per host, opt-in per task first (D7).
- G2 `start_task(harness: "claude" | "codex" | "cursor" | "agy" | "auto")`: a whole task in a vendor's native harness,
  **only inside a container**, with the Stack's acceptance checked by the runner after the agent ends (pass → push by
  the #161 rules; fail → held), usage accounted to the vendor's pool, the harness's transcript kept with the task.
- G7 `steer_task` works for **every** harness (D6): a note reaches a native harness through the container's init at a
  safe point (§5.6), is acked and counted as delivered exactly as a Claude Code child's is; a note that cannot be
  delivered stays pending and is reported (`steer_failed:<reason>`), never dropped.
- G3 Routing per task: S1 scores the task once; the cheapest capable harness+model for the band wins (same scarcity
  ordering as `route-options`), subject to an eligibility rule that names which tasks may leave Claude Code.
- G4 Per-turn rule: the Cursor and Antigravity stateless lanes take only turns with no tools or very few tools; a tool
  loop in flight never moves to them automatically. Pins stay the client's choice.
- G5 One `docker` CLI contract, pinned images and pinned vendor CLI versions, so the Air, the Studio and the owner's PC
  run the same thing; every runtime call in one module with a fake for tests (as `claude` and `launchctl` are faked).
- G6 Nothing silent: no fallback from container to host, no fallback from a refused harness to another, every refusal a
  fixed reason in the task's events and export.

### Non-goals (stage 1 of this PRD)

- Containers for `chrome: true`, sub-orchestrators (`delegate: true`) or a `cwd` outside the task root: they stay on
  the host (scope §3, §7.7) and keep today's controls. Their *workers* may be containers. `connectors` tasks stay on
  the host (today's LaunchAgent / Keychain path) **until stage 10**, which gives a container the same connectors through
  the #76 broker (D8); stage 10 depends on #76 being built and is not part of the pilot.
- Changing the provider's per-turn routing between Claude and Codex inside Claude Code (`bridge.py`, `codex_bridge.py`),
  the hard rules in `core.resolve`, the Seatbelt profiles of the stateless lanes, the router-side push, S1's model.
- Turning a per-turn request into a whole task: the provider never does this; the orchestrator (the owner's session or a
  sub-orchestrator) decides to call `start_task`.
- Any GitHub credential inside a container (D2): no PAT, no `gh` login, no token of the owner's. GitHub reaches a
  container only as #76 broker operations (stage 10); the push stays the host runner's (#161).
- A registry: images are built on each host from pinned Dockerfiles; no GHCR credentials.
- The provider's bridge-pool cap (idle-bridge reap) that D5 names as the condition for a larger Air VM: a follow-up
  item outside this PRD ([ESCALATE] b in §10).
- Running containers on the Pro or the PC in this PRD's stages: the design covers them (§4.1), the pilot does not.
- Lifting `ceiling_tokens.antigravity` from 0 (owner decision outside this PRD): `agy` runs by pin only until then.

## 3. User-visible behaviour

### 3.1 `start_task` (cortados-route MCP, `subagent_mcp.py`; `child_tasks._start_task`)

| New field | Values | Rules |
|---|---|---|
| `isolation` | `"container"` \| `"host"`; default: the execution host's `isolation_default` (`"host"` until stage 8, D7) | `container` refused with a fixed reason when the host has no `container` block or its `container.enabled` is false (`container_disabled`: the switch is off by default, so a host that has not been set up never tries to start a container), when `chrome`, `connectors` (until stage 10, D8) or `delegate` is set, when `cwd` lies outside `<root>/active`, when the task's request is larger than the host's whole budget (`resources_exceed_host`, §4.7), when the runtime is down or the image's pins mismatch. **Never a fallback to the host.** |
| `harness` | `"claude"` (default) \| `"codex"` \| `"cursor"` \| `"agy"` \| `"auto"` | Anything but `claude` **forces** `isolation: "container"` (an explicit `isolation: "host"` is refused). Each native harness must be enabled in `~/.config/cortados/harnesses.json` (fail-closed, like `vendor-lanes.json`): `pins: true` lets a task name it; `auto: true` lets `"auto"` choose it. `auto` is refused for a task that fails the eligibility rule (§5.8) and names the first failing criterion. |

Interaction with existing fields: `orchestrator` pins the model *of the chosen harness* (a Codex model id for `codex`, a
cursor-lane id for `cursor`, an agy machine id for `agy`; `"cortados"` lets S1 pick); `permission_mode` must be unset or
`auto` for a native harness (the container is the permission boundary; the harnesses have no classifier; `plan` →
refused); `allowed_tools` refused for native harnesses (no tool filter exists there); `review_of` / `exclude_models`
work (excluded models are removed from the candidates; a pin naming one is refused as today); `profile/playbook/role`
work with the post-hoc gate (§5.5) for roles in `stack.HARNESS_ROLES` = worker, reviewer, scout, planner; others
refused; `acceptance` is **required** with a profile on a native harness (no stop gate can ask for it later);
`local` refused (a native harness is cloud by definition); `steer_task` **works for every harness** (D6, §5.6): the
same tool, the same `steer.jsonl`, the same pending / delivered counts in `task_status`; what differs is how the note
reaches the agent (`steer_delivered.mode`). `connectors` keeps today's host path until stage 10 (D8).

The reply gains `isolation`, `harness`, `harness_model` (the decided model), `request` (`{memory_mib, cpus}` the
task reserved, §4.7), `queued` (true when the task waits for capacity) and keeps `watch_command`.

### 3.2 Configuration (owner-edited files; this repo ships examples only)

`~/.config/cortados/exec-hosts.json`, per host:

```json
"container": {"enabled": false, "runtime": "docker-desktop", "docker": "/usr/local/bin/docker",
              "vm_memory": "8g", "vm_cpus": 7, "cpu_overcommit": 1.0, "host_reserve": {"memory": "8g", "cpus": 1},
              "requests": {"claude-stack": {"memory_mib": 1536, "cpus": 1.5}},
              "max_containers": null, "queue_max_s": 3600,
              "subnet": "10.77.0.0/24", "host_alias": "host.docker.internal"},
"isolation_default": "host"
```

`enabled` (default **false**: a host runs containers only after its owner set the runtime up and flipped it; off, every
`isolation: container` is refused `container_disabled`). `vm_memory` / `vm_cpus` are what the runtime's VM was given
(the budget is derived from them, §4.7); `host_reserve` records what stays for the host (D5) so the heartbeat and
`host_capacity_measure.py` can check that `vm + reserve ≤ hardware`. `requests` overrides, per request key, the repo
defaults in `tables/container-requests.json` (§4.7: `claude`, `claude-stack`, `codex`, `cursor`, `agy`; a key the table
does not know is refused, a value outside `64..vm_memory` MiB or `0.25..vm_cpus` CPUs is refused, the file's reason
recorded). Bounds are validation floors, not claims a harness fits: below 64 MiB startup readily OOMs; below 0.25 CPU tools risk negligible progress. Above VM dimensions a request is inherently unserviceable; the tighter derived budget still refuses impossible requests. Excessively generous overrides reduce concurrency; pilot RSS/latency measurements refit them. `cpu_overcommit` defaults to 1.0; CPU budget is `vm_cpus × cpu_overcommit − 0.25` (always-running proxy). `max_containers` (optional, null = unlimited within the budget) is the cap D5 sets for the Studio (2) and
the Pro (default 1, range 1–2). `queue_max_s` default 3600 (§4.7). **There are no `slots`**: admission is by request
size (D5). `runtime` ∈ `docker-desktop | colima | engine | engine-wsl2` (labels for the heartbeat and the install
runbook; the CLI contract is the same). `~/.config/cortados/harnesses.json`:

```json
{"codex":  {"pins": true,  "auto": false, "cred_dir": "/Users/4list/.config/cortados/harness-cred/codex"},
 "cursor": {"pins": false, "auto": false},
 "agy":    {"pins": false, "auto": false}}
```

Unknown keys, wrong types, a `cred_dir` that is not an absolute 0700 directory owned by the user → that harness off,
reason recorded (`harness_config.state()` exposes switches and fixed reasons, never paths).

### 3.3 Task states, views, export

- New phase `queued` (waiting for capacity: the task's request does not fit beside the running reservations, §4.7)
  before `running`; `task_status`, `list_tasks`, the Office and the live view show it with `queue_position` and
  `queued_s`. The `max_s` deadline starts when the container starts (`docker run`).
- `meta.json` / events / `task-runs.jsonl`: `launch: "container"`, `isolation`, `harness`, `harness_version`,
  `harness_model`, `container: {image_pins, request: {key, memory_mib, cpus}, ip_index, exit_code, oom_killed,
  queued_s, egress_refused}`, `acceptance: {mode: "stop-gate" | "post-hoc", verdict, head}`, and for native harnesses
  each `steer_delivered {steer_id, mode}` / `steer_failed {steer_id, reason}` event (§5.6; ids and reasons only, never
  the note).
- Live heartbeat host card: runtime up/down, running containers, reserved vs budget (memory and CPU), queue length,
  image pins present.
- Dashboard Tasks tab: harness and launch columns (metadata only, as everything there).

### 3.4 Scripts (owner-run)

- `scripts/container_image.sh build|verify [base|codex|cursor|agy]`: builds the pinned images on this host, labels
  them with the pin hash, verifies the label matches `tables/container-images.json`.
- `scripts/harness_login.sh codex|cursor|agy`: one-time vendor login inside a throwaway container into the harness's
  `cred_dir` (device-code or browser flow; the browser runs on the Pro). Prints what was stored (file names only).
- `scripts/host_capacity_measure.py` (stage 1; stdlib, read-only): prints `hw.memsize`, `hw.ncpu`, resident memory by
  role (provider bridges, codex app-servers, Python services, host child tasks, kernel wired, swap and compressor — the
  grouping of D5's 2026-12-01 measurement, so later runs compare) and a **proposed** `host_reserve` / `vm_memory` /
  `vm_cpus` / `max_containers`. It writes nothing; the owner copies the proposal into `exec-hosts.json`. D5: the Pro's
  VM size is confirmed from this script's output, never assumed.
- `scripts/container_spike.sh` (stage 1 only) and `scripts/container_trial_report.py` (stage 8).

## 4. Design: the container (feature 2)

### 4.1 Runtime per OS

The router talks to **one thing: the `docker` CLI** (`docker version --format '{{.Server.Version}}'` checked against a
supported major at start; every call in `cortados_router/isolation.py`). What provides the daemon differs per host.

| Host / OS | Choice | Why | Rejected |
|---|---|---|---|
| **Air** (macOS 26, no Homebrew, `gui: true`, always on) — the pilot | **Docker Desktop** (signed `.dmg`, Apple Virtualization framework + virtiofs; VM memory fixed in Settings → Resources at **8 GiB / 7 vCPU** (D5); auto-update **off**; start at login on). Licence: free for personal use and for small businesses (< 250 employees **and** < US$10M revenue); **D1: the owner uses it as an individual, "personal use", recorded in the host runbook**. | Needs no Homebrew; the daemon runs in the login session the Air already has; `docker` from an ssh session works through `~/.docker/run/docker.sock` while the app runs. `host.docker.internal` built in. | OrbStack: US$8/user/month for commercial use, otherwise equivalent; Colima: needs Homebrew (absent) or hand-installed Lima + Colima + docker CLI binaries, a headless user launchd job — the right choice where no GUI session exists. |
| **Studio** (macOS 27, Homebrew present, `gui: false`; measured 32 GiB / 10 CPU) | **Colima** (MIT; Lima `vz` driver + virtiofs; `colima start --cpu 2 --memory 4 --vm-type vz --mount-type virtiofs`; `brew services` keeps it up; docker CLI from Homebrew). | No GUI app needed. `max_containers: 2`, VM 4 GiB / 2 vCPU, **only after the Air trial** (D5: its RAM is for S1 and the local models). | Docker Desktop wants a desktop session. |
| **Pro** (owner's laptop) | none in this PRD's pilot (`isolation_default: host`). Design (D5): `max_containers` configurable, default 1, range 1–2 (the owner's own work keeps running on the Pro's host); the VM size is **whatever `scripts/host_capacity_measure.py` proposes when run on the Pro**, confirmed by the owner from that output, never assumed here. | — | — |
| **Linux PC** | **Docker Engine** from Docker's apt repository (Apache-2.0), **rootless** mode (container root ≠ host root; bind-mounted files stay the user's). | `--add-host host.docker.internal:host-gateway` on the egress container. | Podman: a second CLI contract to keep. |
| **Windows PC** (Strata node) | The exec host **is the WSL2 Ubuntu distro** (the host-side code is POSIX: `fcntl`, `ps`, `flock`); Docker Engine inside WSL2 as on Linux. Paths are the distro's (`/home/<user>/CortadOS/...`). | Identical-path mounts hold. | Docker Desktop for Windows: works (personal licence) but adds a GUI daemon the node policy must also manage; not needed. |

Shared kernel is accepted (owner's choice) and compensated in §6: no privileged containers, `--cap-drop ALL`,
`no-new-privileges`, Docker's default seccomp, non-root user, read-only rootfs, pids limit, memory cap.

Memory model (ENG-10, every limit has a reason; **D5, measured on the Air 2026-12-01 17:17**): `sysctl hw.memsize` =
17179869184 (16 GiB), `hw.ncpu` = 8. Resident memory by role at that moment: provider bridges (one headless `claude`
per routed conversation, cwd in `cortados-bridge-*`) 28 processes = 5.3 GiB; provider codex app-servers 13 = 1.1 GiB;
Python (provider and services) ≈ 1.2 GiB; kernel wired ≈ 1.9 GiB; host child tasks (8 `claude`) = 2.0 GiB; swap in use
1.3 GiB, compressor 3.8 GiB. The Air is dedicated to CortadOS, but **the provider runs on it and its bridges stay on
the host whatever the children do**: they are the host reserve, not something that moves into the VM.

- **Air host reserve (fixed): 8 GiB memory + 1 CPU.** Reason: macOS + wired ≈ 2 GiB, provider + bridge pool ≈ 6 GiB
  (7.6 GiB measured today with no cap on the pool). **Docker VM: 8 GiB / 7 vCPU**, the rest. When the provider gains a
  bridge-pool cap (idle-bridge reap; a follow-up item, §10 [ESCALATE] b), the reserve drops to 6 GiB and the VM rises
  to 10 GiB. The stage 1 spike also measures how many host-side bridges each containerised task causes (a container's
  routed turns still open bridges on the host: §9 R13).
- **No fixed slots.** Each task reserves a **request** `{memory_mib, cpus}` looked up by its request key in
  `tables/container-requests.json` (repo defaults; per-host override in `container.requests`, §3.2). A container's caps
  **equal its request** (`--memory` = `--memory-swap` = request, `--cpus` = request), so admission is sound: the sum of
  running requests never exceeds the budget, and a task that outgrows its request is OOM-killed inside its own cap
  (failure `oom`, never a host problem). Initial requests (Claude Code child RSS measured 175–343 MiB, mean 246 MiB;
  the trial refits them from `task-runs.jsonl`): `claude` without a Stack profile **768 MiB / 1.0 CPU**; `claude-stack`
  (hooks, Node, this repo's full suite) **1536 MiB / 1.5 CPU**; `codex` 768 MiB / 1.0; `cursor` 1024 MiB / 1.0; `agy`
  1024 MiB / 1.0 (cursor and agy unmeasured until stage 6: a guess above `claude`, since each ships its own runtime).
- **Budget per host** = `vm_memory` − `vm_overhead` (512 MiB: the VM's kernel + dockerd) − the egress proxy (128 MiB /
  0.25 CPU, stage 3). CPU budget = `vm_cpus × cpu_overcommit − 0.25` (`cpu_overcommit` configurable, default 1.0). Reserving proxy CPU is the sub-orchestrator’s design choice inside D5’s numbers: the proxy is always running; counting it prevents fully reserved tasks from competing with its CPU. The pilot measures before overcommitting. Air: 8192 − 512 − 128 = **7552 MiB** and 7 − 0.25 = **6.75 CPU**, i.e. 6
  plain `claude` tasks (CPU-bound) or 4 `claude-stack` workers at once. Optional `max_containers` on top (D5: Studio 2,
  Pro 1–2).

All numbers are configuration; the pilot (§8) settles them, and `scripts/host_capacity_measure.py` (§3.4) reproduces
the measurement on any host.

### 4.2 Images (`integrations/container/`)

| Image | Contents | Used by |
|---|---|---|
| `cortados-task` | `debian:12-slim`; Claude Code from Anthropic's signed apt repo, **pinned to the host's version** (2.1.333 today); Node 22 at `/opt/cortados/node` (pinned tarball + sha256, by `TARGETARCH`); `python3` (Debian 3.11, stdlib only); `git` ≥ 2.39; `ripgrep`; `ca-certificates`; **no `gh`** (D2: no GitHub credential enters a container, so the CLI would have nothing to log in with; GitHub operations go through the #76 broker from stage 10); unprivileged user `cortados` (uid 1000); **no entrypoint script with privileges**: PID 1 is the router's own init (§4.6). | Claude Code tasks; the egress proxy container; the post-hoc gate container |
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
| `<taskdir>` (`~/.config/cortados/tasks/<id>`) | yes | **no** (only `<taskdir>/home` and `<taskdir>/ctl`) | rw (`ctl/steer-in` ro, `ctl/steer-ack` rw) | settings, steer files, `cstack/state`, logs; a native harness needs none of them and must not see `prompt.txt`'s neighbours. `ctl/steer-in/` holds the pending steering notes the host runner copies in; the init writes one ack per delivered note into `ctl/steer-ack/` (§5.6, D6): the two directories are the only channel between runner and init, one direction each |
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
   only here, each at a **static IP from the capacity ledger** (`10.77.0.<index>`, the lowest free index in 10..250,
   taken with the task's reservation under the same lock, §4.7; `--ip`), so the proxy knows which task is talking
   before the container starts. (10.77/24 is a private range unlikely to clash with the tailnet's 100.64/10 or a home
   LAN's 192.168/16; configurable. 241 indices far exceed any budget's container count; the proxy at `.2`.)
2. `cortados-egress`: one container per host from the `cortados-task` image, attached to `cortados-tasks` (at
   `10.77.0.2`) **and** to the default bridge, running `python3 -B <router>/cortados_router/egress_proxy.py` (stdlib
   `http.server` + threads): HTTP `CONNECT host:443` for an allow-listed host (TLS stays end-to-end; the proxy sees the
   CONNECT target only), and a plain-HTTP relay of `http://cortados-egress:8432/...` to the host's provider
   (`host.docker.internal:8432` on the Air; the host's `provider_url` elsewhere, TLS to the Air), and, from stage 10,
   the same plain-HTTP relay of `http://cortados-egress:<port>/mcp/<server>` to the #76 connector broker on the host
   (§4.9). The allow-list per **profile** is `tables/egress-allowlist.json` (`claude`: **the provider only**, plus the
   broker relay once stage 10 lands — **no GitHub host** (D2: `github.com`, `api.github.com`, `codeload.github.com`,
   `objects.githubusercontent.com` and `raw.githubusercontent.com` are not in any profile; a container reads its repo
   from the mounted clone and GitHub operations are the broker's); `codex`, `cursor`, `agy`: the `claude` list plus
   that vendor's endpoints, **learned in the stage 1 spike and pinned**, §8). The runner writes
   `<egress state>/clients/10.77.0.<n>.json = {task_id, profile, connectors}` under the capacity lock before `docker run`
   and removes it at the end; the proxy reads it per request (mtime cache); an unknown client IP is refused. Refusals
   are logged as `(task_id, host, port)` — hostnames only, never URLs or bodies — and counted into the task's export.
   A container's `git fetch`/`ls-remote` against GitHub therefore fails at once with a refusal line (stage 3's live
   evidence checks exactly this).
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
  --network cortados-tasks --ip 10.77.0.<index>                      (the ledger's index, §4.7)
  --memory <request>m --memory-swap <request>m --cpus <request cpus> --pids-limit 512   (caps = the request, D5)
  --cap-drop ALL --security-opt no-new-privileges --read-only --tmpfs /tmp:rw,size=1g --tmpfs /run
  --user 1000:1000 --workdir <cwd>
  -v <taskdir>:<taskdir> -v <ws>:<ws> [-v <repos/name>:<repos/name>] -v <router>:<router>:ro [-v <pack>:<pack>:ro]
  --env-file <taskdir>/session-container-env   (0600; an ALLOWLIST built by child_env-style rules, never the runner's inherited environment)
  <image> python3 -B <router>/cortados_router/child_tasks.py --container-init <taskdir> -- <the same claude argv tail, argv[0] = the image's claude>
```

with the same `stdin=prompt.txt`, `stdout=stdout.log`, `stderr=stderr.log` as today (the docker CLI streams them).
`child.json` records the container name beside the CLI's pgid. The loop (poll, steering deliveries, cancel marker,
deadline) is unchanged for a Claude Code container (its hook reads the mounted `steer.jsonl` as today); for a native
harness the same loop copies pending notes into `ctl/steer-in/` and reads `ctl/steer-ack/` (§5.6). `_stop_group`
becomes `docker stop --time <grace>` → `docker kill` → then the CLI's group as today. When the container has ended the
runner keeps the task's reservation HELD through all post-hoc gate containers (§5.5), then releases it (§4.7) before host-only settle. Gate containers run sequentially under that same reservation, never a new one or outside the ledger. `_recover` (dead runner) calls `exists()`/`kill()` by name. `_child_group_alive` (settle's `writers_alive`) asks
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
child with the given argv, (d) for a native harness, owns the harness process and is therefore the one place a steering
note can be delivered: it watches `ctl/steer-in/`, delivers each note by the harness's `steer` method at a safe point
and acks it (§5.6, D6). `check_depth` is unchanged: a depth-1 plain child's `start_task` stays refused, its
`route_task` allowed; a sub-orchestrator never runs in a container in stage 1 (§2).

### 4.7 Capacity and queueing: request-sized admission (`cortados_router/container_capacity.py`, D5)

**Requests.** `tables/container-requests.json` maps a request key to `{memory_mib, cpus}`; the key is derived at start:
`claude` (Claude Code, no Stack profile), `claude-stack` (a profile set), `codex`, `cursor`, `agy` (§4.1 for the
values and their reasons). A host's `container.requests` overrides per key (§3.2). The chosen request is recorded in
`meta.json` and the export and becomes the container's caps exactly (§4.5), so what admission counts is what the kernel
enforces.

**Budget.** `vm_memory − 512 MiB − 128 MiB` and `vm_cpus × cpu_overcommit − 0.25` (§4.1), minus `max_containers` as a count
cap when set. A request larger than the whole budget can never run on this host: refused at start with
`resources_exceed_host` (naming request and budget; fix the request table or the VM, never the task), before anything
is reserved.

**Ledger.** One file per host, `<root>/container-capacity.json`, every read-modify-write under an exclusive flock on
`<root>/container-capacity.lock` (the pattern of `steer.py` and the chrome lock: a flock is released by the kernel when
a runner dies, so no stale lock survives a crash). It holds the **reservations** `{task_id: {memory_mib, cpus,
ip_index, runner_pid, runner_start}}` and a **FIFO queue** of tickets `{task_id, request, enqueued_at, runner_pid, runner_start}`. PID plus process start time from `ps` distinguish liveness from PID reuse. Remove dead queued tickets under the lock BEFORE choosing the FIFO head; `withdraw(task_id)` removes a ticket on cancel. A dead reservation and its IP remain `reclaim_pending` while recovery kills by name: reclaim only after `container_gone(task_id)` confirms by name that the worker and any gate containers are gone. A kill request or unknown/error result is not confirmation; keep capacity held.

**Admission, strict FIFO.** `_prepare` on the execution host takes the lock, appends its ticket, and is admitted only
if it is the **oldest live ticket** and its request fits beside the running reservations (and `max_containers` is not
reached). **No backfill**: a smaller task behind a large one waits, so a large task (a `claude-stack` worker at
1536 MiB) is never starved by a stream of small ones; the cost is a little idle capacity while the head of the queue
waits, accepted for this small host. Admitted → the reservation is written with the lowest free `ip_index` in
10..250, the egress client file (§4.4) is written, the lock is released, `docker run` follows. Not admitted → phase
`queued` (event `queued`, `queue_position`), the runner **re-checks every 1 s** (a polling target, not a wall-clock guarantee under lock contention or recovery); `queued_s` is refreshed in `meta.json` every
60 s so the watch's change detector sees life; the stall timer does not run while queued.

**Release.** The task reservation and IP stay HELD until the worker AND all post-hoc gate containers end. Gate containers run sequentially under the task’s reservation, never a new one and never outside the ledger. Only then release under the lock before host-only settle/export. Refill targets the next ~1 s poll ONLY after actual release; contention or recovery can delay it. A queue wait over `queue_max_s` (host config, default
3600 s: longer and a sub-orchestrator's own 6 h cap is eaten by waiting) fails the task `queue_timeout` and removes its
ticket. The `max_s` deadline starts at `docker run`. **A task that does not fit waits; it is never run on the host
instead** (scope [ESCALATE] 3, decided: queue). Tests (`tests/test_container_capacity.py`) drive the ledger with fake
pids and clock: fit, no backfill, reclaim of a dead runner, refill after a release, `resources_exceed_host`,
`queue_timeout`, lowest free index, `max_containers`.

### 4.8 Stack inside a Claude Code container

Hooks run in the container on the image's Linux Node 22 and Python 3; `CSTACK_*` env is unchanged except `CSTACK_NODE`;
acceptance commands run in the container; `cstack/state/acceptance.json` lands in the mounted task dir and `_stack_push`
reads it on the host exactly as now. `stack.json` gains `pack_node_linux` (or the mount trick, §4.3). The existing fact
that a worker can write its own task dir (and so its acceptance record) is unchanged by containers and noted in §6.

### 4.9 Connectors in containers: the interface #76 must meet (D8; stage 10)

A container gets **the same connectors as a host task**, through the #76 connector broker (approved 2026-11-04/05, not
built), over the egress proxy's allow-list: the broker's endpoint is one more allow-listed destination, relayed like
the provider. Until #76 is built, a `connectors` task stays on the host (§5.10). For stage 10 to be buildable without
dispatch, pin the jointly approved contract. This section is **provisional pending #76’s approved contract**, not transport approval. Provisional facts: broker on host `127.0.0.1:8435`, `/mcp/<server>`, relay strips caller-supplied `x-cortados-task` and stamps trusted task identity, admin and secret endpoints excluded from egress. OPEN: how an egress container reaches a broker bound only to host loopback; `host.docker.internal` alone does not solve that. Stage 10 waits for approval of that path. Required interface:

1. A **streamable-HTTP MCP endpoint** per server on a host port that the egress proxy relays as
   `http://cortados-egress:<port>/mcp/<server>`; the container's MCP config names that URL. **No Keychain item or
   OAuth token ever enters a container**: the broker holds them on the host, as the LaunchAgent path does today.
2. A **per-task, scoped, short-lived bearer token**, minted by the runner at start and revoked at the end, bound to
   `task_id` + the task's `connectors` list: a container may call only the servers its start named, and a token that
   outlives its task is worthless.
3. **GitHub is one of its servers**, holding the host's existing `gh` login (the Air's), with a **per-task operation
   allow-list** (D2: e.g. read issues and PRs for a reviewer, comment for a task whose brief says so; never push, which
   stays the runner's).
4. **Every call logged** with `task_id`, server, tool and #76's risk class; outward actions (send, post, pay, delete)
   keep #76's **exact-call approval**, inside a container exactly as on the host.
5. **Broker down → fixed refusal `connector_broker_unavailable` at start**, never a host fallback (G6): a `connectors`
   container task is refused before `docker run`, with the reason in its events and export.
6. **The egress proxy confines paths to `/mcp/<server>`, excludes admin/secret endpoints, strips caller `x-cortados-task` and stamps trusted task identity, and relays the scoped bearer**; it never parses MCP bodies
   (the same CONNECT-or-relay posture it has for the provider: a proxy bug can refuse, never read).

Open until #76 is designed: whether the broker's per-task token is the same bearer the runner already issues for the
provider relay (one token, two audiences) or a second header; stage 10's brief settles it with #76's owner.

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
    steer_mode                     -> "in_turn" | "interrupt_resume" | "restart_with_context" (fixed per harness and
                                      pinned version, decided by the stage 5 / 6 spikes; §5.6)
    safe_point(event) -> bool      -> True only at a proven synchronization point, never merely upon observing stdout;
                                      cursor/agy safe points and event shapes are UNVERIFIED until stage 9
    steer(note, state) -> argv|rpc -> what the init does to deliver one note in steer_mode: the JSON-RPC input for
                                      in_turn / interrupt_resume on app-server, or the resume / restart argv for the
                                      stream-json harnesses (state: session id, original prompt, cwd)
```

Every harness is steerable (D6, G7); the modes differ and are recorded per delivery (`steer_delivered.mode`), so the
owner can see from the events how a note reached the agent. `steer_mode` is a class constant, never decided at run time; cursor/agy modes, resume flags, safe points and event shapes are UNVERIFIED until stage 9’s real pinned-version spike. A pin losing a proven capability is not bumped; inability to guarantee a safe point is [ESCALATE] to the owner.

| | `codex` | `cursor` | `agy` |
|---|---|---|---|
| Agent command | **`codex app-server`** (JSON-RPC over stdio, the protocol `provider/codex_bridge.py` already drives on the host, pinned to the same `SUPPORTED_CLI_VERSIONS`), run by the init: `initialize` → `thread/start` (`cwd`, `model`, sandbox and approval policy; **built-in tools and MCP servers ON** here, unlike the provider's bridge: inside the container the harness's own tools are the point) → `turn/start` with `prompt.txt` as the user input → events until `turn/completed`. Chosen over `codex exec` because D6 needs a live input path and app-server has one (`turn/start` on the same thread; `turn/interrupt`), while `exec` ends when its one turn ends. Sandbox decided by the spike: `workspace-write` where Landlock/seccomp work under Docker, else `danger-full-access` (the container is the boundary; Codex's own sandbox is defence in depth, never the boundary); approvals `never` | `cursor-agent -p --output-format stream-json --force --trust --sandbox disabled --model <model> "<prompt>"` (its Seatbelt sandbox does not exist on Linux; `--force` lets it edit without a prompt; the stateless lane's spike verified `-p`, `--output-format`, `--trust`, `--sandbox disabled`) | `agy -p "<prompt>" --output-format stream-json --model <model> --mode auto --print-timeout <max_s>s --settings '{"plugins":{"swarm":{"enabled":false}}}'` (swarm off: no fan-out; `--mode auto` lets it edit; never `--remote-agent`, `acp`, `mcp`) |
| Login files (under HOME) | `.codex/auth.json` (ChatGPT login; `codex login --device-auth` in `harness_login.sh`) | `.cursor/auth.json` (+ `cli-config.json` with `authInfo`) | `.gemini/` credential files: **names verified in the stage 6 spike** (on macOS the login is in the Keychain; Linux storage must be read from a Linux login) |
| Usage event | `thread/tokenUsage/updated`: `params.tokenUsage.total` carries camelCase `inputTokens`, `cachedInputTokens`, `outputTokens`, `reasoningOutputTokens`, `cacheWriteInputTokens`, CUMULATIVE per thread. Use the last total or turn-boundary deltas (`codex_bridge.py:824–865`), NEVER sum updates. Input includes cached: cached → `tok_cache_read`, input minus cached → fresh input; output and cache-write map to their respective counters | final `result` object: `usage.inputTokens/outputTokens/cacheReadTokens/cacheWriteTokens` (observed 2026-11-30) | final object: `usage.input_tokens/output_tokens/thinking_tokens/cache_read_tokens` (observed 2026-11-30) |
| Transcript kept | `~/.codex/sessions/**.jsonl` in the task's HOME + redacted `stdout.log` (the init writes every app-server notification it receives as one JSON line, the shape `--json` would have given) | `~/.cursor/chats/<id>/` + redacted `stdout.log` | `~/.gemini/antigravity-cli/conversations/` + redacted `stdout.log` |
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

`docker run` as §4.5 with the harness image, `--network cortados-tasks` + the ledger's IP (§4.7), caps = the harness's request, HOME = `<taskdir>/home`, mounts per
§4.3 (no task dir, no router, no pack), `--container-init` present in the image's `/opt/cortados/init.py` (a copy of the
init installed at image build, since the router checkout is not mounted) with `--cred /cred` → it copies
`credential_files()` from `/cred` into HOME (0600), then execs the harness argv with the prompt on stdin. The prompt is
`prompt.txt` as today, with the Stack brief prepended as text for Stack tasks (§5.5). Claude Code's directives
(`CHILD_DIRECTIVE`) are not used; a short `HARNESS_DIRECTIVE` states the facts the harness lacks: a steering note from
the owner's orchestrator may arrive as a new user message (prefixed as `steer.PREFIX` does today) and is guidance, never
a change of permissions; commit your work on the current branch; the acceptance command that will be run after you end;
the owned paths; GitHub is not reachable from here (D2: the repo is on disk, the push is the runner's).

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
  line that carried them is masked. **No write-back** to `cred_dir` (D3): rotated tokens in the task copy are discarded. The pilot measures lifetime; expiry is recorded as a **NEW owner decision**, never authority for automatic credential write-back in stage 6 or later.
- **Exposure**: the agent can read its own copy. It can send it only to allow-listed hosts: its own vendor (which issued
  it) and the provider (ours); there is no GitHub host to send it to (D2). The host's Keychain, the owner's
  `~/.codex`/`~/.cursor`/`~/.gemini`, the provider's config dir and other tasks' directories are not mounted.
- **The provider token**: as today (env + 0600 settings file), relayed by the proxy. It is per task where the runner
  already makes it so; the #76 broker token (stage 10) is per task by construction (§4.9).
- **GitHub (D2, decided 2026-12-01, replacing the earlier PAT recommendation)**: **no personal GitHub token in any
  container.** GitHub access from a container goes only through the #76 connector broker, which holds the host's
  existing credential (the Air's `gh` login) and exposes only the operations a task needs (§4.9 point 3). Acceptance
  commands in a container read the repo from its mount and need no GitHub access; pushes stay with the runner on the
  host (#161, `_PushSandbox`). Consequences: no GitHub host in any egress profile (§4.4), no `gh` in the image (§4.2),
  stages 0–4 need no GitHub access from inside a container, and a `gh`-based acceptance command (this repo's
  `scripts/tracker_check.py` runs `gh issue list`) runs **host-side** until #76 lands, then through the broker (§5.5).
- **Containers hold no long-lived credentials of any kind** (D2). The staged vendor login above is the **one named
  exception**, scoped to native-harness tasks (stage 5+): a per-task copy, deleted at the end, never placed in a Claude
  Code container (which authenticates only to the provider, with the runner-issued token). Whether that exception
  stands is **open** — §10 [ESCALATE] a — because the login files hold refresh tokens, which are long-lived by nature;
  stages 0–4 are unaffected either way.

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
   runs on the host. Gate containers run sequentially under the task’s HELD reservation (§4.7), never a new reservation or outside the ledger; release only after all end. Exit 0 all → PASS. Until stage 10 the `gh` check (`tracker_check.py`) runs ONLY from the host’s deployed, pinned `<router>` checkout in exec-hosts, never worker code. Worktree refs are bounded data inputs only; host cwd, imports and command selection remain trusted. A profile command that cannot run this way yields **`BLOCKED:host_check_untrusted`**, never host execution of worker code. Stage 10 replaces this with broker-mediated reads, not `gh` appearing in a network-less image (row 10 exam).
4. Writes `cstack/state/acceptance.json` in the stop gate's shape (`verdict`, `head` = the tested commit + tree,
   `mode: "post-hoc"`), so `_stack_push` and `read_acceptance` are unchanged: PASS → push by the #161 rules → archive;
   anything else → held with the reason in `workspace.json` and the export.

A native-harness Stack task gets the brief the SessionStart hook would have printed, obtained by running that hook's
command once on the host before launch and prepended to the prompt; `cstack/bundle.json` and `task.json` are written
by `stack.materialize` as today (for the record and the gate), unseen by the harness.

### 5.6 Steering, cancel, watch, export per harness

| | `claude` (host or container) | `codex` / `cursor` / `agy` |
|---|---|---|
| `steer_task` | unchanged: PostToolUse hook reads `steer.jsonl` in the mounted task dir, delivered at the next tool boundary (`steer_delivered` without a mode, as today) | **built (D6, stage 9)**; `meta.steer = true` for every harness. **Path of a note**: `steer_task` appends to `steer.jsonl` as today → the host runner copies each pending note into `<taskdir>/ctl/steer-in/<steer_id>.json` → the init (PID 1, which owns the harness process) delivers it by the harness's `steer_mode` at a **safe point** and writes `<taskdir>/ctl/steer-ack/<steer_id>.json {mode, at}` → the runner marks it delivered in `steer-delivered.jsonl` and logs `steer_delivered {steer_id, mode}`, so `task_status`'s pending / delivered counts work unchanged. **Modes.** `codex`: the harness runs under `codex app-server`; `in_turn` when the pinned version exposes an in-turn input method (the stage 5 spike checks `codex app-server generate-json-schema` for one); otherwise `interrupt_resume`: `turn/interrupt`, drain to `turn/completed` (as `codex_bridge._abandon_turn` does, bounded by its `INTERRUPT_S`), then `turn/start` on the same thread with the note as the user input — the model keeps its whole thread. `cursor` / `agy`: safe points, resume flags and event shapes are **UNVERIFIED** for these pins. Observing stdout does not pause an autonomous CLI. Stage 9 proves a real pause/ack or interrupt-after-tool-result synchronization with no lost/duplicated tool effect before enabling interruption. Cursor’s proposed `--resume <session_id>` is UNVERIFIED. agy documents NDJSON stdin (`--input-format stream-json`) and `--conversation/-r`, `--continue/-c` (`STATELESS-VENDOR-LANES.md:62–76`), but live input and resume semantics remain UNVERIFIED; prefer `in_turn` if proven. `restart_with_context` (original prompt + diff summary + note) requires proven safe interruption too. No guaranteed safe point → **[ESCALATE] that harness’s steering mode to the owner**, never silent refusal. Codex interrupt → drain → start fallback is supported by `codex_bridge.py:513–537` (completion drain follows); its in-turn input still needs the pinned spike. Usage follows §5.1: final cumulative total or boundary deltas per thread, never sum cumulative notifications; independent sessions may sum their final totals. **Events**: `steer_delivered {mode: in_turn \| interrupt_resume \| restart_with_context}`; `steer_failed:<reason>` (resume refused, no safe point before the run ended, ack missing) — the note **stays pending** and is reported in `task_status`, never dropped silently. A note that arrives after the run ended stays pending as for a Claude Code child (STEER-TASK [ESCALATE] 4). |
| `cancel_task` | marker + SIGTERM to the runner → `docker stop --time <grace>` → `docker kill` | same |
| timeout | `max_s` from container start → same stop path; `timed_out` in result | same; agy also gets `--print-timeout` so it ends itself first |
| `watch` | unchanged (task files, `last_output_at` from `stdout.log` growth); `queued` is a visible phase | same |
| export | `launch: container`, `isolation`, `container{}`; harness `claude` | plus `harness`, `harness_version`, `harness_model`, `usage`, `acceptance{mode: post-hoc, verdict}`, `egress_refused` |
| Office / live | `launch` and `harness` labels on the room | same |

### 5.7 Failure modes (fixed reasons; every one an event and an export field)

| Reason | When | Effect |
|---|---|---|
| `container_disabled` | the host's `container.enabled` is false or the block is absent (the default) | start refused; **never** a host run |
| `container_runtime_unavailable` | `docker version` fails or the daemon is down | start refused; **never** a host run |
| `image_pins_mismatch` / `image_missing` | label ≠ table hash / no image | start refused, naming `container_image.sh build` |
| `egress_unavailable` | the proxy container cannot be started or is unhealthy | start refused |
| `resources_exceed_host` | the task's request is larger than the host's whole budget (§4.7) | start refused, naming request and budget; nothing reserved |
| `connector_broker_unavailable` | a `connectors` container task (stage 10) and the #76 broker is down or refuses the task's token | start refused; **never** a host fallback |
| `queue_timeout` | the request did not fit within `queue_max_s` | task failed; ticket removed |
| `oom` | `inspect().OOMKilled` | task failed; memory cap named |
| `harness_disabled` / `harness_not_eligible:<criterion>` | switch off / `auto` criterion failed | start refused |
| `harness_auth` | refusal pattern not-signed-in (stderr or non-JSON stdout) within the first turn | task failed fast; live view flags `<vendor> login expired`; owner re-runs `harness_login.sh` |
| `model-unavailable`, `rate-limited`, `vendor-error`, `too-large` | the lane's existing fixed kinds, from the event stream | task failed; `rate-limited` also reported to scarcity |
| `harness_exit:<code>` | non-zero exit without a classified reason | task failed; redacted stderr tail |
| `FAIL:uncommitted`, `FAIL:owned_paths`, `FAIL:acceptance`, `BLOCKED:no_acceptance_command`, `BLOCKED:host_check_untrusted` | post-hoc gate | held, nothing pushed |
| `steer_failed:<reason>` | a steering note could not be delivered to a native harness (`resume_refused`, `no_safe_point`, `ack_missing`, `restart_failed`) | event logged with the steer id; the note stays pending and `task_status` shows it; the task continues (or has ended) |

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

The orchestrator's brief is the one input S1 sees; a brief that needs Claude-Code-only features (MCP connectors until
stage 10, the boundary hook's path rules, subagents) should not say `auto`. Steering is not such a feature any more
(D6): every harness takes a note, in its own mode. The provider never converts a per-turn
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
Keychain; **on the host until stage 10**, when the #76 broker gives a container the same connectors without any token
inside it, §4.9 — D8), sub-orchestrators (`caller_identity` ancestry and the cortados-route server; their workers may be
containers), host-operating tasks started with `isolation: "host"` (launchd, GUI capture, install scripts), tasks on a
`cwd` outside the task root. Everything else (≈ 9 in 10 recent tasks, scope §3) can move.

## 6. Security model

**Assets**: the owner's home and Keychain; the provider token; the staged vendor logins (native-harness containers
only); the host's `gh` login and the connectors' OAuth tokens (never in a container: held by the #76 broker from
stage 10, D2 / D8, and by the LaunchAgent path before); the broker's per-task token (stage 10); the shared clones and
other tasks' workspaces and task dirs; the host's processes and network (tailnet, LAN); subscription quota. **No
GitHub token of any kind is an asset inside a container** (D2).

**Boundaries, in order of trust**: (1) the container: PID/mount/network namespaces, cgroup caps, Docker's seccomp,
`--cap-drop ALL`, `no-new-privileges`, non-root user, read-only rootfs, pids limit — the process tree, filesystem view
and network of the task are owned by the host, not by convention; (2) the internal network + egress proxy: only
allow-listed hosts, per task, logged; (3) the env allow-list (a fixed list, not the runner's inherited environment:
closes the trust gap scope §2 noted); (4) inside Claude Code containers, today's controls stay as defence in depth
(permission classifier, boundary hook, Stack hooks); (5) the runner's post-hoc gate for native harnesses runs the
worker's code only inside a credential-less, network-less container. Until stage 10, GitHub checks execute only deployed pinned `<router>` code, reading worktree refs as data (§5.5); unsupported profile commands yield `BLOCKED:host_check_untrusted`. No host execution of worker code is permitted.

| Threat | Mitigation | Residual |
|---|---|---|
| Orphan compute after cancel (the #40 gap) | everything the task started is in the container's PID namespace; `docker kill` ends it | none |
| Reading the owner's files / Keychain / other tasks | not mounted; separate mount namespace | the shared clone (rw) of the task's own repo |
| Exfiltration | internal network has no route; the proxy allows named hosts only (no GitHub host, D2); DNS resolves container names only | data can go to the vendor serving the task, to the provider and, from stage 10, into a broker operation the task's allow-list permits (logged per call, outward ones approved exactly, §4.9) |
| Credential theft | a Claude Code container holds only the runner-issued provider token (and, stage 10, a per-task broker token revoked at the end); no GitHub token, no `gh`, no push credential; a native-harness container adds only the task's own copy of the staged vendor login, deleted at the end, fingerprints redacted | the staged login can be sent to its own vendor; that it is long-lived at all is §10 [ESCALATE] a |
| Steering note as an attack path | a note is text to the agent, never a permission (as `steer.py`): the init changes no mount, cap, network or allow-list for it; only the owner's session and a sub-orchestrator may write one (STEER-TASK's scope rule); the ack carries ids only | a note can mislead the agent, as any user message can |
| Forged acceptance record | native harness: the runner writes `acceptance.json` after the agent is gone; the gate runs in a fresh container | Claude Code tasks: the worker can write its task dir today; unchanged (pre-existing, tracked in #161's review notes) |
| Image supply chain | pinned versions and checksums in a reviewed table; label hash checked before every launch; built on the host from signed repos | the vendors' installers at build time |
| Proxy bypass | the proxy is router code with no credential; the task container cannot reach the Docker API (no socket) or change networks | a proxy bug |
| Memory/CPU exhaustion of the host | caps equal to the declared request, pids limit, a fixed VM reservation and a fixed host reserve (D5), request-sized admission under one lock so the sum of running requests never exceeds the budget | the VM's reservation is paid even when idle; the host-side bridges a containerised task's routed turns open are in the host reserve, not the VM (§9 R13) |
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

Prerequisite already met: the suite-isolation fix (tests read a throwaway `vendor-lanes.json`, force
`CORTADOS_SCARCITY_REFRESH=off` and guard `pty.fork` against every vendor CLI) is on main as **0635ce0 (#171)**, so
every stage's full-suite run opens no vendor CLI.

**This run builds stages 1 and 2 in parallel workers.** Their owned paths are disjoint by construction: stage 1 owns
`cortados_router/container_images.py` — a pure module (`load_table(path)`, `pins_hash(entry)`, `expected_label(image)`
for the label key `cortados.pins`; no `docker`, no I/O beyond reading the table) — and stage 2 **imports** it for
`image_pins_ok` rather than owning any pin logic. Until stage 1's branch merges, stage 2's tests use a fixture table
and the module's documented signatures above (CORE-13: another task's path is a dependency, named in both briefs).

| # | Stage | Scope | Owned paths | Acceptance command (verifier-run, on the Air) | Exam (red first) and live evidence |
|---|---|---|---|---|---|
| 0 | Prerequisites (**owner**) | §10 decided (D1–D8); install Docker Desktop on the Air (**VM 8 GiB / 7 vCPU**, D5; file sharing `/Users/4list`, auto-update off, start at login; "personal use" recorded, D1); `docker` from an ssh session works; `container.enabled` stays **false** until stage 2's live evidence | — | `ssh air docker run --rm debian:12-slim uname -r` prints a kernel and `ssh air docker ps -a --filter label=cortados.task -q` is empty | runbook `docs/runbooks/CONTAINER-HOST-SETUP.md` written by stage 1 from what was done, with D5's measurement and the 8 GiB + 1 CPU reserve and its reason |
| 1 | Spike (no router change) + the two pure modules | `Dockerfile` for `cortados-task` (no `gh`, D2); `scripts/container_image.sh`; `scripts/container_spike.sh`: identical-path mounts, a throwaway proxy in `--learn` mode, a 5-minute routed prompt; **orphan test** (`setsid env -i nohup sleep 100000 &` then `docker kill`); boot time, RSS at cap, turn latency vs host; **how many host-side provider bridges one containerised task opens** (D5, §9 R13); learned vendor endpoints for codex (cursor/agy if logins exist); `scripts/host_capacity_measure.py` (§3.4) run on the Air and its output compared with D5's numbers; `cortados_router/container_images.py` (pure: `load_table`, `pins_hash`, `expected_label`; label `cortados.pins`) | `integrations/container/**`, `scripts/container_image.sh`, `scripts/container_spike.sh`, `scripts/host_capacity_measure.py`, `cortados_router/container_images.py`, `docs/runbooks/CONTAINER-SPIKE-REPORT.md`, `docs/runbooks/CONTAINER-HOST-SETUP.md`, `tables/container-images.json`, `tests/test_container_images.py`, `tests/test_host_capacity_measure.py` | `bash -n scripts/container_spike.sh && test -s docs/runbooks/CONTAINER-SPIKE-REPORT.md && python3 -B -m unittest tests.test_container_images tests.test_host_capacity_measure` | exam: the table's schema and the pin-hash function (pure; a changed byte in an entry changes the label; the label key is `cortados.pins`); `host_capacity_measure` groups a fixture `ps` table by role exactly as D5 did and proposes reserve / VM / `max_containers` from fixture `hw.*` values; live: after the kill `ps -ax` on the host shows no `sleep`, `docker ps -a` is empty, boot < 5 s, peak RSS recorded, bridges-per-task recorded |
| 2 | Launch kind + request-sized admission | `isolation.py`; `container_capacity.py` (§4.7: requests table, memory budget `vm_memory − 512 − 128 MiB`, CPU budget `vm_cpus × cpu_overcommit − 0.25`, flock'd ledger, strict FIFO, 1 s re-check, dead-runner reclaim, lowest free IP index, `max_containers`); `exec_hosts.Host` `container` block (`enabled` default **false**, `vm_memory`, `vm_cpus`, `cpu_overcommit`, `host_reserve`, `requests`, `max_containers`, `queue_max_s`) + `isolation_default`; `_start_task`/`_prepare` validation and refusal matrix; `_run` branch; `--container-init`; `_stop_group`/`_recover`/`_child_group_alive` by name; `queued`; env allow-list; capability `isolation-container`; `--remote` field; `subagent_mcp` `isolation`; export fields (`request`, `ip_index`); daily prune. Imports stage 1's `container_images` for `image_pins_ok` | `cortados_router/isolation.py`, `cortados_router/container_capacity.py`, `cortados_router/exec_hosts.py`, `cortados_router/child_tasks.py`, `cortados_router/subagent_mcp.py`, `tables/container-requests.json`, `tests/test_isolation.py`, `tests/test_container_capacity.py`, `tests/test_child_tasks.py`, `tests/test_exec_hosts.py`, `tests/test_task_watch.py`, `tests/fixtures/fake-docker`, `docs/CONTAINER-PER-TASK.md`, `tables/exec-hosts.example.json` | `python3 -B -m unittest tests.test_isolation tests.test_container_capacity tests.test_child_tasks tests.test_exec_hosts tests.test_task_watch` then the full suite | exam: `docker run` argv built exactly (mounts, `--memory` = `--memory-swap` = `--cpus` = the request, the ledger's IP, env file, init argv); refusal matrix (`enabled` false → `container_disabled`; chrome/connectors/delegate/outside cwd/no block/pins mismatch/runtime down → fixed reasons, never a host spawn); a request over the budget → `resources_exceed_host` with nothing reserved; admission: requests sum ≤ budget, the oldest ticket admits first and a small ticket behind a large one waits (no backfill), a release is refilled on the next 1 s re-check, dead queued head (pid gone/start differs) removed before head selection, cancel `withdraw` removes its ticket; dead reservation and IP stay `reclaim_pending` after kill until `container_gone(task_id)` confirms by name, then reclaimed, the lowest free index 10..250 is taken, `max_containers` caps the count, `queue_timeout` removes the ticket; cancel → `stop` then `kill` by name; dead-runner recovery kills by name; deadline starts at run; `caller_identity` accepts the init marker and still refuses a claim env; live: with `enabled: true` on the Air a real `isolation: container` task ends `succeeded`, settles to `archive/`, is in `task-runs.jsonl` with its request; a mid-run cancel leaves no container and no process and frees its reservation; `watch_command` exits 0/1 right |
| 3 | Network policy | `egress_proxy.py`; `tables/egress-allowlist.json` (**no GitHub host in any profile**, D2); `ensure_network`/`ensure_egress`; clients registry; refusal log and export count; quiet-traffic env; `--learn` refused by the launcher | `cortados_router/egress_proxy.py`, `tables/egress-allowlist.json`, `cortados_router/isolation.py` (ensure_*: sequential after 2), `tests/test_egress_proxy.py`, `scripts/install_live_heartbeat.sh` (host card fields), `cortados_router/live_heartbeat.py` | `python3 -B -m unittest tests.test_egress_proxy tests.test_isolation tests.test_live_heartbeat` then the full suite | exam: a real stdlib proxy on 127.0.0.1 with a test allow-list: CONNECT to an allowed host reaches a local listener, a denied host gets 403 and a log line `(task, host, port)`, an unknown client IP is refused, the provider relay passes headers unchanged, the shipped `claude` profile contains no `github.com` / `githubusercontent.com` host; live: inside a task `curl -m 5 https://example.com` fails at once, **`git ls-remote https://github.com/4list233/CortadOS-Router` FAILS with one refusal line `(task, github.com, 443)` in the proxy log** (D2: GitHub is not in the allow-list; the task's own repo is on its mount), the boundary hook answers, the provider log shows the task's turns via the proxy |
| 4 | Stack in containers | Linux Node in the image; `stack.container_env` / `pack_node_linux` (or the mount); a `built-to-last` worker end to end; `tests/test_stack_push.py` for a container task | `cortados_router/stack.py`, `tests/test_stack.py`, `tests/test_stack_push.py`, `integrations/container/Dockerfile` (node layer), `docs/STACK.md` | `python3 -B -m unittest tests.test_stack tests.test_stack_push` then the full suite | exam: the container env carries `CSTACK_NODE` = the image path and no host path; hooks resolve; live: a `built-to-last` worker on a throwaway branch reaches PASS in the container and the runner pushes it |
| 5 | Codex harness (pins) | `harness.py` (contract + `codex` **on `codex app-server`**, §5.1: init drives initialize / thread/start / turn/start, records `thread/tokenUsage/updated`; the spike checks `codex app-server generate-json-schema` for an in-turn input method and fixes `steer_mode` = `in_turn` or `interrupt_resume`, delivery itself is stage 9); `harness_config.py`; `Dockerfile.codex`; `scripts/harness_login.sh`; `/opt/cortados/init.py` `--cred`; provider endpoints `harness-decision` / `harness-usage` (named harness only); `stack.post_hoc_gate` + `HARNESS_ROLES` (incl. the trusted pinned host `gh` check and `BLOCKED:host_check_untrusted`, §5.5); export fields; `subagent_mcp` `harness` | `cortados_router/harness.py`, `cortados_router/harness_config.py`, `cortados_router/provider/harness_api.py` (+ its route in `server.py`), `cortados_router/stack.py` (post_hoc_gate), `cortados_router/child_tasks.py` (harness branch; sequential after 2–4), `cortados_router/subagent_mcp.py`, `scripts/harness_login.sh`, `integrations/container/Dockerfile.codex`, `tests/test_harness.py`, `tests/test_harness_api.py`, `tests/test_post_hoc_gate.py`, `tests/fixtures/fake-codex`, `docs/HYBRID-HARNESS.md` | `python3 -B -m unittest tests.test_harness tests.test_harness_api tests.test_post_hoc_gate tests.test_child_tasks` then the full suite | exam: argv/env allow-list (an `OPENAI_API_KEY` in the runner's env never reaches the file); `thread/tokenUsage/updated` → `log_tokens`: fake emits multiple cumulative `params.tokenUsage.total` updates across interrupted/resumed turns; assert exact final total and cached/fresh split, no double counting; concurrent admission remains blocked while post-hoc gate containers hold the task reservation, then one release after all end; `harness_auth` from the fixed pattern; credential files copied in and deleted at end, fingerprints redacted; post-hoc gate: clean/dirty tree, owned-paths violation, acceptance pass/fail → `acceptance.json` shape `read_acceptance` accepts, push only on PASS; a modified worker `tracker_check.py` is NEVER executed on host, trusted pinned check reads refs only, unsupported host command → `BLOCKED:host_check_untrusted`; `meta.steer = true` and a note sent before stage 9 lands stays **pending** (never refused, never lost); live: a `harness: codex` worker with a trivial acceptance reaches PASS and is pushed; one with a failing acceptance is held |
| 6 | `auto` + cursor + agy (D4: `auto: true` for Codex only after one week of pinned runs) | `harness-decision` for `auto` (§5.2 step 2, §5.8 criteria); `cursor` and `agy` classes, images, login script branches, their egress lists from a learn run; stage-6 reconnaissance for agy’s Linux credential files and candidate input/resume flags; steering semantics, synchronization and event shapes remain UNVERIFIED until stage 9’s real pinned-version spike (prefer agy `in_turn` if proven; otherwise prove safe interruption and resume/restart, or [ESCALATE]) | `cortados_router/harness.py`, `cortados_router/provider/harness_api.py`, `integrations/container/Dockerfile.cursor`, `integrations/container/Dockerfile.agy`, `tables/egress-allowlist.json`, `tests/test_harness.py`, `tests/test_harness_api.py`, `tests/fixtures/fake-cursor-agent`, `tests/fixtures/fake-agy`, `docs/HYBRID-HARNESS.md` | `python3 -B -m unittest tests.test_harness tests.test_harness_api` then the full suite | exam: every §5.8 criterion refuses with its name; `auto` never returns `agy` with a zero ceiling; `auto` prefers the cheaper capable harness given fixed cached readings; cursor/agy usage objects map to `log_tokens`; live: one pinned turn per new harness on a throwaway branch |
| 7 | Per-turn tool rule (**parallel with 2–6**) | `tool_fit` in `routing.py`; `max_tools` in `vendor_lanes_config` (0–16, default 2); note text; docs | `cortados_router/provider/routing.py`, `cortados_router/provider/vendor_lanes_config.py`, `tests/test_vendor_tool_fit.py`, `docs/STATELESS-VENDOR-LANES.md` | `python3 -B -m unittest tests.test_vendor_tool_fit tests.test_provider_routing tests.test_cursor_vendor_lane tests.test_agy_vendor_lane` then the full suite | exam: a 20-tool turn never gets a vendor pair in auto; a 0-tool and a 2-tool turn do (switch on, admission otherwise met); a `tool_result` continuation never; `max_tools: 0` admits tool-less only; a `sub/cursor:` pin on a 20-tool turn is still served; a bad `max_tools` fails the lane closed |
| 8 | Opt-in trial, then owner decision | Seven-day OPT-IN trial after stage 9: `container.enabled: true`, `isolation_default: host`; orchestrators name `isolation: "container"`. Default flips only after report plus owner decision (D7); `scripts/container_trial_report.py` over `task-runs.jsonl` (success rate, duration p50/p90, OOM per request key, queue wait, refit of `tables/container-requests.json` from measured peak RSS, failure kinds, steer modes and `steer_failed` counts, $-eq per task via `standard_usage`) vs the host baseline | `scripts/container_trial_report.py`, `tests/test_container_trial_report.py`, `docs/runbooks/CONTAINER-TRIAL-2026-12.md` | `python3 -B -m unittest tests.test_container_trial_report && test -s docs/runbooks/CONTAINER-TRIAL-2026-12.md` | exam: fixture report incl. request refit; enabled trial keeps host default and default cannot flip before report plus owner decision; outcome: owner decision to keep, widen (Studio `max_containers: 2`, then the Pro after `host_capacity_measure.py`), or revert (`isolation_default: host`, no restart) |
| 9 | **Steering native harnesses** (D6) | FIRST a real pinned-version spike proves synchronization (pause/ack or interrupt-after-tool-result with no lost/duplicated tool effect), actual event shapes and resume for cursor/agy, and agy NDJSON live input (prefer `in_turn` if it works). These are UNVERIFIED beforehand; a fake alone is not proof. No guaranteed safe point → [ESCALATE] harness mode to the owner. The note path of §5.6: runner copies pending notes to `ctl/steer-in/`, reads `ctl/steer-ack/`, marks delivered, logs `steer_delivered {mode}` / `steer_failed:<reason>`; init's watcher + per-harness `steer` / `safe_point`; `codex` part (`in_turn` or `interrupt_resume` on the app-server thread) **after stage 5**; `cursor` / `agy` parts (candidate `in_turn`, `interrupt_resume` or `restart_with_context` selected ONLY from the real spike’s proven capabilities, never assumed `--resume` or a stdout-only safe point) **after stage 6**; usage follows §5.1 cumulative-thread accounting; `meta.steer = true` for every harness; `task_status` counts unchanged; **must land before stage 8's default flip** | `cortados_router/harness.py` (steer, safe_point, steer_mode), `cortados_router/child_tasks.py` (the ctl copy / ack loop, events; sequential after 5 and 6), `integrations/container/init.py` (the watcher), `tests/test_harness_steer.py`, `tests/fixtures/fake-codex` (app-server mode: records `turn/interrupt`, `turn/start` and any in-turn input it receives), `tests/fixtures/fake-cursor-agent`, `tests/fixtures/fake-agy` (record signals, `--resume <id>` and prompts), `docs/HYBRID-HARNESS.md`, `docs/STEER-TASK.md` (a section per harness) | `python3 -B -m unittest tests.test_harness_steer` then the full suite | exam: a note sent mid-run is delivered **in each mode**, acked with its mode, counted as delivered, and the fake's final transcript shows it; a note sent **mid tool call waits** for the safe point (the fake models the spike-proven synchronization protocol; observing a tool-result alone cannot authorize signaling); a failed resume yields `steer_failed:resume_refused` and the note **stays pending**; a note after the run ended stays pending; usage across a resumed thread uses final totals/deltas, not sums of cumulative updates; the ack of an unknown id is ignored and logged; live: **one steered codex worker** on a throwaway branch whose transcript shows the note and whose `task_status` shows `delivered: 1` |
| 10 | **Connectors in containers (depends on #76)** (D8) | `connectors` on a container task: the runner mints the per-task broker token at start and revokes it at the end; the task's MCP config names `http://cortados-egress:<port>/mcp/<server>` per named server; `egress_proxy` relays the broker port with scoped bearer, path confinement and trusted identity stripping/stamping (§4.9, provisional until approved), bodies unread; `tables/egress-allowlist.json` gains the broker destination; the §3.1 refusal of `connectors` for containers is lifted; `connector_broker_unavailable` at start when the broker is down or refuses the token; the LaunchAgent path stays for host tasks | `cortados_router/child_tasks.py` (connectors branch for containers; sequential after 4), `cortados_router/egress_proxy.py`, `tables/egress-allowlist.json`, `cortados_router/connectors_broker_client.py` (mint / revoke against #76's API; a fake in tests), `tests/test_connectors_container.py`, `docs/CONTAINER-PER-TASK.md` | `python3 -B -m unittest tests.test_connectors_container tests.test_egress_proxy` then the full suite | exam (against a fake broker): a `connectors: [github]` container task gets a token bound to its id and that list, its MCP config names only that server, a call to an unnamed server is refused by the fake with the token, the token is revoked at the end, the proxy relays the broker port without reading bodies and refuses it for a task whose client file names no connectors, a down broker → `connector_broker_unavailable` before `docker run` and no host spawn; live (once #76 is deployed on the Air): a reviewer task in a container reads one issue through the broker; the replacement tracker check uses broker-mediated reads with exact fixture results, no `gh` and no host execution of worker code, ending §5.5’s trusted host check; exam also proves relay path confinement, identity stripping/stamping and admin/secret exclusion under the approved #76 contract |

Dependencies: **0 → 1 → 2 → 3 → 4 → 5 → 6 → 9 → 8; 7 independent; 10 after 4 and after #76 is built** (D6: stage 9
before the default flip, so no task the default sends to a native harness is unsteerable; D8: stage 10 waits for the
broker, never substitutes a token in a container). Stages 1 and 2 run in parallel in this run (owned paths above).
Difficulty (for the orchestrator's briefs): 2, 5 and 9 are R3-class (many invariants of `child_tasks.py` touched; name
the start SHA and the refusal matrix in the brief; 9 touches process control inside the init); 3, 4, 6, 7, 10 R2; 1, 8
R1–R2. Each brief names: goal, start SHA, owned paths above, the acceptance command, the exam's assertions, the gates,
the role, and that no live `docker`/vendor call happens in tests.

## 8. Pilot plan on the Air

1. **Stage 0 (owner, one sitting)**: install Docker Desktop; Settings → Resources: **8 GiB / 7 CPU** (D5) / 64 GB
   disk, file sharing `/Users/4list`, auto-update off, start at login; confirm `docker version` from `ssh air`; nothing
   else changes on the Air (the provider, bot gateway and host children keep running; `container.enabled` stays false).
2. **Stage 1 spike (one builder task, `isolation: host` of course)**: build `cortados-task` on the Air; run the spike
   script; record in `CONTAINER-SPIKE-REPORT.md`: boot time, RSS at cap for a routed 5-minute Claude Code prompt against
   the 768 MiB `claude` request, turn latency vs a host task, the orphan test result, **the number of host-side provider
   bridges the task opened** (D5), `host_capacity_measure.py`'s output beside D5's numbers, the learned endpoint list for
   Codex (`chatgpt.com` backend, OpenAI auth hosts) and, where a staged login exists, cursor and agy; file-ownership
   check of files written into the workspace through virtiofs.
3. **Stages 2–4**: the owner flips `container.enabled: true` on the Air after stage 2's exam is green; opt-in only
   (`isolation: "container"` named by the orchestrator); the first real tasks are this repo's own build tasks for stages
   3–5, so the pilot eats its own output. Watch: `egress_refused` counts (an allow-list hole shows up as a refused host,
   never as a silent success — a GitHub refusal here is expected, D2), OOM kills **per request key** (an OOM-killed
   `claude-stack` worker is a sign the 1536 MiB request is too small, not that the host is short), queue waits and the
   reserved-vs-budget line of the heartbeat.
4. **Stage 5**: `harnesses.json` `codex.pins: true`; the first codex tasks are reviews (role reviewer: read-only output)
   on throwaway branches, then one worker with a trivial acceptance; staged-login lifetime observed.
5. **Stage 9** (after 5 and 6): one steered codex worker; then `codex.auto: true` after one week of pinned runs (D4).
6. **Stage 8**: seven days OPT-IN (`container.enabled: true`, `isolation_default: host`, orchestrators name `isolation: "container"`); report incl. request refit; only then owner decision whether to flip the default. Rollback at any
   point: `isolation_default: host`, `container.enabled: false` and `harnesses.json` switches off, read on the next
   start (no restart); `docker rm` of leftovers; the task dirs and workspaces are the same files a host task would have
   left.

Capacity during the pilot (D5): the Air keeps its **8 GiB + 1 CPU host reserve** for macOS, the provider and its bridge
pool, and the host children that have not moved (chrome, connectors until stage 10, sub-orchestrators); the **8 GiB /
7 vCPU VM** uses `vm_cpus × cpu_overcommit − 0.25` (always-running proxy; sub-orchestrator choice inside D5) and admits containers by request size — 7552 MiB and 6.75 CPU of budget, i.e. up to 6 plain `claude` tasks or
4 `claude-stack` workers at once, with no fixed slot count. The Studio takes no containers until stage 8's report says
the Air is stable, and then at most 2; the Pro none until `host_capacity_measure.py` has been run on it.

## 9. Risks

| # | Risk | Likelihood / impact | Mitigation |
|---|---|---|---|
| R1 | The 8 GiB VM leaves the host 8 GiB, but the provider's bridge pool alone measured 5.3 GiB (28 headless `claude`) + 1.1 GiB codex app-servers + 1.2 GiB Python on 2026-12-01, with 1.3 GiB already swapped and 3.8 GiB compressed: the reserve is tight before any container runs | **high** / medium | the reserve is fixed and sized from that measurement (D5), not from hope; the VM is 8 GiB, not the 6 GiB first proposed, only because the host children it replaces (2.0 GiB) leave; the bridge-pool cap (idle-bridge reap, §10 [ESCALATE] b) is the lever that shrinks the reserve to 6 GiB and grows the VM to 10 GiB; `host_capacity_measure.py` re-measures before any change; the trial report tracks swap and compressor beside queue wait |
| R2 | virtiofs is slower for `git status` and `unittest` than native APFS | high / low | measured in the spike; accepted as Anthropic's own devcontainer accepts it; tests' timeouts are the repo's, not the container's |
| R3 | A vendor's endpoint list changes; the allow-list blocks the harness | medium / medium | refusals are logged by host name; the fix is a table PR; the task fails visibly (`vendor-error`), never silently |
| R4 | Staged logins expire or rotate refresh tokens on use | medium / medium | `harness_auth` fails fast and is flagged in the live view; no write-back (D3); pilot expiry is recorded as a NEW owner decision, never an automatic policy change |
| R5 | Native harnesses ignore `owned_paths` during the run | high / low | the post-hoc audit refuses the whole result; roles limited to worker/reviewer/scout/planner; the container bounds everything else |
| R6 | The shared clone mounted rw lets a task damage other tasks' refs/objects | low / medium | `protect_clone` as today; recovery refs; revisit standalone clone + ro alternates after the trial if any incident |
| R7 | Codex's own sandbox (the app-server thread's `workspace-write`, Landlock) fails under Docker's seccomp | medium / low | spike decides `workspace-write` vs `danger-full-access`; the container is the boundary either way |
| R14 | `codex app-server` is an experimental API: the pinned version has no in-turn input method, or a bump changes `turn/interrupt` semantics | medium / low | `steer_mode` is fixed per pinned version by the stage 5 spike (`interrupt_resume` is the floor and needs only `turn/interrupt` + `turn/start`, which `codex_bridge` already relies on); a pin bump re-runs the spike's check before it is accepted |
| R8 | Docker Desktop updates change CLI behaviour | low / medium | auto-update off; `isolation.py` checks the server major; every CLI call in one module |
| R9 | The Air's ssh session cannot reach the Desktop socket | low / high for the pilot | stage 0 acceptance checks exactly this; Colima is the fallback runtime on the Air too |
| R10 | Queueing hides a capacity shortfall as latency; strict FIFO adds idle capacity while a large ticket waits | medium / low | `queued_s` in every export and the live view; the trial report's p90 queue wait is a go/no-go number; a request table too generous shows as a low reserved-vs-RSS ratio in the report and is refitted |
| R13 | **Host-side bridges per containerised task are not in the VM budget**: every routed turn of a container still opens a headless `claude` or `codex app-server` on the host (the provider's bridges, 5.3 + 1.1 GiB today with no cap), so admitting more containers grows the host reserve's load, not the VM's | high / medium | the stage 1 spike counts bridges per task (D5); the reserve already holds the measured pool; the bridge-pool cap ([ESCALATE] b) bounds it; until then `max_containers` on the Air is the owner's brake if swap grows during stages 2–4 |
| R11 | S1 scores a whole-task brief differently from a per-turn request | medium / medium | `auto` limited to R0–R2 and `outward` false; the routes row records band and reason; the shadow comparison in the trial report |
| R12 | A worker-writable `acceptance.json` in Claude Code containers (pre-existing) | low / medium | unchanged by this PRD; the native-harness path shows the runner-written alternative that a later change can adopt for all tasks |

## 10. Decisions (Decided 2026-12-01) and what is still `[ESCALATE]`

The owner (Forest) decided the seven questions the first version of this PRD escalated, plus connectors, on
2026-12-01. Each is written here as decided, with its reason; the sections above carry the consequences. Two
decisions (D2, D5) changed in a later owner note the same day and replaced the planner's recommendation.

- **D1 Docker Desktop's free personal tier on the Air: YES.** Personal use, recorded in the host runbook
  (`docs/runbooks/CONTAINER-HOST-SETUP.md`, stage 1). Colima stays the drop-in alternative if the posture changes.
- **D2 GitHub: NO personal GitHub token in containers** (changed: replaces the read-only PAT recommendation). GitHub
  access from a container goes **only through the #76 connector broker**, which holds the host's existing credential
  (the Air's `gh` login) and exposes only the operations a task needs. Reason: a token inside a container is a token the
  task can read and send; the broker keeps it on the host and logs each operation. Acceptance commands in a container
  read the repo from its mount and need no GitHub access; pushes stay with the runner on the host (#161,
  `_PushSandbox`). **Containers hold no long-lived credentials of any kind.** Consequences: no GitHub host in the
  `claude` egress profile (§4.4), `gh` leaves the `cortados-task` image (§4.2), stages 0–4 need no GitHub access from
  inside a container, `gh`-based acceptance commands (`scripts/tracker_check.py`) run host-side until #76 lands and
  through the broker after (§5.5). The conflict this opens with D3 is [ESCALATE] a below, not resolved here.
- **D3 Vendor logins staged as files by the owner, copied per task, no write-back: YES**, subject to the D2 conflict
  ([ESCALATE] a). Reason: the subscription login is what scarcity meters; an API key would bill an unmetered account.
- **D4 Codex first, pinned by name (stage 5); cursor / agy pins in stage 6; Codex `auto` after one week of pinned
  runs: YES.** Reason: Codex has the documented headless protocol the repo already drives and a pinned version; agy auto
  stays impossible while `ceiling_tokens.antigravity` is 0 (a separate owner decision).
- **D5 Capacity (changed): request-sized admission, no fixed slots.** Measured on the Air 2026-12-01 17:17 (§4.1:
  16 GiB / 8 CPU; bridges 5.3 GiB, app-servers 1.1 GiB, Python 1.2 GiB, wired 1.9 GiB, host children 2.0 GiB, swap
  1.3 GiB, compressor 3.8 GiB). **Air host reserve 8 GiB + 1 CPU, VM 8 GiB / 7 vCPU**; reserve 6 GiB / VM 10 GiB once
  the provider has a bridge-pool cap ([ESCALATE] b). Each task reserves a request `{memory_mib, cpus}` from
  `tables/container-requests.json` (claude 768 MiB / 1.0; claude-stack 1536 MiB / 1.5; codex 768 / 1.0; cursor 1024 /
  1.0; agy 1024 / 1.0; the trial refits them), overridable per host; caps equal the request; budget = `vm_memory` −
  512 MiB − 128 MiB, CPU = `vm_cpus × cpu_overcommit − 0.25` (default 1.0; sub-orchestrator choice reserving the always-running proxy, giving 6.75 CPU / six plain Claude tasks on the Air); a flock'd ledger with strict FIFO (no backfill), 1 s
  re-check, dead-runner reclaim, lowest free IP index 10..250; `resources_exceed_host` at start, `queue_timeout` at
  3600 s, `max_s` from `docker run`, never a host fallback (§4.7). Studio: `max_containers: 2`, VM 4 GiB / 2 vCPU, only
  after the Air trial. Pro: `max_containers` default 1 (range 1–2), VM size from `scripts/host_capacity_measure.py`
  run on the Pro, confirmed from that measurement, not assumed. Reason: the provider's bridges stay on the host
  whatever the children do, so the reserve is what was measured, and a cap equal to a declared request is the only way
  admission can be sound.
- **D6 Steering (changed): steering a native harness is BUILT, not refused.** New stage 9, codex part after stage 5,
  cursor / agy after stage 6, before stage 8's default flip. The note path, the three modes (`in_turn`,
  `interrupt_resume` at a safe point, `restart_with_context`), the events `steer_delivered {mode}` and
  `steer_failed:<reason>` (the note stays pending, never dropped silently) and the acceptance are §5.6 and §7 row 9;
  the first version's "no hook point" refusal reason is removed from §5.6 and §5.7. Reason: an unsteerable task is one
  the owner can only cancel, and the default flip (D7) would otherwise make such tasks common; Codex's app-server gives
  a live input path, and cursor/agy safe points, resume flags and event shapes remain UNVERIFIED until stage 9; no guaranteed synchronization point is an [ESCALATE] to the owner, never a silent refusal.
- **D7 Containers become the default only after the 7-day Air trial (stage 8): YES.** Opt-in per task until then.
- **D8 Connectors: a container gets the same connectors as a host task, through the #76 broker, over the egress
  proxy's allow-list.** The broker's endpoint is one allow-listed destination, relayed like the provider. Until #76 is
  built, `connectors` tasks stay on the host (today's LaunchAgent / Keychain path). New stage 10 depends on #76; the
  six points #76 must meet are §4.9. Reason: the connectors' OAuth tokens live in the login Keychain, which must never
  be in a container; the broker is already the approved design for sharing them.

### `[ESCALATE]` — still open (recommendation first)

- **(a) "No long-lived credentials of any kind" (D2) vs the staged vendor logins (D3).** The login files copied into a
  native-harness container hold refresh tokens, which are long-lived by nature; D2's sentence, read literally, forbids
  them. **Recommend**: keep D3 as the **one named exception**, scoped to native-harness tasks (stage 5+); the per-task
  copy is deleted at the end and is never placed in a Claude Code container (§5.4). **Alternative**: native harnesses
  wait until a broker-side credential path exists (the vendor CLI authenticating through #76, which no vendor CLI
  supports today, so this defers feature 1 indefinitely). Stages 0–4 are unaffected either way; stage 5's brief must
  not start before this is decided.
- **(b) The provider's bridge-pool cap (idle-bridge reap) that lets the Air reserve drop from 8 to 6 GiB and the VM
  rise to 10 GiB (D5).** A follow-up item outside this PRD: it changes `provider/bridge.py`'s lifecycle, not the
  container code. **Recommend**: file it as its own issue with the 2026-12-01 measurement (28 bridges, 5.3 GiB) as the
  baseline and a reap of bridges idle past the ordinary idle limit; the top-level orchestrator files the issue and
  links it from #60. Until it lands the Air runs with the 8 GiB reserve.

## 11. Sources

- This repository: `docs/CONTAINER-PER-TASK-SCOPE.md` (branch `scope-t20261201124837-f21b35e5`), `docs/STATELESS-VENDOR-LANES.md`
  (spike findings 2026-11-29/30: cursor-agent and agy headless flags, observed usage objects, Keychain finding),
  `docs/STACK.md`, `docs/STEER-TASK.md`, `docs/NESTED-TASKS.md`, `docs/AGY-LANE.md`, `cortados_router/child_tasks.py`
  (`_start_task`, `_prepare`, `_prepare_run`, `_run`, `_stop_group`, `_stack_push`, export), `workspaces.py`,
  `session.py` (`launcher_env`), `stack.py`, `exec_hosts.py`, `provider/routing.py` (vendor-lane admission),
  `provider/vendor_lanes_config.py`, `provider/vendor_lane.py`, `provider/text_tools.py`, `provider/codex_isolation.py`,
  `scarcity.py`, `core.py` (`log_route`, `log_tokens`), `tables/routing-table.json`; `steer.py` (the note store, the
  at-most-once flock pattern reused by the capacity ledger and the ctl ack), `provider/codex_bridge.py` (`codex
  app-server` driven over stdio: `thread/start`, `turn/start`, `turn/interrupt` and the `INTERRUPT_S` drain,
  `thread/tokenUsage/updated`; `SUPPORTED_CLI_VERSIONS`); issues #37, #40, #138, #161, **#76** (connector broker: the
  sixteen decisions of 2026-11-04/05, five risk classes, exact-call approval for outward actions, broker on the Air as
  its own macOS user; approved, not built — the dependency of stage 10 and the only GitHub path for a container, D2 /
  D8), #171 (suite isolation, 0635ce0).
- The owner's measurement of the Air, 2026-12-01 17:17 (`sysctl hw.memsize`, `hw.ncpu`, resident memory by role,
  swap and compressor): the numbers of D5, §4.1; reproduced by `scripts/host_capacity_measure.py` from stage 1.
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
  Kept for sandbox modes only; exec usage field names are NOT the app-server contract (§5.1). The harness itself runs `codex app-server` (D6), whose
  protocol this repo documents in `docs/PROVIDER-PLAN.md` P2 and `provider/codex_bridge.py`.
- Antigravity CLI: https://antigravity.google/docs/getting-started?tab=cli (install script, `agy -p`, Linux glibc ≥ 2.28).
- Claude Code network and sandboxing docs as cited in the scope document (quiet-traffic variables, devcontainer firewall).
