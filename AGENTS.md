# AGENTS.md — CortadOS Router

Read by Codex and Cursor directly, and by Claude Code through `CLAUDE.md`. Global rules live in
`~/.config/ai-coding/GLOBAL-AGENTS.md`; the engineering standard is `~/code/Ai-Coding-std-workflow`.
This file adds what is specific to this repository and wins where they differ.

## What this is
The CortadOS model router: for each LLM call, S1 (a small local scorer on `:8431`) answers 12
questions, hard rules + `tables/routing-table.json` turn them into a band and required index, and the
cheapest capable subscription route wins. `README.md` is the design summary; `docs/ROUTER-DESIGN.md`
is the long form.

## Layout
- Stage 1 container artifacts (not a live launch path): `cortados_router/container_images.py`
  owns `load_table`, `pins_hash`, `expected_label` and the `cortados.pins` label contract;
  stage 2 imports this pure module. `tables/container-images.json` supplies the pins,
  `integrations/container/` the Dockerfile and contract guide, `scripts/container_image.sh`
  build/verify and `scripts/container_spike.sh` a synthetic containment check.
  `scripts/host_capacity_measure.py` samples host RSS read-only, never configures capacity.
  Tests: `tests/test_container_images.py`, `tests/test_host_capacity_measure.py`;
  evidence and owner-only prerequisites: `docs/runbooks/CONTAINER-SPIKE-REPORT.md`,
  `docs/runbooks/CONTAINER-HOST-SETUP.md`. Air arm64 pilot run 2026-12-03; amd64 not run.
