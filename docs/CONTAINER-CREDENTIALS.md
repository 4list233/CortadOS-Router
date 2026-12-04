# Per-task container credentials (#195, part of #138)

Status: built on `feat-195-container-credentials`; containers stay OFF by default (`CONTAINER_DISABLED` until a host's
`container.enabled` is `true`). This is the spec the tests were written against.

## Goal

A container task never receives the router's owner token (`CORTADOS_PROVIDER_TOKEN`, the provider's `--token`). It gets
one short-lived credential that opens only what that task needs, bound to that task, revoked when the task ends.

Before this change `container_runner._settings` copied the routed child's `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_API_KEY`
(the owner token) into the settings file in the task dir, which is bind-mounted read-write into the container.

## Design

**One store of scoped credentials, two kinds of entry.** `provider/clients.py` keeps the owner token first and unchanged
and keeps `clients.json` as it is (owner-edited, long-lived readers). It gains `TaskCredentials`: a machine-written
store, `$CORTADOS_HOME/task-credentials.json` (0600, flock'd, atomic replace), of per-task entries
`{task_id, run_id, listener, token_sha256, scopes: ["task:model"], created_at, expires_at}`. Only the SHA-256 is stored.
A matched entry is returned as the same `clients.Client` the scope gate already uses, with `task_id`, `run_id`,
`listener` and `expires_at` set. Why not inside `clients.json`: that file is reviewed by hand and fails closed as a
whole on any bad entry; a per-task churn of machine writes there would let one bad write disable every reader client
and would race the clients CLI's lock. Same module, same `Client`, same gate; a separate file.

**The scope.** `task:model` is a task-only scope (`TASK_SCOPES`, never in `SCOPES`, so `clients.json` cannot grant
it: an unknown scope refuses the whole file). It opens exactly:
`POST /v1/messages`, `POST /v1/messages/count_tokens`, `POST /v1/cortados/boundary/check`. Everything else answers
403 through the existing `_scope_gate` (minting, revoking, run-ended, heartbeats, views, `/bridge/call`, `/v1/responses`,
`/v1/models`, `/resources`, `/health`, unsupported methods).

**Bindings.** A task credential is accepted only when all hold:
- the token's SHA-256 matches a live entry (constant-time comparison against every entry);
- `now < expires_at` (wall clock: the store survives a provider restart);
- the entry's `listener` is the `host:port` this provider instance listens on (a credential minted by one provider
  instance is refused by another sharing the same home);
- the request's `x-cortados-run-id` header equals the entry's `run_id` (absent or different: 403). A child task's run
  id is its task id. The boundary hook sends the header from the session's `ANTHROPIC_CUSTOM_HEADERS`.

**Minting** (`POST /v1/cortados/task-credentials`, owner token only, body `{"task_id", "run_id", "ttl_s"}` plus the
optional grants `model` and `headers`, see "What a task may ask for"): the
provider draws `cxt_` + 32 random bytes (url-safe), stores the hash with its own listener, answers
`{"token", "expires_at"}` with `Cache-Control: no-store`. One live credential per task: a second mint for the same task
replaces (revokes) the first. `ttl_s` is an integer in [60, 22200] (the provider's 6 h run bound plus 10 min); outside
it is a 400, never clamped. At most 256 live entries (503 beyond).

### What a task may ask for

Owner-only routing controls are not the task's (security review of ffb7e2c, finding 1). The provider enforces this in
two places, before any dispatch; the owner token and the reader and heartbeat clients pass neither:

- `_bind_task_headers` (in the scope gate) drops EVERY `x-cortados-*` header of the request, unknown ones included, and
  sets the ones the runner authorised. The runner reads them from its own launch environment at mint time, so a pin,
  `review_of` / `exclude_models` and `local` are in the credential's record (`clients.TASK_HEADERS`), never the request's.
- `do_POST` refuses (403, `x-should-retry: false`) any `model` but `cortados`, a bare `claude-…` id (a band hint, as for
  every depth 1 child) and the exact `sub/…` pin bound at mint, and keeps only `clients.TASK_BODY_FIELDS`.

| Request input | Owner token | Task credential |
|---|---|---|
| `model`: `api/…`, `sub/…`, `cortados@…` (`local[:…]` included), aliases, others | as before | 403, unless it is the `sub/…` pin bound at mint |
| `x-cortados-run-id` | recorded | must be the credential's own run (403) |
| `x-cortados-local`, `x-cortados-avoid-model` | read | bound value imposed; the request's ignored |
| `x-cortados-exclude-model`, `-band`, `-pick`, `-workload`, `-min-left-pct` | read | ignored |
| `x-cortados-session`, `-project`, `-device`, `-task-title`, `-origin` (attribution) | read | bound value imposed; the request's ignored |
| `x-cortados-via`, `x-cortados-sensitive-notice` | read | ignored (the notice is always shown) |
| `x-cortados-reveal`, `x-cortados-boundary-hook` | read | kept only when sent and bound at mint |
| any other `x-cortados-*` | - | dropped |
| `User-Agent` (route log client, switching margin) | read | fixed to `claude-cli` |
| `x-claude-code-session-id`, `session-id` | conversation identity | kept: the identity always includes the bound run id, so no other run's conversation matches |
| cookie | never read beside a token | the same |
| `anthropic-beta`, `anthropic-version` headers; query string | not read by these endpoints | the same |
| body `_…` (internal routing flags), `speed`, `service_tier`, `inference_geo`, `betas`, `anthropic_beta`, `mcp_servers`, `container`, `thread`, `fallbacks`, any other field outside `TASK_BODY_FIELDS` | read or relayed | dropped |
| `count_tokens` body | size estimate only | the same |
| boundary check `tool_use_id` | every record | its own run's records only |

**Boundary records** (finding 2) carry the run id of the turn that minted the tool id. A task credential asking about
another run's id, or one minted without a run, gets the answer of an id that was never minted.

**Revoking** (`POST /v1/cortados/task-credentials/revoke`, owner token only, body `{"task_id"}`) deletes the entry.
Also revoked: every credential of a run the provider releases (`Registry.release_run`, i.e. `POST /runs/ended` and the
reaper's ended-run pass, which now also considers the run ids holding credentials). Expired entries are pruned on every
write. A revoked or expired token matches nothing (401).

**The runner** (`container_runner.run`, on the execution host, before `docker run`):
1. mints over HTTP to the runner's own `ANTHROPIC_BASE_URL` with its own `ANTHROPIC_AUTH_TOKEN` (the runner's
   environment, never a file in the task dir), `ttl_s = max_s + grace_s + 600` capped at the maximum; no proxy, no
   redirect; any failure refuses the task with `credential_unavailable` before a container exists;
2. writes the settings file's `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_API_KEY` as the task credential (never the
   inherited value);
