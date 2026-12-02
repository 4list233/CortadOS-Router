# Connector broker and shared secrets controller (#76, stage 1: design)

Status: **design only; nothing built, nothing deployed, no host wiring, no user created, no sign-in, no credential read.**
First written 2026-12-01 by worker task `t20261201172454-8667fb29` (candidate `a9884a1`); **repaired** the same day by
worker task `t20261201181615-9222f836` after reviewer task `t20261201181245-625ab045` answered REQUEST_CHANGES on three
points. The repair is recorded in §0. The owner authorized the recommended choice on every open point; each one is in §14
with its alternative and rationale, so any of them can be reversed before stage 2 starts. Issues: #76 (this), #117
(connector children, closed), #161 (Stack push), #138 / the container PRD (`docs/PRD-HYBRID-HARNESS-CONTAINERS.md`,
branch `prd-hybrid-harness-containers`, being amended in parallel), #55 (owner connector sign-ins), #121 (tool-set
growth), #164 (token rotation).

Reader's map: §0 review repair · §1 what exists today · §2 goals and non-goals · §3 architecture and principals ·
§4 identity: tiers, task tokens, the sockets · §5 policy · §6 the HTTP MCP interface (§6.3: audit lifecycle state table) · §7 adapters (GitHub through
the existing `gh` login) · §8 the secrets controller · §9 threat model · §10 containers and the isolation prerequisite ·
§11 host wiring, the switch and install · §12 failure modes · §13 stages 2–4 · §14 decisions · §15 downstream interfaces ·
§16 honest limits · §17 sources.

What the brief asked for, in one paragraph: ONE HTTP MCP broker on the Air, running as its own macOS user, serving remote
MCP servers (OAuth with centralized refresh) and local MCP servers (secrets delivered by profile). A task never holds a
vendor credential: the runner mints it a short-lived, task-scoped broker token and revokes it when the task ends. GitHub
reads go through the **existing** `gh` login on the Air, never a new token. Policy is the merged
`cortados_router/connectors.py` core (exact-call approvals, unknown tools outward, bots none), extended to five risk
classes; the outward band floor is fail-closed until a shadow evaluation is recorded; `core.resolve` is unchanged. Secrets
live in a store the owner manages by name (Keychain preferred, a file store only if the Keychain is impossible headless);
OAuth and passkey sign-ins are owner-only. The host switch ships OFF; containers reach the broker through the egress relay
only.

---

## 0. Review repair (REQUEST_CHANGES of `t20261201181245-625ab045`)

| # | Finding | Repair | Where |
|---|---|---|---|
| 1 | The candidate gave the broker user its own fine-grained GitHub token (`gh auth login --with-token`): a **new PAT**, against the brief's "existing gh login" | No new token of any kind. GitHub reads run through **`cortados-gh-read`**, a narrowly allowlisted, read-only executor that runs **as the owner user** (the one whose `gh` login already exists on the Air) and holds no credential itself: it runs `gh` with a fixed `GET` argv template, and `gh` uses its own stored login. The broker reaches it only through a restricted unix socket with a closed request schema; it never runs `gh auth …`, never extracts or copies a token, never accepts an argv element, a path, a host or a method from a caller. If the existing login does not work from the executor's launch context, the GitHub adapter is **unavailable** (fixed reason), never re-credentialed | §7.3, §9.3, §11.3, §14 D-B8, D-B16 |
| 2 | The admin socket accepted the owner's uid, so any owner-uid host child could mint tokens and approve its own outward calls; the candidate accepted this as a residual | Not accepted. Three sockets for three **separate macOS principals**, none of which is the owner uid: `mint.sock` accepts only the dedicated runner principal `cortadosrunner` (mint/revoke, never approve); `owner.sock` accepts only `cortadosadmin`, reachable solely through `sudo -u cortadosadmin` with the owner's password or Touch ID on every use (approve, deny, secrets, sign-in); `start.sock` (owned by the runner principal) accepts the owner uid but only for closed **start/status/cancel** requests and never yields a token. Broker-enabled tasks run **only** under the runner principal in a task sandbox (a container runtime owned by `cortadosrunner`) that has no route to any socket, no credential and no view of host processes. A host child running as the owner uid can be given no hard separation by any env token (same-uid processes can read each other's environment, files and Docker socket), so the design states this as an **enforceable prerequisite** and **refuses** every broker-enabled task where it does not hold (`broker_isolation_unavailable`). The uid boundary is never claimed to be enough on its own: code integrity (root-owned install copies) and the sandbox are part of the prerequisite | §3, §4.3, §9.3, §10, §11, §14 D-B4, D-B17–D-B20 |
| 3 | A malformed switch file with `enabled: true` fell back to the legacy LaunchAgent path with a warning | A present switch file that is anything other than a valid `{"enabled": false, …}` or a valid enabled configuration **refuses** every `connectors` start with `connector_broker_config_invalid`. The legacy path runs only when the switch is explicitly disabled (file valid with `enabled: false`, or absent, which is the shipped OFF state on every host today) | §11.1, §12, §13 stage 4 exam |

Everything else in the candidate (five classes, approvals consumed once, taint, band floor, interface, adapters, store,
stages) was kept and reconciled with the three repairs; §9's threat tables and §16's limits were rewritten so that no
section claims a guarantee the design does not provide.

**Round 3 repair** (reviewer `t20261201182710-713d74c4`): approval metadata and token revocations lacked a durable
audit contract. §6.1 now specifies write-ahead, redacted, chained audit events; §6.2 specifies crash and restart
recovery; §12 adds fixed failures, §13 names acceptance tests, and §14 records the authorized choices. The three
earlier repairs above are unchanged.

**Round 4 repair** (reviewer `t20261201184325-8b446617`): one blocker — §6.2's "missing segment" refusal, read
literally, treated a brand-new install that has never written an audit log the same as one whose log disappeared
after it existed, so a fresh install could never start. §6.1 and §11.3 now define a durable **genesis** record that
**installation**, never the daemon, writes once (with its root checkpoint) before any socket ever binds; §6.2 now
refuses on two distinct, non-overlapping conditions instead of one: no checkpoint at all → `audit_not_initialized`
(never installed; §12), a checkpoint present but the chain it anchors gone or broken → `audit_corrupt` (tamper or
loss, unchanged meaning). The daemon never creates, repairs or reinitializes a genesis, on a crash or otherwise, so
no boot path can mistake "deleted" for "blank slate." §13 adds `test_fresh_install_starts` and
`test_no_genesis_refuses` and tightens `test_corrupt_start`; §14 adds D-B27. Rounds 1–3 above are unchanged.

**Round 5 repair** (reviewer `t20261201191852-1cb175b4`): round 4's install step 8 had an "otherwise: write a new
genesis" branch, so a re-run of install on a host whose checkpoint had moved past genesis appended a second `seq: 0`
record (live log present) or silently restarted history (log rotated away or deleted). Four rounds each found one more
edge of the same class, so this round replaces the case-by-case text with **one invariant** (top of §6.1), defines the
mechanics that make it true (lock, write order, tail rule, two-phase rotation and pruning, disk-full, versions: §6.3)
and adds a **lifecycle state table** (§6.3) that maps every event × broker state to one behaviour, one fixed reason and
one acceptance test, with no blank cell and no "otherwise". Concretely: install never writes audit state when any
prior audit state exists — it only verifies, and refuses with a fixed reason; genesis is written only by
`cortados-broker audit init`, which refuses on any prior state (`audit_prior_state`); a new history after a loss is
only the owner's `audit init --after-loss`, which archives the old state and records `prev_terminal_checkpoint` in the
new genesis (the round-4 minor: that field and mode now exist, D-B29). §6.2, §11.3, §12, §13.1 and §14 were rewritten
to the invariant; the special cases it makes redundant (round 4's half-written-genesis completion in install, the
"lone genesis" no-op) are removed. New fixed reasons: `audit_locked`, `audit_checkpoint_missing`, `audit_prior_state`,
`audit_version_unsupported`, `audit_disk_full:<phase>`, `audit_dir_invalid:<path>`, `audit_intact`. New tests include
`test_reinstall_after_serving_no_change`, `test_reinstall_log_deleted_refuses` and `test_init_refuses_prior_state`.
Rounds 1–4 above are unchanged in substance; round 4's D-B27 is superseded in its install wording by D-B28.

## 1. What exists today

| Piece | Where | What it does now | The gap |
|---|---|---|---|
| Connector children | `child_tasks._start_task` / `_prepare` / `_launch_launchd`, README "Delegating whole tasks" | A routed task naming `connectors` gets a 0600 `session-connectors.json` (`--strict-mcp-config`) holding the named servers from `~/.config/cortados/connectors.mcp.json` plus `cortados-route`, and on a `gui` host runs as a per-task LaunchAgent in the **owner's** desktop session (`gui/<uid>`), because Claude Code keeps the connectors' MCP OAuth tokens in the owner's login Keychain (Air, 2026-11-09: a plain spawn got `CREDENTIAL_STORE_UNAVAILABLE`). On a non-gui host it spawns with a warning. | The child runs **as the owner**, in the owner's GUI session, with the owner's Keychain unlocked around it: every credential Claude Code can reach, the child can reach. No call policy: every tool the server offers is callable. |
| Policy core | `cortados_router/connectors.py`, `docs/CONNECTORS.md`, `tests/test_connectors.py` | Manifest v1 (`read|write|outward` per tool), four tiers, `decide()` → `allow|ask|deny` with exact-call approvals (`call_hash` of `[server, tool, args]`), monotonic taint. Unknown server/tool is outward. | **Not wired** to anything. |
| Provider credential hygiene | `provider/child_env.py`, `bridge.py` + `mcp_shim.py`, `clients.py` | Env allowlists for backend CLIs; per-session minted bridge credentials; scoped client tokens stored as sha256 digests. | The patterns the broker reuses. |
| Push | `workspaces.push_task_branch`, `docs/STACK.md` "Automatic push" | The runner pushes a Stack worker's PASS head through git's own `osxkeychain` helper; the child never holds the push credential. | Unchanged: the broker's GitHub adapter is **read-only** (§7.3). |
| GitHub login on the Air | the owner's `gh` login (used today by `scripts/tracker_check.py` and the orchestrator) | Exists; its credential is stored wherever `gh` keeps it for the owner user. | Another macOS user cannot use it. This design does **not** copy, extract or duplicate it (§7.3). |
| Same-uid host children | every host child task today | Runs as the owner uid: can read the owner's files, the environment and argv of the owner's other processes (`ps -E`, `KERN_PROCARGS2` permit the same uid), the owner's Docker socket and every owner-readable socket. | **No env token or file mode separates a child from its runner** while both are the owner uid (§4.3, §10). |
| Keychain in headless sessions | `docs/STATELESS-VENDOR-LANES.md` findings 1 and the 2026-11-30 probe | A `Background` launchd session cannot read the login Keychain (`User interaction is not allowed`); the `gui/501` Aqua session can. `sudo -n -l` as the owner: a password is required (no NOPASSWD rule). | A broker running as its own user has no Aqua session (§8.1). |
| Containers (parallel PRD) | `docs/PRD-HYBRID-HARNESS-CONTAINERS.md` §4.4, §5.10 | Internal network with no route out; `cortados-egress` relays to the provider and CONNECTs to allow-listed hosts; connectors stay on the host. Runtime owned by the owner user. | An owner-owned runtime is controllable by every owner-uid process (`docker exec`, `docker inspect`); the broker's sandbox needs a runtime **not** owned by the owner (§10). |

The issue's text summarizes the sixteen decisions of 2026-11-04/05 (relay first, then a broker on the Air as its own
user; five risk classes with unknown tools outward; outward actions need an exact-call approval even after "every tool
gets read and write"; a minimum band for outward grants after a shadow evaluation; `core.resolve` unchanged; bots get no
connectors at first). The full list was not readable from this task; §14 marks where this design went beyond the
summary, and the orchestrator should check §14 against the full list before stage 2 is briefed.

## 2. Goals and non-goals

### Goals

