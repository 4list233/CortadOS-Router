# Batch F release candidate handback

2026-12-04; branch `integrate-20261204-batch-f`; worker task
`t20261204103548-e5c4709f`. Builder evidence only, not independent approval.

## Contents and pinned inputs

Base: `05904a8` (main at dispatch). Merged in the requested order:

1. `integrate-20261204-batch-e`, `890864d5ea7813e257e40ad3a91dc5bba5825a9e`
   (merge `6adc710`): batch D polling/backoff/temp-root fixes, read-only
   `/route`, disabled spend caps and partial results, plus inert connector broker.
2. `fix-192-codex-edit-tool`, `b381c2cea0d5cdfbb99345c42bb918d06c1c8b68`
   (merge `9665273`): Codex edit guidance names only supplied known editing/shell
   tools, after alias resolution. Built-in tool restrictions remain unchanged.
3. `feat-193-safety-check-fallback`, `cb460856bc7a00241320dc1018737bcff3effa46`
   (merge `eb38b47`): a structured Codex content-filter refusal of a recognized
   safety check retries the unchanged check once on a permitted Claude subscription.

All three pinned inputs were checked with `git merge-base --is-ancestor`.

## Conflicts

**None in any of these three merges.** Git auto-merged AGENTS.md, codex_bridge.py
and server.py on the third merge. No side was discarded or manually resolved.
Historical conflicts within batch D are documented in docs/BATCH-D-HANDBACK.md;
they were not new conflicts in this integration.

## Review finding repair

Canonical owner: `provider/routing.py:choose`; reuse the existing
`side_query_fallback_allowed` protocol rather than adding a second retry owner.
A remembered run's initial Claude safety route now carries the ordinary backend
error fallback permission. It remains false for an immediate filter retry, an
outer side-query retry, a pin, a client-policy error or a restricting route pick.
Sensitive-policy checks remain in force.

The server still owns one outer attempt, with no recursion or loop. The filter
handler suppresses that outer attempt when it already owns a content-filter
retry. Both attempts still run the complete check; no error is converted into
an allowed verdict, and no weaker model/local/API escape is added.

Regression-first evidence: adding the fallback assertion to
`CooldownRoutingTests.test_remembered_safety_check_uses_normal_claude_selection`
before changing production code ran 1 test and failed with
`AssertionError: None is not true`. The additional
`test_remembered_safety_check_does_not_rearm_a_retry` covers initial eligibility
and both retry flags through actual routing selection. A controlled rerun loaded\nonly the original `choose` function from `eb38b47` in memory (no candidate file\nchange): both methods detected the old implementation, 2 tests / 4 failed\nassertions / 0 errors. The first harness attempt could not load the function\non Python 3.9 without its future-annotations flag; it was corrected before\nthe controlled run.

## Verification

Requested focused command (fakes only, no vendor model turn):

```sh
CORTADOS_HOME=$(mktemp -d) CORTADOS_VENDOR_LANES_CONFIG=/nonexistent \
CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest \
  tests.test_provider tests.test_provider_codex tests.test_provider_routing \
  tests.test_side_query_cache tests.test_codex_burst_limit \
  tests.test_quota_move_admission tests.test_child_tasks tests.test_cost_controls \
  tests.test_route_log_errors
```

Focused result: **992 tests in 612.185s, OK** (0 failures, 0 errors,\n0 skips), Python 3.9.6. The final run exited 0.\n`core.py table` on throwaway state: `table v 26 ok`.
Raw final worker log: `/tmp/batch-f-focused-final.log` (local, not a repository\nartifact). The first requested run (`/tmp/batch-f-focused.log`) reached the\ntool default 600-second background limit and was killed without a suite verdict;\nit is not counted as passing evidence. The complete command was restarted with\na 1,500-second limit.
`git diff --check` passed. Start-of-task tracker check: clean.

Full suite, verify-router evidence and independent review remain with separate
tasks, per dispatch. No full-suite or release-approval verdict is claimed here.
No live home writes, provider restart, real model turn or deployment was performed.

## Deploy notes (instructions only; not executed)

- No required new configuration for #192, #193 or this repair. Safety-filter
  fallback is automatic for recognized checks, with process-local run preference
  (1,024 entries, six-hour expiry); restart clears it. Ordinary requests remain
  unchanged. No database migration.
- Batch D: `tables/spend-caps.json` has `version`, `enabled`, `profiles`
  and `aliases`; ships `enabled: false`, empty active profiles/aliases.
  Proposed numbers/aliases are inert. Keep caps off pending owner resolution of
  D-17 versus #137. If separately authorized, configure confirmed profiles with
  `per_item_usd`, `per_day_usd`, `reason`, increment version, and deploy the
  provider before execution hosts. See docs/COST-CONTROLS.md.
- Broker remains inert: do not start its daemon, install sockets/secrets or enable
  runner wiring as part of this release. Example connector-broker config:
  `enabled: false`, `start_socket`, `outbox`; gh-read example:
  `gh_path` and empty `allowed_repos`. These examples do not activate anything.
  Stage 3 installation and stage 4 runner wiring are separate work; see
  docs/CONNECTOR-BROKER-HANDBACK.md and docs/CONNECTOR-BROKER.md.
- After independent gates and deployment authorization: update provider checkout
  and restart to load routing/bridge changes. Existing backend conversations
  may retain old bridge guidance until recreated. Update execution hosts for
  batch D partial-result handling; running tasks retain their loaded code.
- Update routed-subagents mod 0.4.3 and Pulse 0.6.4 on clients for read-only
  `/route` and slower polling; restart client sessions as appropriate.
  No plugin was installed or live-tested here.

## Rollback

Return provider and execution-host checkouts to `05904a8` and restart only under
separate operator authorization. This retains the released S1 deadline and
account-scoped Codex cool-down fixes, but removes batch D/E/F functionality,
#192 edit guidance and #193 safety-filter recovery. Content-filter errors then
surface as errors, never permission. No schema downgrade is needed; keep caps
off and broker uninstalled. Return client plugins to prior versions if needed.
Do not erase learned router state, task results or audit evidence.

## Publication and remaining gates

Only this branch is authorized for a normal push. No main merge, PR, tracker
edit or deployment is included. The orchestrator must arrange exact-head full
regression and a separate-task independent review before integration approval.
Standards were read from the available mirrors under
`/Users/4list/CortadOS/repos/Ai-Coding-std-workflow/standards/` and Stack's
`pack/LIFECYCLE.md`; the brief's `~/code` and `cstack/LIFECYCLE.md` paths
were absent on this host. The referenced global agents file was also absent.
