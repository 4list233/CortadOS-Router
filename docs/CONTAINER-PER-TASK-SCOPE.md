# One OS-owned boundary per child task: scope and feasibility

Status: **scope only, nothing built.** Written 2026-12-01 by child task `t20261201124837-f21b35e5` for the owner
(Forest) to approve. Answers the ask of 2026-10-26 recorded in `docs/S1-OUTCOME-LOOP.md` "Known containment limit"
(issue #40, closed without a build): Seatbelt is a syscall policy, not a process-ownership boundary, so a child that
`exec`s with an empty environment, its own session and `cwd=/` survives every userspace cleanup (kill-by-token,
`killpg`, workspace sweep). The fix the owner named was "a disposable VM or container per run, or a throwaway UID".

Everything here is read-only evidence from the three hosts (the Air directly, the Studio over ssh, the Pro from its
live heartbeat only: the Air holds no key for the laptop, by design) plus the task metadata under
`~/.config/cortados/tasks/*/meta.json` on the Air, and vendor documentation cited at the end. No install, no config
change, no vendor CLI or model call was made.

**Recommendation in one paragraph.** Use Apple's `container` (one lightweight Linux VM per container, Apache-2.0,
macOS 26+) as a new launch kind for routed child tasks, opt-in first and then the default on the Air and Studio for
every task that is not `chrome`, `connectors`, a host-operating task or a sub-orchestrator. Mount only the task dir,
the task's workspace, the router checkout and the Stack pack, at the same absolute paths inside the guest so every
settings file, hook command and `cwd` keeps working unchanged. Allow the guest to reach exactly two things through a
host-side allow-list proxy: the provider and GitHub. Cancel, timeout and recovery become `container stop/kill` by name,
which ends every process in the VM whatever it did to its environment. Reject macOS guests (two per host, 4 GiB+ each,
no Keychain anyway) and do not make Docker Desktop/OrbStack the primary (one shared Linux kernel, licence terms). Keep
the throwaway-UID design as the fallback for a host that cannot run `container` (a Mac still on macOS 15).

---

## 1. Inventory per host (read-only, 2026-12-01 12:49 Toronto)

| Host | Chip / cores | RAM | macOS | Disk free | Available RAM now | Virtualisation tooling found | Node | Role / load |
|---|---|---|---|---|---|---|---|---|
| **air** (default exec host) | Apple M2, 8 (4P+4E) | 16 GiB | 26.6.2 (25G83) | 79 GiB of 228 (34.6 %) | ~6.9 GiB; load 4.4; six `claude` children at 250–340 MiB RSS each | **none**: no `docker`, `orbctl`, `colima`, `limactl`, `tart`, `container`, `podman`; no Docker/OrbStack/UTM/Parallels app; no Homebrew. `kern.hv_support=1`, SIP on | none on PATH; Stack-pinned Node v22.23.5 at `~/.local/share/cortados-stack/node` | provider, bot gateway, live heartbeat, archive cleanup; 2 active + 128 held workspaces |
| **studio** (exec host, `gui: false`) | Apple M1 Max, 10 (8P+2E) | 32 GiB | **27.0.1** (26A434) | 130 GiB of 460 (28.1 %) | ~12.9 GiB; load 2.3; S1 scorer + S1 continuous, plus ChatGPT/Codex, Discord, Claude.app | **none** of the above; Homebrew present (`/opt/homebrew`) | v26.5.0 (brew) | S1 serving; `cortados-tasks/active` empty |
| **pro** (traveling client, `gui: true`) | Apple M5 Max | 48 GiB | **not read** (ssh refused: `Permission denied (publickey)` on every name/address; the laptop accepts no inbound key, as `exec-hosts.json` says) | 70.4 % free | ~10.5 GiB; load 4.8; the MLX local lane holds up to a 40 GiB budget when the owner is idle (`docs/LOCAL-RESOURCES.md`) | **not read** | — | origin of all 185 sampled tasks; local gate running |

