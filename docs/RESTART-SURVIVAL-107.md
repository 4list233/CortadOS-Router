# #107 slice 1: the build contract (supersedes everything below for this build)

Source: design review t20261202175749-a7f3a117 (REQUEST_CHANGES on the full design; this is its buildable slice), with
the seven replacements of contract review t20261202180517-015a7010 folded in (marked R1-R7; the owner's choices on
them are the build brief's). Everything after this section is target architecture and is NOT approved to build.

**Guarantee.** With `CORTADOS_PROVIDER_RESTART_SURVIVAL=on` (default off), a CLI or Codex conversation whose last reply
was committed, and whose client holds that reply as its last anchor, continues after the provider restarts. A graceful
stop (SIGTERM) drains turns so a planned restart reaches that state. The frozen route is reused, never re-scored. Not
promised: first turns, lost replies, a turn in flight at SIGKILL, local/API/vendor lanes, per-run isolation (same shared
bearer trust as today; the flag's documentation says so), orphan-backend cleanup.

**Slice 1a, store and recovery.** Files: `provider/recovery.py` (new, stdlib sqlite3), `provider/retirement.py` (new, slice 1b), `provider/server.py`,
`tests/test_restart_survival.py`. Not `session.py` / `child_tasks.py`.
- Store: process-lifetime exclusive lock taken before listening; dir 0700, files 0600, no symlink; one transaction per
  state change, synchronous=FULL; schema version; limits only from existing RECOVERABLE_MAX / recovery TTL / child run
  deadline. Corrupt, unknown-schema or unsafe store: logged by category, refused, never replaced by an empty store.
- Record: schema version, conversation id, wire, client name, scope digest, current anchor + history length, previous
  anchor **and the fingerprint of the input its successor reply answered** (both refusal only), allowlisted frozen
  binding (provider, lane, model, account id, config dir, Codex home, pool / route / window / pick ids, pin and review
  exclusions, context limit), lineage id, budget used + pending, quota floor, run id, run_since, route_logged,
  was_local, state, timestamps. No prompts, replies, tool arguments, credentials, URLs.
- **Dispatch (R1, R5).** Every turn of a conversation that already has a reply (the first turn of a recovered, rebuilt
  or forked one included) records RUNNING_UNKNOWN before anything is sent to its backend.
- **Commit and stream (R4).** COMMITTED is persisted after `_remember_reply` and the history append, before any reply
  body block or tool call is exposed, to this client or to a concurrent retry's replay. Streaming headers, start events
  and heartbeats may precede it. On a store failure the client gets an error event and no reply body, the backend is
  closed, and the record stays terminal/unknown.
- **Failure (A2, R1).** A turn that fails before backend dispatch restores COMMITTED. After dispatch, COMMITTED is
  restored only if the backend is demonstrably healthy and produced no reply; otherwise the backend is closed and the
  outcome durably marked terminal/unknown (FAILED_UNKNOWN). A reply whose COMMITTED write failed is never exposed. No
  existing failure path leaves a demonstrably healthy backend after dispatch (`Registry.fail` closes it), so the second
  clause has no caller in this slice.
- **Rebuild budget (R5).** Reserved durably before `_new` (which starts the backend), marked used before `_publish`. A
  reservation left by a crash is charged to used when the store is next opened. A failed in-process start releases it
  only when no backend process started; otherwise it is used. A conversation whose lineage row is missing or unusable is
  refused as corrupt (`recovery_corrupt`, terminal), when the store is opened and whenever its record or budget is
  written; the damage is kept as found, never replaced and never read as zero used.
- **Retire / expire / fail** are recorded before the in-memory record goes. A conversation that ends for a reason that
  makes it unrecoverable today (dropped, exited, superseded) loses its record: its return is the terminal `no_writer`.
- **Anchors after a restart (R3).** Live sessions and their normal exact / replay / branch rules come first; durable
  records are consulted only when no live conversation answers. Then, among records of the request's scope, wire and
  band window:
  - the record's previous anchor **and** its last answered input both match → terminal 400 `lost_reply`;
  - RUNNING_UNKNOWN / FAILED_UNKNOWN at the request's anchor → terminal 400 `inflight_unknown`;
  - a corrupt record at either anchor → terminal 400 `recovery_corrupt`;
  - exactly one COMMITTED record at the request's anchor → rebuild on its frozen route;
  - more than one → terminal `ambiguous_writer`, never an arbitrary route;
  - anything else, an earlier-anchor fork with no unambiguous live writer included → terminal `no_writer`.
  All with x-should-retry: false; none routes afresh. (A request in ANOTHER band window keeps its existing Fork rule.)
- **A1: no durable opening intent.** An opening request has no anchor, so it could only be matched by its content, and
  two parallel subagents with identical openings would be refused wrongly. An opening resent after a crash opens fresh,
  exactly as today. Its only exposure is a second billed inference.
- **A3 (R2): flag off disables recovery entirely.** No lock, no read or write of recovery records, the existing
  in-memory behaviour unchanged. Existing records stay untouched for a later flag-on start. A flag-on start locks the
  store exclusively before listening, and refuses to start without it.

**Slice 1b, drain (R6).** On SIGTERM, flag on: refuse new requests 503 + Retry-After: 1. Admitted turns run to their
EXISTING turn deadline (`timeouts.py` TURN_TIMEOUT_S; no new limit); the process keeps serving its admitted clients and
its backends' bridge calls meanwhile. Then backends retire and the store lock is released last. A turn not committed by
its deadline stays RUNNING_UNKNOWN. Flag off: current stop behaviour (no handler).
- **Retirement** (`provider/retirement.py`). Every backend is tracked from before it starts until it is confirmed gone: a
  conversation's, a one-shot's, one still starting and one whose close() is running; a search or vendor lane call is
  waited for (it ends its own process group). When the drain is over a fence stops every start and every publication
  (503). Then all close at once, each with the bridges' own close time (5 s, kill, 5 s: `CLOSE_WAIT_S`); a process still
  starting is killed at once, and one whose close() is stuck is killed after that time and given one more wait.
- **Residual.** A backend not confirmed gone by then (an unkillable process, a lane call or a start that does not return)
  is logged, and the lock is NOT released by the provider; the process still ends, and the OS drops the lock with it. Such
  a backend can then outlive the lock, as can any backend after a SIGKILL or a crash of the provider, and a grandchild
  (an MCP shim) whose parent was killed, until it sees its pipe close. Closing that gap is the backend guardian
  (deferred); no process is ever killed from a recorded pid.
- [ESCALATE, not built] A drain bound shorter than TURN_TIMEOUT_S (30 min by default) is the owner's decision.
  Recommendation: keep the turn deadline, and before turning the flag on set the provider LaunchAgent's `ExitTimeOut` to
  at least TURN_TIMEOUT_S, because launchd SIGKILLs after its own timeout (20 s by default), which turns the rest of the
  drain into a mid-turn crash (terminal `inflight_unknown`).

**Tests (R7)**, all in `tests/test_restart_survival.py`, fake backends only, no paid calls:
- durable commit / restart: `test_committed_conversation_survives_restart_on_its_frozen_route`,
  `test_codex_conversation_survives_restart`, `test_first_recovered_turn_is_running_before_dispatch`
- anchors: `test_previous_anchor_with_same_input_is_lost_reply`, `test_previous_anchor_with_other_input_is_no_writer`,
  `test_running_anchor_is_inflight_unknown`, `test_duplicate_durable_anchors_are_terminal`,
  `test_wrong_scope_gets_generic_refusal`, `test_wrong_bearer_fails_before_lookup`
- in process: `test_normal_continuation_and_retry_replay_with_flag_on`, `test_identical_openings_are_not_refused`,
  `test_idle_expiry`
- failure: `test_dispatch_intent_write_failure_sends_nothing_and_keeps_committed`, `test_failed_dispatch_is_terminal`,
  `test_commit_write_failure_exposes_no_reply` (JSON, SSE), `test_uncommitted_reply_is_not_replayed`
- budget: `test_rebuild_budget_survives_restart`, `test_crash_pending_budget_is_charged`,
  `test_failed_start_releases_only_when_no_backend_started`, `test_two_recoverers_start_one_backend`
- store: `test_second_provider_cannot_acquire_store`, `test_flag_off_writes_nothing`, `test_bad_flag_value_is_refused`,
  `test_corrupt_store_is_refused_and_kept`, `test_unknown_schema_is_refused`, `test_missing_database_is_not_recreated`,
  `test_unsafe_store_is_refused`, `test_corrupt_record_is_terminal`, `test_store_holds_no_request_or_reply_text`,
  `test_record_count_is_bounded`
- drain: `test_sigterm_drain_both_wires`, `test_sigterm_drain_deadline_leaves_running_unknown`
- real subprocess, kill -9: `test_kill9_between_turns_child_finishes`, `test_kill9_mid_turn_is_refused`

- retirement: `RetirementTests` (real backend processes that try to take the lock while they live), `FenceTests`
- lineage: `test_a_missing_lineage_is_corrupt_never_zero_used`, `test_a_lineage_lost_while_running_refuses_its_rebuild`,
  `test_a_lineage_lost_while_running_refuses_the_next_turn`, `test_an_owed_record_is_written_with_its_lineage`
- store failures: `test_commit_write_failure_exposes_no_reply_on_responses` (JSON, SSE),
  `test_a_full_disk_exposes_no_reply_and_damages_no_record`, `test_a_database_another_process_holds_sends_nothing`
- installed clients, opt-in (`CORTADOS_TEST_INSTALLED_CLIS=1`): `InstalledClientTests`, Claude Code and Codex each through a
  drained restart in the middle of a tool loop, against the fixture's fake model: no network but localhost
  (sandbox-exec), no real login readable. Skipped otherwise: it needs installed clients of a version nobody pins.
  Run 2026-12-02: Claude Code 2.1.335 and codex-cli 0.172.0, both continued.

**For the owner (none blocks slice 1):** E1 encrypted replay, E2 per-run capability, E3 promised outage, E4 buffering on
streaming lanes, E5 new limits, the backend guardian, turning the flag on, a shorter drain bound.

---

# #107 — provider restart survival (proposed; not build-approved)

## Contract and evidence
- Planner task `t20261202174446-3b05c028`; baseline `5603669dc5bc72b5a5de896b55c13c8687abbdc8`.
- Goal: the same child process continues across a bounded provider outage, without
  re-routing its conversation or automatically repeating an already-issued client tool.
- This is a design, not implementation or a claim of acceptance. No service was touched.
- Standards: `~/code/Ai-Coding-std-workflow/standards/00-ENGINEERING-STANDARD.md`
  ENG-08–12; `standards/01-QA-GATES.md` QA-01/03–08; `~/code/cortados-stack/cstack/LIFECYCLE.md` §2–3.
- Current facts below are baseline-pinned repo-relative `file:line` citations.
- Adopt/extend Registry recovery and the wire transcript renderer; do not build a second router.
- Important: **durable ReapedConversation alone is insufficient** for every crash window.

## What exists, what breaks
- Idle reaping alone saves a recoverable writer, with count eviction (`provider/server.py:1950–1983`,
  all `provider/` paths below mean `cortados_router/provider/`). Recovery retains only the
  last reply anchor, route, Codex home, shared budget, quota floor and run clock
  (`provider/server.py:2061–2093`); no last-response replay or pending-tool ids are retained.
- With no live writer, that record can trigger rebuild; a restart loses it and gives terminal
  no_writer, not the historical endlessly-retried 409 (`provider/server.py:1395–1458`).
- Rebuild reuses the old route/home and shared budget, but gates, pending reservations,
  publication and recovery consumption are memory-only (`provider/server.py:1581–1675`).
- `conversation_scope` hashes wire, User-Agent/client name and asserted identity, NOT the
  authenticated credential (`provider/server.py:1273–1278`). The identity headers are explicitly
  advisory under the shared bearer token (`provider/server.py:640–649`). This is not run auth.
- Model endpoints authenticate the owner bearer, not dashboard/scoped-view credentials
  (`provider/server.py:2368–2395`). Merely persisting current scope cannot meet run isolation.
- Reply replay is memory-only and capped at 1 MiB (`provider/server.py:2027–2051`);
  lookup requires matching history and new-turn fingerprint (`provider/server.py:1677–1701`).
- CLI commits fingerprints before delivery (`provider/server.py:4588–4612`); vendor does likewise
  and can undo on delivery failure (`provider/server.py:3152–3168`). Local/API have callbacks
  immediately before terminal bytes (`provider/server.py:3549–3558`, `provider/anthropic_proxy.py:734–778`).
  Streaming API already forwards earlier chunks: adding an fsync to those callbacks is not enough.
- Codex transcripts are redacted, asynchronous, lossy-on-write-failure evidence; ephemeral threads
  stay intentional (`provider/transcripts.py:1–32`). Never use these as an authoritative recovery log.

## Lane matrix: state lost / reconstruction / replay safety
| Lane | Lost state and reconstruction from the client's request |
|---|---|
| Claude CLI | Process, shim queues and pending tool rendezvous; new isolated bridge, same model/account/config directory, system/tools from request, transcript seed. No vendor resume. Built-ins/hooks disabled, only client tools (`provider/bridge.py:1–4`, `:176–193`). |
| Codex app-server | Process/thread and dynamic-tool call mapping; new ephemeral thread on frozen canonical CODEX_HOME, replay seed and results as text; do not deliver old ids into new RPC. Built-ins disabled (`provider/codex_bridge.py:1–5`, `:186`, `provider/server.py:1233–1242`). |
| Local | No persistent model conversation: restore binding/node/model/context/bind reason; resend full body through existing admission/effect guards. Local factory is binding-only (`provider/server.py:1213–1216`); continuation guards remain mandatory (`provider/server.py:3533–3565`). |
| API credit | Binding plus unknown in-flight upstream outcome; restore model/key-slot identifier and reservation id, NOT key. Preserve conservative unsettled billing; a retry is a new charged attempt, never settle old spend to zero (`provider/anthropic_proxy.py:719–727`). |
| Cursor / agy | Stateless text-tool turn, fresh sandbox; restore lane/model/pin/account references, run preflight again. Corrective retry and cleanup already exist (`provider/vendor_lane.py:87–144`); enabled switch still gates factory (`provider/server.py:1217–1224`). Do not enable a lane for recovery. |
- Seed rendering already marks history and turns tool results into labelled text
  (`provider/anthropic_wire.py:556–602`, `provider/server.py:4553–4560`). It is context, not tool execution.
- Existing automatic lane moves can re-route (`provider/server.py:3661–3734`); recovery must
  not accidentally use those as an unavailable-binding fallback. A later explicit policy move
  remains a separate, journalled transition, with the original boundary/floor/exclusion checks.

## Required decisions (block affected build slices)
- [ESCALATE E1] Exact lost-response replay requires an outbox: fingerprints cannot reconstruct
  text or tool arguments, and re-generating a delivered tool call can repeat an effect. Recommend
  an **encrypted exact-response outbox**, not plaintext replies, with an approved AEAD dependency
  (e.g. cryptography AES-GCM) and an OS-credential-store master key. This needs dependency approval;
  no home-made stdlib cipher. No prompt bodies; no plaintext reply bodies/secrets at rest.
  Even encrypted reply retention is a privacy change; owner must approve it. Redaction cannot
  replace encryption here because it changes tool arguments, reply anchors and exact replay.
- [ESCALATE E2] Shared-token holders can impersonate any run header today. Recommend a random,
  per-run recovery capability issued by the authenticated runner setup, held only in the child's
  protected launcher environment, with its keyed digest stored server-side. Separate from bearer;
  not copied into model text, logs, exports or backend environment. Issuance requires trusted host
  runner credentials, a registered task and create-once binding; shared bearer alone cannot reissue
  another run's capability. Bearer revocation invalidates its namespace. Remote host setup is required.
- [ESCALATE E3] Recommend initial availability promise: outage ≤120 s; retry at most 120 s total
  per interrupted request (including connects, sleeps and recovery waits), bounded by remaining
  child lifetime. Longer downtime reports provider_unavailable, never restarts the whole child.
  120 s is a proposed restart envelope, not a measured SDK guarantee. Owner approves after measurement.
- [ESCALATE E4] Recommend recoverable responses be buffered until durably committed, including
  streaming/local/API. Heartbeats may precede commit but NO text/tool argument blocks may do so.
  This changes time-to-first-token. Without it, partial streamed tool effects cannot be proved safe.
- [ESCALATE E5] Recommend 3 h inactivity retention (existing recovery TTL), 128 inactive lineages,
  64 KiB metadata/lineage and 1 MiB encrypted reply/branch; never evict live/pending-tool records.
  Active count follows MAX_SESSIONS; refuse new openings at capacity. One retained reply per branch.
  Oversize reply becomes a terminal reply_too_large BEFORE exposure, not silently unreplayable output.
  These proposed limits bound disk/scan/delay; lower caps deny valid work, higher caps retain more
  private state. Measure real response sizes/fsync latency and approve before enforcing new caps.

## Durable owner and exact schema (new provider/recovery.py)
- Store is Canonical for binding/turn ownership, not a content transcript. Registry is its live view;
  exactly one writer component; server calls it on opening, dispatch, commit, move, fail and retire.
- Layout: `$CORTADOS_HOME/recovery/v1/{state.sqlite,provider.lock}`; directory 0700, files 0600,
  umask 077. Validate owner uid, regular files, no symlink/hardlink, and anchored parent before open;
  reuse audited primitives from compaction/store.py, not the transcript writer's background queue.
- SQLite schema/user_version=1, foreign_keys=ON, synchronous=FULL, journal_mode=DELETE; journal
  inherits 0600. Each state transition is one transaction, not separate JSON files for binding/budget.
  SQLite's rollback journal fsyncs commit; initialize DB privately, fsync, atomic rename and fsync
  directory before admission. No asynchronous “saved later”. Test actual reopen after process death.
- Tables/fields (reject unknown mandatory version/enum, invalid type/range, missing required field):
  `principal(id, bearer_hmac, credential_epoch, revoked_at)`;
  `run(id, principal_id, capability_hmac, started_at, absolute_deadline, revoked_at)`;
  `lineage(id, principal_id, run_id, used, pending_attempt_id, retry_deadline, expires_at)`;
  `branch(id, lineage_id, parent_id, generation, revision, wire, client_scope_hmac, state,
  opened_at, last_commit_at, expires_at, history_length, history_chain_hmac, last_anchor_hmac,
  route_json, route_digest, system_hmac, tools_hmac, min_left_pct, route_logged, tool_effect_seen)`;
  `turn(id, branch_id, ordinal, base_revision, input_hmac, pre_history_hmac, status,
  dispatch_generation, attempt_count, attempt_deadline, backend_kind, reservation_id,
  result_anchor_hmac, awaiting_tool_ids_json, tool_result_hmacs_json, failure_code,
  retry_not_before, response_ciphertext, response_nonce, response_key_id, response_bytes)`.
  Every row also has `integrity_hmac`; the encrypted response includes wire id/model/blocks/stop/usage
  and allowlisted response metadata, sufficient to regenerate the same wire reply and tool ids.
- IDs random internal UUIDs; raw run id retained only as non-secret binding id. Fingerprints are
  versioned HMAC-SHA256 over canonical wire data, with domain-separated installation keys, not
  guessable bare text hashes. AEAD associated data binds schema/principal/run/branch/ordinal/route.
  Key references are opaque ids; key bytes live outside this directory, never git/env passed to backend.
- `route_json` is a strict allowlist: provider/model/lane/account id, canonical config_dir/Codex home,
  pool id, route id, band/window, asked pin/pick, review exclusions, floor, context limit,
  local node/model identity + policy revision + bind_reason, API key-slot id, local-cost-bound flag.
  No arbitrary router/S1 object, prompt snippet, credential, token, upstream header or URL secret.
- Route paths are local identity metadata, not login material. Compare current login/account and
  canonical path identity before reuse; missing/changed identity => binding_unavailable, never ambient login.
- Index lookup includes principal + capability/run + wire + scope + window + anchor/input fingerprint.
  A wrong principal/run gets generic terminal refusal, without revealing existence or stored route.
- Corrupt row/checksum/AEAD failure => fixed-category error + branch quarantined/refused, never re-score.
  Corrupt DB, unsafe mode or unknown schema => fail readiness for recovery namespace; no empty-store fallback.
  Missing key => locked_store, not new key creation over existing data. Never log payload or decrypted output.
- Prune expired inactive rows transactionally; run expiry never slides on repeated retries. Pending-tool
  branch expires at its original tool/run deadline; rebuild does not restart run_since. Expired/corrupt
  known anchors retain a refusal marker until run deadline so they cannot reopen as fresh work.
  Disk-full/fsync failure refuses dispatch/response; leave previous durable state, mark health degraded.

## Atomic protocol and every crash window
- States: OPEN → RUNNING → COMMITTED/WAIT_TOOL → RUNNING; REBUILDING is an owned attempt;
  FAILED_UNKNOWN, EXPIRED, REVOKED are terminal. Input hmac identifies exact retry, not just anchor.
- Acquire a process-lifetime exclusive flock for this store BEFORE listen/admission. A second provider
  cannot serve the same namespace, even on another port. No lease-timeout takeover of a live owner.
  Cross-host failover/shared network filesystems are out of scope; one local durable volume only.
- Per-branch CAS on revision/status chooses exactly one request; lineage budget reserved in the same
  transaction. Do not hold a SQLite transaction while starting/waiting for backend or writing socket.
  Recovery gates in Registry remain optimizations, never authority. Bound lock wait, answer busy.
- Before first backend dispatch: persist OPEN route binding and input fingerprint, then RUNNING intent.
  Crash before OPEN commits: no backend was allowed to start; identical first request can open normally.
  Crash after OPEN before first reply: recover by input fingerprint without any reply anchor.
- Mid-turn, no reply exposed: wait for old backend retirement (below), then restart only an effect-free
  model computation with the same input and supplied transcript. New billed attempt is counted;
  never pretend exactly-once inference or upstream billing. Unknown native-tool outcome refuses instead.
- Commit full normalized reply/outbox, output anchor, pending tool ids and budget consumption atomically
  BEFORE exposing ANY reply content; only then publish updated Registry state and emit response.
  Crash after commit/before or during send: exact retry returns decrypted SAME ids/blocks, no backend call.
  No “sent before durable” window remains. Delivery failure must NOT undo this durable commit.
- A continuation whose transcript contains the committed anchor is receipt evidence; accept its supplied
  tool results once by input/result hmac. Retire previous outbox only atomically with the next commit;
  keep last turn intent while running so delayed exact retries do not trigger fresh inference.
- Awaiting tool_result across restart: restore ids/deadline; never reissue calls just because transport
  rendezvous vanished. Seed fresh backend with historical calls AND supplied results as text.
  Missing/conflicting results refuse; identical request joins/replays. This is not client-tool rollback.
- During rebuild: persist attempt id/owner generation and budget pending first. New process first fences
  old backend; abandoned start can release pending only after retirement, retaining attempt/retry counts.
  Consumption occurs once on publication of replacement binding, not per retry. Crash after publication
  uses that replacement; lineage.used survives. A crash cannot reset budget by abandoning child rows.
- Two recovery requests: CAS winner starts backend; loser gets bounded busy or exact committed replay.
  Different inputs from same base do not race two effects; explicit forks require separate branches,
  shared durable lineage budget and independent route-window semantics matching existing fork rules.
- Failures persist fixed category, retry count and deadline. Permanent auth/corruption/fit/budget/native
  ambiguity is terminal. Retryable startup failure retains binding; retry never picks a cheaper account.

## Tool effects and orphan ownership
- Guarantee is transport at-most-once issuance of a committed tool call, not semantic model infallibility.
  A model may still independently ask for a similar action; approval/idempotency belongs to the tool.
- Existing bridge isolation means client tools execute in the child, not provider. Replaying the exact
  reply is safe only for a client's retry BEFORE it accepted that reply; clients must not execute a
  duplicate call id twice. Pin this compatibility assumption with a real-client test, not prose alone.
- Client transcript with tool_result is execution evidence, not permission to run that tool again.
  The provider never resumes the outer child's agent loop from scratch to recover an HTTP failure.
- Native web search/API server tools/vendor-native effects need separate classification: initial
  recoverable lanes accept client-tool-only requests and audited no-native-effect adapters. Reject
  unsupported native tools BEFORE dispatch; after an unknown native effect, FAILED_UNKNOWN terminal.
  Reads/search still spend quota or leak queries; no blanket “all tools are safe” exception.
- Existing close() writes/closes stdin then kills on timeout (`provider/bridge.py:401–421`,
  `provider/codex_bridge.py:874–900`); vendor runs process groups (`provider/vendor_sandbox.py:240`, `:304–305`).
  These do NOT establish cleanup after provider SIGKILL. Never kill a PID from stale disk metadata.
- Add an independent backend guardian/launch broker: owns each process group, registers it BEFORE exec,
  watches a dedicated provider-liveness pipe, TERM then KILL on EOF, waits/reaps and releases generation
  lock only after descendants exit. No inherited pipe writers/lock fds in backends. New provider waits
  for retirement lock before recovering. Broker death is NOT proved by an unlocked flock: supervisor
  must acknowledge generation cleanup; missing acknowledgement fails readiness, including after reboot
  until boot-identity proves old processes impossible. Test PID reuse and guardian crashes explicitly.
- Local gate owns scheduler retirement already; do not kill shared Ollama/MLX servers. Cancel requests via
  existing gate and preserve retirement fencing. Remote API computation cannot be recalled reliably;
  conservative ledger reservations survive; no automatic stale-release/reconcile just to enable retry.

## Client retry, stop and routing rules
- Child launcher uses provider URL/token and custom run headers (`cortados_router/session.py:339–365`,
  `cortados_router/child_tasks.py:2651`); it does not define a restart-specific HTTP retry window there.
  Repo documents SDK retry classes: 408/409/429/5xx, terminal 400 + x-should-retry:false
  (`provider/server.py:160–164`); busy currently 529 (`provider/server.py:170`, `:4709–4717`).
- Connection refused has no HTTP status/Retry-After. Exact installed CLI retry duration and partial-SSE
  acceptance are NOT verified by those comments. Static installed-client inspection was blocked by
  the shell safety hook; no paid client was launched. Measure pinned child CLI against fake endpoint.
- Proposed contract: pre-stream recovery/drain/busy = 503 overloaded_error, Retry-After:1;
  terminal recovery refusal = current wire terminal 400/invalid_prompt + x-should-retry:false.
  Never repeated 409/no_writer for known recoverable state. Partial transport failure retries same input.
  Client compatibility gate must prove recovery fits E3; if SDK cannot, add a bounded request-level
  child relay (not process restart) in a separately scoped slice, preserving body/auth and call ids.
- SIGTERM currently has no installed handler in server startup; serve_forever finally drops sessions,
  with daemon request threads (`provider/server.py:5099–5100`, `:5290–5307`). No repo provider service
  stop configuration was found; launchd grace on the Air is unverified, not assumed.
- Proposed SIGTERM handler only signals drain; coordinator stops new admission with retryable 503,
  lets current turns commit within remaining outage envelope, checkpoints waiting-tool bindings,
  retires backends and releases singleton ownership last. Do not wait 3 h for client tools.
  At deadline, abort unexposed work into recoverable intent. SIGKILL uses guardian + durable journal.
- Recovery bypasses execution_routing.select entirely (selection currently owns new choices:
  `provider/routing.py:1–6`). Preserve frozen pins/account/pool/Codex home/review exclusions and
  tightest floor; recheck safety/config/fit/quota without re-scoring. Existing local-cost effect move
  remains explicitly journalled policy, never smuggled into crash recovery as a fallback.

## Rollout, exams and bounded build graph
- Proposed flag CORTADOS_PROVIDER_RESTART_SURVIVAL=off initially; enable only after E1–E5 decisions
  and independent verification. Rollback disables new durable bindings, NOT interpretation of existing
  records: drain/expire them on compatible code first. Old binary cannot safely read v1; no hot rollback
  while children depend on it. No migration from transcripts; pre-flag conversations have no guarantee.
- New exams (planner commits separately before dispatch; NOT authored/executed by this design task):
  `tests.test_restart_survival`: test_kill9_between_turns_child_finishes,
  test_kill9_midturn_child_finishes, test_commit_before_exposure_lost_reply_replays_same_tool_id,
  test_tool_result_after_restart_not_reexecuted, test_first_turn_intent_without_anchor,
  test_rebuild_crash_preserves_lineage_budget, test_two_recoverers_one_backend,
  test_overlap_provider_cannot_admit, test_wrong_bearer_or_run_refused,
  test_corrupt_record_and_missing_key_fail_closed, test_fsync_failure_no_exposure,
  test_guardian_eof_reaps_only_owned_groups, test_guardian_crash_blocks_recovery,
  test_sigterm_drain_then_restart, test_all_lanes_preserve_route_and_unknown_api_reservation.
- E2E ground truth: real provider subprocess + fake backend with barrier-controlled turns, temporary
  home/port, external effect counter owned by child client. SIGKILL provider between replies and while
  backend computes, restart on SAME store/port; same child finishes, counter=1, frozen route unchanged,
  no old process group remains. Also kill after durable commit before send and after tool dispatch.
  Scripted child covers protocol deterministically; opt-in installed-Claude child against that fake
  backend proves actual SDK retry/tool-id behavior without vendor calls. Both required before release.
- Planned acceptance: `CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_restart_survival`.
  This command is intentionally RED/missing until exams land; it is not present-day green evidence.
- Sequential vertical slices (each separate worker ≤2 h estimate; no parallel shared-server writers):
  A: metadata-only between-committed-turn recovery + scope/capability; owns recovery.py, server.py,
  session.py/child_tasks.py and focused tests; no promise for lost responses. Split trusted issuance
  from storage/wiring first: combined auth + persistence is unlikely to fit one 2 h worker.
  B: guardian fencing and first-turn/mid-turn intents; owns process launch seams + recovery/server tests.
  C: encrypted outbox + CLI buffer-before-exposure and exact retry/tool-result tests.
  D: local/API/vendor buffer/ledger integration and lane parity; split one lane per worker if >2 h.
  E: client compatibility/retry envelope, SIGTERM and kill9 E2E. Each depends on prior verified SHA.
- Full guarantee is NOT a credible single 2 h task. Smallest useful slice A fixes the reported
  between-turn restart symptom but cannot honestly satisfy all windows; E2E mid-turn goal needs B/C/E.
  Every brief pins its start SHA, disjoint owned paths and separately committed read-only exam paths;
  plan owner must produce graph.json and pass cstack graph-check before BUILD. This prose is not that package.
- Worker gates: red exam → focused green → throwaway-home full unittest suite → verify-router evidence;
  independent verifier re-runs and separate reviewer judges exact SHA. No self-approval or deployment here.
  This design task runs only documentation checks; full suite deliberately NOT RUN at owner's request.
- Decision log (proposed, not ratified): extend existing recovery; no transcript restore; no re-score;
  no plaintext outbox; no stale-PID killing; no unlimited SDK retries. E1–E5 remain owner decisions.
