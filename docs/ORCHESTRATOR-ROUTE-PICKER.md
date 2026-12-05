# Orchestrator route picker (design; steps 0–8 built)

**Owner amendment 2026-12-02 (#170): no model pins unless the owner names the model.** Model picks below are
owner controls, not permission for a sub-orchestrator to pin workers. Depth ≥ 1 cannot set `start_task.orchestrator`
or `route_task.model` except unset/`cortados`; use `review_of`/`exclude_models`. Everything else uses S1 band and
scarcity across all vendors. Child bare Claude ids become family band hints (side queries at least Sonnet); explicit
owner pins remain `sub/<model>`. All six launcher model defaults now use `cortados`; historical spike settings below
record the older version, not today's launch configuration.

Status (2026-11-25): step 0 (the spike, §3.1 and §1.3) is done; steps 1–3 (parser, selection, identity; branch
`orchestrator-route-picker`, review fix rounds 1–2 applied) are built to the owner's §8 answers (§8.1):
`routing.route_pick` / `resolve_pick` / `Pick`, `routing.choose(route_pick=…)` with `pick_shortfall` (E3),
`pick_refusal` (E2) and `pick_notice`, and the server's identity on the pick label; tests in `tests/test_route_pick.py`.
Steps 4–6 (branch `route-picker-launcher`) are built: the options view `provider/route_options.py`
(`tests/test_route_options.py`), the `route_pick` column, labels and view fields (`tests/test_route_pick_views.py`), and
the launcher's menu and flags in `session.py` (`tests/test_session_route.py`); what was built where it differs from
the text below is in §7 "Built on 2026-11-25". Step 8 (branch `local-orchestrator`, on `route-picker-launcher`) is built:
the local orchestrator (§5 "Built", `routing.choose_local_pick`, the `orchestrator` profiles in `effect_boundary`, the
client hook on every marked call; tests in `tests/test_local_orchestrator.py`). Step 7 (2026-12-03, branch
`wip-150-route-command`, #150) is built: the mod's read-only `/route` (`runRouteCommand` in the routed-subagents
`register.ts`, tests in its `route.test.ts` and `route-real.test.ts`); not tried in a live desktop session
(`docs/ROUTE-COMMAND-HANDBACK.md`), and the launcher-session mini mod was not built. Step 9 is not built. Sections below that say
"recommended" or "[ESCALATE]" were written before §8.1; where they differ, §8.1 and §4.3–4.4 hold.

Owner request, 2026-11-24 (condensed): whenever a new Claude Code session starts, let me pick the route of the
orchestrating (main-loop) session instead of a hard-coded band or model:

1. pick a band (R1–R4) or "local";
2. see every model that band can use, and multi-select any of them;
3. the router picks among only the selected models by scarcity, across every account and lane that serves them
   ("Opus 5.5" can run on account A's Opus or account B's Opus; "local" means a local model such as Qwen on the Pro or
   the PC orchestrates);
4. "any route" (free S1 routing) and "any capable model in this band" are options too.

This document is a design. Nothing in it is built. Every statement about existing behaviour cites `file:line` on
`origin/main` at `60febb6` unless it names another commit. Open questions for the owner are marked **[ESCALATE]** and
collected at the end with a recommended default each.

---

## 0. What exists today (the starting point)

### 0.1 The band window (merged 762a5c4)

- The launcher routes the main loop through S1 only with `--orchestrator cortados`; the window rides on the main loop's
  model name, `--model cortados@<window>` (`cortados_router/session.py:85-102`, `build_argv` at `session.py:443-447`).
  The default window was `R4` at `60febb6`; main's default is `R3` since `9c76d14` (branch `band-window-r3-default`,
  commit `4717cde`), which this branch is rebased on.
- Why R3: R4 has no index floor of its own (`core.py:334`: `floor = val(band) if band in refs and band != "R4"`), so
  an R4 window required only the D-interpolated index and let easy turns fall to Haiku-class models (`4717cde`'s
  message and its `docs/ROUTER-DESIGN.md` §13 hunk). R3 is a **minimum index, not a list**: every model whose index
  clears R3's reference for the turn's use case is a candidate, and the cheapest wins (README on `4717cde`).
- The provider reads the window from `x-cortados-band` or the `cortados@` model name on **every** request
  (`provider/server.py:3662-3672`, `provider/routing.py:121-155`); the two must agree; an invalid window is a 400.
- The window is part of a conversation's identity: the route stores it under `ASKED_WINDOW_KEY`
  (`server.py:2075`, set at `server.py:3154`), `_in_window` matches only conversations of the same window
  (`server.py:457-468`), and a request whose history belongs to another window opens a new conversation seeded with
  that history (a Fork; `server.py:1327-1346`, join gate `server.py:1494-1506`). A `sub/` pin is in every window
  (`server.py:468`).
