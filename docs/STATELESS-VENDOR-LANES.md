# Stateless vendor lanes: Antigravity (`agy`) and Cursor (`cursor-agent`)

Status: **design approved by the owner 2026-11-29 (#144 "PR B", #78), not built.** The lanes stay off.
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

## Design

Not yet written: the text tool bridge, lane backends and routing workers were not started (see below).

## Owner setup steps

Not final. Finding 1 has to be decided first. Raw facts so far: a `cortados-lane` user, a root-owned copy of each CLI
at a fixed absolute path, one NOPASSWD sudoers rule for one root-owned wrapper, a vendor sign-in as that user for
each CLI, a swarm-off `config.json` in that user's `~/.gemini/config/`, and agy self-update pinned.

## Band proposal

Not yet written.

## Status of the build (2026-11-29)

The sub-orchestrator task could not start worker or review tasks: `start_task` needs a permission approval that its
headless session cannot give, and it was denied. Spike items (a) were done in part, read-only, as recorded above.
Items (b) text tool bridge, (c) lane backends and (d) routing were not built, because the owner's rule needs each build
reviewed by a separate task.
