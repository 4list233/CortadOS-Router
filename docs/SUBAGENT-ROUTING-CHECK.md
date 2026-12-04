# Is every subagent routed? (#49): evidence and live-check procedure

Status 2026-12-02: **the live check has NOT been run.** Below is passive evidence from sessions that happened anyway, then
the procedure. No session was started and no configuration changed for this note.

## What the code sets

`session.py` gives every launched session `CLAUDE_CODE_SUBAGENT_MODEL=cortados`,
`CLAUDE_CODE_SUBAGENT_MODEL_FORCE=1` and `CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL=cortados`. The meaning of `_FORCE` is
inferred from the Claude Code binary (comment in `session.py`, README "Native subagents"). `tests/test_session.py`,
`tests/test_child_env.py` and `tests/test_band_window.py` pin what is sent, not what Claude Code does with it.

## Passive evidence

Source 1: the environment of the child task that wrote this (Claude Code 2.1.334): all three variables present with
the values above, and the small-fast and Haiku defaults are `cortados`.

Source 2: `~/.claude/projects/**/subagents/*.jsonl` on the Air modified in the three days to 2026-12-02 18:10; only agent
type, the `model` in `.meta.json`, reported answer models and version were read. 14 subagents, Claude Code 2.1.332–2.1.334:

| Agent type | Count | `model` in meta | Models that answered | Reading |
|---|---|---|---|---|
| general-purpose | 7 | `cortados` ×7 | gpt-5.6-luna, claude-sonnet-5 (reveal label) | consistent with routing; the answering models often differ from the parent's |
| Explore | 6 | `cortados` ×6 | gpt-5.6-luna, claude-sonnet-5 (reveal label), `cortados` | same; two record only the name `cortados`, so the backend cannot be told |
| fork | 1 | `inherit` | claude-sonnet-5 (no label), one synthetic | **not forced**: it kept the parent's model |
| Plan, claude, statusline-setup, custom, workflow agents, teammates | 0 | – | – | no evidence |

Source 3: `.router-air-snapshot.db` (existing copy, opened immutable; to 2026-12-02 22:54 UTC): in its last 24 h nearly
all rows are `pin` (4,114 of 4,955 listed are `pin` from claude-cli, 639 S1-scored). It spans the #170 change and the provider
version that served each row is unknown. It shows that pins were common; it says nothing about which came from subagents.

### What this does not prove

- A `model: cortados` in the metadata shows what the client chose, not that a request arrived and was scored.
- `router.db` has no agent-type or agent-id column. `office_run` names the whole child task, so one route row cannot be
  attributed to one subagent. Counting rows per session is not a proof.
- None of these subagents is known to have named another model explicitly. That is the case `_FORCE` exists for.

### Findings to report (not fixed here)

1. `fork` agents inherit the parent's model by design. In a session whose main loop is an owner pin (`sub/<id>`), a fork
   follows the pin. Whether that is an exception to "every subagent is routed" is the owner's decision.
2. Proof per agent needs an agent identity on the route row. If Claude Code sends one in its request headers, log it as
   fixed metadata; whether 2.1.334 does was not checked.

## Live-check procedure (the owner or an authorised session; spends quota)

Run in a throwaway directory on a machine with the provider reachable; nothing in settings changes. One agent at a time,
so that each can be told from its neighbours by time.

1. Start `python3 -m cortados_router.session --orchestrator cortados`. Note the UTC time, version
   (`claude --version`), the provider's commit, and `env | grep -E '^CLAUDE_CODE_(SUBAGENT|WORKFLOW_SUBAGENT)_MODEL'`.
2. For each row below ask for exactly one agent with a distinct marker sentence as its task, wait for it to finish and
   wait 60 s before the next:

   | Case | Agent | Explicit model |
   |---|---|---|
   | A–E | general-purpose, Explore, Plan, claude, statusline-setup | none |
   | F | general-purpose | `opus` (does FORCE override the Agent call?) |
   | G | project agent file in the throwaway directory with `model: haiku` | in its definition |
   | H | one-agent Workflow | none, then `sonnet` |
   | I | fork | not settable |
   | J | an agent that starts another agent, if allowed | none |

   Also one background agent, and one long enough to auto-compact, to see side calls.
3. For each, record from its `.meta.json` / `.jsonl`: agent type, `model`, answer models; and from
   `GET /v1/cortados/tasks` (owner token from its file, never printed): the decisions in that time window with
   `routing_kind`, band, lane, model. Read metadata only.
4. Repeat A, F and I with the main loop pinned (`--orchestrator opus`) and once inside a child task.
5. Control: repeat F with `_FORCE` unset in that one process. A different result than F shows the variable is what
   acts; an equal result means FORCE is unproven.
6. Repeat after every Claude Code minor update, since the variables are undocumented.

Pass, per case: exactly the expected number of new decisions, each `routing_kind: routed`, with no unexplained direct
Anthropic request. A route row with `pinned`, no row, or two possible rows is **not a pass**.

## Unfulfilled

- [ ] Live session evidence that each subagent type is routed (#49 box 1): not done.
- [ ] Unrouted paths filed or fixed (box 2): `fork` is reported above; no issue filed, the orchestrator files.
- [ ] FORCE against an explicit model; workflow agents; nested agents; the desktop app and the Pro: no evidence.