- Claude Code sends the main loop's `--model` only on main-loop requests; subagents are forced to `cortados` and side
  calls now use `cortados` too (#170; the 2026-11-23 capture used a Haiku pin, superseded).
  Changing the window mid-session with `/model cortados@R3` re-routes from the next turn at the cost of the backend's
  prompt cache (`README.md:378-380`).
- Child tasks launch with `--orchestrator-band any` and keep free routing (`child_tasks.py:1526-1528`).
- The routes row records the window in `routes.band_window` (`core.py:1644`, written at `core.py:1725-1726`, cut to 8
  characters) and as `band window …` rules; the Tasks view labels them (`provider/tasks.py:113-134`).

### 0.2 How the provider chooses a route

- **Once per conversation.** "The route is chosen once, for the whole conversation: switching models mid-conversation
  would lose the CLI session and its prompt cache" (`server.py:3115-3116`). S1 scores the conversation's **first** user
  message (`routing.py:203-209`). So for a main loop, "the router picks" means: at the opening turn, and again only when
  a request forks or rebuilds a conversation.
- **Candidates.** `core.scored_candidates` lists every model of `model-scores.generated.json` × every reach row
  (`core.py:341-368`), expanded per Claude account (`core.py:448`). The provider then restricts them to the pairs it can
  serve: `routing.served_routes` keeps only `SERVED_PROVIDERS = ("claude-cli", "codex-cli")` (`routing.py:68`,
  `routing.py:181-195`; `openai-codex` rows are served as their `codex-cli` clone, `routing.py:72`), expands Claude
  pairs across accounts (`routing.py:193-194`), and adds the API credit lane's Claude pairs when the request may take
  them (`routing.py:799`). `core.resolve` filters its candidates to that allowlist (`core.py:1242-1248`).
  Consequence: **Cursor, Antigravity and local rows are never provider candidates.** (The `4717cde` README hunk says an
  R3 window can pick "Sonnet 5.5 through Cursor"; Sonnet 5.5's only reach row is `cursor-cli`, so that holds for a shadow
  `core.py decide`, which has no allowlist, not for the provider. The picker below lists only served routes, so it
  cannot show a model the provider would never run.)
- **Requirement.** `core.required_index` interpolates over D through the knots and floors at the band's reference,
  except R0 (0) and R4 (no floor) (`core.py:319-338`). When **no** available candidate reaches it, the strongest
  available is taken and the rule says so (`core.py:1347`, `core.py:1565`).
- **Gates and ranking inside resolve.** Context fit is hard (`core.py:1276-1293`); spent pools and refusing vendors are
  `ok=False` (`core.py:835-847`, `candidate_health`); the interactive face floor (general ≥ 50, local exempt;
  `core.py:1407-1411`); native-first for secondary sources (`core.py:1414-1429`); reserve accounts
  (`core.py:1430`); the frontier rule for hard planning/research/code (`core.py:1442-1465`); the switching margin
  (`core.py:1501-1519`); stickiness; the underused-frontier rule (`core.py:1536-1563`).
- **Hard rules.** An outward request is floored at blast radius 3 (`core.py:1140-1142`), which keeps its band over a
  window's max (`core.py:1171-1173`). A degraded scorer never defaults to Claude: the provider strips Claude and API
  pairs from the allowlist (`routing.py:212-226`). Sensitive and local moves run **after** select
  (`routing.py:876-887`).
- **Pins.** `sub/<model>` skips S1 and the band and chooses among that model's accounts by the static ranking
  (`routing.py:509-651`). A local pin goes through `_choose_local` (`routing.py:654-695`). A friendly name resolves
  through `resolve_pin` (`routing.py:394-433`); `SUB_ALIASES` holds `opus`, `sonnet`, `haiku`, `fable`
  (`routing.py:267-268`).
- **Exclusions** are the closest existing mechanism to a model set: `x-cortados-exclude-model` removes every allowed
  pair of a named model before select (`routing.py:801-815`), and a refusal it caused becomes a 400 instead of a 503
  because "a 503 would have the client CLI retry until it timed out" (`routing.py:853-867`).

### 0.3 The bands and models today (table v23)

Reference indexes (`tables/model-scores.generated.json`, `reference_index`): general R1 13.3, R2 52.8, R3 79.6, R4 91.2;
code R2 47.9, R3 66.2, R4 78.5; planning R2 50.8, R3 76.1, R4 87.4. `band_references` (`tables/routing-table.json`,
`tiering.band_references`): R3 = Opus 5, Sol 5.6, Sol 6.1; R4 = Fable 5.1, Astra.

Served models (claude-cli / codex-cli rows only) and the bands whose general reference they clear:

| model (family) | general | code | planning | ceiling | served on | ≥ R4 | ≥ R3 | ≥ R2 |
|---|---|---|---|---|---|---|---|---|
| gpt-6-astra | 100.0 | 78.5 | 100.0 | yes | codex | ✓ | ✓ | ✓ |
| claude-opus-5-5 | 99.8 | 100.0 | 97.7 | yes | claude A, claude B, api credit | ✓ | ✓ | ✓ |
| claude-fable-5-1 | 91.2 | 84.0 | 87.4 | yes | claude A, claude B, api credit | ✓ | ✓ | ✓ |
| gpt-6.1-sol | 90.1 | 66.2 | 88.8 | no | codex | | ✓ | ✓ |
| claude-opus-5 | 81.5 | 76.3 | 82.4 | no | claude A, claude B, api credit | | ✓ | ✓ |
| gpt-5.6-sol | 79.6 | 67.0 | 76.1 | no | codex | | ✓ | ✓ |
| gpt-6-sol | 73.6 | 57.6 | 71.6 | no | codex | | | ✓ |
| gpt-5.5 | 73.0 | 57.5 | 66.2 | no | codex | | | ✓ |
| gpt-5.6-terra | 65.7 | 54.7 | 62.2 | no | codex | | | ✓ |
| claude-sonnet-5 | 52.8 | 47.9 | 50.8 | no | claude A, claude B, api credit | | | ✓ |
| gpt-5.6-luna | 50.2 | 49.9 | 44.8 | no | codex | | | |
| gpt-6-luna | 47.4 | 44.9 | 43.9 | no | codex | | | |
| claude-haiku-4-5 | 13.3 | 14.2 | 6.1 | no | claude A, claude B, api credit | | | |

(Account B and the API lane appear only when configured: `routing.py:189-194`, `routing.py:1025`.) Local models with a
published proxy index: `qwen-27b` (thinking off) general 16.7, `qwen-27b-think` 38.8 (`model-scores.generated.json`
`local_models`); the Pro's other models and the PC's Qwen3.6-35B-A3B are pin-only (`tables/local-models.json`
`index_proxies.not_mapped`).

---

## 1. Picker UX per entry point

### 1.1 The vocabulary the picker offers

| choice | meaning | wire (§3) |
|---|---|---|
| **any** | free S1 routing, no window, no model set (today's `--orchestrator-band any`) | `cortados` |
| **band only** | today's window: S1's band clamped into it, any served model clearing the requirement | `cortados@R3` |
| **any capable model in a band** | the model set = every served model whose general index clears the band's reference, resolved at conversation open; scarcity picks among them | `cortados@R3:*` |
| **selected models in a band** | the model set = the owner's selection; scarcity picks among their accounts and lanes | `cortados@R3:claude-opus-5-5+gpt-6.1-sol` |
| **local** | a local model orchestrates (§5) | `cortados@local` or `cortados@local:qwen-27b` |
| **one pinned model** | today's `--orchestrator opus` etc., unchanged (`sub/`, no S1) | `sub/claude-opus-5-5` |

`R3` and `R3:*` differ on purpose. `R3` keeps today's semantics (a floor on the index; R4 has no floor, `core.py:334`).
`R3:*` is a **list**: only the models listed for R3 are candidates, which is what the owner asked for and what the R4
default lacked. With a list, an R4 pick (`R4:*` = Astra, Opus 5.5, Fable) can never fall to Haiku.

### 1.2 Terminal launcher (`python3 -m cortados_router.session`)

**Interactive prompt** (only when stdin and stdout are a TTY and no route flag was given), shown before `os.execvpe`
(`session.py:529`):

```
CortadOS: route for this session's main loop        [Enter = last: R3 · Claude Opus 5.5 + GPT-6.1 Sol]
  1 R1   2 R2   3 R3   4 R4   5 local   6 any (S1 routes freely)   7 pin one model
> 3
R3 models (general index ≥ 79.6; state from cached readings, no vendor CLI opened)
  [x] 1 Claude Opus 5.5   claude A 62% left · claude B 40% left · API credit $142 left
  [x] 2 GPT-6.1 Sol       codex 71% left
  [ ] 3 GPT-6 Astra       codex 71% left                        frontier
  [ ] 4 Claude Fable 5.1  claude A Fable week 12% left · claude B spent      frontier
  [ ] 5 Claude Opus 5     claude A · claude B · API credit
  [ ] 6 GPT-5.6 Sol       codex 71% left
  a = any capable R3 model     b = band only (today's R3 window)
  numbers toggle, Enter accepts
> 
→ claude --model cortados@R3:claude-opus-5-5+gpt-6.1-sol
```

- The list comes from a new provider view, `GET /v1/cortados/route-options?band=R3` (§2), with a 2 s timeout. If the
  provider does not answer, the launcher says so in one line and offers only the last pick, the band choices and
  typed model names (validated by the provider on the first request; an unknown name is a 400 then).
- **Flags** for non-interactive use: `--route <pick>` with the grammar of §3 without the `cortados@` prefix
  (`--route R3:opus+sol`, `--route R4:*`, `--route R3`, `--route any`, `--route local:qwen-27b`), `--route last`, and
  `--no-route-prompt`. The existing `--orchestrator` / `--orchestrator-band` keep working; `--route` conflicts with
  them and is refused when both are given. Friendly names (`opus`, `sol`) are resolved by the launcher through the
  provider's list into table ids before they are written into the model name, so the wire carries canonical ids only.
- **Remembered last choice:** `~/.config/cortados/route-pick.json` (`{"pick": "R3:claude-opus-5-5+gpt-6.1-sol",
  "saved_at": …}`), 0600, written only after an interactive pick, under the same directory rules the launcher already
  enforces for its settings directory (`session.py` `write_settings`: 0700, no symlinked ancestors, owned by the user).
  Enter with no saved pick uses today's default (`--orchestrator fable`, `session.py:33`) — whether the default
  should become a routed pick is **[ESCALATE] E1**.
- **Never prompts** without a TTY, with `--print-env`, or under a child task (child tasks pass
  `--orchestrator-band any`, `child_tasks.py:1528`, and run headless).

### 1.3 Claude Code desktop app

What the repo shows a mod can do (the `cortados-routed-subagents` mod, `integrations/claude-mod/cortados-routed-subagents/hooks/register.ts`):

- events: `session.start` (`register.ts:3017`), `session.end` (`:3010`), `prompt.submit` (`:2897`), `prompt.compose`
  (system-prompt sections, `:3112-3120`), `tool.call` (`:2424`, `:2850`), `turn.start` / `turn.complete`
  (`:2923`, `:2940`), `prompt.attachment` (`:2956`), `command.run` (`:3050`, `:3074`, `:3109`);
- host APIs: `$.command.register` (slash commands registered at session start, `:3032-3046`), `$.ui.toast`,
  `$.ui.status`, `$.store`, `$.http.fetch` (`:2370-2372`), `$.session.id` (`:3082`), `$.process.run`.

**Nothing in the repo shows a mod changing the main loop's model, base URL or request headers.** And the repo states
that pointing a whole session at the provider needs the Claude Code CLI, not the desktop app (`README.md:1262`;
`README.md:435`: the whole-session launcher is "terminal Claude Code only"). The mod's own description says "The main
session stays on direct Claude" (`.claude-plugin/plugin.json`, `description`).

So in the desktop app **the main loop is not routed at all today**, and a picker there has nothing to steer. The design:

- **D-spike (step 0, §7):** check (a) whether desktop Code sessions honour `env.ANTHROPIC_BASE_URL` / a custom model
  from a settings file, and (b) whether the mod host API offers any way to set the session's model. Neither is assumed.
  **Result (2026-11-24, §3.1 "Spike"): no to both.** Desktop sessions take their provider from the app and ignore a
  settings-sourced base URL; the mod API can read the session's model but not set it.
- Until the spike says yes, the desktop gets a **`/route` command** in the mod (registered at `session.start` like
  `/cortados-local`, `register.ts:3043`) that shows the options view and says, in one line, that this session's main
  loop runs on direct Claude and that a routed main loop needs the terminal launcher. It changes nothing.
- If the spike says the desktop can run a whole session on the provider, `/route` shows the same list as the launcher
  and prints the exact `/model cortados@…` line; if the host API can set the model, `/route` applies it directly.
  **[ESCALATE] E9** (how much desktop work is wanted before the spike).

A Claude Code `SessionStart` settings hook (a command hook, not a mod) is not used anywhere in the repo; nothing here
shows it can prompt the user or change the model, so it is not relied on.

### 1.4 Changing the pick mid-session

- **Terminal:** `/model cortados@R3:claude-opus-5-5` (Claude Code's own command; already the documented way to change a
  window, `README.md:378-380`). The launcher turns the routed-subagents mod off for its sessions (`session.py:319`,
  `README.md:406`), so a mod `/route` is not available there unless a small separate mod is enabled for launcher
  sessions; it would only print the `/model` line (no evidence a mod can set the model). Recommended: the launcher
  prints the exact `/model` spellings of the current pick's neighbours (e.g. "widen: `/model cortados@R3:*`") at start.
- **What a change costs.** The pick is part of the conversation's identity (§3.4), exactly like the window today: the
  next request opens a **new backend conversation** seeded with the history it carries (Fork). That costs (1) the
  backend's prompt cache, (2) the new route re-reading the whole history on its first turn, and (3) a 413 if the
  history does not fit any selected model's context (`core.py:1280-1282`; pins: `routing.py:570-586`). Nothing is
  lost on the client side; switching back later forks again (it does not return to the first backend, whose
  conversation is reaped on its own schedule).

### 1.5 Other clients

- **Codex** (`/v1/responses`): it cannot use `sub/` pins (`README.md:1262`) and has no subagents to separate, so it
  takes the pick as a header, `x-cortados-pick: R3:gpt-6.1-sol+gpt-6-astra` (§3.3), from its provider config. No
  interactive picker (Codex owns its own UI); a `--route`-style helper that prints the config line is enough.
- **Grok / bot gateway:** bots never pick models ("model pins refused (routed only)", `docs/GROKBOT-BRIDGE.md:23`).
  Out of scope.
- **Child tasks** (`start_task`): unchanged, free-routed (§4.6).

---

## 2. The model list per band

New owner-token view `GET /v1/cortados/route-options?band=R3` (also `band=local`), metadata only. It reuses what the
router already computes and **opens no vendor CLI**: readings come from the cache (`core.subscription_readings`,
cache-only by design, `core.py:850-856`; `core.lane_health(refresh=False)`, `core.py:835`), never
`lane_health()`'s default `refresh=True`.

For a cloud band:

1. Families: every model of `model-scores.generated.json` with at least one reach row in `routing.served_routes`
   (`routing.py:181-195`) plus the API lane's Claude pairs (`routing.api_lane_pairs`, `routing.py:1025`).
2. Listed for band B when `index.general ≥ reference_index[B].general`. For R0 every served model (R0's requirement is
   0, `core.py:336-337`). Each row also carries the use cases where it falls **short** of B's reference (e.g. a model
   clearing R3 general but not R3 code), so the owner sees that S1 may judge it too weak for some turns (§4.3).
3. Models below the interactive face floor (`selection.interactive_min_general_index` = 50, `core.py:1407-1411`) are
   shown greyed with "below the face floor: never chosen for an interactive turn" (gpt-6-luna, claude-haiku-4-5).
4. Per model, its routes grouped by lane and account: `claude-cli` (A), `claude-cli#b` (B), `anthropic-api`,
   `codex-cli`, each with `state` (`ok`, `spent`, `refusing`, `unread`), the tightest window's percent left and reset
   time, `reserve` (accounts config), and pool notes (Fable is sized by the all-models week, ROUTER-DESIGN §12).
5. Flags: `ceiling` (frontier), `secondary` (another vendor's copy; none among served routes today).
6. Not listed: Cursor, Antigravity, and local rows (never provider candidates, `routing.py:68`), with one summary line
   naming how many models were left out and why, so "where is Sonnet 5.5?" has an answer.

For `band=local`:

- Every local pin of `local_lane.pins()` (`local_lane.py:800`) with its node, alias, tag, `context_length`, published
  proxy index if any, and live state from the node's gate (`provider/local_switch.py` `GET /v1/cortados/local`:
  switch, `allowed` + reason, power, models loaded; `local_switch.py:1-8`, `:28`), plus the `/api/tags` probe
  (`local_lane.probe`, `local_lane.py:874`): `available`, `switch off`, `on battery`, `node unreachable`,
  `not listed on the node`, `busy`. A local config clash (`routing.local_clashes`, `routing.py:436-449`) is shown as
  the misconfiguration it is, never guessed around.

Freshness: each section carries `as_of`; readings older than the scarcity cache's own staleness limit are shown as
"unread", not as a number.

---

## 3. The wire format

### 3.1 Constraints

- Claude Code sends the main loop's `--model` string as given; `cortados@R1-R2` survived unchanged on the main loop and
  did not reach subagents (`README.md:354-357`). So the characters `@` and `-`, letters and digits are proven.
- `:` and `+` survive `--model` unchanged, and `*` too (step 0 below). The `~` fallback spelling is not needed and
  is not part of the grammar.

#### Spike (step 0, 2026-11-24)

Method: Claude Code 2.1.330 (`claude -p`, and a `--input-format stream-json` session for `/model`) with
`ANTHROPIC_BASE_URL=http://127.0.0.1:18765`, a throwaway capture server on loopback that answers the Messages API
itself (a canned text reply, or one `Agent` tool call to make a subagent), a throwaway `CLAUDE_CONFIG_DIR`, a dummy
token and the launcher's subagent variables (`CLAUDE_CODE_SUBAGENT_MODEL=cortados`, `…_FORCE=1`,
`ANTHROPIC_SMALL_FAST_MODEL=sub/claude-haiku-4-5`). No real model was called, no subscription spent, `~/.claude` not
read or written.

