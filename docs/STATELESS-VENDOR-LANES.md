# Stateless vendor lanes: Antigravity (`agy`) and Cursor (`cursor-agent`)

Status: **implemented; Cursor auto ON on the Air, tool-light text turns only (owner 2026-12-02);
Antigravity auto OFF.** Missing config still defaults off. The 2026-11-30 build/probe history is
preserved below; post-fix 2026-12-02 live serving verification is pending authorized execution.
See [worker evidence](CURSOR-AUTO-2026-12-02-HANDBACK.md).

**Owner decision 2026-11-29 (replaces the "empty box as a separate macOS user", (3) below):** both CLIs run as the
SAME user inside a macOS `sandbox-exec` (Seatbelt) profile, because both keep their login in the owner's login
Keychain, which a separate user cannot reach headlessly.
Related: #111 (stateless per-turn lanes), docs/AGY-LANE.md (agy isolation, pools), docs/PROVIDER-PLAN.md.

The approved design: (1) each backend turn is a fresh headless CLI process in a new empty folder, given the whole
conversation as text, one reply read, folder deleted, no vendor session resumed; (2) a text tool bridge (tools described
in the prompt, strict reply format parsed into tool_use / function_call, one corrective retry, then re-route); (3) an
"empty box": the CLIs run as a separate macOS user with an empty home holding only that vendor's login; (4) the
existing isolation rules stay; (5) routing behind per-lane switches, default off, low blast radius only.

## Spike findings (2026-11-29, on the Air, read-only)

Run by the sub-orchestrator task t20261129215117-39229751 itself. Worker tasks could not be started (see "Status of the
build"). **No model call was made**: neither CLI can reach its login from a headless task session (finding 1).

### 1. Both logins sit in the login Keychain, which is locked in headless sessions (blocking)

- The task session runs under launchd's `Background` session (`launchctl managername` → `Background`), not the owner's
  GUI (`Aqua`) session.
- `security show-keychain-info ~/Library/Keychains/login.keychain-db` → `User interaction is not allowed.`
- Login Keychain generic-password service names (names only, no values read): `cursor-access-token`,
  `cursor-refresh-token` (cursor-agent), `gemini` (agy).
- `cursor-agent --version` and `cursor-agent --help` both print
  `Error: Your macOS login keychain is locked. Run security unlock-keychain and try again.` cursor-agent will not even
  show its help. `~/.cursor/auth.json` also exists with keys `accessToken`, `refreshToken` (values not read), but
  cursor-agent does not fall back to it while the Keychain is locked.
- `agy models` (in a `mktemp -d` folder) → `Error: Please sign in to view available models. Launch the CLI without
  arguments to sign in.` (exit 0). The router's path,
  `CORTADOS_AGY_BIN=~/.local/bin/agy python3 -B -m cortados_router.agy_isolation models`, → `agy models exited 1`.
- `agy --settings '{}' -p "x" --print-timeout 5s` with no reachable login prints
  `Authentication required. Please visit the URL to log in:` and an OAuth URL, then **blocks** (it ignored
  `--print-timeout 5s` and ran until the 60 s tool timeout killed it). A lane must have its own hard wall-clock kill
  and must treat this banner as `not-signed-in`, never wait on it.

Consequence for the design: the provider on the Air runs as a LaunchAgent. Whether its processes can reach the
Keychain depends on the session it runs in, and that has to be confirmed. A separate `cortados-lane` user has its own
login Keychain, which is **locked unless that user has a GUI login session** or something unlocks it, which needs that
user's password. So the "empty box" needs one of these, an owner decision:
 (a) a file-based vendor login for the lane user, if the CLI supports one (cursor-agent's `auth.json` suggests a file
     path exists; whether it works with no Keychain at all is untested); or
 (b) unlock the lane user's Keychain at lane start (`security unlock-keychain` with a stored password: a secret to keep
     safe, and weak); or
 (c) a lane user with a persistent GUI session (fast user switching), which is fragile.
This must be tested once the user exists, before any lane code depends on it.

### 2. agy is 1.5.20 now, not 1.5.16

