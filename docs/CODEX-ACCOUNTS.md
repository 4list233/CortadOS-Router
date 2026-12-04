# Codex accounts and dedicated homes (#38)

Status 2026-12-02: built and tested with fakes. **Not deployed**: no home was created, no login was made, no live config
was changed. The deployment steps below are the owner's.

## What it does

- **Dedicated home.** The provider's Codex backend and the usage sampler run on the same dedicated `CODEX_HOME`, so
  settings in the user's `~/.codex` (its `AGENTS.md`, skills, or what `ollama launch codex` writes) do not reach a
  routed thread, and the quota that is read is the quota that is spent.
- **Several accounts.** Each entry of `"codex"` in `tables/accounts.json` is one home with its own ChatGPT login, its own
  lane (`codex`, `codex#b`), reading, unit cost and candidate. Scarcity chooses between them, as for Claude accounts.

## Configuration

| Setup | Backend home | Sampled home |
|---|---|---|
| nothing (as before) | `CODEX_HOME`, else `~/.codex` | the same |
| `--codex-home` / `CORTADOS_PROVIDER_CODEX_HOME` | that home | that home (before #38: `CODEX_HOME` / `~/.codex`) |
| `"codex"` accounts | the routed account's home | each account's home |

```json
{"codex": [{"id": "a", "codex_home": "~/.cortados-codex/a"},
           {"id": "b", "codex_home": "~/.cortados-codex/b", "reserve": true}]}
```

The first account keeps the bare lane `codex`. `id`: 1 to 24 letters, digits, `-`, `_`. `codex_home`: absolute (or
`~/...`), resolved through symlinks, different for each account, never `~/.codex`. `reserve`: used only when every
other account is spent for that model. Accounts take precedence over `--codex-home`. One entry is valid: a single
dedicated home. A separate sampler process must see the same `CORTADOS_PROVIDER_CODEX_HOME` (the process environment or
`$CORTADOS_HOME/env`); with accounts it reads the same `accounts.json`.

## Rules (fail closed)

- An invalid `"codex"` list refuses Codex (routing, pins and sampling); Claude is unaffected, and an invalid `"claude"`
  list does not refuse Codex. An unreadable `accounts.json` refuses both: it cannot show whether accounts exist.
- A named account is not routed to until a reading sampled on that very home exists (`config_dir` in the reading), nor
  when its directory is missing. After a first setup or a reorder, Codex waits for the next sample of each account.
- A conversation stays on the home it opened on: rebuilds and continuations use the frozen `codex_login`.
- A Codex route that names no account is refused while accounts are configured.
- The sampler drops key, token and endpoint overrides (`OPENAI_API_KEY`, ...) for a dedicated home, as the backend does.
- A host that cannot honour an account (no `supports_accounts`, e.g. Hermes) is offered no `codex-cli` route. Hermes's
  native `openai-codex` rows are not expanded; while accounts are configured, the `codex` reading belongs to account 1,
  so those rows are unavailable to scored resolution.
- No code reads a home's credential file. Views show account ids, never paths, except the existing `/resources`
  `config_dir` / `login` fields behind the owner token.

## Owner decisions taken as bounded defaults

- `~/.codex` is refused as an account home (the point of #38 is isolation). `--codex-home ~/.codex` still works.
- Codex `sub/` pins rank accounts by the static scarcity ranking; the scarcity v2 pin controller stays Claude-only (#170).
- A client quota floor reserves 1 % per run on `codex#<id>` lanes (the default for unmeasured lanes, `floor.py`).

## Deployment (not done)

1. Per account: `mkdir -p -m 700 ~/.cortados-codex/a`, then `CODEX_HOME=~/.cortados-codex/a codex login` (the owner, in a
   browser). Do not copy `~/.codex`: its settings and refresh token must stay separate.
2. Put the list in the provider host's `tables/accounts.json`, keeping the existing `"claude"` list.
3. Restart the provider in a quiet window (it ends live conversations, #107).
4. Check `GET /v1/cortados/usage`: one fresh reading per account; then one `sub/<codex model>` turn.

Rollback: remove the `"codex"` key and restart. Conversations that were open on an account end with the restart.

Tests: `tests/test_codex_accounts.py`. Code: `cortados_router/codex_accounts.py` (the one reader of the list).
