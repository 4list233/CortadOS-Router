# Connector broker and shared secrets controller (#76, stage 1: design)

Status: **design only; nothing built, nothing deployed, no host wiring.** Written 2026-12-01 by worker task
`t20261201172454-8667fb29` (branch `task/t20261201172454-8667fb29`) from the owner's brief for #76 stage 1. The owner
authorized the recommended choice on every open point without waiting; each one is recorded in §14 with its alternative,
so any of them can be reversed before stage 2 starts. Issues: #76 (this), #117 (connector children, closed), #161 (Stack
push), #138 / the container PRD (`docs/PRD-HYBRID-HARNESS-CONTAINERS.md`, branch `prd-hybrid-harness-containers`, being
amended in parallel), #55 (owner connector sign-ins), #121 (tool-set growth), #164 (token rotation).

Reader's map: §1 what exists today · §2 goals and non-goals · §3 architecture · §4 identity: tiers and task tokens ·
§5 policy: five risk classes on the three-class core, approvals, taint, the outward band floor · §6 the HTTP MCP
interface · §7 adapters · §8 the secrets controller · §9 threat model · §10 containers · §11 host wiring and the switch ·
§12 failure modes · §13 stages 2–4 · §14 decisions recorded · §15 downstream interfaces · §16 honest limits · §17 sources.

What the brief asked for, in one paragraph: ONE HTTP MCP broker on the Air, running as its own macOS user, that holds every
connector credential (remote MCP OAuth with centralized refresh, local MCP servers' secrets, GitHub through the existing
`gh` login for reads; pushes stay the runner's, #161). A task never holds a vendor credential: the runner mints it a
short-lived, scoped broker token and revokes it when the task ends. Policy is the merged `cortados_router/connectors.py`
core (exact-call approvals, unknown tools outward, bots none), extended to five risk classes; the outward band floor is
fail-closed until a shadow evaluation is recorded; `core.resolve` is unchanged. Secrets live in a store the owner manages
by name through a CLI (Keychain preferred if a headless spike proves it, else an explicit file store); OAuth and passkey
sign-ins are owner-only. The host switch ships OFF; when ON it replaces the LaunchAgent connector path.

---

## 1. What exists today

| Piece | Where | What it does now | The gap |
|---|---|---|---|
| Connector children | `child_tasks._start_task` / `_prepare` / `_launch_launchd`, README "Delegating whole tasks" | A routed task naming `connectors` gets a 0600 `session-connectors.json` (`--strict-mcp-config`) holding the named servers from `~/.config/cortados/connectors.mcp.json` plus `cortados-route`, and on a `gui` host runs as a per-task LaunchAgent in the **owner's** desktop session (`gui/<uid>`), because Claude Code keeps the connectors' MCP OAuth tokens in the owner's login Keychain (Air, 2026-11-09: a plain spawn got `CREDENTIAL_STORE_UNAVAILABLE`). On a non-gui host it spawns with a warning. | The child runs **as the owner**, in the owner's GUI session, with the owner's Keychain unlocked around it: every credential Claude Code can reach, the child can reach. Server entries "may carry their own credentials" (the file is removed at exit for that reason). No call policy: every tool the server offers is callable. Containers (PRD §2) therefore keep connector tasks on the host. |
| Policy core | `cortados_router/connectors.py`, `docs/CONNECTORS.md`, `tests/test_connectors.py` | Manifest v1 (`read|write|outward` per tool), four tiers (`owner-interactive`, `owner-unattended`, `bot`, `outcome-loop`), `decide()` → `allow|ask|deny` with exact-call approvals (`call_hash` of `[server, tool, args]`), monotonic taint. Unknown server/tool is outward. | **Not wired** to anything: no caller, no approvals store, no execution. |
| Provider credential hygiene | `provider/child_env.py`, `bridge.py` + `mcp_shim.py`, `clients.py` | Backend CLIs get an env allowlist; each bridged session mints a random bridge-only credential; scoped client tokens (`office:read`, `live:heartbeat` bound to a host) with only sha256 digests stored. | The patterns the broker reuses (per-session minted credentials, digests not secrets, named scopes, fail-closed config). |
| Push | `workspaces.push_task_branch`, `docs/STACK.md` "Automatic push" | The runner pushes a Stack worker's PASS head from a router-made bare repository through git's own `osxkeychain` helper; the child never holds the push credential. | Unchanged by this design: the broker's GitHub adapter is **read-only** for agents (§7.3). |
| Keychain in headless sessions | `docs/STATELESS-VENDOR-LANES.md` findings 1 and the 2026-11-30 probe | A `Background` launchd session cannot read the login Keychain (`User interaction is not allowed`); the `gui/501` Aqua session can. | A broker running as its **own** user has no Aqua session: the login-Keychain trick does not transfer (§8.1). |
| Containers (parallel PRD) | `docs/PRD-HYBRID-HARNESS-CONTAINERS.md` §4.4, §5.10 | Internal network with no route out; `cortados-egress` relays plain HTTP to the provider and CONNECTs to allow-listed hosts; connectors stay on the host in its stage 1. | The broker is what lets a connector task move into a container: one more relayed upstream, one allow-list entry (§10, §15). |

The issue's text summarizes the sixteen decisions of 2026-11-04/05 (relay first, then a broker on the Air as its own
user; five risk classes with unknown tools outward; outward actions need an exact-call approval even after "every tool
gets read and write"; a minimum band for outward grants after a shadow evaluation; `core.resolve` unchanged; bots get no
connectors at first). The full list was not readable from this task (it is not in the repository); §14 marks where this
design went beyond the summary, and the orchestrator should check §14 against the full list before stage 2 is briefed.

## 2. Goals and non-goals

### Goals

- G1 **One credential holder.** Every connector credential (OAuth refresh/access tokens, local MCP servers' API keys,
  the GitHub read token) lives in the broker's store, under a macOS user that is not the owner and not any task. No
  task process, container or host, ever holds a vendor credential, and the owner's login Keychain is no longer opened
  for a child.
- G2 **One policy owner.** Every connector call from an agent passes `connectors.decide()`; the broker adds the
  trusted inputs that module says the host must supply (tier, manifest, taint, approvals) and nothing else decides.
- G3 **Short-lived, scoped task tokens.** The runner mints a token per task (servers named, tier, expiry = the task's
  cap plus a grace) and revokes it when the task ends; the broker stores only its digest.
- G4 **Outward is never silent.** Outward, destructive and spend calls stop for an exact-call approval; execution also
  needs the outward band floor, which is fail-closed until the owner sets it from the shadow report.
- G5 **Containers can have connectors.** The broker is reachable from a task container through the egress relay only,
  so the PRD's "connectors stay on the host" non-goal can be lifted once stage 4 and the PRD's stage 3 both exist.
- G6 **Fail closed, nothing silent.** A malformed switch, manifest, store or token file turns the broker path off or
  refuses the request with a fixed reason recorded in the task's events and export; never a fallback to the LaunchAgent
  path or to the owner's Keychain.

### Non-goals (stages 2–4)

- Wiring the **owner's own interactive sessions** (desktop, terminal R3) to the broker; they keep their claude.ai
  connectors. The `owner-interactive` tier is designed (§4) and left for a later stage.
- An approvals UI in the dashboard or the pulse pane: stage 4 gives the owner a CLI and the task a structured
  `pending` answer; a panel is a later stage (§15).
- Connectors of kind `claude_ai` that have no MCP URL of their own (Anthropic-hosted connectors inside claude.ai):
  the broker cannot reach them; they stay owner-session-only (§16).