Notes. (1) Apple `container` is "designed to run on macOS 26 or later"; macOS 15 is explicitly unsupported ("no plans to
fix issues found with macOS 15"). The Air qualifies. The Studio runs macOS 27.0.1: the project's release notes mention
macOS 27 only as CI runners, so support there is likely but **must be verified on the Studio** before stage 1. The Pro's
version must be read on the Pro (`sw_vers`). (2) No host has any container or VM runtime today; the first stage is an
install, which is an owner action. (3) The Air has no Homebrew and no system Node; Stack hooks already run on a pinned
Node the router installed, which is the pattern to repeat inside an image.

## 2. How a child task runs today (what a boundary must preserve)

From `cortados_router/child_tasks.py`, `workspaces.py`, `session.py`, `stack.py`, `steer.py` (line numbers of
`2d1ef18`):

- **Launch.** `_start_task` (child_tasks.py:2076–2477) validates, makes the task dir, calls `_prepare` (2616–2733), then
  spawns the runner detached: `Popen([python, -B, child_tasks.py, --run, <taskdir>, --lock-fd …], start_new_session=True)`
  (2409–2413). The runner `_run` (5770–5962) starts Claude Code at 5808: `Popen(spec["argv"], cwd=spec["cwd"],
  stdin=prompt.txt, stdout=stdout.log, stderr=stderr.log, start_new_session=True, preexec_fn=_child_record_writer)`, then
  polls for exit, cancel marker, deadline and steering deliveries, and on every exit path `_stop_group` (killpg TERM,
  grace, KILL). This one `Popen` is the plug-in point.
- **Argv and env.** `--settings-dir <taskdir> --run-id <id> --steer-dir <taskdir> -p … --output-format stream-json
  --permission-mode … --permission-prompts none`, plus `--orchestrator`, `--provider-url` and MCP flags.
  `session.launcher_env` (session.py:339–367) sets `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`/`ANTHROPIC_API_KEY`
  (the provider token, not the owner's login), `CLAUDE_CODE_SUBAGENT_MODEL=cortados`, `ANTHROPIC_CUSTOM_HEADERS`
  (`x-cortados-run-id`, boundary-hook, Office tags), `CORTADOS_TASK_ID/DEPTH/DELEGATE`. The rest of the environment is
  **inherited** from the runner after stripping `CLAUDECODE*` and Stack prefixes (2691–2697): HOME, PATH, the owner's
  shell variables. This is the trust level `provider/child_env.py` deliberately does not cover.
- **Files the child needs.** Inside the task dir: `prompt.txt`, `cmd.json`, `meta.json`, private `session-*.json`
  settings (hooks, env mirror, allowed tools, MCP servers), `steer.jsonl`/`steer-delivered.jsonl`, `cstack/`
  (bundle.json, task.json, state/) for Stack tasks, `children/` for sub-orchestrators, logs and `result.json`.
  Outside it: the workspace (`<root>/active/<id>`, a git worktree of the cached clone `<root>/repos/<name>` or a plain
  folder), the router checkout (the hooks are absolute commands: `python3 -I -S -B <router>/cortados_router/steer.py
  --hook <taskdir>`, likewise `boundary_hook.py`, `subagent_mcp.py`) and the Stack pack (`pack_home`, Python 3 and
  Node ≥ 22 hooks, `CSTACK_NODE` = the pinned node binary).
- **Hooks that cross the boundary.** The PreToolUse boundary hook POSTs `tool_use_id`s to the provider; the PostToolUse
  steer hook reads `steer.jsonl` in the task dir; Stack hooks read/write `cstack/state/`. All three must see the same
  files and reach the provider from inside any container.
- **State, cancel, watch.** `_state` (2936–2957) reads stub/meta/result and recovers under `runner.lock`;
  `_cancel_local` (4106–4152) writes `cancelled` and SIGTERMs the runner, which `_stop_group`s Claude's process group
  recorded in `child.json` (pgid + `ps lstart` identity, 5268–5310). `watch` (3429–3569) polls `task_status` and calls
  a task stalled after 30 min without change. None of this knows about processes that left the group with a clean
  environment: that is the gap.
- **Push.** `#161`: `workspaces.push_task_branch` (2960–3039) pushes a Stack worker's branch **from the router side**
  through `_PushSandbox` (a router-owned bare repo, alternates to the clone, isolated config/hooks/env). The child never
  holds push credentials. Unchanged by any option below.
- **Remote hosts.** One ssh call runs the same module `--remote`; ops `start/capabilities/steer/status/wait/list/
  cancel_many/cancel`; the host advertises `capabilities` (depth, delegate, start_id, …, stack, stack-task-file,
  stack-push, review). A new launch kind is one more capability, checked before anything is sent.
- **Settle.** `workspaces.settle` (1460–1509) moves `active/<id>` to `archive/` (pushed) or `held/` (unpushed, recovery
  refs written first). It runs on the host after the child is gone; it does not care what ran inside.

## 3. The task sample (metadata only, Air, `~/.config/cortados/tasks`)

385 entries; 185 carry `meta.json` (the rest are stubs and lock files). All 185: host `air`, launch `spawn` (184) or
`launchd` (1: the only `connectors: ['notion']` task), `chrome: false`, origin device the Pro, `max_s` 10 800 (181) or
21 600 (4 sub-orchestrators). Depth: 13 depth-1, 11 depth-2 workers, 3 `delegate: true`. Stack: 10 (`built-to-last`:
6 workers, 3 reviewers, 1 bug-fix worker). Orchestrator pin: `cortados` 69, `claude-opus-5-5` 60, `gpt-6.1-sol` 41,
`opus` 8, `sonnet` 4, `fable` 1. Permission mode: `auto` 174, `acceptEdits` 4, `plan` 3, `dontAsk` 2.

Workspace kind: **repo ≈ 110** (CortadOS-Router on `main` 38 and on 10 feature branches; `Ai-Coding-std-workflow`
12), **folder 33**, none 4. `cwd` is the task's own router-made workspace in 177 of 185 (`~/CortadOS/active/<id>`;
3 on `held/<id>`, 1 on `/tmp`, 4 empty). Durations: median 16 min, p90 56 min, max 269 min. Concurrency (from
`started_at` and `result.json.ended_at`): **peak 12 simultaneous tasks on 2026-11-22**, 7 on 11-23, 5 on 11-30,
otherwise 1–2 per day.

Classification for the boundary (by metadata and title; titles name the task's nature):

| Kind | Count (of 185) | Where it must run | Why |
|---|---|---|---|
| Routed build / review / research task on a router-made repo or folder workspace | ≈ 165 | **container** | Needs: Claude Code, git, python3, Node 22 (Stack), the provider, GitHub reads. Nothing macOS-specific. |
| Stack worker / reviewer (`profile` set) | 10 (within the above) | **container** | Hooks are Python 3 + Node ≥ 22 from the pack; acceptance commands are the repo's own (`python3 -B -m unittest …`); the push is router-side. |
| Sub-orchestrator (`delegate: true`) | 3 | **host in stage 1** | `caller_identity()` decides depth from the runner in the caller's **process ancestry** (`ps`); inside a VM the runner is not an ancestor, so `start_task` would be refused. Its workers are started by the host and can be containers. See §7.7. |
| Host-operating tasks (office deploy / `launchctl print` / agy and cursor GUI capture / install scripts) | ≈ 12–15 by title (#77 ×6, #144 ×6, Strata prep) | **host** | They operate launchd, GUI, the login Keychain or vendor CLIs on this machine. Must be started with an explicit `isolation: "host"`. |
| `connectors` (login Keychain OAuth, launched in the `gui/<uid>` launchd domain) | 1 | **host** | The Keychain and the LaunchAgent path do not exist in a guest. |
| `chrome: true` (login mode, real Chrome) | 0 in sample | **host** | Same, plus Chrome itself. |
| Task on a `cwd` outside the task root (`/tmp`, another task's `held/` dir) | 4 | host by default; container if the owner opts in | The dir can be mounted, but it is outside the router's ownership rules. |

So roughly nine in ten recent tasks can move. The ones that cannot are exactly the ones that need the owner's desktop
session, and for those the existing controls (boundary hook, Stack hooks, env stripping) remain the boundary.

## 4. Options compared

### (a) Apple `container`: one lightweight Linux VM per container

Facts (github.com/apple/container, release 1.7.1 of 2026-11-06, signed installer `.pkg`, Apache-2.0): "it runs a
lightweight VM for each container that you create"; "boot times that are comparable to containers running in a shared
VM"; defaults **1 GiB RAM and 4 CPUs** per container (`--memory`, `--cpus`; overcommit is allowed and not rejected);
"memory pages freed to the Linux operating system by processes running in the container's VM are not relinquished to
the host" (so a VM grows to its cap over a long task and stays there); bind mounts `--volume <host>:<guest>` /
`--mount`, named volumes, `--tmpfs`; `--user name|uid[:gid]`, `--rm`, `-d`, `container stop --time <s>` (default 5 s,
SIGTERM then kill), `container kill`, `container stats`; vmnet networks, `container network create` makes a network
"isolated from one another" (no connectivity between networks), per-container IPs and an embedded DNS; the host is
reachable from a guest (documented `host.container.internal` recipe); **no egress filtering or network policy of its
own**; the guest kernel is downloaded on `container system start` from the Kata Containers release
(`kata-static-4.3.1-arm64.tar.zst`, `vmlinux-6.18.56`); services run as the user through launchd/XPC
(`container-apiserver`, `container-network-vmnet`, one `container-runtime-linux` helper per container); `sudo` only for
optional DNS-domain setup. Nested virtualisation needs M3+ (irrelevant here). macOS 26+ only.

| Dimension | Assessment |
|---|---|
| Isolation | **Strongest practical**: separate kernel, separate memory, only the mounted paths exist; an env-cleared `setsid` orphan is still inside the VM and dies with it. Equivalent to a per-task VM at container weight. |
| Start-up | ~1–3 s (sub-second claimed by Apple, "comparable to containers in a shared VM"); the kernel is cached after the first start. |
| Per-task RAM | Cap chosen at launch; **budget the cap, not RSS** (see above). Proposal 2 GiB (Claude Code's documented minimum is 4 GB, but measured RSS on the hosts is 250–340 MiB; 2 GiB leaves room for git, Node hooks and `unittest`). |
| What breaks | Everything macOS-only: `osascript`, `launchctl`, `open -a`, `security`, `sandbox-exec`, Keychain, the vendor CLIs' logins (cursor-agent, agy, codex), Chrome, connectors. Stack hooks: **work** (Python 3 + Linux Node 22 in the image; see §7.6). Git push: unaffected (router side). `gh`/git over https to **private** repos (`cortados-stack`, `Ai-Coding-std-workflow` are private; `CortadOS-Router` is public) needs a credential in the guest. Case-sensitive guest filesystem over a case-insensitive APFS mount (the exec-hosts comment already warns about `~/cortados` vs `~/CortadOS`). virtiofs is slower than native disk for `git status`/test runs: acceptable (Anthropic's own devcontainer takes the same hit). |
| Maintenance | One arm64 OCI image (Debian 12 slim + `claude-code` from Anthropic's signed apt repo pinned to a version + Node 22 + python3 + git ≥ 2.31 + ripgrep), rebuilt weekly by a scheduled job, pinned by digest per host. `container` itself has shipped CLI-breaking changes in 1.6.0, 1.6.1 and 1.7.1: pin the version and keep every CLI call in one module. |
| Licence / cost | Apache-2.0; no fee; no login. |
| Install footprint | Signed pkg, user-level launchd services, a ~100 MB kernel archive download from GitHub on first start. |

### (b) Docker Desktop / OrbStack / Colima (containers sharing one Linux VM)

| Dimension | Assessment |
|---|---|
| Isolation | OS-owned but **shared-kernel**: namespaces + cgroups + seccomp inside one Linux VM. Killing the container kills its PID namespace (closes the orphan gap). A kernel escape reaches every other task's container, not the Mac. |
| Start-up | Milliseconds per container once the VM is up; the VM boots in 20–60 s and stays resident (2–8 GiB). |
| Per-task RAM | Only the process RSS plus a cgroup cap; much denser on the 16 GiB Air (the 12-task peak would fit). |
| What breaks | Same Linux-only set as (a). |
| Maintenance | The image **and** a Linux VM/distro to update; Docker Desktop and OrbStack are GUI apps with daemons in the login session; Colima/Lima run as user launchd jobs but need Homebrew (absent on the Air). |
| Licence | Docker Desktop: free only for personal use, education, or companies under 250 employees **and** under US$10M revenue, otherwise Pro/Team/Business (~US$9–24/user/month). OrbStack: free for personal use, **US$8/user/month** for commercial use. Colima (MIT) and Lima (Apache-2.0): free. |
| Verdict | Acceptable fallback if density on the Air outweighs per-task kernels; not the primary because the boundary the owner asked for is per task, and (a) gives that at similar weight. |

### (c) Tart / Lima: full VMs (Linux or macOS guests)

Facts: Tart 2.42.0 (2026-11-17) is now **owned by OpenAI** (repository `openai/tart`, LICENSE "Copyright 2022-2026
OpenAI", **FSL-1.1-ALv2**: free for any purpose other than a competing product/service, each version becoming
Apache-2.0 two years after release); runs macOS and Linux guests from OCI registries (`tart clone`, `tart run`),
`--dir` virtiofs sharing, `--net-softnet` for stricter isolation ("not possible to access the host"). Lima (Apache-2.0,
Linux Foundation) runs Linux guests only, `vz` driver by default on macOS ≥ 13.5, virtiofs, Rosetta, cloud-init on
first boot (1–2 min) and 10–30 s thereafter. Apple's Virtualization framework refuses a **third concurrent macOS
guest** per host (framework error; EULA §2.B(iii)); Linux guests have no such cap.

| Dimension | Linux guest per task | macOS guest per task |
|---|---|---|
| Isolation | Same as (a) (separate kernel), heavier image | Separate macOS kernel, but **no Keychain/Chrome/connectors of the owner** inside either, so the host-only kinds stay host-only anyway |
| Start-up | 10–40 s (full distro boot) | 30–90 s |
| Per-task RAM / disk | 1–2 GiB+, 2–8 GB disk image per VM | ≥ 4 GiB, 30–50 GB disk each |
| Concurrency | Unlimited | **2 per host**, hard |
| Breaks | Same as (a) | Keeps macOS tools (`launchctl` inside the guest only), loses Keychain-bound CLIs |
| Maintenance | Distro image + the tool | macOS updates inside golden images; the heaviest option |
| Licence | Tart FSL (free for this use; policy risk: owned by a competitor of the model vendors the router routes to), Lima Apache-2.0 | same, plus the macOS EULA cap |
| Verdict | **Fallback for a host that cannot run `container`** (macOS < 26) | **Rejected** |

### (d) Throwaway macOS user (UID) per task

Mechanics: `sysadminctl -addUser` / `dscl` (root), a fresh home, run the child as that user, end it with `pkill -U
<uid>` and `launchctl bootout user/<uid>`, then `sysadminctl -deleteUser`. A process cannot change its own UID, so
**kill-by-UID is a complete set**: this closes exactly the lingering-compute gap. The boundary is DAC permissions, a
separate Keychain, TCC and launchd domain; the kernel, filesystem namespace and network are shared.

| Dimension | Assessment |
|---|---|
| Isolation | Weakest of the four for reads (the user can read every world-readable file, including the owner's home where its mode allows), medium for writes (only its own files and the paths granted), **no network boundary unless pf rules match on `user <uid>`** (pf does support per-UID rules for locally generated packets; root config change). |
| Start-up | 1–3 s; zero RAM overhead. |
| What breaks | Keychain-bound CLIs (chrome, connectors still host-only); `open -a`/Apple Events (no GUI session); otherwise every macOS tool works, Stack hooks work unchanged, Python/Node from the owner's `~/.local/share` need to be readable (they are). Worktree ownership: `active/<id>` and `repos/<name>/.git/worktrees/<id>` are the owner's; ACLs or a per-task clone are needed. |
| Maintenance | None for images; a **root helper** (LaunchDaemon with a narrow create/kill/delete interface) is new privileged code: the main risk of this option. FileVault/secure-token: a headless user without a secure token is fine. UID recycling: use a high range and delete the home. |
| Licence | none |
| Verdict | **Fallback where `container` is impossible**, and a possible stage-0 stopgap for the Pro. Not the primary: the owner asked for an OS-owned boundary around compute **and** effects; this one bounds compute well and effects weakly. |

### Side-by-side

| | (a) Apple `container` | (b) shared-VM containers | (c) Linux VM per task | (c') macOS VM per task | (d) throwaway UID |
|---|---|---|---|---|---|
| Closes the orphan gap | yes (VM dies) | yes (PID ns dies) | yes | yes | yes (UID set) |
| Separate kernel per task | yes | no | yes | yes | no |
| Filesystem visible to the agent | mounts only | mounts only | mounts only | its own disk | everything world-readable |
| Network policy | add proxy + guest firewall | add proxy + VM firewall | softnet / proxy | softnet / proxy | host pf per UID |
| Start | ~1–3 s | ms (+VM once) | 10–40 s | 30–90 s | 1–3 s |
| RAM per task | cap (2 GiB proposed) | RSS | 1–2 GiB+ | ≥ 4 GiB | RSS |
| Concurrency limit | RAM | RAM | RAM | **2** | none |
| macOS-only tools | no | no | no | yes (no Keychain) | yes |
| Stack hooks (Node 22 + Py3) | yes, in image | yes, in image | yes | yes | yes |
| Router-side push (#161) | unchanged | unchanged | unchanged | unchanged | unchanged |
| chrome / connectors | host only | host only | host only | host only | host only |
| Licence | Apache-2.0 | Docker: conditional; OrbStack: paid for business; Colima: MIT | Tart FSL / Lima Apache | same + EULA | none |
| macOS needed | 26+ | any recent | 13.5+ | 13+ | any |
| New privileged code | none (user-level services) | daemon in login session | none | none | **root helper** |

## 5. Concurrency: how many agent VMs each host can hold

Sizing rule for (a): a VM is charged its **cap** (freed guest memory is not returned to the host), and the host keeps
what it already uses. Proposed cap 2 GiB / 2 vCPU per task (Apple's default is 1 GiB / 4 vCPU; Claude Code's documented
minimum is 4 GB, the measured RSS here is 0.25–0.34 GiB; `container stats` during the spike settles the number).

| Host | RAM | Already used (today's reading) | Reserve for macOS + router services | Room for VMs | VMs at 2 GiB | CPU check (2 vCPU each, no overcommit) |
|---|---|---|---|---|---|---|
| air | 16 GiB | ~9 GiB (provider, bot gateway, six host children, desktop) | 2 GiB | ~5–7 GiB | **3** (4 at the limit; 2 while the Air also runs host children) | 8 cores → 4 |
| studio | 32 GiB | ~19 GiB (S1 scorer + continuous, ChatGPT/Codex, Discord, Claude.app) | 3 GiB | ~10–13 GiB | **5–6** (10 if the desktop apps are closed) | 10 cores → 5 |
| pro | 48 GiB | 37 GiB when the MLX lane holds its 40 GiB idle budget; ~10 GiB otherwise | 8 GiB (`docs/LOCAL-RESOURCES.md`) | 2–8 GiB with models loaded; ~30 GiB without | **1–4 with the local lane loaded, 15 without**; it travels and is the owner's desktop | 16+ cores: not the limit |

The observed peak of **12 simultaneous host children** on the Air (2026-11-22) does not fit as 2 GiB VMs. Per-host
**slots** with a `queued` phase (the mechanism the chrome lock already uses) are part of the design; the Studio becomes
the natural overflow host. macOS guests are capped at 2 per host regardless of RAM, one more reason (c') is rejected.

## 6. Network policy

Goal: a guest reaches **the provider and GitHub, nothing else**. `container` has no egress policy, so it is built from
three parts, two of which the owner controls from outside the VM:

1. An isolated `container network create cortados` network (no connectivity to other networks or containers).
2. A **host-side allow-list proxy** (new stdlib module, ~200 lines, or a mode of the provider) bound to the vmnet
   gateway address only, HTTP CONNECT/forward for an exact host list: the provider (relayed to its `127.0.0.1:8432`
   on the Air, or the host's configured `provider_url` elsewhere), `github.com`, `api.github.com`,
   `objects.githubusercontent.com`, `codeload.github.com`; optionally `raw.githubusercontent.com`. The guest gets
   `HTTPS_PROXY=HTTP_PROXY=http://<gateway>:<port>`, `NO_PROXY=<gateway>`, `ANTHROPIC_BASE_URL=http://<gateway>:<port>/`
   (the proxy relays to the provider, so the provider keeps its loopback binding), and Claude Code's quiet switches:
   `DISABLE_AUTOUPDATER=1`, `DISABLE_TELEMETRY=1`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, `DISABLE_UPDATES=1`.
   Claude Code honours these variables (its network docs list the hosts it otherwise contacts: `api.anthropic.com`,
   `downloads.claude.ai`, Datadog intake, `raw.githubusercontent.com`, `registry.npmjs.org` for plugins); with a
   custom `ANTHROPIC_BASE_URL` the model traffic goes to the gateway, and WebSearch/WebFetch are executed by the
   provider's backend, not in the guest.
3. An **in-guest nftables allow-list** set by the image entrypoint as root before dropping to the agent UID (the design
   of Anthropic's own `.devcontainer/init-firewall.sh`): permit only `<gateway>:<proxy port>` and the gateway's DNS;
   drop everything else. The agent runs as an unprivileged user and cannot undo it.

Optional belt-and-braces: host `pf` rules on the vmnet bridge restricting the `cortados` subnet to the proxy port
([ESCALATE]: a root configuration change on each host). The boundary hook keeps working: it POSTs to
`ANTHROPIC_BASE_URL/v1/cortados/boundary/check`, which the proxy relays like every other provider call.

## 7. Proposed design

### 7.1 Where it plugs in

- `start_task` gains `isolation: "container" | "host"` (default from the host's entry). `exec-hosts.json` gains per
  host: `"container": {"image": "<ref>@sha256:…", "memory": "2g", "cpus": 2, "slots": 3, "network": "cortados",
  "proxy_port": …, "node": "/opt/node22"}` and `"isolation_default": "host" | "container"`. Field validation in
  `exec_hosts.Host` as today; a host without the block refuses `isolation: "container"` by name.
- `_prepare` records `isolation` in `cmd.json`; refuses `container` for `chrome`, `connectors` and `delegate` (stage 1),
  and for a `cwd` outside `<root>/active` unless the owner opts in.
- New stdlib module `cortados_router/isolation.py`: `ContainerLaunch(spec).argv()` builds the `container run` line,
  `stop(name, grace)`, `kill(name)`, `exists(name)`, `stats(name)`, `prune(prefix, older_than)`; the `container` binary
  path is configuration, so tests use a **fake `container`** exactly as they use a fake `claude` and fake `launchctl`.
  Every CLI call lives here (the tool has had CLI-breaking minors).
- `_run` (child_tasks.py:5808): when `spec["isolation"] == "container"`, the `Popen` runs
  `container run --rm --name cortados-<task_id> --network cortados --cpus N --memory Xg --user 1000:1000
  --volume <taskdir>:<taskdir> --volume <workspace>:<workspace> --volume <router>:<router>:ro
  --volume <pack_home>:<pack_home>:ro --volume <linux node>:<pack_node dir>:ro --tmpfs /tmp --env … <image>
  <in-image claude> <the same argv tail>` with the same stdin/stdout/stderr files. **Identical paths inside and
  outside** keep `session-*.json`, every hook command, `--steer-dir`, `cstack/` and `cwd` valid without rewriting.
  `child.json` records the container name beside the CLI's pgid.
- Cancel/timeout: `_stop_group` becomes `container stop --time <grace> cortados-<id>` then `container kill`, then the
  CLI group as today. `_recover` (dead runner) looks the name up with `exists()` and kills it. The orphan case is
  closed: whatever a process did to its environment, it is inside the VM.
- `capabilities` gains `isolation-container`; `--remote start` carries `isolation`; the requester checks the capability
  before sending, as for `stack`.
- Daily cleanup prunes `cortados-*` containers older than the task cap; the live heartbeat's host card reports
  `container system` health and running VM count; the Office shows `launch: container`.

### 7.2 Image

`integrations/container/Dockerfile`: `debian:12-slim` (arm64) + `claude-code` from Anthropic's signed apt repository,
pinned to one version (host `claude --version` is 2.1.333 today; the image's pin is tracked in `exec-hosts.json` by
digest) + Node 22 (pinned tarball, installed at the path the Stack expects or mounted) + `python3` (stdlib is all the
router and its hooks need) + `git` ≥ 2.31 + `ripgrep` + `ca-certificates` + `nftables` + an entrypoint that sets the
firewall and drops privileges. No `gh` unless [ESCALATE] 4 grants a token. Built by `container build` on the Studio or
pulled from GHCR; rebuilt weekly by a scheduled job that opens a PR with the new digest rather than flipping it live.
Fresh `HOME` inside the guest at `<taskdir>/home` (mounted with the task dir), so `~/.claude` transcripts and
`.claude.json` stay with the task for the run export and never touch the owner's `~/.claude`.

### 7.3 Mounts (and nothing else)

| Mount | Mode | Why |
|---|---|---|
| `<taskdir>` | rw | prompt, settings, steer files, `cstack/state`, logs, guest HOME |
| `<root>/active/<id>` | rw | the workspace |
| `<root>/repos/<name>` | **ro** | the shared object store (see below) |
| `<router>` | ro | hook scripts, `subagent_mcp.py` (host-side identity for stage 1 stays on the host) |
| `<pack_home>` | ro | Stack hooks and briefs |
| Linux Node 22 dir | ro | mounted over the `pack_node` directory path, so `CSTACK_NODE` stays an absolute executable |
| `/tmp` | tmpfs | scratch |

Repo workspaces: today's worktree `.git` file points into `<root>/repos/<name>/.git/worktrees/<id>` and commits write
objects into the shared clone, which would need the clone mounted **rw** and expose every other task's refs to the
agent. Proposed instead (decision 6): container tasks get a **standalone clone with alternates** (`git clone
--reference <root>/repos/<name> --dissociate=no`, objects read from the ro mount, writes local), created by a
`standalone=True` path in `workspaces.prepare`. `settle` already assesses a repo by its own state; `push_task_branch`
reads the tested commit from the task's repository and must accept a clone as it accepts a worktree (one focused test).

### 7.4 Lifecycle

`start_task` → `_prepare` (slot check: at the host's `slots`, phase `queued` as the chrome lock does; never a silent
fall back to the host) → runner: workspace (host) → `container run` (guest) → logs stream to `stdout.log`/`stderr.log`
through the CLI → exit → `--rm` → `settle` (host, unchanged) → run export (unchanged) → index. Cancel: marker +
SIGTERM → `container stop`/`kill` by name. Timeout: same path. Steer: unchanged (`steer.jsonl` is in the mounted task
dir; the guest's hook reads it). Watch and stall detector: unchanged (they read task files and `last_output_at`).
Boundary hook: unchanged in logic; `realpath` now resolves inside the guest, where a symlink to a host path outside the
mounts simply dangles.

### 7.5 Routed children only

The guest holds the provider token (as today) and nothing else: no Keychain, no `~/.config/cortados`, no ssh agent, no
GitHub credential unless [ESCALATE] 4. `chrome` and `connectors` are refused with `isolation: container` and keep the
LaunchAgent path.

### 7.6 Stack

Hooks run in the guest on Linux Node 22 and Python 3 from the image; `CSTACK_*` env is unchanged; acceptance commands
run in the guest; `cstack/state/acceptance.json` lands in the mounted task dir, so `_stack_push` on the host reads it
exactly as now and pushes from the router side. `stack.json` gains a `pack_node_linux` (or the mount trick above).

### 7.7 Sub-orchestrators (stage 1: host)

`caller_identity()` reads the nearest runner's `meta.json` through the caller's **process ancestry**; a guest process
has no host ancestors, and the cortados-route MCP server would run inside the guest. Stage 1 keeps `delegate: true`
tasks on the host (their workers can be containers, since the host starts them). A later stage can give the guest a
per-task identity file minted by the runner and checked by a host-side MCP endpoint ([ESCALATE] 8).

### 7.8 Observability and tests

Tests: fake `container` binary (records argv, honours `stop`/`kill`/`ls`), fake image digest, `tests/test_isolation.py`
+ additions to `tests/test_child_tasks.py` (cancel kills by name; recovery with a dead runner; refusal matrix; slot
queueing) and `tests/test_workspaces.py` (standalone clone settle/push). Never a real `container` in tests. Live view:
VM count and `container stats` per host in the heartbeat.

## 8. Staged plan with acceptance checks

Every stage follows the standard: spec with the acceptance check → focused tests → full suite
(`python3 -B -m unittest discover -s tests -t .`) → review by a different task than the builder.

| Stage | Work | Acceptance check |
|---|---|---|
| 0. Prerequisites (owner) | Decide the [ESCALATE] list; read the Pro's macOS version; install `container` 1.7.x on the Air (and Studio, verifying macOS 27); `container system start` once. | On each host: `container run --rm debian:12-slim uname -r` prints a 6.18 kernel; `container ls -a` is empty afterward. |
| 1. Spike (no router change) | `scripts/container_spike.sh`: run the image with the §7.3 mounts and a 5-minute routed prompt through a throwaway proxy; measure boot time, RSS at cap, turn latency vs host. The **orphan test**: inside the task run `setsid env -i nohup sleep 100000 &`, then `container kill`. | The task completes; after the kill, `ps -ax` on the host shows no `sleep` and `container ls -a` shows nothing; boot < 5 s; peak RSS recorded. |
| 2. Launch kind | `isolation.py`, `cmd.json`/`meta.json` fields, `_run` branch, cancel/recover by name, slots + `queued`, capability, exec-hosts block, fakes and tests. | Focused tests + full suite OK; a real `isolation: container` task on the Air ends `succeeded`, settles to `archive/`, appears in `task-runs.jsonl`; a cancel mid-run leaves no container and no process; `watch_command` exits 0/1 correctly. |
| 3. Network policy | Proxy module, `cortados` network, image firewall, env switches. | From inside a task: `curl -m 5 https://example.com` fails at once; `git ls-remote https://github.com/4list233/CortadOS-Router` works; the boundary hook check answers; the provider log shows the task's turns via the proxy. |
| 4. Stack + repos | Standalone-clone workspaces, Linux Node for the pack, Stack worker end-to-end. | A `built-to-last` worker on a throwaway branch reaches PASS and the runner pushes it; `tests/test_stack_push.py` extended for a clone; full suite OK. |
| 5. Default flip + trial | `isolation_default: container` on the Air and Studio for routed spawn tasks; 7-day trial compared through the run export (success rate, duration, memory). | Trial report; owner decision to keep, widen (Pro) or revert. |

## 9. Owner decisions ([ESCALATE])

1. **Install Apple `container`** on the Air and Studio (signed pkg, user-level launchd/XPC services, a Kata kernel
   archive downloaded from GitHub on first start). Approve or name another runtime.
2. **Default policy**: opt-in per task through stage 4, then default-on for routed spawn tasks (recommended), or
   default-on from stage 2.
3. **Per-host caps**: proposed Air 3 × 2 GiB, Studio 6 × 2 GiB, Pro 2 × 2 GiB while the local lane is loaded; and the
   behaviour at the cap: **queue** (recommended), refuse, or fall back to the host (not recommended: a silent fallback
   is a weaker boundary nobody asked for).
4. **GitHub credentials inside guests**: none (public `CortadOS-Router` works; tasks on the private `cortados-stack` and
   `Ai-Coding-std-workflow` cannot fetch) **or** a fine-grained read-only PAT scoped to those repositories, injected
   per task as env. The push stays router-side either way.
5. **Egress allow-list contents** (provider + the GitHub hosts listed in §6) and whether to add host `pf` rules behind
   the in-guest firewall (a root configuration change per host).
6. **Repo workspace mode** in containers: standalone clone with a read-only shared object store (recommended) or the
   shared clone mounted read-write.
7. **The Pro**: its macOS version is unknown from here. If it is below 26, choose: Lima/Tart Linux VM fallback,
   throwaway-UID fallback, or no isolation on the Pro (today it runs zero tasks; it is the owner's desktop).
8. **Sub-orchestrators stay on the host in stage 1** (their workers are containers). Accept, or require the guest
   identity redesign first.
9. **Image provenance and drift**: Debian + Anthropic's apt repo, rebuilt weekly, digest pinned per host, bumps by PR;
   who approves the bumps, and whether the guest Claude Code version must equal the host's.
10. **Guest HOME and transcripts**: kept in the task dir and exported with the run (recommended) or discarded on tmpfs.
11. **Tart's licence posture** (FSL, owned by OpenAI) if option (c) is ever used as the fallback; Lima avoids the
    question.

## 10. What this does not change

The provider, S1, routing, the vendor lanes' Seatbelt profiles (`provider/vendor_sandbox.py`,
`s1/outcome/containment.py`), the boundary hook's rules, the Stack's hooks and acceptance gate, the router-side push,
the remote protocol's shape (one new op field and one capability), the Office and live views beyond new metadata.
Claude Code's own sandbox (bubblewrap on Linux) can additionally be turned on inside the guest later; it is defence in
depth, not the boundary.

## Sources

- Apple `container`: https://github.com/apple/container (README, `docs/technical-overview.md`, `docs/resource-usage.md`,
  `docs/volumes.md`, `docs/networking.md`, `docs/host-integration.md`, `docs/container-system-config.md`,
  `docs/command-reference.md`, releases 1.6.0 / 1.6.1 / 1.7.1).
- Virtualization framework macOS-guest limit: https://developer.apple.com/forums/thread/729580,
  https://developer.apple.com/forums/thread/845455, https://eclecticlight.co/2022/08/04/virtualisation-on-apple-silicon-macs-8-how-apple-limits-vms/
- Tart: https://github.com/cirruslabs/tart (redirects to `openai/tart`; `LICENSE` = FSL-1.1-ALv2, "Copyright 2022-2026
  OpenAI"; release 2.42.0), https://tart.run/faq/
- Lima: https://lima-vm.io/docs/config/vmtype/
- Docker Desktop licence: https://docs.docker.com/subscription-billing/desktop-license/ ; OrbStack licensing:
  https://docs.orbstack.dev/licensing ; comparison https://betterstack.com/community/comparisons/docker-desktop-alternative/
- Claude Code system and network requirements: https://code.claude.com/docs/en/setup,
  https://code.claude.com/docs/en/network-config ; sandboxing: https://code.claude.com/docs/en/sandboxing ;
  devcontainer firewall: https://docs.anthropic.com/en/docs/claude-code/devcontainer
- This repository: `docs/S1-OUTCOME-LOOP.md` "Known containment limit", `docs/NESTED-TASKS.md`, `docs/STACK.md`,
  `docs/BOUNDARY-HOOK.md`, `cortados_router/child_tasks.py`, `workspaces.py`, `session.py`, `stack.py`, `steer.py`,
  `exec_hosts.py`, `provider/child_env.py`, `s1/outcome/containment.py`; issues #40, #138, #63, #103, #161.