Captured `model` of each request (`POST /v1/messages?beta=true`):

```
--model 'cortados@R3:claude-opus-5-5+gpt-6.1-sol', a prompt that makes the main loop start one subagent:
  cortados@R3:claude-opus-5-5+gpt-6.1-sol   tools 12   (main loop, turn 1: answers with an Agent tool call)
  cortados                                  tools 8    (the general-purpose subagent)
  cortados@R3:claude-opus-5-5+gpt-6.1-sol   tools 12   (main loop, turn 2: the tool result)
--model 'cortados@R4:*'                   -> cortados@R4:*
--model 'cortados@local:qwen-27b'         -> cortados@local:qwen-27b
--model 'cortados@R3~claude-opus-5-5~gpt-6.1-sol' -> unchanged too (the unused fallback)
```

So `:`, `+` and `*` reach the provider unchanged on every main-loop request, the subagent sends plain `cortados`
(E7 holds with no extra work), and Claude Code prints `[claude-code:unrecognized_model] {"model":"cortados", …}` for the
subagent but sends it all the same.

**Claude Code reads family words in a custom model name.** The same prompt under different names (main-loop request):

| `--model` | `max_tokens` | `thinking` | `output_config.effort` | betas beyond the common set |
|---|---|---|---|---|
| `cortados@R3` (no family word) | 32000 | adaptive | high | `mid-conversation-tool-changes`, `inline-tools`, `effort` |
| `cortados@R3:gpt-6.1-sol` | 32000 | adaptive | high | same as above |
| `cortados@R3:claude-opus-5-5+gpt-6.1-sol` | 128000 | adaptive | **medium** | above + `per-turn-control` |
| `cortados@R3:claude-fable-5-1` | 64000 | adaptive | high | above + `per-turn-control` |
| `cortados@R3:claude-sonnet-5` | 64000 | adaptive | high | `effort` only (no `mid-conversation-tool-changes`, `inline-tools`) |
| `cortados@R3:claude-haiku-4-5` | 32000 | **enabled, budget 31999** | none | none of the three |