`agy --version` → `1.5.20` (binary `~/.local/bin/agy`, Mach-O arm64, 229,837,584 bytes, mtime 2026-11-28; it updates
itself: an `updater` folder sits under `~/.gemini/antigravity-cli/`). `cortados_router/agy_isolation.py`'s settings
allowlists were confirmed against 1.5.16's files. Under 1.5.20, `~/.gemini/config/` holds `.migrated`, `config.json`,
`mcp_config.json` and a `projects` entry; the `.migrated` marker and `projects` were not part of the 1.5.16 survey
(that survey's notes in AGY-LANE.md list `config.json` and `mcp_config.json` only). `antigravity-cli/settings.json`
still has only `trustedWorkspaces`. Re-confirming the allowlists on 1.5.20, and pinning or blocking agy's self-update
for the lane user, is a prerequisite.

### 3. agy headless surface (from `agy --help`, 1.5.20)

- Print mode: `-p/--print "<prompt>"`, `--output-format text|json|stream-json`, `--input-format text|stream-json`
  (stream-json reads NDJSON messages from stdin, one turn each, and requires `--output-format stream-json`).
  `--json-schema <schema|path>` enforces structured output of the final result. This may serve the tool bridge's
  reply format better than free-text markers. Untested.
- Tools and permissions: `--mode accept-edits|auto|plan`, `--sandbox` ("terminal restrictions"),
  `--dangerously-skip-permissions`, `--disable-slash-commands`. **None is a "no tools" switch.** The open item in
  AGY-LANE.md stands, which is why the empty box exists.
- Sessions: `--settings <json|path>` ("for this session only, never saved"); `--model`; `--effort
  low|medium|high|xhigh|max`; `--print-timeout` (ignored when unauthenticated, see 1); `--log-file`; `--project`,
  `--new-project`; `--conversation/-r`, `--continue/-c`. Conversations are saved: subcommand
  `agy conversations list|clean|compact`, plus `conversations`, `conversation_summaries.db` and `history.jsonl` under
  `~/.gemini/antigravity-cli/`. A stateless lane leaves one saved conversation per turn behind in the lane user's home,
  and the box check must allow for that (or the lane runs `agy conversations clean`). Neither has been tested.
- Fan-out: `--remote-agent` and the `plugins.swarm.enabled` plugin. The lane user's own `~/.gemini/config/config.json`
  should set swarm off; whether print mode fans out with swarm on is untested.
- Other surfaces the lane must never pass: `acp` (ACP stdio server), `remote-control`, `mic-serve`, `mcp`, `plugin`.

### 4. cursor-agent

Version `2026.11.22-e9042b2`, from the symlink target
`~/.local/share/cursor-agent/versions/2026.11.22-e9042b2/cursor-agent`. Its flags could not be read here (finding 1).
Its config sits under `~/.cursor/`: `agent-cli-state.json`, `ai-tracking`, `auth.json`, `chats` (saved chats),
`cli-config.json`, `plugins`, `projects`, `skills-cursor`, `statsig-cache.json`. Help, print mode, output format,
model list and truncation need a re-run from a session with an unlocked Keychain.

### 5. Running as another user (read-only)

- `sudo -n -l` → `sudo: a password is required`: no NOPASSWD rule exists today, as expected.
- Both binaries are user-local installs (`~/.local/bin`, `~/.local/share/cursor-agent`). The lane user needs its own
  copy, or a root-owned system-wide copy at a fixed absolute path (e.g. `/usr/local/cortados-lane/bin/`), not the
  owner's home. A copy the owner's user can write would let the owner's account (or anything running as it) swap the
  binary the lane runs.
- Recommendation: **`sudo -n -u cortados-lane /usr/local/libexec/cortados-lane-run <lane>`**, with one sudoers rule for
  that single root-owned wrapper (no arguments beyond a fixed lane name; the wrapper sets the env, the empty `cwd` and
  the binary). It is narrow, auditable and non-interactive. `launchctl asuser` needs root and a GUI session of the
  target user, so it fits (c) above only. The Keychain question in finding 1 decides whether sudo alone is enough.

### Not measured (needs a session that can reach the login)

Input truncation for both CLIs (agy's ~192,000-byte USER_INPUT figure is from 2026-10), cursor-agent's headless flags
and output format, compliance with a strict tool-call reply format, and swarm behaviour in print mode.

### Open questions

1. How the lane user's vendor logins work without a GUI session (finding 1, options a–c). **Owner decision.**
2. Whether the provider's own LaunchAgent session can reach the owner's Keychain today. Run the spike from a GUI
   terminal to compare.
3. agy 1.5.20 allowlist re-survey, and pinning its self-update for the lane user.
4. Whether `--json-schema` (agy) can carry the tool-call reply format.

## Probe 2026-11-30: the gui session reaches the Keychain (resolves finding 1)

Run by t20261130065156-82abd1f1 on the Air. Method: a one-shot LaunchAgent bootstrapped into `gui/501` (the path
`child_tasks._launch_launchd` uses for connector tasks), running a small Python script in a fresh `mktemp -d` folder,
output to a file, then `launchctl bootout`. The provider itself runs in that same domain (`com.cortados.provider` in
`launchctl print gui/501`).

- `launchctl managername` → `Aqua`. `security show-keychain-info …/login.keychain-db` → `no-timeout` (unlocked).
  The same commands from a child task (a plain detached spawn) → `Background` / `User interaction is not allowed.`
  So: **the provider's LaunchAgent can reach both logins; a child-task session cannot.** Tests and workers never
  need the Keychain; live checks must run in the gui domain.
- cursor-agent `2026.11.22-e9042b2`: `--version`, `--help`, `status` (`✓ Logged in as <email>`), `models` all work.
  Headless surface: `-p/--print` ("Has access to all tools, including write and shell"), `--output-format
  text|json|stream-json`, `--mode plan|ask` (ask = read-only Q&A), `--model <id>`, `--list-models`, `--trust`
  (trust the workspace without prompting), `--sandbox enabled|disabled`, `--workspace`, `--resume`/`--continue`,
  `--api-key`/`-e --endpoint` (never pass), `-f/--force`/`--yolo`/`--approve-mcps`/`--auto-review`/`-w` (never pass),
  subcommands `mcp`, `plugin`, `worker`, `persist`, `login`/`logout`, `update`, `create-chat`, `ls`/`resume`
  (never pass). cursor-agent is a bash script (`#!/usr/bin/env bash`, uses `realpath`, `dirname`, `basename`) that
  execs `<version dir>/node`. Its model list (2026-11-30, 274 ids; corrected: an earlier note here read a truncated
  capture) still has every id `tables/routing-table.json` names for the cursor lane (`claude-opus-5-thinking-high`,
  `claude-sonnet-5-thinking-high`, `cursor-grok-4.6-medium-fast`, `gpt-5.6-sol-high`, `gpt-5.6-terra-medium`).
- agy `1.5.20` **is signed in** when run from the gui domain: `agy models` lists 27 ids (machine ids, tab-separated,
  e.g. `gemini-4-neon-high\tGemini 4 Neon (High)`, `claude-opus-5-5-high`, `gpt-oss-120b-medium`; 1.5.16 printed
  display names in columns). The spike's "not signed in" was the Background session.
- 1.5.20 files (key names/types only): `~/.gemini/config/` = `.migrated`, `config.json`
  (`{"plugins":{"swarm":{"enabled":bool}}}`), `mcp_config.json` (0 bytes), `projects/default-cli-project.json`;
  `~/.gemini/antigravity-cli/settings.json` = `{"trustedWorkspaces": list}`; `~/.gemini/settings.json` absent;
  `antigravity-cli/` also holds `brain`, `builtin`, `cache`, `cli.log`, `conversation_summaries.db(-shm,-wal)`,
  `conversations`, `crashes`, `history.jsonl`, `implicit`, `installation_id`, `jetbox_summaries_proto.pb`,
  `jetski_state.pbtxt`, `last_check.timestamp`, `log`, `presence`, `updater/{update.lock,update_status.json}`.
  `~/.cursor/`: `agent-cli-state.json`, `ai-tracking`, `auth.json`, `chats/<32-hex>/`, `cli-config.json` (has
  `permissions.allow` (1 entry), `approvalMode`, `sandbox.{mode,networkAccess}`, `authInfo`, `model`, …),
  `plugins`, `projects/<workspace path with / → ->/`, `skills-cursor`, `statsig-cache.json`; no `mcp.json`.

### Live "reply ok" turns (one per lane, inside the Seatbelt profile below, empty `mktemp -d` cwd)

- **agy**: `agy -p "Reply with exactly the word ok and nothing else." --output-format json --model
  gemini-3.8-flash-low --mode plan --print-timeout 90s` → exit 0 in 5.8 s, stdout one JSON object
  `{"conversation_id": "<uuid>", "status": "SUCCESS", "response": "ok\n", "duration_seconds": 2.3, "num_turns": 1,
  "usage": {"input_tokens": 10044, "output_tokens": 1, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens":
  10045}}`. The cwd stayed empty; agy added one entry each to `antigravity-cli/conversations`, `brain`, `implicit`.
  No workspace-trust prompt blocked print mode.
- **cursor-agent**: `cursor-agent -p --output-format json --mode ask --trust --sandbox disabled --model
  gpt-5.4-nano-none "<same prompt>"` → exit 0 in 8.8 s, stdout `{"type": "result", "subtype": "success", "is_error":
  false, "duration_ms": 2202, "duration_api_ms": 2202, "result": "ok", "session_id": "<uuid>", "request_id": "<uuid>",
  "usage": {"inputTokens": 12183, "outputTokens": 5, "cacheReadTokens": 1536, "cacheWriteTokens": 0}}`. The cwd stayed
  empty; one new `~/.cursor/chats/<hex>` and one `~/.cursor/projects/<slug of the cwd>` appeared.
  `--sandbox enabled` fails inside our profile (`Sandbox mode is enabled but not available on this system`, exit 1,
  before any model call): cursor's own sandbox is Seatbelt too and does not nest. **The lane passes `--sandbox
  disabled`; our profile is the boundary.**

### The Seatbelt profile that worked (2026-11-30, both CLIs: `status`/`models` and the ok turns)

```
(version 1)
(allow default)
(deny network*)
(allow network-outbound (remote tcp "*:443"))
(allow network-outbound (literal "/private/var/run/mDNSResponder"))
(allow system-socket)
(allow network-bind (local ip "localhost:*"))          ; agy binds 127.0.0.1:0 ("listen tcp 127.0.0.1:0: bind: operation not permitted" without it)
(allow network-inbound (local ip "localhost:*"))
(allow network-outbound (remote ip "localhost:*"))
(deny process-exec*)
(allow process-exec* (subpath "<cursor version dir>") (literal "<agy binary>")
  (literal "/usr/bin/env") (literal "/bin/bash") (literal "/bin/realpath") (literal "/usr/bin/dirname")
  (literal "/usr/bin/basename") (literal "/usr/bin/security") (literal "/bin/sh"))
(deny file-read* (subpath "<HOME>"))
(allow file-read* (literal "<HOME>") (literal "<HOME>/.local") (literal "<HOME>/.local/bin") (literal "<HOME>/.local/share")
  (subpath "<HOME>/.cursor") (subpath "<HOME>/.gemini") (subpath "<HOME>/.local/share/cursor-agent")
  (literal "<HOME>/.local/bin/agy") (literal "<HOME>/.local/bin/cursor-agent")
  (subpath "<HOME>/Library/Keychains") (subpath "<HOME>/Library/Caches"))
(deny file-write*)
(allow file-write* (subpath "<workdir>") (subpath "/private<workdir>") (subpath "<HOME>/.cursor") (subpath "<HOME>/.gemini")
  (subpath "<HOME>/Library/Caches") (subpath "/private/var/folders") (literal "/dev/null") (literal "/dev/tty") (regex #"^/dev/ttys"))
```

Checked inside it: `cat <HOME>/.config/cortados/exec-hosts.json` → `Operation not permitted`; exec of `/usr/bin/curl`
→ `Operation not permitted`; both CLIs' `status`/`models` and the ok turns work. Seatbelt cannot filter by host name,
so network is "outbound TCP 443 + DNS + loopback" (vendor endpoints are not pinned). The lane's profile is per lane
(the cursor lane does not get `~/.gemini` and vice versa) and writes the binary's own install dir nowhere, which
also blocks agy's self-update (it cannot replace `~/.local/bin/agy`).

## Fix round 1 hardening (2026-11-30)

- Binary configuration and adapter preflight reuse the Seatbelt path validator: invalid
  configuration disables the lane; invalid executable paths (including Cursor's resolved
  version directory) refuse with `binary-missing`.
- Vendor settings, env and inventory reads reuse agy isolation's bounded regular-file
  reader (1 MiB existing settings cap). Symlink files/parents are refused; macOS's
  system aliases `/var`, `/tmp`, `/etc` remain usable. Files are opened no-follow,
  nonblocking, and the read itself is capped, not only the size stat.
- Swarm is schema-checked again at the lane boundary. Unexpected adapter/runner
  exceptions become `vendor-error`; warnings expose the exception type only.
- [BOUNDED] Reuse the existing settings reader/cap rather than introduce another
  policy: inventories and env files are small configuration inputs too. A missing
  inventory still gives no available models; an unsafe one refuses.
- Independent acceptance/review belongs to the orchestrator, not this builder.

## Fix round 2 (deep review R2, 2026-11-30)

- **Refusals never read the model's answer (finding 1).** Which stream carries agy's `Authentication required`
  banner and cursor's locked-Keychain error was not recorded by the spikes, so the runner applies refusal patterns
  to stderr always, and to stdout only while stdout's first non-blank byte is not `{` (before a JSON result begins;
  once it is `{`, stdout is never scanned). `parse_output` uses the same rule (`vendor_sandbox.refusal_text`).
  Rate-limit / model-unavailable wording is read only on a FAILED turn (non-zero exit, `is_error`, a non-success
  `subtype`/`status`), and only from stderr (with a non-zero exit) or the result's own `subtype`/`status`/`error`
  fields, never from `result` / `response`. A reply that talks about "Authentication required", "429 Too Many
  Requests" or "unknown model" is a reply.
- **The per-user temp root is closed (finding 2).** The runner sets `TMPDIR` (and `TMP`/`TEMP` when the env has
  them) to `<workdir>/tmp`. The profile denies `file-read*` and `file-write*` on the realpath of the per-user temp
  root (`/private/var/folders/<xx>/<hash>`, the parent of `T`: T, C and 0, both `/var` spellings) and on
  `/tmp`, `/private/tmp`, then allows again only the turn's workdir and the per-user cache dir `C` (deny first,
  then the more specific allow, which wins). The old blanket `/private/var/folders` write allow is gone. The
  provider's Claude bridge scratch dirs (`$TMPDIR/cortados-bridge-*`, whose `mcp.json` holds a bridge token) sit in
  `T` and are no longer readable. [BOUNDED] `C` stays allowed (read and write): macOS frameworks (Security,
  CFNetwork) cache per-user state there and the previous, live-verified profile allowed it; it holds no provider
  secret. **The narrowed profile is not yet live-verified**: the orchestrator runs the free live checks
  (`status` / `models` of both CLIs) under it before any lane is enabled.
- **Loopback (finding 2c), residual risk.** Seatbelt cannot restrict loopback to the port agy binds itself. After
  the loopback allow, the agy profile denies outbound loopback to the known local services: S1 8431, the provider
  8432, Ollama 11434, the local gate 11435 (`local_gate.DEFAULT_PORT`, or `CORTADOS_LOCAL_GATE_PORT` when set in the
  provider's env), and, since #175, this repo's vllm-mlx backend (8000 and the node's configured port, "Follow-ups
  (#175)" below). A service on any other loopback port (a provider started with `--port`, a developer server) stays
  reachable from agy's sandbox.
- **Runner cost (finding 4).** Patterns are searched over a rolling tail of each stream (the previous
  `SCAN_WINDOW` = 4096 bytes plus the new chunk); every refusal pattern must fit in that window. The full buffer is
  kept only for the result: 3.9 MB of output is scanned in linear time.
- **Uncarried text (finding 5).** `render_prompt` refuses NUL and lone surrogates in any string of the request
  (`unsupported`); the driver's size check never raises a raw `UnicodeError`. The server treats any exception of
  the vendor relay as `vendor-error` (automatic: re-routed; pin: error) and drops the just-created session.
- **Pin status by kind (finding 6).** A pin's permanent failures answer **400** (`client_error`, fixed words): the
  pins switch off, and the kinds `binary-missing`, `settings-refused`, `forbidden-env`, `sandbox-unavailable`,
  `unsupported`, `too-large`. Transient kinds (`timeout`, `not-signed-in`, `rate-limited`, `vendor-error`,
  `exec-failed`, `bad-output`, `model-unavailable`) stay **503**. (`vendor_sandbox.TRANSIENT_KINDS`.)
- **One deadline per turn (finding 7).** `timeout_s` (30–540, default 300) bounds the whole turn: the corrective
  retry gets only what is left, and is skipped (`bad-output`) with under 30 s left. Each run's cleanup command
  (agy `conversations clean`) adds at most 30 s, so a turn ends within `timeout_s + 30` ≤ 570 s, under Claude
  Code's ~600 s client timeout (a client that gave up would retry the whole turn).
- **Cleanup after failures (finding 8).** A runner failure carries its `workdir`, so cursor's
  `~/.cursor/projects/<slug>` cleanup still runs. When agy answered but its output was refused, its conversation id
  is taken ONLY from a top-level `conversation_id` of stdout parsed as one JSON object (never model text, never a
  search of the raw output), with the same strict lowercase-UUID check.
- **Reaped automatic conversations (finding 3).** A continuation of an automatic (unpinned) vendor conversation
  whose lane's `auto` switch is now off, or whose configuration no longer loads, is not rebuilt on that lane: it is
  opened afresh through the router with vendor and local lanes excluded and its whole history as the seed (as the
  vendor failure re-route does). A pin keeps its error.
- **Office board (finding 9).** Vendor turns appear on the Office board like local and API relay turns.
- **Re-route scope (finding 10).** The re-route after an automatic vendor failure sets `NO_LOCAL_KEY`, which also
  removes the API credit lane (`routing.prefer_api_credit` is skipped under it): the retry offers CLI cloud lanes
  only. A re-route that still returns a vendor session drops it before answering 503.
- **Explicit isolation assumption (finding 11).** Both profiles may exec `/usr/bin/security`; cursor's also
  `/bin/bash` and `/usr/bin/env` (its launcher is a bash script) and agy's `/bin/sh`. The lanes rely on cursor
  `--mode ask` and agy `--mode plan` never running a shell. If a vendor did run one inside the sandbox, that shell
  could read Keychain items whose ACL trusts `/usr/bin/security`, and open outbound TCP 443 (e.g. bash `/dev/tcp`)
  to any host. The Seatbelt profile does not prevent either; it is a stated assumption, not a guarantee.

## Follow-ups (#175, 2026-12-01)

The minors and nits the final review (t20261130103522-8e14a10e) left, each pinned by a regression test written before
its fix (branch `fix-175-vendor-lane-minors`):

- **Reaped pin, switch off: 400, not 503 (finding 1).** A pinned vendor conversation that was reaped and whose lane's
  `pins` switch is then turned off (or whose switch file no longer loads) used to be rebuilt on its stored route, where
  `Registry._new` has no backend for it: `UnservedProvider`, a retryable 503 Claude Code backs off on for a failure
  only the owner can fix. `Handler._vendor_pin_off` (next to `_vendor_lane_retired`) names such a conversation's lane
  and `Handler._rebuild` answers the same fixed-word 400 a live pinned session gets (`cortados: vendor lane <lane>:
  settings-refused`) before any rebuild work. A pin whose lane is still on rebuilds as before; an automatic
  conversation keeps finding 3's re-route. `test_finding3_reaped_pin_keeps_the_error` now asserts 400.
- **vllm-mlx port in agy's loopback deny list (finding 2).** `vendor_sandbox.LOCAL_SERVICE_PORTS` gains 8000
  (`local_backend.SERVE_DEFAULTS`), and `_backend_ports` adds the node's configured `vllm_mlx.serve.port` and the port
  of its `upstream` address, read through `local_backend.load` (the one config reader; `CORTADOS_LOCAL_BACKEND_CONFIG`
  or the default path), the way `CORTADOS_LOCAL_GATE_PORT` is added. A missing or invalid local-backend config, or any
  failure reading it, adds nothing: the default stays denied and the profile never fails open. Only a loopback profile
  (agy's) reads the config; cursor's never does.
- **Preflight on the real workdir (nit 3): code, not docs.** `vendor_sandbox.run` takes `before_start`, called with
  the fresh workdir's path after it is made and before the process starts (whatever it raises ends the run as the
  runner's own failures do: nothing started, workdir and profile removed, `.workdir` set). The driver passes
  `adapter.preflight(workdir=…)` as that hook, so agy's dotenv guard covers the turn's own directory, as agy_lane's
  docstring and docs/AGY-LANE.md said it must; the up-front `preflight()` stays (it refuses before a prompt is
  rendered). Both adapters take `preflight(workdir=None)`; cursor ignores it (no dotenv). Chosen over a docs-only
  correction because the seam already existed (mkdtemp → Popen) and `agy_isolation.run_models` already checks its own
  per-run folder the same way; the cost is one extra read-only preflight per run.
- **Tool schema shapes refused up front (nit 4).** `text_tools._tools` refuses a tool whose `required` is not a list
  of strings or whose `properties` is not an object as `unsupported` / `invalid tools` (fixed words), so both
  `render_prompt` and `parse_reply` refuse it before any run instead of a TypeError / AttributeError inside parsing
  that surfaced as the transient `vendor-error` (re-route, or 503 for a pin). A pin now gets 400.
- **Left for the owner (nit 5).** Both lanes may still write anywhere under `~/Library/Caches` (pip's cache
  included). The review asks to narrow it only once a live check shows the lanes work with less; no live check was
  available to this fix, so it is unchanged.

## Build contract (the interfaces the workers code against)

Modules (all stdlib; tests use fakes only, never a real vendor CLI, never `sandbox-exec` for real in the unit suite):

1. `cortados_router/provider/text_tools.py` — the text tool bridge, pure.
   - `render_prompt(body: dict) -> str`: an Anthropic Messages request (`system`, `messages`, `tools`,
     `tool_choice`) → one self-contained prompt: fixed lane instructions (you are a text-only model behind a harness;
     you never run tools yourself; to call a tool, answer in the reply format), the tool catalog (name, description,
     input JSON schema), the whole conversation as labelled turns (user text, assistant text, assistant tool calls,
     tool results with their ids), then the reply-format rules. Raises `Unsupported(reason)` for content the lane
     cannot carry (images, documents, server tools, `thinking`-only turns are dropped, not refused).
   - Reply format: exactly ONE JSON object `{"text": str, "tool_calls": [{"name": str, "input": object}]}` (the
     model may wrap it in one ```json fence; nothing else around it). `REPLY_JSON_SCHEMA` is its JSON Schema (for
     agy's `--json-schema`).
   - `parse_reply(text: str, tools: list[dict]) -> tuple[list[dict], str]`: → Anthropic content blocks (`text`,
     `tool_use` with ids `toolu_` + 24 hex) and `stop_reason` (`tool_use` if any call, else `end_turn`). Raises
     `ReplyFormatError(reason)` (fixed words) for: no/extra JSON, wrong keys/types, an undeclared tool name, an input
     that is not an object or misses a schema-required key, empty reply, `tool_choice` violated.
   - `corrective_prompt(prompt: str, error: ReplyFormatError) -> str`: the original prompt plus one short fixed
     correction (never echoes the bad reply verbatim beyond a bounded excerpt).
   - `to_responses_items(blocks) -> list[dict]`: the same reply as Responses `message` / `function_call` items.
2. `cortados_router/provider/vendor_sandbox.py` — Seatbelt profile + one sandboxed process per turn.
   - `class LaneError(Exception)` with `.kind` (one of `LANE_ERROR_KINDS`) and `.retryable` (re-route to another
     lane) ; messages are fixed words, never vendor output or prompt text. Kinds: `not-signed-in` (retryable),
     `timeout` (r), `exec-failed` (r), `bad-output` (r), `model-unavailable` (r), `rate-limited` (r), `vendor-error`
     (r), `too-large` (r), `unsupported` (r), `binary-missing` (r), `settings-refused` (r), `forbidden-env` (r),
     `sandbox-unavailable` (r). (All retryable for the turn: the conversation re-routes; the kind tells the views why.)
   - `@dataclass(frozen=True) SandboxSpec`: `binary` (absolute), `exec_literals`, `exec_subpaths`, `read_literals`,
     `read_subpaths`, `write_subpaths` (all absolute, beyond the per-turn workdir), `loopback: bool`.
   - `build_profile(spec, *, workdir: str, home: str) -> str`: the profile text above, generated; refuses (ValueError)
     a path that is not absolute or holds `"`, `\`, a newline or NUL.
   - `run(argv, *, spec, env, timeout_s, refusal_patterns=(), stdin_text=None, tmp_root=None,
     sandbox_exec="/usr/bin/sandbox-exec", max_output_bytes=4_000_000, before_start=None) -> RunResult(stdout, stderr,
     exit_code, elapsed_s, workdir)`: fresh 0700 workdir (`mkdtemp` under `tmp_root` or the realpath of the system temp
     dir), `before_start(workdir)` if given (the driver's per-turn check on that directory, #175),
     profile file 0600 OUTSIDE the workdir, `sandbox-exec -f <profile> <argv…>` with `cwd=workdir`,
     `start_new_session=True`, stdin closed (or `stdin_text`), stdout/stderr read in threads with the cap; any
     `refusal_patterns` `(compiled regex, kind)` matching stdout/stderr → kill the process group at once → `LaneError(kind)`;
     the hard wall-clock deadline → SIGTERM the group, 2 s, SIGKILL → `LaneError("timeout")`; the workdir and profile
     are always removed (`finally`). `argv[0]` must equal `spec.binary`.
3. Per-lane adapters (same shape), `cortados_router/provider/cursor_lane.py` and `…/agy_lane.py`:
   `lane`, `provider` (`cursor-cli` / `agy-cli`), `max_prompt_bytes`, `preflight()` (binary configured + absolute +
   exists, env allowlist, config guards; raises LaneError), `sandbox_spec() -> SandboxSpec`, `env() -> dict`,
   `argv(prompt, model, timeout_s) -> list[str]`, `refusal_patterns()`, `parse_output(stdout, stderr, exit_code) ->
   LaneOutput(text, usage: {"input_tokens","output_tokens"}, vendor_ref)` (raises LaneError), `cleanup(workdir,
   output_or_None) -> list[str]` (removes that turn's saved vendor chat; notes only, never raises),
   `models() -> frozenset[str]` (the lane's allowed model ids, from `tables/inventory/<lane>.txt`).
4. `cortados_router/provider/vendor_lane.py` — the driver: `complete(body, adapter, model, *, timeout_s,
   runner=vendor_sandbox.run) -> dict` (an Anthropic message: `content`, `stop_reason`, `usage`): preflight → size check
   → render → run → parse_output → parse_reply; on `ReplyFormatError` ONE corrective retry (a second fresh process);
   a second failure → `LaneError("bad-output")`; cleanup after every run. Server and routing wiring call it.

## Design

See "Build contract" above.

### Sandbox runner

`vendor_sandbox.build_profile` generates the per-lane Seatbelt boundary; every interpolated path is absolute,
normalized and quoted, with profile metacharacters refused. Only outbound TCP 443, mDNSResponder and optional
loopback survive the network deny. Exec is limited to the configured binary and explicit launcher helpers; home
reads and writes are limited to that lane's allowlists. The empty 0700 workspace has both /var and /private/var
spellings when applicable. The 0600 profile lives in a different private temporary directory.

`run` starts a new process session, reads both pipes concurrently under a combined byte cap, and checks refusal
patterns across chunk boundaries. Refusals/output overflow kill the entire process group immediately; the wall-clock
deadline sends TERM, waits two seconds, then sends KILL even if the leader exited. It removes both temporary
directories on every exit (cleanup failures become fixed-word notes). No shell is involved. Tests execute only fake
vendors through a fake sandbox wrapper; they do not establish live Seatbelt effectiveness.

### Cursor lane

`CursorAdapter` resolves a configured absolute launcher symlink, never searches PATH, and grants exec only to that
version directory and the six launcher/Keychain helpers. Its child environment uses `child_env`'s allowlist with no
Cursor-specific variables. Router env-file API-key/endpoint settings refuse the lane. MCP servers and malformed
CLI configuration refuse preflight; other CLI configuration key names are recorded without values.

Every fresh invocation uses `--mode ask` (read-only) and `--sandbox disabled`: Cursor's own Seatbelt sandbox cannot
nest (observed “Sandbox mode is enabled but not available on this system”). The lane never runs tools on behalf of
the client; the outer Seatbelt profile restricts exec and home access, and the client's harness owns tool execution.
The prompt has a fixed newline-led header, so leading dashes cannot become flags. Inventory ids are required.
Loopback is off; flip it only if a separately authorized live check demonstrates a need.

Only the locked-login-Keychain refusal is observed. Other login, quota/rate-limit and model-unavailable wording
classifiers are conservative, provisional patterns pending live evidence. Success parsing follows the observed
single JSON result object and maps inputTokens/outputTokens to the shared LaneOutput fields.

Cleanup removes only the exact workspace slug directly under `~/.cursor/projects`, refusing symlink parents/leaves.
Read-only names-only investigation examined 338 existing project names: md5, sha1 and sha256 first-32-hex candidates
of decoded workspace paths, realpaths and /private/var variants yielded zero chat-name matches. Slugs are lossy
(hyphens cannot be unambiguously decoded), so no chat derivation is proven. **Owner-visible leftover:** saved Cursor
chats are retained, with the fixed note `cursor chat kept`. No listing diffs, timestamp heuristics or chat deletion
are used; the owner may be using Cursor concurrently.

### Text tool bridge

`text_tools.py` renders lane instructions, the labelled client system prompt, compact JSON tool
catalog entries, labelled conversation turns, tool-choice rules, and reply-format instructions with
an example. Each payload is enclosed by a deterministic per-render marker: start with
`===CORTADOS_DATA===` and append `=` until it occurs nowhere in any payload. Metadata (including
ids and names) lives inside the fence too. Conversation blocks are compact JSON; tool results
flatten text blocks with newlines and include the call id and `is_error`. Thinking and
redacted thinking are dropped (including whole thinking-only turns). Images, documents,
search/server blocks, non-text tool-result content, and tools with a set type other than
`custom` are refused. No content is truncated; the driver owns byte limits.

Replies contain exactly `{"text":"…","tool_calls":[{"name":"…","input":{}}]}`.
One enclosing bare or `json` code fence and surrounding whitespace are accepted; other outside
text, duplicate keys, nonstandard JSON constants, extra/missing keys, wrong types, over 16 calls,
unknown tools, missing required inputs and mismatched simple top-level property types are refused.
Nested schemas are not validated. Text is emitted only if nonblank; at least text or calls is
required. Calls get fresh `toolu_` plus 24 lowercase hex ids. `auto` permits calls, `any` requires
at least one, `tool` requires calls to that named tool only, and `none` forbids calls.

The driver may retry once with `corrective_prompt`: the unchanged original prompt followed by a
short fixed reason and the format rules. It never contains the failed reply. Another parse failure
is for the driver to re-route as `bad-output`. `Unsupported` is a retryable `LaneError` of kind
`unsupported`; parse errors expose only fixed reason words. `to_responses_items` translates text
to assistant output-text messages and calls to function-call items, keeping the call id and using
compact JSON arguments; Responses request rendering remains the server's responsibility.

### Routing and switches

The provider reads `~/.config/cortados/vendor-lanes.json` on each decision/turn
(`CORTADOS_VENDOR_LANES_CONFIG` overrides the path). Missing config defaults both lanes **off**.
**Air operating policy, owner 2026-12-02: Cursor auto ON, pins ON; Antigravity auto OFF.**
The post-fix live quota check is pending authorized execution; no 2026-12-02 model-turn success is claimed here.
The only top-level keys are `cursor` and `antigravity`; each lane accepts
`auto` and `pins` (booleans, default false), `binary` (absolute path, required when enabled),
`timeout_s` (integer 30–540, default 300; one deadline per turn, see "Fix round 2"), and optional `models` (an allowlist subset of the
adapter's inventory). Unknown keys, invalid types, unreadable/malformed files and relative/missing
enabled binaries fail closed. `vendor_lanes_config.state()` exposes only auto/pins/fixed-word why,
not paths. No service restart is needed to change these switches. Scarcity's `--agy-bin` /
`CORTADOS_AGY_BIN` is unrelated and cannot enable a serving lane.

`auto` adds the lane's table pairs to execution routing only for tool-light text turns.
The pure `vendor_lane.eligible_lanes` gate runs before choice: no declared tools or tool history,
and the existing text renderer must accept the full request within that lane's prompt-byte limit.
It opens no CLI and reads no credentials. Pins retain the text-tool bridge.
The shared `local_admission` gate
requires non-degraded S1, outward exactly false and integer blast_radius 0 or 1; rejected pairs
are removed before final selection without changing core's hard rules. Every automatic vendor
continuation rechecks admission. A rejected continuation or retryable lane failure retires that
binding and retries once on cloud execution lanes with the client's complete history; no vendor
bytes have been sent. Both source and fallback rows have linked `vendor_<kind>: <lane>` route notes.
The failed decision remains evidence (no actual execution or tokens for the failed turn);
the new serving row records the actual provider/model and tokens. Earlier successful turns on a
continued source route keep their usage; tokens are never copied or double counted. An unlisted
Cursor table id therefore fails as model-unavailable and reroutes, not as a guessed model id.
**Antigravity auto remains contained**: `ceiling_tokens.antigravity = 0` is unchanged, so core's
fit gate still refuses it even with auto enabled. Lifting that ceiling requires an owner decision.

`sub/cursor:<exact model id>` and `sub/agy:<exact model id>` require the corresponding
`pins` switch. They bypass S1 admission (the client's choice), not isolation/preflight,
inventory validation or the hard turn deadline. Disabled pins return 400 naming the switch;
unknown models return the normal client error. A failed pinned turn returns 503 (transient kinds) or 400 (permanent kinds, "Fix round 2") with a fixed
kind and never falls back. Both lanes currently serve **/v1/messages only**; /v1/responses
does not offer these lanes (as with local/API relays). No routing tables or inventory are changed
by enabling a switch.

### Antigravity lane

`provider/agy_lane.py:AgyAdapter` reuses `agy_isolation.prepare`, mapping first-run pending
to settings-refused, and separately refuses swarm. Since 2026-12-02 `prepare` also runs `agy --version` (the only
process preflight starts) and an agy not in `agy_isolation.SUPPORTED_VERSIONS` maps to settings-refused ("agy version
not supported"; docs/AGY-LANE.md "1.5.22"). It serves only inventory machine ids excluding
orchestrators. The 180,000 UTF-8-byte guard preserves the October containment. Print flag assignment
keeps leading-dash prompts literal; optional compact JSON schema is not live-verified.
The sandbox permits only agy's binary plus security/sh, reads Gemini/Keychain/cache state, writes
Gemini/cache state, and allows loopback; the binary install directory is never writable.

Driver integration: call `preflight(workdir=actual_fresh_workdir)` immediately before execution.
For saved-chat cleanup, execute `cleanup_argv(output)` (when not None) through the SAME sandbox runner,
with its own hard timeout and preflight. It targets only a validated conversation UUID with
`conversations clean --yes <id>`; never use listing differences or edit summary database rows.
`cleanup()` itself is non-destructive and reports retained chat plus any multi-turn signal.
Usage keeps only input/output tokens. Authentication notices on stderr, or on a stdout that is not a JSON result, trigger immediate runner refusal;
quota classification is provisional. See AGY-LANE.md's 1.5.20 section for the read-only survey.

## Owner setup steps

Use the owner's GUI-session provider under the same macOS user (the 2026-11-30 probe resolves
the old separate-user/login proposal). Before enabling, confirm that session can reach the vendor login,
the pinned binary/version and adapter config guards pass, swarm is off for agy and the Seatbelt profile
blocks self-update. Do not run a live probe from tests or a Background child task.

Create the config explicitly, initially with auto false, for example:

```json
{
  "cursor": {"auto": false, "pins": true, "binary": "/absolute/path/to/cursor-agent", "timeout_s": 300},
  "antigravity": {"auto": false, "pins": false, "binary": "/absolute/path/to/agy", "timeout_s": 300}
}
```

Use an inventory-listed exact model with a Messages client and the qualified sub/ spelling above
for an owner-approved live pin check. Only then consider enabling auto; agy still has the zero-ceiling
containment (owner decision to lift). Cursor's table ids are all live as of 2026-11-30.
No setup step is performed automatically by this build.

## Band proposal

Not yet written.

## Status of the build (2026-11-30)

Built on `stateless-vendor-lanes` by sub-orchestrator t20261130065156-82abd1f1 with worker tasks (each a separate task,
Stack profile built-to-last / feature / worker): W2 text tool bridge t20261130070047-d0a1688e, W3 sandbox runner + Cursor
adapter t20261130070121-e301560a, W4 agy adapter + 1.5.20 isolation t20261130070150-8d02964d, W5 routing/switches/pins/
server wiring/driver t20261130070317-e6b35143, fix round 1 t20261130090957-e03b8384, fix round 2 t20261130094011-cef61413;
reviews by separate tasks: R1 t20261130085948-1cf9bf2e (REQUEST_CHANGES, 2 majors → fix 1), R2 t20261130091025-1173ae84
(deep; REQUEST_CHANGES, 3 majors + minors → fix 2), R3 final (see the hand-back). Every worker's own Stack stop gate
recorded BLOCKED only on pre-existing tracker drift (`scripts/tracker_check.py`) and on
`tests.test_stack…test_no_profile_start_is_unchanged_and_never_reads_the_config`, which fails only inside a Stack child
(inherited `CSTACK_*`) and identically on the base; the orchestrator pushed and integrated the branches itself and ran the
full suite outside a Stack child.

Live checks on the Air (gui session, 2026-11-30): one "reply ok" turn per lane succeeded inside the first Seatbelt profile
(above); fix round 2's narrowed profile (temp root denied except the workdir, TMPDIR in the workdir, local service ports
denied) was checked with FREE commands only through the real `vendor_sandbox.run` + adapters: cursor `status` (logged in),
`models`; agy `--version` (1.5.20), `models`. No model turn has run under the narrowed profile yet (first owner pin check).
The agy adapter's preflight refuses on the owner's machine today: `agy swarm is on` (owner step 2 below).

Historical owner steps recorded 2026-11-30 (not the current Air configuration; Cursor auto/pins are ON as of 2026-12-02):
1. Turn the lanes on in `~/.config/cortados/vendor-lanes.json` (absent = both off), pins first:
   `{"cursor": {"auto": false, "pins": true, "binary": "<home>/.local/bin/cursor-agent", "timeout_s": 300},
     "antigravity": {"auto": false, "pins": true, "binary": "<home>/.local/bin/agy", "timeout_s": 300}}`;
   no restart needed (read per turn). Merge this branch to main and restart the provider first (outside this build).
2. agy: set `plugins.swarm.enabled` to `false` in `~/.gemini/config/config.json` (else every agy turn is refused
   `settings-refused`, "agy swarm is on"). agy's login is reachable from the gui session (models listed, ok turn ran); no
   sign-in was needed on 2026-11-30 — if it ever prints "Authentication required", sign in by running `agy` once in a
   terminal.
3. Live pin check from a Claude Code client on the provider: `--model sub/cursor:gpt-5.4-nano-none` and
   `sub/agy:gemini-3.8-flash-low`, a plain question and one tool-using turn (the narrowed profile's first model turns).
4. **Superseded 2026-12-02:** the owner enabled Cursor `"auto": true` on the Air, tool-light text
   turns only. Post-fix live verification remains pending authorized execution. agy auto stays refused while
   `tables/budgets.json` `ceiling_tokens.antigravity` is 0 (lifting it is an owner decision, docs/AGY-LANE.md).
5. Saved vendor chats: agy's are deleted per turn by id (`conversations clean --yes <uuid>`); cursor's
   `~/.cursor/chats/<hash>` are kept (the name could not be derived from the workspace; only the turn's
   `~/.cursor/projects/<slug>` is removed) — clean them by hand if they pile up.