3. scans everything it hands to the container: the `docker run` argv, the env file and every file under the task dir;
   a hit of any launch token refuses the task (`owner_token_exposed`) before `docker run`;
4. adds the task credential to the runner's log redactor;
5. on every exit path (success, failure, timeout, cancel, exception) revokes the credential in `finally`, recording
   `credential_revoke: "revoked" | "failed"` in the result (never the token).

A runner that dies is covered by `_recover`: it revokes by task id with the recovering process's own provider URL and
token (`session.resolve_provider_url`, the host's token file; never the task dir, which the container can write), then
the provider's ended-run pass (same host) and finally the expiry.

**Never into the container.** Environment: `NEVER_CONTAINER_*` names already refuse `ANTHROPIC_AUTH_TOKEN`,
`CORTADOS_PROVIDER_TOKEN*`; files: the task dir holds the task credential only; mounts: unchanged (no config dir, no
home); argv: no token; logs: the owner token never enters the container, and the runner redacts both tokens from its
own logs; image: built from the Dockerfile, no token.

## Failure cases (each a test)

| Case | Expected |
|---|---|
| forged token (`cxt_` + random, not minted) | 401 |
| expired | 401 |
| revoked (explicitly, or by run ended) | 401 |
| replayed after the task ended | 401 |
| right token, other task's run id / no run id | 403 |
| right token, another endpoint (mint, revoke, run-ended, views, `/v1/models`) | 403 |
| minted on another listener | 401 |
| `clients.json` naming `task:model` | the whole file refused |
| mint or revoke with a task credential or a reader token | 403 |
| provider restart | a live credential still works (same listener); a revoked one stays refused |
| runner crash after mint | `_recover` revokes; else the ended-run pass; else expiry |
| a task names `api/…`, an unbound `sub/…` or a route pick | 403 before any dispatch |
| a task sends steering headers or internal body flags | ignored; the bound values apply |
| a task asks about another run's boundary record | `{"known": false, "marked": true}` |
| a grant outside `TASK_MODEL_RE` / `TASK_HEADERS` at mint | 400; the runner refuses the task |
| mint fails (provider down) | task refused `credential_unavailable`, no `docker run` |
| owner token anywhere in what the container gets | `owner_token_exposed`, no `docker run` |

## Acceptance check

```
CORTADOS_HOME=$(mktemp -d) CORTADOS_VENDOR_LANES_CONFIG=/nonexistent CORTADOS_SCARCITY_REFRESH=off \
  python3 -B -m unittest tests.test_task_credentials tests.test_container_runner tests.test_container_child_integration \
  tests.test_isolation tests.test_container_lifecycle tests.test_container_network tests.test_container_capacity \
  tests.test_office_claw3d_clients tests.test_boundary_hook tests.test_provider_effect_boundary tests.test_provider \
  tests.test_child_tasks
```

`tests.test_container_runner.OwnerTokenScanTests` hands a launch with a known owner token through the real runner and
fake Docker, captures what `docker run` received (argv, env file, every file of the read-write mounts at run time, and
the read-only mounts), and fails on any occurrence of the owner token. It fails on the code before this change.

## Evidence: Docker smoke, 2026-12-04 (Air, Docker Desktop)

The real provider gate (`Registry` + `ProviderServer`, only `_messages` stubbed to a canned reply) on `127.0.0.1`, a
credential minted through the real endpoint, and Claude Code 2.1.333 in `cortados-task:latest` (`--read-only`,
`--user 1000:1000`, `--cap-drop ALL`) reaching it through `host.docker.internal`. Claude Code made one provider call,
`POST /v1/messages`, carrying `x-cortados-run-id`: 200 on the task credential; 403 with another run id in its
`ANTHROPIC_CUSTOM_HEADERS`; 401 after an owner revoke. No `/v1/models` call, so the scope leaves it out. The container,
the fake provider, its throwaway home and the scratch files were removed afterwards.

## What still blocks turning containers on

Unchanged by this work: stage 3's internal network and provider relay (the container cannot reach `127.0.0.1:8432`
yet; the listener binding is the provider's own `host:port`, so a relay must forward to that same listener), the owner
pilot (UID 1000 vs 0700 mounts, Linux hooks), and the separate security review of this branch.