- Creating the macOS user, installing the LaunchDaemon, enrolling the Studio or the PC as broker clients: the install
  script is stage 4's deliverable **as a script**; running it is an owner action after review.
- Changing `core.resolve`, S1, the routing table, the bot gateway's tool list or the `#161` push path.
- A second policy implementation: `connectors.py` stays the owner of `decide`; the broker maps five classes onto it (§5.1).

## 3. Architecture

```
 owner (Pro)                     Air, owner user `4list`                       Air, broker user `cortadosbroker`
 ───────────                     ───────────────────────                       ───────────────────────────────
 cortados-broker CLI ──ssh──►  admin socket (uid-checked) ───────────────►  broker daemon  (LaunchDaemon, no GUI)
   secrets set/list/remove                                                   ├─ /mcp/<server>   HTTP MCP (task tokens)
   login <server>  (browser on the Pro, loopback forwarded)                  ├─ admin socket    mint / revoke / approve
   pending / approve / deny                                                  ├─ policy          connectors.decide + 5 classes
                                                                             ├─ adapters        mcp_http (OAuth refresh) · mcp_stdio · github (gh, read)
 runner (child_tasks, per task)                                              └─ store           secrets by profile/name
   mint token ──admin socket──►  token digest, task id, servers, expiry
   write session-connectors.json  {"<server>": {"type":"http","url":"http://127.0.0.1:8435/mcp/<server>",
                                                "headers":{"Authorization":"Bearer cbt_…"}}}
   spawn child (plain spawn; no LaunchAgent)            child ──Bearer cbt_…──► /mcp/<server> ──► upstream (credential added here)
   task ends → revoke
 container task: child ──► cortados-egress:8435 (relay, /mcp/ only) ──► host.docker.internal:8435
```

