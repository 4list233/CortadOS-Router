> **2026-12-04 #183:** Pro ordinary R0 work moves to Ollama `qwen4-35b-64k:latest` (`qwen4-35b`); sensitive stays installed Heretic `qwen-27b`. Context starts at a provisional 65536, not native 1M or the historical MLX 128k. No published Qwen4 proxy index yet. See [migration spec and exact switch-over/rollback](docs/QWEN4-183.md). Historical MLX instructions below are not the new Pro deployment.

# CortadOS Router

A model router. For every LLM call it decides **which model, on which subscription** should run it — Claude Code, Codex, Cursor, a local model — and sends the call there. The goal is one place that spends the cheapest capable resource for each request across a fleet of machines and subscriptions, instead of every tool reaching for the same frontier model.

It works in three steps:

1. **Score the request.** A small local model, **CortadOS Router S1**, answers 12 typed questions about the request. It never answers the request itself.
2. **Turn the answers into a requirement.** Hard rules and a band table turn the answers into a capability requirement: a required benchmark index for that kind of work, a band (R0–R4), and a sub-agent count.
3. **Pick the cheapest capable route.** Every model reachable through a subscription qualifies if its use-case index clears the requirement. The winner is the cheapest, where cost comes from the model's burn on its quota pool and that pool's live scarcity.

## Provider URL

Keep one provider base URL per machine in `~/.config/cortados/provider-url`
(for example `https://provider.example:8443`). Python clients resolve a non-empty
`CORTADOS_PROVIDER_URL` first, then `CORTADOS_PROVIDER_URL_FILE`, then that default
file. Whitespace and trailing slashes are stripped; missing, unreadable or invalid
selected files fail clearly. Only HTTP(S) URLs with a host are accepted.
Remove old per-client URL overrides to make moving the provider a one-file edit.
The session's `--provider-url` and the Claude mod's explicit `providerUrl` remain
overrides; leave them unset to use the shared file. Restart long-running clients
after editing it. HTTPS uses each client's normal certificate verification.

## Container image spike (stage 1)

`cortados_router/container_images.py` owns the pure pin-table and `cortados.pins`
label contract consumed by stage 2. The [image kit](integrations/container/README.md)
contains the pinned Dockerfile, build/verify commands and synthetic containment spike;
[owner setup](docs/runbooks/CONTAINER-HOST-SETUP.md) and the
[measurement/evidence report](docs/runbooks/CONTAINER-SPIKE-REPORT.md) distinguish
offline checks, the Air pilot's measurements (2026-12-03) and what is still pending. Docker is an owner prerequisite,
not installed by this kit. This stage changes no task launcher: container routing stays
off and the default stays host; no GitHub credentials or `gh` enter an image.

## Stateless vendor lanes