What it changes here: the CLI backends (`bridge.py`, `codex_bridge.py`) never read the client's `max_tokens`, effort,
thinking or betas (a Codex route's effort comes from the route), so a pick's name changes nothing a CLI lane runs. The
API credit lane relays the body verbatim, so there a pick naming `opus` sends Opus's own `max_tokens` and effort, which
matches the model that runs. The one visible cost is a `haiku` pick: Claude Code then drives the main loop as a Haiku
client (no inline tools, no mid-conversation tool changes). Recorded as **[ESCALATE] E11**.

`/model` mid-session (a `--input-format stream-json` session started with `--model cortados@R3`; messages "first turn",
`/model cortados@R3:claude-opus-5-5+gpt-6.1-sol`, then a prompt that starts a subagent):

```
cortados@R3                               tools 12  msgs 2   (turn 1)
                                          -> Claude Code: "Set model to `Opus 5.5` for this session only"
cortados@R3:claude-opus-5-5+gpt-6.1-sol   tools 0   msgs 1   (a tool-less call right after /model)
cortados@R3:claude-opus-5-5+gpt-6.1-sol   tools 12  msgs 5   (turn 2: the main loop, whole history)
cortados                                  tools 8   msgs 2   (its subagent)
cortados@R3:claude-opus-5-5+gpt-6.1-sol   tools 12  msgs 7, 9 (the main loop's next requests)
```

So a `/model` change carries the pick unchanged from the next request, and only on the main loop. Two side effects:
Claude Code names the session's model after the first family word it finds ("Opus 5.5" for this pick; E11), and
right after `/model` it sends one tool-less request under the new name. The provider routes that as a one-shot
(`one_shot`, its own throwaway CLI) under the new pick, as it already does for `/model cortados@R3`.

Desktop (read-only: the installed Claude app 7.37095.0 and its bundled CLI 2.1.330 were read, nothing was changed or
restarted):

- The app starts a Code session's CLI with its own `ANTHROPIC_BASE_URL` (its API host), `ANTHROPIC_AUTH_TOKEN`,
  `ANTHROPIC_API_KEY` and `ANTHROPIC_CUSTOM_HEADERS` blanked, and its own OAuth token (`app.asar`, the session env
  builder). The CLI then refuses settings-sourced provider settings for such a session: "this session's provider
  routing is managed by the host (CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST or a host-auth-callback marker), so
  settings-sourced provider/auth configuration does not apply", and "sessions that Claude Desktop starts don't take
  this variable from this settings source". **A settings `env.ANTHROPIC_BASE_URL` does not route a desktop Code
  session**, so a custom `cortados@…` model has nothing to reach there.
- The mod host API has no model setter: `$.session.model` is a getter (`model: () => o("session.model", {})`), and
  `$.model` offers only `complete`, `classify` and `fork` (side calls on the session's own model).
- So E9 stands as decided: the desktop gets the read-only `/route` (step 7), which says that a routed main loop needs
  the terminal launcher.
- Bounded: at most 8 models and 128 characters after `cortados@`, the same cap as pin names (`routing.py:276`,
  `PIN_NAME_MAX`) and the exclusion header (`server.py:440`, `:445`).
- Identity-safe: the canonical label (§3.4) is built only from band names and table model ids, never from client text,
  so it can be logged and shown in the views as metadata.

### 3.2 Grammar (ABNF; case-insensitive)

```
pick-model   = "cortados@" pick                     ; Anthropic wire, main loop's model name
pick-header  = pick                                 ; x-cortados-pick, both wires
pick         = cloud-pick / local-pick
cloud-pick   = window [ ":" model-set ]
window       = band [ "-" band ] / "any"            ; today's grammar, core.parse_band_window (core.py:1083-1090)
band         = "R" ("0" / "1" / "2" / "3" / "4")
local-pick   = "local" [ ":" local-set ]
model-set    = "*" / model *7( "+" model )
local-set    = model *7( "+" model )
model        = 1*64( ALPHA / DIGIT / "." / "-" / "_" )
```

Rules on top of the grammar:

- `cortados@R3` (no `:`) is exactly today's window, parsed by the existing `band_model_window` / `parse_band_window`
  path (`routing.py:121-155`, `core.py:1083-1090`), so every existing session and test is unchanged.
- `any:<models>` is a model set with no window (S1's band, restricted to the set). `any:*` is refused (it means
  `cortados`).
- Each `model` resolves to one served model id: exact table id or reach id first (release date optional, as
  `model_key`, `routing.py:324-327`), then a `SUB_ALIASES` key (`routing.py:267-268`), then the friendly resolver
  `resolve_pin` (`routing.py:394-433`) restricted to served cloud models (for a cloud pick) or local pins (for a local
  pick). Ambiguous → 400 with the candidates (`AmbiguousPin`, `routing.py:344-351`); unknown → 400 with the band's
  list; a duplicate after resolution is dropped.
- A cloud model in a local pick, or a local model in a cloud pick, is a 400 in v1 (mixed picks: **[ESCALATE] E6**).
- A selected model outside the window's list (e.g. `R4:gpt-5.5`) is allowed: the owner named it. A turn whose
  requirement it cannot meet escalates (E3, §4.3), so in practice such a pick runs on its model only for turns the
  model can carry. (The options view marking it is step 4.)
- Built as `routing.parse_pick` (grammar), `routing.resolve_pick` (names → served ids or local pin ids, `PickError`
  for a 400) and `routing.route_pick` (the three sources together). The model-name and header sources are capped at
  128 printable characters; the label can be longer (friendly names expand to ids) and is never cut.
- An invalid pick is refused with a 400 on every request, continuations included, before any conversation lookup,
  as an invalid window is today (`server.py:3662-3672`), with one exception (fix round 1, finding 4): a pick that
  is invalid only because it no longer resolves against the served catalogue, and that an existing conversation was
  opened with in exactly this spelling, keeps that conversation's identity (§3.4). The pick is not re-resolved for
  every turn; it is validated against the current catalogue only when a conversation opens or forks.

### 3.3 Header

`x-cortados-pick` carries the same `pick` on both wires (owner token only, like every routing header,
`routing.py:87-90`). When both the header and a `cortados@` model name are present they must name the same canonical
pick, else 400 (the rule `band_window` applies today, `routing.py:151-152`). `x-cortados-band` stays; a request
carrying both `x-cortados-band` and a pick with a different window is a 400.

### 3.4 Identity

- **Canonical label:** `<window label>:<sorted unique model ids joined by +>`, or `<window label>:*`, or
  `local:<sorted ids>`; e.g. `R3:claude-opus-5-5+gpt-6.1-sol`. `R3` and `R3-R3` are one window (as today,
  `core.band_window_label`, `core.py:1093-1095`), and `opus+sol` and `sol+opus` are one pick. A window-only pick keeps
  today's label (`R3`), so existing conversations keep their identity across the upgrade.
- The label replaces the window label wherever identity is decided: `ASKED_WINDOW_KEY` in the route
  (`server.py:3154`), `_in_window` (`server.py:457-468`), the failure key (`server.py:1199-1214`), the fork join gate
  key (`server.py:1503`) and the replay filter (`server.py:1605-1623`). One generalisation, no second mechanism.
- `R3:*` is identified by the label, not by the set it resolved to: a nightly table rebuild that changes which models
  clear R3 does not fork a running conversation (the conversation's route is already chosen, `server.py:3115`). The
  resolved set is recorded in the route row (§6).
- **The identity is fixed when the conversation opens** (fix round 1, finding 4; the reviewer reproduced it: an
  Opus+Sol pick whose unused Opus member left the catalogue made the running Codex-backed conversation's next request a
  400). An explicit-set pick's spelling as written (`routing.pick_request_key`: the pick header, band header and
  `cortados@` model, trimmed and casefolded) is kept on the route as `asked_pick_text` (`server.ASKED_PICK_KEY`) beside
  the label. A later request whose pick no longer resolves looks the label up by that key
  (`Registry.pick_as_opened`; one label, or none). Only the conversations the request could continue count (fix round
  2, gpt-6.1-sol on 7879224: a registry-wide lookup let an unrelated scope that opened the same alias under another
  catalogue mapping turn a uniquely identified continuation into a 400). Those are the ones in its scope (wire, client
  name, conversation identity) and on its wire whose history holds its last reply: live writers, or recoverable reaped
  conversations whose last reply it is. Two labels within that set are still ambiguous (400). It is then matched
  under that label like any request, so continuations, replays and rebuilds of that conversation are served. When it
  would open a conversation, a one-shot or a fork, it gets the 400 an unknown model always gets. A spelling that
  resolves today keeps today's resolution. If the catalogue changes what an alias means (`opus` → a newer id), the
  request carries a new label and forks, as any pick change does.
- A `sub/` pin stays outside picks, as it is outside windows (`server.py:468`).

---

## 4. Server semantics

### 4.1 The candidate set

In `routing.choose` (`routing.py:736`), after the API lane pairs are added (`routing.py:799`) and before exclusions
(`routing.py:800-815`):

```
allowed = served_routes + api_lane_pairs
if pick.models:                      # explicit set or the band's resolved list for "*"
    allowed = [(p, m) for (p, m) in allowed if family_of(m) in pick.models]
allowed -= excluded_routes           # x-cortados-exclude-model still applies
constraints["allowed_routes"] = allowed
constraints["band_window"] = pick.window   # unchanged path; None for "any:<models>"
```

`family_of` maps every reach id to its model-scores family (`claude-opus-5-5` ← `claude-opus-5-5`; `gpt-6-1-sol` ←
`gpt-6.1-sol`), so "Opus 5.5" means Opus 5.5 on `claude-cli` (A), `claude-cli#b` (B) and `anthropic-api` alike.
`core.resolve` then does what it already does inside that set: health, fit, face floor, reserve accounts, the frontier
rule, scarcity cost, underuse split, switching margin. Nothing in `core.resolve` changes: the restriction is an
allowlist, the mechanism `resolve` already applies before selection (`core.py:1242-1248`).

If the filter leaves no pair at all (every selected model unserved, or all excluded), it is a 400 naming the models,
as an exclusion that empties the pool is today (`routing.py:808-813`).

### 4.2 The hard rules (unchanged; how they meet a pick)

| rule | with a pick |
|---|---|
| Outward / blast radius 3 floors the band (`core.py:1140-1142`, `:1171-1173`) | Still floors the band, so the required index is the floored band's. The pick still limits the models. If no selected model reaches that index, the conversation **escalates** (E3, §4.3). |
| Degraded scorer never defaults to Claude (`routing.py:212-226`) | Unchanged and not overridable. A Claude-only pick while S1 is degraded has no candidate: refused (503) with a message naming the pick and the rule. A pick with a Codex member runs on it. The launcher warns at pick time when a pick is Claude-only. |
| Sensitive → local (`routing.py:876-881`, `sensitive_local`) | Runs after select as today and **wins over the pick** (E5: it exists so that sensitive work stays on the owner's machine); recorded as `route pick … overridden: sensitive`. Only the sensitivity detectors (the `sensitive` flag, keywords, the S1 signal) move a pick's turn: see the next row for `prefer`. It also wins over an exhausted selection: it is asked before an E2 refusal is final (§4.4). |
| Cost moves to local (`auto_local`, `index_local`: `routing.py:882`, `:1452`, `:1631`) | **Skipped** for a cloud pick, escalated or not: they move work off the selected models for cost, which is exactly what a pick forbids. Recorded on every pick's row as `route pick: local cost routes not taken`. So is the client's `x-cortados-local: prefer` (fix round 1, finding 1): `sensitive_local` handles it, but it is a cost preference, not sensitivity. Under a restricted pick it is not passed to the sensitive rule, and the row says `route pick: x-cortados-local: prefer not taken (a cost preference)`. |
| API credit lane (`routing.py:1025`, `core.py:971-985`) | A selected Claude model includes its API-lane pair when the lane would be offered anyway (E4); its own refusals (degraded, outward, blast radius > 1, stop line) still apply. Not offered to an escalation (§4.3). |
| Frontier rule (`core.py:1442-1465`) | Applies within the set. A turn the rule covers under a pick with no frontier model **escalates** (E3, §4.3, category `frontier`). |
| Switching margin memory (`routing.remember_route`) | A pick's route (restricted or escalated) is not remembered: the margin holds a client's free choices against cost noise, and the client name is shared by the main loop and its subagents. |
| Underused-frontier rule (`core.py:1536-1563`) | Only spare frontier pools inside the set. |
| Context fit (`core.py:1276-1293`) | Hard, per route. All selected routes too small → 413 (`server.py:3146-3149`). |
| 5-hour and weekly windows | A spent window makes the route `ok=False` (`core.py:835-847`); a hot 5-hour window raises the cost (`core.py:1373-1396`). The client floor (`x-cortados-min-left-pct`) applies through `hold_ok` and `floor.reserve` (`routing.py:822-826`, `:888-905`). |
| Face floor (`core.py:1407-1411`) | Applies; a pick made only of models below it gets no candidate on an interactive turn unless every candidate is below it (the floor only bites when something stronger remains, `core.py:1410`). |
| Switching margin (`routing.py:161`, `core.py:1501-1519`) | Unchanged: a previous route is held only if it is a candidate, so a pick naturally excludes routes outside it. |

### 4.3 When the selection cannot meet the requirement

S1 may score a turn above what the selected models clear (e.g. `R3:gpt-6.1-sol` and a code turn at D 9, where the
frontier rule wants Opus 5.5 / Fable / Astra).

**Decided (E3, owner 2026-11-24): escalate.** Built as follows (`routing.choose`, `routing.pick_shortfall`):

1. The pick's select runs first, on the selected models' pairs only. Its result, or on a refusal the last
   `core.resolve` answer (`execution_routing.select` now returns it as `last_route`), gives the turn's band, D and
   required index. Nothing in `core.resolve` changed.
2. **Shortfall, judged on capability alone**, from `model-scores.generated.json`, never from availability:
   - `index`: the required index is above every selected model's index for the turn's use case;
   - `frontier`: `selection.ceiling_work` requires a frontier model for this use case and D (`require_frontier`,
     `core.ceiling_work_applies`), and no selected model is a ceiling model that also reaches the required index.
     One model must meet both requirements (fix round 1, finding 2). Under `R3:gpt-6-astra+gpt-7-nova` at code D 9,
     Astra is frontier but scores 78.5 and Nova scores 96 but is not frontier, so the pick escalates.
   No required index (a degraded scorer, unscored candidates) or no selected model in the scores: no shortfall. An
   escalation must rest on a number.
3. On a shortfall the conversation is routed again, under the same route id (one routes row), with every served pair
   in the allowlist: same window, same S1 answer, same hard rules, the client's exclusions still applied. This is the
   route normal routing would choose without the model set. The **API credit lane is left out of an escalation**:
   its relay passes the vendor's bytes through unchanged, so the notice could not lead its reply. A selected Claude
   model still runs on the lane normally (E4).
4. Recorded: the rule `route pick escalated: no selected model reaches <index> (<use case>; the strongest selected
   has <n>)` or `… reaches the frontier requirement (<use case> at D=<D> needs a frontier model)`, on the routes row;
   the Tasks view labels it `route pick escalated`. The route carries `pick_escalated` (label, reason category,
   required index).
5. Told: the conversation's **opening reply** leads with its own text block, `⚠ CortadOS: route pick <label>
   escalated: <reason>, so this conversation runs on <model>.` Fixed words, the pick label (band names and table ids
   only) and the routed model's id; kept in history exactly as delivered, like `sensitive_notice`. Continuations are
   not told again: the conversation keeps its route (`server.py:3115`).
6. When: only at conversation open or fork, like every route choice. The conversation's identity stays the pick the
   client asked for, so its continuations keep matching it.

**How E3 meets E2.** The two are distinct paths, decided in this order:

| the turn's requirement | the selected routes now | outcome |
|---|---|---|
| some selected model reaches it | at least one usable | runs on the selected models (scarcity picks among them) |
| some selected model reaches it | none usable (spent, floor, too large, dependency) | **E2: refused** (§4.4); nothing else runs |
| no selected model reaches it | any | **E3: escalated**, even when the selected routes are also spent: they could not have served the turn anyway |
| escalated, and normal routing finds nothing either | | that routing's own refusal, as for a request with no pick |

Escalation never answers "the selected models are busy"; only "the selected models are not strong enough for this
turn". A capable selected model that is merely weaker than the best selected one is used as the router's existing
"strongest available" rule says (`core.py:1347`): it is inside the pick.

### 4.4 When every selected model is unavailable or exhausted

Resolve then has no usable candidate and execution is refused (`core.py:1570-1576`); the server answers 503
(`server.py:3149-3150`), and Claude Code retries a 503 until it times out (`routing.py:864-865`). Options:

- **A. Refuse, clearly (recommended).** The error names each selected route and why it was skipped (the shape
  `choose_pinned` already uses, `routing.py:600-621`), says when the earliest one resets, and gives the exact widening
  line (`/model cortados@R3:*` or `/model cortados@R3`). Status: 429 when every route is spent or under the client
  floor (retrying soon will not help, and Claude Code shows a 429 as a limit), 413 for fit, 503 only when a dependency
  failed. Nothing runs on a model the owner did not pick.
- **B. Fall back to the band.** Route as `cortados@<window>` for this conversation, with a rule and a one-line notice
  in the reply (the `sensitive_notice` mechanism, `provider/sensitive_notice.py`). Keeps the session moving; spends
  models the owner excluded.
- **C. Ask.** The provider cannot ask mid-request; in practice this is A with the widening instructions, plus the
  launcher/`/route` showing live state before the pick.

**E5 before E2** (fix round 1, finding 3). Before an E2 refusal is final, the sensitive rule is asked
(`routing._pick_refused_sensitive`), using the refused select's own decision (`execution_routing.select` now returns
its `decision` with `last_route`). A sensitive-marked turn whose selected routes are all spent goes to the owner's
machine, as it would with room. The row records `route pick: no selected route usable now (E2); the sensitive rule
asked first (E5)` and `route pick … overridden: sensitive`. Nothing is written when the move does not happen, and the
refusal below stands.

**Decided (E2, owner 2026-11-24): A.** Built as `routing.pick_refusal`: each selected route (every account and lane
the pick allowed, after exclusions) is named with its reason, from the same primitives routing uses (credentials,
`core.candidate_health`, the lane ceiling, the client floor `floor.check`, else the reason `core.resolve` gave). Status:
413 when every route is too large; 429 when every route is spent, under the client's floor, or too large; 503
otherwise (a binary or key missing, a reading from another login, S1 degraded with a Claude-only pick, unreadable
state). The text gives the earliest reset of a spent route and the widening line (`` `/model cortados@R3:*` (any
capable R3 model) or `/model cortados@R3` (the band window) ``; for `R3:*` only the window; for `any:<models>`
`` `/model cortados` ``), and says nothing ran on a model outside the pick. An exclusion that empties the set is a 400
before routing.

This applies when a conversation opens or forks. A conversation already running keeps its route
(`server.py:3115`); what happens when its own route's pool is spent mid-conversation is unchanged by this design.

### 4.5 Local picks

Local lanes are never in `served_routes` and `core.resolve` never sees them (`routing.py:11-12`,
`docs/LOCAL-RESOURCES.md:190`). So a local pick does not go through S1's selection. It is a **pin over a set**: the
first selected local model (in the pick's order as typed, then config order) whose node answers the probe, lists the
model, is not busy, and fits the request (the checks of `_choose_local`, `routing.py:654-695`) takes the conversation,
logged as a pin row with the pick. No quota, so no scarcity ranking (the owner asked for "scarcity across accounts",
which does not exist for local; availability is the only signal). Nothing falls back to the cloud, as with a local pin
today (`docs/LOCAL-RESOURCES.md:187-189`). §5 covers whether this is wise.

Built in step 8 as `routing.choose_local_pick`: the probe, `local_lane.lists`, `local_lane.busy` and `gate_busy`, the
model's context and `gate_fit`; a bare `local` tries every local pin in config order; `x-cortados-exclude-model` skips a
model. None can: refused with each model, its node and why, and the widening line (503 with `pick_refused`; 413 when
every one is too large). Preference and identity differ (fix round 1, review localorch3 P3): the launcher keeps the
order typed (`--route local:qwen-35b+qwen-27b`) or selected in the menu, duplicates dropped, so the first choice is
tried first; the provider's `Pick.models` keeps that order for selection, while the conversation's identity label
(`Pick.label`, the routes row's `route_pick`) sorts the ids, so `local:a+b` and `local:b+a` are one pick for
continuation and views and differ only in which model is tried first. The row is a pin row (engine and band `pin`) with `route_pick`, the rule `route pick <label>
(orchestrator profile): <pin> on node <node>`, `boundary profile: <profile>` and each skipped model's reason.

### 4.6 Subagents and child tasks

- Subagents send plain `cortados` (`session.py:283-290`; capture check `README.md:354-357`), so a pick does not reach
  them and they stay free-routed. A forked subagent that inherits the main loop's history opens its own conversation in
  no window (the Fork path, `README.md:375-379`); that stays true for picks.
- Child tasks launch with `--orchestrator-band any` (`child_tasks.py:1526-1528`) and stay free-routed.
- **[ESCALATE] E7**: whether a pick should ever propagate (to subagents via a header, or to child tasks via a
  `start_task` option). Recommended: no; add a separate `start_task` `route` option later if wanted.

---

## 5. The local orchestrator: what it would mean, honestly

A local main loop is the owner's explicit choice, so it would be a pin. Today a local pin is already possible from the
launcher (`--orchestrator <alias>` becomes `sub/<alias>`, `session.py:103-110`; local pins resolve through
`routing.py:528-529`). The picker would make it a menu item. What that main loop would face:

**Capability.** The only local model with an index is the Pro's Qwen3.8 27B Heretic: general 16.7 with thinking off,
38.8 with thinking on (`model-scores.generated.json` `local_models`). That is below R2's reference (52.8) and below the
interactive face floor (50) that keeps every routed interactive turn on at least a Sonnet-class model
(`core.py:1407-1411`; local lanes are exempt only because they are never routed there by S1). The other three Pro
models and the PC's Qwen3.6-35B-A3B have no published base mapping (`tables/local-models.json` `not_mapped`); all are
community fine-tunes without a published evaluation (`docs/LOCAL-RESOURCES.md:291-293`). An orchestrator plans,
decomposes and verifies others' work: the hardest job in the session, given to the weakest model in the pool.

**Tools.** The relay passes `tools` and `tool_use` blocks through untouched (`docs/LOCAL-RESOURCES.md:175-178`), so
Claude Code's tools reach the model. How reliably an abliterated 27B emits valid tool calls over a long session is not
measured anywhere in the repo.

**Context and speed.** The Pro's configured context is 128k (`docs/LOCAL-RESOURCES.md:171`, `:203-205`). The relay is
stateless: every turn carries the whole conversation (`docs/LOCAL-RESOURCES.md:178-179`). On the vllm-mlx backend the
prefix cache is off and text is prefilled one sequence at a time in 256-token chunks (`AGENTS.md:32`), so each main-loop
turn re-prefills the entire history plus Claude Code's system prompt and tool schemas. One request runs at a time
(`OLLAMA_NUM_PARALLEL=1`, `docs/LOCAL-RESOURCES.md:275-278`): the main loop would queue behind, and block, any local
subagent or auto-routed work. Expect turns measured in tens of seconds to minutes at mid-session sizes.

**Availability.** The Pro serves only on AC power with its switch on (`docs/LOCAL-RESOURCES.md:153-155`, `:211`); the
PC serves only when the owner is not gaming or using the GPU (`AGENTS.md`, `node_policy.py` summary). A closed lid, a
battery, a switch flip or a game ends the session's ability to answer (503, no fallback,
`docs/LOCAL-RESOURCES.md:187-189`). The conversation's model is fixed (`docs/LOCAL-RESOURCES.md:180-182`); changing to
a cloud pick forks (§1.4).

**Safety.** An explicit local pin never passes the effect boundary (`effect_boundary.py:29-30`); only automatic local
moves do. The models are abliterated ("Heretic"). As a pinned main loop it would drive the session's full toolset:
Bash, edits, every MCP connector, Chrome, and `start_task` (child tasks with their own auto-mode tools), with Claude
Code's permission prompts as the only guard. The automatic boundary's profiles would not help as they stand: their
allowlist drops every `mcp__*` tool (`effect_boundary.py:8-11`), which removes `mcp__cortados-route__start_task` /
`route_task`, so an orchestrator under them could not delegate.

**What would make it usable and safe enough (proposal, not built):**

1. A third boundary profile, `orchestrator`, applied to every local main-loop pick: allow `Read`, `Grep`, `Glob`,
   `TodoWrite`, `AskUserQuestion` and exactly the `mcp__cortados-route__` tools (`start_task`, `route_task`,
   `task_status`, `wait_task`, `list_tasks`, `cancel_task`); no edits, no Bash except start_task's `watch_command`
   shape (the gate already recognises it, `register.ts:1675-1695`), no other connector. The local model then only
   plans and delegates, which is the role the orchestrator rules give the main loop anyway. The client hook
   (`docs/BOUNDARY-HOOK.md`) enforces it on the client as for other boundary turns.
2. Child tasks it starts keep free routing and their own guards; whether a local orchestrator may start tasks with
   outward effects at all is the owner's call.
3. A visible banner at launch: model, index, context, node state, "plans and delegates only".

**Verdict.** Feasible as an opt-in experiment behind the `orchestrator` profile; not fit as a default, and not without
the profile. **[ESCALATE] E8** (whether to build local picks at all in v1, and with which profile). Recommended: build
the cloud picker first; ship local picks only behind the `orchestrator` profile and after a shadow comparison of S1's
bands for the owner's real first prompts against the local model's index. (Decided: E8, §8.1.)

### Built (step 8, 2026-11-25)

The proposal above, with these choices where it was silent (the stricter option each time, per the step's brief):

- **The profile** (`effect_boundary.PROFILE_TOOLS["orchestrator"]`, exact): `Read`, `Glob`, `Grep`, `LS`,
  `NotebookRead`; `TodoWrite`, `ExitPlanMode`, `AskUserQuestion`; the six `mcp__cortados-route__*` tools (exact names:
  any other server or spelling is not delegation); `Bash` only as the exact `watch_command` start_task
  hands back (fix round 1, review localorch3 P1: the earlier shape pattern accepted any program whose path ended in
  `python3` or `cortados_router/child_tasks.py`). The program part is compared,
  not matched: `child_tasks.watch_prefix` (the `env CORTADOS_TASKS_DIR=… CORTADOS_EXEC_HOSTS_FILE=…` settings when set,
  the interpreter's real path, `-B`, the checkout's resolved `child_tasks.py`, shell-quoted), the one source
  `watch_command` itself is built from; then ` --watch`, task ids in the strict format (at least one) and only
  `--stall` / `--timeout` / `--interval` with an integer, single spaces, nothing else (no `; echo`, no other flag). The
  provider compares against its own process's prefix; the client hook against the prefix the launcher computed for the
  delegation MCP server it configures (same interpreter, checkout and settings), passed to the hook as `--watch-prefix`
  in the private settings file. When the provider and that server do not run the same interpreter and checkout, both
  sides refuse the watcher and `task_status` / `wait_task` remain; a session not launched with a local pick (switched
  to one with `/model`), and the mod, have no prefix, so no watcher. No `BashOutput` / `KillShell` / `KillBash`
  (review localorch3 P2): their job ids cannot be tied to the watcher reliably (the id exists only after the Bash call
  ran, on the client), and after a switch to a local pick they would reach the jobs the cloud model started; the
  watcher's exit wakes the session and `task_status` / `wait_task` read the result. Refused: every file write, every
  other shell command, Agent / Task, WebFetch / WebSearch and typed server tools, every other MCP tool, Skill / SlashCommand / ToolSearch, and any unknown name (an
  allowlist: unknown fails closed). §5 named no reads beyond Read/Grep/Glob; `LS` and `NotebookRead` are the same
  local reads the existing profiles allow.
- **Both sides.** Provider: the node is offered only the profile's tools, and a reply calling anything else is blocked
  (a terminal 400 saying the main loop "reads, plans and delegates only"). Client: the launcher's hook now has matcher
  `*` and checks every provider-marked call against the record's `tools`, the watcher shape and start_task's refused
  inputs (docs/BOUNDARY-HOOK.md "The local orchestrator"). Unmarked calls of other tools return at once, unasked.
  Only in a session launched with a local pick (fix round 1: `*` starts the hook on every Read, about 158 ms each in
  the reviewer's measurement); cloud picks, the default orchestrator and child tasks keep `Write|Edit|MultiEdit|
  NotebookEdit|Bash`, as does the mod. A session switched to a local pick mid-way has the narrow hook: the provider's
  check of every marked call stands alone for the other tools, and there is no watcher.
- **[ESCALATE] E13** (new): §5 item 2 leaves "may a local orchestrator start tasks with outward effects at all" to the
  owner. Built: `start_task` with `chrome` (the owner's signed-in browser) or `connectors` (mail, chat, drive servers in
  the child) is refused on both sides; every other start_task (repo, host, permission mode, local) is allowed, and the
  child keeps its own guards (auto mode's classifier). Lift the refusal, or refuse more (e.g. `host: here`)?
  Known, accepted scope (the reviewer's note, fix round 1; the owner is told): this refusal is narrow, not a guarantee
  of no outward effects. The other start_task arguments can authorise work elsewhere: `host`, `cwd`, `repo` and the
  task text place, clone and fetch; `orchestrator` picks a cloud model; and `allowed_tools` pre-approves tools in the
  child, so shell and network work there need not pass the child's auto-mode classifier. That is how delegation
  normally works, and the local orchestrator gets it as any orchestrator does.
- **[ESCALATE] E14** (new): E5 (the sensitive rule wins) and E8 (plan and delegate only) meet on a sensitive turn of a
  local pick. The sensitive profile would allow file writes; delegation would send the sensitive text to a cloud
  model. Built: the stricter intersection, `orchestrator-sensitive`: read and plan only, no delegation, no shell, on the
  picked local model (not the node's `sensitive.model`), from the first marked turn on (a later turn the flag or a
  keyword marks is fenced so, whatever the opener was, and so is every turn after it, marked or not: the mark stays on
  the conversation, #183 review round 5, docs/QWEN4-183.md; a detector that cannot answer counts as sensitive). S1's sensitivity signal is not
  asked: a local pick is never scored. Should a sensitive turn instead move to the node's sensitive model?
- **No hook, no shell.** A client without the hook header gets the profile less the Bash family (delegation stays: it
  needs no client-side path check).
- **Identity.** The route is `pinned` (no reroute, no S1 continuation re-check, pin wording) but carries
  `routing.PICK_LOCAL_KEY`, so `server._in_window` keeps it in its own label only: a request of another pick or window
  with the same history forks instead of continuing it (a `sub/` pin stays in every window).
- **Launcher.** `5 local` lists the local pins with their node's state (numbers toggle, `a` = any local model, `b` =
  back); `--route local[:…]` resolves aliases and tags against the provider's local list (offline: as typed). It prints
  the note "local orchestrator: plan and delegate only …" and starts Claude Code with only the `cortados-route` MCP
  server (`--strict-mcp-config --mcp-config <0600 file>`: this checkout's `subagent_mcp.py`, the provider URL and the
  token file's path, never the token) and tool search off, so the delegation tools are in the opening request (the
  profile has no ToolSearch, and the full connector catalog does not fit a 128k local context). A `--strict-mcp-config`
  the owner passes is kept as is.
- **Not built:** the banner's model index and context (§5 item 3); the shadow comparison; the routed-subagents mod's
  matcher stays narrow (its children are never local picks).
- **Honest limits.** Read is not confined to the project folder (§5 does not ask it), so a local orchestrator can read
  any file the client can and put it in a delegated task's text; the delegated child then runs with its own tools and
  guards. Inside the router checkout itself the hook's self-check (`check_self`) denies the watcher, as it denies Bash
  and writes there for every boundary turn: use `wait_task` there.

---

## 6. Logging and views

- **Routes row:** a new nullable column `route_pick TEXT` (the canonical label, ≤ 136 characters) added to
  `EXTRA_COLUMNS` (`core.py:1644`) and written the way `band_window` is (`core.py:1725-1726`). `band_window` keeps
  its meaning and its 8-character cut, so existing readers are unaffected. The resolved set of a `*` pick goes into
  `hard_rules` as `route pick R3:*: 6 models (claude-opus-5-5, …)`; other rules: `route pick R3:…: 2 models, 4
  routes`, `route pick … overridden: sensitive`, `route pick: local cost route not taken`, `route pick: no selected
  model reaches <req>; strongest selected taken`, `route pick: <model> below R4's reference`.
- **Pins:** a local pick's row is a pin row (engine `pin`, `routing.py:681-688`) with `route_pick` set.
- **Tasks view** (`provider/tasks.py`): a `_PICK_RULE` beside `_WINDOW_RULE` (`tasks.py:117`) labels the rules from a
  fixed vocabulary: `route pick R3 (2 models)`, `route pick overridden`, `route pick below requirement`. Model ids in
  labels are accepted only when they are table ids (never free text), as the window pattern admits only band names
  (`tasks.py:113-116`). A `pick` field carries the label.
- **Live view** (`provider/live.py`): each routed conversation item gains `pick` (label); the orchestrators tree shows
  it on the main loop's sub-session; the session view (`GET /v1/cortados/live/session`) and the pulse pane show the
  current session's pick and its chosen route ("R3: Opus 5.5 · claude B").
- **Office view** (`provider/office.py`): the desk of a routed main loop shows the pick label as a badge (metadata
  only, `office:read` scope unchanged).
- **Dashboard:** the Tasks tab's band column shows `R3 · pick` with the label on hover; the route-options view (§2) is
  a card on the Live tab.

---

## 7. Build plan (small reviewable steps)

Every step: focused tests while working, then `python3 -B -m unittest discover -s tests -t .`, then the
`verify-router` skill's evidence block. Tests use fakes and a throwaway `CORTADOS_HOME`; none opens a vendor CLI or
starts the provider.

| step | what | acceptance |
|---|---|---|
| 0 | **Spike, no merge.** Capture server (as on 2026-11-23): does Claude Code pass `cortados@R3:claude-opus-5-5+gpt-6.1-sol` unchanged on `--model` and `/model`, only on main-loop requests, subagents still `cortados`? Same for the `~` fallback. Does a custom name containing `opus`/`haiku` change the request shape? Desktop: does a Code session honour a settings `env.ANTHROPIC_BASE_URL` and custom model? Does the mod host API expose any model setter? | A short note with captured request lines, added to this doc; the grammar's separators fixed accordingly. |
| 1 | **Parser.** `routing.route_pick(header, model)` → `(Pick, error)`; `Pick(window, models, local, label)`; canonicalisation; model resolution against served/local lists. Window-only picks delegate to `band_window` unchanged. | Table-driven tests: every grammar case, case-insensitivity, ordering/duplicates give one label, `R3` keeps label `R3`, 400s (bad band, empty set, `any:*`, > 8 models, > 128 chars, ambiguous, unknown, mixed local/cloud, header ≠ model), friendly names. Existing band-window tests pass unchanged. |
| 2 | **Selection.** `routing.choose(..., pick=)`: allowlist filter by family across accounts and the API lane; `*` resolution; cost local moves skipped; sensitive still wins; refusal shapes (§4.4, per the E2 decision). | Fake-core tests: `R3:claude-opus-5-5` offers exactly `claude-cli`, `claude-cli#b`, `anthropic-api` Opus 5.5 pairs; scarcity picks B when A is hot; all spent → the chosen refusal status with every route named; degraded + Claude-only → refusal naming the rule; degraded + mixed → Codex member; outward turn → band R3, still within the set; `R4:*` never yields a model below R4's reference; exclusion emptying the set → 400. |
| 3 | **Identity.** The pick label replaces the window label in `ASKED_WINDOW_KEY`, `_in_window`, failure key, fork gate and replays. | Tests: changing the pick forks with the inherited history; `opus+sol` and `sol+opus` continue one conversation; `R3` conversations opened before the change still match `R3`; a pin is in every pick; concurrent identical forks open once. |
| 4 | **Options view.** `GET /v1/cortados/route-options` (owner token). | Tests: no vendor CLI opened (fake scarcity asserts `refresh=False`); Cursor-only models absent and counted; face-floor rows flagged; per-account state; local section from a fake gate; misconfigured local config shown as such; response is metadata only. |
| 5 | **Logging and views.** `route_pick` column, rules, Tasks labels, Live/Office fields, dashboard. | Tests: column migrates on an old db; labels only from table ids; Live session view shows the pick; Office badge; nothing request-derived. |
| 6 | **Launcher.** `--route`, `--route last`, `--no-route-prompt`, interactive prompt on a TTY, `route-pick.json`. | Tests: no prompt without a TTY, under `--print-env`, or for child tasks; `--route R3:opus+sol` → `--model cortados@R3:claude-opus-5-5+gpt-6.1-sol`; conflicts with `--orchestrator-band` refused; pick file 0600 under the settings directory rules; provider unreachable → offline menu. |
| 7 | **`/route` helper** (per step 0's findings): desktop mod command and, if wanted, a launcher-session mini mod. | Mod tests with the existing harness (`hooks/*.test.ts`): command registered at session start; text only; never claims to have switched unless the host API did. **Desktop command built 2026-12-03** (read-only, E9); no launcher-session mini mod. |
| 8 | **Local picks** (only after E8): `orchestrator` boundary profile, local pick selection, banner. | Tests: profile allowlist exact; client hook denies edits/Bash; pick picks the first available local model; node down → 503 with the node state, no cloud fallback. **Built 2026-11-25** (§5 "Built"): `tests/test_local_orchestrator.py`. |
| 9 | **Codex header docs** and the README / ROUTER-DESIGN §13 update. | Docs reviewed; README test count refreshed. |

Steps 1–3 are one PR's worth of risk (routing and identity) and should be reviewed adversarially (identity and
concurrency); 4–6 are a second PR; 7–8 follow decisions. Step 8 (local orchestrator, E8) is the priority after this
PR.

Built on 2026-11-24 (steps 0–3): the spike (§3.1, §1.3); `tests/test_route_pick.py` holds step 1's table-driven parser
tests, step 2's selection tests (accounts and lanes, scarcity across accounts, E2 refusals with their statuses,
degraded Claude-only and mixed picks, the outward floor, `R4:*`, exclusions, local picks refused), step 3's identity
tests (pick change forks, spellings continue one conversation, `R3` keeps its identity, a pin in every pick, an invalid
pick refused before lookup, concurrent identical forks open once, failures and replays scoped to their pick), and the
E3 tests (an index and a frontier shortfall under `R3:gpt-6.1-sol`-style picks escalate, are recorded and carry the
notice; an exhausted capable selection refuses and does not escalate; escalation leaves the API lane out).

Built on 2026-11-25 (step 8, branch `local-orchestrator`): §5 "Built" and §4.5. `tests/test_local_orchestrator.py`
holds the step's acceptance tests: the profile allowlist exact; every refused tool class refused by the provider and by
the client hook (file writes, other shell commands, Agent, web, other MCP tools, skills, unknown names); delegation
tools and the watcher allowed; start_task's chrome / connectors refused; no hook → no shell; the first available picked
model taken in the order typed, a down / unlisted / busy / too-large node skipped and named; no node available → a 503
naming each node and why, never a cloud route (select is never called); the sensitive rule (a cloud pick unchanged; a
local pick read-and-plan only, per turn); mixed picks still 400; the Tasks labels; the pick's identity; subagents and
child tasks free-routed; the launcher's menu, `--route local…`, the MCP config and the note. Steps 1–3's test of the
refusal became the test that local picks are served.

Built on 2026-11-25 (steps 4–6), with these choices where the text above left room:

- **Step 4.** A cloud band's view carries only the cloud section; `band=local` carries only the local section. The
  local section asks every node's gate (up to `local_switch.GATE_TIMEOUT_S` each), and the launcher waits 2 s for a
  band's list. The local state comes from the gate rows of `GET /v1/cortados/local` (switch, power, allowed); the
  `/api/tags` probe is not run. Served models below the band's reference are listed apart (`below_band`), so the
  launcher can resolve a name outside the band's list (§3.2 allows it). The dashboard session scope
  (`dashboard:read`) covers the view, for the Live tab's card.
- **Step 5.** `route_pick` holds the label of a pick that restricts the models (`R3:*`, `R3:<ids>`, `any:<ids>`); a
  window-only pick stays in `band_window`. It is written last (`core.log_route_pick`, after escalation and a sensitive
  move have rewritten the row) and never cut (the cap is `core.ROUTE_PICK_MAX`, 600: 8 ids of 64 characters). The Tasks
  labels are `route pick <label> (<n> models)`, `route pick <label> overridden`, `route pick escalated`; the label's
  ids are shown only when every one is a table id (`routing.table_model_ids`), else `route pick (<n> models)`. The live
  view's tree group carries `pick` and `pick_route`, and the Office tree allowlist adds `pick` (group and sub-session).
- **Step 6.** In the menu, Enter with no model selected asks again (it never guesses a set); `5 local` shows the local
  list and the step-8 note, then returns to the menu; `--route local…` is refused by the launcher with the same note
  (step 8 replaced both: §5 "Built").
  An end of input or eight invalid answers end the launch without starting Claude Code. `--route` asks the provider
  for its list only when a name is not a launcher alias. **[ESCALATE] E12** (new): `sol` is ambiguous on the provider
  (`gpt-5.6-sol`, `gpt-6-sol`, `gpt-6.1-sol`), so the launcher pins it to `gpt-6.1-sol` (the R3 reference Sol named in
  the owner's `R3:opus+sol`). Should `sol` instead follow the newest served Sol, or become a provider alias (it would
  then also pin `sub/sol`)?

---

## 8. [ESCALATE] questions for the owner

### 8.1 The owner's answers (Forest, 2026-11-24)

| # | decision | built in steps 1–3 as |
|---|---|---|
| E1 | Default. The prompt shows on every TTY launch; the first-time Enter is today's behaviour until a pick is saved. | Launcher step 6: `session.RoutePrompt`, `route-pick.json`. |
| E2 | Default (A). Refuse clearly: name each selected route and why it was skipped, the earliest reset, and the widening `/model` line. 429 for quota, 413 for fit, 503 only for a failed dependency. Never silently use a model the owner did not pick in this case. | `routing.pick_refusal` (§4.4). |
| E3 | **Changed from the recommendation.** When a turn's required index (an outward floor, the frontier rule, a high D) exceeds every selected model, the route **escalates** to the model the router would choose without the pick (the cheapest capable by normal routing, within the hard rules), at conversation open or fork. Recorded (`route pick escalated: …` rule on the routes row, Tasks label) and told to the client in a short notice, as `sensitive_notice` does. Escalation is about capability; exhaustion of capable selected models still refuses per E2. | `routing.pick_shortfall` + the escalation in `routing.choose`, `routing.pick_notice`, `Handler._pick_escalation_notice` (§4.3). |
| E4 | Default. A selected Claude model may run on the API credit lane. | The lane's pairs of a selected model stay in the allowlist (§4.1); not in an escalation (§4.3). |
| E5 | Default. The sensitive rule wins. | `sensitive_local` still runs; the row says `route pick … overridden: sensitive`. |
| E6 | Refuse mixed local + cloud picks in v1. The picker is about the orchestrator (main loop) only. | 400 at parse time, both directions. |
| E7 | Default. Subagents and child tasks stay free-routed. | Unchanged: the pick rides on the main loop's model name only (spike, §3.1). |
| E8 | A local orchestrator is opt-in under a new `orchestrator` boundary profile (plan and delegate only, §5). A PRIORITY, right after this PR; not built here. | Steps 1–3: `local[:<models>]` parsed and validated, refused (400). Step 8: served (`routing.choose_local_pick`) under the `orchestrator` profile, enforced by the provider and the client hook (§5 "Built"); new questions E13 and E14 there. |
| E9 | Default. Desktop: read-only `/route` until step 0 shows otherwise. | Step 0's desktop finding: §1.3 "Spike". |
| E10 | Default. Keep both `R3` and `R3:*`. | `R3` is today's window, label and identity unchanged; `R3:*` is a list. |

New from step 0: **E11** (below). New from step 6: **E12** (§7). New from step 8: **E13** and **E14** (§5 "Built").

Review of d2b45da (gpt-6.1-sol, fix round 1): E11 is acceptable as documented. The launcher's warning for a `haiku`
pick stays planned for the launcher step (step 6), and is not built here. Leaving the API credit lane out of an E3
escalation (§4.3) is acceptable too. The four findings fixed in that round are noted where they apply: `prefer` under
a pick (§4.2), one model for both requirements (§4.3), E5 before E2 (§4.4), and the identity fixed at open (§3.4).

### 8.2 The questions as asked

| # | question | options | recommended default |
|---|---|---|---|
| E1 | What does Enter do at the launcher's prompt the very first time (no saved pick), and should the prompt show on every TTY launch? | (a) today's default, `--orchestrator fable` pinned; (b) `R3:*`; (c) `R3` window | Prompt on every TTY launch (the request says "whenever a new session starts"), `--no-route-prompt` to skip; first-time Enter = (a), today's behaviour, until the owner saves a pick. |
| E2 | Every selected model is unavailable or exhausted when a conversation opens or forks. | A refuse with each route's reason, earliest reset and the widening `/model` line; B fall back to the band with a notice; C ask (= A in practice) | **A**, 429 for quota, 413 for fit, 503 only for a failed dependency. |
| E3 | A turn's required index (outward floor, frontier rule, high D) exceeds every selected model; and may a pick include a model below its band's reference? | run on the strongest selected and record it; refuse; widen to the band for that conversation | Run on the strongest selected, recorded and shown in Tasks; allow below-band models but mark them in the picker and the row. |
| E4 | Does "every lane that serves the model" include the paid API credit lane for a selected Claude model? | include when the lane would be offered anyway; exclude unless named (`api/…` in the pick) | Include (it is scored like a pool since table v22 and keeps its own refusals and stop line). |
| E5 | A sensitive-marked request under a cloud pick. | sensitive rule wins (moves to local, recorded); pick wins (stays cloud with the existing "warn, then use cloud" notice) | Sensitive rule wins. |
| E6 | Mixed local + cloud picks (`R2:qwen-27b+gpt-5.5`). | refuse in v1; allow with local taken when admitted (cost boundary applies, which drops the delegation tools) | Refuse in v1. |
| E7 | Should a pick propagate to subagents or child tasks? | no; subagents via header; child tasks via a `start_task` `route` option | No. A `start_task` `route` option can be a separate request. |
| E8 | Build local picks at all, and under which guard? | not in v1; opt-in with the `orchestrator` profile (plan and delegate only); opt-in as a plain pin (full tools) | Opt-in with the `orchestrator` profile, after the cloud picker ships; never as a plain full-tool pin. |
| E9 | Desktop app: how much to build before step 0 shows whether a desktop session can run on the provider at all? | nothing; a read-only `/route` that shows options and explains; full picker | Read-only `/route` only; the full picker waits for step 0. |
| E10 | The `R3` window (no model list) stays as an option beside `R3:*`? | keep both; make `R3` mean `R3:*` | Keep both: `R3` is today's floor semantics and existing sessions' identity; the picker's band screen offers `*` by default and `band only` as one key. |
| E11 | (step 0) Claude Code reads model family words in the main loop's custom model name (§3.1 "Spike"): a pick naming a `haiku` id makes Claude Code send the main loop's requests as a Haiku client would (fewer betas: no `effort`, `inline-tools`, `mid-conversation-tool-changes`); one naming `opus` adds an Opus-only beta (`per-turn-control`). Accept, or have the launcher spell picks so no family word appears? | accept (the provider serves the request it gets; Haiku is below the face floor and an unlikely orchestrator pick); the launcher warns when a pick names `haiku`; an opaque spelling (a pick id the provider maps back) | Accept, and the launcher warns for a `haiku` pick (step 6). An opaque spelling would make the label unreadable in `/model` and the views for a cosmetic gain. |