- G1 **One credential holder.** Every connector credential (OAuth refresh/access tokens, local MCP servers' API keys)
  lives in the broker's store, under the macOS user `cortadosbroker`. No task process ever holds a vendor credential, and
  the owner's login Keychain is never opened for a broker-enabled task. GitHub is the one exception by design: its
  credential stays in the **existing** owner `gh` login and is used in place by `cortados-gh-read`, never moved (§7.3).
- G2 **One policy owner.** Every connector call passes `connectors.decide()`; the broker supplies the trusted inputs that
  module says the host must supply (tier, manifest, taint, approvals) and nothing else decides.
- G3 **Short-lived, task-scoped tokens minted only by the runner principal.** `cortadosrunner` mints per task (servers,
  tier, expiry = cap + grace) and revokes at task end; the broker stores only digests; no owner-uid process and no task
  can mint.
- G4 **Outward is never silent.** Outward, destructive and spend calls stop for an exact-call approval that only the
  owner can give (password/Touch ID per use); execution also needs the outward band floor, fail-closed until set.
- G5 **No broker task without isolation.** A broker-enabled task runs only in the runner principal's sandbox; where the
  sandbox prerequisite does not hold the start is refused, never run as an owner-uid host child.
- G6 **Fail closed, nothing silent.** A malformed switch, manifest, store or token file refuses with a fixed reason
  recorded in the task's events and export; never a fallback to the LaunchAgent path or the owner's Keychain.

### Non-goals (stages 2–4)

- Wiring the owner's own interactive sessions to the broker; the `owner-interactive` tier stays a name.
- An approvals UI in the dashboard or pulse pane (stage 4 gives the owner a CLI and the task a structured `pending`).
- Connectors of kind `claude_ai` without their own MCP URL (§16).
- GitHub **write** tools, and pushes from broker-enabled tasks (§7.3, §10.4).
- Running the install script, creating users, or enrolling other hosts: stage 4 delivers the script; running it is an
  owner action after review.
- Changing `core.resolve`, S1, the routing table, the bot gateway's tool list or the #161 push path.
- A second policy implementation (§5.1).

## 3. Architecture and principals

Four principals on the Air. The owner uid is deliberately **not** trusted by any socket that can mint, approve or reveal
a secret, because every host child task also runs as the owner uid.

| Principal | macOS user | Runs | Can | Cannot |
|---|---|---|---|---|
| Owner (and every owner-uid host process, including today's host children) | `4list` | the provider, the owner-side runner, the start_task MCP server, `cortados-gh-read` | submit a connector task to `start.sock` (closed schema), read its status and result | mint, revoke, approve, deny, set/read secrets, sign in, read a task token, inspect runner-principal or broker processes, reach the sandbox runtime |
| Broker | `cortadosbroker` (no GUI login, shell `/usr/bin/false`) | broker daemon (LaunchDaemon), stdio MCP servers it spawns | hold the store; serve `/mcp/<server>`; call `cortados-gh-read` | be reached by HTTP except `/mcp/*` and `/health`; accept a mint from anyone but `cortadosrunner`, an approval from anyone but `cortadosadmin` |
| Runner principal | `cortadosrunner` (no GUI login) | `broker_runner` daemon (LaunchDaemon) and its own container runtime | mint/revoke on `mint.sock`; start, supervise and settle broker-enabled tasks in its sandbox | approve, deny, read secrets (no op exists on its socket), push to GitHub |
| Owner admin | `cortadosadmin` (no GUI login, no shell) | only the admin CLI, via `sudo -u cortadosadmin` with the owner's password or Touch ID on **every** use | approve/deny pending asks, set/list/remove secrets, start a sign-in | be reached without the owner's authentication; mint |

```
 Pro (owner)                         Air
 ───────────                         ───
 ssh -t air sudo -u cortadosadmin cortados-broker-admin approve <ask>   (password / Touch ID each time)
                                     │
                                     ▼
                         owner.sock (peer uid == cortadosadmin) ─────────┐
                                                                         ▼
 owner-uid runner / start_task ──► start.sock (peer uid == owner)   broker daemon (cortadosbroker)
   closed {start,status,cancel,       │                               ├─ /mcp/<server>  127.0.0.1:8435 (task tokens)
   result} requests                   ▼                               ├─ mint.sock      (peer uid == cortadosrunner)
                         broker_runner (cortadosrunner) ──mint/revoke─┤  owner.sock      (peer uid == cortadosadmin)
                           ├─ own container runtime (sandbox)         ├─ policy (connectors.decide + 5 classes)
                           │    task container ──► runner's egress relay ──/mcp/ only──► broker
                           └─ outbox (results, read-only to owner)    ├─ adapters: mcp_http · mcp_stdio · github ──┐
                                                                      └─ store (Keychain or file)                 │
                         cortados-gh-read (owner uid, gui/<uid> LaunchAgent) ◄── gh-read.sock (peer uid == cortadosbroker)
                           fixed GET argv → existing `gh` login
```

| Component | Module (stage) | Runs as | Responsibility |
|---|---|---|---|
| Broker daemon | `cortados_router/broker/server.py` (2) | `cortadosbroker`, LaunchDaemon `com.cortados.connector-broker` | `/mcp/<server>` (Streamable HTTP MCP) on `127.0.0.1:8435`; `mint.sock` and `owner.sock`; sessions, tokens, pending asks, upstreams. Stdlib `http.server` + threads. |
| Policy | `broker/policy.py` (2) | in-daemon | Trusted `RunState` per task, tier from the mint record, approvals map; calls `connectors.decide`; five-class and band-floor rules (§5). |
| Tokens | `broker/tokens.py` (2) | in-daemon | Mint (32 random bytes → `cbt_` + 43 base64url), store sha256 + record, verify with `hmac.compare_digest`, revoke, expire. |
| Sockets | `broker/sockets.py` (2) | in-daemon | Unix-socket servers with the peer-uid check (`LOCAL_PEERCRED`) and a per-socket op allowlist (§4.3). |
| Manifest | `broker/manifest.py` (2) | in-daemon | Manifest v2 (§5.1), closed schema, projected to v1 for `decide`. |
| Adapters | `broker/adapters/mcp_http.py`, `mcp_stdio.py`, `github.py` (2) | in-daemon / stdio children as `cortadosbroker` | One upstream per (server, task) (§7). `github.py` is a **client** of `cortados-gh-read` only. |
| GitHub read executor | `broker/gh_read_executor.py` (2) | owner uid, LaunchAgent `com.cortados.gh-read` in `gui/<owner uid>` | Serves `gh-read.sock` to `cortadosbroker` only; fixed op → fixed `gh api --method GET` argv; no credential handled (§7.3). |
| Secrets controller | `broker/secrets.py`, `broker/login.py`, `broker/cli.py` (3) | daemon + admin CLI as `cortadosadmin` | Store backends, profile/name registry, set/list/remove, owner-only PKCE sign-in. |
| Runner principal | `broker/runner.py` (4) | `cortadosrunner`, LaunchDaemon `com.cortados.broker-runner` | `start.sock`; validates a start, mints, prepares the sandbox, runs the child, revokes, settles to the outbox (§10). |
| Owner-side wiring | `child_tasks.py` (switch loader, submit to `start.sock`, status/cancel/watch through it), `scripts/install_connector_broker.sh` (4) | owner uid | The switch (§11.1), the submit path; never sees a token. |
| Band source | `provider/clients.py` scope `routes:band`, `GET /v1/cortados/run-band` (4) | provider | Metadata only: latest band and S1 degraded flag for a run id (§5.4). |

Why one daemon: one process holds credentials, one place to audit, upstream OAuth refresh single-flight per server.

Why separate users and not one: a single non-owner user for broker, runner and admin would let a compromised stdio MCP
server (running as the broker) approve its own calls, and let a runner bug read the store. Three principals keep "holds
secrets", "starts tasks and mints" and "approves" apart, each checked by the OS (peer uid), not by a shared secret.

**Code integrity** is part of the boundary: every process of `cortadosbroker`, `cortadosrunner` and `cortadosadmin` runs
code from a root-owned install copy (`/usr/local/libexec/cortados-broker/<commit>/`, `root:wheel`, dirs 0755, files 0644)
with `/usr/bin/python3 -I -B` (no user site, no `PYTHON*` env, no current-directory imports). The owner's repository
checkout is never executed by them: otherwise an owner-uid child could edit the code that the next restart runs as the
broker. Updating the install copy is the owner's `sudo` step (§11.3). `cortados-gh-read` runs as the owner and may run
from the checkout: it gains the owner nothing the owner uid does not already have.

## 4. Identity: tiers, task tokens and the three sockets

### 4.1 Tiers (reusing `connectors.TIERS`)

| Tier | Who | How the broker knows | Stage |
|---|---|---|---|
| `owner-unattended` | Every broker-enabled task started from the owner's sessions | The mint record written by `cortadosrunner` from the start request's `origin`/`client` (no bot origin → `owner-unattended`) | 4 |
| `bot` | Tasks the bot gateway starts (`child_tasks.BOT_ORIGIN = "grokbot"`, `ORIGIN_NAMED`) | Same record; the runner principal **refuses the start** `bot_no_connectors` and the broker refuses such a mint as a second check | 4 |
| `outcome-loop` | `s1/outcome` runs against mock targets | Not minted in stages 2–4; the policy accepts the tier for later | later |
| `owner-interactive` | The owner's own session | Not wired | later |

The tier is never taken from an HTTP request; it is in the mint record, and only `cortadosrunner` can write mint records.
`origin` in a start request comes from the owner side and is as trustworthy as today's `start_task` origin (§9.4 R-START);
the bot refusal is therefore also enforced by the bot gateway's own start path (it cannot send `connectors` to a host
whose switch is on, §15).

### 4.2 Task token

- **Shape**: `cbt_` + 43 base64url characters (32 random bytes). The prefix gives redactors a pattern (`child_tasks`
  credential patterns, beside `github_token`).
- **Where it exists**: in the broker's memory (as a digest), in the runner principal's 0700 task directory, and in the
  task container's `session-connectors.json`. **Never** in an owner-uid process, file, env, argv, event or export.
- **Record** (broker side, 0600 JSON per token under the broker's state dir): `{sha256, task_id, tier, servers: [...],
  issued_at, expires_at, relay_task_binding: true, revoked_at?}`. Never the token.
- **Scope**: exactly the servers the start named, validated against the broker's manifest. `/mcp/<other>` → 404.
- **Life**: `expires_at = started_at + max_s + 900 s` (cap 3 h or 6 h, plus 15 min for the runner's settle; ENG-10: shorter
  and a task at its cap loses its last calls while settling; longer leaves a usable token around for nothing). Revoked by
  the runner principal at task end, on cancel, and by its daily sweep for any final task; a dead runner's token expires.
- **Verification**: digest compare; expired, revoked or unknown → 401 without `WWW-Authenticate` (no OAuth flow against
  the broker); other server → 404.
- **Binding** (defence in depth): requests must arrive through the runner principal's egress relay, which strips any
  incoming `x-cortados-task` and stamps its own from its per-container registry; the broker requires it to equal the
  token's task. A loopback request without the stamp → 403. The real protections are that the token exists nowhere an
  owner-uid process can read, plus scope, life and revocation.

### 4.3 The sockets

All three live under root-created directories made by the install script; the daemon that owns each socket checks the
peer's uid with `LOCAL_PEERCRED` (`getsockopt(SOL_LOCAL, LOCAL_PEERCRED)` → `struct xucred`, stdlib `socket` + `struct`)
on every connection, **in addition to** the file modes. One JSON request per connection, closed schemas, unknown op or
field → refused.

| Socket | Path, modes | Owner daemon | Accepted peer uid | Ops (closed list) |
|---|---|---|---|---|
| `mint.sock` | `/var/run/cortados-broker/mint.sock`; dir `cortadosbroker:cortadosmint` 0750, socket 0660; group members: `cortadosrunner` only | broker | `cortadosrunner` | `mint {task_id, tier, servers, expires_at, origin}`, `revoke {task_id}`, `summary {task_id}` (counts per decision), `health` |
| `owner.sock` | `/var/run/cortados-broker/owner.sock`; dir `cortadosbroker:cortadosadmin` 0750, socket 0660; group members: `cortadosadmin` only | broker | `cortadosadmin` | `pending`, `approve {ask_id, class?}`, `deny {ask_id, reason?}`, `secret_set {name}` (value on the connection, never in the request line), `secret_list`, `secret_remove {name, force?}`, `login_start {server}`, `login_finish`, `start_approve {task_id}`, `start_deny {task_id}`, `status` |
| `start.sock` | `/var/run/cortados-runner/start.sock`; dir `cortadosrunner:cortadossubmit` 0750, socket 0660; group members: the owner user | runner principal | the owner uid | `start {task_id, task, servers, repo?, branch?, origin, client, max_s, parent_task_id?}`, `status {task_id}`, `cancel {task_id}`, `result {task_id}`, `list` |
| `gh-read.sock` | `/var/run/cortados-gh-read/gh-read.sock`; dir `<owner>:cortadosghread` 0750 (made by root at install), socket 0660; group members: `cortadosbroker` only | `cortados-gh-read` (owner uid) | `cortadosbroker` | the fixed read ops of §7.3 |

Properties this gives, and what it does not:

- The owner uid (and so every host child) reaches **only** `start.sock`; its answers are metadata and result text from
  the outbox (§10.4), never a token. It cannot mint (wrong uid on `mint.sock`), cannot approve (wrong uid on
  `owner.sock`), and cannot read the runner principal's or broker's files (homes 0700) or their processes' env/argv
  (macOS refuses `KERN_PROCARGS2` across uids to non-root; and no secret is ever in argv or env of these processes
  anyway: tokens and secrets move over sockets and 0600 files).
- **The runner principal cannot approve**: `owner.sock` refuses its uid and `mint.sock` has no approve op.
- **The approve path needs the owner every time**: `sudo -u cortadosadmin /usr/local/libexec/cortados-broker/current/cortados-broker-admin …`
  under a sudoers drop-in with `timestamp_timeout=0` for that command and no `NOPASSWD`; with `pam_tid` the
  authentication is a Touch ID press (recommended, §14 D-B18). A child task has no tty, no password and no Touch ID.
- **Root is trusted**; so is anyone who knows the owner's password. A process that gets root (an owner-uid child cannot:
  no NOPASSWD rule, a prerequisite the install script checks, §11.3) is outside this model.
- `start.sock` accepts any owner-uid process, so a host child can **ask** for a connector task. That is today's
  `start_task` authority, not a new one, and it is bounded: per-server `unattended_start` (default `false`: the start
  waits for `start_approve` on `owner.sock`), read/write only without approval, outward never without the owner (§9.4
  R-START).

Remote requesters (Studio, Pro "here" tasks) do not get sockets: they reach the Air's `start.sock` only through the
existing `--remote` ssh path, as the owner uid, with the same authority as a local owner-uid process.

## 5. Policy

### 5.1 Five risk classes on the three-class core

| Risk class (manifest v2) | Meaning | `decide` sees | Extra rule in the broker |
|---|---|---|---|
| `read` | Returns data; changes nothing | `read` | Taints the run when the server's `content` is `external` (§5.3) |
| `write` | Changes the owner's own data reversibly | `write` | none (the 2026-11-07 "every tool gets read and write" decision) |
| `outward` | Visible or effective outside the owner's data: send, post, publish, share, invite, deploy | `outward` | exact-call approval, consumed once; band floor (§5.4) |
| `destructive` | Irreversible loss: delete, purge, revoke, close | `outward` | as outward; the approval must name the class (`approve <id> --class destructive`) |
| `spend` | Moves money or paid quota | `outward` | as destructive; never covered by any future standing approval |
| *(unknown)* | A server or tool not in the manifest | `outward` (the core's rule) | as outward; ask marked `unknown_tool` |

Encoding: a v2 tool entry is `{"name", "class": "read|write|outward", "risk": "destructive|spend"}` with `risk` allowed
only when `class` is `outward`; `broker/manifest.py` validates the closed v2 schema and projects it to a v1 manifest that
`connectors.validate_manifest` accepts unchanged. `connectors.py` and its tests do not change in stage 2 (ENG-03).
Share/invite/grant are `outward` (§14 D-B5).

### 5.2 Approvals: exact call, owner only, consumed once

1. An `ask` becomes a pending ask `{ask_id, task_id, server, tool, class, risk, call_hash, args, tainted, unknown_tool,
   created_at}` in memory and a 0600 file under the broker; `args` only there; logs carry hash and names only.
2. The MCP call holds up to `ask_hold_s = 60` (ENG-10: under the CLI's MCP tool timeout and the shim margin of
   `provider/timeouts.py`; long enough for an owner at the keyboard), then returns a structured, non-error
   `{"status": "pending", "ask_id": …, "how": "the owner must approve this exact call; call again with identical arguments once approved"}`.
3. The owner approves **only** through `owner.sock`, i.e. `sudo -u cortadosadmin …` with password or Touch ID per use.
   The approval record is `{call_hash: {"approved": True}}` plus `{by: "cortadosadmin", at, ask_id, task_id}`, scoped to
   that task. Executable authority is held in broker memory only and consumed once before dispatch; durable,
   redacted `approval_granted` and `approval_consumed` events retain `approval_id = ask_id`, approving principal
   and time (§6.1), but replay never restores authority (§6.2). Destructive/spend approvals without the matching
   `--class` are refused. Pending asks and grants expire after 15 min or at task/token end, whichever is earlier;
   both use monotonic deadlines in the current process. A denied ask writes `approval_denied` before acknowledging.
4. At most 20 pending asks per task (`too_many_pending`); asks and approvals die with the task. The 15-min window bounds stale authorization without requiring immediate owner response; shorter disrupts review, longer leaves abandoned grants usable.
5. No approval widens a tier; nothing in a tool result, prompt or manifest can create one; the only writer is `owner.sock`.

### 5.3 Taint

`connectors.mark_external_read` after the first result from a server whose `content` is `external` (**the default when
absent**); never cleared; shown on every pending ask and recorded in the export (`connector_taint: true`).

### 5.4 The outward band floor: fail closed until the shadow is read

- `outward_band_floor` in the broker config: **unset** (shipped) or `R0 | R1 | R2 | R3`.
- The task's band is the latest routes row for its run id from `GET /v1/cortados/run-band?run=<task_id>` →
  `{"band", "degraded", "as_of"}`, behind a new client scope `routes:band`; the broker holds that **router** client token
  in its store (not a vendor credential). Older than 30 min, degraded or unreachable → `band: unknown`.
- An approved outward/destructive/spend call executes only if floor set **and** band known **and** band ≥ floor. With the
  floor unset every such call is denied after approval (`band_floor_unset`) and the admin CLI says so at `approve`.
- Shadow: every outward ask appends `{ask_id, task_id, class, band, degraded, would_pass: {R0..R3}}` to
  `<broker state>/band-shadow.jsonl`; `scripts/broker_band_shadow_report.py` (stage 4) summarizes it; the owner's floor
  setting is #76's "shadow evaluation recorded".

## 6. The HTTP MCP interface

| | |
|---|---|
| Transport | MCP Streamable HTTP (`2025-06-18`; `2025-03-26` accepted). `POST /mcp/<server>` with one JSON-RPC message; plain JSON responses (no SSE). `GET` → 405. `DELETE` ends the session. Listens on `127.0.0.1:8435` only. |
| Auth | `Authorization: Bearer cbt_…` + the relay's `x-cortados-task` stamp. 401 (no `WWW-Authenticate`) missing/unknown/expired/revoked; 404 out-of-scope server; 403 missing or mismatched stamp. |
| Session | `Mcp-Session-Id` on `initialize`, bound to token and server; foreign id → 404; sessions end with the token. |
| Methods | `initialize`, `notifications/initialized`, `ping`, `tools/list`, `tools/call`; everything else `-32601` (§14 D-B9). |
| `tools/list` | Pass-through of the upstream list (names `mcp__<server>__<tool>` as today); an unreachable upstream lists nothing and says why in the task's events. |
| `tools/call` | `decide(...)` → `deny`: tool error with the core's fixed reason; `ask`: §5.2; `allow`: adapter. Results over `result_max_bytes = 256 KiB` truncated and marked (ENG-10: the provider's request budgets are the same order). `upstream_timeout_s = 120` (under the CLI's MCP tool timeout). |
| Limits | Body ≤ 1 MiB (413); JSON depth ≤ 64; ≤ 8 concurrent calls per task (9th waits ≤ 10 s, then `-32000 busy`). |
| Logging | `audit.jsonl` (§6.1) is authoritative, including approval identity/time and mint/revoke events. `calls.jsonl` is a rebuildable redacted projection: `task_id, server, tool, class, risk, decision, reason, call_hash, call_id, approval_id, elapsed_ms, upstream_status`; never arguments or results. The runner principal reads `summary` at revoke and puts `connector_calls` counts in the export. |
| Health | `GET /health` → `{ok, servers: [{name, kind, signed_in}]}`; names and booleans only. |

### 6.1 AUDIT LOG: durable, redacted, write-ahead

**The invariant (round 5; every other audit rule in this document follows from it).** The audit log is an
append-only, hash-chained sequence of fsynced **segments** plus one root-owned **checkpoint** (history id, last seq,
last record hash, live-segment byte length, the manifest of closed segments, the retention anchor and at most one
recorded pending rotation or prune). Genesis is written **only** by the explicit root command
`cortados-broker audit init`, which refuses (`audit_prior_state`) if **any** prior audit state exists (§6.3 defines
the set: a checkpoint, a checkpoint temp file, any segment or partial segment, any archived history). Install calls
`init` only when it observes no prior audit state at all; otherwise install **only verifies** and writes no audit
state. The daemon never writes genesis; it starts only if the checkpoint verifies against the chain tail, after at
most the bounded repairs §6.3 lists (truncate one torn trailing line, adopt the one record past the checkpoint,
finish a recorded rotation or prune); in every other case it refuses with a fixed reason (§12) and writes nothing.
Nothing ever silently resets history: a new history is only the owner's `cortados-broker audit init --after-loss`,
which archives the old state and records `prev_terminal_checkpoint` in the new genesis. §6.3 gives the mechanics and
the lifecycle state table that checks this invariant against every event.

Who may write what: the **daemon** (broker principal, holding the audit lock) appends records to the live segment,
truncates a torn tail, renames and creates segments during rotation and unlinks pruned ones; the **checkpoint
helper** (root, reachable only by the broker principal) replaces the checkpoint and refuses any checkpoint that lowers
the seq, drops a listed segment outside a recorded prune, or changes the history id; **`audit init`** (root, holding
the audit lock) is the only code that creates a checkpoint where none exists or starts a new history id. Install is a
caller of `audit init` and of the read-only verifier, nothing else. `audit verify` (below) never writes.

Segments live in `<broker state>/audit/` (broker-owned 0700 directory; files 0600; owner-uid children cannot read
them): the live segment `audit.jsonl` and closed segments `audit-<first seq, 12 digits>.jsonl`. One record is one
canonical JSON object plus newline (JSON escapes newlines, so a record never contains a raw newline byte). A single
serialized writer opens with `O_APPEND` (no symlinks; owner/mode checked), writes the whole record, flushes and
`fsync`s, then has the helper checkpoint it, **before** the action takes effect or its success is acknowledged (write
order: §6.3). No adapter dispatch, token delivery, approval activation/consumption, revocation acknowledgement or
secret mutation precedes its durable, checkpointed event. Any audit write failure — a partial or short write, an
`fsync` error, a checkpoint failure, a rotation or prune step, or disk full — refuses the action (no successful
acknowledgement, no dispatch), and the daemon closes every listener and exits with `audit_write_failed:<phase>` or
`audit_disk_full:<phase>`; launchd restarts it and the next start re-verifies (§6.3). Revocation failure therefore
cannot leave a usable token: no listener survives it, and restart revokes every token (§6.2). Already-dispatched
effects cannot be undone; their outcomes remain uncertain until recovery. Error reporting is a fixed reason only,
never the failed payload; an unavailable audit cannot record its own failure, so stderr/health report that reason
without claiming durability. Records are never dropped, skipped, or held in memory to be written later.

Closed record schema (non-applicable fields are null, never arbitrary caller strings):

| Fields | Meaning |
|---|---|
| `v, history_id` | Record schema version (integer, starts at 1; upgrade rule §6.3); the 128-bit random id `audit init` gave this history, the same in every record of it |
| `seq, wall_time, event, epoch` | Strictly increasing integer across rotations/restarts (the **only** order; `wall_time` is metadata, §6.3 clock rows); UTC wall time; allowlisted event; broker boot id (0 for genesis) |
| `genesis_mode, prev_terminal_checkpoint` | Genesis only: `install` (plain `audit init`) or `after_loss` (`audit init --after-loss`); for `after_loss`, `{archive_id, history_id, seq, record_hash}` of the archived checkpoint (the last three null when no checkpoint existed to archive); null for `install` |
| `segment, anchor_seq, anchor_hash, repair` | `audit_rotated`: the closed segment's name; `audit_retained`: the new retention anchor (first retained seq and its `prev_hash`) and, in `segment`, the last pruned segment; `audit_repaired`: the fixed repair code of §6.3 (`torn_tail_truncated`, `record_adopted`, `rotation_completed`, `prune_completed`) |
| `task_id, token_id, principal` | Validated task id; full SHA-256 fingerprint of the random token (never bearer material); authenticated role `runner/owner/broker` plus fixed peer principal/uid |
| `server, tool, call_hash, call_id, approval_id` | Validated bounded names, SHA-256 of canonical `[server, tool, args]` (the policy's exact-call encoding); broker-generated correlation ids |
| `decision, reason, approving_principal, approved_at` | Allowlisted decision and fixed reason code; authenticated `cortadosadmin` identity and grant time on grant/consume and linked decisions, never a caller's claim |
| `secret_name, operation_id, prev_hash, record_hash` | Validated profile/name only for secret changes; generated operation id; previous record hash; SHA-256 of canonical record excluding `record_hash` |

Event vocabulary: `audit_genesis`, `token_minted`, `token_revoked`, `token_expired`, `approval_requested`,
`approval_granted`, `approval_denied`, `approval_consumed`, `approval_expired`, `call_decision`, `call_outcome`,
`secret_set`, `secret_removed`, `secret_outcome`, `broker_start`, `broker_stop`, `broker_recovered`, `audit_rotated`,
`audit_retained`, `audit_repaired`. `audit_genesis` is `seq: 0` of a history and is written only by
`cortados-broker audit init` (plain, called by install §11.3 step 8, or `--after-loss` by the owner), never by the
daemon; besides the common fields (`v`, `history_id`, `seq`, `wall_time`, `event`, `epoch: 0`, `prev_hash: null`,
`record_hash`) it carries exactly `genesis_mode` and `prev_terminal_checkpoint`, every other field null. Token mint events include validated scope/tier/expiry metadata, never a token. Revocations
carry one of `task_end|cancel|cap|owner|expiry|restart`; expiry records `token_expired` then `token_revoked`
before acknowledging refusal. Approval reasons are `requested|owner|consumed|expiry|task_end|restart` or a fixed
policy refusal from §12; admin denial text is not logged. Call decisions are `allowed|ask|denied`, outcomes
`succeeded|failed|unknown`; reason codes are the closed §12/policy vocabulary, not upstream errors or payloads.
Every decision needing an approval links its `approval_id` and approving principal/time. Under the per-approval
lock: recheck exact task/hash/class, token, expiry and band; persist `approval_consumed`, remove authority,
persist `call_decision: allowed`, then dispatch. Failed checks do not dispatch; a failure between consumption
and dispatch loses the grant, never restores it. Each call gets a unique `call_id`; its result is audited before
return. `approval_requested` precedes publishing a pending ask; grant/deny/expiry precedes the state transition.

**Redaction is schema-based, not just a regex.** No tokens, secret values, OAuth material, argument values, prompt
text, result bodies, raw exceptions or upstream stderr ever enter audit, projections or ordinary logs. Only hashes
represent calls. Unknown names are bounded validated identifiers (invalid names map to a fixed placeholder);
secret events contain the name, never a value or value hash. Pending-ask argument files (§5.2) are private transient
approval-display data, not audit logs; removed on expiry/revoke/restart. Planted canary strings test every log path.

Rotation closes the live segment once its UTC open date has passed (a new file name by **first seq**, never by
date, so a wrong clock cannot collide two names); the next segment continues seq/hash. Keep at least 30 days (one
monthly incident-review window; less loses recent evidence, more grows private disk use) **and** all events needed
for still-live tokens/asks/unresolved operations, even if older. Rotation and pruning are the two-phase steps of
§6.3: each is first recorded (an `audit_rotated` / `audit_retained` record, then a checkpoint naming the pending step)
and only then performed, so a crash at any point leaves a state the next start either finishes or refuses. Pruning
moves the retention anchor forward; it never resets to a new genesis. The checkpoint (with its manifest and anchor)
lives in the root-owned `/var/db/cortados-broker/` (0750 root:`cortadosbroker`, file 0640), readable to the broker for
verification, writable only by the helper and `audit init`, unreadable/unwritable to owner-uid children. This is
install plumbing, not a mint or approve endpoint.

Owner command `sudo -u cortadosadmin cortados-broker-admin audit verify` checks the record versions and schema,
redaction fields, complete newline records, contiguous seq, every record hash and `prev_hash` across segments, the
manifest (every listed segment present with its recorded length and last hash; no unlisted file), the retention anchor
and the final checkpoint. It never writes. While the daemon runs, it asks the daemon, which verifies under its writer
mutex; otherwise it runs the offline verifier, which takes the audit lock (§6.3) and reads. Exit 0: the chain verifies
exactly. Exit 3: it verifies apart from one recoverable condition of §6.3 (torn tail, one unchecked record, a recorded
rotation or prune) that the next daemon start repairs; the condition is named. Exit 1: a fixed refusal reason of §12,
printed. A hash chain alone cannot detect deleting its tail: the independently protected checkpoint detects that;
neither protects against trusted root rewriting both, and a broker-uid compromise can forge future events (R-STDIO
remains).

### 6.2 CRASH AND RESTART

Persisted: the audit chain/checkpoints, secret store, validated configuration, digest-only token metadata and
transient private ask files. Not persisted as authority: live token acceptance, grants, upstream sessions,
in-flight execution or taint state. Audit replay is recovery/accounting only, **never** an approval loader.

Before binding HTTP or admin/mint sockets the daemon runs the **start sequence** of §6.3 and nothing else: check
directory owners/modes, take the audit lock, classify the audit state, verify the whole retained chain against the
checkpoint, perform at most the bounded repairs §6.3 lists, then write `broker_start`. Every classification that is
not "verifies" or "verifies with a listed recoverable condition" is a refusal with its fixed §12 reason
(`audit_not_initialized`, `audit_checkpoint_missing`, `audit_corrupt`, `audit_version_unsupported`, `audit_locked`,
`audit_dir_invalid`), no socket is bound and nothing is written; the lifecycle state table (§6.3) is the complete
list. The daemon has no code path that writes a genesis record or a first checkpoint, so no crash, deletion or
truncation can make it infer "nothing written yet" about a host that already had history. The owner inspects and
archives the evidence under sudo and, only if history is truly lost, runs `audit init --after-loss` (§6.3), which
records `prev_terminal_checkpoint`; that is never a side effect of starting the daemon or of install. After
`broker_start`, replay and durably reconcile:

1. Every minted token without a revocation receives `token_revoked` reason `restart`, including expired ones
   (also `token_expired` if due). Token files cannot override replay. Retain fingerprints/tombstones for their
   remaining life so old callers get `broker_restarted` (401), never a revived token.
2. Every pending or granted-but-unconsumed approval receives `approval_expired` reason `restart`; remove ask
   files and all start approvals too. Never auto-grant; consumed grants stay consumed.
3. Every `call_decision: allowed` without a terminal outcome receives `call_outcome: unknown` reason
   `broker_restarted`. This includes the window before actual dispatch: the broker cannot know whether the
   upstream acted. No automatic outward retry (nor automatic retry of other calls during recovery); the owner
   checks upstream state before authorizing any new attempt. No exactly-once claim.
4. Reconcile unresolved secret intents as below; write `broker_recovered` before serving. Recovery is idempotent:
   a second crash resumes only missing terminal events. A graceful stop writes `broker_stop` before closing;
   it does not exempt the next start from revoking tokens.

**Runner choice:** no automatic re-mint for a still-running task. On `broker_restarted` the runner terminates the
sandbox, marks the task failed with that reason, and settles its redacted result; a fresh owner-requested start
must mint a new token and obtain new approvals. This sacrifices availability rather than silently resetting taint,
approval context or replaying an uncertain effect. A dead broker gives sessions/relay/runner `broker_unreachable`;
they fail closed, do not retry outward calls, and never fall back to vendor credentials or the legacy path.
A revoke unavailable at task end remains pending in the runner; relay binding is removed immediately and the runner
retries revocation only, not calls. Recovery revokes it in any case.

Clock policy: wall time is audit metadata, not a source of renewed authority and never the audit order (seq is).
Within a boot, token/approval TTL uses a monotonic deadline capped by the mint's wall expiry. Backward wall movement
never extends TTL; a forward jump past wall expiry expires it. Clock rollback detected against the last audit wall
time, or a forward jump of more than 24 h against the monotonic clock within a boot, refuses new mints/grants
`clock_untrusted` and suspends retention pruning until owner correction; audit appends, verification and restart
invalidation continue regardless of clock (§6.3 clock rows).

Secret writes use a write-ahead `secret_set/secret_removed` intent with generated operation id before the store
mutation, then `secret_outcome` before CLI success. Keychain writes are atomic **per item**, not a transaction with
audit; the file backend uses atomic replace + file/directory fsync. A crash can leave the old or new whole item,
never a half-value; a durable intent is not proof the mutation happened. Unfinished operations get
`secret_outcome: unknown` on recovery, and the affected name is blocked from injection (`secret_state_unknown`)
until the owner explicitly sets/removes it again. No value is recovered from audit. CLI disconnect/write failure
reports failure or `secret_state_unknown`, never claims success; it instructs owner reconciliation by name.
This also applies to OAuth store updates; no uncertain credential is injected.

### 6.3 AUDIT MECHANICS AND LIFECYCLE STATE TABLE

This section is the single place the audit lifecycle is decided; §6.1's invariant is its summary, and §6.2, §11.3,
§12 and §13.1 refer here instead of restating cases. Every actor runs the same read-only **classification** first and
acts only on its result; no actor has an "otherwise" branch that writes.

**Paths and "prior audit state".** Root-owned `/var/db/cortados-broker/` (0750 root:`cortadosbroker`) holds
`audit.lock` (empty, 0640), `checkpoint.json` (0640), the helper's `checkpoint.json.tmp` and `archive/` (0700 root).
The broker-owned `<broker state>/audit/` (0700) holds the segments. **Prior audit state** is any of: `checkpoint.json`,
`checkpoint.json.tmp`, any file of any name in `<broker state>/audit/`, any entry in `archive/`. The empty directories
and the empty lock file are not audit state. A path that is a symlink, or has the wrong owner or mode, is
`audit_dir_invalid:<path>` for every actor, before anything else is read.

**The lock.** Every actor that reads or writes audit state — the daemon, install, `audit init` (plain and
`--after-loss`) and the offline verifier — first takes `flock(LOCK_EX | LOCK_NB)` on `audit.lock`; failure is
`audit_locked` and the actor stops having written nothing. The daemon holds it for its whole life; install from step
1 to the end of step 8 (§11.3; it runs `init` in-process under the lock it holds); `init` and the offline verifier for
their run. The kernel releases it when the holder exits or crashes, so there is no stale lock to clear. Owner-uid
processes cannot open the file (0640, not in the group), so they cannot hold it to deny service.

**Write order (every record).** W1: one `write()` of the whole record on the `O_APPEND` live segment (a short write is
a failure). W2: `fsync` the segment. W3: the helper writes `checkpoint.json.tmp` (`O_TRUNC`), `fsync`s it, renames it
over `checkpoint.json` and `fsync`s the directory. W4: only then act or acknowledge. A new segment is always created
with `O_CREAT | O_EXCL`, `fsync`ed, and its directory `fsync`ed. The writer appends record *n + 1* only after *n* is
checkpointed, so at most **one** record, or one torn fragment of one, can ever lie past the checkpoint. The checkpoint
records the live segment's byte length `live_bytes`. Before each W3 the daemon also checks that the live path's inode
is still the one its descriptor writes (a deleted or replaced live segment while serving is `audit_corrupt`, exit).
`checkpoint.json.tmp` is never read; while a checkpoint exists, a stale temp file is ignored and overwritten by the
next W3.

**Classification (read-only; the same code in daemon, install, `init` and verify).** In this order, the first match
wins and each result is exactly one of:

| Result | Condition |
|---|---|
| `none` | no prior audit state |
| `audit_checkpoint_missing` | prior audit state but no `checkpoint.json` (an interrupted `init`, or a deleted checkpoint; the two cannot be told apart, so both need the owner) |
| `audit_version_unsupported` | the checkpoint's format version, or any record's `v`, is outside the running code's read set, or `v` decreases along seq |
| `audit_corrupt` | anything in the chain differs from the checkpoint and is not one of the three recoverable conditions below: a record that fails schema/hash/`prev_hash`/seq/`history_id`; a listed segment missing, of another length or another last hash; an unlisted file in `<broker state>/audit/`; the live segment absent (outside rotation phase R3) or shorter than `live_bytes`; a tail other than the two allowed |
| recoverable: `torn_tail` | the bytes past `live_bytes` are non-empty and contain **no** newline byte (one incomplete trailing line) |
| recoverable: `unchecked_record` | the bytes past `live_bytes` are exactly one newline-terminated record with seq = checkpoint seq + 1, `prev_hash` = checkpoint hash, the same `history_id` and a readable `v` |
| recoverable: `pending_step` | the checkpoint records a pending rotation or prune and the files match one of its phases (below) |
| `clean` | the chain, manifest, anchor and checkpoint match exactly, no tail, no pending step |

Only one recoverable condition can hold at a time (the write order allows one record or one fragment past the
checkpoint, and no record is appended while a step is pending), except that an adopted `audit_rotated` or
`audit_retained` record continues directly into its pending step.

**Tail rule.** Exactly one incomplete trailing line past the checkpoint may be truncated (`torn_tail`); exactly one
complete record past it may be adopted (`unchecked_record`). Everything else past the checkpoint, and anything at
or before it that differs, is `audit_corrupt`. Truncation never reaches below `live_bytes`.

**Rotation and pruning: two-phase, crash-safe.** Rotation: R1 append `audit_rotated` (its `segment` names the target
`audit-<first seq>.jsonl`; it is always the last record of its segment); R2 checkpoint it with the pending rotation
(target, first/last seq, length, last hash); R3 rename `audit.jsonl` to the target (the target's absence is checked
under the lock first) and `fsync` the directory; R4 create the new empty `audit.jsonl` (`O_EXCL`) and `fsync` file and
directory; R5 checkpoint: the target joins the manifest, `live_bytes = 0`, no pending step. Recovery from the recorded
phase: live has exactly the recorded length and no target → redo R3–R5; no live and the target matches → R4–R5; live
empty and the target matches → R5. Pruning (oldest closed segments only): P1 append `audit_retained` (new anchor and
last pruned segment); P2 checkpoint the new anchor, the shortened manifest and the pending prune list; P3 unlink the
listed segments and `fsync` the directory; P4 checkpoint with no pending step. Recovery: unlink any still-present
listed segment, then P4. Any other file combination while a step is recorded is `audit_corrupt`. A segment is
eligible for pruning only if its last record is ≥ 30 days old by the wall clock, at least 30 newer closed segments
exist, no live token, ask or unresolved operation reaches back into it, and the clock is not `clock_untrusted`; so one
wrong clock reading cannot prune retained evidence.

**Disk full and other write errors.** No record is ever dropped or deferred. `ENOSPC` in any phase is
`audit_disk_full:<phase>`, any other write/fsync/rename error `audit_write_failed:<phase>`, with phase ∈ `append`,
`checkpoint`, `rotate`, `prune`, `repair`, `init`. The daemon refuses the action that needed the record, acknowledges
nothing, closes every listener and exits; launchd restarts it, and the next start classifies again: partial bytes are
a `torn_tail`, an fsynced record without its checkpoint is an `unchecked_record`, an unfinished rotation or prune is a
`pending_step`. While space is still short, that start's first write fails and it refuses with the same reason,
having changed nothing beyond a completed truncation (which frees space and loses no record: the fragment was never a
record). `init` that hits an error removes the files it created in that run (by inode), `fsync`s the directory and
refuses; if that cleanup also fails, the residue is classified `audit_checkpoint_missing` (row L14).

**Versions and upgrade.** Every record has `v`; the checkpoint has its own format version. The code declares a read
set and one write version for each. Records are never rewritten: an upgrade appends at the new write version after the
old records, so `v` is non-decreasing along seq, and each record is hashed in its own version's canonical encoding.
The helper writes the new checkpoint format at its next normal W3 and reads the old one until then. A version outside
the read set (a downgraded binary meeting newer records, or a read version dropped while a retained segment still
holds it) is `audit_version_unsupported` for every actor, and nothing is written; a read version may leave the code
only in a release after the last segment holding it has been pruned.

**`audit init` (root; the only genesis writer).** Plain: create the lock directory and lock file if absent, take the
lock — called in-process from install's step 8, it instead reuses the lock install already took in step 1 (the same
open file description), never opening and locking the file a second time: `flock` is scoped to the open file
description, not the process, so a fresh open+lock by the same process would contend with itself and refuse
`audit_locked` against its own holder — classify; anything but `none` → `audit_prior_state`, nothing written. On `none`: create `<broker state>/audit/`
if absent, I1 create `audit.jsonl` (`O_EXCL`) holding the genesis record (`genesis_mode: install`, a fresh
`history_id`), `fsync` file and directory; I2 write the first checkpoint by W3. A crash before I2 is durable leaves
residue that classifies `audit_checkpoint_missing`. `--after-loss` (owner only, `sudo`): take the lock, classify;
`none` → refuse `audit_not_initialized` (use plain `init`); `clean` or recoverable → refuse `audit_intact`;
`audit_version_unsupported` → refuse with it (install the code that reads it; nothing is lost); only
`audit_checkpoint_missing` or `audit_corrupt` proceed: write `archive/<archive_id>/manifest.json` naming what will
move, move every segment, temp and the checkpoint (if any) into `archive/<archive_id>/` (moves, never deletes;
`fsync` each directory), then I1–I2 with `genesis_mode: after_loss` and `prev_terminal_checkpoint` =
`{archive_id, history_id, seq, record_hash}` of the archived checkpoint (the last three null when there was none).
A crash during `--after-loss` leaves `audit_checkpoint_missing` or `audit_corrupt`; re-running it continues with a
new archive id, and every archive keeps what it moved.

**Start sequence (daemon).** S1 path checks (`audit_dir_invalid:<path>`; the lock file absent with no prior audit
state is `audit_not_initialized`, absent with prior audit state is `audit_dir_invalid:audit.lock`). S2 the lock. S3
classify: `none` → `audit_not_initialized`; a refusal result → that reason; no socket bound and nothing written in
any of these. S4 only for a recoverable result, its repair: truncate the torn tail to `live_bytes` and `fsync`;
or adopt the one record by W3; or finish the recorded step; then append `audit_repaired` with the repair code. S5
`broker_start`, the replay of §6.2, `broker_recovered`, then bind. The daemon never runs `init` and has no other
write path at start.

**Install (§11.3).** Step 1 runs S1–S3 under the lock it then keeps: `none` → step 8 runs plain `init` (which
classifies again under the same lock); `clean` or recoverable → install continues and writes **no** audit state
(verify exit 0 or 3; a recoverable condition is printed and left for the daemon's S4); any refusal result → install
stops before step 2 with that reason, having written nothing except the lock file and its directory if they were
absent.

**Lifecycle state table.** Broker states (the state **before** the event): **N** no prior audit state; **G** genesis
only (checkpoint at seq 0, no `broker_start` yet); **V** serving: checkpoint past genesis, no closed segment, last
stop not clean (the daemon runs and holds the lock, or was killed); **C** stopped cleanly: last record
`broker_stop`, no closed segment; **R** after rotation: at least one closed segment (running or stopped). "Writes"
means audit state; the lock file is never counted.

| Row | Event | States | Required behaviour | Writes | Reason (§12) | Acceptance test (§13.1) |
|---|---|---|---|---|---|---|
| L1 | Install (first ever) | N | step 1 classifies `none`; steps 2–7; step 8 plain `init`; step 9 loads the daemons, which start (L9) | genesis segment + first checkpoint | — | `test_fresh_install_starts` |
| L2 | Install again (same code, or upgrade within the read set), daemon stopped | G, V killed with no tail, C, R | step 1 classifies `clean`; install changes no audit byte; exit 0 | nothing | — | `test_reinstall_after_serving_no_change` |
| L3 | Install again, daemon stopped, a recoverable condition present | V killed, R | step 1 classifies `torn_tail` / `unchecked_record` / `pending_step`; install prints it, writes no audit state, exit 0; the daemon's S4 repairs it (L10–L12) | nothing | — | `test_reinstall_recoverable_tail_no_change` |
| L4 | Any actor while another holds the lock: two daemons; daemon + install (either order); two installs; `init` + `init` (incl. install's); `--after-loss` or offline verify + any | G, V, C, R; in N the first holder is install or `init` | the later actor stops before reading or writing; launchd retries a refused daemon, install loads the daemons only after releasing the lock (step 9) | nothing by the refused actor | `audit_locked` | `test_audit_lock_exclusive` |
| L5 | Install over prior state that does not verify | any state after L13/L16/L17 damage, or an out-of-read-set version | step 1 classification refuses; install stops before step 2 | nothing | `audit_corrupt` / `audit_checkpoint_missing` / `audit_version_unsupported` / `audit_dir_invalid:<path>` | `test_reinstall_log_deleted_refuses` |
| L6 | Upgrade with every retained version in the new read set | G, V, C, R | install verifies with the new code (L2/L3); the daemon then appends at the new write version; the checkpoint format changes at its next W3; no record rewritten | nothing at install; normal appends | — | `test_upgrade_mixed_versions_verify` |
| L7 | A version outside the read set (downgrade; dropped read version still retained; decreasing `v`) | G, V, C, R | daemon, install and verify refuse | nothing | `audit_version_unsupported` | `test_version_unsupported_refuses` |
| L8 | Daemon start with nothing installed | N | S1/S3 refuse; no socket bound | nothing | `audit_not_initialized` | `test_no_genesis_refuses` |
| L9 | Daemon start, chain clean | G, C, R stopped; V killed with no tail | S5: `broker_start`, replay, `broker_recovered`, bind | normal records | — | `test_fresh_install_starts`, `test_restart_tokens` |
| L10 | Crash mid-append: torn last line | G, V, C, R (the torn line is the event being written, e.g. `broker_start` from G or C) | S4 truncates exactly the fragment to `live_bytes`, `audit_repaired: torn_tail_truncated`, then S5; install/verify: exit 0/3, no write | truncation + records | — | `test_torn_tail_truncated_once` |
| L11 | Crash between append and checkpoint | G, V, C, R | S4 adopts the one record (W3), `audit_repaired: record_adopted`, then S5, whose replay treats an unacknowledged mint as revoked and an `allowed` call as outcome unknown; an adopted `audit_rotated`/`audit_retained` continues as L12 | checkpoint + records | — | `test_unchecked_record_adopted` |
| L12 | Crash during rotation (after R1–R4) or pruning (after P1–P3), including by `ENOSPC` | V, R | S4 finishes the recorded step from its phase, `audit_repaired: rotation_completed` / `prune_completed`, then S5 | the step's remaining file operations + records | — | `test_rotation_crash_each_phase`, `test_prune_crash_each_phase` |
| L13 | A tail or file set not allowed by the tail rule or a recorded phase (two fragments, a torn fragment followed by bytes, a newline-terminated non-record, a record with the wrong seq/hash/history, files matching no phase) | G, V, C, R | every actor refuses | nothing | `audit_corrupt` | `test_corrupt_start` |
| L14 | Crash during plain `init` (after I1, before I2 durable) or during `--after-loss` | N (plain `init` writes only from N); a refused state (`--after-loss`) | the residue classifies `audit_checkpoint_missing` (or `audit_corrupt`): daemon and install refuse, plain `init` refuses `audit_prior_state`; the owner runs `--after-loss` (L24) | nothing until the owner acts | `audit_checkpoint_missing` | `test_init_crash_needs_after_loss` |
| L15 | Plain `init` on prior state | G, V, C, R, and any residue | refuses before writing | nothing | `audit_prior_state` | `test_init_refuses_prior_state` |
| L16 | Live segment deleted or replaced; a closed segment deleted; a segment truncated below its recorded length; an unlisted file added | G, V, C, R (a running daemon detects a deleted live segment at its next W3 inode check and exits) | every actor refuses; never read as "nothing written yet" | nothing | `audit_corrupt` | `test_reinstall_log_deleted_refuses`, `test_corrupt_start` |
| L17 | Checkpoint deleted | G, V, C, R (a running daemon's next W3 finds no checkpoint; the helper never creates one, and the daemon exits) | every actor refuses; plain `init` refuses `audit_prior_state`; only `--after-loss` | nothing | `audit_checkpoint_missing` | `test_checkpoint_deleted_refuses` |
| L18 | Wall clock moves backwards | N, G, V, C, R | seq stays the only order; verify never compares wall times; the daemon starts and appends; new mints/grants refused; rotation waits for the live segment's open date to pass; no pruning | normal records | `clock_untrusted` | `test_clock_skew_seq_order` |
| L19 | Wall clock moves forwards | N, G, V, C, R | TTLs expire early, never later; rotation may come early (names by seq, no collision); a within-boot jump > 24 h → mints/grants refused and pruning suspended; pruning also needs 30 newer closed segments | normal records | `clock_untrusted` (jump > 24 h only) | `test_clock_skew_seq_order` |
| L20 | `ENOSPC` / I/O error on append | G, V, C, R | refuse the action, acknowledge nothing, close listeners, exit; next start: L10 for partial bytes, else L9; refuses again while space is short | at most a torn fragment | `audit_disk_full:append` / `audit_write_failed:append` | `test_enospc_fail_closed` |
| L21 | `ENOSPC` / I/O error on checkpoint | G, V, C, R | as L20; the fsynced record is adopted at the next start (L11) | the one unchecked record | `audit_disk_full:checkpoint` / `audit_write_failed:checkpoint` | `test_enospc_fail_closed` |
| L22 | `ENOSPC` / I/O error on rotation, pruning or a start repair | V, R (rotation, pruning); G, V, C, R (repair) | exit; the recorded step or repair is redone at the next start (L10–L12) | the step's partial file operations, all recorded first | `audit_disk_full:rotate\|prune\|repair` / `audit_write_failed:<same>` | `test_enospc_fail_closed` |
| L23 | `ENOSPC` / I/O error during plain `init` | N | `init` removes what it created in that run and refuses; N stays N; install stops; failed cleanup → L14 | nothing | `audit_disk_full:init` / `audit_write_failed:init` | `test_init_failure_leaves_no_state` |
| L24 | Owner runs `audit init --after-loss` | N → refuse `audit_not_initialized`; G, V, C, R verifying (clean or recoverable) → refuse `audit_intact`; out-of-read-set → refuse `audit_version_unsupported`; after L13/L14/L16/L17 → proceed | proceeding: archive by move, then a new genesis with `genesis_mode: after_loss` and `prev_terminal_checkpoint` | archive + new genesis + checkpoint (proceeding only) | `audit_not_initialized` / `audit_intact` / `audit_version_unsupported` | `test_after_loss_genesis` |
| L25 | An event that cannot happen in the state: deleting a file the state does not have (any file in N; a closed segment in N, G, V, C); a rotation/prune crash or `ENOSPC` while no daemon is serving (N, G, C: a daemon started from G or C is in V before it can rotate) | as listed | the state is unchanged, so its own rows apply (start L8/L9, install L1/L2) | nothing | that row's | `test_lifecycle_table_complete` |
| L26 | A symlinked path, or one with the wrong owner or mode, anywhere the §6.3 "Paths" paragraph names: `/var/db/cortados-broker/` itself, `audit.lock`, `checkpoint.json`, `checkpoint.json.tmp`, `archive/` or an entry in it, `<broker state>/audit/` itself, or any segment in it | N, G, V, C, R | Checked first, before any classification read (the "before anything else is read" rule): the daemon's S1, install's step 1, plain `init`, `--after-loss` and the offline verifier each refuse immediately, before touching the lock or reading further, and write nothing | nothing | `audit_dir_invalid:<path>` | `test_audit_dir_invalid` |

**Coverage matrix.** Every event × state cell names its row; there is no blank cell and no "otherwise".
`test_lifecycle_table_complete` encodes this matrix as data and fails if any cell is missing or names a row whose
test does not exist. "+L4" means: if the daemon is running (V or R running), the event first meets the lock (L4).

| Event | N | G | V | C | R |
|---|---|---|---|---|---|
| Daemon start | L8 | L9 | L9 / L10 / L11 (killed), L4 (running) | L9 | L9–L12 (stopped or killed), L4 (running) |
| Fresh install | L1 | L2 (not fresh: verify only) | L2 / L3, +L4 | L2 | L2 / L3, +L4 |
| Reinstall | L1 | L2 | L2 / L3, +L4 | L2 | L2 / L3, +L4 |
| Upgrade (record/checkpoint version change) | L1 | L6 / L7 | L6 / L7, +L4 | L6 / L7 | L6 / L7, +L4 |
| Crash mid-write: torn last line | L14 (only `init` writes in N) | L10 | L10 | L10 | L10 |
| Crash between append and checkpoint | L14 | L11 | L11 | L11 | L11 |
| Crash during rotation | L25 | L25 | L12 | L25 | L12 |
| Crash during `init` | L14 | L15 (refused before any write) | L15 | L15 | L15 |
| Live log deleted | L25 | L16 | L16 | L16 | L16 |
| Rotated segment deleted | L25 | L25 | L25 | L25 | L16 |
| Checkpoint deleted | L25 | L17 | L17 | L17 | L17 |
| Log truncated | L25 | L16 | L16 (L10 if only bytes past `live_bytes` are cut) | L16 | L16 (L10 likewise) |
| Clock backwards | L18 | L18 | L18 | L18 | L18 |
| Clock forwards | L19 | L19 | L19 | L19 | L19 |
| `ENOSPC` on append | L23 (`init`'s append) | L20 | L20 | L20 | L20 |
| `ENOSPC` on checkpoint | L23 (`init`'s checkpoint) | L21 | L21 | L21 | L21 |
| `ENOSPC` on rotation | L25 | L25 | L22 | L25 | L22 |
| Two daemons | L8 (both; or L4 + L8 if a lock file exists) | L4 + L9 | L4 + L9 / L10 / L11 | L4 + L9 | L4 + L9–L12 |
| Daemon + install | L1, then L9 at step 9 (a daemon trying earlier: L8 before the lock file exists, L4 after) | L4 for the later; the first: L9 or L2 | L4 for the later; the first: L9–L11 or L2 / L3 | L4 for the later; the first: L9 or L2 | L4 for the later; the first: L9 / L12 or L2 / L3 |
| Two installs | L4 + L1 | L4 + L2 | L4 + L2 / L3 | L4 + L2 | L4 + L2 / L3 |
| `init` racing `init` | L4 + L1, rerun L15 | L4 / L15 | L4 / L15 | L4 / L15 | L4 / L15 |
| Owner `--after-loss` | L24 | L24 | L24 | L24 | L24 |
| Invalid symlink/owner/mode path (dir, lock, checkpoint, temp, archive or segment) | L26 | L26 | L26 | L26 | L26 |

The table is the specification: §6.1, §6.2, §11.3 and §12 add no case it lacks, and a build that finds an event or
state it cannot place in a row stops and reports it (`[ESCALATE]`) rather than choosing a behaviour.

## 7. Adapters

One upstream per (server, task), created on first call, ended at revoke; `max_upstreams = 16` (2 × the default sandbox
slots; a new task's first call waits as in §6).

### 7.1 Remote MCP over HTTP (`adapters/mcp_http.py`): centralized OAuth

- The broker is the OAuth client (authorization code + PKCE; dynamic client registration when offered, else the owner
  enters a client id at sign-in). Tokens in the store under `<server>/oauth`. Sign-in is §8.4; agents never trigger one.
- `Authorization: Bearer <access>` added per call; on 401 one single-flight refresh per server, stored, retried once; a
  second 401 is `not-signed-in:<server>`.
- HTTPS upstreams only; the task's headers never reach the upstream and vice versa (envelopes rebuilt).

### 7.2 Local MCP over stdio (`adapters/mcp_stdio.py`)

- Spawned as `cortadosbroker`, cwd a fresh 0700 dir under the broker's tmp, env allowlist (`PATH`, `HOME` = the broker's
  home, `LANG`, `TMPDIR`) plus only the secrets the manifest names (`"env": {"NOTION_TOKEN": "@secret:notion/token"}`);
  manifest `files` written 0600 into that dir. `command` must be an absolute path to a regular file not writable by the
  owner uid (root-owned or broker-owned); `PATH` lookup refused.
- Ended at revoke (SIGTERM, 5 s, SIGKILL); dir and files removed then and by the daily sweep ("env/files cleanup").
- Host `connectors.mcp.json` stdio entries migrate by an owner-run dry-run import that prints the `secrets set` commands
  and writes nothing; the owner moves every value himself.

### 7.3 GitHub: reads through the existing `gh` login, via `cortados-gh-read`

The constraint: the Air already has the owner's `gh` login; no new PAT, no copy of that login, no token extraction.

**Executor.** `cortados_router/broker/gh_read_executor.py`, run as the **owner** user by the LaunchAgent
`com.cortados.gh-read` in the owner's `gui/<uid>` domain (the launch context in which the owner's stored `gh` login is
expected to be readable; `Background` sessions cannot read the login Keychain, §1). It serves `gh-read.sock` (§4.3) and
accepts only peer uid `cortadosbroker`. It holds **no credential**: it never reads `hosts.yml`, the Keychain or any token;
`gh` reads its own login when it runs.

**Closed request schema** (one JSON object, unknown keys refused):

| Op | Arguments (validated) | Fixed argv suffix (`gh api --method GET --hostname github.com -H "Accept: application/vnd.github+json" -H "X-GitHub-Api-Version: 2022-11-28" <path>`) |
|---|---|---|
| `get_issue` | `repo`, `number` (1..10^9) | `/repos/{o}/{r}/issues/{n}` |
| `list_issues` | `repo`, `state` ∈ `open|closed|all`, `per_page` 1..100, `page` 1..10 | `/repos/{o}/{r}/issues?state=…&per_page=…&page=…` |
| `get_pr` | `repo`, `number` | `/repos/{o}/{r}/pulls/{n}` |
| `list_prs` | `repo`, `state`, `per_page`, `page` | `/repos/{o}/{r}/pulls?state=…&per_page=…&page=…` |
| `get_file` | `repo`, `path` (segments `[A-Za-z0-9._-]+`, no `.`/`..` segment, ≤ 512 chars), `ref` (`[A-Za-z0-9._/-]{1,200}`, no `..`) | `/repos/{o}/{r}/contents/{path}?ref={ref}` (percent-encoded by the executor) |
| `search_code` | `repo`, `query` (≤ 256 chars) | `/search/code?q={urlencode(query)}+repo:{o}/{r}` |
| `list_runs` | `repo`, `per_page`, `page` | `/repos/{o}/{r}/actions/runs?per_page=…&page=…` |

`repo` must match `^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$` **and** be listed in the executor's own
`allowed_repos` (owner-written `~/.config/cortados/gh-read.json`, closed schema; missing or malformed → the executor
refuses every request `gh_read_config_invalid`).

**What it never does**: run any `gh` subcommand but `api`; pass `--method` other than `GET`; pass `-f`, `-F`,
`--field`, `--raw-field`, `--input`, `--paginate`, `--hostname` other than `github.com`, or any argv element, header, path
or host taken from the request; run `gh auth …`, `gh config …`, `gh extension …`, `gh alias …`; read, print or forward a
credential. The argv is a Python list built from the template (`shell=False`).

**Process hygiene**: `gh` is the absolute path pinned in `gh-read.json` (realpath, a regular file owned by root or the
owner, not group/world-writable; checked per call); env exactly `HOME=<owner home>`, `PATH=/usr/bin:/bin`, `LANG=C.UTF-8`,
`NO_COLOR=1`, `GH_PROMPT_DISABLED=1`, `GH_NO_UPDATE_NOTIFIER=1`, `GH_SPINNER_DISABLED=1`; **`GH_TOKEN`, `GITHUB_TOKEN`,
`GH_ENTERPRISE_TOKEN`, `GH_HOST`, `GH_CONFIG_DIR` and proxy variables are never set** (so `gh` uses only its stored login
and its default config). stdin `/dev/null`; timeout 30 s; ≤ 4 concurrent; stdout ≤ 1 MiB (else `gh_read_too_large`),
must parse as JSON, and is refused `credential_pattern_in_output` if it matches a GitHub credential pattern
(`gh[opusr]_`, `github_pat_`); stderr is never forwarded: it maps to fixed reasons (`gh_read_not_found`,
`gh_read_auth_unavailable` when `gh` reports no usable login, `gh_read_rate_limited`, `gh_read_error`).

**Broker side** (`adapters/github.py`): exposes the seven ops as `read` tools of a broker-defined server `github`, checks
`gh-read.sock`'s directory owner and mode before connecting, and maps executor reasons to tool errors. No write or outward
GitHub tool exists in stages 2–4; pushes stay the runner's (#161) and never the broker's.

**Availability is proven, never repaired by a new credential.** Stage 3's spike (§13) runs one allowlisted op through the
executor in its LaunchAgent context. If the owner's login is not usable there (`gh_read_auth_unavailable`), the GitHub
server is reported unavailable on `/health` and mint refuses it `not-signed-in:github`; the remedy is the owner's own
`gh` login on the Air (an owner action), never a token for the broker.

What the read-only property rests on: the fixed argv, not the login's scopes (the owner's login can likely write). That
is why the executor's schema is closed and its tests are the stage 2 exam's largest part.

## 8. The secrets controller

### 8.1 Store: Keychain preferred, file store only if the Keychain is impossible headless

- The broker user has **no Aqua session**, so a login Keychain is locked for it (`User interaction is not allowed`).
- A **dedicated keychain file** (`security create-keychain`, `unlock-keychain` from a 0600 password file at daemon start,
  `set-keychain-settings` with no auto-lock) may be usable from a LaunchDaemon; it adds Keychain encryption at rest and
  per-item ACLs on top of the password file's permissions.

`broker/secrets.py`: one interface (`get`, `set`, `remove`, `names`) with two backends, chosen by `store` in the broker
config; **unset → the daemon refuses to start** (`store_unset`).

| `store` | Where | When |
|---|---|---|
| `keychain` (**preferred**) | `~cortadosbroker/Library/Keychains/cortados-broker.keychain-db`, generic passwords, service `cortados-broker`, account `<profile>/<name>`; unlocked at start with the password in `~cortadosbroker/.config/cortados-broker/keychain-password` (0600, passed to `security` on stdin, never argv) | Used if stage 3's spike (`docs/runbooks/BROKER-KEYCHAIN-SPIKE.md`) passes: run as the owner from a `Background` launchd job against a throwaway keychain file (never the login Keychain): create, unlock from a password file, add, read, remove, read again after reboot |
| `file` (fallback) | `~cortadosbroker/.config/cortados-broker/secrets/<profile>/<name>` (dir 0700, files 0600, atomic write + `fsync`) | Only if the spike fails; the owner writes `"store": "file"` and the runbook records the failing step and what is given up |

Both refuse symlinked paths, wrong modes/owners, and names outside `^[a-z0-9][a-z0-9-]{0,63}/[a-z0-9][a-z0-9-]{0,63}$`;
values ≤ 64 KiB.

### 8.2 Profiles and names

A profile is the bundle one server needs: `notion` → `notion/oauth`, `gcal` → `gcal/creds`, `provider` →
`provider/routes-band-token`. There is **no `github` profile**: GitHub's credential is the existing `gh` login (§7.3).
Manifests reference `@secret:<profile>/<name>`; a missing one refuses the manifest at load (`secret_missing:…`).

### 8.3 Admin CLI (stage 3)

Installed root-owned as `/usr/local/libexec/cortados-broker/current/cortados-broker-admin`; run only as
`sudo -u cortadosadmin cortados-broker-admin <command>` (locally, or `ssh -t air sudo -u cortadosadmin …` from the Pro).

| Command | Does | Never |
|---|---|---|
| `secrets set <profile>/<name>` | Value from a hidden prompt or `--stdin`, sent over `owner.sock` | value from argv/env; prints a value |
| `secrets list [profile]` / `secrets remove …` | names, set-at, users / removal (refused while referenced unless `--force`) | values |
| `login <server>` | §8.4 | runs without a tty |
| `pending` / `approve` / `deny` | §5.2 | approves destructive/spend without `--class` |
| `starts` / `start-approve` / `start-deny` | §4.3, §10.2 | |
| `status` | health, store backend, sign-in state, token and pending counts | |

The socket's uid check is the enforcement; the CLI's own refusal of a non-tty is a usability check, not a boundary.

### 8.4 Sign-in is owner-only; passkeys stay in the owner's browser

`cortados-broker-admin login <server>`: the daemon opens a one-shot loopback listener on `127.0.0.1:8765/callback`,
prints the authorization URL (PKCE, state); the owner opens it in **his** browser on the Pro, with
`ssh -t -L 8765:127.0.0.1:8765 air sudo -u cortadosadmin cortados-broker-admin login notion`. The vendor's sign-in,
including a passkey or Touch ID, happens in the owner's browser; the broker never sees a passkey; no agent can start or
automate a sign-in (it needs `owner.sock`). The callback must match the pending `state`; the listener closes after one
callback or 300 s. API-key servers: `secrets set` only.

## 9. Threat model

Assets: connector credentials; the owner's accounts behind them; the owner's `gh` login; the owner's login Keychain and
home; the router's provider and client tokens; task workspaces; quota.

Adversaries: (A1) injected content steering an agent; (A2) a broker-enabled task's own code (the agent with Bash in its
sandbox); (A3) **any owner-uid process on the Air**, including today's host child tasks and anything that reaches the
Air over ssh as the owner; (A4) a compromised stdio MCP server; (A5) a container/VM escape out of the sandbox.
Trusted: root, the owner's password/Touch ID, the root-owned install copy, the vendor servers for their own credentials.

### 9.1 Prompt injection (A1)

| Attack | Control | Residual |
|---|---|---|
| Injected text drives a send/share/delete/pay | Exact-call approval of those arguments via `owner.sock` (password/Touch ID per use); `tainted: true` shown; consumed once; band floor fail-closed | The owner can approve a bad call; arguments shown escaped; destructive/spend need the class typed back |
| Injected text names an unlisted tool | Unknown → outward → ask `unknown_tool` | owner judgement |
| Injected text tries to change policy | Manifest, tier, taint, approvals are written only through `mint.sock`/`owner.sock` | none |
| Mis-declared `read` tool with side effects | Owner declares classes; `suggest_class` suggests only | runs as declared |
| Exfiltration through a `write` tool | Writes allowed by decision; no credential to exfiltrate | owner classifies shared-document writes `outward` |

### 9.2 Stolen task token (A2, A5)

| Attack | Control | Residual |
|---|---|---|
| Token in a log or result | `cbt_` redaction in the runner principal's logs and the export; the token never reaches owner-side files | an encoding the redactor misses |
| Replay after the task | Revoked at end; expires at cap + 15 min | ≤ 15 min after a dead runner's cap |
| Use from another container or from the host loopback | Relay stamps `x-cortados-task`; mismatch or missing → 403 | best effort (relay is router code); scope and expiry still hold |
| Reach another server or an admin op | Scope → 404; admin ops are unix sockets not mounted in the sandbox; the relay forwards `/mcp/` and `/health` only | none |
| Use within the task's own scope | Its purpose; bounded by tier and policy | a stolen token reads what the task could, for the task's life |

### 9.3 Owner-uid processes and principal separation (A3, A4, A5)

| Attack | Control | Residual |
|---|---|---|
| A3 mints a token | `mint.sock` accepts only `cortadosrunner` (peer uid) | none without root |
| A3 approves its own outward call | `owner.sock` accepts only `cortadosadmin`, reachable only through sudo with the owner's password/Touch ID each time (`timestamp_timeout=0`, no NOPASSWD; checked at install) | the owner approving a bad call (§9.1); a keylogger in the owner's own terminal session (out of scope: it already owns the owner's password) |
| A3 reads a task token or a secret | Tokens/secrets live only in `cortadosbroker`/`cortadosrunner` 0700 homes, the broker's memory and the sandbox; never in env or argv; cross-uid `KERN_PROCARGS2`/`task_for_pid` are refused to non-root | none without root |
| A3 reaches the sandbox (`docker exec`, inspect) | The sandbox runtime is owned by `cortadosrunner` (its socket in that user's 0700 home), **not** the owner's Docker | none without root; this is why the owner's own Docker cannot host broker tasks (§10.1) |
| A3 edits the code the principals run | They run from the root-owned install copy with `python3 -I -B` | none without root |
| A3 replaces `cortados-gh-read` (owner uid) with a fake | The broker checks the socket directory's owner/mode; the executor holds no credential, so a fake one gains nothing new | **integrity** of GitHub reads relies on owner-uid integrity: a fake executor can feed forged GitHub data to broker tasks (no credential exposure) |
| A3 calls `gh` directly with the owner's login | Not prevented by this design | **unchanged from today**: owner-uid processes already have the owner's `gh` login; the executor adds no capability to the owner uid |
| A3 submits a connector task (confused deputy) | `start.sock` is today's `start_task` authority; per-server `unattended_start: false` by default → the start waits for `start-approve` via `owner.sock`; outward always needs the owner | for servers the owner marks `unattended_start: true`, an owner-uid process can have a sandboxed task read/write those servers and return text (R-START, §9.4) |
| A3 flips the switch off and uses the legacy path | Legacy is today's exposure; stage 4's done-when requires the owner to remove connector credentials from `connectors.mcp.json` once migrated | owner Keychain connector logins of the legacy path remain until the owner removes them (§16) |
| A4 compromised stdio server reads other secrets or forges approvals | Only its named env/files in a fresh 0700 cwd; it cannot use `mint.sock` or `owner.sock` (its uid is `cortadosbroker`, which neither accepts); approvals are held **in broker memory only**, never persisted, so no file it can write becomes executable approval authority (redacted audit is durable but never restores grants; a broker restart expires grants and asks, §6.2) | it runs as `cortadosbroker` and can read that user's files, including the file-backend store; with the Keychain backend it can call `security` as that user. Accepted for stage 2 only for servers whose command is root-owned and reviewed; per-server sub-users are the later hardening (§16, R-STDIO) |
| A5 sandbox escape into the runtime VM | Credentials are on the Mac under other users; the VM reaches the broker only through the relay with a task token | the escaped task holds its token and whatever the VM exposes of other sandbox tasks' tokens (the same principal's VM): bounded by their scope and life |

### 9.4 Residuals named

- **R-START**: start authority equals today's `start_task` (owner uid). Bounded by `unattended_start` (off by default),
  the sandbox, read/write-only without approval.
- **R-GH-INTEGRITY**: GitHub read integrity rests on the owner uid (above); no credential exposure.
- **R-STDIO**: a stdio server shares the broker's uid (above).
- **R-OWNER**: root and the owner's password are trusted.

### 9.5 Invariants kept

The hard rules of `core.resolve`; stdlib only (`http.server`, `socket`, `struct`, `subprocess`, `hmac`, `secrets`,
`json`); no dependency added (COD-09); the router never writes `~/.codex`, `~/.cursor`, `~/.gemini` or the owner's
Keychain; `connectors.decide` is the one decision function; tests never open a connector, `gh`, `security`, sudo, a
container runtime or the network.

## 10. Containers and the isolation prerequisite

### 10.1 Why an isolated sandbox is required, and why the owner's Docker is not one

A host child runs as the owner uid; so does the runner today and so does the owner's Docker Desktop. Any owner-uid process
can read another's environment and files and `docker exec` into the owner's containers. No environment token, file mode
or PID check can then stop one task from taking another's token or acting as the runner. Hard separation needs the token
and the mint capability in a principal the owner uid cannot inspect, and the task in a sandbox that principal owns.

**Prerequisite P-ISO** (all must hold, checked by the runner principal at every start; any failure refuses the start
`broker_isolation_unavailable:<check>`):

1. The runner principal `cortadosrunner` exists, has no GUI login, and the broker's `mint.sock` peer check names it.
2. A container runtime owned by `cortadosrunner` answers (its control socket inside that user's 0700 home; not the owner's
   Docker Desktop). Which runtime (e.g. Apple's `container`, or Lima/colima run as that user from a LaunchDaemon) is the
   outcome of stage 3's spike `docs/runbooks/BROKER-RUNNER-ISOLATION-SPIKE.md`; the design names no runtime as decided.
3. The task container mounts only its workspace and its own `session-connectors.json`; no host socket, no host home; its
   only network is the runner principal's internal network with the runner principal's egress relay.
4. The relay forwards `/mcp/` and `/health` to the broker and the provider routes the PRD defines, and nothing else.
5. The owner user has no NOPASSWD sudo rule (`sudo -n -l` must require a password; checked by the install script and the
   runner principal's start-up self-check).
6. The principals' code is the root-owned install copy (§3).

If the spike finds no runtime the runner principal can own headless, broker-enabled tasks stay **unavailable** and the
switch stays effectively unusable; they never run as owner-uid host children.

### 10.2 The runner principal (`broker/runner.py`, stage 4)

On `start` (from `start.sock`): validate the closed request; refuse bot origin (`bot_no_connectors`); check P-ISO; if any
named server has `unattended_start: false`, the broker answers `mint` with `start_not_approved` and records an
awaiting start; the task is `awaiting_start_approval` and the runner principal retries `mint` every 30 s until the owner
runs `start-approve <task_id>` on `owner.sock` (limit 24 h → `start_approval_expired`); mint over `mint.sock`; create the workspace under its own root
(`~cortadosrunner/CortadOS/active/<task_id>`, cloned with git over HTTPS **read-only**, no credential: public repos, or a
`git bundle` the owner side places in an inbox `/Users/Shared/cortados-runner-inbox/<task_id>/`, group-readable by
`cortadosrunner`, written by the owner); write `session-connectors.json` (0600, its own) with
`{"<server>": {"type": "http", "url": "http://cortados-egress:8435/mcp/<server>", "headers": {"Authorization": "Bearer cbt_…"}}}`
plus `cortados-route`; start the container with the routed provider client credential (a router `child` scope token held
by the runner principal, not a vendor credential) and the task's cap; supervise; on end, cancel or cap: revoke, read
`summary`, settle.

### 10.3 The relay

The PRD's `egress_proxy.py`, deployed **in the runner principal's runtime** (not the owner's): `/mcp/*` and `/health` to
the broker (`host loopback 8435` as the runtime reaches it: verified by the spike), stamping `x-cortados-task` from its
per-container registry after stripping any incoming copy; `/admin` or anything else → 403 logged `(task_id, prefix)`.
`tables/egress-allowlist.json` stays the owner of what a container may reach; profiles gain `broker: true`.

### 10.4 Results, workspaces and pushes

The runner principal writes `result.json` (redacted), events and, for repo tasks, a `git bundle` of the task branch to
`/Users/Shared/cortados-runner-outbox/<task_id>/` (`cortadosrunner:cortadossubmit`, dirs 0750, files 0640: the owner reads,
cannot write). The owner side's `task_status` / `watch` / export read it through `start.sock` `result`/`status` and the
outbox. **No push** from broker-enabled tasks in stages 2–4: the owner or an integrator fetches the bundle and pushes
through the existing #161 path (§14 D-B20). Outbox entries are deleted by the runner principal's daily sweep 3 days
after the task ends, matching `archive/`.

## 11. Host wiring: the switch, shipped OFF, and install

### 11.1 The switch (`~/.config/cortados/connector-broker.json`, owner-side; example `tables/connector-broker.example.json`)

```json
{"enabled": false, "start_socket": "/var/run/cortados-runner/start.sock", "outbox": "/Users/Shared/cortados-runner-outbox"}
```

Closed schema: `enabled` (bool, required), `start_socket` (absolute path, required when enabled), `outbox` (absolute path,
required when enabled). Behaviour of `start_task` with `connectors`:

| State | Behaviour |
|---|---|
| File absent (the shipped OFF state on every host today) | Legacy: exactly today's path (`connectors.mcp.json`, LaunchAgent on a `gui` host); `connectors_via: legacy` recorded |
| File parses, schema valid, `enabled: false` | Legacy, as above |
| File parses, schema valid, `enabled: true` | Submit to `start.sock`; never read `connectors.mcp.json`, never launchd, never a host spawn; `connectors_via: broker` in meta, events and export; any refusal (`broker_isolation_unavailable:*`, `bot_no_connectors`, `unknown_server:*`, `not-signed-in:*`, `broker_unreachable`, `start_not_approved`) refuses the start with that reason |
| File present but unreadable, not JSON, unknown key, `enabled` not a bool, a required field missing or not absolute, a symlink, or not owned by the owner / group- or world-writable | **Refuse** every `connectors` start with `connector_broker_config_invalid:<field>`; no legacy fallback; `task_status` and the start's answer carry the reason |

Starts without `connectors` are unaffected in every state. `chrome: true` still refuses `connectors`. `--remote` carries
nothing new; `capabilities` gains `connector-broker` so a requester can tell why a host refused.

The broker's own config (`~cortadosbroker/.config/cortados-broker/config.json`: `store`, `outward_band_floor`,
manifest path, limits) and the runner principal's (`~cortadosrunner/.config/cortados-runner/config.json`: runtime,
slots, roots) follow the same rule: anything not valid refuses to start the daemon with a fixed reason; there is no
default that widens access.

### 11.2 What the owner-side `child_tasks.py` keeps and loses

Keeps: the legacy path (disabled states), every non-connector start. Loses nothing; gains the submit/status/cancel/watch
client for broker tasks (stub task dir with `runner: "broker"`, state mirrored from `start.sock`). It never holds a
`cbt_` token, so its redaction gains the `cbt_` pattern only as defence in depth.

### 11.3 Install (`scripts/install_connector_broker.sh`, stage 4: written and tested with fakes, **not run**)

Prints every step, then with `--apply` under sudo performs, idempotently, never printing or reading a secret:

1. Preconditions: `sudo -n -l` as the owner requires a password (else abort `nopasswd_rule_present`); FileVault on
   (warn if off); macOS version recorded. Create the `cortadosbroker` group now, before any audit path exists
   (`dseditgroup`, empty membership; the `cortadosbroker` user joins it as primary group in step 2), so the directory
   and lock below get their final ownership on first creation rather than a placeholder one a later step would have
   to fix up. Then the audit gate (§6.3 "Install"): create `/var/db/cortados-broker/` (`root:cortadosbroker` 0750) and
   the empty `audit.lock` (`root:cortadosbroker` 0640) if absent — both correctly owned from the start, so
   classification never sees a transient wrong-group `audit_dir_invalid` on a fresh install — take the audit lock
   (`audit_locked` → stop; a running broker must be booted out first), and classify the audit state with the code
   being installed. `none` → step 8 will run `audit init`; `clean` or recoverable → install continues and will write
   no audit state; any refusal result → stop here with that §12 reason, before step 2 changes anything.
   The lock is held until the end of step 8.
2. Users and groups: `cortadosbroker` (primary group the one step 1 already created), `cortadosrunner`,
   `cortadosadmin` (`sysadminctl -addUser … -shell /usr/bin/false`, hidden, no GUI login); groups `cortadosmint`
   {cortadosrunner}, `cortadosadmin` {cortadosadmin}, `cortadossubmit` {owner}, `cortadosghread` {cortadosbroker}
   (`dseditgroup`).
3. Install copy: the reviewed commit to `/usr/local/libexec/cortados-broker/<commit>/`, `current` symlink (root-owned).
4. Socket directories under `/var/run/cortados-broker`, `/var/run/cortados-runner`, `/var/run/cortados-gh-read` with
   the modes of §4.3. `/var/run` is cleared at boot, so a root LaunchDaemon `com.cortados.broker-dirs` (`RunAtLoad`,
   program in the install copy) recreates them at each boot; each daemon refuses to start while its directory's owner or
   mode is wrong (`socket_dir_invalid`).
5. LaunchDaemons `com.cortados.connector-broker` (`UserName cortadosbroker`) and `com.cortados.broker-runner`
   (`UserName cortadosrunner`), `KeepAlive`, programs from the install copy; the owner-side LaunchAgent
   `com.cortados.gh-read` in `gui/<owner uid>`. Their plists are written here and **loaded at step 9**, after the
   audit lock is released.
6. Sudoers drop-in `/etc/sudoers.d/cortados-broker-admin`: `<owner> ALL=(cortadosadmin) /usr/local/libexec/cortados-broker/current/cortados-broker-admin`
   and `Defaults!/usr/local/libexec/cortados-broker/current/cortados-broker-admin timestamp_timeout=0`, validated with
   `visudo -cf` before install; no NOPASSWD. Recommends (prints, does not edit) `pam_tid` for Touch ID.
7. Configs: broker config with `store` **unset** (the owner sets it after the keychain spike), runner principal config,
   `gh-read.json` with an empty `allowed_repos` (the owner fills it), and the switch file at `enabled: false`.
8. Audit state (§6.1 invariant, §6.3): exactly two outcomes, decided by step 1's classification under the lock still
   held. Step 1 found `none` → run plain `cortados-broker audit init` in-process (it classifies again and refuses
   `audit_prior_state` if anything appeared; it writes the genesis segment, then the first checkpoint). Step 1 found
   `clean` or a recoverable condition → **verify only**: no audit file, checkpoint, temp or archive is created,
   changed, truncated, renamed or removed, whatever the checkpoint's seq (genesis or long past it), and whether or not
   segments have rotated. There is no third outcome: every other classification already stopped install at step 1.
   Install never repairs, never completes a half-written state and never starts a new history; those belong to the
   daemon's bounded S4 repairs and the owner's `audit init --after-loss` respectively. Release the lock.
9. Load the LaunchDaemons and LaunchAgent of step 5 (`launchctl bootstrap`); the broker's own start sequence (§6.3)
   then verifies the audit state again.

Never: `gh auth …`, creating any PAT or token, reading `hosts.yml` or the Keychain, `secrets set`, signing in, starting a
task, flipping the switch. The owner flips the switch after the live evidence of §13 stage 4.

## 12. Failure modes (fixed reasons; each an event, an export field, and where it is shown)

| Reason | When | Effect |
|---|---|---|
| `connector_broker_config_invalid:<field>` | switch file present and not valid (§11.1) | every `connectors` start refused; no legacy fallback |
| `broker_isolation_unavailable:<check>` | a P-ISO check fails (§10.1) | start refused |
| `broker_unreachable` | `start.sock` or (runner side) `mint.sock` missing or silent for 5 s | start refused |
| `bot_no_connectors` | bot-origin start | start refused |
| `unknown_server:<name>` | name not in the broker manifest | start refused, available names listed |
| `not-signed-in:<server>` | no usable credential at mint, a 401 after one refresh, or `gh_read_auth_unavailable` for `github` | start refused / tool error; `/health` flags it |
| `start_not_approved` / `start_approval_expired` | a server with `unattended_start: false`, awaiting or past 24 h | start held / refused |
| `peer_uid_refused` | a connection to any of the four sockets from the wrong uid | connection closed; logged with the uid, never with payload |
| `store_unset` / `store_unavailable` | no `store`; keychain locked or file dir wrong mode | broker refuses to start / to serve |
| `secret_missing:<profile>/<name>` | manifest references an absent secret | manifest refused at load |
| `gh_read_config_invalid` / `gh_read_repo_not_allowed` / `gh_read_not_found` / `gh_read_rate_limited` / `gh_read_too_large` / `credential_pattern_in_output` / `gh_read_error` | executor (§7.3) | tool error |
| `band_floor_unset` / `band_below_floor:<band>` / `band_unknown` | approved outward call without a passing floor | denied; shadow line |
| `too_many_pending` | 21st pending ask | denied |
| `upstream_timeout` / `upstream_error` / `result_truncated` | adapter | tool error / marked result |
| `token_expired` / `token_revoked` / `relay_stamp_mismatch` | token after its life / missing or wrong stamp | 401 / 403 |
| `audit_write_failed:<phase>` | a write, short write, `fsync` or rename error other than `ENOSPC`; phase `append`, `checkpoint`, `rotate`, `prune`, `repair` or `init` (§6.3) | refuse the action, acknowledge nothing; the daemon closes every listener and exits, the next start re-classifies (L20–L22); `init` removes what it created and refuses (L23); fixed health/stderr reason |
| `audit_disk_full:<phase>` | `ENOSPC` in the same phases | as `audit_write_failed:<phase>`; never a dropped or deferred record (L20–L23) |
| `audit_not_initialized` | no prior audit state at all (§6.3) at daemon start, or `audit init --after-loss` with nothing to archive | daemon refuses (L8), owner runs install; `--after-loss` refuses (L24), owner runs plain `init` via install; never self-created by the daemon |
| `audit_checkpoint_missing` | prior audit state exists but no checkpoint: an interrupted `init`/`--after-loss`, or a deleted checkpoint (L14, L17) | daemon and install refuse, plain `init` refuses `audit_prior_state`; only `audit init --after-loss` proceeds |
| `audit_corrupt` | a checkpoint exists and the chain, manifest, anchor or tail differs from it beyond the tail rule or a recorded phase: a deleted, replaced or truncated segment, an unlisted file, a broken record (L13, L16) | every actor refuses, writes nothing; owner inspects; only `--after-loss` starts a new history |
| `audit_version_unsupported` | a record or checkpoint version outside the running code's read set, or `v` decreasing (L7) | every actor refuses, writes nothing; install the code that reads it |
| `audit_locked` | another daemon, install, `init` or offline verify holds the audit lock (L4) | the later actor stops having written nothing; launchd retries a daemon |
| `audit_prior_state` | plain `audit init` finds any prior audit state (L15) | refused, nothing written |
| `audit_intact` | `audit init --after-loss` on a chain that verifies (clean or recoverable) (L24) | refused, nothing written: there is no loss to start over from |
| `audit_dir_invalid:<path>` | an audit path is a symlink or has the wrong owner/mode; the lock file absent while prior audit state exists (§6.3 S1) | every actor refuses before reading |
| `broker_restarted` | old token or unresolved dispatched call after recovery | 401; task fails, no automatic re-mint; call outcome unknown, no retry |
| `clock_untrusted` | wall rollback across persisted audit time, or a within-boot forward jump > 24 h (L18, L19) | no new mints/grants and no pruning until owner correction; no expiry extension; audit appends continue |
| `secret_state_unknown` | uncompleted secret operation at crash or uncertain CLI outcome | no injection of affected name; explicit owner reconciliation |

If the broker is down, sessions and relay also use `broker_unreachable`, with no credentials/legacy fallback.
Audit-write failure cannot promise a durable event/export from the dead broker; the runner records the fixed failure
in its own task events/export when reachable (§6.1).

## 13. Stages 2–4

Every stage: a brief with this document as the spec and the stage's acceptance command → the exam committed **red first**
(COD-03) → focused tests → the full suite (`CORTADOS_HOME=$(mktemp -d) python3 -B -m unittest discover -s tests -t .`)
→ a **verifier** task re-runs acceptance on a clean checkout → a **reviewer** task outside the author set (security
reviewer included: R3-class) → the owner's yes per merge. Tests use fakes only: a loopback fake upstream MCP server, a
fake stdio MCP script, a fake `gh` (records argv and env, never a network call), a fake `security`, a fake `sudo`, a fake
container runtime, and an injectable peer-uid function (the real `LOCAL_PEERCRED` read is unit-tested once against a
socketpair in the test's own uid). `tests/__init__.py` points the broker at throwaway state and socket paths and the
modules refuse the real ones under unittest (as `tasks_dir()` does). No test opens a connector, `gh`, the Keychain,
sudo, a runtime or the network.

| # | Stage | Scope | Owned paths | Acceptance (verifier-run) | Exam (red first) and live evidence |
|---|---|---|---|---|---|
| 2 | **Core proxy, sockets, adapters, gh-read executor** (R3) | `broker/server.py`, `sockets.py` (peer-uid + op allowlist per socket), `tokens.py`, `policy.py`, `manifest.py`, `adapters/mcp_http.py`, `adapters/mcp_stdio.py`, `adapters/github.py`, `gh_read_executor.py`, pending-ask files, `calls.jsonl`, `band-shadow.jsonl`, `tables/connector-broker.example.json`, `tables/gh-read.example.json` | `cortados_router/broker/**` (explicitly including `broker/audit.py`: the §6.3 classification, write order, tail rule, two-phase rotation and pruning, and the `cortados-broker audit init` / `init --after-loss` / `verify` entry points), `tests/test_broker_policy.py`, `tests/test_broker_server.py`, `tests/test_broker_sockets.py`, `tests/test_broker_adapters.py`, `tests/test_broker_tokens.py`, `tests/test_gh_read_executor.py`, `tests/test_connector_broker_audit.py`, `tests/test_connector_broker_recovery.py`, `tests/fixtures/fake-mcp-stdio`, `tests/fixtures/fake-gh`, `tables/connector-broker.example.json`, `tables/gh-read.example.json`, `docs/CONNECTOR-BROKER.md` (status lines only) | `python3 -B -m unittest tests.test_broker_policy tests.test_broker_server tests.test_broker_sockets tests.test_broker_adapters tests.test_broker_tokens tests.test_gh_read_executor tests.test_connectors` then the full suite | **Policy**: `decide` is the only decision path; bot `write` denied with the core's reason; unknown → ask `unknown_tool`; approval consumed once; destructive/spend need the class; v2 → v1 accepted by `validate_manifest`; `tests/test_connectors.py` unchanged. **Tokens/HTTP**: out-of-scope → 404, expired → 401 without `WWW-Authenticate`, missing stamp → 403; hold returns `pending` at `ask_hold_s`; floor unset → `band_floor_unset` + shadow line; single-flight refresh; stdio gets exactly the named env/files in a 0700 cwd, gone after revoke; > 256 KiB truncated. **Sockets**: `mint.sock` refuses the owner uid and `cortadosadmin`; `owner.sock` refuses the owner uid and `cortadosrunner`; `mint.sock` has no approve/secret op and `owner.sock` no mint op (each tried and refused); unknown ops/fields refused. **gh-read**: for every op the fake `gh` receives exactly the fixed argv (`api`, `--method GET`, `--hostname github.com`, the two headers, the templated path) and an env with none of `GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`, `GH_HOST`, `GH_CONFIG_DIR`; path traversal, foreign repo, extra keys, `method`, `hostname`, `argv`, `fields` in a request are refused before any spawn; the fake `gh` is never invoked with `auth`, `config`, `extension`, `alias`; output with a `ghp_…` pattern refused; non-broker peer uid refused; `gh` path that is a symlink to a group-writable file refused. No live evidence |
| 3 | **Secrets controller, admin CLI, three spikes** (R2 code; spikes owner-run) | `secrets.py` (interface, file backend, keychain backend over a fake `security`, password on stdin), `login.py` (PKCE, DCR, loopback callback, state check, 300 s), `cli.py` (admin CLI over `owner.sock`), the dry-run import; runbooks: keychain spike, **runner isolation spike** (written in stage 3; run by the owner only after he approves creating a throwaway non-GUI test user for it: can a container runtime run headless as that user from a LaunchDaemon, with its control socket in that user's 0700 home, unreachable to the owner uid, and reach the host loopback from inside), **gh-read spike** (one `get_issue` on an allowlisted repo through the executor in its `gui/<uid>` LaunchAgent; `gh` exit status and the fixed reason only, no output kept) | `cortados_router/broker/secrets.py`, `cortados_router/broker/login.py`, `cortados_router/broker/cli.py`, `tests/test_broker_secrets.py`, `tests/test_broker_cli.py`, `tests/fixtures/fake-security`, `docs/runbooks/BROKER-KEYCHAIN-SPIKE.md`, `docs/runbooks/BROKER-RUNNER-ISOLATION-SPIKE.md`, `docs/runbooks/BROKER-GH-READ-SPIKE.md` | `python3 -B -m unittest tests.test_broker_secrets tests.test_broker_cli && test -s docs/runbooks/BROKER-KEYCHAIN-SPIKE.md && test -s docs/runbooks/BROKER-RUNNER-ISOLATION-SPIKE.md && test -s docs/runbooks/BROKER-GH-READ-SPIKE.md` then the full suite | `set` from argv refused, stdin stored, never echoed; name pattern; symlink/mode/owner checks; `store` unset refuses start; keychain backend issues exactly the runbook's `security` argv and never puts the keychain password in argv; `login` refuses a foreign `state`, closes after one callback; the import prints commands and writes nothing; the CLI talks only to `owner.sock`. Live (owner): the keychain spike decides `keychain` vs `file` (written into §8.1); the isolation spike names the runtime or records "none" (then stage 4 ships with broker tasks refused); the gh-read spike proves or refutes the existing login's availability (refuted → `github` unavailable, never a new token) |
| 4 | **Runner principal, owner-side wiring, install** (R3) | `broker/runner.py` (start.sock, P-ISO checks, start approval wait, mint/revoke, sandbox via an injectable runtime adapter for the spike's runtime, relay registry, outbox, daily sweep), owner-side switch loader + submit/status/cancel/watch client in `child_tasks.py`, `connectors_via` in meta/events/export, `cbt_` redaction, `capabilities` `connector-broker`, provider scope `routes:band` + `GET /v1/cortados/run-band`, relay entry (`egress_proxy.py`, allow-list `broker: true`; **depends on the PRD's stage 3**, CORE-13: split out if not merged, and then broker tasks stay refused `broker_isolation_unavailable:relay`), `scripts/broker_band_shadow_report.py`, `scripts/install_connector_broker.sh` (written, tested in print mode with fakes, not run), README + AGENTS.md map lines | `cortados_router/broker/runner.py`, `cortados_router/child_tasks.py`, `cortados_router/session.py` (redaction only), `cortados_router/provider/clients.py`, `cortados_router/provider/server.py` (the one route), `cortados_router/egress_proxy.py` + `tables/egress-allowlist.json` (if present), `scripts/install_connector_broker.sh`, `scripts/broker_band_shadow_report.py`, `tables/connector-broker.example.json`, `tests/test_broker_runner.py`, `tests/test_broker_wiring.py`, `tests/test_install_connector_broker.py`, `tests/test_child_tasks.py`, `tests/test_egress_proxy.py` (if present), `README.md`, `AGENTS.md`, `docs/CONNECTOR-BROKER.md` | `python3 -B -m unittest tests.test_broker_runner tests.test_broker_wiring tests.test_install_connector_broker tests.test_child_tasks tests.test_live tests.test_office` then the full suite | **Switch**: absent and valid `enabled: false` → byte-identical to today (existing connector tests unchanged); each malformed variant of §11.1 (not JSON, unknown key, non-bool `enabled`, relative path, symlink, group-writable) → start refused `connector_broker_config_invalid:<field>` and **no** launchd call, spawn or `connectors.mcp.json` read; valid enabled → submit only, no launchd, no host spawn, no token in any owner-side file (grep of the task dir for `cbt_` finds none). **Runner**: each P-ISO check failing refuses with its name and never falls back to a host child; bot refused; `unattended_start: false` waits for `start-approve` and expires at 24 h; mint/revoke on end, cancel, cap; outbox modes 0750/0640. **Provider**: `run-band` answers only with `routes:band`. **Relay**: forwards `/mcp/`, refuses `/admin`, strips and restamps `x-cortados-task`. **Install**: print mode lists every step; aborts on a NOPASSWD rule; the sudoers drop-in passes the fake `visudo -cf` and contains no `NOPASSWD`; no step runs `gh auth`, `security add-generic-password` or reads a secret. Live (owner, after the install script is reviewed and run, and the three spikes passed): one `connectors: ["<a read-only server>"]` task on the Air with the switch on ends `succeeded`, its export shows `connectors_via: broker` and `connector_calls`; `launchctl print gui/501` shows no `com.cortados.task.*` job for it; as the owner, `mint`/`approve` on the sockets are refused `peer_uid_refused`; an outward ask appears in `pending` and is denied `band_floor_unset` after `approve` |

Dependencies: 2 → 3 → 4; 4's relay and sandbox depend on the PRD's stage 3 and on stage 3's isolation spike. Stages 2–3
touch no `child_tasks.py`, so they run in parallel with the PRD on disjoint paths (LIFECYCLE §6). Each brief names goal,
start SHA, owned paths, acceptance, exam, gates, role, and that no live connector, `gh`, `security`, sudo, runtime or
network call happens in tests.

### 13.1 Concrete acceptance tests (future build stages; not implemented by this design task)

These named modules/cases extend the stage table, not replace its exams. Add them to each stage's owned paths;
stage 2 additionally owns `broker/audit.py` (the §6.3 classification, write order, tail rule, two-phase rotation and
pruning, the `cortados-broker audit init` / `init --after-loss` / `verify` entry points) and its verifier/checkpoint
protocol; stage 4 owns the root checkpoint
helper install plumbing. Stage 2 tests use an injectable fake helper. No live install is needed to test the core.
Commands below are runnable **after their stage is built**, not evidence that these nonexistent modules pass today.
Every test uses throwaway state and fakes; clocks, crash points, audit writer and peer checks are injectable.

**Stage 2 — core, audit and recovery.** Modules: `tests/test_connector_broker_audit.py`,
`tests/test_connector_broker_recovery.py`, plus the existing planned policy/socket/adapter modules in the table.

- `test_write_ahead_order`: mint/grant/consume/revoke/call with fake writer + adapter -> append, flush, fsync and checkpoint precede activation, acknowledgement or dispatch.
- `test_redaction`: planted bearer, OAuth, secret, argument and prompt canaries in calls/errors -> none appear in `audit.jsonl`, rotations, projections or ordinary logs.
- `test_chain_verify`: valid multi-segment chain + manifest/anchor/checkpoint -> `audit verify` exit 0; one recoverable condition of §6.3 -> exit 3 naming it; changed byte, reordered record, deleted middle/tail, a partial line at or before `live_bytes` -> exit 1 `audit_corrupt`; verify never writes (state tree byte-identical).
- `test_retention`: 31-day logs with a live token/unresolved call -> only the eligible oldest prefix removed through P1–P4, the anchored chain verifies and seq continues.
- `test_audit_failure`: short write, flush/fsync/checkpoint failure before each action -> `audit_write_failed:<phase>`, no effect/success, listeners closed and the daemon exits; the restarted daemon re-classifies before any dispatch.
- `test_restart_tokens`: multiple minted/live/expired tokens and forged token metadata -> every unrevoked mint revoked with restart reason before serving; old tokens get `broker_restarted`.
- `test_restart_approvals`: pending, granted-unconsumed and consumed asks at crash -> first two expired with restart reason, private files removed, consumed never reused.
- `test_mid_call_crash`: crash after allowed record, before/after fake dispatch, before outcome -> `call_outcome: unknown`, zero recovery dispatches; second recovery adds no duplicate outcome.
- `test_fresh_install_starts` (L1, L9): plain `audit init` on no prior state, then daemon start -> genesis (`genesis_mode: install`, `prev_terminal_checkpoint: null`) + first checkpoint; startup classifies `clean`, writes `broker_start`, binds, serves.
- `test_no_genesis_refuses` (L8): no prior audit state, with and without the lock file -> `audit_not_initialized`, no socket bound, no genesis, checkpoint or segment written by the daemon.
- `test_audit_dir_invalid` (L26): a symlinked `/var/db/cortados-broker/`, and separately a wrong-owner or wrong-mode `audit.lock`, `checkpoint.json`, `checkpoint.json.tmp`, `archive/` (and an entry in it), `<broker state>/audit/` itself and a segment in it, presented to the daemon, to install, to plain `init`, to `--after-loss` and to the offline verifier -> each refuses `audit_dir_invalid:<path>` before taking the lock or reading further, no socket bound, no write, state tree byte-identical.
- `test_corrupt_start` (L13, L16): with a checkpoint past genesis and after a rotation: bad JSON, changed byte, broken hash/seq/history id, two torn fragments, a fragment followed by bytes, a newline-terminated non-record, live segment deleted or replaced (at start and, via the W3 inode check, while running), a closed segment deleted, a segment truncated below its recorded length, an unlisted file, files matching no recorded phase -> `audit_corrupt` (never `audit_not_initialized`), no socket bound, a byte-identical state tree after the refusal.
- `test_init_refuses_prior_state` (L15): for each kind of prior audit state alone — `checkpoint.json`, `checkpoint.json.tmp`, a complete genesis segment, a partial genesis segment, any other file in the audit directory, an archive entry — plain `audit init` -> `audit_prior_state`, state tree byte-identical.
- `test_init_crash_needs_after_loss` (L14): crash injected after I1 and before I2 is durable, and at each step of `--after-loss` -> daemon and install `audit_checkpoint_missing` (or `audit_corrupt`), plain `init` `audit_prior_state`; `--after-loss` then succeeds and its archive holds every moved file.
- `test_init_failure_leaves_no_state` (L23): `ENOSPC` / EIO injected at each `init` write -> `audit_disk_full:init` / `audit_write_failed:init`, the created files removed, classification `none` again; with the removal also failing -> L14's state.
- `test_after_loss_genesis` (L24): `--after-loss` on N -> `audit_not_initialized`; on a clean and on a recoverable chain -> `audit_intact`; on an out-of-read-set version -> `audit_version_unsupported`; on a corrupt chain and on a missing checkpoint -> old state moved (never deleted) to `archive/<archive_id>/` and a genesis with `genesis_mode: after_loss` and `prev_terminal_checkpoint` = the archived checkpoint's `{archive_id, history_id, seq, record_hash}` (nulls when none); the new history id differs.
- `test_audit_lock_exclusive` (L4): each pair of daemon, install, plain `init`, `--after-loss`, offline verify -> the later gets `audit_locked` and writes nothing; a crashed holder's lock is free to the next actor.
- `test_torn_tail_truncated_once` (L10): a fragment without newline past `live_bytes` (from G, V, C, R) -> truncated to exactly `live_bytes`, `audit_repaired: torn_tail_truncated`, then `broker_start`; never below `live_bytes`; a second crash during repair converges.
- `test_unchecked_record_adopted` (L11): one fsynced record past the checkpoint (an ordinary event, an unacknowledged `token_minted`, an `allowed` decision, an `audit_rotated`) -> checkpoint advanced, `audit_repaired: record_adopted`, mint revoked by restart replay, call outcome unknown, a rotation continued.
- `test_rotation_crash_each_phase` / `test_prune_crash_each_phase` (L12): a crash after each of R1–R4 / P1–P3 -> the next start finishes the step exactly once and the chain verifies; each phase's file set with one file changed -> `audit_corrupt`.
- `test_checkpoint_deleted_refuses` (L17): checkpoint removed in G, V (also while running), C, R -> `audit_checkpoint_missing`; the helper refuses to create a checkpoint; nothing written.
- `test_upgrade_mixed_versions_verify` (L6): a chain with `v` 1 records then `v` 2 records and a checkpoint in the old format -> verifies with the new code, no record rewritten, the next W3 writes the new checkpoint format.
- `test_version_unsupported_refuses` (L7): a record or checkpoint version outside the read set, and a decreasing `v` -> daemon, install and verify `audit_version_unsupported`, nothing written.
- `test_clock_skew_seq_order` (L18, L19): wall clock backwards and forwards across records, restarts and rotations -> verification uses seq only, segment names never collide, rollback and a > 24 h forward jump give `clock_untrusted` (no mint/grant, no pruning), appends continue; a forward jump never prunes a segment with fewer than 30 newer closed segments.
- `test_enospc_fail_closed` (L20–L22): `ENOSPC` and EIO injected at append, checkpoint, each rotation and prune phase and each start repair -> fixed reason, no acknowledgement or dispatch, listeners closed, no record dropped; the next start with space restored reaches L10/L11/L12 and verifies; with space still short it refuses again with nothing else changed.
- `test_helper_never_resets`: the checkpoint helper asked to lower the seq, change the history id, drop a listed segment outside a recorded prune, or create a checkpoint where none exists -> refused.
- `test_lifecycle_table_complete`: the §6.3 coverage matrix encoded as data -> every event × state cell names a row, every row names a test that exists in the stage's modules, and every L25 cell leaves the state tree byte-identical.
- `test_exact_single_use`: approved call with changed task/server/tool/args/class or two concurrent consumers -> mismatch refused; only one identical authorized dispatch with linked approver/time.
- `test_unknown_outward`: unknown tool and read-tier task -> outward ask, never silent allow.
- `test_child_socket_boundary`: fake owner-uid child and sandbox route table -> mint/approve sockets unreachable/refused; runner cannot approve, admin cannot mint.
- `test_clock_expiry`: wall rollback/forward and restart -> monotonic TTL never extended, rollback blocks mint/grant, restart restores no authority.

Stage 2 acceptance command (table command plus new cases):

```sh
python3 -B -m unittest tests.test_broker_policy tests.test_broker_server tests.test_broker_sockets tests.test_broker_adapters tests.test_broker_tokens tests.test_gh_read_executor tests.test_connectors tests.test_connector_broker_audit tests.test_connector_broker_recovery
```

**Stage 3 — secrets controller + CLI.** Modules: `tests/test_broker_secrets.py`, `tests/test_broker_cli.py`.

- `test_secret_audit_order`: set/remove through fake security/file store -> name-only intent durable before mutation, outcome durable before CLI success; audit failure prevents mutation.
- `test_secret_redaction`: planted values/password/OAuth material via stdin and failing backend -> no value in audit, argv, CLI output or logs; list-names returns names only.
- `test_secret_crash`: crash before/after atomic item mutation -> complete old/new item, unknown outcome, injection blocked by name until owner set/remove; CLI never reports false success.
- `test_secret_allowlist`: task profile names one of two secrets -> only named secret injected into private env/files, neither in images/prompts/logs.
- `test_cli_boundary`: wrong peer uid, value in argv, foreign OAuth state, no tty sign-in -> refusal; passkey step remains owner-only.
- `test_store_invalid`: unset backend, symlink, wrong owner/mode or invalid name -> fail closed, no store fallback.

Stage 3 acceptance command (also retains the table's three runbook existence checks):

```sh
python3 -B -m unittest tests.test_broker_secrets tests.test_broker_cli
test -s docs/runbooks/BROKER-KEYCHAIN-SPIKE.md && test -s docs/runbooks/BROKER-RUNNER-ISOLATION-SPIKE.md && test -s docs/runbooks/BROKER-GH-READ-SPIKE.md
```

**Stage 4 — runner wiring behind the switch, shipped OFF.** Modules: `tests/test_broker_runner.py`,
`tests/test_broker_wiring.py`, `tests/test_install_connector_broker.py`.

- `test_switch_off_identical`: absent/valid OFF config + same child_tasks input -> byte-identical legacy launch argv/env/config/result (existing metadata contract retained), no broker socket calls.
- `test_malformed_config`: each §11.1 malformed config and enabled invalid broker config -> fixed refusal, no legacy credential read, launchd or host spawn.
- `test_task_end_revoke`: success/cancel/cap/dead runner sweep -> durable token_revoked with correct fixed reason; relay binding removed; no token in owner-side output.
- `test_restart_runner`: running task receives `broker_restarted` -> sandbox ends failed, zero automatic mint/retry; fresh owner start requires new token/approval.
- `test_broker_down`: sessions/relay/runner lose broker or revoke connection -> fail closed with fixed reason, pending revoke retried only, no vendor credential/legacy fallback.
- `test_relay_boundary`: sandbox requests mint/admin path or forges task stamp -> refused or stamp replaced; only allowed MCP route reaches broker.
- `test_install_dry_run`: install print mode with fake dscl/sysadminctl/dseditgroup/launchctl/sudo/visudo/security and temporary filesystem root -> plan only, no mutating fake calls, zero real host paths/users/jobs touched.
- `test_install_fake_apply` (L1): apply against fake filesystem and command allowlist -> correct principals/modes, root-owned checkpoint helper, lock file and checkpoint directory, OFF config, no auth/token/secret read; step 8 runs plain `audit init` exactly once (genesis + first checkpoint); the daemons are loaded only at step 9, after the lock is released.
- `test_install_group_before_audit_dir` (L1, L9): a fresh-root fake filesystem with no `cortadosbroker` group and no prior audit state -> step 1 creates the `cortadosbroker` group before `/var/db/cortados-broker/` and `audit.lock`, so both are `root:cortadosbroker` (0750 / 0640) on first creation, never a placeholder group install would have to fix up; classification at step 1 reads `none`, never `audit_dir_invalid`; step 8's `checkpoint.json` is `root:cortadosbroker` 0640; a fake daemon started as `cortadosbroker` after install (continuing L1 into L9) opens and reads the checkpoint without a permission error.
- `test_reinstall_after_serving_no_change` (L2): install, then the fake daemon serves N events (N ≥ 3, mints, asks, calls), rotates once and stops; re-run install (same code, and again with a new build in the read set) -> exit 0 and the audit state tree (checkpoint, every segment, archive, temp files) is byte-identical by SHA-256 manifest; the same for G and C; `audit init` is never called.
- `test_reinstall_recoverable_tail_no_change` (L3): a torn tail, an unchecked record, and each recorded rotation/prune phase present at re-install -> install exits 0, prints the condition, state byte-identical; the next fake daemon start repairs it.
- `test_reinstall_log_deleted_refuses` (L5, L16): after serving and one rotation, delete the live segment; separately delete the rotated segment; separately truncate the live segment below `live_bytes`; separately delete the checkpoint; re-run install -> refuses at step 1 with `audit_corrupt` (or `audit_checkpoint_missing` for the checkpoint) before step 2: no user, group, file, plist, sudoers or audit write, state tree byte-identical, `audit init` never called.
- `test_install_no_privilege_bypass`: fake NOPASSWD rule or invalid sudoers -> abort before changes; checkpoint helper cannot mint/approve and refuses wrong peer.

Stage 4 acceptance command (install script written/tested with fakes, **NOT run on the host**):

```sh
python3 -B -m unittest tests.test_broker_runner tests.test_broker_wiring tests.test_install_connector_broker tests.test_child_tasks tests.test_live tests.test_office
```

After each build stage, the full suite acceptance command is:

```sh
CORTADOS_HOME=$(mktemp -d) CORTADOS_VENDOR_LANES_CONFIG=/nonexistent python3 -B -m unittest discover -s tests -t .
```

No stage command authorizes live sign-in, user creation, installation or enabling the switch. Stage 1 (rounds 1–5) is
documentation-only: its acceptance checks file presence, the audit/recovery/test contracts and `git diff --check`;
the full suite and future test modules are not claimed as executed here.

## 14. Decisions recorded (owner authorized the recommended choice on every open item; reversible before stage 2)

| # | Choice | Recommended and adopted | Alternative considered | Rationale |
|---|---|---|---|---|
| D-B1 | Relay path (#76 done-when 1) | Superseded by the broker; the orchestrator amends the checklist | Build the relay first | A relay would be a second credential path through the owner's app |
| D-B2 | Broker user and service | `cortadosbroker`, standard hidden user, `/usr/bin/false`, LaunchDaemon, port **8435** loopback | `_`-prefixed system user; GUI login | System users need `dscl` plumbing; a GUI login re-creates the unlocked-Keychain situation. 8433 Studio provider, 8434 bot gateway |
| D-B3 | Endpoints | One daemon, `/mcp/<server>` | One aggregated endpoint | Keeps `mcp__<server>__<tool>` names and the per-server schema budget |
| D-B4 | Admin transport (**repaired**) | Unix sockets split by principal: `mint.sock` = `cortadosrunner`, `owner.sock` = `cortadosadmin`; the owner uid is accepted by neither | One admin socket accepting the owner uid (candidate; residual refused by review); loopback HTTP with an admin token | Every host child is the owner uid; a token in an owner-uid process is readable by any other owner-uid process; only an OS principal boundary holds |
| D-B5 | Five classes | `read, write, outward, destructive, spend`; destructive/spend project to `outward` | A sixth `access` class | The issue's list splits exactly into these |
| D-B6 | Policy engine | `connectors.py` unchanged; v2 → v1 projection | Bump `connectors.py` | ENG-03 |
| D-B7 | Ask flow | Hold 60 s, then `pending`; consumed once | Block until answered; instant pending | The CLI's tool timeout turns a long block into a synthetic error |
| D-B8 | GitHub (**repaired**) | Existing owner `gh` login, used in place by the owner-uid `cortados-gh-read` executor with a closed GET-only schema; no new token; unavailable rather than re-credentialed | Broker user's own fine-grained PAT (candidate; refused by review); a sudoers rule letting `cortadosbroker` run a helper as the owner; `GH_TOKEN` in containers | The brief says existing login, no new PAT; a sudo-run helper would run outside the owner's `gui` session (where the login is expected readable) and adds a privilege rule; a token in a container is a credential in a task |
| D-B9 | MCP surface | Tools only, JSON, no SSE | Full proxying | Surface the policy does not cover |
| D-B10 | Band floor | Fail closed until set from the shadow report | Provisional R2 | Product decision not made |
| D-B11 | Store | `keychain` preferred (dedicated keychain file), `file` only if the spike fails; unset refuses start | Login Keychain via a GUI session; file only | §8.1 facts; the brief's preference |
| D-B12 | Taint default | Missing `content` = `external` | `owner` | Fail closed |
| D-B13 | Bots | Start and mint refused | Mint with tier `bot` | "Bots get no connectors at first" |
| D-B14 | Upstream isolation | One upstream per (server, task) | Shared per server | Per-task state and crashes |
| D-B15 | Container reach | Egress relay only (`/mcp/`, `/health`), stamped task header | Broker on the internal network | One attachment less for the credential holder |
| D-B16 | gh-read launch context | `gui/<owner uid>` LaunchAgent, proven by a spike; failure = `github` unavailable | Background LaunchAgent; ssh-launched | Background cannot read the login Keychain (2026-11-29 probe); the spike decides availability instead of a new credential |
| D-B17 | Runner principal | Dedicated `cortadosrunner` runs every broker-enabled task in its own container runtime; only it can mint | Owner-uid runner with an env/file mint token; owner's Docker Desktop | Same-uid processes read each other's env, files and Docker; no portable token separates them |
| D-B18 | Owner approval authentication | `sudo -u cortadosadmin`, `timestamp_timeout=0`, no NOPASSWD; `pam_tid` (Touch ID) recommended | ssh key for `cortadosadmin` held on the Pro; a long-lived admin token | A Pro "here" task runs as the owner with the owner's ssh-agent; a password/Touch ID per use is the only factor a child cannot hold |
| D-B19 | Start authority | Today's `start_task` authority via `start.sock`, with per-server `unattended_start` **false** by default (start approval through `owner.sock`) | Every start needs approval; no start approval | Fail closed by default; the owner opts servers into unattended reads/writes knowingly (R-START) |
| D-B20 | Workspaces and pushes for broker tasks | Runner principal's own workspace; results and a `git bundle` in a read-only outbox; no push from broker tasks in stages 2–4 | Share the owner's worktrees; push from the runner principal | The owner's worktrees are owner-uid-writable; a push credential for the runner principal would be a new credential |
| D-B21 | Malformed switch (**repaired**) | Present + invalid → refuse; legacy only when absent or valid `enabled: false` | Malformed → legacy with a warning (candidate) | A typo or tampering must not silently reopen the owner-Keychain path |
| D-B22 | Durable audit | Write-ahead append/fsync + independent root checkpoint, rotation keyed to the live segment's UTC open date passing (not a scheduled clock job: §6.1), ≥30-day retention with anchors and live-state pinning | Memory-only grants/call projection; hash chain without a terminal checkpoint | Retains approver/time and revocations; detects tail removal as well as edits, within trusted-root limits |
| D-B23 | Restart authority | Revoke all tokens, expire all pending/granted asks, fail running tasks; no automatic re-mint | Restore grants/tokens or automatically re-mint | Owner authorized recommended fail-closed recovery; avoids losing taint/context invisibly |
| D-B24 | Uncertain effects | Unknown call/secret outcome, no automatic call retry; owner reconciles secret name before injection | Infer success from intent or retry outward calls | A write-ahead intent cannot prove an external effect happened; prevent duplicates and false success |
| D-B25 | Audit/clock failure | Refuse serving on audit failure/corruption; rollback blocks new grants/mints, never extends TTL | Best-effort audit or wall-only expiry | An unaudited effect or extended grant defeats accountability and bounded life |
| D-B26 | Approval lifetime | 15 min capped by task/token end; monotonic deadline, no replay authority | Task-long grants restored after restart | Bounds stale approval use while allowing the owner's exact-call interaction |
| D-B27 | Audit genesis vs. "missing" (**repaired**, round 4) | Installation durably writes one genesis record + root checkpoint, atomically and idempotently, before any socket binds (§6.1, §11.3); the daemon never creates, repairs or reinitializes a genesis. No checkpoint at all → `audit_not_initialized` (never installed); a checkpoint whose chain is gone or broken → `audit_corrupt` (tamper or loss) | The daemon writes its own genesis on first boot whenever `audit.jsonl` is absent (candidate; this is exactly what let a disappeared log restart as a blank slate) | A boot-time "if missing, create" rule cannot tell "never installed" from "installed, then deleted"; moving genesis to a one-time, atomic, owner-run install step makes every later absence abnormal, so `audit_corrupt` keeps meaning tamper/loss rather than a routine, exploitable startup path. Its install wording ("if the checkpoint references a lone genesis, no-op; otherwise write a genesis") is **superseded by D-B28** (round 5) |
| D-B28 | One audit invariant (round 5) | §6.1's invariant: genesis only from `cortados-broker audit init`, which refuses on any prior audit state; install calls it only on `none` and otherwise only verifies; the daemon starts only on a verifying checkpoint after the bounded S4 repairs; every other case is a fixed refusal. The §6.3 lifecycle state table and coverage matrix are the specification | Keep patching install/start branches case by case (rounds 3–4) | Four rounds each found one more case of the same class; a single classification shared by every actor, with no writing "otherwise", closes the class and is testable as a matrix |
| D-B29 | New history after loss (round-4 minor) | An explicit owner command `audit init --after-loss`, allowed only on `audit_corrupt` or `audit_checkpoint_missing`, which moves the old state to a root-owned archive and writes a genesis with `genesis_mode: after_loss` and `prev_terminal_checkpoint` | Drop the reference and let the owner delete the state and re-run install | A deleted-then-reinstalled history would be indistinguishable from a first install; the field keeps the link to the archived evidence and makes the reset visible in the chain itself |
| D-B30 | Concurrency | One exclusive, non-blocking `flock` on root-owned `audit.lock` for daemon, install, `init` and offline verify; refusal `audit_locked`; install holds it from step 1 to step 8 and loads the daemons at step 9 | PID files; launchd alone as the mutual exclusion | A kernel lock is released on crash (no stale lock) and covers actors launchd does not run (install, `init`, verify) |
| D-B31 | Crash recovery bounds | Write order record → `fsync` → checkpoint (temp, `fsync`, rename, directory `fsync`) → act; at start only: truncate one torn trailing line, adopt one record past the checkpoint, finish a recorded rotation/prune; all else `audit_corrupt` | Any best-effort salvage of a damaged tail; install-side repair | The write order allows at most one record or fragment past the checkpoint, so anything beyond it is evidence of tampering or loss, not of a crash; one repairing actor (the daemon) avoids two code paths drifting |
| D-B32 | Disk full | Fail closed: refuse the action, exit, re-classify at the next start; records are never dropped or deferred; `audit_disk_full:<phase>` distinct from other write errors | Keep serving read-only calls without audit; buffer records in memory | Every call and mint needs its record (§6.1); a separate reason tells the owner the fix is space, not tampering |
| D-B33 | Versions | Integer `v` per record and a checkpoint format version; never rewrite records; non-decreasing `v`; outside the read set → `audit_version_unsupported`; a read version leaves the code only after its last segment is pruned | Migrate old segments on upgrade | Rewriting would break the hash chain and the checkpoint's protection; refusing on an unknown version keeps a downgraded binary from extending a chain it cannot verify |

## 15. Downstream interfaces (for other tasks; reported, not edited here)

- **Container PRD**: the relay entry runs in the runner principal's runtime, not the owner's (§10.3); the PRD should
  note that its owner-owned runtime cannot host broker tasks, and name the runtime the isolation spike picks. Lift the
  `connectors` non-goal only for broker-enabled tasks. Revisit PRD §5.4's `GH_TOKEN` in containers against D-B8.
- **Provider**: client scope `routes:band` and `GET /v1/cortados/run-band` (stage 4); a router `child` client token for
  the runner principal's tasks (issued by the owner through `clients.py`, rotated under #164).
- **Bot gateway**: refuses `connectors` toward a host whose `capabilities` include `connector-broker` and switch on;
  `docs/BOT-INSTRUCTIONS.md` should say so then.
- **Live view**: `/health` booleans, pending-ask and awaiting-start counts as a host card later.
- **#60 / #76**: the orchestrator links this document from #76, records D-B1, D-B4, D-B8, D-B17–D-B21 and files the three
  spikes. This task edits neither.
- **#164**: the `routes:band` and runner `child` client tokens join the rotation list; `cbt_` rotate per task.

## 16. Honest limits

- The uid boundary is **not** enough by itself: it holds only together with the sandbox runtime owned by
  `cortadosrunner`, the root-owned code copy and the absence of NOPASSWD sudo (P-ISO). Any of them missing → broker tasks
  refused.
- Root and anyone with the owner's password are trusted; a compromise of the owner's own terminal is out of scope.
  In particular, root deleting **every** piece of audit state (segments, checkpoint, temp files and the archive)
  produces a state indistinguishable from a host never installed, and install would then write a first genesis
  (§6.3 L1): the audit design detects loss and tampering by anyone below root, not by root.
- Owner-uid processes keep everything the owner uid has today: the owner's `gh` login, the owner's Keychain, the legacy
  connector path's tokens until the owner removes them. The broker does not reduce today's exposure of those; it gives
  connector tasks a path that does not widen it.
- GitHub read integrity rests on the owner uid (R-GH-INTEGRITY); GitHub availability rests on the existing login being
  usable from the executor's context (spike); no fallback credential exists by design.
- A stdio MCP server runs as the broker user (R-STDIO); per-server sub-users are later hardening.
- Keychain feasibility headless, the sandbox runtime headless, and the gh-read launch context are **unproven** until the
  stage 3 spikes.
- Broker tasks cannot push in stages 2–4; results come back as text and a bundle.
- `claude_ai` connectors without an MCP URL cannot be brokered; owner sessions only.
- Band freshness is the task's latest routed turn, kept conservative by the 30-min bound and `band_unknown` → deny.
- Approvals need the owner at a terminal with sudo (password or Touch ID); notification is the task's `pending` answer and
  the orchestrator's `steer_task`.
- The sixteen decisions of 2026-11-04/05 were available only as #76's summary.

## 17. Sources

- This repository: `cortados_router/connectors.py`, `docs/CONNECTORS.md`; `child_tasks.py` (`select_connectors`,
  `route_server_entry`, `_start_task`, `_launch_launchd`, `_prepare`, `BOT_ORIGIN`, credential patterns); `session.py`;
  `provider/clients.py`; `provider/child_env.py`; `provider/bridge.py` + `mcp_shim.py`; `workspaces.py` + `docs/STACK.md`
  (#161); `docs/BOUNDARY-HOOK.md`; `docs/NESTED-TASKS.md` (`caller_identity`, ps ancestry); `docs/STATELESS-VENDOR-LANES.md`
  (Keychain findings 2026-11-29/30; `sudo -n -l` requires a password; the `sudo -u <user>` helper pattern);
  `docs/GROKBOT-BRIDGE.md` §3.4 (per-bot user design); README "Delegating whole tasks from the Claude app".
- Branch `prd-hybrid-harness-containers`: `docs/PRD-HYBRID-HARNESS-CONTAINERS.md` §2, §4.3–4.5, §5.4, §5.10, §6, §7
  (read by the candidate's author at `5a71cfc`; not re-read in this repair).
- Review: task `t20261201181245-625ab045` REQUEST_CHANGES findings 1–3 (as relayed in this repair's brief).
- Issues: #76, #55, #117, #161, #164; #60 (read only, by the candidate's author).
- Standards: `00-ENGINEERING-STANDARD.md` (ENG-01, ENG-03, ENG-04, ENG-08, ENG-10, ENG-11/12), `01-QA-GATES.md`
  (documentation-only changes get consistency checks), `cstack/LIFECYCLE.md` (roles, D-14 review, §6 ownership).
- MCP specification 2025-06-18 (Streamable HTTP, authorization with PKCE and DCR); Claude Code `--mcp-config` HTTP
  servers with `headers`; `gh api` (`--method`, `--hostname`, `-H`; `GH_TOKEN`/`GH_HOST`/`GH_CONFIG_DIR` env overrides);
  macOS `LOCAL_PEERCRED`, `KERN_PROCARGS2` same-uid rule, sudoers `timestamp_timeout`, `pam_tid`.