Cursor (`cursor-cli`) **auto is ON on the Air** (owner decision 2026-12-02); Antigravity
(`agy-cli`) auto remains OFF. Missing config still defaults both lanes off.
`~/.config/cortados/vendor-lanes.json` has independent `auto` / `pins` switches. Messages clients can
opt into `sub/cursor:<model>` / `sub/agy:<model>`. Automatic Cursor turns are **tool-light text only**:
no declared tools or tool history; the text bridge must render the entire request within the lane's byte limit
before selection. Non-degraded, low-blast-radius admission still applies. Tool-bearing/media turns compete
among capable lanes instead. Runtime failures reroute once with linked source/serving route notes;
actual execution and tokens belong to the serving row, not the failed Cursor decision.
The 2026-12-02 post-fix live quota check is pending authorized execution, not claimed verified.
agy's zero context ceiling still blocks auto routing. See
[setup, isolation and routing](docs/STATELESS-VENDOR-LANES.md#routing-and-switches).

## Two ways to use it

**As a model provider (the main path).** The router exposes a single model named `cortados` over an HTTP endpoint. Point any coding tool at it; each new conversation is scored once and routed to a model, which it keeps for its follow-up turns, while a standalone tool-less request is routed on its own. The chosen model's text comes back, and its tool calls run in the client (a tool bridge). Claude Code talks to it on `/v1/messages`, Codex on `/v1/responses`. A client can instead pin a model (`sub/<model>`, `api/<model>`; see the table below) and skip S1 entirely. See `docs/PROVIDER-PLAN.md`.

At startup the provider raises its soft `RLIMIT_NOFILE` toward 65536 without exceeding the hard limit or lowering an already higher soft limit (#146). This prevents the Air's 2026-11-24 exhaustion at 256 open files from recurring under concurrent CLI bridges. It logs before/after limits once; failures warn and leave the provider running. Platforms without `resource` (Windows) skip the adjustment.

**Child runs (#170, owner 2026-12-02):** no model pins unless the owner names the model. Bare `claude-…` requests carrying `x-cortados-run-id` (including auto-mode safety classifier side queries) go through S1 with their family's reference band as a floor, with scarcity across all served vendors. Side queries have at least Sonnet's band; if selection or execution fails, the provider buffers the reply and tries the existing Claude-subscription fallback once. Sensitive routing and explicit restricting picks keep their protections. `pin_demoted: <model>` is recorded in the route's hard rules and logs. Explicit `sub/`, `api/` and vendor pins are unchanged.

**Without a run id, the original #162 rule remains:** Claude Code's auto-mode safety classifier (a tool-less request naming a bare Claude model, `claude-sonnet-5` by default) is a side query, not routed work: a tool-less request naming a bare `claude-…` id is served as a subscription pin on that model on claude-cli, else on `claude-sonnet-5`, then `claude-opus-5-5` (accounts, capacity, fit, exclusions and the routes row as any `sub/` pin), never S1, the API credit lane, Codex, a local model or Haiku (a request naming a Haiku model starts at `claude-sonnet-5`: the verdict decides whether a command runs unattended); a sensitive request or a restricting route pick keeps its own routing. Before this, S1 sent these checks to the cheapest lane, and when that lane failed every Bash call of the child was refused as "claude-sonnet-5 is temporarily unavailable" (#162; `routing.side_query_model`, `routing.choose_side_query`). The detection is deliberately broad: it covers every tool-less request naming a bare Claude id, not only the classifier's, because the wire carries nothing that tells the classifier apart and such a request asked for that Claude model; a client that wants S1 routing names `cortados`.

Claude Code's WebSearch (a request whose only tool is the `web_search_*` server tool) is answered by a separate one-shot `claude -p` whose only tool is WebSearch, on a small Claude model; if that lane fails the model is told the search did not run. This is the one exception to "the headless CLI never runs a tool itself" (`cortados_router/provider/search_lane.py`, `docs/PROVIDER-PLAN.md` "Web search lane").

Two more pieces build on the provider, both delegating work rather than routing a whole session:

- **The `cortados-routed-subagents` Claude Code mod** (`integrations/claude-mod/cortados-routed-subagents/`). In its default **orchestrator mode** it directs the main session to plan and delegate through the cortados-route MCP tools (`start_task` / `route_task`) rather than do substantive work itself, and refuses the main session's own Agent-tool calls (the owner's rule; a routed Agent child dies with the session's hooks). Guidance for every other tool by default; `orchestratorEnforce` makes it a hard allowlist. Agent-tool subagents spawned below the main loop (or with orchestrator mode off) are intercepted and run as a headless `claude` against the provider instead: S1 scores and routes the subagent's model, while its tools still execute on your machine. Built-in tools only (no MCP, no browser); worktree-isolated, remote, forked and named agents pass through unrouted; a routed subagent runs under a 10-minute cap. Each run's real backend model and the lane's remaining window are shown via the run record (below), not just `cortados`.
- **The `cortados-route` MCP tool**, `route_task(task, context?, max_tokens?, model?, local?)` (`cortados_router/subagent_mcp.py`), is text-only delegation: the main session keeps its own model and tools, and hands a self-contained subtask to the provider for S1 to score and route; the answer comes back as text, with no tool access of its own. `model` (optional) pins a model instead of S1: any name `start_task`'s `orchestrator` accepts (`fable`, `opus`, `claude-*`, `gpt-*`, or a friendly name such as `GPT 6.1` or `ollama 27b q3km` — see **Friendly model names**; one validation, `child_tasks.pin_model`), sent as `sub/<id>`; the result's `_meta` carries the requested and the routed model, and the text ends with `[cortados: S1 → <model> · <pct>% left]` (routed) or `[cortados: <model> · <pct>% left]` (pinned): route_task asks the provider to reveal the backend model. `local` (optional, `sensitive` or `prefer`) is sent as the `x-cortados-local` header: the subtask runs on the owner's local sensitive model when it is eligible (no effect outside the machine, the node available) and stays on S1's route otherwise (`docs/LOCAL-RESOURCES.md`, "Sensitive requests"). Token from `CORTADOS_PROVIDER_TOKEN`/`_FILE` or `~/.config/cortados/provider-token` by default. Setup below (Delegating sub-agent work).

**Recommended setup:** pin the main session to a strong model with `claude --model sub/opus` against the provider, and let the routed-subagents mod send its workers through S1 (`model: cortados` in the mod config, the default). S1 only scores a conversation's first message and the route is then fixed for that conversation — good for a worker whose task is stated up front, not for an orchestrating session whose first message ("let's get started") is too thin to score well. Pinning the planner sidesteps that; routing the workers still gets each one the cheapest capable model.

**As a decision library/CLI.** Call `core.decide` to get a routing decision for a request without running anything, for shadow logging or for a host that dispatches calls itself.

A frozen Hermes plugin lives in `integrations/hermes/`; it is kept for reference and is not the active direction.

## How the pieces run (a three-machine example)

The router is built to span machines on a private network (here, Tailscale). A working deployment separates three roles; all three can also run on one machine.

- **The scorer** serves S1. `python3 s1/serve.py` loads the promoted adapter and answers `POST /score`. It binds loopback by default; set `CORTADOS_S1_BIND` to a private-network address (and `CORTADOS_S1_TOKEN`) to let other machines reach it.
- **The provider** hosts the subscription CLIs it drives and exposes the `cortados` endpoint. It scores each conversation by calling the scorer, picks a lane, and drives a headless `claude` or `codex` as the backend. It resolves the scorer's address through `cortados_router.s1_endpoint` (an explicit URL, a named device in an endpoints file, or loopback).
- **The client** is the coding tool. It points `ANTHROPIC_BASE_URL` at the provider and runs `--model cortados`.

No model address is hardcoded. Devices live in `tables/s1-endpoints.json` (git-ignored; copy `tables/s1-endpoints.example.json`), so moving S1 to another machine is a one-line config change.

## Studio capacity controller (experimental; NOT deployed)

`cortados_router/studio_capacity.py` is a stdlib residency controller for a future
Qwen3 8B Q4_K_M Studio deployment. **No routing, local pin admission, S1 job, or
live configuration is changed.** Its status is an advisory ABI for a future
`local_resources` reader; this branch does not connect that reader. Locals remain
pin-only. Do not enable this service until Forest approves deployment.

Policy (binary GiB):
- Load only with no S1 heavy cycle/process and ≥16 GiB estimated reclaimable
  memory continuously for 120 seconds (8 GiB model allowance + 8 GiB safety).
- Unload immediately on an observed training/evaluation process, headroom <8 GiB
  (host/S1 reserve), non-normal kernel memory pressure, or swap ≥4 GiB. The swap
  ceiling tolerates the survey's existing ~1.84 GiB while conservatively shedding
  excess pressure; it is not a measured optimum or a swap-growth detector.
- Poll every 5 seconds. Missing/malformed measurements fail closed and attempt
  unload. Restart or a sampling gap >10 seconds resets the dwell (no proof of
  continuous safety across missing samples). A process lock prevents duplicate
  controllers using the same status path.
- Memory = vm_stat free + inactive + speculative pages × reported page size.
  memory_pressure -Q's percentage is diagnostic, **not** a byte budget.
- Detect actual `nightly.sh` processes through `ps -axo pid=,stat=,command=`,
  conservatively reserving the entire cycle including MLX/Laya preflight;
  also recognize direct MLX LoRA, Laya training and evaluate.py. Stopped
  processes count as busy. The idle overnight.py supervisor does not.
  `s1/overnight.py:status_path` points at historical dashboard events, not a
  trustworthy live heavy-phase lease, so it is deliberately not used.

**Training handshake (lease/ack):** every S1 training/eval step in `s1/nightly.sh`
(MLX LoRA, Laya `train.sh`, `evaluate.py`) runs under
`python -m cortados_router.studio_capacity gate -- <cmd>` (`training_gate()`). It writes an atomic
intent (`$CORTADOS_HOME/studio-gate/intent-<pid>-<nonce>.json`: pid, nonce, 300 s expiry refreshed
every 60 s) and waits up to 30 s for the daemon's `ack-<nonce>.json`. Each daemon tick treats any
live intent (unexpired, pid alive) as training: it sheds, confirms the model absent via `/api/ps`,
then acks; it never loads or renews while an intent is live. Expired/dead-pid intents are deleted.
On timeout the trainer proceeds with a log line if the daemon's status file is stale/missing (daemon
down), or, if the daemon is alive, sends `keep_alive=0` itself and proceeds only after `/api/ps`
confirms the model is gone (else it refuses to start). The intent is removed in `finally`. The
`ps`-based detection stays as a second line of defence. The daemon reads intents from `--gate`
(default `$CORTADOS_HOME/studio-gate`); the trainer reads status from `CORTADOS_STUDIO_STATUS`
(default the template's `~/Library/Application Support/CortadOS/studio-capacity.json`), so both
must agree on `CORTADOS_HOME` on the Studio.

**Remaining deployment blockers:** this branch does not prevent a pinned inference request from reloading an unloaded model.
A future gate must enforce fresh availability, one request at a time, exact
model/context identity and 8K total context. Residency here is verified by exact
Ollama model name, not a model provenance/context smoke test. No production-ready
admission guarantee is claimed.

### Status format (v1)

An atomic mode-0600 JSON file contains `version:1`, Unix `sampled_at` and
`expires_at` (15 seconds after sampling), `model`, `context_tokens:8192`,
`available` (boolean), `model_loaded`, `action` (load/unload/hold), `reason`,
and optional `inputs`/`unload_error`. Inputs contain training/eval flags,
reclaimable/swap bytes and diagnostic pressure percentage. `model_loaded` is
observational; failures may leave actual residency unknown. Consumers must
require version 1, exact model, available=true and
`sampled_at <= now < expires_at`; absent, malformed, future or expired snapshots
are unavailable. Status is local metadata, not an HTTP endpoint. A controller
crash leaves a snapshot to expire, not permission to infer.

### Proposed installation — for Forest to approve later

Nothing below has been executed on the Studio:
1. Review/implement the lease and gate blockers above; profile the idle/training
   peaks. Approve an existing/provenance-checked Q4_K_M 8B runtime named
   `studio-qwen3-8b:latest`; no model is downloaded or created by this daemon.
2. Configure Ollama loopback-only on 127.0.0.1:11434 with
   `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_MAX_LOADED_MODELS=1`. The controller uses
   only loopback /api/ps and /api/generate, disables HTTP proxies, preloads with
   a bounded keep_alive lease of 180 s (renewed only after a fresh safe observation, so a
   dead controller frees RAM within 3 minutes) and num_ctx=8192, and unloads with keep_alive=0
   (also on SIGTERM or a status-write failure). No pull API.
3. Copy `integrations/studio-capacity/com.cortados.studio-capacity.plist.template`
   to a temporary file; replace __HOME__ and __REPO__ with approved absolute
   Studio paths and verify the Python path. Create the status/log parent
   directories privately. Inspect with `plutil -lint` before installation.
4. After explicit approval, copy the rendered file into
   `~/Library/LaunchAgents/com.cortados.studio-capacity.plist`, then
   `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.cortados.studio-capacity.plist`.
   Roll back using `launchctl bootout` with the same domain/file. Bootout alone
   does not prove the model unloaded; confirm release separately before training.

Focused acceptance (all I/O faked; fixtures include a local Mac vm_stat capture):
`python3 -B -m unittest tests.test_studio_capacity`.
Full regression and independent review are not part of this time-boxed build.

## The 12 questions

Six 0–3 rubric scores (anchors in `cortados_router/core.py → ANCHORS`):

| question | 0 | 3 |
|---|---|---|
| `steps` | one action or lookup | a long dependent chain |
| `ambiguity` | the directive fully determines the work | intent must be substantially interpreted |
| `blast_radius` | words only, nothing changes | law, money, production or irreversible effects nearby |
| `context_size` | fits well inside a local window | exceeds a single frontier context |
| `novelty` | matches known patterns | nothing like it recorded |
| `parallelizability` | strictly serial | mostly independent subtasks |

Six more:

| question | type | values |
|---|---|---|
| `outward` | yes/no | does carrying this out send, spend, book, publish, delete or change something outside the machine? |
| `needs_clarification` | yes/no | can it be done without a clarifying answer? |
| `diversity` | yes/no | would two independent attempts by different models materially help? |
| `work_kind` | choice | conversation, capture/log, code, research, writing, planning, ops |
| `urgency` | choice | now, today, overnight |
| `parts` | level 0–4 | independent parts: 1, 2, 3, 4–5, 6+ |

Difficulty is `D = steps + ambiguity + blast_radius + novelty` (0–12).

## How a route is chosen

The hard rules come first and cannot be out-voted (`core.resolve`):

- An outward effect floors `blast_radius` at 3.
- A task can be escalated mid-session, by the agent or by a long trajectory; it then keeps a difficulty floor.
- If S1 is down, the decision is marked degraded. The router then routes by scarcity alone in a fixed fallback band and **never defaults to Claude**.

**Bands** (`tables/routing-table.json`, version 17; the first matching condition wins):

| band | condition | sub-agents |
|---|---|---|
| R0 reflex | `D ≤ 2`, `blast_radius = 0`, `context_size ≤ 1` | 0 |
| R1 light | `D ≤ 5`, `blast_radius ≤ 1`, `context_size ≤ 1`, `parallelizability ≤ 1` | 0 |
| R3 hard | `D ≥ 9` or `blast_radius = 3` | 3–5 + verifier |
| R2 standard | otherwise (`D ≤ 8`, or parallel/large) | 0–3, only when the work decomposes |
| R4 ceiling | never by score | escalation only |

**Required index.** The router interpolates the required index over `D` through knots pinned to reference models (D = 3 / 6 / 9 / 11 / 12), and never below the reference of the band the hard rules chose. Each model has a per-use-case index in `tables/model-scores.generated.json`, built nightly by `tables/benchmarks/build_tiers.py` from public benchmarks (Epoch AI, LiveBench, Aider, SWE-bench, LMArena, Artificial Analysis) weighted by `tables/use-cases.json`, plus a bounded community-sentiment nudge.

**Local models in the table.** A model on the owner's Ollama node has no published scores, so `tables/local-models.json` (`index_proxies`) names its published base model and a deduction, and the builder writes a proxy index (base family index × (1 − deduct), `proxy: true`, with its provenance) to the generated file's separate `local_models` list. Today: `Qwen27b_heretic` as `qwen-27b` (thinking off; Qwen3.8 27B non-reasoning −10 %) and `qwen-27b-think` (thinking on; Qwen3.8 27B reasoning −10 %, only when `max_tokens` ≥ 4096). The provider places a variant wherever it clears S1's required index (never outward, blast-radius-3, R3/R4 or degraded work; not while its node is busy or unavailable); a local lane spends no quota, so it wins where it qualifies. `docs/LOCAL-RESOURCES.md`, "Local models in selection (published proxy index)".

**Which subscription (owner 2026-12-03).** Subscriptions are never compared by % used or raw tokens. Every pool with a qualifying route takes part, in proportion to how many requests like this one it can still afford per hour before its reset:

```
share = cost of the request on the model this pool would run ÷ the pool's size per 1 %
room  = (stop line − used %) ÷ share ÷ hours to reset
```

The size is measured: list-price dollars of the work sent against how far the pool's own meter moved (`unitcost.py` `eq_per_pct`, over spans of readings bounded by resets, so a whole-percent step that shows late still counts against the work before it; Cursor's included month the same way from its routes rows, its plan's $20 standing until it is measured). The cost is the model's price times the tokens a request measurably takes there (`standard_usage.cost_factors`). The stop line is the router's own (99 %, 100 % while a manual reset credit is held); the used % is the reading's plus what the provider's ledger shows sent since it, over the reading's own horizon, so an old or held reading never gains room. When no pool has known room, a pool known to be at its stop line or behind its 5-hour gate never comes back ahead of a qualifying route whose room is unknown; only when every qualifying pool is known exhausted does the old ranking stand, serving to the same stop lines as before. Every decision records the shares, the pools without room and whether each size was learned or is a prior. `selection.standard_usage_split.enabled: false` in `tables/routing-table.json` turns it off at the next decision, without a restart. While it is on, the underuse split, `ceiling_underuse` and the switching margin below do not decide, and `cost` only orders the fallback when no pool can be weighed. The API credit grant is paced, not roomed (owner 2026-12-03: the credit is spent on its planned pace; its room, a $190 grant over weeks, is under 1 % of a subscription week's): with `selection.api_pacing` on it takes the part of the last day's work that absorbs the dollars its plan needs (`standard_usage.paced_share`) while it lags its stop line, the subscriptions sharing the rest by room; on or ahead of its pace, or without pacing or demand data, it takes none, and the decision says why. A grant with a `spend_by` date is also limited where the money is reserved (`api_credits._plan`): per UTC day to what is left under the stop line ÷ the days to that date, and routed work to half of that in any hour. The daily limit holds for explicit `api/` pins too; both end once the date has passed. A conversation that no longer fits moves to another lane.

**Cost.**

```
cost = burn weight + 30 × scarcity − 80 × underuse − capacity credit
```

- **Burn weight** is the model's price divided by the learned size of its quota pool (`unitcost.py`), looked up under the lane's own key (`claude#b:all` for account B). The learned size is a lower bound (only provider-routed tokens are counted), so a lower-bound size never goes below the table's `selection.pool_size_prior_tokens_per_pct` (Codex: 5.63 M tokens per 1 %).
- **Scarcity** compares the share of a plan window already used against the share of its time elapsed, read from each vendor CLI's own `/usage` or `/status` screen through a PTY (`scarcity.py`), so no tokens are spent. A pool on pace to overshoot gets more expensive; a spent pool is skipped.
- **Underuse** (an underused pool only) is the share of the pool expected to be lost at its next reset: what is left, minus the learned recent burn rate (or the window's own pace) times the hours to the reset. When a reset time is unknown it falls back to −scarcity. The same expected loss ranks the underused frontier pools that may take R3 work (`selection.ceiling_underuse`, from D 8).
- **Underuse split (#143).** When the cheapest qualifying route is on a pool expected to lose quota at its reset, every underused pool with a qualifying route takes part, weighted by the quota it is expected to lose (expected loss % × its size in tokens), and one is picked by a hash of the conversation id (`core.split_pick`): the same conversation always lands on the same pool, and the pools share the work instead of the largest credit taking all of it. The underused frontier pools share hard work the same way. A route the host's admission check refuses (the client floor) takes no part; the switching margin does not override a split.
- **Frontier for hard work (#143).** The R4 and best knots are at D 9 and 10 (S1 never answers above 10). Planning and research at D ≥ 7, and code at D ≥ 9, need a frontier (ceiling) model while one is available (`selection.ceiling_work.require_frontier`). Fable is sized by the window that binds it: it also draws on the all-models week (`selection.pool_size_from_pool`).
- **Switching margin.** When the client's previous route in the same band costs at most `selection.switch_margin_points` (3) more than the cheapest one, it stays, so a 1–3 point swing between readings does not move the client from one model to another. It is held only when it also passes the host's own admission check: under a client floor (`x-cortados-min-left-pct`) a previous route below the floor is not held, and the cheapest eligible route is chosen instead of the request being refused.
- **Band window.** A client may send `x-cortados-band: R2` (or `R1-R2`), or name the model `cortados@R2` (Anthropic wire). S1's band is then clamped into the window, under the hard rules. Precedence is under "Whole session on the router".
- **Batch hint.** A client may send `x-cortados-workload: batch` (both wires). The band is then capped at R1 and the call runs as background work. The cap applies to the requirement too: the difficulty is counted as at most 5 (the most R1 admits), so the required index is R1's and the frontier rules (planning/research at the R4 reference, the underused-frontier rule) do not fire. A trusted minimum band above R1 undoes the cap. An outward or blast-radius-3 request keeps R3, and a degraded scorer still never defaults to Claude. Unknown values are ignored and logged; the hint is recorded in the route row's `workload` column.

**Final gates:** context fit is hard; a vendor's models come from that vendor's own subscription first; sessions stay on their model while it stays near the cheapest choice; agent-facing turns never fall below a minimum general index. `docs/ROUTER-DESIGN.md` is the full design log.

Local hardware can be metered as a resource pool: copy `tables/resources.example.json` to `tables/resources.json` (git-ignored; the Studio, the RTX 3060 PC, the Air and the Pro) and point `CORTADOS_LOCAL_RESOURCES_CONFIG` at it. See `docs/LOCAL-RESOURCES.md`.

## CortadOS Router S1

S1 is a LoRA adapter on `Qwen3-4B-Instruct-2507` (MLX, 4-bit). Its completion is twelve `question=digit` lines, one single-digit token each, so the router reads a probability per allowed answer and type errors are impossible by construction. When a difficulty feature's top probability is below 0.75 the router takes the higher of its two likeliest levels; the `outward` question is called at a stricter 0.25.

The pipeline is in `s1/`, run nightly by `s1/nightly.sh` (or back to back by `s1/overnight.py --continuous`; see `docs/ROUTER-DESIGN.md` §4d.1):

| step | file | what it does |
|---|---|---|
| collect | `dataset.py` | gathers routed requests from the local `router.db` and any in `CORTADOS_ROUTER_DB_EXTRA` (e.g. rsynced from the provider host); a request's train/holdout split is fixed by its id |
| label | `label.py` | teacher labels via a stateless CLI, k = 3 soft samples; train split by Sonnet, holdout by a stronger Opus |
| build | `build_sft.py` | builds the SFT set, oversampling rare bands |
| train | `mlx_lm lora` | warm-starts from the promoted adapter, through a run-owned copy; a symlinked or hard-linked adapter file fails the night before the trainer writes (guards against accidental aliasing, not a same-user adversary, which could change the promoted adapter directly) |
| grade | `evaluate.py` | grades on the held-out split: band accuracy, under/over-routing, outward recall, ECE, Brier |
| promote | `nightly.sh` | promotes only with no regression where mistakes are expensive — under-routing and outward recall never regress, band accuracy holds within noise — measured against the incumbent re-graded on the same rows |

An **outcome loop** (`s1/outcome/`) adds a second signal beyond teacher agreement: real routed tasks are run and judged by a frontier model (Fable 5.1), feeding the training set so S1 is graded on outcomes, not only on agreeing with teachers.

`s1/serve.py` serves the promoted adapter at `POST <bind>:8431/score`, and its own timing of recent requests at `GET /latency` (a full queue counts as `busy`; a job the worker drops and a handler timeout as `timeout`). One worker scores at a time. With `CORTADOS_S1_PREFIX_CACHE=on` (default off, owner 2026-11-23) the system prompt's processed state (its KV cache) is computed once per loaded model, and every request runs on its own copy (`student.PrefixCache`); off, every request is one full pass. Cached answers equal an uncached prefill split at the same point exactly, but a split prefill differs from one full pass by about one bf16 step in the logits, which flips near-tie answers (28 of 200 synthetic requests on the Studio, 2026-11-22), so enabling it is the owner's call (`docs/runbooks/s1-speed-deploy.md`). Admission answers `503 {"busy": true}` only when the bounded queue (`CORTADOS_S1_MAX_PENDING`, 32) is actually full. At dequeue the worker answers busy instead of scoring when the caller's deadline (its `X-Request-Timeout-S`) has passed, or when the remaining time is shorter than the expected service time while other jobs wait behind it. With nothing waiting it always scores the job, so a stale slow estimate cannot lock scoring out. The expected service time is the mean of the last `CORTADOS_S1_SERVICE_WINDOW` (20) scores no older than `CORTADOS_S1_SERVICE_MAX_AGE_S` (300 s), never below `CORTADOS_S1_SERVICE_FLOOR_S` (0.3 s), and a model load resets it. Each request writes one metadata-only line (`s1-request ts= outcome= code= queue_wait_ms= service_ms= depth= bytes= tokens= prefix_tokens= expected_ms= prefix_slots= prefix_mb= peak_rss_mb=`, never request text) to `CORTADOS_S1_REQUEST_LOG`. Unset, that is `s1-requests.log` beside the scorer's stdout log file. The file rotates at 5 MB and keeps 3 backups. An earlier prefix cache grew memory ~50 MB per call for a reason never established, so the cache's size and the peak RSS are on every line, and `s1/check_prefix_cache.py` (opt-in, needs MLX) checks RSS growth, cached answers against the split-prefill reference (exact) and against a full pass (reported) over 200 scores before a deploy (`docs/runbooks/s1-speed-deploy.md`). The router retries S1 only when it was never reached (connection refused or reset). A timeout or a busy answer degrades at once (owner 2026-11-22), and degraded never defaults to Claude. In continuous mode the supervisor's **latency guard** (#116, `s1/overnight.py`) reads those timings and pauses training and labelling (every process group in the cycle's tree, the studio gate's trainer included) while routed scoring is more than 1 s above its baseline at p50 or p90, or any call timed out or was refused busy; it resumes after three good readings. Still over budget after the longest pause (30 min) in a cycle that may train, it stops training for the day (the trainer saves its checkpoint; a trainer whose studio gate crashed is TERMed, then KILLed, by the guard itself): training waits 1 h when the stop came inside the training window, else until the next window start (midnight without a valid window), while labelling-only cycles keep running under the same guard. Its state is in the live view's `s1.guard` (see `docs/ROUTER-DESIGN.md` §4d.1). The ground truth is always an external frontier teacher and real outcomes, never S1's own output, so the loop does not self-reinforce.

**Not published:** model weights, adapters, training data and teacher labels — built from private conversations. `.gitignore` keeps `s1/data`, `s1/runs`, `s1/current.json` and `tables/s1-endpoints.json` out of the tree.

## Layout

```
cortados_router/           the router: core (scoring client, rules, resolve, logging), scarcity, unitcost,
                           transport, images, reviews, resources (the pool snapshot), execution_routing / cron_routing, task_context,
                           s1_endpoint (where the scorer lives, config-driven), compat, paths
cortados_router/provider/  the `cortados` endpoint: server (HTTP + conversation registry + wire seam),
                           anthropic_wire (/v1/messages) and responses_wire (/v1/responses), routing (lane choice),
                           bridge (headless Claude) and codex_bridge (codex app-server) with codex_isolation,
                           mcp_shim (serves the client's tools to the backend)
s1/                        CortadOS Router S1: dataset, label, build_sft, evaluate, serve, student, outcome/, nightly
tables/                    routing table, budgets, use cases, generated scores, benchmarks/, community/, inventory/,
                           s1-endpoints.example.json, resources.example.json, local-models.json
integrations/hermes/       the frozen Hermes plugin (reference only)
integrations/claude-mod/   cortados-routed-subagents: orchestrator directive + gate (delegate via cortados-route, Agent refused at top level), routes lower Agent-tool subagents through the provider; cortados-pulse:
                           a Claude Code pane that shows the resource pool beside the chat
tests/                     stdlib unittest suite; tests/integration needs a Hermes host and skips without it
```

## Quickstart

```bash
# tests and table (stdlib only, no network, no CLIs opened); one full suite at a time per host (#110)
python3 -B scripts/suite_slot.py run -- python3 -B -m unittest discover -s tests -t .
python3 -B cortados_router/core.py table                 # -> table v 17 ok

# a routing decision, changing nothing (needs S1 reachable; the switches protect live state + subscriptions)
CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B cortados_router/core.py decide "rename the variable in utils.py"
```

**Serve S1** (on the scorer machine):

```bash
# loopback only
python3 -B s1/serve.py
# reachable by other machines on a private network, with a token
CORTADOS_S1_BIND=<private-ip> CORTADOS_S1_TOKEN=<token> python3 -B s1/serve.py
```

**Run the provider** (on the machine hosting the CLIs):

```bash
CORTADOS_PROVIDER_TOKEN=<token> \
CORTADOS_S1_URL=http://<scorer-ip>:8431 CORTADOS_S1_TOKEN=<s1-token> \
  python3 -B -m cortados_router.provider.server \
    --host <private-ip> --port 8432 \
    --claude-bin /path/to/claude --codex-bin /path/to/codex
```

The backend CLIs the provider starts (headless `claude`, `codex app-server`, the search lane's `claude -p`) do not inherit its environment: they get an explicit allowlist (`cortados_router/provider/child_env.py`, #106) of `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `TMPDIR`, `LANG`, `LC_*`, `TZ`, the proxy variables (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY`, both cases), the CA bundle variables and `__CF_USER_TEXT_ENCODING`, plus `CODEX_HOME` / `CODEX_CA_CERTIFICATE` for Codex and `CLAUDE_CONFIG_DIR` / `CLAUDE_CODE_OAUTH_TOKEN` for Claude. The provider token, `GITHUB_TOKEN`, `AWS_*`, `SSH_AUTH_SOCK` and every API key stay in the provider. The MCP shim that serves the client's tools to the headless Claude CLI does not get the provider token either: each bridged session mints its own random credential, written to its `mcp.json`, that opens only `POST /bridge/call` for that session (every other endpoint answers 401) and is revoked when the session ends or is retired. One accepted exception: a proxy URL with credentials (`http://user:pass@proxy:3128`) passes to the backends unchanged, since those are proxy credentials the owner configured for them. To pass another variable, add it with its reason to `BASE_ENV` or `BACKEND_ENV` in that file and restart the provider (`docs/PROVIDER-PLAN.md`, "Backend environment allowlist").

`--agy-bin /absolute/path/to/agy` (or `CORTADOS_AGY_BIN`) lets the quota sampler read the Antigravity lane's `/usage`; unset, that lane is "not configured" and agy is never opened. The lane is quota-only and not routed (ceiling 0); agy runs on its own allowlisted environment and refuses a `GEMINI_*` / `GOOGLE_*` / `AGY_*` variable in `~/.cortados/env` (`docs/AGY-LANE.md`, #144).

`CORTADOS_S1_URL` names the scorer; without it (and without a configured endpoints file that selects a remote device) the provider looks for S1 on loopback and routes degraded. On one machine, drop both `CORTADOS_S1_*` and S1 is found on loopback.

**Point a client at it:**

```bash
ANTHROPIC_BASE_URL=http://<provider-ip>:8432 ANTHROPIC_AUTH_TOKEN=<token> claude --model cortados
```

Codex as a client uses `/v1/responses`; its provider config is in `docs/PROVIDER-PLAN.md`.

**Pin a model instead of routing.** The model name picks the path:

| `--model` | runs on | S1 |
|---|---|---|
| `cortados` | the cheapest capable route S1 and the tables pick, fixed for the conversation | scores the first user message |
| `sub/<claude-model>` (or `sub/opus`, `sub/sonnet`, `sub/haiku`, `sub/fable`; bare `sub` = Opus) | that model on a Claude **subscription** account: the least-scarce configured account whose quota is not spent | skipped |
| `sub/<codex-model>` (e.g. `sub/gpt-6.1-sol`; any model the tables serve on codex-cli) | that model on the Codex backend (`codex app-server`, the least-scarce configured Codex account, else the provider's one Codex login), if its lane has capacity | skipped |
| `sub/<friendly name>` (e.g. `sub/gpt-6.1`, `sub/sonnet-5`, `sub/ollama-27b-q3km`; spaces or dashes) | the one pool model whose name carries every word (see **Friendly model names**); an ambiguous name is refused with its candidates, never guessed | skipped |
| `api/<claude-model>` (bare `api` = Opus) | that model on the Anthropic **API credit** lane (promotional credit only, see **API credit lane**) | skipped |

A `sub/` pin still writes a `routes` row (engine `pin`), so a pinned planner's usage is on record next to the routed workers'. Use it for an orchestrating main session whose first message is too thin to score well, with the routed-subagents mod sending the workers through S1. `GET /v1/models` lists `cortados` and every pinnable model as `sub/<id>` (display name e.g. `GPT-6.1 Sol · CortadOS`), derived from the tables, so a model picker can choose the orchestrator. When every Claude subscription account is spent the pin is refused with a pointer to the `api/` pin; it never falls over to API credit on its own.

**Friendly model names.** A pin may name its model in plain words instead of the exact id: `GPT 6.1`, `Sonnet 5`, `Opus 5.5`, `haiku 4.5`, `ollama 27b q3km`. One resolver, `routing.resolve_pin`, reads every pinned name: exact first (a served id, with or without its release date; a `sub/` alias; a local alias or tag), then friendly — the name is split into words on spaces, dashes, underscores, colons and slashes (never on `.`, so `6.1` is one word and a dashed Claude version such as `5-1` reads as `5.1`), and it means the single pool model (served Claude and Codex models plus the local pins) whose id, alias or display name carries every word; `ollama`/`local`, `claude`/`anthropic` and `codex`/`openai` only narrow the lane. A name that fits several models is refused with the candidates (`sub/gpt-6` → `gpt-6-astra, gpt-6-luna, gpt-6-sol`) and one that fits none with the pinnable list; nothing is guessed. Only the **model field** is read: prompt text is never searched, so "compare GPT 6.1 with Sonnet" in a request pins nothing. The same names work wherever a model is named — `route_task`'s `model`, `start_task`'s `orchestrator` (spaces become dashes on the way: `GPT 6.1` travels as `sub/gpt-6.1`), the `/cortados` command's first argument (quote a multi-word name) — and in a subagent prompt through the routed-subagents mod, where the one explicit form is the very first line of the prompt:

```
[cortados: model=GPT 6.1]
```

The mod strips that line, launches the child with `--model sub/gpt-6.1`, and reads no later directives; tags elsewhere (including pasted or fenced content) are left alone. `api/` directives are refused to prevent unexpected API bills. A continuation turn that repeats the friendly pin stays on the model it opened on.

The `sub/` and `api/` pins are for Claude Code clients (`/v1/messages`); Codex clients (`/v1/responses`) use `cortados` (a pin on `/v1/responses` is refused with a 400). The model is fixed per conversation: a continuation that names a different `sub/` model, or pins an S1-routed conversation, is refused with a 409; start a new conversation to switch.

| setting | default | purpose |
|---|---|---|
| `CORTADOS_HOME` | `~/.cortados` | state: `router.db`, `scarcity.json`, `unit-cost.json`, `reviews.db` |
| `CORTADOS_ROUTER_TABLES` | `tables/` | tables directory |
| `CORTADOS_ROUTER_GENERATED` | `~/.cortados/tables` | where the benchmark/tier refresh writes; read before the committed `tables/` seed (AGENTS.md, #80) |
| `CORTADOS_S1_URL` | resolved | the scorer URL; wins over the endpoints file |
| `CORTADOS_S1_ENDPOINT` | — | a device name in `tables/s1-endpoints.json` (`CORTADOS_S1_ENDPOINTS` relocates that file); else its `default`, else loopback `127.0.0.1:8431` |
| `CORTADOS_S1_TOKEN` | unset | bearer sent by clients and required by a token-guarded scorer |
| `CORTADOS_S1_BIND` | `127.0.0.1` | interface `s1/serve.py` listens on |
| `tables/accounts.json` | absent | multiple accounts per vendor (git-ignored; copy `accounts.example.json`). Each Claude account is its own lane/pool metered from its own `CLAUDE_CONFIG_DIR`; routing steers to the account with unused expiring credit, and a `reserve` account is spared while another has room. Codex accounts work the same way, each on its own `CODEX_HOME` (`docs/CODEX-ACCOUNTS.md`) |
| `CORTADOS_ROUTER_DB_EXTRA` | unset | extra `router.db` files to feed S1 training, `os.pathsep`-separated — e.g. one rsynced from the provider host, so the whole fleet's daily usage is labelled, not just this machine's |
| `CORTADOS_PROVIDER_TOKEN` | generated | the `cortados` endpoint's bearer token |
| `CORTADOS_PROVIDER_CLAUDE_BIN` / `CORTADOS_PROVIDER_CODEX_BIN` | `claude` / `codex` | backend CLIs the provider drives |
| `CORTADOS_PROVIDER_CODEX_HOME` | unset | a dedicated logged-in `CODEX_HOME` for the Codex backend and its usage sampler; Codex accounts in `tables/accounts.json` take precedence (`docs/CODEX-ACCOUNTS.md`) |
| `CORTADOS_PROVIDER_FIXED_MODEL` | unset | pin one Claude model, no routing |

Legacy `WANGCAI_*` names still work and log a deprecation warning.

**Independent reviews.** A review should not run on the model that built the work it is reviewing. The routed-subagents mod detects a review by its description/subagent-type (`/review/i`) and sends `x-cortados-exclude-model` naming the main session's model plus the recent routed workers' backend models (up to 3, from the run record below); the provider refuses to route, or pin, that review onto any of them. Limits: it's a keyword heuristic, not a semantic check; excluding a model can route the review to a weaker remaining one if the excluded model was the only one meeting the band's required strength; and `route_task` never sends the header. Full detail in the mod's README (**Independent reviews**).

**Provider headers**, sent by clients that want more than the routed text back:

| header | direction | purpose |
|---|---|---|
| `x-cortados-reveal` | request | ask for the real routed model + the lane's % remaining in the response's `model` field, instead of `cortados` |
| `x-cortados-exclude-model` | request | comma list (≤8) of model ids this conversation must not route or pin to (independent reviews) |
| `x-cortados-avoid-model` | request | the soft form (#95, sent by `start_task(review_of / exclude_models)` children): comma list (≤8) left out while another route clears the band, else taken and recorded as `exclude_relaxed`; a `sub/` pin on one is refused, and so is a vendor pin (`sub/cursor:<id>`, `sub/agy:<id>`) whose lane would serve one |
| `x-cortados-run-id` | request | tag this request as part of a client-tracked run (`[A-Za-z0-9_-]{8,64}`), so later requests and `GET /v1/cortados/runs/<id>` can learn what it actually ran on |
| `GET /v1/cortados/runs/<id>` | — | returns `{run_id, model, label, provider, models, builder_models}` for a tagged run (404 unknown id, 400 invalid); advisory, since any token holder can write to a run id |

## Whole session on the router (recommended)

```sh
export CORTADOS_PROVIDER_URL=http://<provider-host>:<port>   # token in ~/.config/cortados/provider-token
python3 -m cortados_router.session                           # on a terminal: the route menu first (below)
python3 -m cortados_router.session --route R3:opus+sol       # pick without the menu; --route last, --no-route-prompt
python3 -m cortados_router.session --orchestrator opus       # the older flags: --orchestrator, --orchestrator-band
```

**Route picker (routed main loop).** On a terminal with no route flag, the launcher asks first
(docs/ORCHESTRATOR-ROUTE-PICKER.md §1.2):

```
CortadOS: route for this session's main loop        [Enter = last: R3:claude-opus-5-5+gpt-6.1-sol]
  1 R1   2 R2   3 R3   4 R4   5 local   6 any (S1 routes freely)   7 pin one model
> 3
R3 models (general index ≥ 79.6; state from cached readings, no vendor CLI opened)
  [ ] 1 GPT-6 Astra       codex 71% left   frontier
  [x] 2 Claude Opus 5.5   claude A 62% left · claude B 40% left · API credit $142 left   frontier
  [ ] 3 Claude Fable 5.1  claude A 12% left · claude B spent   frontier
  [x] 4 GPT-6.1 Sol       codex 71% left   short of code
  …
  a = any capable R3 model     b = band only (the R3 window)
  numbers toggle, Enter accepts
```

- The list is the provider's `GET /v1/cortados/route-options?band=R3` (owner token or a dashboard session): every
  served model whose general index clears the band's reference, with each account and lane and its quota left from the
  scarcity cache. It never opens a vendor CLI (`core.lane_health(refresh=False)`; a stale reading shows no number).
  Cursor- and Antigravity-only models are left out and counted. `band=local` lists the local pins with their node's
  state from its gate. The launcher waits 2 s for the list; past that (or on any error) it says so and offers an
  offline menu: the bands, the last pick and typed model names, which the provider checks on the first request.
- What a choice becomes: models → `--model cortados@R3:claude-opus-5-5+gpt-6.1-sol` (scarcity picks among only those
  models, on every account and lane that serves them; a turn none of them can carry escalates, E3, and a selection
  that is all spent is refused, E2); `a` → `cortados@R3:*`; `b` → `cortados@R3` (the band window above); `6` →
  `cortados`; `7` → `sub/<id>`.
- **Local orchestrator** (`5 local`, or `--route local` / `--route local:qwen-27b+qwen-35b`; step 8, owner decision E8):
  the main loop runs on a local model under the `orchestrator` boundary profile, **plan and delegate only**. The menu
  lists the local pins with their node's state; numbers toggle, `a` = any local model (the first available, config
  order). The provider takes the first picked model (in the order typed) whose node answers, lists it, is not busy and
  fits the request; if none can, the request is refused naming each model, its node and why, with the widening line,
  and nothing runs on any other model, local or cloud. Every turn is fenced on both sides: the provider offers the
  model only Read / Glob / Grep / LS / NotebookRead, TodoWrite / ExitPlanMode / AskUserQuestion, the six
  `mcp__cortados-route__*` tools and Bash for start_task's exact `watch_command` alone (this install's interpreter and
  `child_tasks.py`, task ids, `--stall` / `--timeout` / `--interval`; no BashOutput / KillShell), and
  blocks a reply calling anything else (edits, other shell commands, Agent, web, other MCP tools, unknown names); the
  client hook (matcher `*` in a session launched with a local pick) checks every provider-marked call against the same profile. `start_task`
  with `chrome` or `connectors` is refused ([ESCALATE] E13). A turn a sensitivity detector marks (the
  `x-cortados-local: sensitive` flag, a keyword) keeps the local model but loses delegation and the shell (E5). Without
  the hook header the shell is not offered. The launcher prints "local orchestrator: plan and delegate only …" and
  starts Claude Code with only the `cortados-route` MCP server (`--strict-mcp-config`, tool search off, so the
  delegation tools are declared up front); your own `--strict-mcp-config` set is kept. Subagents and child tasks stay
  free-routed (E7). Design and limits: docs/ORCHESTRATOR-ROUTE-PICKER.md §5.
- `--route <pick>` takes the same grammar without `cortados@` (`R3:opus+sol`, `R4:*`, `R3`, `any`, `local[:…]`), `--route last`
  the saved pick. Friendly names become table ids before they reach the wire: the provider's own aliases (`opus`,
  `sonnet`, `haiku`, `fable`), `sol` = `gpt-6.1-sol` (a launcher alias: on the provider `sol` is ambiguous), then the
  words of one served id (`gpt-6.1`). `--route` with `--orchestrator` or `--orchestrator-band` is refused.
- The last interactive pick is kept in `~/.config/cortados/route-pick.json` (0600, in a 0700 directory checked like the
  sessions directory). Enter keeps it; with none saved, Enter is the pinned default below. No menu without a TTY,
  with `--print-env`, `--no-route-prompt`, `--orchestrator` / `--orchestrator-band`, or for a child task.
- At start the launcher prints the route and the exact `/model` lines that widen it
  (`/model cortados@R3:*` or `/model cortados@R3`), a note for a Claude-only pick (no route while S1 is degraded),
  and a warning when the pick names a Haiku model: Claude Code then drives the main loop like a Haiku client (E11).
- The routes row records the pick in its `route_pick` column. The Tasks view labels its rules
  `route pick R3:… (2 models)`, `route pick escalated`, `route pick … overridden` and `route pick local (orchestrator
  profile)` (with `boundary profile orchestrator` or `… orchestrator-sensitive`), showing a label's ids only when
  they are table ids. The live view gives each conversation and the orchestrator tree its `pick` (the session view and
  the pulse pane: `pick_route`, e.g. `R3:…: Claude Opus 5.5 · claude#b`). The Office desk shows it as a badge, and the
  dashboard's Live tab has a Route options card.

What runs where:

- **Main loop (orchestrator):** pinned with `--model sub/claude-fable-5-1` (default). The short names come from the
  provider's own `sub/` alias table (`routing.SUB_ALIASES`): `opus` = `claude-opus-5-5`, `sonnet` = `claude-sonnet-5`,
  `haiku` = `claude-haiku-4-5-20251001`; any other Claude id gets `sub/` prepended. No S1. `--orchestrator cortados` lets S1 route the main loop too.
- **Routed main loop in a band window:** `--orchestrator cortados` routes the main loop through S1 and scarcity (the
  cheapest capable model wins) but only inside a band window, by default exactly **R3**, the band of Opus 5.5 and
  Sol 6.1 (`--orchestrator-band R3`; a range such as `R1-R2` or `R2-R3` also works; `any` turns the window off).
  The band references in `tables/routing-table.json` (`tiering.band_references`) are R3 = Opus 5, Sol 5.6 and Sol 6.1,
  R4 = Fable 5.1 and Astra; the Air's route log records every Opus 5.5, Sol 5.6 and Sol 6.1 route as `band R3`.
  (Until 2026-11-24 the default was R4, wrongly described here as the Opus/Sol band. R4 has no index floor of its own
  in `core.required_index`, so an R4 window let easy turns fall to Haiku 5.5.) A band is a floor, not a model list:
  every turn needs at least R3's reference index for its use case (general 79.6, code 66.2, planning 76.1), and the
  cheapest route that clears it wins (Sol 6.1, Opus 5.5, Sol 5.6, or Sonnet 5.5 through Cursor, by quota). R3 can
  still pick Fable or Astra. The hard rules and the frontier rule (`selection.ceiling_work`: planning and research at
  D ≥ 7, code at D ≥ 9) apply inside the window. That rule keeps only the ceiling models (Opus 5.5, Fable, Astra)
  that are available and pass the host's admission check. An underused frontier pool may take any turn at D ≥ 8
  (`selection.ceiling_underuse`). An R3 window does not lower S1's difficulty, so these rules fire as without a
  window. The window is carried in the main loop's model name, `--model cortados@R3`. Claude Code sends that name only on main-loop requests. Subagents are
  forced to `cortados` and side calls also use `cortados`, so neither is windowed. (Checked with Claude Code 2.1.330
  against a capture server, 2026-11-23: the main loop sent `cortados@R1-R2` and its subagent sent `cortados`.) A header
  in `ANTHROPIC_CUSTOM_HEADERS` would have reached subagents too, so the launcher does not send one.
  Precedence, strongest first:
  1. The hard rules. An outward effect (blast radius 3) keeps R3 over the window's max. A degraded scorer still never
     routes to Claude: the window moves the band, but Claude stays excluded. The sensitive and local rules run after
     the window, unchanged.
  2. A trusted capability floor (for example, vision escalation needs R3) beats the window's max.
  3. The window clamps S1's band. Below the min it is raised, and the band's required index applies. Above the max it
     is lowered, and the difficulty counts as the most that band admits, as with the batch cap.
  4. S1's band.
  The routes row records it: the `band_window` column, plus `band window …` rules. The Tasks view shows them as
  `band window R2`, or `band window R2 overridden` when a hard rule won. Child tasks launch with
  `--orchestrator-band any` and keep free routing. A `sub/` pin ignores the window. Other clients can send the same
  window as the `x-cortados-band` header (both wires; owner token only, like every routing header). An invalid window
  is refused with a 400, on every request, continuations included, before any conversation is looked up. The window
  is part of a conversation's identity: a request is matched to, retried (replayed) from or rebuilt from only a
  conversation opened under the same window (`R2` and `R2-R2` are one window; no window is its own). A request whose
  history belongs to a conversation of another window opens a new conversation under its own window, seeded with the
  history it carries; that other conversation is untouched. Identical requests that open such a conversation at the
  same time open it once: the later one waits for the first and joins it (a stale 409 whose retry is the replay, as
  for a rebuild). A failure belongs to its window too: a conversation of another window never hides it, so a
  failed conversation's retry gets the terminal error, never a fresh backend forked from the other window. This covers a forked subagent (it inherits the main loop's
  history and session id, but sends plain `cortados`: routed in S1's band) and a main loop whose window changed (in
  Claude Code, `/model cortados@R3`): the change simply re-routes from the next turn, at the cost of the backend
  session's prompt cache. No `/clear` is needed. A `sub/` pin is outside windows: a pinned conversation continues
  whatever window a request names, and a pin under a windowed main loop opens its own pinned conversation.
- **Native subagents:** `CLAUDE_CODE_SUBAGENT_MODEL=cortados` (+ `_FORCE`, and the workflow variant), so S1 routes
  each one. They are Claude Code's own subagents, so they keep every tool, MCP included; the provider bridges the tool
  calls back to this Claude Code, which runs them locally. Caveat: what `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` does is
  inferred from the Claude Code binary (it is listed beside `CLAUDE_CODE_SUBAGENT_MODEL`), namely that it overrides a
  model named by an Agent call or agent definition. That is not yet verified; a live end-to-end check will confirm it.
  The provider tests submit `model=cortados` directly, so they cover routing once that model arrives, not that Claude
  Code sends it for every subagent. Until the live check passes, treat "every subagent is routed" as expected, not
  guaranteed.
- **Internal defaults and side calls**: `ANTHROPIC_DEFAULT_OPUS_MODEL`, `ANTHROPIC_DEFAULT_SONNET_MODEL`,
  `ANTHROPIC_DEFAULT_HAIKU_MODEL`, `ANTHROPIC_DEFAULT_FABLE_MODEL`, `ANTHROPIC_SMALL_FAST_MODEL` and
  `CLAUDE_CODE_SUBAGENT_MODEL` are all `cortados`: S1 band, then scarcity across all vendors. Verified names in
  Claude Code 2.1.334. `CLAUDE_CODE_AUTO_MODE_MODEL` is deliberately not set; the provider handles bare classifier
  model ids. Login-mode children strip these overrides and reject settings containing them.
- The provider token is set as both `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_API_KEY`; Bedrock/Vertex/Foundry selectors
  are blanked; `x-cortados-reveal: 1` is sent; `CORTADOS_WHOLE_SESSION=1` is set.
- Claude Code applies a settings file's `env` over the process environment, so a saved `ANTHROPIC_API_KEY` or
  `ANTHROPIC_BASE_URL` in `~/.claude/settings.json` (or a project's) would override the launcher. So every launcher
  variable, token included, is written to a private per-session settings file,
  `~/.config/cortados/sessions/session-<random>.json` (a new 0600 file per launch, so concurrent launches never share
  one; the directory must be 0700 and it and its ancestors must not be symlinks or owned by another user; files
  older than 7 days are pruned at launch), and passed with `--settings <path>`. Args after `--` may not include
  `--settings`, `--setting-sources` or `--model`. That is flag precedence, which beats user, project and local settings; the token is never
  in argv. The same variables stay in the process env. Only managed policy settings outrank flag settings, so if
  `/Library/Application Support/ClaudeCode/managed-settings.json` (or `/etc/claude-code/…`, or a
  `managed-settings.d/*.json` drop-in) sets any of these variables in `env`, the launcher refuses to start.
- The orchestrator directive (`integrations/orchestrator-directive.md`) is appended with `--append-system-prompt`
  (`--no-delegate-directive` skips it). The same settings file turns the routed-subagents plugin off for this session
  (`"enabledPlugins": {"cortados-routed-subagents@cortados-router": false}`) so subagents are not routed twice and the
  directive is not added twice.
- **Delegation gate:** a standalone stdlib PreToolUse command in that settings file allows the main loop
  `--delegate-budget N` direct work calls per user prompt (default **3**; **0** is strict), then denies further
  work and asks it to delegate with `mcp__cortados-route__start_task` / `route_task`. Subagents (hook input contains
  `agent_id`) keep every tool without a budget. The cortados-route tools (`mcp__cortados-route__*`, exact server
  prefix), TodoWrite, Read, Grep, Glob, ToolSearch, Skill, AskUserQuestion, ExitPlanMode and EnterPlanMode are
  unlimited; every other tool, including unknown future tools, Bash, edits, web and MCP, spends the budget.
  Set `CORTADOS_DELEGATE_ALLOW_MCP` to a comma-separated list of **exact** `mcp__...` tool names to exempt owner-approved
  MCP tools (default none; no wildcards). The launcher writes `CORTADOS_DELEGATE_BUDGET` into settings env.
  `--no-gate` disables enforcement independently of `--no-delegate-directive`.
  **Router outage:** once the budget is spent, the gate opens a TCP connection to the provider cortados-route
  delegates through (`CORTADOS_PROVIDER_URL`, else the launcher's `ANTHROPIC_BASE_URL`; 2 s timeout). If it cannot
  connect, the call is allowed and not counted, with a one-line stderr notice to the owner, so the session can do the
  work directly as the owner's rule says; Agent/Task stay refused. With no provider URL in the hook env there is
  nothing to check and the budget holds. If the provider is up but cortados-route is missing, the only override is the
  owner's: relaunch with `--no-gate` or a larger `--delegate-budget` (a switch the model cannot flip).
  The **Agent and Task tools are always denied in the main loop**, budget or not, with a reason naming `start_task`
  and the fallback when cortados-route is not connected (tell the owner in one line, do the work directly): the
  owner's rule (`~/.config/ai-coding/CORTADOS-ORCHESTRATOR.md`) makes cortados-route the only delegation path, and a
  routed Agent child dies with the session's hooks (2026-11-08, six builders aborted). This also covers fork
  subagents, which used to be denied separately (a fork inherits the pinned orchestrator model and history, skips S1
  and collides with the parent's backend conversation, 409).
  Counters live in `~/.config/cortados/gate/` (0700 directory, 0600 files), keyed by a hashed session ID and then
  prompt ID (missing prompt ID uses `none`). Atomic replacements and a shared file lock protect parallel calls;
  counter files older than seven days are pruned. Any internal error **fails open** with one stderr diagnostic:
  a broken gate must never brick a session. This is an orchestration guardrail, not a security sandbox.
- `--print-env` shows the env (token masked) and the `claude` argv without launching. Args after `--` go to `claude`.

Known limits: terminal Claude Code only. Desktop-app-only MCP tools (for example the in-app browser) are not
available. Whether claude.ai connectors load when the session uses a provider token is untested.

## Delegating sub-agent work through the router

Point a whole tool at `cortados` to route everything, or keep your main session on its own model and route only the
sub-tasks it chooses to hand off. The repo ships a project MCP server, `cortados-route` (`.mcp.json`), exposing one tool,
`route_task(task, context?, max_tokens?)`: it sends a self-contained sub-task to the provider, S1 scores it, the cheapest
capable model runs it, and the text comes back. The main session keeps its own model and login.
`route_task` is refused inside a child task: children may not route, as they may not start children (the child's
directive says so too). The one exception is a sub-orchestrator (`start_task` with `delegate: true`, see **Nested
tasks** below), decided by the caller's task record, not by an env var.
The same server also serves `local_switch(state, node?)` (see **Flipping the switch from anywhere**, under Local
models), which is allowed in child tasks.

Set two environment variables and have the provider running:

```bash
export CORTADOS_PROVIDER_URL=http://<provider-ip>:8432
export CORTADOS_PROVIDER_TOKEN=<token>
```

Claude Code reads `.mcp.json` from the repo root and offers to enable the server. Codex keeps MCP servers in its own
global config, so register it once (run from the repo root so the path resolves absolutely):

```bash
codex mcp add cortados-route \
  --env CORTADOS_PROVIDER_URL=$CORTADOS_PROVIDER_URL \
  --env CORTADOS_PROVIDER_TOKEN=$CORTADOS_PROVIDER_TOKEN \
  -- python3 "$PWD/cortados_router/subagent_mcp.py"
```

No address or token is committed; `.mcp.json` reads both from the environment, and a test (`tests/test_mcp_config.py`)
fails if a literal value is ever placed there.

## API credit lane (#114)

**Optional early spend-down (2026-12-02).** Each grant may set `spend_by`, an ISO 8601
timestamp **with offset**, after `granted` and no later than one hour before `expires`.
It changes pacing and expiry preference only; it does not change grant identity, accounting,
expiry admission, reservations, the 95% stop line or the org monthly limit. Without it,
pacing still targets the last counting hour. Multiple counting grants use the earliest target.
After a missed target the pacing window rolls forward one hour (bounded by the real counting
cutoff), so remaining credit stays available and urgently paced until actually exhausted or expired.
Cached readings take effect on the next normal API usage refresh.

For December 2026, the owner keeps the org limit at **$200**: target **$190 monthly
spend**, not all $200 of the grant. Recommended draft: add
`"spend_by": "2026-12-16T20:16:00-05:00"` to **API credit (Ultra) Dec** only.
Do not change the real Dec 30 expiry or the org limit. With about $143 headroom on Dec 2,
roughly 14 days remain: about **$10.21/day ($0.426/hour)** is needed.
The supplied 206 API turns out of ~900/hour establish today's share, **22.9%**, but
not dollars per turn; an exact forecast requires measured settled cost.
At unchanged traffic the required share is `0.426 / (900 × mean_API_turn_USD)`:
47.3% at $0.001/turn, 23.7% at $0.002, 9.5% at $0.005. Only eligible work participates;
these are budget/volume estimates, not a guaranteed routing fraction. The router's actual
underuse split uses needed/(needed+recent burn), then subscription eligibility/proportions.
This recommendation leaves about two weeks to catch up if demand is lower than expected.


A pay-per-use Anthropic API lane that can only ever spend **free promotional credit** and can never cause a bill. It
reuses the earlier `anthropic-api` lane (`cortados_router/api_credits.py` accounting, `provider/anthropic_proxy.py`
executor, `server.Handler._api_turn`), rebuilt on 2026-11-22 around the owner's grants instead of a monthly refill.

**Budget.** The owner lists the Console's grants in `~/.config/cortados/api-credit.json` on the provider's machine
(example: `tables/api-credit.example.json`; never the key): each grant's name, `amount_usd`, `granted` and `expires`
(ISO 8601 with a UTC offset), optionally `remaining_usd` + `remaining_as_of` (what the Console showed left, and when),
plus `org_monthly_limit_usd`. A grant counts from `granted` until one hour before `expires`. Every upstream turn has a
hard 30-minute wall-clock cap (`api_credits.MAX_TURN_S`; `CORTADOS_ANTHROPIC_API_TIMEOUT_S` may only lower it): the proxy
cuts the turn off there whatever the socket does (the wait for the headers, a stalled read, a stream of periodic events),
and a turn is admitted only when its cap ends at least 30 minutes before the earliest counting grant expires, so nothing
admitted under a grant still runs when it expires. A turn cut off at the cap keeps its whole reservation: a closed
connection is no proof the API stopped billing. The request is sent only through the turn's gate (#114 review round 2):
the proxy's own HTTPS transport (`anthropic_proxy._dispatch`, stdlib `http.client` on a socket it owns, certificate and
host verified, no redirect followed) bounds DNS, connect and the TLS handshake by the time left, checks under a lock
right before every write that the gate is open and the deadline has not passed, and at the deadline shuts the gate and
aborts the socket, so a lookup or connect that returns late can never send the request. A turn shut before any request
byte was written settles at zero (it cannot have been billed). The lane connects only directly: with an HTTPS proxy
configured for api.anthropic.com it refuses before sending. An upstream error body is read for at most 64 KiB and never
past the deadline (30 s at most), and its response is always closed; the turn stays a zero-cost rejection. After the last
grant stops counting the lane is off until a new grant is added. Nothing assumes credit refills.

- Grant use U_G = (amount - remaining_usd for grants that state it) + every dollar the ledger committed (spent +
  reserved) from the earliest counting grant's start day (UTC) on. Grant budget G = the counting grants' amounts.
- Month use U_M = the ledger's committed dollars from the previous month's last UTC day on (a turn crossing midnight on
  the 1st). Month budget M = the org monthly limit.
- **Hard stop at 95 %:** a request is admitted only if, with its reservation, U_G <= 0.95 G and U_M <= 0.95 M.
  headroom = min(0.95 G - U_G, 0.95 M - U_M); at headroom <= 0 the lane is off by itself. Alerts at 50 / 80 / 95 % of
  max(U_G / G, U_M / M).
- Worked example (2026-11-22): one grant "API credit (Ultra)" $200, all remaining, expires 2026-12-02 19:00 EST
  (= 2026-12-03 00:00 UTC); org limit $200. G = M = $200, both stop lines $190, headroom $190. The grant stops counting
  2026-12-02 18:00 EST; the expiry preference starts 2026-11-29 19:00 EST. On 2026-12-01 the month resets (U_M from
  2026-11-30 on) but U_G keeps everything spent since 2026-11-22, so the grant's $190 stays the binding line.

**Reconcile (#170).** `python3 -B -m cortados_router.api_credits reconcile` is read-only by default:
per-day spend, reservations with age (legacy day-only records use a conservative lower bound), stale reservations
older than twice the turn cap, config baselines and budget arithmetic. `--release-stale` explicitly releases those
reservations at zero; it is an owner accounting correction, not proof the upstream charged nothing. Every release is
recorded in the ledger's append-only `reconciliations` list. `--console-remaining USD --as-of ISO8601-with-offset`
records an audited Console baseline, only newer than the config baselines, bound to the exact counting grants.
Future timestamps and remaining above those grants' total are refused: correct the grants' `amount_usd` in config
first, from actual Console grant details; an organization balance is not one grant's remaining balance.
A newer config baseline wins. The whole baseline UTC day still counts and monthly use is unchanged.
Add `--dry-run` to preview either mutation without writing anything; `--path` and `--config` support copies
(and `status`). Writes use the same exclusive lock and atomic replacement as reservation/settlement.
Historical spend is never silently repriced: missing usage cannot be reconstructed from dollar totals.

**Money path.** Each turn reserves an UPPER-bound cost before it is sent, under an exclusive `flock` on the ledger
(`$CORTADOS_HOME/api-credit-ledger.json`, one entry per UTC day), checked against everything already spent and reserved,
so concurrent requests (server threads or other processes) can never together pass the stop line; then it settles the
real cost from the response's `usage`: 5m/1h cache writes from `cache_creation` (otherwise request TTL, default 5m),
published model-specific cache-read rates, actual prompt tier (only Haiku 5.5 changes above 100k among supported models;
no blanket >200k premium), fast mode and US inference geography. Reservations remain conservative. Overruns are
recorded, never clamped; unknown costs or turns cut off at their cap settle at the full reservation; API errors at zero; `usage.iterations`, when present, each
priced at its own model, never below the requested one, an unnamed model at the dearest tier, and the larger of their
sum and the top-level usage settled. The bound: every byte of the serialized request is one input token, plus
4,000 template tokens and 1,500 per tool, priced at the 1-hour cache-write rate (2x input); `max_tokens` (128k when
absent) at the output rate; the long-context tier (input x2, output x1.5 above 200k), fast mode (x2), `inference_geo`
(x1.1) priced in; images bounded by their pixel size (width x height / 750 x 1.5 + 200)
read from their header. Refused as unbounded (400, nothing sent): server-executed tools (web search / fetch, code
execution, advisor, MCP toolsets), URL / Files API / PDF sources, unreadable or GIF images, `mcp_servers`, `container`,
`thread`, and any request carrying `fallbacks` (every server-side attempt is billed, each with its own model, `max_tokens`
and speed; non-retryable 400 on a pin, and a routed request carrying it is never moved to the lane). **Fails closed:** a missing or invalid grants file, an unreadable, corrupt or unwritable ledger, a ledger that no
longer holds a counting grant's days, and a second key (`CORTADOS_ANTHROPIC_API_KEY_2`, the old multi-org slots) all
turn the lane off. So does the API rejecting the key: an HTTP 401 for the credit key is never relayed (the client
would take it for its own credential: Claude Code's "Invalid API key", 2026-11-29); the client gets a retryable 503
naming the lane, and the lane is off for 15 minutes in that provider process (`api_credits.KEY_REJECTED_HOLD_S`, by the
key's sha256), so a routed retry goes to another lane; the reason names the key's 8-hex fingerprint only. An
established conversation's retry is moved (`server.Handler._move_off_api`): routed afresh from the history it carries,
the old binding dropped the moment the new conversation is published and the move recorded on the new routes row only
after that drop; a duplicate request arriving in that moment, with or without a conversation identity, is told busy
(529) and its retry finds the move done, never refused terminally (#169).
`python3 -m cortados_router.api_credits status` prints the state (metadata only).

**Where it is used.** An `api/<model>` pin, as before; as a paced scored candidate (below, table v22); and, only while
`selection.api_pacing` is off (table v21 behaviour), while a counting grant expires within `prefer_within_days`
(default 3), S1-routed work that a COST rule moved to a local model (R0 `auto_route` or the published index; never a
sensitive bind, never the client's own `x-cortados-local: prefer`, never a request any sensitivity detector marked) runs
on the API instead (`routing.prefer_api_credit`), on S1's own Claude choice or else the band's Claude model in the
routing table. Such a conversation stays on the API (`server.ApiSession`, relayed per turn like a local one), and EVERY
later turn passes a continuation gate before anything is sent (`routing.api_continuation_admission`): no
`x-cortados-local` header, no sensitivity detector marking it, S1 admitting it under the local gate (no outward effect,
blast radius 0-1, not degraded), the lane on and a grant still inside its preference window. A turn that no longer
qualifies is MOVED to another lane (#179, owner 2026-12-01; the same move an established conversation gets under the
key hold above, `server.Handler._move_off_api`): nothing is sent to the API, the conversation is routed again from the history the
request carries with the API lane kept out of that re-open (`routing.NO_API_LANE_KEY`, honoured by the scored-candidate
path and the expiry preference alike), the old binding is dropped (`moved`) and the new routes row carries a route
note `moved off anthropic-api: this turn no longer qualifies for the API credit lane (<the gate's metadata reason>);
routed again with the conversation's history (was route <old>)` (one line, within `core.ROUTE_NOTE_MAX`, never request
text). A re-open the router refuses keeps the binding for a later retry. Only a client bug stays a terminal 400: a
malformed `x-cortados-local` header (the conversation is untouched for a corrected retry). An `api/<model>` pin is one
stateless turn with no session (`_serve_api_lane`), so no gate and no move apply to it. Before #179 every failed gate
was a terminal 400, which killed a headless child whose S1 went degraded mid-task (t20261201131605-bdd90e1c).

**A scored candidate too (#143, owner 2026-11-23).** Whenever the lane is on (a counting grant, budget left above the
stop line, more than an hour before expiry), `routing.choose` offers its Claude models to `core.resolve` as
`anthropic-api` pairs for a request the lane may take (`routing.api_lane_pairs`): no `x-cortados-local` header, on
`/v1/messages`, every sensitivity detector cleared it, not a pin, and the opening turn's upper-bound cost fits under the
stop line for that model. `core.api_lane_refusal` adds S1's side: never a degraded scorer, an outward effect or a blast
radius above 1 (`selection.api_credit_lane.max_blast_radius`), the same rule every later turn is re-checked with. Its
weight is "free until the grant lapses": the burn of the grant's dollars (stop-line dollars per % at the model's price,
never the weights' normalising reference) times the share of the grant NOT expected to lapse. A conversation it wins is
bound `api_credit_scored`; its later turns pass the same continuation gate without the expiry window. How much it takes
is set by the underuse split below, in proportion to the grant's expected lost dollars (a few % of routed calls on the
audit week).

**Paced to its stop line (table v22, scarcity v2 §9 step 4, owner 2026-11-24).** With `selection.api_pacing.enabled`
the grant is ranked like any other pool, by one standardized percent used against its pace to expiry (`core.api_pace`):
used = dollars spent ÷ the stop line's dollars (the reading's own %, $190 of a $200 grant); the pace it needs is
(100 − used) ÷ hours to its last counting hour; what it absorbs now is its learned recent burn (else its window's pace so
far), the same sources a subscription's forecast uses. The same models in the same bands compete under the same gates
and cost terms; the v21 "free until the grant lapses" weight discount is gone. Its scarcity is its pace to expiry,
−(100 − forecast) ÷ 100, and its share of an underuse split is needed ÷ (needed + actual): lagging its pace it draws more
than half of the conversations it qualifies for, ahead of it none (its forecast reaches the stop line, so it expects to
lose nothing), and the subscriptions share the rest in their own proportions. It takes part while it lags its stop line
at all (a subscription needs `min_loss_pct`; the grant's 100 % already is its 5 % margin). Expiry pressure is the
1 ÷ hours in the needed pace. Past the stop line or its last counting hour it takes nothing. The 3-day expiry preference
(`routing.prefer_api_credit`) is retired while the flag is on; `prefer_within_days` stays a valid config field, unused.
Every money rule above is unchanged. Off: exactly table v21 (`tests/test_api_pacing.py` compares the two decision for
decision). Replay (`scripts/scarcity_v2_replay.py --policy before`, the audit's copy, 11-23 23:40 → 12-02 18:00):
the grant reaches $189.56 against $37.52 with the flag off.

**Key.** `CORTADOS_ANTHROPIC_API_KEY` in the provider's environment, the variable the earlier lane read (on the Air the
provider LaunchAgent loads its environment from `~/.cortados/provider.env`). Never logged, printed or written; `child_env.NEVER_ENV` /
`NEVER_PREFIXES` keep it (and any numbered slot) out of every backend CLI's environment even if an allowlist edit named it.

**Seen in** the live view's `api_credit` section and the dashboard's **API credit** panel and overview tile: on / off and
why, used / left / stop line, the alert level, reservations in flight, the grant's expiry and whether the expiry
preference is active. Not in the per-session view.

**Deploy (owner, not run here):** on the Air, `mkdir -p ~/.config/cortados && cp tables/api-credit.example.json
~/.config/cortados/api-credit.json` (check the grant against the Console); make sure `~/.cortados/provider.env` assigns
`CORTADOS_ANTHROPIC_API_KEY` (and no `_2`); pull and restart the provider; check
`python3 -B -m cortados_router.api_credits status` (with the provider's environment) reads `"on": true` and the dashboard
shows the panel. The old `~/.cortados/api-credit-meter.json` is no longer read.

## Local models (the Pro)

Local chat models run on the Pro only (#75; the Studio runs S1 and no chat models). They are served through the
provider as pins: `claude --model sub/qwen-27b` relays each turn to the Pro's Ollama Messages API. With the node's
`auto_route` set (`{"model": …, "bands": ["R0"]}`; off by default, no default band, never R3/R4), a new S1-routed
conversation in a listed band moves to that model while the Pro is available (AC + switch on + gate up), and keeps
S1's route otherwise (`routing.auto_local`; S1 and `core.resolve` never see a local lane). That manual rule is
superseded by the published proxy index: a model with one (today `Qwen27b_heretic`, as `qwen-27b` and
`qwen-27b-think`) takes a new S1-routed conversation wherever its index clears the required index and the node is
available and not busy (`routing.index_local`; the node's `index_route`, on by default; `max_inflight` turns at once).
With a `sensitive` section,
requests flagged `x-cortados-local: sensitive`, matching the owner's keyword list, or refused by a Claude lane on their
opening turn move to the node's sensitive model in any band, only when S1 says they have no effect outside the machine
(`docs/LOCAL-RESOURCES.md`, "Sensitive requests"), on the published-index variant chosen per request as the index route
chooses it (`routing.choose_variant`: the lighter variant that clears the required index, else the strongest eligible).
Every automatic move (auto route, index route, sensitive) passes one shared gate, `routing.local_admission`. Every
later turn of a conversation an automatic rule bound to a local lane (the index route included) is rescored by S1 first and refused with a terminal 400 when it
may have an outward effect (the latest user words and any new tool results are scored); an explicit `sub/` local pin is
not rescored. Every automatic-local turn also passes the effect boundary (`provider/effect_boundary.py`), whose
profile follows WHY the conversation is local (the route's `bind_reason`, kept on every continuation; owner decision
2026-11-14). **Sensitive routes** (the sensitive flag, `prefer`, the keyword list, the refusal fallback) get no shell
at all: the node is offered Read, Glob, Grep, LS, NotebookRead, Edit, MultiEdit, Write, NotebookEdit, TodoWrite and
ExitPlanMode only. **Cost routes** (R0 `auto_route` and the published-score index route) also keep
Bash, BashOutput, KillShell and KillBash, and every Bash command is checked against a pattern list (git push and git
config/aliases, curl uploads, gh writes, ssh, publish, sendmail, interpreter network one-liners, pipes into a shell,
eval of a substitution, launchctl/crontab, symlinks, writes to hooks and startup files, ...). **That pattern list is
best-effort: it cannot recognise every outward shell command, and Claude Code's own permission prompts are the last
guard for what Bash runs.** On both, Write / Edit / MultiEdit / NotebookEdit must target a path inside the
conversation's project folder (read from the working directory Claude Code names in its system prompt; unknown means
every write is refused), with no `..`, and never `.git/`, CI files, hook managers, `.envrc`, `.claude/`, `.mcp.json`,
`setup.py`/`setup.cfg`, a dotfile at the project root, shell startup files, LaunchAgents, `~/.ssh` or crontab;
`package.json`, `pyproject.toml` and `Makefile` are allowed on cost routes and refused on sensitive ones. WebFetch,
WebSearch, every `mcp__*` tool and any unknown tool are always dropped. A blocked call is refused with a terminal 400
(mid-stream: an `error` event, no tool_use). Pins are relayed untouched (`docs/LOCAL-RESOURCES.md`, "Effect
boundary"). An asleep or busy node fails a pin with a clear 503, never a fallback. Ollama has no auth, so it stays
on localhost and the node runs a token gate (`python3 -m cortados_router.local_gate`) on its Tailscale address. Config schema, gate and launchd template:
`docs/LOCAL-RESOURCES.md` ("Local models").

**MLX backend.** The Pro's gate can front `vllm-mlx` (continuous batching: 87.9 tok/s aggregate at 8 requests against
Ollama's ~27) instead of Ollama, chosen by a config file on the Pro (`~/.config/cortados/local-backend.json`, example
`tables/local-backend.example.json`; no file = Ollama). vllm-mlx speaks the Anthropic Messages API, so the lane relays
as before; the gate maps thinking to `chat_template_kwargs.enable_thinking` and answers `/api/tags` from `/v1/models`.
An activity governor in the gate sets how many requests run at once (owner active 2, idle 8, memory pressure warn 1,
critical 0; never stopping running ones) and reserves each request's KV cache from its tokens (input + max_tokens) in
a byte budget beside the weights; over either is a retryable 529 with Retry-After, a request that could never fit is a
non-retryable 413, and the provider routes new conversations elsewhere while the gate reports no room. Install script: `scripts/install_mlx_backend.sh`.
Switch and rollback: `docs/LOCAL-RESOURCES.md`, "MLX backend (vllm-mlx) and the activity governor".

### Local models on the Pro

The Pro gate admits probes and inference only on **AC power AND with the manual switch ON**.
The switch defaults off: `python3 -B -m cortados_router.local_resources toggle on|off|status`
(run with one of those three states), or from anywhere (below). It uses `$CORTADOS_HOME/local-enabled` (default
`~/.cortados/local-enabled`); status prints the switch, availability, reason and power (`ac`/`battery`/`unknown`).
Unknown/failed `pmset -g ps` readings fail closed. Power is cached for at most 3 seconds;
the switch is checked on every request, including again after body upload. Disabled requests
return 503 without reaching Ollama. Fleet telemetry for node `pro` also includes this policy;
its deployments are unavailable when the policy is disabled or unknown. This does not
start/stop Ollama or unload resident models;
existing in-flight inference is not cancelled. Other fit, busy and exclusion checks still apply.

#### Flipping the switch from anywhere

The switch file lives on the Pro, but it can be flipped from any machine that can reach the provider; every path ends
in the same code on the node (`local_resources.set_local_switch`, the CLI's own), written atomically:

1. **Dashboard** (`GET /dashboard` on the provider, Live tab): the **Local models** card shows each configured node's
   switch, AC/battery, whether local models are allowed and why, the model Ollama has loaded and the node's
   `auto_route`, with an On/Off button. Turning a node off while a model is loaded asks first (the model stays loaded;
   new local requests are refused at once). The card is refreshed every 30 s and right after a switch.
2. **MCP tool** `local_switch(state: "on"|"off"|"status", node?)` on the `cortados-route` server (default node `pro`;
   `status` without a node lists every node). It needs the provider URL and the owner token, like `route_task`, but is
   **not** refused inside a child task: it routes nothing and spends no quota, so a child may be asked to flip it.
3. **Slash command** `/cortados-local on|off|status [node]` in the `cortados-routed-subagents` mod, using the mod's own
   provider URL and token discovery.

Under the hood: the provider's `GET /v1/cortados/local` and `POST /v1/cortados/local/switch` `{"node": "pro", "on":
true|false}` (`provider/local_switch.py`; the owner token, or a dashboard session with the `local:switch` scope, through
`_owner_or_session` like the other dashboard views; the session's POST must also pass the same-origin + CSRF-token
check below, refused before the body is read; a scoped client token gets 403, as no `clients.json` scope covers these
paths, by design; both answers are `Cache-Control: private, no-store`, `Vary: Cookie, Authorization`) ask the node's gate at `GET`/`POST /cortados/local-switch` with the node's gate
token (6 s bound end to end: connect, headers and body share one deadline, so a trickling gate cannot stretch it).
The switch POST's body must carry a content-length (411 without, 400 if not a byte count), is at most 1 KiB (413,
refused unread) and must arrive within 5 s (408; read by `http_body.read_within`, the reader the dashboard login and
the gate share). `local_gate.deadline_call` stays separate: it is the CLIENT side (the provider asking the gate, the
gate asking Ollama) and puts the connect, the request, the response headers and the body under one deadline, which a
server-side body reader cannot. The gate answers that endpoint even while the switch is off or the Pro is on battery; inference keeps
its refusal. Only checked fields come back (switch, allowed, reason, power, training, loaded model names), never the
node's address or token. An asleep node is a 503 "unreachable", an unknown node a 404, a node with no gate configured
a 409, a gate from before this endpoint a 502 saying to restart it.

**Deploy (owner / orchestrator, not a delegate):** on the Pro, pull the branch and restart the gate so it serves the new
endpoint: `launchctl kickstart -k gui/$(id -u)/com.cortados.local-gate`. On the Air, pull and restart the provider
(it serves the endpoints and the new dashboard page). Reload the mod (version 0.3.4) for `/cortados-local`, and restart
Claude Code sessions (or reconnect the `cortados-route` server) for `local_switch`. Until the Pro's gate is restarted,
the provider answers the switch with the 502 above; the CLI on the Pro keeps working throughout.

## Delegating whole tasks from the Claude app

**Container preparation (#138, disabled by default):** `start_task` accepts `isolation: "host"|"container"`.
The offline lifecycle uses `container_runner.py` → `isolation.py` / `container_capacity.py`; both launch kinds share
`task_admission.guard` (example Air 8 / Pro 2 / Studio 1). Explicit containers fail closed, never host fallback.
This is **not live-ready**: network/provider relay, scoped credentials and Linux Stack seams remain blocked/later-stage.
See [container contract and remaining scope](docs/CONTAINER-PER-TASK.md) and
[stage 2 handback](docs/CONTAINER-STAGE2-HANDBACK.md). No live config or isolation default was flipped.

**No model pins unless the owner names the model (#170).** Otherwise S1 chooses the difficulty band and scarcity
chooses across all vendors. `orchestrator` pins are permitted only at depth 0; a sub-orchestrator's workers use
unset/`cortados`. The same restriction applies to `route_task.model`. Use `review_of`/`exclude_models` for reviewer
independence. Both requester and remote host check the deeper depth; a refusal records `model_pin_depth`.

The same `cortados-route` server also hands off WHOLE tasks: each one runs as a separate headless Claude Code session
on the configured EXECUTION HOST (below; by default the always-on Air, whichever machine runs the server), `claude -p`
launched through `cortados_router.session`, so the provider env, the `sub/<model>` pin and S1-routed native subagents
are exactly those of a `cortados` session, with every tool and MCP server Claude Code has there. Only the result comes
back; the calling orchestrator verifies it.

Tools: `start_task(task, repo?, branch?, cwd?, host?, orchestrator?, permission_mode?, allowed_tools?, chrome?, connectors?, local?, delegate?)` returns a `task_id` at once
(`delegate: true`: a sub-orchestrator, see **Nested tasks** below)
(`local: "sensitive"` or `"prefer"`: every request of the child carries `x-cortados-local`, so each runs on the owner's
local sensitive model when eligible; refused with `chrome: true`, whose login mode is not routed; a remote host on an
older checkout that does not confirm it adds a warning to the result; `docs/LOCAL-RESOURCES.md`, "Sensitive requests");
`task_status(task_id)`, `wait_task(task_id, timeout_s≤50)` (50 s default and cap: the Claude desktop app times MCP requests out at 60 s, and the reply, post-wait status work included, lands inside it; `CORTADOS_WAIT_MAX_S` (0-3600 s; a bad value is an error) raises it for clients with a longer timeout; a result with state `running` means call again), `list_tasks(limit?)`, `cancel_task(task_id)`.

- Being woken when a task ends (issue #87): `start_task`'s result carries `watch_command`, the exact shell command for
  the requesting machine (its absolute python and checkout, plus `CORTADOS_TASKS_DIR` / `CORTADOS_EXEC_HOSTS_FILE`
  when set), e.g. `/usr/bin/python3 -B /path/to/cortados_router/child_tasks.py --watch <task_id>`. **The orchestrator
  runs it in the background right after every start_task**: a Claude Code session is woken when a background command
  it started exits, and `wait_task` cannot block past 50 s. `--watch <task_id> [<task_id> ...] [--timeout S]
  [--interval S] [--stall S]` polls each task through the same path `task_status` takes (a remote task is asked on its
  host over ssh; never a local guess), every 30 s by default, and prints one compact JSON line per task as it ends
  (`task_id`, `state`, `host`, `elapsed_s`, `exit_code`, `error`, `workspace` state/path/branch, a warnings count;
  never the result text, the stderr tail or the prompt: `task_status` has those). Exit 0 when every task ended
  `succeeded` — not yet a checked result: read each line's `warnings` count and `workspace` state (`held` means
  unpushed work), or call `task_status`, before trusting it; 1 when any `failed`, `cancelled` or `stalled`; 2 when
  the watch itself could not run (an unknown id, a task whose status was never readable in 3 attempts — a down host
  or a typo fails in about a minute — or an unexpected error, named by type only on stderr); 3 when `--timeout`
  passed with tasks pending (those lines say `"watch": "timeout"`). 2 outranks 3 outranks 1 however the watch ends.
  `--timeout` is checked before every poll and caps a remote poll's ssh timeout, so it is overshot by one short poll
  at most. `stalled` means nothing about a running task changed for 30 minutes (`--stall`): state, phase, workspace
  state and `last_output_at`, the mtime of the child's logs that `task_status` now reports while a task runs (claude
  streams an event per tool call and reply, so a working child writes) — or that its status was readable and then
  was not for that long (a vanished task record or a host that stopped answering counts as unreadable; when every
  failed read in that window was a local error — a corrupt record on this machine, a permission — the line says so,
  `unwatchable`, exit 2: the watcher cannot read it, which says nothing about the task). Thirty minutes is above any
  single tool call seen on a child and far below the child's 3 h cap (6 h for a sub-orchestrator), so a hung child surfaces hours earlier. A task
  with a `phase` (`queued` for the host's Chrome lock) writes nothing while it waits, so it gets a longer window: the
  runner's own 6 h queue cap (`CHROME_QUEUE_MAX_S`: a third chrome task legitimately waits behind two) plus the 30 min
  (`WATCH_QUEUED_STALL_S`), after which a lock that never changed hands is reported as stalled too. Stalled is a
  report, not a cancel: the task keeps running on its host. Several task ids in ONE watch
  (`--watch <id> <id> ...`, one line per task as each ends) cost less than one watch per task: each remote poll is
  one ssh call, and one command wakes the session once per ending either way.

- Execution host (owner decision 2026-11-08, #89/#86; `cortados_router/exec_hosts.py`): `~/.config/cortados/exec-hosts.json`
  (`CORTADOS_EXEC_HOSTS_FILE`; copy `tables/exec-hosts.example.json`, which holds the pro, air and studio entries)
  names the hosts and the `default` new tasks run on; `host` picks another; `CORTADOS_EXEC_HOST` overrides the default.
  **The Air is the default and session powerhouse, including nested workers** (owner 2026-12-02).
  The Studio is reserved for S1 and models: explicit `host: "studio"` is for heavy local-model work only.
  See [host concurrency admission](docs/HOST-TASK-ADMISSION.md) for configured caps (Studio 1, Pro 2, Air 8),
  refusal semantics and the proposed live config change; no config is applied by this repository.
  Every configured host should set a cap. The owner chose Air 8 for its 8 cores after the 2026-12-02
  overload (15 tasks, 13 full suites, killed conversations); full-suite serialization remains #110.
  Without the file start_task refuses: a task never quietly runs on the requesting machine. An entry whose `hostnames`
  include this machine (or that has neither `ssh` nor `hostnames`) is local and the child is spawned as before; an
  entry with no `ssh` whose `hostnames` name another machine (the Pro, read on the Air) is refused; otherwise start_task runs
  `ssh <entry.ssh> <python> <router>/cortados_router/child_tasks.py --remote` (BatchMode, StrictHostKeyChecking=yes,
  10 s connect, 30 s per call) with a JSON request on stdin, and keeps a stub (`<task_id>/remote.json`) so
  `task_status`, `wait_task` (the host waits; one ssh session held open), `list_tasks` (one round trip per host) and
  `cancel_task` (stops the process there) know where to ask. An unreachable host is a clear error naming it. The Air
  needs: this checkout at `router` at the same commit (the protocol version is checked), the hosts file with its own
  entry, `~/.config/cortados/provider-url` or `provider_url` in its entry, `~/.config/cortados/provider-token` (routed
  children authenticate to the provider with it; they need no Keychain), `claude` (its ssh PATH is bare: set `path`).
- Every machine a host (2026-11-13): the hosts file is the SAME on the Pro, the Air and the Studio; each machine finds
  its own entry by `hostnames`. `host: "here"` (or `"local"`) runs the child on the machine whose cortados-route server
  got the call: for a task that needs that machine's signed-in Chrome (Duo/SSO sites), local files, local apps or GPU.
  No entry naming this machine is an error, never another host. The Pro has no `ssh` (nothing ssh-es into the laptop),
  so its tasks are started on the Pro itself with `here`. A local start uses the entry's `claude` when
  `CORTADOS_CHILD_CLAUDE_BIN` is unset. Chrome serves one client at a time per machine: while a `here` chrome task runs,
  the orchestrator does not use Chrome itself. Set a machine up with `scripts/install_exec_host.sh <host> [--root PATH] [--ssh ALIAS]
  [--no-gui] [--dry-run]` run ON it: the root comes from `--root`, then that host's `exec-hosts.json` entry, else
  `~/CortadOS`; it creates `{active,archive,held}` there, installs the daily
  `com.cortados.archive-cleanup` LaunchAgent as the Air has it, checks (read-only) that `claude` is installed and logged
  in and that `provider-url` / `provider-token` exist, and prints the machine's entry; exit 1 lists what is left (TODO
  lines). It never prints the token.
- Workspaces (`cortados_router/workspaces.py`; layout `~/CortadOS/README.md` on the Air): `repo` (a clone URL, or the
  name of a clone already under `<root>/repos/`) [+ `branch`] gives the task a git worktree at `<root>/active/<task_id>`:
  the host clones to `repos/<name>` if needed, fetches, and checks out `branch` (from `origin/<branch>` when it exists,
  else a new branch from the default; refused while another task has it checked out, or while a `held/` worktree
  holds it with unpushed work, the error naming that path) or, with no branch, a new
  `task/<task_id>` from the default branch, so parallel tasks never share a checkout. No repo and no cwd: a plain
  folder there. `cwd`: an existing directory ON THE HOST (not managed; a path that exists only on the requesting machine
  is refused saying so). The runner prepares the workspace before spawning (a clone can take minutes; start_task
  answers at once; a failed clone fails the task with the reason) and, when the child ends (for a CortadOS Stack
  `worker`, after pushing its own branch when the Stack's stop gate recorded `PASS` for the commit the branch is still at:
  docs/STACK.md "Outward effects", #161; `stack_push` in `task_status`), moves the folder to
  `archive/` (every commit on a remote and nothing uncommitted or untracked, or no repository; "every commit" includes
  the worktree-private refs a deletion would remove with it: `refs/worktree/*`, `refs/bisect/*`, `refs/rewritten/*` and
  a stopped operation's `MERGE_HEAD`/`CHERRY_PICK_HEAD`/`REVERT_HEAD`/`REBASE_HEAD`/`BISECT_HEAD`, each reachable
  from a remote-tracking ref; a stopped `merge --autostash` or `rebase --autostash` (either backend) keeps the task's
  changes in an autostash in the worktree's own git dir (`MERGE_AUTOSTASH`, `rebase-merge/autostash`,
  `rebase-apply/autostash`) that is never on a remote, so it always holds, `reason_code` `unpushed_autostash`; ANY
  in-progress git operation holds outright, `unpushed_operation_state`: `rebase-merge/`, `rebase-apply/` (also a
  stopped `git am`), `MERGE_HEAD`, `CHERRY_PICK_HEAD`, `REVERT_HEAD`, `REBASE_HEAD`, `sequencer/`, `BISECT_LOG` (any
  `BISECT_*`) or `NOTES_MERGE_*` in the worktree's own git dir (`AUTO_MERGE` reported with them), in any letter case
  (on macOS's usual case-insensitive filesystem git reads `Rebase-Apply/` as `rebase-apply/`). Their files are never
  parsed and the commits they name are not checked: seven review rounds each found a todo, label, short-id or
  reset/merge form a parser missed, and one (`reset <id>` before a later `label <id>`) archived and then deleted an
  unpublished commit. A task rarely ends mid-operation, a false hold only keeps a folder, a false archive loses work.
  A git dir that cannot be listed, or an `ORIG_HEAD`, reflog or autostash that exists but cannot be read, is not a
  regular file, is malformed (an `ORIG_HEAD` that is not one object id) or is past a size cap holds the folder,
  `unreadable_git_state`; only a missing file counts as absent. `ORIG_HEAD` and the worktree's reflogs do
  not hold, since every reset, amend or rebase writes them; instead, before the folder is archived (and again before
  the cleanup deletes it) every commit only they reach gets a recovery ref in the clone,
  `refs/cortados-recovery/<YYYYMMDD>/<task_id>/orig-head` or `.../reflog-<n>`, dated with the UTC day it was created
  (one per tip; the count is `recovery_refs` in the settle record, `task_status` and the run export, never the
  names); a ref that cannot be written holds the folder, `recovery_refs_failed`. Recovery refs expire 30 days after
  creation (owner, 2026-11-14): see Archive cleanup) or `held/` (anything
  else, or a worktree git cannot assess) with `git worktree move`, and records it in `<root>/index.jsonl` (one line per
  task, rewritten under `index.lock`). Git-ignored files count as unpublished owner data, except regenerable caches
  (`__pycache__`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `*.pyc`) and empty ignored directories; a nested
  `.git` always holds (any case: `.GIT` and `.Git` are `.git` on macOS; a directory or a file). Archiving needs writer
  quiescence: the child's process group gone (or the folder is held), and two clean assessments a pause apart (2 s,
  then 5 s more if needed) bracketed by identical snapshots of the tree (paths, sizes, mtimes, outside the caches) and
  of its own git state (HEAD, worktree-private refs and autostashes, index file, stopped-operation state, `ORIG_HEAD` and
  its reflogs; the clone's shared branches, tags and stash are left
  out: every task's worktree writes them and they survive the deletion, so a sibling task's commit or stash does not
  hold it, #102), compared again under the cleanup lock before the move and
  before HEAD is detached; a change after the move sends it on to `held/` undetached. Every snapshot counts every
  entry it scans, caches included, against its cap (200 000); past it, it holds. The record names the paths that held it (`held_paths`, at most 20) and a path-free
  `reason_code`. A plain folder containing a `.git` entry at any depth is conservatively moved
  to `held/` too (symlinks are never followed). An archived worktree has its HEAD detached at the same commit so its
  branch is free for the next task, at exactly the assessed commit (`detached_at`), re-checked on the remote just
  before (`git update-ref --no-deref HEAD <sha> <sha>` with hooks disabled: no checkout, no file written, refused by
  git if HEAD moved; a commit gone from the remote holds it; a failed detach is recorded as `detach_error` and loses
  nothing); a held one keeps its branch. An archive
  entry from before this that still holds the branch is detached when a new task asks for it, under the archive
  cleanup's lock, only if its tree is clean and its HEAD is the `origin/<branch>` tip fetched just then with an
  explicit all-heads refspec (a failed fetch refuses), and only if `active/`, `archive/` and `held/` are real
  directories and the entry is unchanged between assessment and detach; otherwise the start is refused. The start
  waits at most 60 s (`CLEANUP_LOCK_WAIT_S`) for that lock; past it the start is refused with "archive cleanup is
  running; retry in a minute" and never proceeds without the lock (#93).
  `task_status` shows `workspace` (kind, state, path, reason, reason_code, held_paths, recovery_refs).
- Archive cleanup: `python3 cortados_router/child_tasks.py --cleanup-archive [--root <dir>]` deletes `archive/<task_id>`
  entries whose index record says archived more than 3 days ago, and nothing else: not a name that is not a task id,
  not a symlink (never followed), not a non-directory, not an entry resolving outside `archive/`, not one without an
  archive record, never anything in `held/`, `repos/`, `services/`. Last, it moves a `held/` worktree that now passes
  the whole settle proof, and that no live task or process uses, to `archive/` and frees its branch (#100; `released`). It has per-run deletion and elapsed-time limits;
  reassessed work moved to `held/` and errors consume the same time budget, and the time left in the budget is every
  git call's subprocess timeout, so one hung fetch cannot hold `cleanup.lock` past it (#93). An entry whose
  reassessment times out is left exactly as it is (reported under `timed_out`, counted as kept, retried by the next
  run), never deleted or moved. The cleanup rechecks plain folders for a nested `.git` immediately before deletion,
  and deletes a worktree only after two clean reassessments 2 s apart (`CLEANUP_QUIESCE_S`) bracketed by identical
  snapshots (files and git state), plus one more snapshot; then it renames the entry to
  `archive/.deleting-<task_id>-<nonce>` (a quarantine: a writer reaching it by its old path now fails), re-assesses
  it there in full, and only then deletes it through the descriptor; any change holds it. A writer that recreates
  `archive/<task_id>` meanwhile has its new folder moved to `held/`. A `.deleting-*` left by a crash is re-assessed
  the same way, never deleted by its name. Known limit, accepted by the owner (2026-11-14): the quarantine does not
  exclude a process that already holds a descriptor inside the tree (an open file or directory, a current directory);
  it can still write between the last re-assessment and the deletion, and that write is deleted. No file-system lock
  can exclude a descriptor opened before it; archiving required the task's process group gone three days earlier, and
  an archive is a clean, pushed copy nobody works in.
  Worktree metadata is never pruned globally (#93): `git worktree prune` is never run, every clone has
  `gc.worktreePruneExpire=never`, a deleted worktree's own admin dir is removed alone, every move is followed by
  `git worktree repair` (a failure is recorded as `repair_error`, never rolled back), and each cleanup (and each start
  that finds `cleanup.lock` free) repairs any stale registry entry under `active/`, `archive/` or `held/`: under the
  run's deadline, after the deferred settles, with a per-entry backoff in `index.jsonl` (`repair_failures`,
  `repair_next_at`: 1 h doubling to a week). An admin dir whose backlink names another existing worktree that names it
  back belongs to that worktree: it is never repaired over (reported, `registry_conflict`) and never deleted with
  another entry. With the admin dir kept, commits reachable from a worktree's HEAD or index survive any gc; in a held
  worktree a commit reachable only from reflog entries (committed, then reset away) is lost once git's normal reflog
  expiry drops those entries, which is acceptable: held work's commits are on its HEAD. An archived worktree's such
  commits are kept by its recovery refs (above) before it is ever deleted. Recovery refs expire 30 days after they
  were created (owner, 2026-11-14; `RECOVERY_REF_RETENTION_S`): each cleanup deletes, in every clone, the refs under
  `refs/cortados-recovery/` whose creation day (in the ref's own name, written in the same transaction as the ref, so
  no separate index can disagree with it) ended 30 days ago or more, each with `git update-ref --no-deref -d <ref>
  <old value>` so a ref that moved since it was read is kept (reported as an error); nothing outside that namespace is
  touched. A symbolic ref in the namespace (never made by this module) is never followed, renamed or deleted; it is
  reported as an error for the owner to remove by hand. Known limit: a clone with the reftable ref backend
  (`extensions.refStorage=reftable`) keeps its reflogs where this module cannot read them, so every worktree of such a
  clone is held (`unreadable_git_state`): safe, but noisy.
  An undated ref from the first layout (`refs/cortados-recovery/<task_id>/...`) is renamed to today's date the first
  time a cleanup sees it, so it is kept 30 days from then, never deleted at once. The report carries counts only:
  `recovery_refs_expired`, `recovery_refs_dated`. `settle()`
  moves under `cleanup.lock` (waits at most 60 s; past it the folder stays in `active/` marked `settle_deferred` and
  the next cleanup settles it; `task_status` then reports the index's settled record). A clone whose git config cannot be parsed
  settles its task to `held/` unassessed (`clone_protection_failed`, the reason names the config; owner 2026-12-03, #182). Lock order: clone lock -> `cleanup.lock` -> `index.lock`. `integrations/launchd/com.cortados.archive-cleanup.plist` runs it daily on
  the Air; task startup never runs cleanup, so starting a task is not delayed by cleanup locks or remote fetches.
- `chrome: true` on a `gui` host runs the child as a per-task LaunchAgent in the desktop session
  (`launchctl bootstrap gui/<uid> <task dir>/launchd.plist`, label `com.cortados.task.<task_id>`, booted out when the
  task is final): an ssh session cannot read the login Keychain that holds Claude's login, and Claude in Chrome needs
  the session Chrome runs in. The plist carries only the login-mode allowlisted env (`LOGIN_ENV_ALLOW`); the login
  rules (fail-closed settings check, which the runner repeats on the project files once the workspace exists; unrouted,
  main-subscription lane) are unchanged. Chrome serves one client at a time, so chrome children on a host take
  `<tasks dir>/chrome.lock` one at a time: the others wait (`task_status` phase `queued`, cancellable while waiting,
  given up after 6 h). Chrome on an ssh host without `gui: true` is refused before any round trip.
- A routed (non-chrome) task that names `connectors` on a `gui` host takes the same LaunchAgent path, because Claude
  Code keeps MCP OAuth tokens in the login Keychain too (seen on the Air 2026-11-09: a child spawned from ssh got no
  tools from its connectors and `CREDENTIAL_STORE_UNAVAILABLE`). It stays routed: S1, the provider URL and token from
  the 0600 settings file, the same env as a spawned child; no chrome lock or queue, no login mode. Its plist carries
  no env at all: the runner rebuilds its env from `<task dir>/session-runner-env.json` (0600, without the provider
  token or any variable the settings file sets) plus the settings file, and both are removed when the child exits. On
  a host without `gui: true` such a task spawns as before and its start and status carry a warning that connector
  OAuth may be unavailable. Tasks without connectors always spawn (`launch: "spawn"`).

- `orchestrator`: `cortados` (default, S1 routes every turn) or a pinnable model (`fable`, `opus`, `gpt-6.1-sol`,
  or a friendly name such as `GPT 6.1` or `ollama 27b q3km`, see **Friendly model names**), which pins the child's
  MAIN model; the child's subagents are still routed by S1. A `chrome` (login-mode) child runs unrouted on the
  claude.ai login, so it needs an alias or a full `claude-*` id, not a friendly name.
- `permission_mode`: `auto` (default: a safety classifier approves or denies each action, so a child can run Bash and
  tests unattended), `acceptEdits`, `manual`, `dontAsk`, `plan`. The child also gets `--permission-prompts none`, so
  anything that would prompt is denied. `bypassPermissions` is deliberately not offered for unattended runs; widen
  with `allowed_tools` (e.g. `["Bash(npm test:*)"]`) instead. Leave the mode unset unless there is a reason not to.
  An explicit `acceptEdits`, `manual` or `dontAsk` with no `allowed_tools` is refused at `start_task`, before anything
  starts (#140): such a child could only edit (or read) files, and every WebSearch, WebFetch, Bash or MCP call would be
  denied while the task still ends `succeeded`. Use `auto`, or pre-approve what it needs with `allowed_tools` (e.g.
  `["WebSearch","WebFetch","Bash"]`); `plan` (read-only on purpose) is not refused. Not every model has auto mode: Claude Code 2.1.316
  drops a session on a haiku model other than `claude-haiku-5-5` to `default` at startup ("does not support auto
  mode"), and a child then gets every approval-needing call denied ("no approval surface"). So with the mode unset
  such a model gets `acceptEdits` only when `allowed_tools` are given (start_task and task_status say so in
  `permission_mode_note`); with no `allowed_tools` the task is refused at `start_task` (owner decision 2026-11-23: the
  same dead end #140 refuses), naming the model and the three ways out: pin a model with auto mode (e.g.
  `claude-haiku-5-5`), set `permission_mode` explicitly (`plan` for read-only work), or pass `allowed_tools`. An
  explicit `auto` on such a model is refused at `start_task`.
- What the child really did: the child prints `--output-format stream-json`, and `task_status` reports `tool_uses`
  (counts by tool), `tool_errors`, `files_written` (writes whose tool_result came back without an error, matched by
  tool_use id), `write_attempts_unconfirmed` (failed or never answered, with the outcome), `effective_permission_mode`
  (the mode Claude Code actually ran in) and `permission_denials`, plus `warnings` when a "succeeded" child's result is
  not backed by its actions: every tool call denied (`all N tool calls were denied by the permission mode`, listed
  first), denied tool calls, a mode Claude Code left, confirmed writes outside `cwd`, or write
  attempts that were not confirmed, or no tool call at all (a heuristic: the result's claims are then the model's
  word alone).
- Log redaction: stdout is redacted structurally first: a legacy single JSON record is parsed whole, otherwise each
  stream record (split on "\n" only) is parsed, its strings redacted (JSON held inside a string decoded and redacted
  too) and re-serialized ASCII-only. This fails closed: a record that does not parse, or a string or record too deep
  to decode or walk (~1000 levels), is replaced wholesale by a `[withheld: content could not be safely redacted]`
  placeholder and counted in `redact_unparsed_lines`, never text-redacted. The raw pass (each credential at up to
  eight JSON-escaping depths) then runs over everything as a second layer. If the structural pass itself fails, the
  task fails with `redact_error` (logs withheld) and the raw pass still runs. A `manual` child is reported by Claude
  Code as mode `default`, which is not treated as leaving the requested mode. A string that looks like JSON (an
  object, array or string literal) is decoded recursively, so a chain of quoted strings is unwound; one that does not
  decode is withheld, not text-redacted. Keys get the same treatment, and an object whose key cannot be redacted
  safely, or whose redacted keys collide, is withheld whole. The one exception is the child's free-form final
  `result` text (what `task_status` / `wait_task` return): prose may start with `[`, `{` or `"`, so it gets text
  redaction (every credential at all eight escaping depths) when stdout is rewritten, in `result.json` and in the
  status, and is never reparsed after truncation; it is withheld only if that redaction cannot run.
- Threat model: redaction protects against ACCIDENTAL credential exposure in logs and tool results, at any realistic
  encoding depth, and fails closed on anything it cannot parse. Encodings a child builds on purpose to smuggle out its
  own token are out of scope: the child already holds that token in its environment, and the same OS user can read
  the token file. The real fix for that is per-task scoped tokens, which the provider does not offer yet.
- Relay scratch dir: the provider's headless backend (Claude CLI or Codex) runs in an empty scratch dir, and its CLI
  tells the model so in its own environment block, next to the client's real one. A model that trusted it aimed a
  child's Write at `<scratch>/work/c.txt` (2026-11-02; the file landed on the client machine in a directory nobody
  looks at). The backend's system prompt now says which block to trust, and a bridged tool call whose input names the
  scratch dir is never forwarded: the model gets a tool error and retries with the user's path.
- Relay sandbox: the Codex backend's thread is read-only, and Codex used to say so in a `<permissions instructions>`
  block ("The sandbox only permits reading files"). A gpt-6.1-sol child took that as its own limit and "succeeded"
  with "this session's filesystem is read-only", without calling a tool (2026-11-02). The backend now starts with
  `include_permissions_instructions=false` (checked in the effective config like the other overrides; the sandbox
  itself stays read-only), and the relay note says the tools are the user's, on the user's machine, and that a
  backend sandbox or approval policy does not apply to them.
- Every child gets a fixed CHILD TASK directive (`child_tasks.CHILD_DIRECTIVE`: do the work yourself, do not call
  `start_task`, end with a report) via `--append-system-prompt`, so the orchestrator directive in a shared
  `~/.claude/CLAUDE.md` does not make it delegate again. Children never get the whole-session ORCHESTRATOR directive
  or its delegation gate, whatever `orchestrator` is: a pin only pins the child's main model (its native subagents
  are still S1-routed).
- Deferred tool loading (#117): with tool search on, Claude Code (2.1.325) opens a conversation with only
  `ToolSearch` and a `DeferredToolPlaceholder`, and adds an MCP tool's schema to `tools` only after ToolSearch loads
  it. The provider starts its backend with the opening request's tools and never adds any (Codex takes dynamic tools
  once, on `thread/start`), so a tool loaded later was listed to the model but every call ended in the backend CLI's
  own "No such tool available" (a routed child with `connectors: ["wispr-flow"]`, 2026-11-14). The launcher
  (`session.launcher_env`) therefore sets `ENABLE_TOOL_SEARCH=false`, which puts every MCP tool in the opening
  request, but only where the catalog is bounded: every `start_task` child (hidden `--eager-tools`), and a whole
  session started with `--strict-mcp-config` among its claude args (only the `--mcp-config` servers given load). Any
  other whole session keeps deferred loading: the full catalog (~290k tokens) is over the 200k routes and the 128k
  local lane, and `routing.request_fit` counts the whole request. In such a session, a tool loaded after the first
  request cannot be called. The provider logs that ("the tool set changed mid-conversation … an added tool CANNOT be
  called", tool names shown only as plain identifiers) and tells the backend model once, with the next turn, in a
  fixed note that names no tool, so it can say so instead of retrying. Provider-side tool-set growth is #121.
- Tool-schema budget (#117): the provider refuses any request whose `tools` serialize to more than
  `server.TOOL_SCHEMA_BUDGET_BYTES` (200 KB: 80 KB for the client's built-in tools, measured 70 KB for Claude Code
  2.1.325's 23, plus ≈40k tokens of MCP tools at a conservative 3 bytes a token). The check reads the real request on
  both wires, before any routing or backend start, so it covers a child's connectors, the host MCP servers a child
  without connectors inherits, and whole sessions alike. It applies to every request: a deferred-loading request is
  far below it. The refusal is a 400 (retrying unchanged cannot succeed) naming the largest tool namespaces
  (`mcp__<server>`, sizes in KB) and how to shrink the set: fewer connectors, or `--strict-mcp-config` with an
  `--mcp-config` naming only the servers needed. Any tool name the provider puts in its own text (errors, log lines)
  is shown only if it matches `^[A-Za-z0-9_.:-]{1,128}$`, else as `<invalid name>`.
- `chrome: true` (default false) runs the child in LOGIN MODE (decided 2026-11-03): `claude` directly on the user's
  claude.ai login. Its env is an ALLOWLIST (`LOGIN_ENV_ALLOW`: shell basics, the bookkeeping paths, proxy/CA vars
  with any `user:pass@` proxy URL dropped); `LOGIN_FORBIDDEN_ENV` / `_PREFIXES` can never pass (provider URL and
  token, every `ANTHROPIC_*` / `CLAUDE_CODE_*`, `CLAUDE_CONFIG_DIR`, `SSH_AUTH_SOCK`, `CLAUDECODE`), so the provider
  credential never reaches a session that holds a signed-in browser. Its `--settings` file is secret-free (0600,
  `session-login.json`, removed when the child exits): only the routed-subagents plugin switched off. Refused when a
  managed-policy settings file sets those auth keys or `apiKeyHelper` (managed policy outranks the files below). `mcp__cortados-route` is in `--disallowedTools`. Why: through the provider (token
  or API-key auth) Claude Code 2.1.316 loads no `claude-in-chrome` server; on the login it does. So chrome tasks are
  NOT routed by S1 and spend the main Claude subscription; status shows `lane: "login (unrouted, chrome)"` and the
  model. Model: `cortados` -> `claude-sonnet-5-5`; a `claude-*` or `sub/claude-*` model as given; anything else is
  refused. Refused (fail closed) when `~/.claude/settings.json` or the cwd's `.claude/settings{,.local}.json` sets env
  `ANTHROPIC_API_KEY/AUTH_TOKEN/BASE_URL` or `apiKeyHelper`. `connectors` is refused for chrome tasks (the login loads
  the user's claude.ai connectors itself). Other browser control is blocked with `--disallowedTools` (osascript,
  `open -a`, Playwright, Puppeteer) and the child is told to use only `mcp__claude-in-chrome__*` and to stop and report
  if those tools are missing: a routed child once drove Chrome through osascript and kept stealing focus. Without
  `chrome` the child gets an explicit `--no-chrome` and is routed exactly as before.
  Caveat (verified 2026-11-03): a headless `-p` login child does load the 22 `mcp__claude-in-chrome__*` tools, but its
  calls returned "Browser extension is not connected" while the Claude desktop app held the extension. The child then
  stops and reports; a chrome task works only when no other session holds the extension.
- Connectors (opt-in): claude.ai connectors are disabled in token-auth sessions, so their servers are listed in
  `~/.config/cortados/connectors.mcp.json` (or the file named by `CORTADOS_CONNECTORS_MCP_CONFIG`). A child gets only
  the servers named in `connectors` (default none), written to a private per-task `--mcp-config` file that is removed
  when the child exits. Why: every connected server's tool schemas go up front in every request (a custom provider URL
  gets no client-side tool search). The full set measured ~1.1 MB, about 290k estimated tokens across 495 MCP tools
  (Vercel alone 241), on 2026-11-02. That is over a 200k model's input ceiling, so the provider refused every such
  child with 413, and Claude Code shows a 413 as "Request too large (max 32MB) … images".
  A child with `connectors` also gets `--strict-mcp-config` (#117): only the selected servers load, plus
  `cortados-route` (the execution host's own `subagent_mcp.py` by absolute path, with `CORTADOS_PROVIDER_URL`, the
  token file when one was given, `CORTADOS_CHILD_CLAUDE_BIN` when set and `CORTADOS_CHILD_TASK=1`), so its
  `local_switch` stays available while `start_task` and `route_task` stay refused, as in every child. The execution
  host's other Claude Code MCP servers (user, project, plugin) are NOT available to that child. A child without
  `connectors` keeps the host's servers. Either way the selection's size is checked by the provider's tool-schema budget above on the child's
  first request (a connector's tools cannot be listed at launch: they sit behind OAuth in the execution host's
  Keychain), so `start_task` needs no tool counts; a leftover `"cortadosTools"` key in an entry is ignored and not
  passed to the child.
- Refusals: the provider logs every refusal it answers (JSON errors, SSE error events, the local relay's errors) and,
  for an authenticated request, records it under its `x-cortados-run-id`; an unauthenticated one is logged apart and
  never recorded. Only status, error type and a fixed reason of the provider's own (for a backend failure, its
  allowlisted category) are kept, and the log line names an endpoint id, never the path; backend text stays out of
  both (the full message still goes to the client in the error response).
  `task_status` shows the last one as `provider_refusal` (and a `hint` for a 413).
- A child whose last request failed at the API is `failed`, not `succeeded`, whatever its exit status (#97; seen
  2026-11-10: a Codex turn failed, the provider closed the conversation, and Claude Code printed the error as the
  result text with `is_error: false` and exit 0). The task fails when the result record says `is_error: true`, when
  the first line of its result text is an `API Error: …` or the provider's terminal-conversation refusal
  (`conversation <id> failed at … start a new conversation`) AND the stream shows the child's own last message was
  Claude Code's synthetic error message (`message.model` `<synthetic>`; `activity.last_message_synthetic`), or when
  the provider's run record shows the run's last request refused as terminal and the child's own conversation never
  answered after it. `error` carries the first line of the error (capped); `result` keeps the text; `--watch` exits
  1. The text alone never fails a task: a real answer that begins `API Error: 429 means …` is a success, one that
  merely quotes an API error below its first line too, and a record written by an older runner (no stream evidence)
  keeps its state.
- State: `~/.config/cortados/tasks/<task_id>/` (0700; logs, `result.json`). The token-bearing settings file is deleted
  when the child exits; finished task dirs older than 14 days are pruned on the next `start_task`, once their run
export succeeded (see "Task run export" below). A task record that
  exists but cannot be read (corrupt `meta.json` / `result.json`) never blocks `start_task` or `list_tasks`: it is
  skipped, logged to `child-tasks.jsonl` as `record_unreadable` (id, file, exception type; never content), reported
  in `start_task`'s `prune_errors` and shown by `list_tasks` as an `unreadable` row — and it is never pruned
  automatically, whatever its age or lock state, since without its pid a still-running child could lose the records
  its cancellation and recovery need; remove such a dir by hand once sure no child is behind it (#94).
  If the runner itself dies, the next status call stops claude's leftover process group (SIGTERM, then SIGKILL after
  5 s, a shorter grace than the runner's 30 s because recovery runs inside status/list/wait calls; pid and start time
  are checked, so a reused pid is never signalled) and shows the unredacted logs only when the current credentials match
  the launch ones by sha256 fingerprint; otherwise it withholds them.
- Limits: no cap on parallel children (capacity is the router's job: S1 and the quota gates refuse or redirect a spent
  lane); 3 h per child (`CORTADOS_CHILD_MAX_S`) and 6 h per sub-orchestrator (`delegate: true`,
  `CORTADOS_SUB_ORCHESTRATOR_MAX_S`; owner 2026-11-27), after which claude's process group gets SIGTERM, then SIGKILL
  30 s later (cancel does the same); only a sub-orchestrator starts children (docs/NESTED-TASKS.md).
- Steering (`steer_task(task_id, message)`, docs/STEER-TASK.md): the main session (any task), or a sub-orchestrator
  (its own workers), sends a note of at most 2000 printable characters to a RUNNING child; the child's PostToolUse hook
  (`cortados_router/steer.py`, installed in its settings file) hands it to the child's main loop after its next tool
  call, once, as `additionalContext` ("Steering note from the owner's orchestrator [marker]: …", a one-time marker the child was told at start, #199). Remote tasks: forwarded to the
  host by id (remote op `steer`, a required host capability). `task_status` shows `steer: {pending, delivered}`;
  `child-tasks.jsonl` gets `steer_sent` / `steer_delivered` with ids only, never the text. The Office stays read-only.
  Who may steer is a guard rail at the same trust level as cancel/start (every task runs as the owner's OS user; real
  isolation is #138); a note's text is kept like the prompt (the task's transcript and run export only); delivery is
  at most once (a crash between marking and output can drop a note).
- The token is read from `~/.config/cortados/provider-token` (or `CORTADOS_PROVIDER_TOKEN_FILE`). Both it and
  `CORTADOS_PROVIDER_TOKEN` are redacted from everything the tools return; a token shorter than 8 characters is refused
  (it could not be redacted safely). The desktop app
  starts servers with a thin PATH, so set `CORTADOS_CHILD_CLAUDE_BIN` to claude's absolute path.

Router logs: the child sends `x-cortados-run-id: <task_id>` on every provider request (added to
`ANTHROPIC_CUSTOM_HEADERS` next to `x-cortados-reveal`), so the provider's run record holds it under the task id; when
the task is done, `task_status`/`wait_task` fetch `GET /v1/cortados/runs/<task_id>` and return it as `router_run`
(models, primary lane; a fetch failure is a field, not an error). The run record is in memory, bounded (16 entries per
run, 512 runs) and forgotten on a provider restart. Each lifecycle event (`started`, `finished` with status, exit code
and duration, `cancelled`) is also appended as one JSON line to `$CORTADOS_HOME/child-tasks.jsonl` (default
`~/.cortados`): task id, cwd, orchestrator, permission mode, chrome flag, status and timings; never the prompt or a
secret.

**Kills are scoped to owned process groups (#110).** Several sessions on one host each run child tasks, probes and
test suites at once, so the rule for every kill is: only processes the killer owns, i.e. a process group it created with
`start_new_session` (its id cannot be reissued while the leader is unreaped or the group has members), or a recorded
group whose leader still carries the recorded start time
(`child_tasks._stop_recorded_child`, `s1/overnight.group_is_ours`); `child_tasks._killpg` refuses group id 0 (the
caller's own group), 1 and negatives outright. Never by command-line pattern (known exceptions below). In the usage-probe
reaper (`probe_reaper.reap`, `sweep_stale`) every individual pid signalled from a listing goes through `_signal_verified`, which re-reads start times right before the signal (SIGTERM, SIGKILL and the
kill by working directory inside the probe's own private folder) and skips a pid that was reissued meanwhile. A check that
cannot be made signals nobody, is retried, and is reported; the folder then keeps a record and the next stale sweep ends
those same processes. Residual limits (the moment between check and signal, `lstart`'s one second) are in its docstring.

**#110 is PARTIAL: its killer is not proven.** The report (full-suite runs on the Air dying with "exit 144" and no
unittest summary, 2026-11-13) was not reproduced from the suite: `tests/test_concurrent_suites.py` runs two lanes of the
process-signalling modules, each in its own process group with a canary whose command line reads like the suite, and both
finish untouched. The kill paths the suites reach were re-read on 2026-12-02; none could be shown to reach another run.
Left open, none demonstrated as the cause:
- `s1/nightly.sh --stop` with no live run in its pid file falls back to a host-wide `pkill -f "mlx_lm lora"`. The suite's
  `--stop` tests start from a live run, and a suite's own command line does not match. The pid-file stop itself has no
  start-time check.
- `child_tasks._stop_group` and `studio_capacity._stop_group` may signal a group up to one poll (0.1 s / 0.05 s) after it
  was last seen alive with its leader already reaped; `s1/outcome/containment.py` signals pids from one `ps` / `lsof`
  listing, and the group after its leader was reaped. To reach a stranger, the host would have to run through the whole
  pid space (about 100,000 processes) inside that window, so no real-process red test was written for them.
- An agent session that stops suites by pattern (`pkill -f "unittest discover"`) ends every session's suite, and any shell
  whose command line holds the pattern. An earlier worker reported such commands; nothing in this repository shows one ran
  on 2026-11-13, or which signal "exit 144" stands for there.

No code here can stop such a `pkill`. So: stop a suite by the pid you started (or the tool's own task stop), never with
`pkill`/`killall`/`kill $(pgrep …)` on a pattern.

### One full suite at a time per host

`python3 -B scripts/suite_slot.py run [--label TEXT] [--max-wait SECONDS] [--grace SECONDS] -- COMMAND...` (#110; stdlib,
macOS and Linux) waits for the host's one slot, runs the command in its own process group and returns its exit code
(128+n for a death by signal n). Reason: on 2026-12-02 up to a dozen suites shared the Air, each slower than the gate's
limit, and `pgrep` wait loops matched their own shells. `suite_slot.py status` prints owner and queue as JSON.

- **Authority:** an exclusive `flock` on `~/.config/cortados/suite-slot/slot.lock` (home from the password database, so a
  throwaway `CORTADOS_HOME` or `HOME` cannot make a second slot; `CORTADOS_SUITE_SLOT_DIR` is for tests only). Folder 0700,
  files 0600, no symlinks, else exit 125 and nothing runs. Never delete its files by hand: a run refuses a replaced lock.
  `owner.json` never decides who holds the slot; with the lock free, status calls it `stale`.
- **Queue:** first come, first served; a waiter holds a flock on its ticket, so a dead waiter is skipped. Waiting defaults
  to **4 h (14400 s)** (owner decision 2026-12-03), preventing indefinite waits on a busy host. Configure seconds with
  `CORTADOS_SUITE_SLOT_MAX_WAIT`; `--max-wait SECONDS` takes precedence. Values must be finite and non-negative.
  Timeout exits 75 without running the command, reporting `suite slot busy after 4 h` (or the configured seconds)
  and the owner. This wait limit does not shorten a running suite or its fail-closed process cleanup.
- **End:** TERM/INT to the wrapper goes to the command's group; what is left gets SIGKILL after `--grace` (10 s). The same
  clean-up ends leftovers of a finished command (its exit code stands). A guard process ends the group if the wrapper is
  SIGKILLed. A process that left the group (its own session) neither holds the slot nor is ended. Killing wrapper and
  guard at once leaves the command running without the slot.
- **Fail closed:** the slot stays held until a process listing confirms the group empty (a failed listing is not "empty"),
  also after a SIGKILL of the wrapper. There is no time limit, only a line every 30 s with what is left. The way out is
  the operator's: end the named processes, or as a last resort SIGKILL the tool's remaining processes (wrapper and, if it
  lives, guard; the line gives the pid), which frees the slot unconfirmed.
- **Stdin:** inherited, but a terminal is replaced by `/dev/null`: the command's group is not the terminal's foreground
  group, so a read would stop it for ever (SIGTTIN) with the slot held. A command that opens `/dev/tty` is not covered.
- **Nested:** a run inside a held slot proves itself with `CORTADOS_SUITE_SLOT_TOKEN` and its process group (the guarded
  one in `owner.json`) and starts at once, in the same group. From another group or session it waits in the queue, so a
  suite that waits for such a run of its own needs `--max-wait` on it.
- **Gate:** with `CSTACK_STEP_WAIT_FILE` naming an existing file, `{"state":"waiting","at":…}` and
  `{"state":"running","at":…}` lines are appended, so the Stack stop gate can leave the wait out of its step timeout. The
  command itself does not see the variable. A run that stops while waiting leaves only `waiting`.

### Nested tasks: sub-orchestrators (one more layer)

Owner decision 2026-11-25; design, threat model and open decisions in `docs/NESTED-TASKS.md`. Depth: the main session
is 0, a child task is 1, a child of a sub-orchestrator (a *worker*) is 2; there is no depth 3.

- `start_task(..., delegate: true)` (main session only) starts a SUB-ORCHESTRATOR: it gets the sub-orchestrator
  directive (plan, delegate, verify, report; act directly only for trivial steps) instead of the child directive, and
  the cortados-route server, so its start_task / task_status / wait_task / list_tasks / cancel_task and route_task
  work. A child without `delegate` behaves exactly as before.
- Refused, with the rule named, and counted as a `refused` event (`reason: depth_limit`) in `child-tasks.jsonl`: any
  start from a worker; any start from a child started without `delegate`; `delegate: true` from a sub-orchestrator;
  `chrome: true` from a sub-orchestrator (Chrome is one client per machine and owner-only); `delegate` with `chrome`.
- Depth is enforced on the host the call reaches, from its own records, never from an env var: the caller's depth is
  the `meta.json` of the nearest child-task runner among its process ancestors (`child_tasks.caller_identity`).
  Unsetting `CORTADOS_CHILD_TASK`, an edited copy of the cortados-route server or its config change nothing; a process
  claiming to be in a child with no runner above it is refused; a failed `ps` is a refusal, not depth 0. Over ssh the
  requesting host sends the depth it computed and the host keeps the deeper of that and its own check.
- Inside a sub-orchestrator: `parent_task_id` is its own id (set for it), `host` defaults to the configured default (the Air; `here` explicitly is
  its host), its workers carry the main session's origin (the live view and the Office nest them under it).
- Waiting: a headless child may end when its turn ends, so a sub-orchestrator does not rely on background-command
  notifications. Its start_task result carries `wait_command` (`watch_command` + `--timeout 540`), which it runs in
  the FOREGROUND under the Bash tool's 600000 ms limit, again while it exits 3.
- Lifecycle: `cancel_task` on a sub-orchestrator marks it cancelled under its children lock (its start_task refuses
  from then on), stops it, then cancels every worker it started (on their hosts) and lists them in `children`; this
  also works after the sub-orchestrator itself ended. At its end the runner records every worker's state
  (`task_status.children`); workers still running that its report does not name are a warning.
- Workspaces: unchanged. A sub-orchestrator gives each worker `repo` with no `branch` (it gets `task/<id>`) or a new
  branch, never its own (refused while it holds it), then merges their branches into its own itself.

### CortadOS Stack (opt-in, #133 stage 1)

`start_task` takes `profile`, `playbook` and `role` (all three or none) and optionally `overlay` (an absolute path of
a project overlay file on the execution host). With them the child runs under the CortadOS Stack
(4list233/cortados-stack): the execution host checks its `~/.config/cortados/stack.json`
(`pack_home`, `pack_commit`, `pack_node`, `mode`), refuses unless its checkout is clean at the pinned commit, runs
`<pack_home>/cstack/bin/cstack resolve` and refuses on any error or `unresolved` entry. The bundle's hooks run after the
router's own (boundary, steering) in the child's settings; its env, `CSTACK_STATE_DIR`, `CSTACK_TASK_FILE`,
`CSTACK_BUNDLE_FILE` and `CSTACK_MODE` (with identical deprecated `PACK_*` aliases) are set for the child. A remote start
needs the host capability `stack`. `meta.json`, `task_status`, events, list rows and the run export carry a `stack`
record (`pack_digest` = the bundle's `cstack_digest`, `bundle_sha256`, `pack_commit`, `host`, `mode`). Without a
profile nothing changes, except that no child inherits `CSTACK_*`/`PACK_*`/`CC_SAFETY_NET_*` from its launcher.
`mode: "log"` takes effect only when the pinned commit contains the Stack's log mode (branch `log-only-mode`, 4febf1a
or later); an older commit enforces. Design, refusals and gaps: `docs/STACK.md`.

### Review tasks: stay off the builder's model (#95)

The builder never approves its own work; any model may review as long as it is a different task, but a review on the
builder's own model is weaker, so it is avoided when another capable route exists.

- `start_task(review_of: <task id>)`: the execution host reads that task's builder models (the runner keeps the
  provider's `builder_models` in its `result.json` when the run ends; for a running task, or one from before this
  field, the provider's run record is asked) and every routed request of the new child carries
  `x-cortados-avoid-model: <ids>`. `exclude_models: [<ids>]` adds models by hand (or alone). At most 8 in all. The
  resolved list is in the start result, `meta.json` and `task_status` as `exclude_models` (and `review_of`).
- Soft, not strict: for each new conversation S1 routes with those models left out. When the chosen route clears the
  band (its index reaches the required index) that is the route. When none does, or nothing else is available, the
  provider asks once more without the avoidance and takes an avoided model only if it clears the band (or nothing else
  ran at all); the routes row then records `exclude_relaxed` (`{avoided, model, reason}`) and the provider logs it. The
  task never fails for it. Hard rules in `core.resolve` are untouched: this is a candidate filter.
- Refused, nothing started: an `orchestrator` pin naming an avoided model (also friendly names: `GPT 6.1` for
  `gpt-6.1-sol`), `review_of` naming a task this host has no record of, a task that ran on another host (start the
  review there, or pass `exclude_models`), an unreadable record, `chrome: true` (login mode is not routed). The
  provider refuses a `sub/` pin on an avoided model too, and a vendor pin (`sub/cursor:<id>`, `sub/agy:<id>`) whose
  lane would serve one. A remote start needs the host capability `review_of`.
- Not covered: `route_task` calls the child makes, a local route pick and the sensitive rule keep only the strict
  `x-cortados-exclude-model` (privacy wins over review independence).

### Task run export (Grounds capture)

Each finished child task (any terminal state) is exported as one JSON line for another system (Grounds) to capture
(#91). The export is written by the task runner, outside the child; the child's isolation is unchanged.

- Path: `$CORTADOS_HOME/exports/task-runs.jsonl` on the execution host the task ran on (dir 0700, file 0600), or the
  file named by `CORTADOS_TASK_EXPORT`. A remote task is exported on its host; `task_status` shows its `export`
  field. There is no network handoff: Grounds reads the file.
- Schema `cortados.task-run/1`, one object per line: `task_id`, `parent_task_id` plus `parent` (`known`, or the
  explicit marker `missing` when no parent is known; the parent comes from `start_task`'s optional `parent_task_id`, else
  `CORTADOS_PARENT_TASK_ID` in the launching session, validated as a task id), `title`, `host`, `client`, `state`,
  `exit_code`, `cancelled`, `timed_out`, `started_at` / `ended_at` / `elapsed_s`, `cwd` (home shown as `~`),
  `workspace` (kind, state, repo, branch, reason_code; no path, so neither the reason text nor `held_paths`), `orchestrator`, `permission_mode`,
  `effective_permission_mode`, `chrome`, `launch`, `lane` / `model` (login mode), `router_run` (model, label, provider
  with account alias such as `claude-cli#b`, models, builder_models, refusals; fetched by the runner while the
  provider still holds it, else a note or an error field), `tool_uses`, `tool_errors`, `error`, `prompt`, `events` in
  stream order (`text`, `tool_use` with name and input, `tool_result` with content as text, `is_error` and
  `omitted_parts` for non-text parts, `withheld`, and `result` with the final text), `event_counts`,
  `events_dropped` (past 2000 events), `redact_unparsed_lines` (what the runner's redaction withheld), `withheld`
  (that plus anything the export's own pass withheld), `truncated` (fields cut), `scrubbed` (pattern-scrub matches by
  type, below), `logs` (`included` or why withheld), `withheld_reason` (only when prompt, events or caller fields are
  withheld), `withheld_fields` (only when caller fields are, below), `exported_at`.
- Finalized and redacted: the line is written only after the run's logs were redacted and `result.json` is final.
  The runner redacts `stdout.log`, `stderr.log` and `prompt.txt` in place (temp file 0600, atomic rename) with the
  exact launch credentials before it writes the final `result.json`, and records `logs_redacted` / `prompt_redacted`
  there. Every text then goes through the Redactor that produced `result.json` and the pattern scrub, in that order,
  before it is capped at 32,000 characters per field (the cut is marked `[truncated by cortados: N of M characters
  cut]` and counted). A line that still matches a current credential is not written; that check knows only the
  credentials of the export's own time, so it is no protection against a token that has rotated since (the rules
  below are). Raw `stdout.log` content is never written.
- Caller text: `start_task` checks what the caller supplies against every credential it knows, including the child's
  launch credentials, before `meta.json` exists. A label (the title, the client name, the Office tags) is redacted
  there; a value the task runs with (`cwd`, `repo`, `branch`, the orchestrator, `allowed_tools`, the session tag) that
  holds a credential is refused, naming the field, never the value. `meta.json` is then marked `caller_text_redacted`,
  and the runner redacts `result.json`'s error and workspace text with the launch credentials too. A task started for
  another execution host is checked the same way on this machine before the request leaves (the host knows only its
  own credentials): labels and the task prompt are redacted, a value the task runs with is refused.
- A late export (a status call after the runner died, or the cleanup retry) reads prompt and logs only when they are
  marked redacted, or when the current credentials provably include the launch ones (sha256 fingerprints in
  `meta.json`); it never redacts raw material with credentials that may have rotated since. Otherwise the record goes
  out with `prompt: null`, no events and a `withheld_reason`, keeping the metadata and `event_counts`. The caller
  fields (`title`, `client`, `cwd`, `orchestrator`, `model`, `error`, `parent_note`, the workspace's `repo`, `branch`
  and `reason`) follow the same rule: without the `caller_text_redacted` mark (a task started before it existed) and
  without matching credentials they are null and listed in `withheld_fields`. A workspace read from `workspace.json`
  or `meta.json` (no workspace in `result.json`) was never redacted with the launch credentials: its `repo`,
  `branch` and `reason` are included only with matching credentials. `error` is always present, null when there is
  none or it is withheld. Withheld logs are only counted: they
  are parsed for `event_counts`, never redacted, scrubbed or kept. A runner that
  died before redaction: its task is exported by the first status call that can release its logs, else just before
  cleanup with them withheld.
- Best-effort pattern scrub, export only: after the known-value redaction, `Authorization:` / `Proxy-Authorization:`
  header values (and a value under such a key in a tool input), `Bearer <token>`, and the shapes `sk-…`, `sk-ant-…`,
  `ghp_`/`gho_`/`ghs_`/`github_pat_…`, `xox[abpr]-…`, `AKIA…`, `-----BEGIN … PRIVATE KEY-----` blocks and JWTs
  (`eyJ….eyJ….…`) become `[scrubbed:<type>]`, counted in `scrubbed`. The patterns run in linear time on any input
  (bounded quantifiers; a run of token characters is matched once, and a key's digit or a JWT's dotted parts are
  checked on that match), and only the first 32,000 + 4,096 characters of a field are scrubbed: the rest is cut, and
  the slack still catches a secret that straddles the cut. This is best effort, not a guarantee: the
  known-value redaction covers only the provider credentials (`ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_API_KEY`,
  `CORTADOS_PROVIDER_TOKEN`), and any other secret of another shape passes. **The export holds far more than
  `result.json`: the full prompt and every tool input and result (file contents, command output, fetched pages) up
  to the field cap.** Treat the file as you would the task's workspace.
- Append-only, written once: one `os.write` of the whole line under an `flock` on `<file>.lock`, so concurrent
  runners never interleave. The file, the lock and the index are opened without following symlinks and must be
  regular files of this user; one with group/other permission bits is set to 0600 first (or refused if that fails),
  and the default directory to 0700; each tightening is listed in the outcome's `tightened`. A
  `CORTADOS_TASK_EXPORT` file in a directory that group or others can write is refused. The file is never rewritten or truncated by the router. A sidecar `<file>.ids` (same
  lock) holds the exported task ids, so a retry never appends a task twice.
- Outcome: `result.json` gets `export: {"ok": true, "at", "path_kind": "default"|"env"}` (plus `tightened`,
  `logs_withheld`, `prompt_withheld` when they apply) or
  `{"ok": false, "error": "<exception type>"}`; `child-tasks.jsonl` gets `task_exported` / `task_export_failed`.
- Never pruned unexported: the 14-day cleanup first retries a failed export (up to 10 per `start_task`, all within one
  5 s budget that includes the export-lock waits, so a stuck lock cannot hold `start_task`; the rest wait for the next
  start). A task whose export still fails or was not retried is kept, reported in `start_task`'s `prune_errors` and
  logged as `task_kept_unexported`.

Claude desktop app (`claude_desktop_config.json`, under `mcpServers`):

```json
"cortados-route": {
  "command": "python3",
  "args": ["/ABSOLUTE/PATH/TO/CortadOS-Router/cortados_router/subagent_mcp.py"],
  "env": {
    "CORTADOS_PROVIDER_URL": "http://<provider-host>:8432",
    "CORTADOS_CHILD_CLAUDE_BIN": "/ABSOLUTE/PATH/TO/claude"
  }
}
```

Claude Code, user scope:

```bash
claude mcp add -s user cortados-route \
  --env CORTADOS_PROVIDER_URL=http://<provider-host>:8432 \
  --env CORTADOS_CHILD_CLAUDE_BIN="$(command -v claude)" \
  -- python3 /ABSOLUTE/PATH/TO/CortadOS-Router/cortados_router/subagent_mcp.py
```

Either registration serves every tool of the server: `route_task`, the child-task tools above and `local_switch`.

## Transcripts kept

Every routed conversation is kept on the provider's machine, as training data for Grounds and future S1 work. Local
files only: CortadOS never syncs or uploads them, and nothing in this repo deletes them.

| Backend | Where | Written by | Format | Deleted |
| - | - | - | - | - |
| Codex (`codex-cli` routes) | `$CORTADOS_HOME/transcripts/codex/<UTC day the conversation opened>/<conversation id>.jsonl` | the provider (`cortados_router/provider/transcripts.py`), one line per turn | first line: the conversation header with `"schema": "cortados.codex-transcript/1"` (route, model, lane, band, account, opened time, system prompt, tool names); then `{"kind": "turn", "n", "started_at", "ended_at", "route", "run_id", "session", "client", "rebuilt", "user", "tool_results", "assistant", "stop", "usage", "redaction"}` | never by CortadOS |
| Claude (`claude-cli` routes, the bridge) | `<CLAUDE_CONFIG_DIR of the routed account>/projects/<scratch-dir path>/<session>.jsonl` | Claude Code itself (the headless CLI the bridge runs; its scratch dir is deleted, the transcript is not) | Claude Code's own session transcript | by Claude Code's retention sweep, see below |
| Child tasks | `$CORTADOS_HOME/exports/task-runs.jsonl` | the child runner (see "Task run export") | `cortados.task-run/1` | never by CortadOS |

**Codex transcripts.** The Codex backend keeps its app-server threads `ephemeral` on purpose: a persistent thread in
`CODEX_HOME` could be picked up by Codex's own memories / resume features and carry one conversation's context into
another, and it would sit in a vendor-owned layout. So the provider writes its own record from what it already holds:
the client's new content and tool results, and the reply as delivered (text and tool calls), appended after each turn.
- Directories 0700, files 0600, append-only, opened through the compaction store's anchored primitives (no symlink, FIFO
  or hard link is ever written through).
- Secrets: every text goes through the run export's redaction (`child_tasks.redact_known`, then `cap_for_export`: the
  provider's own token and this host's credentials, structurally and fail-closed; message prose that does not decode is
  redacted as text; a tool's output never counts as prose, so JSON-looking tool output that does not decode is withheld;
  text still holding a known credential in an encoded spelling (`\uXXXX` or other escapes, percent-encoding, base64)
  is withheld; then, once over the whole header and the whole turn so every key keeps its context, well-known secret
  shapes are scrubbed and every value under a credential-named key (Authorization, `x-api-key`, `api_key`, `*token`,
  `*secret`, `password`, `cookie`, `credentials`, ... at any depth, JSON text inside a string included, also when
  encoded again as a JSON string literal up to four layers; deeper is withheld) is scrubbed whole). Each turn records what was withheld, scrubbed or cut (`redaction`).
  Inline images and files are replaced by their size; each text is capped at 200,000 characters (marked).
- It never fails or slows a request: the turn is serialized and queued for a background writer (the compaction store's
  bounded queue). A lost write (a full queue, an I/O error, a guard below) is logged and counted in the route-log error
  counter (`router_db`, op `transcript`), never raised.
- Guards: `CORTADOS_TRANSCRIPT_FILE_MAX_MB` (default 256) stops one conversation's file, with one `"kind": "stopped"`
  line, so a looping conversation cannot fill the disk; `CORTADOS_TRANSCRIPT_MIN_FREE_GB` (default 5) stops all writing
  while the volume has less free space, so transcripts give way before router.db and the backends do.
- A turn is written once: each conversation remembers the last turn it queued (its history length) and the writer the
  last one it wrote per file, so a retried request (served from the stored reply) or a repeated offer adds nothing.
- Switch: `CORTADOS_TRANSCRIPTS=0` (or `off`, `false`, `no`) turns it off; it is on by default.
- A rebuilt conversation (compaction, recovery) gets its own file, whose header names the one it was `rebuilt_from`.

**Claude bridge transcripts: can they be seen from another machine?** Per Claude Code's docs (code.claude.com/docs:
"Explore the .claude directory", "Application data"; "Data usage", "Data retention"), a CLI session's transcript is a
plaintext file under the config dir's `projects/` on the machine that ran it; `--resume` / `--continue` read those local
files, and the docs describe no sync of them to claude.ai or another device for a local session. The exceptions the
docs name do not apply to the bridge: a Remote Control session's transcript is stored on Anthropic's servers while
connected (to sync across devices), and cloud sessions live on Anthropic's side; the bridge runs neither. Not verified:
whether a future Claude Code version adds such a sync; the provider-side copy Anthropic keeps of the API traffic under
the account's data-retention terms (30 days, or 5 years with model-improvement on), which is not shown as a session on
another machine but is not a local file either.

**Claude bridge transcripts are deleted after 30 days by default.** Claude Code's retention sweep deletes
`projects/<project>/<session>.jsonl` once it is older than `cleanupPeriodDays` (default 30, minimum 1; documented under
"Cleaned up automatically"). To keep them, set `cleanupPeriodDays` high in each routed account's
`<CLAUDE_CONFIG_DIR>/settings.json`, or copy them out before then. This repo does not change those settings.

## Bot gateway on the Air

`integrations/bot-gateway/install.sh` runs the bot gateway (`cortados_router/bot_gateway.py`: the full task surface
for Grok Bot since #86, design and decisions in `docs/GROKBOT-BRIDGE.md` section 0) as the LaunchAgent
`com.cortados.bot-gateway`, as the Air's normal user, on loopback port 8434 behind Tailscale Funnel. Run these on the
Air, from the checkout, in order:

```bash
cd ~/cortados-router && git pull
integrations/bot-gateway/install.sh token    # creates ~/.config/cortados/bot-gateway-token (0600); never prints it
integrations/bot-gateway/install.sh plist    # writes ~/Library/LaunchAgents/com.cortados.bot-gateway.plist
integrations/bot-gateway/install.sh load     # (re)loads it
integrations/bot-gateway/install.sh status   # launchctl state, unauthenticated POST /mcp (expect 401), log path + line count
```

The owner views the bot token himself (`cat ~/.config/cortados/bot-gateway-token`) and pastes it into Grok Bot's
secret field. The system prompt is in `docs/BOT-INSTRUCTIONS.md`. `install.sh unload` stops the gateway.

The plist holds `RunAtLoad`, `KeepAlive` (it keeps retrying while Tailscale is not up yet), logs to
`~/.cortados/bot-gateway.out`, `CORTADOS_PROVIDER_URL=http://127.0.0.1:8432` (the gateway runs on the provider's
host, and the provider listens on loopback only; other machines reach it through a tailnet-only Tailscale Serve), and
the gateway flags `--host 127.0.0.1 --port 8434 --token-file ~/.config/cortados/bot-gateway-token`. Set
`CORTADOS_BOT_PROVIDER_URL` before `plist` to point the gateway elsewhere; it must be an http(s) URL with a host and no
credentials, query or fragment (anything else is refused). Rerun `plist` and `load` after changing it. There is no
`--children-run-as-me` (the gateway binds loopback, so it does not need it). Since #86 the gateway starts children as
the owner on Grok Bot's behalf: tasks run on the Air's configured execution host (`~/.config/cortados/exec-hosts.json`
there) in `CortadOS/active/<task_id>` workspaces or any existing folder the bot names, with the caps and the
owner-approval rule described in `docs/GROKBOT-BRIDGE.md` section 0. Every `start_task` field the bot is offered is
forwarded as sent (`local` and `parent_task_id` included, checked by `child_tasks` as for the owner, #163) except
`delegate`, which is not in the bot's schema and is refused if sent (a bot-started sub-orchestrator is not a capability
the owner has decided for the bot; `bot_gateway.START_REFUSED`). A plist written before #86 carries
`--workspace-root`, which the gateway now ignores (it says so on stderr); rerun `plist` and `load` to drop it. The plist
holds no secret values.

**Provider token for route_task: design (a), read from `~/.cortados/provider.env` as data.** The provider's own
LaunchAgent already keeps its token in that file, so the gateway uses the same file and there is no second copy of the
secret to keep in step. Fallback, design (b): if provider.env does not assign the name, `plist` uses a 0600 file the
owner creates himself, `~/.config/cortados/bot-gateway-provider-token`, holding the token alone. If neither exists,
`plist` refuses to run. The installer only checks that a line assigns the variable *name* `CORTADOS_PROVIDER_TOKEN`
(`grep -q`, with the launcher's own line grammar: leading spaces or tabs and an optional `export`); it never reads
the value.

Both designs run the same stdlib launcher: `/usr/bin/python3 -I integrations/bot-gateway/launch.py
(--provider-env F | --provider-token-file F) --python /usr/bin/python3 -- <gateway flags>`. It:

- never executes provider.env. Lines are split on LF only (CRLF accepted), and only spaces and tabs are trimmed. It
  accepts only blank lines, `#` comments and `[export ]NAME=value`, with the value unquoted, single-quoted or
  double-quoted, and expands nothing;
- refuses the whole file, with exit 78 (EX_CONFIG) and a message naming the line number only (never a name or a
  value), for any other line: a control character (NUL, U+001C, a stray CR), a Unicode line separator, `$`, a
  backtick, a backslash, `set -x`, a trap, a command, `readonly`, or a repeated name;
- reads the token file (design b) as the token plus at most one trailing LF or CRLF, nothing else trimmed. The file
  must be 0600;
- requires the token to be non-empty printable ASCII with no spaces. A symlink, a file owned by someone else, a file
  that others may write (or, for the token file, read), or a missing `HOME`, `CORTADOS_HOME` or
  `CORTADOS_PROVIDER_URL` also exits 78;
- passes gateway flags only if each is an exact allowed spelling (`--host`, `--port`, `--token-file`,
  `--allowed-host`, `--workspace-root` for an old plist, `--children-run-as-me`). So the plist alone configures the
  gateway, and the gateway's own argparse does not expand abbreviations either (`allow_abbrev=False`);
- `os.execve`s the gateway as `python3 -I -S -B -c <bootstrap>`. The fixed bootstrap puts only this checkout on
  `sys.path` and runs `cortados_router.bot_gateway` with `runpy`. `-I -S` keep the child from loading any
  `sitecustomize` / `usercustomize` from the user site under `HOME` or from `PYTHONPATH`, code that would see the
  token and could edit the gateway's argv (review r4). The child gets an explicit environment: exactly `HOME`, a fixed
  `PATH`, `CORTADOS_HOME` and `CORTADOS_PROVIDER_URL` (all from the plist) plus the token. launchd's own environment
  (a `PYTHONPATH`, proxies, an ambient `CORTADOS_PROVIDER_TOKEN`) never reaches the gateway. The token is never on a
  command line and never printed.

The design does not source provider.env as shell code (review r2). Sourcing would let anything in the file print the
token (`set -x`, traps), hand it to another program, or put variables into the gateway's environment. Python adds
`LC_CTYPE` when it starts in the C locale, and `/usr/bin/python3` (Apple's shim) adds its developer-tools variables;
neither carries anything from provider.env. Tests: `tests/test_bot_gateway_install.py` (temp HOME, fake `tailscale` /
`launchctl` / `curl`, a fake `execve`).

## The resource pool at a glance

A read-only `GET /resources` on the provider (same token) returns one JSON snapshot of the pool: logged routing usage (counts by band and lane, the degraded rate, S1 latency), each subscription's cached scarcity and expiring credit, the online local devices with their memory and GPU headroom, and a rough estimate of which local models would fit (`tables/local-models.json`; weights-only, an upper bound, never an admission promise). It opens no vendor CLI and never blocks on a probe: subscription numbers come from the cached reading and device telemetry is sampled on a background timer. This is the data behind the usage dashboard. The provider serves a browser dashboard at `GET /dashboard` (see below), and a Claude Code pane that stays beside the chat lives in `integrations/claude-mod/cortados-pulse`.

## This machine's hardware as a resource

`python3 -m cortados_router.hardware sample [--out [PATH]]` measures this machine like a subscription's "% left": host,
chip, total and available memory (`vm_stat` free + inactive + speculative), CPU busy % (second sample of `top -l 2`),
load averages, GPU busy % (Apple IOAccelerator "Device Utilization %"), the Ollama models resident now (`/api/ps`,
0.5 s timeout), and a `headroom` block (free_mem_gb, cpu_idle_pct, gpu_idle_pct). It takes about 2 s (worst case about 22.5 s: every command hanging to its 4 s timeout plus the 2 s Ollama fetch budget and one last 0.5 s read). Anything that
cannot be read is marked unavailable with the reason and listed in `errors`; nothing is guessed. `--out` writes the
JSON atomically to the state dir (`$CORTADOS_HOME`, else `$CORTADOS_HERMES_HOME`, else `~/.cortados`) as `hardware/<host>.json` (0600; directories it creates are 0700, existing ones keep their mode). Each sample carries `sampled_at` (epoch s). No installer schedules
`--out` any more: hosts send the same sample in their live heartbeat (`cortados_router/live_heartbeat.py`, README "Live
view"), which is where the dashboard's Usage and Live tabs read hardware; nothing in routing reads it yet. Details: `docs/LOCAL-RESOURCES.md`.

## Status

Current source summary (2026-12-02; not a deployment claim):

- No child-task model pins unless the owner names the model; ordinary launches and side queries route by S1 band and scarcity across vendors.
- Automatically cost-bound local conversations can move to cloud on effect turns; this does not grant permission to execute an effect. Sensitive boundaries remain distinct.
- The API credit lane uses expiring grants, reservations, billed-rate settlement and audited reconciliation, not a monthly refill (see [operations](docs/API-CREDIT-170.md)).
- Scarcity polling is independent of decisions. The v2 controller remains shadow-only unless `selection.scarcity_v2.enabled` is on; [controller status](docs/SCARCITY-V2.md) documents weighted conversation-hash selection, room-under-cap fallback and hash ties, never configured-order ties.
- S1 continuous cycles keep the scorer serving; see [operator settings, rotation and cutover](docs/S1-CONTINUOUS-OPERATIONS.md).

- Live per-turn routing, with mandatory routing for agent, cron, delegation and auxiliary calls when enabled.
- The `cortados` provider endpoint with Claude and Codex backends (text), the Codex `/status` scarcity parser, local-hardware metering, and the S1 outcome loop.
- Shadow logging of every decision, and a `GET /resources` snapshot (usage, subscription scarcity, local devices, model-fit).
- The `cortados-routed-subagents` Claude Code mod, `sub/`/`api/` pins, independent reviews via `x-cortados-exclude-model`, and the run record behind `x-cortados-reveal`/`x-cortados-run-id`.

**Known limits:** pointing a whole session at the provider (`cortados`, `sub/`, `api/`) needs the Claude Code CLI, not the desktop app (the routed-subagents mod runs under both); a routed subagent has built-in tools only (no MCP, no browser) and has a foreground cap of 10 minutes (background default 2 hours, maximum 3 hours); worktree-isolated, remote, forked and named subagents pass through unrouted, not through the provider; and a Codex client on `/v1/responses` cannot use a `sub/`/`api/` pin (refused with 400) — it always routes through `cortados`.

**Tests:** `python3 -B scripts/suite_slot.py run -- python3 -B -m unittest discover -s tests -t .` has an **owner-reported baseline of 5733 run, OK, 13 skipped on the Pro (2026-12-02)**, not a local verification run. Use a throwaway `CORTADOS_HOME` and `CORTADOS_SCARCITY_REFRESH=off` (AGENTS.md); counts and optional skips depend on the host. The tests pin a benchmark catalog (`tests/fixtures/`), so the nightly table refresh cannot break them.

## License

Copyright (C) 2026 Linjiu Li.

CortadOS Router is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License version 3 (GPL-3.0-only) as published by the Free Software Foundation. It is distributed WITHOUT ANY WARRANTY; see `LICENSE` for the full text.

Benchmark scores in `tables/benchmarks/scores*.csv` are derived from public sources listed in `tables/benchmarks/sources.json`; the raw downloads are not redistributed (run `fetch_benchmarks.py` to re-fetch).

### Usage endpoint

Usage readings are polled on a schedule by a provider timer thread (#170), independently of routing decisions: Claude A/B and Codex every 16 min (start offsets 0/10/5 min), Cursor and Antigravity every 35 min (+15/+25 min), API every 5 min, local telemetry every 60 s. The 60-second scheduler runs each due lane as its own `sample()` call (not one call for the whole backlog), so a multi-lane backlog after a sleep never holds either the cross-process `scarcity.lock` or the in-process scheduling lock for the whole run, only while that one lane probes; `lanes.<lane>.poll_interval_s` in `tables/budgets.json` is owner-tunable above the vendor floor. A failed probe retains the last good figures (`held`, round 2 revision #170) until that reading's own binding window resets — used % cannot fall before a reset — not for a fixed age; a separate `stale` display flag (age ≥ three polling intervals) marks it old without clearing the hold, and zeroes expiring credit. Holding is opt-in (`scarcity.lane_scarcity(..., hold=True)`): the routing view (`core.lane_health`) opts in, while `s1/outcome/quota.py`'s strict quota door stays on today's `scarcity None` behaviour, untouched. A spent window retains refusal the same way, until its own reset. The binding window is the one the roll itself binds to (`reading_state.select_binding`, shared with `scarcity._roll`: the tightest, else the expiring credit when nothing is above 0.3), chosen first and its `reset_epoch` read second; under hold the figures are re-rolled from the windows that have not reset, and every separately metered pool (the Fable week, Cursor's two pools, Antigravity's two groups) is held against its own binding window and spent windows, independently of the lane's hold (round 3 #170; `docs/SCARCITY-V2.md` "Which window binds"). `CORTADOS_SCARCITY_REFRESH=off` remains cache-only. The provider needs **one owner-run restart** to start the scheduler; until then the lazy path continues. Fixed-model providers do not start it.

`GET /v1/cortados/usage` (token required, 401 otherwise): one cheap JSON view for a usage dashboard, built by `cortados_router/provider/usage.py` — `lanes` (cached scarcity.json only: headline % left from the general `pool == "all"` windows routing uses — never a stale or per-model pool — per-window `window`/`resets_at`/`reset_epoch`/`headroom_pct`, per-pool headroom, account from the lane key (no paths; a cached Claude reading sampled from another login than the one configured for that key shows no numbers, `stale`, `error: reading_for_other_login`), sanitised `error_kind`, sample age, `stale` by the routing freshness rule; `cursor` carries `shared_with: ["Grok Bot"]`), `routed` (router.db counts per lane/model today and 7 d, top S1 bands, `today_truncated` / `last_7d_truncated` / `bands_truncated` when a list filled its cap; plus `provider_since_start` from the in-memory run records, and `route_log_errors` — this process's failed router.db writes since start: `count` attempts, `lost` rows given up after their retries (one for any error, up to `core.ROUTE_LOG_BUSY_ATTEMPTS` = 3 with doubling, jittered waits while the db is locked, #187), `recovered`, `last_error_type`/`last_error_at`/`last_op`; a failure to log a route never fails the request, #99; a read of router.db that found it locked starts a hold — 2 s, doubling per consecutive locked read to 30 s, jittered — during which every reader is refused at once with `LockedBackoff`, the source's error label in this view and the live view, where `route_log_errors.read_backoff` {locked, skipped, retry_in_s} also shows it, #187), `refusals` (24 h by reason, in-memory), `child_tasks` (7 d `by_event`/`by_status`/`by_client` from the bounded tail of child-tasks.jsonl — `by_client` counts tasks per attributing client, e.g. `grokbot` for the bot gateway, `direct` for the rest — `truncated` when clipped), `ledger` (usage.db rows from `usage_ledger`: turns and input/output/cache tokens per lane/model today and 7 d; pre-`lane` Hermes rows show under their runtime), `bots` (7 d bot-gateway calls from bot-usage.jsonl and its rotated `.1`: total, `by_client`, `by_tool`, `by_outcome`; absent until the gateway first runs), `s1` (1.5 s `/health` probe, memoised 10 s, no proxy, URL not echoed), `hardware` (one card per host whose FRESH live heartbeat carries hardware — the heartbeat board `live.py` stores, read through `live.fresh_hardware`, the live view's own reader; `file` is the host name, `source: "heartbeat"`, `load_avg` the 1-min load only, plus `disk_free_pct` — then, only where the legacy directory still exists, `$CORTADOS_HOME/hardware/*.json` written by the retired `cortados_router/hardware.py --out` job as `source: "file"`, a file whose host already has a heartbeat card left out; with neither, one error `no host has sent hardware in the last N min` (N the heartbeats' freshness window, #123), never `absent`; files filtered to the sampler's own fields — an unreadable field keeps `available: false` and the reason's kind only when that is identifier-like (an exception type name; anything else becomes `error`), never its message — freshest 32 regular files (a FIFO or symlink is reported `not_a_regular_file` and never opened), with age; a file name that is not plain `[A-Za-z0-9._-]{1,64}` or holds an IPv4-looking address is shown as `<unnamed:<i>>` (its freshest-first position, so two stay distinct); any list field other than `load_avg` (3 numbers) is `available: false, reason: unexpected_type`; a file with none of its fields is reported `no_known_fields`; `errors[].field` is one of the sampler's field names or `unknown` (also for a null or container); an Ollama model name is published per `/` segment (`hf.co/<user>/<repo>:Q4`, at most 4 segments), any failing segment makes it `error`), `notes`, `errors` (every failed or absent source; a lane error scarcity did not classify is `unclassified`), `generated_at`. Every value leaves through one publish pass (`usage._publish` over the declared schema `_VIEW`), whatever section built it: undeclared keys are dropped; a leaf is only its declared type (bool, finite number, enum, or text) and a container where a leaf is expected is null; text is at most 60 chars (refusal reasons 120) of `[A-Za-z0-9 ._:()+%,#'…-]` with no IPv4-, IPv6- (`::` or 3+ colon-separated hex groups) or MAC-looking address, else `"error"` (so no path, `user@host`, markup or serialised object passes); every list and map is capped (lanes 32, windows per lane 16, pools 16, hardware files 32, Ollama models 32, card errors 16, counters 32, `load_avg` 3, `errors` 64 ending in `usage/errors_truncated`) two keys of one map that publish alike are combined (counters add, pool headroom keeps the minimum) and named `keys_merged`; and each cut adds one deduped `errors` entry naming its source (`scarcity/<lane>` + `windows_truncated` / `pools_truncated`, `scarcity` + `lanes_truncated`, `hardware/<file>` + `load_avg_truncated` / `models_truncated` / `errors_truncated`); the body is strict JSON. Memoised 2 s (the encoded bytes, so a GET serialises nothing; least recently used state dirs evicted first) and single-flighted, so concurrent polls run one collect; `router.db` has a `routes(ts)` index for the window counts. A failing view answers 500 `api_error` (the exception type goes to the provider log). Opens no vendor CLI.

Open `http://<provider>:8432/dashboard` in a browser on the tailnet to see it (the page opens on its **Live** tab, described under "Live view" below; this view is its **Usage** tab): one self-contained page (no external assets, served with `Cache-Control: private, no-store`, `nosniff` and a CSP whose `script-src` is only the sha256 of its one inline script) that, when no dashboard password is set, asks for the provider token once (with a password set it opens with a login session instead: "Dashboard password" below), keeps it in the tab's sessionStorage only (in page memory, with a notice, when storage is unavailable), and every 30 s fetches `/v1/cortados/usage` with a Bearer header. It shows the view's `errors` first (every failed or absent source, e.g. `scarcity: OSError` when scarcity.json is missing, counted in the header and repeated where the empty section would be, so a missing source never reads as "no usage"), then a card per lane with its % left (stale readings greyed with their age, per-pool headroom, shared pools named, the lane's `error`), routed calls per lane/model today and over 7 days, the top S1 bands, ledger turns and tokens per lane/model, refusals by reason, child tasks by client/status/event, bot-gateway calls by client/tool/outcome, S1 health, HTTP status and latency (or its reason when down), a card per machine (CPU/GPU busy, memory, load, headroom, resident Ollama models, unavailable fields and sampler errors, sample age) and the notes. Capped lists say so; a failed poll greys the last good view and names the failure in red. A 401 forgets the token and asks again.

`GET /v1/cortados/tasks` (same token, 401 otherwise; built by `cortados_router/provider/tasks.py`) feeds the page's **Tasks** section: the latest 200 routing decisions from `router.db` (`ORDER BY ts DESC` over the `routes(ts)` index, one look-ahead row sets `truncated`; no `COUNT(*)`, no `core._db_lock`, the dashboard's read-only deadline-limited connection), each as metadata only — `task_id`, `ts`, `session_id` (the router's conversation id, not an Office tag), `lane`, `model`, `actual_model`, `band`, `degraded`, `elapsed_ms` (the recorded `turn_ms`), `request_chars`/`response_chars` (recorded sizes), `routing_kind` (`routed` / `pinned` / `unselected`) and `s1_reason`, a fixed-vocabulary summary of the recorded band, the typed S1 answers (`steps=…, work_kind=…, outward=…`) and the hard rules by category (`cheapest qualifying route`, `escalated difficulty floor`, …; a rule's text is never published, since escalation reasons and fit failures can embed user text). The `request`, `context`, `task_context`, `engine_error` and `features` columns are never read. Per-task **tokens** are the backends' reported usage summed over the routed conversation's turns (`tokens: {input, output, cache_read, cache_write}`, `tokens_status: "recorded"`); rows from before token recording, local-lane rows and conversations with no completed turn carry `tokens: null, tokens_status: "not recorded"`, never an estimate. `token_totals` sums them per window (see "Work split" under "Live view"). `sessions[]` gives, per recorded session within that window, `decisions`, `routed`, `pinned`, `unselected` and `routed_pct` = 100 × routed ÷ decisions (pins counted separately, degraded fallbacks counted as routed; the definition is in `percentage_definition` and printed on the page); `totals` is the same over the whole window and `unassigned_decisions` counts rows with no session id (never pooled into an invented session). Identifiers are validated with the Office view's rules (an id or model name holding an address or foreign characters is `null`). A missing or unreadable database is an `errors[]` entry (`router.db: absent` / the sqlite exception class), never an empty success; the page shows a failed tasks poll in red inside its section and leaves the usage view current.

### Dashboard password (instead of the token)

The dashboard can open with a password the owner sets, so the provider's owner token never has to go into a browser
(`cortados_router/provider/dashboard_auth.py`). Without a password the page asks for the token as before and shows the
hint `set a password: python3 -B -m cortados_router.provider.dashboard_auth set-password (on the Air)`.

Set it **on the Air** (the provider host), in a real terminal, from the deployed checkout, with the same `python3` the
provider runs on:

```sh
cd <the provider's checkout on the Air>
python3 -B -m cortados_router.provider.dashboard_auth set-password   # prompts twice, no echo, 12+ characters
python3 -B -m cortados_router.provider.dashboard_auth status         # set / not set, KDF, live sessions; never the hash
python3 -B -m cortados_router.provider.dashboard_auth logout-all     # end every dashboard session
python3 -B -m cortados_router.provider.dashboard_auth clear-password # back to the token page; ends every session
```

`set-password` refuses to run without a terminal unless `--stdin` is given (one line from standard input, for scripts).
It stores only a salted hash in `$CORTADOS_HOME/dashboard-auth.json` (0600, written atomically): scrypt (n=2^15, r=8,
p=1, 16-byte salt, 32-byte key) where `hashlib.scrypt` exists. **The Air's provider runs on Apple's CommandLineTools
Python 3.9, built on LibreSSL, which has no `hashlib.scrypt`**: there it records PBKDF2-HMAC-SHA256 at 600,000
iterations (about 0.17 s on the Air), names the KDF in the file and says so when it runs. A scrypt hash written by
another Python is refused by a provider without scrypt (login 500, the log says to rerun `set-password` with the
provider's own `python3`). Setting a new password or clearing it ends every session. All of these take effect on the
running provider (the files are re-read when they change); no restart.

Then open `https://air.tailb38028.ts.net:8444/dashboard` (the HTTPS address: the session cookie is `Secure`, so a plain
`http://<tailnet name>:8432` page cannot keep it; `http://127.0.0.1:8432` on the Air itself works). With a password set:

- `/dashboard` without a valid session is a small login page (a password field, no script) that posts to
  `/dashboard/login`. Failed logins are rate limited per client address (5 failures in 15 min lock that address out for
  15 min, doubling per further lockout up to 4 h; a success resets it) and globally (30 failures in 15 min from anywhere
  refuse every login until the oldest ages out, about two guesses a minute; while that holds the owner cannot log in
  either, the token still works for everything else). The address is Tailscale Serve's last `X-Forwarded-For` hop,
  trusted from loopback only. Failures are logged with the address, never the attempted password. The throttle is in
  memory: a provider restart forgets it. The route is unauthenticated, so it cannot hold a thread: a locked-out address
  gets its 429 before its body is read, the body (4 KiB at most) must arrive within 5 s of the headers or the
  connection is dropped, and at most 4 logins are handled at once (the next one is a 503 with `Retry-After`).
- A good login sets the cookie `cortados_dash` (32 random bytes; `HttpOnly; Secure; SameSite=Strict; Path=/`,
  30 days). The server keeps only its SHA-256, with its expiry and the password generation, in
  `$CORTADOS_HOME/dashboard-sessions.json` (0600), so a provider restart does not log the owner out.
  `SameSite=Strict` means a browser does not send it when the dashboard is opened from a link on another site
  (a chat app, a mail): that first load shows the login page; open the address directly or from a bookmark instead.
- **What a session can do:** the dashboard's read views only (`GET /v1/cortados/live`, `/usage`, `/tasks`, `/office`,
  with their parameters), plus the `local:switch` scope (`GET /v1/cortados/local`, `POST /v1/cortados/local/switch`,
  above). **What it cannot do:** `/v1/messages`, `/v1/responses`, count_tokens, `/v1/models`,
  `/resources`, run records, heartbeats, `/bridge/call`, or anything else; those check only the token header. A request
  that carries a token is judged on the token alone, never on a cookie beside it. The owner token keeps working exactly
  as before for every client (pulse pane, MCP, scripts); they never need a cookie.
- Every state-changing request on a session (log out, the local switch) must come from the same origin
  (`Origin`, else `Referer`: its authority equal to `Host`, or to `X-Forwarded-Host` from loopback, and its scheme the
  one the request arrived on: `http` for a direct request, `X-Forwarded-Proto` from loopback, which Tailscale Serve sets
  to `https`) **and** carry the session's CSRF token, which the page receives in a `<meta>` tag and returns in
  `x-cortados-csrf`. GET views change nothing. The login form passes the same origin check (without a token).
- The session page and every authenticated view (live, usage, tasks, office; cookie or token) are served
  `Cache-Control: private, no-store` with `Vary: Cookie, Authorization`, as are the local switch's view and POST.
- The page's **Log out** button posts `/dashboard/logout`, which deletes the session server-side and clears the cookie.

**Is the dashboard on the public internet? No.** Checked 2026-11-13 on the Air (`tailscale funnel status`, read only):
Funnel is on for `https://air.tailb38028.ts.net` (port 443) and maps only `/mcp` to the bot gateway
(`127.0.0.1:8434/mcp`, docs/GROKBOT-BRIDGE.md); `https://air.tailb38028.ts.net:8444` is **tailnet only** (Serve, `/` →
`127.0.0.1:8432`), and the provider binds `127.0.0.1:8432`. The login is hardened as if it were public anyway
(throttle, global cap, CSRF, Secure cookie), so a later Funnel change does not open it to guessing; do not funnel 8444.

### Live view (GET /v1/cortados/live)

One place to see everything CortadOS is running (#73). `GET /v1/cortados/live` (the owner token, or a client token with
the read-only `live:read` scope; 401 otherwise, `Cache-Control: no-store`) returns one metadata-only snapshot built by
`cortados_router/provider/live.py` from views that already exist: **tasks** (start_task children running, queued and
finished in the last 24 h, from one bounded read of `child-tasks.jsonl`, with the model/lane/tool the Office board saw
for the same run id and a read-only peek at a local task dir for the queued phase and workspace state; a remote task is
never asked over ssh. The section's `scope` is always `"provider host"`: a task running on another execution host writes
its events into that host's own `child-tasks.jsonl` and is absent here, so the dashboard and the pulse pane say "tasks
on <provider host> only". Tasks started from the provider host onto another host leave a remote stub in its tasks dir;
those from the last 10 h are listed as `elsewhere` (task id, host, start time), their state unknown to this view),
**conversations** (every conversation the provider holds open, from its Registry: kind — main session, child task,
subagent or untagged conversation —, model, lane, status and phase (`model turn` / `client running a tool` / `waiting
for the client`), elapsed, joined with the Office board for title, session, project and current tool; plus orchestrators
known only from heartbeats and routed one-shot calls),
**routed** (the latest 25 decisions from the Tasks view), **subscriptions** (every lane's % left per window from the
cached scarcity reading, the same builder and publish pass as the usage view, plus the lowest fresh lane), **s1** (the
memoised `/health` probe: up/down, latency; plus `guard`, the S1 latency guard's state from the S1 host's heartbeat,
#116) and **hosts** (air, studio and pro by default, `CORTADOS_LIVE_HOSTS` to
change; each with its hardware sample and its job heartbeat, or `heartbeat_state: "none"`). Every section carries its own
`as_of`, `status` and `errors`, so a failed source is said in its place and never drawn as an empty success. Never prompt
or request text, tool arguments, paths, commands, tokens or environment; it opens no vendor CLI. `hosts.provider_host` is
published only when the provider's hostname matches a known host name (an exec host's `hostnames` alias, or a name from
`CORTADOS_LIVE_HOSTS`/the defaults, exec-hosts.json or a heartbeat) or `CORTADOS_LIVE_SELF` names it, else `null`: the
raw hostname can carry the owner's name; a hardware sample from the provider's own hostname is shown under that name. A
host's hardware is the fresher of its `hardware/<host>.json` sample (read only where that directory exists; a missing one
is no error) and its fresh heartbeat's `hardware` block (marked
`source: "sample"` / `"heartbeat"`); nothing writes the sample file on its own, so in practice the heartbeat sender below
is what fills the cards. The answer is memoised for 2 s with a single flight (any number of tabs and panes cost one collect; a heartbeat
post refreshes it), and the dashboard and the pane never start a poll while the previous one is still out.

**Which main session started which task.** Every `start_task` records its origin: the `cortados-route` MCP server
derives the calling session's Office tag from `CLAUDE_CODE_SESSION_ID` (which Claude Code sets for the MCP servers a
session launches) and the machine's shared salt `~/.config/cortados/office-salt` (32 hex, 0600, created by the server at
its start; `CORTADOS_OFFICE_SALT_FILE` overrides): sha256(`<salt>:<session id>`) cut to 16 hex, the same tag
`cortados-routed-subagents` puts on the session's Office floor and `cortados-pulse` computes for its pane. With the
session's folder name and the machine's short hostname it is stored as `meta.json`'s `origin` and as
`origin_session` / `origin_project` / `origin_device` on the task's started and finished events (and in `list_tasks`);
a remote host records what the requesting machine sent. Bot-gateway tasks have `origin_session: "grokbot"`. No salt
file or no session id: `origin_session` is absent, never guessed; the raw session id is never stored. The salt is
written whole to a temp file and published with a hard link, so it is never seen empty and a racing creator's value
wins; a failed write leaves no file and the server still starts (no origins until a later start makes it). In the live view
each task carries the three fields, `tasks.origins` groups every task in the window by origin (`session` null is the
unattributed group: tasks from before this, or a server that knows no tag) with running / queued / finished counts and
up to 20 task ids, and each `orchestrator` conversation item gets `tasks` (the same counts and ids for its session;
null when the task log could not be read). `GET /v1/cortados/live?session=<tag>` narrows tasks, origins and
conversations to one session (`session_filter` names it; its task lists are filtered before the running / recent caps,
so a busy fleet cannot push a session's tasks out of its own view; counts and the other sections stay fleet-wide; a
malformed tag is 400; the provider memoises up to 16 such views side by side, `live.MEMO_KEYS`). The dashboard's Tasks panel groups running and finished tasks under their session (project, device, short
tag and whether its main loop is live), Grok Bot and an "Unattributed" group; each session's pulse pane shows its own
tasks first. One limit: the MCP server reads the session id once, at its start, so tasks started after `/clear` in the
same process keep the session it was started for.

**Tasks with no session tag (2026-11-22).** A `cortados-route` server that knows no session (no
`CLAUDE_CODE_SESSION_ID`) records a task with its machine's tag only: `origin_machine`, a keyed hash of the machine's
0600 Office salt (`sha256("<salt>:cortados:machine")[:16]`), which every task carries, tagged or not. The Claude
desktop app runs such a server: a `cortados-route` registered in its own `claude_desktop_config.json` is started by the
app (cwd `/`, no session id, no project folder) and handed to every desktop Code session too, where it shadows the
session's own server of the same name, so those sessions' tasks carried no tag and their pane said "no task started from
this session". The server now says so in `start_task`'s result (`origin_note`) and once on stderr at its start.
`GET /v1/cortados/live/session` takes an optional `&machine=<tag>` (16-64 lowercase hex; a bad one is 400) and then
also returns the tasks that carry no origin tag and exactly that machine tag, as one group of kind `untagged` (never
another session's task, the bot's, or another machine's, whatever its display name). Only a process that reads the
machine's salt can compute the tag; hostnames are display only and open nothing, and no view or tool result publishes
the tag. The pulse pane (0.6.3) computes it from the salt and lists those tasks under "started on this machine without a
session tag". Without the salt a task carries no machine tag and no session's pane shows it. Details:
`docs/PULSE-PER-SESSION.md` §5 and §11.

**The orchestrator tree** (`docs/PULSE-PER-SESSION.md`). The live view's `orchestrators` section is each orchestrating
main session (its Office tag), Grok Bot and an "Unattributed" group, each with its child tasks (nested by
`parent_task_id`, now on every task event; a task with no origin of its own takes its parent's, `origin_via: "parent"`;
tasks started onto another host are listed from their stub, which now records the origin) and under each task its
sub-sessions: the run's provider conversations (`x-cortados-run-id`), open or recently closed, with status (running /
waiting / done / failed / unknown), phase, model, elapsed and in-memory token totals. The dashboard's Live tab draws it
as a collapsible tree. `GET /v1/cortados/live/session?session=<tag>` (owner token, `live:read`, or the narrow
`live:session` scope that opens nothing else) returns ONLY that session's subtree plus S1 and host health, built
filtered before any cap (with `&machine=<tag>`, also that machine's untagged tasks, above); the cortados-pulse pane reads only
that view once its session is identified, every 30 s. The inputs every view reads alike — the child-task log, the
router.db rows of `tasks.collect` and the usage slice — are built once per `live.SHARED_INPUTS_S` (5 s) and shared by
the fleet view, the Office tree and every session view (`live.Memo.inputs`; the log's size and mtime are in its key);
the session's filter, its own peeks and stubs still run per poll, so no session view holds another's data (#187).

A host whose jobs the provider cannot see (the Mac Studio's S1 scorer and continuous training) reports them with
`POST /v1/cortados/live/heartbeat` (owner token, or a write-only `live:heartbeat` client token bound to ONE host: the
entry's `"host"` in clients.json, else the client's name; a post for any other host is 403, the owner token is never
bound; `clients add <name> --scope live:heartbeat [--host studio] --token-file <path>`):
`{"host": "studio", "ttl_s": 900, "jobs": [{"name": "s1-scorer", "state": "running", "summary": "serving v12"}]}`.
Fields are validated strictly (48 KiB body cap, 16 jobs, 40 task entries, fixed states, an 80-character summary with no address) and a
bad one is refused naming the field, never echoing its value. The board keeps 16 hosts (least recently posted out first),
but never evicts a configured host (`CORTADOS_LIVE_HOSTS` or the defaults, and exec-hosts.json's names). A heartbeat may
also carry `hardware` (cpu/gpu busy %, memory bytes, 1-min load, disk free %, chip name, sample time) and `s1` (health,
the served model's name, the pipeline's hold flags `no-promote` / `no-train-tonight` / `nightly-stop` /
`sweep-requested`, a pending candidate's reason slug) and `orchestrator` (the host's main Claude Code sessions' own
tokens, below); docs/PROVIDER-PLAN.md ("Live view") has the full schema.

A host reports a child run that ended with `POST /v1/cortados/runs/ended` `{"run_id": "<task id>"}` (owner token, or a
client token with the `run:ended` scope, which opens nothing else and is bound to one host: it ends only runs that ran
there, 403 otherwise; the owner token ends any run): the provider closes every backend of that run within
60 s and refuses its later requests. `child_tasks.py` sends it with the host's heartbeat token once the child's process
group is gone, and `task_status` says how it went (`run_ended`). Contract and rollout: docs/RUN-ENDED.md.

Backend admission (docs/BACKEND-ADMISSION.md): `CORTADOS_PROVIDER_MAX_SESSIONS` (default 128, minimum 4) bounds held
conversations and, at 255 MB each, the weight of every resident backend; `CORTADOS_PROVIDER_MIN_FREE_MB` (default 0, off)
refuses new backends below that much available memory. A refusal is a 503 with `Retry-After`; child runs' tool-less
permission-classifier queries have 8 reserved slots. `GET /v1/cortados/live` shows it all as `admission`.

**The heartbeat sender** (`cortados_router/live_heartbeat.py`, stdlib) runs on each host every 60 s from a LaunchAgent.
It reports the configured launchd jobs from `launchctl print gui/<uid>/<label>` (running / ok / idle / failed / stopped,
"pid up, 3 runs, last exit 0"), this machine's hardware (`hardware.sample()` plus the home volume's free %), and on the
Studio the S1 pipeline: which of `data/no-promote`, `data/no-train-tonight`, `data/nightly.stop`,
`data/sweep-request.json` exist (never their contents), the reason field of `data/pending-candidate`, and the scorer's
`/health` (its model name). It never sends a token, environment, path or command line; the body is checked against the
server's own validator and byte cap before it is sent (`--dry-run` prints it, `--check` checks the config and token
file only). On a provider that predates the `hardware`/`s1` blocks it falls back to the jobs-only body with both folded
into job summaries. To install it on a host:

```sh
# 1. on the PROVIDER host (the Air): mint one host-bound token per host (never printed; written 0600)
python3 -B -m cortados_router.provider.clients add studio-heartbeat --scope live:heartbeat --host studio \
    --token-file ~/.config/cortados/heartbeat-tokens/studio
python3 -B -m cortados_router.provider.clients add pro-heartbeat --scope live:heartbeat --host pro \
    --token-file ~/.config/cortados/heartbeat-tokens/pro
python3 -B -m cortados_router.provider.clients add air-heartbeat --scope live:heartbeat --host air \
    --token-file ~/.config/cortados/live-heartbeat-token          # the Air's own: already in place
# 2. copy each token to its host as ~/.config/cortados/live-heartbeat-token, mode 600, e.g.
scp ~/.config/cortados/heartbeat-tokens/studio studio:.config/cortados/live-heartbeat-token
ssh studio chmod 600 .config/cortados/live-heartbeat-token
# 3. on each host, from its checkout (the provider reads clients.json fresh: no restart needed for the token)
scripts/install_live_heartbeat.sh studio      # s1 block on; jobs = every loaded com.cortados.* label there
scripts/install_live_heartbeat.sh air         # provider, bot gateway, archive cleanup: whatever is loaded
scripts/install_live_heartbeat.sh pro --orchestrator   # the owner's main sessions + a gui exec host (host "here")
```

Every heartbeat also carries the host's own recent start_task children (the `tasks` block, #118; `--no-tasks` turns it
off): a task started with host "here" on the Pro, or run on the Studio, logs only in that host's
`~/.cortados/child-tasks.jsonl`, and reaches the live view's orchestrator tree (the pane's "This session", the
dashboard's Orchestrators panel) only this way, under the session whose origin tag started it. Metadata only: task id,
origin tag, title, state, model and lane when logged, start and end times, parent task, workspace state. On a gui exec
host the default label sweep skips the per-task LaunchAgents (`com.cortados.task.<id>`). Deploy after the merge: `git
pull` on each host whose sender is installed (the Air, the Studio; their configs need no change, absent `tasks` is on),
restart the provider so it accepts the block (an older provider gets the body without it), and install the Pro's
sender as above (mint `pro-heartbeat` on the Air first, step 1).

The helper writes `~/.config/cortados/heartbeat.json` (host, provider URL — `--provider-url`, else the host's existing
`~/.config/cortados/provider-url`, else loopback —, token file, labels — `--labels a,b` to choose —, checks; an existing
file is kept unless `--force`), checks it with the sender, writes `~/Library/LaunchAgents/com.cortados.live-heartbeat.plist`
(built with `plistlib`, so any path is written as it is; no secret in it) and loads it with `launchctl bootstrap`.
`--dry-run` prints both files and changes nothing. Its log is `~/.cortados/live-heartbeat.out` (one line per failed post;
a 403 there means the token is bound to another host). Remove: `launchctl bootout gui/$(id -u)/com.cortados.live-heartbeat`
and delete the plist; revoke the token with `clients remove <name>`.

**Work split** (how much the owner's main sessions do themselves vs hand to CortadOS, in tokens). Routed side: the
provider adds each backend turn's reported usage (Claude CLI `result.usage`, Codex app-server `tokenUsage` delta;
input, output, cache read, cache write) onto the conversation's `routes` row in router.db (`core.log_tokens`; columns
`tok_input`, `tok_output`, `tok_cache_read`, `tok_cache_write`, `tok_turns`, `office_session`, added by an additive,
idempotent migration in `core._db`; older rows stay NULL = not recorded), tagged with the client's
`x-cortados-session`. The anthropic-api credit lane writes the same row through the same `_log_turn_tokens`
primitive (#168): a routed API-lane turn's tokens and Office tags join a session's work split exactly like a
CLI-lane turn's (the stateless `api/<model>` pin path has no conversation and so no `routes` row to tag).
`GET /v1/cortados/tasks` carries per-row `tokens` and `token_totals`; the live view's
`routed.totals.tokens` has them per window (24 h, 7 d), overall, by session tag and by lane/model. Orchestrator side:
`cortados_router/orchestrator_usage.py` sums the main sessions' own `message.usage` from `~/.claude/projects/*/*.jsonl`
and their subagents' `<session>/subagents/*.jsonl` (an Agent-tool subagent on a direct model is the main session's own
spend: counted on its session and again in a per-window `subagent` sub-total; child-task folders, the provider's own
headless CLIs — the Claude lane's `cortados-bridge-*/work` and the search lane's `cortados-search-*` scratch dirs,
whose transcripts land in the same folder on the provider host and whose turns router.db already has
(`provider_bridge_files`) — and messages served by the provider — `cortados`, `sub/…`, `api/…` — excluded;
deduplicated by message id) and the heartbeat sender posts it as an `orchestrator` block (metadata only: Office session tags, never a raw session id, path or text; rescanned every 5 min).
Turn it on where the main sessions run: `scripts/install_live_heartbeat.sh air --orchestrator --force` (or add
`"orchestrator": {}` to heartbeat.json). Check by hand: `python3 -B -m cortados_router.orchestrator_usage`. The live
view's `work_split` section joins the two by session tag; % routed = routed fresh ÷ (orchestrator fresh + routed
fresh), fresh = input + output + cache writes (cache reads are shown beside it). The definition is published in the
section and shown on the dashboard's Work split panel. A heartbeat that would exceed the server's byte cap is sent
without its `orchestrator` block (said on stderr) rather than not at all.

**Per-session work split (#127).** For each main session: native = its own transcript tokens (main loop plus direct
subagents) per model, and routed = every routed call attributed to it, per lane/model and per hand-over kind (child
task, routed subagent, route_task), each with input, output, cache read and cache write kept apart; % routed is given
on fresh tokens (`routed_pct`) and on all tokens (`routed_pct_all`, which long native sessions' cache reads dominate).
Attribution uses only keys the provider observed on the requests: the routes row now also records `office_origin`
(`x-cortados-origin`, which a child runner sends with its task's origin, inherited by nested tasks), `office_run`
(`x-cortados-run-id`) and `office_via` (`x-cortados-via: route_task`, sent by `route_task` together with the
session's own `x-cortados-session`). A child run is attributed by its origin, else through the provider host's own
task log (`origin_session`, then the `parent_task_id` chain), never by its own `x-cortados-session` (the
cortados-route server's random per-process tag); a run neither names is counted as unattributed. The native side's
tags are now under the machine's shared Office salt (`~/.config/cortados/office-salt`), the one task origins,
route_task and the pulse pane use; before #127 the sender hashed with the routed-subagents mod's store salt, so its
tags matched nothing. When the mod's store salt also exists the sender adds the session's tag under it as
`session_alt` (the mod used it for sessions that began before the shared file existed), and the join takes either.
A tag found on one side only is published as `native only` / `routed only`. A routed tag is attributed to at most one
native row, so overlapping claims never count its tokens twice: a claim on `session` beats one on `session_alt`, then
the most recently active row wins, then the host name; a losing row lists the tag's role in `conflicts` (the section
counts them in `tag_conflicts`). The live view's `work_split.sessions`
rows carry it (`match`, `matched_on`, per window `native`, `routed`, `routed_pct`, `routed_pct_all`), the dashboard's
Work split panel has a per-session table, and `GET /v1/cortados/live/session` carries the asking session's own row
only (`work_split.row`, selected before every display cap: the routed read keeps every session tag and every
pending child run, the 100-tag cap applies only to the published routed totals and the 40-row cap only to the fleet
table, and the heartbeat sender keeps the sessions active in the last 30 min ahead of its 30-row token ranking; and `notes` on what is partial: no native report, a stale heartbeat, unreadable transcripts,
routed tokens not recorded), which the pulse pane draws, under its `d` details, as one line plus a `w` breakdown.

The dashboard's **Live** tab reads it every 5 s while the tab is visible: an overview strip (running tasks, active
conversations, S1 health, the lowest subscription, host heartbeats), the Tasks panel (running first, elapsed ticking each
second, then the last 24 h), Conversations, Routed calls, Subscriptions (% left bars per window, stale readings hatched)
and Hosts (heartbeat jobs, CPU/GPU busy, memory, disk; on the S1 host its served model, hold flags and pending
candidate, also summarised on the S1 line). Light and dark themes (the system's, or pinned with the Theme button),
and it fits a phone. The `cortados-pulse` pane (0.6.4) beside the chat shows five things by default: this session's child
tasks one line each (title, host, model, state, elapsed; running first, then the last three finished, and this machine's
untagged tasks under their own heading), the local Pro model (on/off and why), the subscriptions (the lowest left and
any that are out), S1 (up/down and median latency) and the link to this page; `d` opens the rest (work split,
sub-sessions, usage, every lane, the local nodes, devices, the hosts' jobs).
A scoped reader token: `python3 -B -m cortados_router.provider.clients add phone --scope live:read --token-file <path>`.