- `cortados_router/` — router package. `core.py` resolve/decide (CLI: `table`, `decide`),
  `current_models.py` owns the exact reviewed succession preference (no I/O; core supplies qualifying routes
  with standardized room). Current band labels are separate from pinned task-quality references;
  native additions are serving-gated. Contract/evidence: `docs/CURRENT-MODELS-20261204.md`;
  tests: `tests/test_current_models.py`,
  `scarcity.py` quota reading via vendor CLIs (`scarcity_codex.py` parses Codex's `/status`; the agy probe runs through
  `agy_isolation.py`: allowlisted env, configured absolute binary, allowlists of agy 1.5.16's real config files (missing settings = first-run pending), the subscription proven from
  the tier on agy's start-up banner (`<email> (Google AI Pro)`, email scrubbed; confirmed 2026-11-24),
  `prepare` the one launch path for every agy process, the probe and `agy models` (`bin/refresh-inventory.sh` calls
  `python3 -B -m cortados_router.agy_isolation models`); deny-all checked on every read and before every write; the
  `/usage` pager read to its end or `partial-reading`; quota only, not routed, docs/AGY-LANE.md, #144), `unitcost.py`,
  `api_credits.py` (#114: the API credit lane's grants budget, 95 % stop line, flock'd reserve/settle ledger, upper-bound
  cost estimate; actual-rate settlement with cache-duration breakdowns, and explicit audited `reconcile` baseline/stale-release
  commands (#170, docs/API-CREDIT-170.md); fails closed; executor `provider/anthropic_proxy.py`, README "API credit lane"),
  `codex_accounts.py` (#38: the one reader of the "codex" list in accounts.json, one dedicated CODEX_HOME per account,
  shared by core, the sampler and the backend; docs/CODEX-ACCOUNTS.md),
  `standard_usage.py` + `scarcity_v2.py` (#147 scarcity v2 steps 1–3, docs/SCARCITY-V2.md "Build status": each pool's
  standardized usage in $-eq; the equal-usage controller, in shadow on every scored decision (router.db `v2_pick` /
  `v2_shadow`, `scripts/scarcity_v2_shadow_report.py`), routing only behind `selection.scarcity_v2.enabled`, off;
  the LIVE split between subscriptions is `core.standard_usage_split` (`selection.standard_usage_split.enabled`, on): by
  requests each pool can still afford per hour to the router's own stop line (`standard_usage.stop_line`), each
  reading charged the ledger's work since its sample over its own horizon (`sent_pct`, `room_per_h`); no pool with
  known room: a known-exhausted pool never comes back ahead of an unknown-room route, every pool exhausted → the old
  ranking; the API grant gets its plan's share (`paced_share`; daily and hourly dollars: `api_credits._plan`); sizes learned over reset-bounded spans (`unitcost._span_eq`), Cursor's included month from its routes rows;
  README "How a route is chosen"),
  `transport.py`, `router_db.py` (router.db reader opener — `mode=rw` + `query_only`, never `mode=ro` in a process that
  also writes it, #99 — the route-log error counter, and the reader backoff of #187: a read that found the db locked
  holds every reader off for 2 s, doubling to 30 s, jittered, refused at once as `LockedBackoff`; the writer's
  locked retries are bounded and jittered in `core._write_routes`), `local_resources.py`, `local_gate.py` (token-checked reverse proxy run on a local Ollama node: the
  provider's local lane reaches Ollama only through it; it also serves the node's manual switch at
  `/cortados/local-switch`, read and flipped by `provider/local_switch.py` behind `GET /v1/cortados/local` and
  `POST /v1/cortados/local/switch`), `local_backend.py` (the gate's backend per node, `ollama` | `vllm-mlx`, from
  `~/.config/cortados/local-backend.json`: fixed upstream routes, thinking → `chat_template_kwargs` (only
  `enable_thinking` allowed), the vllm-mlx LaunchAgent for `scripts/install_mlx_backend.sh`, run through the prompt
  guard `integrations/vllm-mlx/cortados_vllm_mlx_guard.py`, pinned to vllm-mlx 0.6.0, which refuses a prompt + max_tokens
  over the context before vllm-mlx schedules it, and on the text route prefills one sequence at a time in 256-token chunks
  under a capped MLX buffer cache with vllm-mlx's prefix cache off, pinned to mlx-lm 0.31.3 and mlx 0.32.4
  (its Python files too), #126), `local_governor.py` (the gate's admission: a count from owner idle
  time and memory pressure, and a byte budget each request reserves its KV cache from (a text-only model's text turns as one
  set: the padded decode batch and the guard's one-at-a-time 256-token text prefill, drained when a departed
  turn's kept width withholds room, checked on the governor's own state, #126; a vllm-mlx text turn is released only
  when the guard's `TicketLedger` confirms it left the scheduler: `local_gate.Retirer`, and a gate admits no text
  turn until the guard confirms no row of a turn it does not know remains (the fence, `FENCE_PATH`, #126 round 4); each gate start takes the node's next
  epoch (`next_epoch`, `~/.config/cortados/local-gate-epoch`, flock + fsync, corrupt refuses to start) and the guard
  admits only the highest epoch fenced (#126 round 6), docs/LOCAL-RESOURCES.md
  "Retirement"); over either a retryable 529, never
  fitting a non-retryable 413 the provider routes elsewhere; input tokens bounded by the body's bytes as received plus a template allowance, never a backend count; images and documents refused for the text-only model, and for a model entry declaring `vision` (#125) still images
  within its policy, an image slot and the computed media-prefill bytes (`image_prefill_bytes`, the guard prefills
  image prompts in chunks keeping one position's logits) in the same atomic reservation; `image_check.py` reads image
  headers for it and for the guard's vision mode; docs/LOCAL-RESOURCES.md "MLX backend" and "Vision"), `subagent_mcp.py` (stdio MCP server: a `route_task` tool that delegates a
  self-contained subtask to the `cortados` provider endpoint and returns the routed model's text; stdlib, runs standalone),
  `child_tasks.py` (whole tasks as headless Claude Code children; `--run` runner, `--remote` host side, `--cleanup-archive`;
  the runner appends each finished run, redacted, to the append-only `$CORTADOS_HOME/exports/task-runs.jsonl` for
  Grounds (#91, README "Task run export"); a task dir whose export failed is never pruned; `steer()` queues a steering
  note for a running child, main session any task, a sub-orchestrator its own workers, remote by the `steer` op;
  sub-orchestrators have a 6 h cap, every other child 3 h; docs/STEER-TASK.md),
  `container_runner.py` (disabled-by-default stage 2 container lifecycle adapter: `child_tasks` start/run/recovery →
  `isolation` Docker seam + `container_capacity` memory/CPU/IP ledger; `task_admission.guard` is the shared host
  session cap, selectively adopted from `feat-host-toggle-cap`, not another slot ledger; fake-only lifecycle and
  integration tests `tests/test_container_{lifecycle,runner,network,child_integration}.py`; docs/CONTAINER-PER-TASK.md),
  `cost_controls.py` (#137: spend caps per Stack profile, off in `tables/spend-caps.json`, an owner decision; with
  `provider/spend.py`, and `scripts/cost_report.py` for the daily report; docs/COST-CONTROLS.md),
  `steer.py` (standalone: a task's `steer.jsonl` note store and the child's PostToolUse/PostToolUseFailure hook that
  hands pending notes to its main loop as `additionalContext`, once, each with a one-time marker listed in the child's
  system prompt (`steer-instructions.txt`, #199; its sha256 recorded at launch in the child's env and meta.json, a
  missing or changed file stops delivery with a visible error); installed by `session.py --steer-dir`),
  `stack.py` (#133 stage 1, opt-in: a `start_task` with `profile`/`playbook`/`role` resolves the CortadOS Stack bundle
  on the execution host from `~/.config/cortados/stack.json`'s pinned clean checkout, merges its hooks after the router's,
  sets `CSTACK_*` (incl. `CSTACK_MODE`) with matching `PACK_*` aliases; optional task-file fields `acceptance` / `owned_paths` /
  `acceptance_paths` go into its `task.json` (#161; host capability `stack-task-file`); a `worker`'s own branch is pushed by
  the runner when `cstack/state/acceptance.json` says PASS and its `head` (the tested commit + tree) is still the branch tip,
  checked with replacement objects off, only for a start that named an `https://github.com/` URL, from a router-made bare
  repository in an environment built from nothing (threat model: docs/STACK.md "Automatic push: threat model")
  (`stack.read_acceptance`, `workspaces.push_task_branch`, `child_tasks._stack_push`; host capability `stack-push`;
  tests `tests/test_stack_push.py`); every child drops inherited Stack env; host
  capability `stack`; docs/STACK.md; tests `tests/test_stack.py` with `tests/fixtures/fake-cstack`),
  `orchestrator_usage.py` (the owner's main Claude Code sessions' own tokens from local transcripts, direct-model
  subagents included as a sub-total; child-task transcripts, the provider's bridge/search-lane scratch-dir transcripts
  and provider-served messages excluded; sent in the heartbeat's `orchestrator` block, README "Work split"),
  `boundary_hook.py` (the client-side PreToolUse boundary hook of local-routed turns: asks the provider's
  `/v1/cortados/boundary/check` about each write/Bash tool_use and resolves paths with realpath on the client; installed
  by `session.py` in every child and embedded in the routed-subagents mod; docs/BOUNDARY-HOOK.md),
  `gate_platform.py` (the local gate's macOS/Windows seam: file lock, no-follow, directory fsync, token-file mode or ACL; WinApi is its only ctypes code, faked in tests, #145), `node_policy.py` (the PC node's serving policy, kind `windows-idle`: serve unless the switch is off, a full-screen app runs in a signed-in session or another program uses the GPU (owner 2026-11-24); AC; per-session activity records bound to the session's id, user and logon time, written by its `activity` writer in each session; nvidia-smi GPU use read only while the gate is quiet; fixed refusal reasons; docs/LOCAL-RESOURCES.md "PC node (Strata)"; the gate's `strata` backend is in `local_backend.py`; Windows install and toggle scripts in `scripts/windows/`), `exec_hosts.py` (which machine a child runs on: `~/.config/cortados/exec-hosts.json`, ssh transport), `workspaces.py`
  (per-task repo worktrees / folders under `<root>/active`, archive-or-held settling, index.jsonl, archive-only cleanup).
- `cortados_router/provider/` — the `cortados` model endpoint (design and status: `docs/PROVIDER-PLAN.md`).
  `server.py` HTTP endpoint (startup raises the soft `RLIMIT_NOFILE` toward 65536, bounded by the hard limit,
  to prevent the Air's 256-file exhaustion recurring; logs limits, warns and continues on failure, Windows no-op;
  #146), `Registry` of conversations and the `Wire` seam; `anthropic_wire.py` (Claude Code,
  `/v1/messages`) and `responses_wire.py` (Codex, `/v1/responses`) turn requests into one `ClientTurn`;
  `routing.py` picks the lane through the router's execution policy; `effect_boundary.py` is the effect boundary of
  automatically local-routed turns (a profile per bind reason: sensitive = no shell, cost = Bash with best-effort outward patterns; orchestrator = a `local[:…]` route pick's main loop, plan and delegate only, with orchestrator-sensitive for its sensitive turns (routing.choose_local_pick, docs/ORCHESTRATOR-ROUTE-PICKER.md §5); tool allowlist; project-folder path rules for file writes; applied by `local_lane.serve`/`complete`); `sensitive_notice.py` is the "warn, then use cloud" notice of a sensitive-marked request the Pro could
  not take (#124: a leading text block / output item, fixed categories only, kept in history exactly as delivered, recorded
  as the routes row's `sensitive_cloud`; docs/LOCAL-RESOURCES.md); `bridge.py` drives a headless Claude CLI with
  `mcp_shim.py` serving the client's tools; `codex_bridge.py` drives `codex app-server` with the client's tools as
  dynamic tools, under the isolation policy of `codex_isolation.py` (command line, config and login checks, aliases).
  `child_env.py` is the environment allowlist every backend CLI the provider starts runs on (#106).
  `transcripts.py` keeps every Codex-backed conversation as a local, redacted, append-only transcript
  (`$CORTADOS_HOME/transcripts/codex/<day>/<id>.jsonl`; Codex threads stay ephemeral; README "Transcripts kept").
  `office.py` is the Office view (`GET /v1/cortados/office`; its rooms are `GET /v1/cortados/office/tree`,
  `live.office_tree`: the orchestrator tree allowlisted to Office metadata under `office:read`, #77,
  integrations/office-claw3d/FLOORS-DESIGN.md §8; metadata-only floors per routing session, fed by the
  `x-cortados-session/-project/-device/-task-title` headers, child-tasks.jsonl and `POST /v1/cortados/office/heartbeat`);
  `clients.py` holds the scoped per-client tokens (`clients.json`, hashes + named scopes: `office:read`, `live:read`,
  `live:heartbeat`, a heartbeat client bound to one `host`, `run:ended`; the owner token is checked first and unchanged)
  and `TaskCredentials`, the per-task container credentials (#195: `$CORTADOS_HOME/task-credentials.json`, hashes only,
  scope `task:model` = `/v1/messages`, `count_tokens`, boundary check; bound to task, `x-cortados-run-id` and listener;
  no owner routing controls: model, headers and body fields are limited to what the runner bound at mint;
  minted/revoked by the container runner through owner-only `POST /v1/cortados/task-credentials[/revoke]`; revoked by
  `release_run` too; docs/CONTAINER-CREDENTIALS.md, tests `tests/test_task_credentials.py`).
  A child run's end closes all its backends within 60 s: `POST /v1/cortados/runs/ended`, `run_procs.py` (a run's processes),
  `Registry.release_run` and the reaper tick; its sender on every host is `cortados_router/run_ended.py` (`run-ended.json` in
  the task dir, `run_ended` in the result; contract, semantics and rollout in `docs/RUN-ENDED.md`).
  `admission.py` is backend admission's weights, records and memory floor; `Registry` decides (`reserve_opening`,
  `reserve_transient`, the rebuild overlap, the side-query lane): one cap, `CORTADOS_PROVIDER_MAX_SESSIONS`, over every
  resident backend until its process is gone (docs/BACKEND-ADMISSION.md, tests `tests/test_backend_admission.py`). `live.py` builds `GET /v1/cortados/live` (one
  metadata-only snapshot of running child tasks, routed conversations, routed calls, subscriptions, S1 and hosts, each
  section with its own `as_of`/`status`/`errors`, composed from the office, tasks and usage views) and validates
  `POST /v1/cortados/live/heartbeat` (host job states, e.g. the Studio's S1 jobs); the dashboard's Live tab and the
  cortados-pulse pane read it. Its `orchestrators` section is the tree session → child tasks (nested by parent_task_id)
  → sub-sessions (the run's conversations); `GET /v1/cortados/live/session?session=<tag>` is one session's subtree only,
  the pane's view (scope `live:session`; design and privacy in `docs/PULSE-PER-SESSION.md`). Its host-side sender is `cortados_router/live_heartbeat.py` (launchd jobs, hardware, the Studio's S1
  flags and /health, and the host's own recent child tasks, merged into the orchestrator tree so host "here" tasks on the
  Pro show, #118; installed per host by `scripts/install_live_heartbeat.sh`, README "Live view"). `work_split.py` joins routed tokens (router.db `tok_*` columns, written per backend turn by `core.log_tokens`) with the
  heartbeats' orchestrator tokens into the live view's `work_split` section and the dashboard's Work split panel, also
  per main session on provider-observed keys only (`routes.office_origin/office_run/office_via`; the session view and
  the pulse pane get the asking session's row only: README "Per-session work split", #127).
  `route_options.py` builds `GET /v1/cortados/route-options?band=R3|local` (the route picker's list: served models
  clearing a band's reference, per account and lane, from cached readings only, never a vendor CLI; the launcher's menu
  in `session.py` and the dashboard read it; docs/ORCHESTRATOR-ROUTE-PICKER.md §2).
  `usage.py` builds `GET /v1/cortados/usage` and `tasks.py` builds
  `GET /v1/cortados/tasks` (the latest 200 `routes` rows as metadata: model, band, S1 reason by category, elapsed, % routed
  per session; never the request text; tokens per routed conversation since the work split, `not recorded` before), both behind the owner token and both read by
  `dashboard.html` (`GET /dashboard`). `dashboard_auth.py` is the dashboard's password login (CLI `set-password` /
  `clear-password` / `status` / `logout-all`; sessions open only the read views and `local:switch` through
  `Handler._owner_or_session`, never the model endpoints; README "Dashboard password").
  `quota_move.py` is the one bounded re-route of a turn the vendor refused: a used-up quota (marked, the lane kept out,
  history preserved) and, since 2026-12-03, a tool-less one-shot Codex rate-limited (429), had no capacity for or left
  silent for `codex_bridge.CHECK_STALL_S` (a safety check) or `ONE_SHOT_STALL_S` (any other) (`bridge.ThrottledTurn`: served once elsewhere in the same S1 band, the
  model excluded, nothing marked); `cooldown.py` then keeps new routing off that model for 60-600 s (a stall cools it
  too, first window 60 s; a 429 or capacity error 120 s) through `routing._choose`'s soft avoidance (never a pin,
  never the usage cache), then lets one probe at a time back until a clean turn; docs/CODEX-BURST-LIMIT.md.
  A backend that fails to START by an outage (`bridge.BackendUnavailable`: timeout, crash, internal error; never a login,
  isolation or launch refusal) is replaced once by another lane in `server._open_conversation`, and its whole lane cools
  (`cooldown.LANE`); a pin or a rebuild is not moved (a rebuilt conversation keeps the route its history ran on and
  answers 502) (#198, `tests/test_start_failover.py`). One `server.AttemptBudget` per client request spans the start
  failover, the quota/burst/safety-filter move and a child side query's fallback: after a start outage the lane moved
  to is the last (its 429, content filter, login or isolation refusal is the answer). A start-up is bounded as a whole
  (`timeouts.START_TOTAL_S`; a movable one-shot's first start `timeouts.first_start_s` of its client's wait,
  `codex_bridge.start_limit`); the retry keeps off the failed service's other accounts while another service
  qualifies (`routing.AVOID_LANE_KEY`); a lane's probe is held by its start-up (`cooldown.starting`, `drop_claims`).
  `provider/safety_filter.py` — #193: structured Codex content-filter errors on permission safety checks trigger one
  unchanged Claude-subscription retry through `quota_move`; a bounded six-hour run preference keeps later checks
  on Claude through normal scarcity selection. No verdict cache or permission bypass; metadata-only refusal notes.
  Contract and focused acceptance: `docs/SAFETY-CHECK-FILTER.md`; tests in `tests/test_codex_burst_limit.py`.
  `provider/vendor_lanes_config.py` — fail-closed per-lane auto/pin switches (default off, no CLI probes).
  `provider/vendor_lane.py` — one stateless vendor turn, lazy adapter factory, text-tool corrective retry and cleanup.
- `tables/` — routing table, budgets, generated model scores and tiers (`*.generated.json` are built
  nightly by `tables/benchmarks/build_tiers.py`; do not hand-edit them).
  Generated tables live outside the checkout (#80). `bin/refresh-tiers.sh` (run by `s1/nightly.sh`) writes every file in
  `paths.GENERATED_TABLES` to `paths.generated_dir()`: `$CORTADOS_ROUTER_GENERATED`, else a `$CORTADOS_ROUTER_TABLES` outside
  this checkout, else `~/.cortados/tables`. The router reads a file there when it exists, else the committed copy under
  `tables/` (the seed); a seed whose `generated` stamp is later wins. Reason: the refresh rewrote tracked files on the
  Studio, which stopped `git pull`, and the fleet read tables on no branch; a nightly commit-and-push would need push
  credentials on the S1 host. Update the seed only in a reviewed commit, built with `CORTADOS_ROUTER_GENERATED=$PWD/tables`.
  Tests: `tests/test_generated_tables.py`.
  The Air's nightly refresh is `scripts/band_refresh.py` (installer `scripts/install_band_refresh.sh`): runs from a private
  `git archive` export of the checkout's commit, staged build, checks, replay of recent decisions on copies, a model-quality
  guard on the older scale and a 28-day baseline, atomic publish rechecked around the swap, `rollback`; never restarts the
  provider. One routing decision reads one generation of model scores (`core.one_generation`, pinned by `routing.choose`,
  `execution_routing.select` and `core.resolve`). docs/runbooks/BAND-REFRESH.md; tests `tests/test_band_refresh.py`.
- Ops scripts (dry run unless `--apply`, never run unasked): `scripts/rotate_s1_token.py` (#82, every place the S1 token is
  read; docs/runbooks/S1-TOKEN-ROTATION.md), `scripts/air_housekeeping.py` (#52, log rotation, router.db sync, leftovers
  audit; docs/runbooks/AIR-HOUSEKEEPING.md). `cortados_router/codex_install_check.py` (#53) warns at provider start when the
  Codex CLI or its `codex-code-mode-host` copy drifts (docs/PROVIDER-PLAN.md "Codex CLI reinstall").
- `s1/` — S1 scorer: dataset, labelling, SFT, evaluation, serving, continuous supervisor and nightly pipeline. Operator URL/token locations, safe rotation and stop-flag cutover: [docs/S1-CONTINUOUS-OPERATIONS.md](docs/S1-CONTINUOUS-OPERATIONS.md).
- `integrations/hermes/` — Hermes plugin and patches.
- `tests/` — stdlib unittest suite; `tests/fixtures/` pins the benchmark catalog;
  `tests/integration/` needs pytest + an importable Hermes and is skipped otherwise.

## Commands
- Full suite (run before calling any change done):
  `CORTADOS_HOME=$(mktemp -d) python3 -B scripts/suite_slot.py run -- python3 -B -m unittest discover -s tests -t .`
  `suite_slot.py` (#110) runs one full suite per host: it waits, first come first served, for a kernel lock
  (`python3 -B scripts/suite_slot.py status` shows owner and queue), so run it in the background and never wait with
  `pgrep` loops or lock files of your own. To give up, send TERM to the `suite_slot.py` pid you started. Focused runs
  need no slot. Tests: `tests/test_suite_slot.py`; README "One full suite at a time per host".
  The throwaway home is still the rule (the live `~/.cortados` state). The suite itself forces
  `CORTADOS_SCARCITY_REFRESH=off` and guards `pty.fork` against every vendor CLI (`tests/__init__.py`, #171), so the
  switch is no longer needed for safety; setting it in the shell as well stays recommended (it also covers ad-hoc
  scripts run next to the suite). The suite isolates machine-local tables/config itself in `tests/__init__.py` (#88),
  so routing tests give a true result on a configured host (config-specific tests supply temporary fixtures).
  Baseline 2026-12-01 on the Air, system Python 3.9.6, #88: 5508 run, OK, 19 skipped (7 integration modules,
  4 missing Node, 5 opt-in real Stack, 1 missing hashlib.scrypt, 2 installed-Claude checks with vendor binaries
  excluded from PATH). The README's "155 / 1 failing" is stale.
- Provider tests alone (fakes only; no vendor CLI is opened):
  `python3 -B -m unittest tests.test_provider tests.test_provider_codex tests.test_provider_responses tests.test_provider_routing tests.test_responses_wire`
  Stop a suite only by the pid you started (or your tool's own task stop), never by a command-line pattern (`pkill -f
  "unittest discover"`, `killall`, `kill $(pgrep …)`): a pattern also ends every other session's suite on the host
  (#110, README "Kills are scoped to owned process groups").
- Table check: `python3 -B cortados_router/core.py table` → `table v <N> ok`
- Provider endpoint with both backends (every conversation spends subscription quota: start it only when asked):
  `CORTADOS_PROVIDER_TOKEN=<token> python3 -B -m cortados_router.provider.server [--port 8432] [--claude-bin claude] [--codex-bin codex] [--codex-home <dir>] [--fixed-model <claude model>]`
  Env equivalents: `CORTADOS_PROVIDER_CLAUDE_BIN`, `CORTADOS_PROVIDER_CODEX_BIN` (not scarcity's `CORTADOS_CODEX_BIN`,
  which is the ChatGPT.app copy for the `/status` probe), `CORTADOS_PROVIDER_CODEX_HOME` (a dedicated, logged-in
  `CODEX_HOME` for the Codex backend; unset, the backend runs on `~/.codex`, whose AGENTS.md and skills reach the
  thread), `CORTADOS_PROVIDER_FIXED_MODEL` (no routing). Clients: Claude Code on `/v1/messages`
  (`ANTHROPIC_BASE_URL=http://127.0.0.1:8432 ANTHROPIC_AUTH_TOKEN=<token> claude --model cortados`), Codex on
  `/v1/responses` with the provider config in `docs/PROVIDER-PLAN.md` (P2 status); this repo never writes `~/.codex`.
- Real decision (shadow only, changes nothing): always set a throwaway home and turn the usage refresh off —
  `CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B cortados_router/core.py decide "<request>"`
  The throwaway home protects the live state; the switch protects the subscriptions, because a fresh home is
  always "due" for a usage sample and that sample opens the vendor CLIs.

## Rules specific to this repo
- Never run against the real `~/.cortados` state in tests or verification; use `CORTADOS_HOME=$(mktemp -d)`.
  Reason: `router.db`, `scarcity.json` and `unit-cost.json` there are the live fleet's learned state.
- `scarcity.py` with no arguments opens the claude / codex / cursor-agent / agy CLIs in a PTY. Do not
  run it unasked; it touches the user's real subscriptions.
- The hard rules in `core.resolve` (outward floors blast radius, degraded scorer never defaults to
  Claude) are invariants. Changing one is an `[ESCALATE]`, not a refactor.
- Stdlib only for the router package and standalone suite; adding a dependency is an `[ESCALATE]`.

## Verification
After the suite passes, follow `.claude/skills/verify-router/SKILL.md` and paste its evidence block
into the handback / PR. Codex and Cursor: read that file and follow it the same way.

## Project todos
- The "Live status" section at the top of issue #60 on 4list233/CortadOS-Router is the one todo list. Every item has
  an issue; pause notes and memory link to #60 and hold no lists of their own (reason: separate lists drifted from
  the tracker for five days in November 2026).
- The top-level orchestrator is the only writer of #60. It updates the section when a branch merges, a review lands,
  a decision is made or a session pauses. Delegates and child tasks report back; they do not edit it.
- Everything is tracked in issues (owner 2026-11-28): every action item and every open owner decision has an issue on
  4list233/CortadOS-Router, and an open owner decision carries the label `needs-owner` until Forest decides it.
  #60's "Live status" is the index that links them, not a place for untracked items. A delegate that finds a new
  item or an open decision reports it; the top-level orchestrator files the issue and links it from #60.
- The drift check runs at session start and before any merge:
  `python3 -B scripts/tracker_check.py`
  It is read-only (`gh issue list` / `gh issue view` and local git refs) and reports open issues whose branch is
  already merged, unmerged local branches that no open issue mentions, and the age of the Live status date (warning
  past 2 days). Merged means on GitHub main (#174): a branch is merged when it is an ancestor of the local `main` or
  of `origin/main` when that ref exists (no fetch; a task runner's shared clone never moves its local main). Task-runner
  branches — named `task/t<task id>` or recorded for the clone in the workspace index `<root>/index.jsonl`, any state —
  are exempt from the unmerged-branch finding and shown as a count in the header line, never silently; a missing index
  exempts nothing, a malformed one warns and exempts nothing. Exit 0 clean, 1 drift, 2 the check could not run; a
  failed check is never a clean result. With non-empty `CSTACK_GATE_BRANCH` (#184), finding (b) checks only
  that branch; merged open issues (a) and Live status age (c) remain visible as non-blocking warnings, because
  global drift is not the worker's doing. Empty/unset (including detached HEAD) keeps the global behavior.
  Read/parse failures still exit 2. Bare branch names followed by prose punctuation `, ; . ) :` count as mentions.
  Tests: `tests/test_tracker_check.py` (fakes only, no GitHub call).

## Standards for every task
Owner rule 2026-11-28: every build task follows the owner's engineering standard
(4list233/Ai-Coding-std-workflow: `standards/00-ENGINEERING-STANDARD.md`, `standards/01-QA-GATES.md`) and the
CortadOS Stack lifecycle (4list233/cortados-stack: `cstack/LIFECYCLE.md`). Read them; this section only says what a
delegated build brief must contain, so a child that cannot see the chat still works to them (reason: a brief that
leaves the gates out gets work without them).
- Goal, context (paths, branch, prior decisions; the child sees no chat), scope and difficulty stated plainly, and
  every outward effect (push, post, send, deploy, issue edits) named.
- An acceptance check with a runnable command.
- The standard's gates, named in the brief: spec with that acceptance check → focused tests → the full suite
  (`python3 -B scripts/suite_slot.py run -- python3 -B -m unittest discover -s tests -t .`) → review by a different task than the builder (any model;
  task identity is what must differ, LIFECYCLE.md REVIEW). The builder never approves its own work.
- The task's Stack role (LIFECYCLE.md §2: worker, verifier, reviewer, ...). Once Stack stage 1 (#133) is live, build
  tasks are started with a Stack profile/role through `start_task`; until then the role is stated in the brief.

## Delegating subtasks through the router (route_task)

This repo ships a project MCP server, `cortados-route` (`.mcp.json` launches `cortados_router/subagent_mcp.py`), that
exposes one tool, `route_task`. It hands a single self-contained subtask to the `cortados` provider, which scores it with
S1 and runs it on the cheapest capable model in the pool, then returns the answer as text. The main session keeps its own
model and login; only the delegated subtask is routed.

Prefer `route_task` over a full-model subagent when you want a RESULT for a self-contained piece of work — an analysis, a
draft, a focused reasoning or coding question — and do not need tools run on this machine. Put everything the delegate
needs into the task: it has no access to this conversation, the repo, or your files. For work that must read or edit the
repo, use an ordinary subagent, not `route_task`.

It needs `CORTADOS_PROVIDER_URL` and `CORTADOS_PROVIDER_TOKEN` in the environment and the provider reachable. If the tool
is unconfigured or the provider is unreachable it returns a clear error; fall back to an ordinary subagent then.

## Delegating whole tasks from the Claude app
**Owner rule 2026-12-02 (#170): no model pins unless the owner names the model.** Everything else routes by S1
band with scarcity across all vendors. Depth ≥ 1 callers may not set `start_task.orchestrator` or `route_task.model`
except unset/`cortados`; use `review_of`/`exclude_models` for reviewer independence. Requester and host enforce the
deeper depth, with `refused` reason `model_pin_depth`. Child bare Claude ids are band hints, never vendor filters;
side queries retain at least Sonnet's band and a subscription fallback on lane failure. Launcher defaults all use
`cortados`; login-mode children strip them. Explicit depth-0 owner pins use `sub/<model>` and stay pins.
The same server serves `start_task` / `task_status` / `wait_task` / `list_tasks` / `cancel_task`
(`cortados_router/child_tasks.py`): each task runs as a separate headless Claude Code session on the configured
EXECUTION HOST (`cortados_router/exec_hosts.py`; `~/.config/cortados/exec-hosts.json`, the same file on every machine,
each found by `hostnames`; default the Air; `host: "here"` is the machine that got the call, set up with
`scripts/install_exec_host.sh`; a remote host is reached by `ssh` running this module's `--remote` mode there; never a
silent fallback to the requesting machine)
through the provider (every child spends subscription quota). Workspaces (`cortados_router/workspaces.py`): `repo`
[+ `branch`] gives a git worktree under `<root>/active/<task_id>`, settled to `archive/` (pushed; HEAD detached so
the branch is free for the next task) or `held/` (unpushed, or a plain folder containing a nested `.git`; keeps its
branch, so a new task on it is refused naming the held path, until a daily cleanup proves it published and unused and
archives it: `_release_held` / `held_in_use`, #100; a pending autostash or stopped operation naming unpushed
commits holds too) when the task ends; commits only `ORIG_HEAD` or the worktree's reflog reach get
`refs/cortados-recovery/<YYYYMMDD>/<task_id>/*` refs in the clone before archiving (a failed write holds; the daily
cleanup deletes them 30 days after creation, owner 2026-11-14; undated older refs are dated on first sight); only
`archive/` is ever cleaned up (3 days),
by the daily cleanup job rather than task startup. `chrome: true` on a `gui` host launches
through `launchctl bootstrap gui/<uid>` and chrome children queue on one lock per host. A routed task with
`connectors` on a `gui` host takes the same LaunchAgent path (MCP OAuth tokens live in the login Keychain) but stays
routed, without the chrome lock; its plist holds no env (the runner loads a 0600 `session-runner-env.json` plus the
settings file). Without connectors, or on a non-gui host (with a warning), it is a plain detached spawn. Child traffic carries
`x-cortados-run-id: <task_id>`; lifecycle events go to `$CORTADOS_HOME/child-tasks.jsonl` (tests must use a throwaway
`CORTADOS_HOME`). Registration snippets (desktop app and `claude mcp add -s user`) are in README.md under the same
heading. Tests use a fake claude binary, a fake transport in place of ssh and a fake launchctl
(`tests/test_child_tasks.py`, `tests/test_exec_hosts.py`, `tests/test_workspaces.py`); never launch a real child,
open ssh or call the real launchctl in tests.

Nested tasks (owner 2026-11-25, `docs/NESTED-TASKS.md`): exactly one more layer. Depth 0 main session → depth 1 child
(a SUB-ORCHESTRATOR when started with `start_task(delegate: true)`, main session only) → depth 2 workers, which never
start tasks. `child_tasks.caller_identity()` decides the caller's depth from the host's own record: the `meta.json`
(`depth`, `delegate`) of the nearest child-task runner among the caller's process ancestors (one `ps` table; never an
env var; a claim env without a runner above it is refused; ps failing refuses); `check_depth` refuses a worker's start,
a start from a child without `delegate`, `delegate` from anywhere but depth 0 and `chrome` from a sub-orchestrator, each logged as a
`refused` event (`reason: depth_limit`). A sub-orchestrator gets `SUB_ORCHESTRATOR_DIRECTIVE` and cortados-route
(route_task allowed by the same record), records each child in `<its task dir>/children/` under `children.lock`
(cancel writes the `cancelled` marker under the same lock, then cascades), waits in the FOREGROUND with `wait_command`
(`--timeout 540`, rerun on exit 3), and its runner records every child's state at the end (by explicit id) and applies the owner defaults: unnamed running workers cancelled + outcome `incomplete`, `HANDOFF: <id>` lines exempt; a failed, cancelled or capped sub-orchestrator's workers cancelled. A start re-checks the parent's marker after launching (a cancel whose lock wait timed out). Remote starts send a requester-chosen id (stub `start_unconfirmed` written first; idempotent on the host; never deleted because a start failed: only the host's answer by id settles it, confirmed or `start_failed` (no such id / its tombstone); status and cancel of an unknown id tombstone it); EVERY start on another host (plain too: no older-host
compatibility, fix round 4) needs its `capabilities`, checked before anything is sent and cached per host for 10 min in
the requester's tasks root (`host-capabilities.json`, dropped on any protocol error); the requester holds
`<stub>/start.lock` while its start RPC is in flight and passive reconciliation skips a held one ("start in progress"),
while cancel_task and the cascade always send the cancel to the host by id at once; `<stub>/cancel_pending` (written before
`cancelled`) keeps a cancel until the host acknowledges it by exact id (`cancel_acked`), and status/wait/list and the daily
pass forward it, list_tasks in one `cancel_many` per host under a 20 s listing deadline (fix rounds 5 and 6); a capability
drop writes `host-capabilities.invalid.<hash>` first, never skipped by a busy lock (fix round 6); a
host's structured start refusal (`failure.refused`) settles the stub `start_failed` at once. Tests never use the real
tasks root: `tests/__init__.py` sets a throwaway `CORTADOS_TASKS_DIR` and guards `tasks_dir()` against the real home. `--remote` starts carry
`depth`/`delegate`; the host keeps the deeper depth. Tests: `tests/test_nested_tasks.py` (fake claude playing the
sub-orchestrator and workers under real runners); the suite's ancestry scope is set in `tests/__init__.py`
(`ANCESTRY_SCOPE = "tasks_dir"`, a module attribute on purpose).

Two writers, and a resumed session (#102): `start_task` `files` (absolute paths on the execution host) reserves what a
task will change; an overlap with a live task's reservation there is refused before anything is created (`files.json`
in the task dir, `files.lock`; host capability `files`). After a restart the cortados-route server's MCP `instructions`
send the session to `list_tasks` with `mine: true`: its unfinished tasks and one `watch_command` to run in the
background. Tests: `tests/test_file_reservations.py`.

Being told when a child ends (#87): `start_task` returns `watch_command`, a blocking CLI for this machine
(`python3 -B <repo>/cortados_router/child_tasks.py --watch <task_id> [...] [--timeout S] [--interval S] [--stall S]`).
**After every start_task the orchestrator runs `watch_command` in the background** (a Claude Code session is woken when a
background command exits; `wait_task` is capped at 50 s by the MCP client timeout, and hand-written `ssh air pgrep` loops
cannot tell success from failure). It polls `task_status`'s own path (remote tasks over ssh, never a local guess), prints
one JSON line of metadata per task as it ends and exits 0 all succeeded / 1 any failed, cancelled or stalled (no change
in state, phase, workspace or child output for 30 min; a report, not a cancel) / 2 could not watch (bad id, host never
reachable in 3 tries) / 3 `--timeout`. Tests: `tests/test_task_watch.py` (same fakes; the fixtures are
`tests/test_child_tasks.py`'s `ChildTaskBase`).
