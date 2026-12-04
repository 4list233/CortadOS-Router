# S1 retry deadline and account-scoped burst routing — worker evidence

## Contract and scope

- Every S1 attempt and its server timeout header use the remaining absolute caller budget. Backoff is bounded
  by that budget; an expired deadline starts no request. No-deadline timeout/retry behavior is retained.
- Burst avoidance and recovery keep (lane, model), including account suffixes. The fallback strictly excludes
  (provider, model); it does not add a client model-wide exclusion. Existing client exclusions and the S1 band remain.
- A healthy account may serve the same Codex model. Subscription ranking is unchanged; no raw usage percentages added.
- No push, GitHub write, deployment, service restart, real vendor CLI, or live state modification.

## Reproduction, before production edits

Regression commit: `4c299f1` (parent: requested release `5444413709e00e77142c993faea1dbfc724a2afd`).

With a fresh `CORTADOS_HOME` and `CORTADOS_SCARCITY_REFRESH=off`:

```sh
python3 -B -m unittest tests.test_s1_retry \
  tests.test_codex_accounts.SelectionTests.test_burst_cooling_and_probe_keep_the_other_account_available \
  tests.test_codex_accounts.SelectionTests.test_burst_strict_route_exclusion_keeps_same_model_on_other_account \
  tests.test_codex_burst_limit.BurstEndpointTests.test_burst_fallback_excludes_only_the_refused_account_route
```

15 run; FAILED (5 failures, 1 error). Exact failures: a second attempt after the bounded backoff should have ended;
an expired deadline still opened S1; retry reused 150 ms instead of 70 ms; cooling account A selected A through
relaxation instead of healthy B; fallback sent no account-specific route exclusion. The new strict-route contract
was absent (unexpected `exclude_route` keyword). The retry assertion was subsequently tightened to only 5 ms remaining,
also proving there is no 10 ms floor.

## Root causes and changes

- `core._ask_s1`: initial relative timeout reused on retry and unbounded sleep. Recompute each attempt and
  update its header; cap sleep and check expiry before opening S1.
- `cooldown.avoid`: collapsed stored lane/model keys into model strings. Return full keys.
- `routing._choose_route`: build soft exclusions for the exact account/provider pairs; relaxation and its final
  record likewise check the pair, not every account serving the model.
- `quota_move.move` → `Handler._quota_fallback`: internal strict `exclude_route` contract replaces appending
  the model to the client's global header. A fake-backend test confirms the same model on another account is accepted.
- Rechecked `codex_bridge._lane_model`, `refused_since`, `note`, `clear`, and `routing._choose` probe release:
  they retain the chosen route's account lane. No changes to their account-key behavior were needed.

[BOUNDED] Keep this an internal provider/model parameter rather than changing public header semantics; review
exclusions must still cover the model on every account. See `decisions.tsv`.

## Green evidence (2026-12-04)

All commands used an isolated directory created with `mktemp -d`; state refresh was off.

```text
Focused:
python3 -B -m unittest tests.test_s1_retry tests.test_s1_breaker tests.test_codex_accounts
  tests.test_codex_burst_limit tests.test_quota_move_admission tests.test_provider_routing tests.test_review_avoid
Ran 275 tests in 51.031s
OK (0 skipped)

Task acceptance:
git merge-base --is-ancestor 5444413709e00e77142c993faea1dbfc724a2afd HEAD
env CORTADOS_VENDOR_LANES_CONFIG=/nonexistent CORTADOS_SCARCITY_REFRESH=off
  python3 -B -m unittest tests.test_codex_burst_limit tests.test_quota_move_admission
  tests.test_codex_accounts tests.test_side_query_cache
Ran 104 tests in 51.626s
OK (0 skipped)

python3 -B cortados_router/core.py table
table v 26 ok

python3 -B scripts/tracker_check.py
result: clean (session-start check)

git diff --check
exit 0
```

Machine-local raw outputs: `/tmp/router-worker-focused-final.log`, `/tmp/router-worker-acceptance.log`.
No configured static type checker was run; whitespace validation is not lint/type-check evidence.

## Remaining gates / reviewer attention

Per the explicit task brief, this worker ran focused tests only. The full-suite run, verify-router entrypoint
evidence (after that suite), and independent review remain with the separate verifier/reviewer; this is not a
claim that the entire router has passed those gates. No verification skill/settings files were edited.

Review the exact-pair matching in soft relaxation/recording and the internal fallback keyword forwarding.
Confirm the single-account behavior, client exclusions, chosen S1 band, and budget context propagation remain intact.
