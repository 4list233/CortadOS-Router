# Connector broker (#76): integration of the design and stages 2a and 2b

Task `t20261203172030-7d39e207`, Stack role worker, 2026-12-03. Branch `feat-76-broker-stage2-int`, base main `7bf5361`.
The design is `docs/CONNECTOR-BROKER.md`. The author does not approve this work: it needs a verifier and a security
reviewer.

**Nothing is live.** No router, provider, script or hook imports the broker (`tests/test_broker_contract.py` checks it).
Nothing was deployed or installed, no user was created, no sign-in happened and no real credential was read. Test sockets
were bound only in temporary directories; the adapter tests' fake upstream listens on loopback.

## What was merged

Three merge commits, no conflicts, no rebase:

| Branch | Content |
|---|---|
| `wip-76-broker-doc` `0fc6ee7` | Design round 6 (won over the older copy in the other two) |
| `wip-76-stage2a` `6777ad0` | Audit log, crash recovery, lifecycle |
| `wip-76-stage2b` `b1b331f` | Sockets, manifest, adapters, gh-read executor |

2a's change to `tests/__init__.py` is kept. It points the broker's audit state at two temporary directories for the suite,
next to the same guard for child tasks. It changes no production behaviour: `paths.py` refuses the real paths whenever
unittest is loaded, so without the line a test that asks for the default fails instead of touching them.

## The four blockers of review `t20261202173704-e0fbefe5`

| Blocker | Round 6 | Now |
|---|---|---|
| Stage 3 fresh-host acceptance | **Not fixed.** The test was specified, but the install steps could not produce a working host: nothing installed the root checkpoint helper or gave it a socket, and nothing created the broker's state directory | Both are in install steps 2–5 and 9 and in the fresh-host test. Building them is stage 3 |
| Tailnet HTTP data plane | Fixed in the design; the closed audit schema could not record what it asks for | `mint` takes `listener` and `peer_ip`; the audit schema records them. The listener itself is stage 2c |
| `mint.sock` and `owner.sock` in one directory | Fixed in the design; the code did not enforce it, and would have refused every real directory on macOS | One directory and one group per socket, checked at start and on every connection |
| Offline audit verify could not read its inputs | Fixed in the design; not in the code | `audit.verify_main`: root, read-only, no arguments. Stage 3 installs the program |

## Gaps fixed in the code

Red tests are commit `d685c58`, the fixes `a02473f`.

- **A stored secret could reach a session.** A server that repeated its own key in a result or an error passed it to the
  task (the old stdio test relied on this). All three adapters now refuse such a result, and any GitHub or `cbt_` token.
- **A PAT could be given to a broker-run server.** GitHub env names, a `github/` secret and any value shaped like a GitHub
  token are refused before the process starts.
- **The ask-first rule could be skipped.** `kind` was optional free text and Google Drive was spelled differently from the
  design, so a Drive server could load without `confirm: always`. `kind` is now a required closed list.
- A failed call could not be audited: the audit schema refused most of the adapters' reason codes. One contract test now
  checks that every code is in the design's §12 and that every upstream code can be recorded.
- After a crash, a leftover socket file stopped the daemon from ever binding again.
- Rule events, `audit_verify`, socket reason codes and the test guard for the new directories now match round 6.

Every lifecycle row L1–L26 names a test that exists; `test_lifecycle_table_complete` reads the design table and checks it.

Existing tests changed only where round 6 renamed something (`targets`, `google-drive`, two reason codes, secret names), and
in the stdio test, which now proves the file's content by digest because the value itself may not come back.

## Decisions

All `[BOUNDED]`, also in `decisions.tsv`:

- The checkpoint helper is a root LaunchDaemon on its own socket (D-B44).
- A result holding a credential is refused whole, not masked (D-B45).
- Listener refusals are `call_decision: denied` records whose call fields may be null.
- A manifest's `content` is `external` or `owner`, after D-B12.

## Owner questions

| Question | Recommendation |
|---|---|
| Do **reads** of email, Slack and Drive also need your approval? Round 6 asks only for writes and above | Keep reads unasked: asking on every read makes the connectors unusable unattended |
| Where does the pinned `gh` program come from? On the Air it is in your home folder, where any session running as you can replace it | Let install copy the reviewed `gh` to a root-owned path, as the example config assumes |
| OD-1 to OD-6 in §14.1 of the design are still open | Keep the defaults written there |

## Stage 2c (task `t20261204044658-e27c46c0`, 2026-12-04, worker; not yet verified or reviewed)

Built, still a library nothing imports: `tokens.py` (digest-only mint, constant-time verify, monotonic expiry,
revocation, listener and peer binding), `policy.py` (scope, five classes on `connectors.decide`, confirm-always, exact-call
asks and grants consumed once, band floor and its shadow file, taint, private ask files), `rules.py` (narrow rules, §5.6),
`server.py` (relay and tailnet listeners, mint/owner socket handlers, MCP sessions, `calls.jsonl`, the daemon's start
order and fatal path). `mcp_http.py` now also refuses a result holding the stored refresh token. Tests:
`test_broker_tokens`, `_policy`, `_rules`, `_server` (red commit `5e78f05`). Defaults used for open owner decisions and
every `[BOUNDED]` choice: `decisions.tsv` 2026-12-04 rows.