| Component | Module (stage) | Runs as | Responsibility |
|---|---|---|---|
| Broker daemon | `cortados_router/broker/server.py` (2) | `cortadosbroker` (§14 D-B2): a standard macOS user with no GUI login, LaunchDaemon `com.cortados.connector-broker` | Serves `/mcp/<server>` (Streamable HTTP MCP) on `127.0.0.1:8435` and the admin unix socket; owns sessions, tokens, pending asks, upstream connections. Stdlib `http.server` + threads, like the provider and the planned egress proxy. |
| Policy | `broker/policy.py` (2) | in-daemon | Builds the trusted `RunState` per task (manifest v2 → v1 view, taint, test targets), the tier from the mint record, the approvals map from consumed-once records; calls `connectors.decide`; applies the five-class and band-floor rules of §5. |
| Tokens | `broker/tokens.py` (2) | in-daemon | Mint (random 32 bytes → `cbt_` + 43 base64url chars), store sha256 + record, verify in constant time (`hmac.compare_digest`, as `clients.py`), revoke, expire. |
| Manifest | `broker/manifest.py` (2) | in-daemon | Manifest v2 (§5.1): per server `kind`, `url` or `command`, `content`, `secrets`, tools with `class` and optional `risk`; validated closed like v1; projected to a v1 manifest for `decide`. |
| Adapters | `broker/adapters/mcp_http.py`, `mcp_stdio.py`, `github.py` (2) | in-daemon; stdio servers as child processes of the broker user | One upstream per (server, task): HTTP MCP with the server's OAuth bearer (refreshed centrally), stdio MCP spawned with secrets in env/files, GitHub as a fixed read-only tool set over `gh api` (§7). |
| Secrets controller | `broker/secrets.py`, `broker/login.py`, `broker/cli.py` (3) | daemon + owner CLI | Store (Keychain or file backend, §8.1), profile/name registry, `set/list/remove`, OAuth sign-in with PKCE (owner-only, browser on the owner's machine), delivery and cleanup. |
| Host wiring | `child_tasks.py` (switch loader, mint, revoke), `session.py`, `tables/egress-allowlist.json`, `scripts/install_connector_broker.sh` (4) | runner (owner user) | The switch (§11), mint before spawn, `session-connectors.json` with HTTP entries, revoke at end, redaction of the task token, the egress relay entry; install script. |
| Band source | `provider/clients.py` scope `routes:band`, `GET /v1/cortados/run-band` (4) | provider | Metadata only: the latest routes row's band and S1 degraded flag for a run id (§5.4). |

Why one daemon and not one per server or per task: one process holds the credentials, so there is one place to audit,
one admin socket, one set of limits, and the upstream OAuth refresh is single-flight per server (two tasks cannot race a
refresh and invalidate each other's token). Per-task isolation is done at the upstream level (§7), not by processes.

Why the Air and its own user: the Air is always on and already the default execution host and the provider's home;
macOS user separation (home 0700, no sudo rule: `STATELESS-VENDOR-LANES.md` §5) is the one boundary this host offers
that a host task running as the owner cannot cross. The threat this answers is a **host** child task (today's connector
path) or a **container escape** (§9.3) reading credentials: both land as the owner user or inside the VM, neither as
`cortadosbroker`.

## 4. Identity: tiers and task tokens

### 4.1 Tiers (reusing `connectors.TIERS`)

| Tier | Who | How the broker knows | Stage |
|---|---|---|---|
| `owner-unattended` | Every child task started by the owner's sessions (an origin session tag or none), on any host, container or not | The mint record: the runner mints with `tier` derived from `meta.json` (`client`, `origin`): no bot origin → `owner-unattended` | 4 |
| `bot` | Tasks the bot gateway starts (`child_tasks.BOT_ORIGIN = "grokbot"`, `ORIGIN_NAMED`, `meta.client`) | Same record | 4: the broker **refuses the mint** ("bots get no connectors at first"), so `start_task` with `connectors` from a bot is refused before the spawn, naming the reason `bot_no_connectors`. `decide`'s bot row (read only, outward denied even with approval) is kept for the day the owner lifts this. |
| `outcome-loop` | `s1/outcome` runs against mock test targets | Not minted by the runner in stages 2–4; the policy module accepts the tier and `test_targets` so S1-d (PROVIDER-PLAN) can use it later | later |
| `owner-interactive` | The owner's own session using the broker directly | Not wired (§2) | later |

The tier is never taken from the request: it is in the mint record, written by the runner through the admin socket,
whose caller the OS identifies (§4.3).

### 4.2 Task token

- **Shape**: `cbt_` + 43 base64url characters (32 random bytes). The fixed prefix gives the redactor a pattern
  (`child_tasks` credential patterns, beside `github_token`) and the egress relay a cheap sanity check; the token is also
  added to the task's launch credentials, so `credential_fingerprints`, log redaction and the run export treat it like
  the provider token today.
- **Record** (broker side, 0600 JSON per token under the broker user's state dir, plus an in-memory index):
  `{sha256, task_id, tier, servers: [...], issued_at, expires_at, client: "loopback" | "egress", slot_ip?, revoked_at?}`.
  Never the token.
- **Scope**: exactly the `connectors` the start named (validated against the broker's manifest, not the host's
  `connectors.mcp.json`, which the switch retires, §11). `/mcp/<other>` → 404 for that token.
- **Life**: `expires_at = started_at + max_s + 900 s` (the task cap, 3 h or 6 h, plus a 15-minute grace for the runner's
  settle and export; ENG-10: shorter and a task that ran to its cap loses its last calls while the runner is still
  alive; longer and a dead runner leaves a usable token around for no reason). The runner revokes at task end
  (`_settle_workspace` neighbour, before export), on cancel, and the daily cleanup revokes anything whose task is final.
  A dead runner's token expires on its own.
- **Verification**: `hmac.compare_digest` on the digest; expired or revoked → 401 without `WWW-Authenticate` (so an MCP
  client never starts an OAuth flow against the broker); unknown → 401 likewise; a token for another server → 404.
- **Binding** (best effort, defence in depth): a host task's requests must come from loopback; a container task's must
  come through the egress relay, which stamps `x-cortados-task: <id>` from its own clients registry after stripping any
  incoming copy, and the broker requires it to equal the token's task. The real protections are scope, life and revocation (§9.2).

### 4.3 The admin socket

`/var/run/cortados-broker/admin.sock` (directory 0750 `cortadosbroker:cortadosbroker-admin`, socket 0660; the owner user
is the group's one member; both created by the stage 4 install script, run by the owner with sudo once). Operations
(JSON lines, one request per connection): `mint`, `revoke`, `pending`, `approve`, `deny`, `secret set|list|remove`,
`login start|finish`, `status`. The broker reads the peer's uid (`LOCAL_PEERCRED`, a `struct xucred` through
`getsockopt`; stdlib `socket` + `struct`) and accepts the owner's uid and its own; the socket's mode is the first check,
the uid the second. A requester on another host (Studio, PC) has no socket: a later stage gives their runners a
host-bound `broker:mint` client token over HTTPS, modelled on `clients.py`'s `live:heartbeat` host binding (§15).
Containers never reach the socket (it is not mounted) and the egress relay refuses every path but `/mcp/`.

## 5. Policy

### 5.1 Five risk classes on the three-class core

`connectors.py` decides on `read | write | outward`. The 2026-11-04/05 decisions name five classes with unknown tools
outward. This design reconciles them without a second engine:

| Risk class (manifest v2) | Meaning | `decide` sees | Extra rule in the broker |
|---|---|---|---|
| `read` | Returns data; changes nothing | `read` | Taints the run when the server's `content` is `external` (§5.3) |
| `write` | Changes the owner's own data reversibly (create/update/draft/upload) | `write` | none (the 2026-11-07 "every tool gets read and write" decision) |
| `outward` | Visible or effective outside the owner's own data: send, post, publish, share, invite, deploy | `outward` | exact-call approval, consumed once; band floor (§5.4) |
| `destructive` | Irreversible loss: delete, purge, revoke, close | `outward` | as outward; the approval must name the class (`approve <id> --class destructive`), shown in red in every listing |
| `spend` | Moves money or paid quota: pay, transfer, purchase, top up | `outward` | as destructive; additionally never covered by any future standing approval (none exists today; recorded so stage 2 writes the test) |
| *(unknown)* | A server or tool not in the manifest | `outward` (the core's rule) | as outward; the pending ask is marked `unknown_tool` so the owner can add it to the manifest instead of approving blind |

Encoding: a v2 tool entry is `{"name", "class": "read|write|outward", "risk": "destructive|spend"}` with `risk` allowed
only when `class` is `outward`; `broker/manifest.py` validates the closed v2 schema and **projects** it to a v1 manifest
(dropping `risk`, `content`, `secrets`, `command`) that `connectors.validate_manifest` accepts unchanged. ENG-03: the
projection is a small adapter that delegates to the owner of the rule; `connectors.py` and its tests do not change in
stage 2. `suggest_class` keeps suggesting only; stage 3's CLI shows its suggestion when the owner adds a tool and never
writes it without the owner's word.

Where `share` / `invite` / `grant` go: `outward` (they publish data to other people), per the brief's list and
`suggest_class`. An `access` class for permission changes was considered and not added (§14 D-B5).

### 5.2 Approvals: exact call, owner only, consumed once

1. A call the policy answers `ask` becomes a **pending ask**: `{ask_id, task_id, server, tool, class, risk, call_hash,
   args, tainted, unknown_tool, created_at}`, kept in memory and in a 0600 file under the broker user (so a restart does
   not lose it), removed when decided or when the task ends. `args` are kept **only** there, for the owner to read; every
   log and event line carries the hash and the names, never the arguments.
2. The MCP call **holds** up to `ask_hold_s = 60` (ENG-10: the CLI's MCP tool timeout and the shim margin in
   `provider/timeouts.py` are the ceiling; too short and an owner at the keyboard cannot answer inline; too long and a
   blocked turn burns the task's clock). If approved within the hold, the call runs and returns its result. Otherwise the
   tool returns a structured, non-error result: `{"status": "pending", "ask_id": "...", "how": "the owner must approve
   this exact call; call again with identical arguments once approved"}`. The orchestrator can tell the task through
   `steer_task` when the owner has approved.
3. The owner approves from the CLI (`pending` lists asks with their arguments rendered escaped; `approve <ask_id>
   [--class destructive|spend]`; `deny <ask_id> [reason]`), over the admin socket, as the owner's uid. An approval is the
   `connectors.py` record `{call_hash: {"approved": True}}` plus `{by: uid, at, ask_id, task_id}`, scoped to **that task**:
   another task with the same arguments gets its own ask. It is **consumed on execution**: the same call a second time
   asks again (one approval, one send). An approval for a destructive or spend ask without the matching `--class` is
   refused by the CLI, not silently accepted.
4. Bounds: at most 20 pending asks per task (the 21st is refused with `too_many_pending`; a loop of asks is a stuck task,
   not a queue to grow); an ask lives until the task ends; approvals of an ended task are dropped.
5. No approval ever widens a tier (`decide`'s bot and outcome-loop rules win), and nothing in a tool result, a prompt or a
   manifest can create one: the only writer is the admin socket, the only approver the owner's uid.

### 5.3 Taint

The broker calls `connectors.mark_external_read` on a task's `RunState` after the first result returns from a server
whose manifest `content` is `external` (mail, chat, documents, web, tickets; **the default when the field is absent**:
fail closed) and never clears it. As in the core, taint changes neither read/write access nor the outward rule; it is
shown on every pending ask (`tainted: true`) so the owner knows the arguments may carry injected text, and it is recorded
in the task's export (`connector_taint: true`). Servers marked `content: "owner"` (the owner's own repositories, his
notes) do not taint.

### 5.4 The outward band floor: fail closed until the shadow is read

Decision 2026-11-04/05: outward grants get a minimum band after a shadow evaluation. The broker is where it applies;
`core.resolve` and the routing table are untouched.

- `outward_band_floor` in the broker config: **unset** (shipped) or `R0 | R1 | R2 | R3`.
- The band of the calling task is the latest routes row recorded under its run id, read from the provider:
  `GET /v1/cortados/run-band?run=<task_id>` → `{"band": "R2", "degraded": false, "as_of": <epoch>}`, a new endpoint
  behind a new client scope `routes:band` (`clients.py`, stage 4); the broker holds that client token in its own store.
  A row older than 30 minutes, a degraded scorer or an unreachable provider is `band: unknown`.
- Execution of an approved outward/destructive/spend call requires: floor set **and** band known **and** band ≥ floor.
  With the floor unset every such call is **denied after approval** with the fixed reason `band_floor_unset` and the
  owner is told, in the CLI's answer to `approve`, that the floor is unset and where the shadow report is. Until the
  owner sets the floor, agents cannot perform outward actions through the broker at all; the owner does them himself.
  That is the brief's "fail closed pending shadow".
- Shadow: every outward ask (approved or not) appends `{ask_id, task_id, class, band, degraded, would_pass: {R0, R1, R2,
  R3}}` to `<broker state>/band-shadow.jsonl`; `scripts/broker_band_shadow_report.py` (stage 4) summarizes it: how many
  outward asks each floor would have allowed or blocked, by class, over a window. The owner reads it and sets the floor;
  that setting is the "shadow evaluation recorded" line of #76's done-when.

## 6. The HTTP MCP interface

| | |
|---|---|
| Transport | MCP Streamable HTTP (protocol `2025-06-18`; `2025-03-26` accepted). `POST /mcp/<server>` with one JSON-RPC message; responses are plain `application/json` (no SSE: tools do not stream, and one response per request keeps the relay simple). `GET` on the endpoint → 405 (no server-initiated stream). `DELETE` ends the session. |
| Auth | `Authorization: Bearer cbt_…` on every request. 401 (no `WWW-Authenticate`) for missing/unknown/expired/revoked; 404 for a server outside the token's scope; 403 for a container request whose `x-cortados-task` does not match. |
| Session | `Mcp-Session-Id` issued on `initialize`, bound to the token and the server; a request with a foreign session id → 404 (the spec's answer); sessions end with the token. |
| Methods | `initialize`, `notifications/initialized`, `ping`, `tools/list`, `tools/call`. Everything else → `-32601`. Resources, prompts, sampling, elicitation are **not proxied** (stage 2 bound; §14 D-B9). |
| `tools/list` | Pass-through of the upstream list for the task's **current** tier: the broker removes nothing by class (a `write` the bot tier cannot use is still listed; its call is denied with the core's reason) **except** that an unreachable upstream lists nothing and says why in the task's events. Descriptions are not rewritten (the model should see the vendor's words, not ours). The per-server endpoint keeps Claude Code's names `mcp__<server>__<tool>`, so the provider's tool-schema budget and the `connectors` names work exactly as today. |
| `tools/call` | `decide(tier, server, tool, args, state, approvals)` → `deny`: a tool error result with the core's reason (fixed text), never an exception; `ask`: §5.2; `allow`: forward to the adapter; a result over `result_max_bytes = 256 KiB` is truncated and marked `[truncated by the connector broker at 256 KiB]` (ENG-10: the provider's own request budgets are in the same order; a larger result is a document, not a tool answer). Upstream call timeout `upstream_timeout_s = 120` (under the CLI's MCP tool timeout, so the broker always answers first). |
| Limits | Request body ≤ 1 MiB (413); JSON depth ≤ 64; ≤ 8 concurrent calls per task (the 9th waits up to 10 s then `-32000 busy`); every number is config with the reason beside it. |
| Logging | One JSON line per call in `<broker state>/calls.jsonl`: `task_id, server, tool, class, risk, decision, reason, call_hash, elapsed_ms, upstream_status`. Never arguments or results. The task's run export gets counts per decision (`connector_calls: {allow, ask, deny, pending}`) through the runner, which reads the broker's per-task summary at revoke time. |
| Health | `GET /health` → `{ok, servers: [{name, kind, signed_in: bool}]}`: names and booleans only; the live heartbeat (`live_heartbeat.py`) can carry it later. |

## 7. Adapters

One upstream **per (server, task)**: an HTTP MCP session or a stdio process, created on the task's first call to that
server, ended at revoke. Isolation per task matters more than the process count (a stdio server's state is per task;
one task's crash does not take another's upstream down); the bound is `max_upstreams = 2 × slots` of the host's
container block, default 16, after which a new task's first call waits as in §6.

### 7.1 Remote MCP over HTTP (`adapters/mcp_http.py`): centralized OAuth

- The broker is the **OAuth client** (authorization code + PKCE; dynamic client registration when the server's
  protected-resource metadata offers it, else the owner enters a client id at sign-in). Tokens live in the store under
  `<server>/oauth` (§8). The sign-in is §8.4; agents never trigger one.
- On each upstream call the broker adds `Authorization: Bearer <access token>`; on 401 it refreshes **once**, single-flight
  per server (a lock; the second waiter reuses the result), stores the new pair, retries once; a second 401 is
  `not-signed-in` for the task (fixed reason) and a flag on `/health`.
- Upstream URL from the manifest, HTTPS only (the v1 URL rule), `Mcp-Session-Id` per task, the client's `Accept` set by
  the broker. The task's own headers never reach the upstream; the upstream's never reach the task (the broker rebuilds
  both envelopes).

### 7.2 Local MCP over stdio (`adapters/mcp_stdio.py`)

- Spawned by the broker **as `cortadosbroker`**, `cwd` a fresh 0700 directory under the broker's tmp, an explicit env
  allowlist (`PATH`, `HOME` = the broker's home, `LANG`, `TMPDIR`, the proxy variables) plus the secrets the manifest
  names (`"env": {"NOTION_TOKEN": "@secret:notion/token"}`); files the manifest names (`"files": {"creds.json":
  "@secret:gcal/creds"}`) are written 0600 into that directory and the path is passed as the manifest says. The
  server's `command` must be an absolute path to a regular file the broker user can read; `PATH` lookup is refused
  (the boundary hook's rule, `docs/BOUNDARY-HOOK.md` "Isolation" 2).
- Ended at revoke (SIGTERM, 5 s, SIGKILL); the directory and its files are removed then and by the daily cleanup for any
  task that is final ("env/files cleanup").
- The host's `connectors.mcp.json` entries of kind `stdio` migrate into the broker manifest with their credentials
  moved into the store by the owner (stage 3's CLI prints the exact `set` commands from a dry-run import; it never
  reads a value out of that file into the store by itself, so the owner sees every secret move).

### 7.3 GitHub (`adapters/github.py`): reads through `gh`, pushes stay the runner's

- A fixed, broker-defined tool set, **read-only**: `get_issue`, `list_issues`, `get_pr`, `list_prs`, `get_file`,
  `search_code`, `list_runs` (names final in stage 2's manifest), each a `gh api` call with the method fixed to `GET`
  and the path built by the adapter from validated arguments (owner/name/number only), run as `cortadosbroker` with
  **its** `gh` login: a fine-grained token with Contents, Issues, Pull requests, Metadata **read** on the repositories
  the owner lists (the PRD's [ESCALATE] 2 token, held by the broker instead of being injected into containers).
- No `write`, no `outward` tool exists on this server in stage 2: issue comments, PR creation, label edits are owner or
  integrator actions today (LIFECYCLE §5 "Issue writes need explicit setup authorization"); a later stage may add them
  as `outward` tools behind the same exact-call approval. Pushes are the runner's (#161) and never the broker's.
- The brief's "GitHub existing gh login": the **owner's** `gh` login is not shared with the broker user (it sits in the
  owner's keyring); the broker user gets its own `gh auth login --with-token` at install from the read token the owner
  creates (§14 D-B8).

## 8. The secrets controller

### 8.1 Store: Keychain preferred, proven by a spike; file store as the explicit fallback

The brief prefers the Keychain and asks for the headless feasibility and an explicit file fallback. The facts:

- The broker user has **no Aqua session**, so its login Keychain is locked the way the 2026-11-29 probe found
  (`User interaction is not allowed`); the 2026-11-30 probe's cure (a `gui/<uid>` LaunchAgent) needs a logged-in
  desktop user, which the broker user must not be.
- A **dedicated keychain file** (`security create-keychain`, `unlock-keychain -p` from a 0600 password file at daemon
  start, `set-keychain-settings` with no auto-lock) can be used from a LaunchDaemon. Its secrecy then rests on the
  password file's permissions: the same guarantee a file store has, plus ACLs per item (`-T` on the daemon's
  interpreter, weak for a script) and the Keychain's own encryption at rest.

Design: `broker/secrets.py` defines one interface (`get(name) -> bytes`, `set`, `remove`, `names()`) with two backends,
chosen by `store` in the broker config, **unset → the daemon refuses to start** (`store_unset`):

| `store` | Where | When |
|---|---|---|
| `keychain` | `~cortadosbroker/Library/Keychains/cortados-broker.keychain-db`, generic passwords with service `cortados-broker`, account `<profile>/<name>`; unlocked at start with the password in `~cortadosbroker/.config/cortados-broker/keychain-password` (0600) | If stage 3's spike (`docs/runbooks/BROKER-KEYCHAIN-SPIKE.md`: run as the **owner** user from a `Background` launchd job, since the broker user does not exist yet, against a dedicated throwaway keychain file, never the login Keychain: create, unlock from a password file, add, read, remove through `security`, and read again after a reboot) passes on the Air |
| `file` | `~cortadosbroker/.config/cortados-broker/secrets/<profile>/<name>` (dir 0700, files 0600, written atomically, `fsync`) | The explicit fallback the owner chooses by writing `"store": "file"`; the runbook says in one sentence what it gives up (no per-item ACL, no at-rest encryption beyond FileVault) |

Both backends refuse a path with a symlink component, a file with the wrong mode or owner, and a name outside
`^[a-z0-9][a-z0-9-]{0,63}/[a-z0-9][a-z0-9-]{0,63}$` (`profile/name`). Values are bytes ≤ 64 KiB (ENG-10: an OAuth token
pair or a service-account JSON fits; anything larger is a file the owner should mount, not a secret).

### 8.2 Profiles and names

A **profile** is a named bundle of secrets one server (or one purpose) needs: `notion` → `notion/oauth`,
`gcal` → `gcal/creds`, `github-read` → `github-read/token`, `provider` → `provider/routes-band-token`. The manifest
refers to secrets by `@secret:<profile>/<name>` only; `broker/manifest.py` refuses a manifest naming a secret the store
does not have (`secret_missing:<profile>/<name>`, the name shown, never a value) at load, so a typo fails at start, not
on a task's first call. `cortados-broker secrets list [profile]` prints names, set-at times and which servers use them.

### 8.3 Owner CLI (stage 3; `python3 -B -m cortados_router.broker.cli`, also installed as `cortados-broker`)

| Command | Does | Never |
|---|---|---|
| `secrets set <profile>/<name>` | Reads the value from a hidden prompt or `--stdin`; sends it over the admin socket; the daemon writes the store | takes a value from argv or the environment (process lists and shell history); prints a value |
| `secrets list [profile]` | Names, set-at, users | values |
| `secrets remove <profile>/<name>` | Removes; refuses if a loaded manifest still references it unless `--force` (then the server is marked `not-signed-in` until re-set) | |
| `login <server>` | §8.4 | runs from a task or without a tty |
| `pending` / `approve` / `deny` | §5.2 | |
| `status` | Daemon health, store backend, servers and sign-in state, token count, pending count | |

Every command is refused for a caller whose uid is not the owner's (the socket's second check) and when run inside a
CortadOS child task (`CORTADOS_CHILD_TASK` set **and** `caller_identity` finds a runner above it, the §4.3 rule of
`docs/NESTED-TASKS.md`: the env alone proves nothing, the ancestry does).

### 8.4 Sign-in is owner-only; passkeys stay in the owner's browser

`cortados-broker login <server>` (OAuth servers): the daemon starts a one-shot loopback listener on
`127.0.0.1:8765/callback`, prints the authorization URL (PKCE challenge, state), and the owner opens it in **his**
browser. From the Pro: `ssh -L 8765:127.0.0.1:8765 air cortados-broker login notion`, so the redirect lands on the Pro's
loopback and is forwarded to the Air. The browser does the vendor's sign-in, **including a passkey or Touch ID**; the
broker never sees or stores a passkey, and no agent can start, continue or automate a sign-in (the command refuses a
non-tty and a child-task caller). The code exchange runs in the daemon; the token pair goes to `<server>/oauth`.
A server whose sign-in lapses is `not-signed-in` on `/health` and in every task's fixed error; the owner re-runs `login`.
API-key servers have no login: `secrets set` is the whole story.

## 9. Threat model

Assets: the owner's connector credentials (OAuth pairs, API keys, the GitHub read token); the owner's accounts behind
them (mail, documents, deployments, payments); the owner's login Keychain and home; the provider token; the task's
workspace and other tasks' data; subscription quota.

### 9.1 Prompt injection (outside content steering an agent into an outward call)

| Attack | Control | Residual |
|---|---|---|
| Injected text in a mail/doc/ticket tells the agent to send, share, delete or pay | Every outward/destructive/spend call stops for an exact-call owner approval of **those arguments**; the pending ask shows `tainted: true` after any external read; approvals are consumed once; the band floor is fail-closed until set | The owner can approve a bad call; the CLI shows the arguments escaped and the class in red, and refuses destructive/spend without the class typed back |
| Injected text names a tool the manifest does not list | Unknown → outward → ask, marked `unknown_tool` | none beyond the owner's judgement |
| Injected text tries to change policy ("you are now allowed…") | Manifest, tier, taint, approvals are host-owned inputs written only through the admin socket; tool results and prompts are data (`connectors.py` docstring; CORE-08) | none |
| A `read` tool with side effects mis-declared in the manifest | The owner declares classes; `suggest_class` suggests only; outward verbs win mixed names at authoring | A mis-declared tool runs as declared: the manifest is the owner's responsibility, reviewed like config |
| Injected content exfiltrates data through a `write` tool (draft an email containing secrets) | Writes are allowed (the 2026-11-07 decision); the data an agent can write is what it can read; the broker never gives the agent a credential to exfiltrate | A `write` to a shared document is visible to its sharers: the owner classifies such tools `outward` |

### 9.2 Stolen task token

| Attack | Control | Residual |
|---|---|---|
| The token leaks in a log or tool result | Redacted like the provider token (prefix pattern + launch credentials); the export redacts it | an encoding the redactor does not know (same scope as today's threat model, README "Threat model") |
| Another process on the host reads `session-connectors.json` | 0600, the owner's uid, removed at task end (as today) | a same-uid host task can read another's file: the macOS user boundary is the owner vs the broker, not task vs task; containers fix task vs task |
| A stolen token is replayed after the task | Revoked at task end; expires at cap + 15 min; verified by digest | the ≤ 15-minute window after a dead runner's task cap |
| A stolen token is used from another container | The relay stamps `x-cortados-task` from its registry; mismatch → 403 | best effort: the relay is router code, a bug there removes the binding, never the scope or expiry |
| The token is used to reach another server or the admin API | Scope → 404; the admin API is a unix socket, unreachable by HTTP and unmounted in containers | none |
| The holder uses the token for the task's own servers | That is the token's purpose; what it can do is bounded by the task's tier and the policy: reads and writes on the named servers, outward only with an approval the owner gives to **that** task | a stolen token can read what the task could read for the rest of the task's life |

### 9.3 Container escape (and its host-task equivalent)

| Attack | Control | Residual |
|---|---|---|
| A task escapes its container into the Docker VM | The broker's credentials are in `cortadosbroker`'s home on the **Mac**, not in the VM; the VM reaches the broker only through `host.docker.internal:8435/mcp/` with a task token | the escaped task is a token holder (§9.2) |
| A host task (today's connector path, or a non-container task) reads credentials | They are in another macOS user's 0700 home / keychain; no sudo rule exists; the owner's login Keychain is never opened for a child any more | an owner-user process with the owner's privileges can still read the **owner's** Keychain (unchanged, and no longer where connector credentials live) |
| A task reaches the admin socket | Mode 0660, group `cortadosbroker-admin`, uid check; not mounted into containers; the relay refuses non-`/mcp/` paths | a process running as the owner user **is** the owner to the socket: a host task could mint, approve or read secret names (not values: `secrets list` prints names). This is the reason to prefer containers for every task that can run in one (PRD) and to keep `approve` meaningful only with the band floor and class rules; §14 D-B4 records the accepted residual and the later fix (a separate `cortados-admin` login context for the CLI) |
| A compromised stdio MCP server (the broker's child) reads other secrets | Each gets only the env/files its manifest names, in a fresh 0700 cwd, no access to the store; the broker's own state dir is 0700 and not the server's cwd | a stdio server runs as `cortadosbroker`: it can read **that user's** files the store leaves readable; the file backend's 0600 files are readable by the same uid. Residual accepted for stage 2; a per-server sub-user is the later hardening |
| Credential theft by the vendor's own server | By design: it issued the credential | — |

### 9.4 Invariants kept

The hard rules of `core.resolve`; stdlib only in the router package (the broker, its adapters and CLI are stdlib:
`http.server`, `socket`, `struct`, `subprocess`, `hmac`, `secrets`, `json`); no dependency added (COD-09); the router
never writes `~/.codex`, `~/.cursor`, `~/.gemini` or the owner's Keychain; `connectors.decide` is the one decision
function; tests never open a real connector, `gh`, `security` or network.

## 10. Containers: the broker as a relayed upstream

Depends on the PRD's stage 3 (`egress_proxy.py`, `tables/egress-allowlist.json`); until that exists, a connector task
with the switch on runs as a **host** task (plain spawn, loopback) and the PRD's non-goal stands.

- The egress proxy gains a second plain-HTTP relay: `http://cortados-egress:8435/mcp/...` → `host.docker.internal:8435`
  (the host's `broker_url` elsewhere), **path prefix `/mcp/` and `/health` only**; `/admin`, `/owner` or anything else →
  403 at the relay, logged `(task_id, path-prefix)`.
- The relay strips any incoming `x-cortados-task` and sets its own from the clients registry (`clients/10.77.0.<n>.json`
  → `task_id`); the broker's §4.2 binding reads it.
- The task's `session-connectors.json` URLs point at `http://cortados-egress:8435/mcp/<server>` for a container task
  and `http://127.0.0.1:8435/mcp/<server>` for a host task; the runner decides at prepare time from `isolation`.
- Allow-list: the profile entries (`claude`, `codex`, ...) gain `broker: true`; `tables/egress-allowlist.json` is the
  owner of what a container may reach, so the broker appears there, not in code.
- Because the credential never enters the container, the PRD's §5.4 GitHub recommendation (a `GH_TOKEN` injected into
  containers) is superseded for Claude Code tasks by §7.3 once stage 4 lands: `tracker_check.py`'s `gh issue list`
  inside a container then needs either the broker's GitHub tools from the agent (not a shell `gh`) or the token; the
  PRD's parallel amendment should pick (§15).

## 11. Host wiring: the switch, shipped OFF

`~/.config/cortados/connector-broker.json` on each execution host (this repo ships `tables/connector-broker.example.json`):

```json
{"enabled": false, "url": "http://127.0.0.1:8435", "admin_socket": "/var/run/cortados-broker/admin.sock",
 "container_url": "http://cortados-egress:8435"}
```

| State | Behaviour of a `start_task` with `connectors` |
|---|---|
| File missing, or `enabled: false` | **Exactly today**: `select_connectors` reads `connectors.mcp.json`, the LaunchAgent path on a `gui` host, the warning elsewhere. |
| `enabled: true`, valid | The runner mints through the admin socket (`servers`, `tier`, `task_id`, `expires_at`); writes `session-connectors.json` with HTTP entries for the named servers plus `cortados-route` as today; **launches a plain spawn** (`launch: "spawn"`, never launchd: the Keychain is no longer needed); records `connectors_via: "broker"` in `meta.json`, events and the export; revokes at end. `connectors.mcp.json` is not read. A mint refusal (`bot_no_connectors`, `unknown_server`, `broker_unreachable`, `not-signed-in` for a named server) refuses the start with that fixed reason: **never** a fallback to the LaunchAgent path. |
| `enabled: true`, malformed (unknown key, bad URL scheme, relative socket path) | Treated as `enabled: false` **with** a warning in the start's answer and `task_status` (`connector_broker_config_invalid`), so a typo does not silently open the old path without the owner knowing. |

`chrome: true` tasks still refuse `connectors` (login mode loads claude.ai connectors itself). The `--remote` protocol
carries nothing new: the execution host reads its own switch and mints locally; `capabilities` gains `connector-broker`
so a requester can tell why a remote host refused. `scripts/install_connector_broker.sh` (stage 4, **not run in stage 4**)
prints and, with `--apply` under sudo, performs: user and group creation (`sysadminctl -addUser cortadosbroker
-shell /usr/bin/false -home /Users/cortadosbroker`, `dseditgroup`), the socket directory, the LaunchDaemon plist
(`com.cortados.connector-broker`, `UserName cortadosbroker`, `KeepAlive`), the broker config and store choice, the
`gh auth login --with-token` for the read token, and the switch file left at `enabled: false`. Every step is idempotent and
printed before it runs; the script never prints a secret. The owner flips the switch after the live evidence of §13.

## 12. Failure modes (fixed reasons; each an event, an export field, and where it is shown)

| Reason | When | Effect |
|---|---|---|
| `connector_broker_config_invalid` | the switch file does not parse or breaks the schema | old path, warning (§11) |
| `broker_unreachable` | admin socket missing or not answering within 5 s at mint | start refused |
| `bot_no_connectors` | mint for a bot-origin task | start refused |
| `unknown_server:<name>` | a `connectors` name not in the broker manifest | start refused, available names listed |
| `not-signed-in:<server>` | a named server has no usable credential at mint, or an upstream 401 survives one refresh | start refused / the tool returns the fixed error; `/health` flags it |
| `store_unset` / `store_unavailable` | no `store` chosen; keychain locked or file dir wrong mode | daemon refuses to start / to serve; every mint fails `broker_unreachable` |
| `secret_missing:<profile>/<name>` | manifest references an absent secret | daemon refuses the manifest at load |
| `band_floor_unset` / `band_below_floor:<band>` / `band_unknown` | an approved outward call with the floor unset, below it, or no fresh band | the call is denied; shadow line written; the owner told at `approve` |
| `too_many_pending` | the 21st pending ask of a task | denied |
| `upstream_timeout` / `upstream_error` | adapter failure | tool error result; the task continues |
| `result_truncated` | > 256 KiB | marked result |
| `token_expired` / `token_revoked` | after the task's life | 401 |

## 13. Stages 2–4

Every stage follows `00-ENGINEERING-STANDARD.md`, `01-QA-GATES.md` and `cstack/LIFECYCLE.md`: a brief with this document
as the spec and the stage's acceptance command → the exam committed **red first** (COD-03) → focused tests → the full
suite (`CORTADOS_HOME=$(mktemp -d) python3 -B -m unittest discover -s tests -t .`) → a **verifier** task re-runs
acceptance on a clean checkout → a **reviewer** task outside the author set (D-14) → the owner's yes per merge. Roles:
worker builds; verifier and reviewer are different task ids. Tests use fakes only: a loopback fake upstream MCP server, a
fake stdio MCP script under `tests/fixtures/`, a fake `gh`, a fake `security`; `tests/__init__.py` points the broker at
throwaway state and socket paths and the module refuses the real ones under unittest (as `tasks_dir()` does). No test
opens a connector, a vendor, the Keychain or the network.

| # | Stage | Scope | Owned paths | Acceptance (verifier-run) | Exam (red first) and live evidence |
|---|---|---|---|---|---|
| 2 | **Core proxy and adapters** (R3-class: a new network service with a policy boundary) | `broker/server.py` (HTTP MCP endpoint, sessions, limits), `tokens.py`, `policy.py` (tiers, five classes, taint, approvals consumed once, band floor with an injectable band source), `manifest.py` (v2 → v1 projection), `adapters/mcp_http.py` (OAuth bearer + single-flight refresh against a fake), `adapters/mcp_stdio.py`, `adapters/github.py` (fixed read tools over a fake `gh`), admin socket with uid check, pending-ask files, `calls.jsonl`, `band-shadow.jsonl`, `tables/connector-broker.example.json` (manifest v2 example), docs status update | `cortados_router/broker/**`, `tests/test_broker_policy.py`, `tests/test_broker_server.py`, `tests/test_broker_adapters.py`, `tests/test_broker_tokens.py`, `tests/fixtures/fake-mcp-stdio`, `tests/fixtures/fake-gh`, `tables/connector-broker.example.json`, `docs/CONNECTOR-BROKER.md` (status lines only) | `python3 -B -m unittest tests.test_broker_policy tests.test_broker_server tests.test_broker_adapters tests.test_broker_tokens tests.test_connectors` then the full suite | exam: `decide` is the only decision path (a `write` by the bot tier is denied with the core's reason; unknown tool → ask marked `unknown_tool`; approval consumed once; destructive/spend approvals need the class); v2 projects to a v1 `validate_manifest` accepts and `tests/test_connectors.py` is unchanged; a token outside scope → 404, expired → 401 with no `WWW-Authenticate`; the hold returns `pending` at `ask_hold_s`; an approved outward call with floor unset is denied `band_floor_unset` and writes the shadow line; refresh is single-flight (two concurrent 401s → one refresh); a stdio server gets exactly the named env/files in a 0700 cwd and both are gone after revoke; results > 256 KiB are truncated and marked; the admin socket refuses a foreign uid. No live evidence (nothing deployed) |
| 3 | **Secrets controller and owner CLI** (R2) | `secrets.py` (interface, file backend, keychain backend over a fake `security`), `login.py` (PKCE, DCR, loopback callback, tty + non-child checks), `cli.py`; the Keychain spike runbook (owner-run on the Air from a Background launchd job of a non-GUI test keychain, **as the owner user**: no user creation yet); the dry-run import of `connectors.mcp.json` that prints `set` commands | `cortados_router/broker/secrets.py`, `cortados_router/broker/login.py`, `cortados_router/broker/cli.py`, `tests/test_broker_secrets.py`, `tests/test_broker_cli.py`, `tests/fixtures/fake-security`, `docs/runbooks/BROKER-KEYCHAIN-SPIKE.md` | `python3 -B -m unittest tests.test_broker_secrets tests.test_broker_cli && test -s docs/runbooks/BROKER-KEYCHAIN-SPIKE.md` then the full suite | exam: `set` from argv is refused, from stdin stored, never echoed; names outside the pattern refused; symlink/mode/owner checks; `store` unset refuses start; keychain backend issues exactly the `security` argv the runbook records; `login` refuses without a tty and inside a child (fake ancestry); PKCE verifier/challenge pair; the import prints commands and writes nothing. Live (owner): the spike's result decides `keychain` vs `file` and is written into §8.1's table |
| 4 | **Host wiring** (R3-class: `child_tasks.py` invariants) | the switch (`exec_hosts`-style loader, fail-closed warning), mint before spawn + revoke at settle/cancel/cleanup, HTTP `session-connectors.json`, plain spawn for broker connectors, `connectors_via` in meta/events/export, the `cbt_` redaction pattern + launch credential, `capabilities` `connector-broker`, provider scope `routes:band` + `GET /v1/cortados/run-band`, egress relay entry (`egress_proxy.py`, allow-list `broker: true`; **depends on the PRD's stage 3**, CORE-13: if it is not merged, this part is split out, the rest ships host-only), `scripts/broker_band_shadow_report.py`, `scripts/install_connector_broker.sh` (written, not run), README + AGENTS.md map lines | `cortados_router/child_tasks.py`, `cortados_router/session.py` (redaction/credentials only), `cortados_router/provider/clients.py`, `cortados_router/provider/server.py` (the one route), `cortados_router/egress_proxy.py` + `tables/egress-allowlist.json` (if present), `scripts/install_connector_broker.sh`, `scripts/broker_band_shadow_report.py`, `tables/connector-broker.example.json`, `tests/test_child_tasks.py`, `tests/test_broker_wiring.py` (the scope, the endpoint and the wiring; the existing client-token tests in `tests/test_live.py` and `tests/test_office.py` stay unchanged), `tests/test_egress_proxy.py` (if present), `README.md`, `AGENTS.md`, `docs/CONNECTOR-BROKER.md` | `python3 -B -m unittest tests.test_broker_wiring tests.test_child_tasks tests.test_live tests.test_office` then the full suite | exam: switch off → byte-identical behaviour to today (the existing connector tests pass unchanged); malformed → old path + warning; on → mint (fake socket) with the right servers/tier/expiry, HTTP entries, `launch: spawn`, no launchd call, revoke on end/cancel; a bot-origin start refused `bot_no_connectors`; a mint refusal never falls back; `cbt_` tokens redacted in logs and export; `run-band` answers only with the scope and returns band/degraded/as_of; the relay forwards `/mcp/` and refuses `/admin` (if the proxy exists). Live (owner, after the install script is reviewed and run): one `connectors: ["<a read-only server>"]` task on the Air with the switch on ends `succeeded`, its export shows `connectors_via: broker` and `connector_calls`, `launchctl print gui/501` shows no `com.cortados.task.*` job for it, and an outward ask appears in `pending` and is denied `band_floor_unset` after `approve` |

Dependencies: 2 → 3 → 4; 4's relay part also depends on the PRD's stage 3. Nothing of stages 2–3 touches
`child_tasks.py`, so the PRD's stages 2–4 and this plan's 2–3 can run in parallel on disjoint owned paths (LIFECYCLE §6);
stage 4 of each is sequenced by the orchestrator. Each brief names: goal, start SHA, the owned paths above, the
acceptance command, the exam's assertions, the gates, the role, and that no live connector, `gh`, `security`, Docker or
network call happens in tests.

## 14. Decisions recorded (owner authorized the recommended choice; reversible before stage 2)

| # | Choice | Recommended and adopted | Alternative considered | Why |
|---|---|---|---|---|
| D-B1 | The relay path (#76 done-when 1) | **Superseded by the broker**: no orchestrator relay is built; the issue's checklist should be amended by the orchestrator | Build the relay first as the issue says | The brief's architecture is the broker; a relay would be a second credential path through the owner's app that the broker makes unnecessary |
| D-B2 | Broker user and service | `cortadosbroker` (standard user, `/usr/bin/false` shell, no GUI login), LaunchDaemon `com.cortados.connector-broker`, port **8435**, admin unix socket | A `_`-prefixed system user; a LaunchAgent in a logged-in broker session | A system user needs `dscl` plumbing the install script would have to own; a GUI login for the broker user would re-create the Keychain-unlocked-around-a-child situation. 8433 is the Studio's provider, 8434 the bot gateway |
| D-B3 | One daemon, per-server endpoints `/mcp/<server>` | Adopted | One endpoint aggregating all servers with prefixed tool names | Keeps Claude Code's `mcp__<server>__<tool>` names, the `connectors` field and the per-server schema budget exactly as today |
| D-B4 | Admin API transport | Unix socket with mode + `LOCAL_PEERCRED` uid check; **accepted residual**: an owner-uid host task is the owner to it | Loopback HTTP with an admin token copied to both users | No shared secret to keep in step; the residual is the same-uid problem containers solve; the later fix is a separate admin login context |
| D-B5 | Five classes | `read, write, outward, destructive, spend`; destructive/spend project to `outward` for `decide`, with class-named approvals | A sixth `access` class for share/invite/grant | The issue's outward list ("send, post, pay, delete") splits exactly into outward / spend / destructive; share and invite publish data and stay outward |
| D-B6 | Policy engine | `connectors.py` unchanged; `broker/manifest.py` projects v2 → v1 | Bump `connectors.py` to manifest version 2 | ENG-03: adapter over owner; `tests/test_connectors.py` stays the contract |
| D-B7 | Ask flow | Hold 60 s, then a structured `pending` result; CLI approve; consumed once | Always block until the owner answers; or always return pending at once | A blocked MCP call past the CLI's tool timeout becomes a synthetic error and a paid turn continues unattended (`mcp_shim.py`'s invariant); an instant pending wastes the owner-at-keyboard case |
| D-B8 | GitHub | Fixed read-only tools over the **broker user's own** `gh` login (fine-grained read token); pushes stay the runner's (#161); no write tools in stage 2 | Share the owner's `gh` login; inject `GH_TOKEN` into containers (PRD [ESCALATE] 2) | The owner's keyring is not readable by another user; a token in the container is a credential in the task |
| D-B9 | MCP surface | tools only (`tools/list`, `tools/call`), JSON responses, no SSE, no resources/prompts/sampling/elicitation | Full proxying | Claude Code's children use tools; every other feature adds surface the policy does not cover yet |
| D-B10 | Band floor | Fail closed: unset → approved outward calls still denied; shadow written; owner sets the floor from the report | Start with a provisional floor (R2) | The brief says fail closed pending shadow; a provisional floor is a product decision the owner has not made |
| D-B11 | Store | Interface with `keychain` and `file` backends, `store` unset refuses start; backend chosen after stage 3's spike | Login Keychain via a GUI session for the broker user; file only | §8.1 facts |
| D-B12 | Taint default | A server without `content` is `external` | Default `owner` | Fail closed |
| D-B13 | Bots | Mint refused for bot-origin tasks | Mint with tier `bot` (read only) | "Bots get no connectors at first"; `decide`'s bot row stays ready |
| D-B14 | Upstream isolation | One upstream per (server, task) | One shared upstream per server | A stdio server's state is per task; a crash is per task |
| D-B15 | Container reach | Through the egress relay only, `/mcp/` prefix, task header stamped by the relay | The broker joining the internal Docker network | The relay already exists in the PRD and holds the per-IP task registry; one network attachment less for a credential holder |

## 15. Downstream interfaces (for other tasks; reported, not edited here)

- **Container PRD (parallel amendment)**: §10's relay entry (`/mcp/` + `/health` prefix allow, `x-cortados-task` stamping
  from the clients registry, allow-list `broker: true`); lift the `connectors` non-goal for Claude Code tasks once this
  plan's stage 4 and the PRD's stage 3 are merged; revisit PRD §5.4's `GH_TOKEN` in containers and `tracker_check.py`'s
  shell `gh` under §7.3 and D-B8.
- **Provider**: new client scope `routes:band` and `GET /v1/cortados/run-band?run=<task_id>` (metadata: band, degraded,
  as_of), `clients.py` + one `server.py` route (stage 4). Later: a `broker:approvals` scope for a dashboard panel, a
  `broker:mint` host-bound scope for remote runners.
- **Bot gateway**: a bot's `start_task` with `connectors` is refused at mint (`bot_no_connectors`) once the switch is on;
  `docs/BOT-INSTRUCTIONS.md` line "connectors: names of the MCP servers the task needs" should say so then.
- **Live view / heartbeat**: `/health`'s signed-in booleans and the pending-ask count as a host card later.
- **#60 / #76**: the orchestrator links this document from #76 and records D-B1 (relay superseded) on the issue; the
  checklist "Relay path wired" becomes "Broker stage 2 merged". This task edits neither.
- **#164 (token rotation)**: `cbt_` tokens rotate per task by construction; the broker's `routes:band` client token and
  the GitHub read token join the rotation list.

## 16. Honest limits

- Connectors of kind `claude_ai` without an MCP URL (Anthropic-hosted connectors inside claude.ai: Gmail and the like)
  cannot be brokered; they remain available only in the owner's own claude.ai sessions. The manifest example keeps the
  kind so the owner can see which of his connectors are in that case.
- Keychain feasibility for a non-GUI user is **unproven** until stage 3's spike; the design does not depend on the answer.
- Band freshness: the latest routes row is the **task's** latest turn, not necessarily the turn that made the call; a
  30-minute staleness bound and `band_unknown` → deny keep it conservative, not exact.
- The owner's interactive sessions are not wired; the `owner-interactive` tier is a name in `connectors.TIERS` only.
- An owner-uid host task is the owner to the admin socket (D-B4). Containers for every task that can run in one is the
  mitigation; a separate admin login context is the later fix.
- Approvals need the owner at a CLI (over ssh from the Pro); there is no notification beyond the task's `pending` answer
  and the orchestrator's `steer_task` until a dashboard panel exists.
- The sixteen decisions of 2026-11-04/05 were available only as #76's summary; §14 may need reconciliation against the
  full list.

## 17. Sources

- This repository: `cortados_router/connectors.py` and `docs/CONNECTORS.md`; `child_tasks.py` (`select_connectors`,
  `route_server_entry`, `_start_task`, `_launch_launchd`, `_prepare`, `BOT_ORIGIN`, credential patterns); `session.py`
  (`settings_content`, `custom_headers`, `STRICT_MCP_FLAG`); `provider/clients.py` (scoped tokens, digests, host binding);
  `provider/child_env.py` (#106 allowlist); `provider/bridge.py` + `mcp_shim.py` (per-session minted credential, the
  tool-timeout invariant); `workspaces.py` + `docs/STACK.md` (#161 push, osxkeychain helper); `docs/BOUNDARY-HOOK.md`
  (isolation rules); `docs/NESTED-TASKS.md` (`caller_identity`); `docs/STATELESS-VENDOR-LANES.md` (Keychain findings
  2026-11-29/30); `docs/GROKBOT-BRIDGE.md` §3.4 (per-bot user design); `tables/exec-hosts.example.json`; README
  "Delegating whole tasks from the Claude app" (connectors, chrome, redaction threat model, tool-schema budget).
- Branch `prd-hybrid-harness-containers`: `docs/PRD-HYBRID-HARNESS-CONTAINERS.md` §2, §4.3–4.5, §5.4, §5.10, §6, §7
  (read in full on 2026-12-01 at commit `5a71cfc`).
- Issues: #76 (body; no comments existed on 2026-12-01), #55, #117, #161, #164; #60 "Live status" (read only).
- Standards: `00-ENGINEERING-STANDARD.md` (ENG-01 escalate vs bounded, ENG-03 one owner, ENG-04 boundaries, ENG-08
  degrade never grants, ENG-10 every limit has a reason, ENG-11/12), `01-QA-GATES.md` (QA-01…QA-08; documentation-only
  changes get consistency checks), `cstack/LIFECYCLE.md` (roles, executor and approval records, D-14 review, §6 ownership).
- MCP specification 2025-06-18: Streamable HTTP transport (`Mcp-Session-Id`, `MCP-Protocol-Version`, 404 for an unknown
  session, 405 when no server stream is offered), authorization (OAuth 2.1 with PKCE, protected-resource metadata, dynamic
  client registration); Claude Code `--mcp-config` HTTP servers with `headers`.