Still open after 2c: the shared fixtures `fake-mcp-stdio` / `fake-gh` (tests use in-process fakes); adapters still refuse
results over 256 KiB instead of truncating; OAuth refresh's `secret_set` intent (stage 3, with the store); secret names
over 64 characters; per-token 0600 record files (not built: the `token_minted` record is the metadata, D in
`decisions.tsv`); the band source (`routes:band`, stage 4).

### Security review of 2c: fixes (task `t20261204062839-deb9618f`, 2026-12-04, worker; not yet verified or reviewed)

All ten findings and the token check held when reproduced. Red tests: `766be13` and the later "(fails)" commit.

| Finding | Now |
|---|---|
| F1 rule lets through a changed call | On confirm-always servers a rule covers the identical call (D-B46, strict default until OD-1) |
| F2 hidden refusals | `refusals.py`: a budget per caller, the rest counted in the chain (D-B47); 400, 405, 411 and 413 audited |
| F3 `pending` unusable | Over 64 KiB as shown: `ask_too_large`. `pending` and `rule_list` are paged |
| F4 `tools/list` | Taints the run |
| F5 slow upstream | No lock held over an upstream; a revoked task is fenced first |
| F6 rule removed mid-decision | Denied `rule_not_found`, audited |
| F7 keep-alive desync | The connection closes when the body was not read |
| F8 second token for a task | Refused `task_revoked` |
| F9 unbounded state | 32 sessions per token; slots, counts and dead tokens are pruned |
| F10 tailnet `/health` | Only `{"ok": bool}` |
| 6.1 token compare | A grant is consumed only by the token that asked |

What the owner will notice: on email, Slack and Drive a rule needs three approvals of the identical call, and a run that has
read outside content never counts, so such rules will be rare. File uploads over 64 KiB that need approval are refused.

Left as is:
- A broker restart forgets which tasks ended; the runner must not re-mint after one (6.2 already says so).
- The band source (stage 4) is called under the policy lock, so it needs a short timeout there.

### Re-review of the fixes (task `t20261204070756-3f183f76`, 2026-12-04, worker; not yet verified or reviewed)

All three findings reproduced. The "test: activity after a revocation" commit fails without the fixes.

| Finding | Now |
|---|---|
| 1. Upstream activity after a revocation | `adapters/gate.py` decides admission at each send, in all three adapters; process starts and OAuth refreshes are waited for. The exact guarantee is in the design, §7 |
| 2. Refusal records out of order | One queue, filled with the state change; one writer at a time. Nobody waits for a failing log |
| 3. Ended tasks kept forever | `ended.py`: one shared record, dropped after 54 h 15 min; older ids are refused by their date. The taint of an ended task goes too |

**For stage 4:** the runner's `revoke` can now answer `upstream_cleanup_failed`. The token is dead, but the runner must repeat
the revoke until it answers ok. **For stage 3:** the OAuth refresh needs its own timeout, because a revocation waits for it.

Left as is: an upstream that fails to close after a token *expired* keeps its pool place until a revoke for that task.

## What remains (as written before stage 2c)

**Stage 2c** (nothing built):
- `server.py` (both HTTP listeners), `tokens.py`, `policy.py`, `rules.py`, pending asks, `calls.jsonl`, `band-shadow.jsonl`.
- Their tests: `test_broker_server`, `_tokens`, `_policy`, `_rules`, with `test_tailnet_task_boundary`,
  `test_confirmation_rule`, `test_narrow_rule_boundaries`, `test_exact_single_use`, `test_unknown_outward` and the HTTP half
  of `test_no_secret_release`. The shared fixtures `fake-mcp-stdio` and `fake-gh` do not exist yet.
- **Until 2c exists nothing enforces the exact-call approval.** The manifest only guarantees the rule is declared.
- Limit refused requests before auditing them: each one is an fsynced record, so a tailnet peer could fill the disk.
- Results over 256 KiB are refused today; the design truncates and marks them.
- OAuth refresh must write its `secret_set` audit intent before it stores the new token.
- Secret names over 64 characters are logged as `invalid_name`; a doubtful operation on one blocks them all.

**Stage 3**: secrets store, admin CLI, sign-in, the install script (not run), the checkpoint helper's program and socket
transport, the `cortados-broker-verify` program, `test_fresh_host_broker_only`, three runbooks.

**Stage 4**: the runner principal and `start.sock` (its request schema too), the OFF switch, `child_tasks` wiring, the relay,
the band source, install step 10.

## Residual risks

- A server that encodes its key (base64, reversed) before returning it is not caught.
- A member of a socket's client group can hold the directory lock and keep that daemon from starting (denial of service
  only).

## Commands and counts

`CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.<module>`, system Python 3.9.6 on the Air:

| Module | Run | Result |
|---|---|---|
| `test_connector_broker_audit` | 52 | OK |
| `test_connector_broker_recovery` | 34 | OK |
| `test_broker_adapters` | 16 | OK |
| `test_broker_manifest` | 9 | OK |
| `test_broker_sockets` | 23 | OK |
| `test_gh_read_executor` | 10 | OK |
| **Six broker modules** | **144** | **OK** (123 before the fixes) |
| `test_broker_contract` (new) | 6 | OK |
| `test_connectors` (policy core, unchanged) | 30 | OK |
| **Total** | **180** | **OK**, none skipped |

- `python3 -B cortados_router/core.py table`: `table v 25 ok`.
- `python3 -B scripts/tracker_check.py`: clean.
- Full suite: **NOT RUN** by this task; the Stop gate runs it.
- `verify-router`: **NOT RUN**. It reads the live provider's config for the S1 address and token, which the brief rules out,
  and no routing code changed.
