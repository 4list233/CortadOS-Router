# #170 child model pin backstop

## Contract
Only the owner may name a model pin. Child launcher defaults and small/fast calls use `cortados`. Login-mode children receive none of the routing overrides. A child run's bare Claude id is a band hint, not a vendor restriction: score with S1, retain hard rules, and let scarcity choose across all served vendors. Side queries retain at least the Sonnet-family reference band and fall back to the existing subscription classifier route on unavailability. Explicit pin spellings and requests without a run id retain their behavior. Nested callers may not supply model pins to start_task or route_task; requester and remote host enforce the deeper depth.

## Acceptance
```
env -u CORTADOS_CHILD_TASK -u CORTADOS_WHOLE_SESSION -u CORTADOS_DELEGATE_BUDGET CORTADOS_HOME=$(mktemp -d) CORTADOS_TASKS_DIR=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_session tests.test_session_route tests.test_provider_routing tests.test_nested_tasks tests.test_child_tasks tests.test_subagent_mcp
CORTADOS_HOME=$(mktemp -d) CORTADOS_SCARCITY_REFRESH=off python3 -B cortados_router/core.py table
```
Then full suite, verify-router, and separate-task verification/review. No real child, vendor CLI, ssh or live-state writes in tests.

## Reuse / boundaries
Extend session.launcher_env, routing.choose/choose_side_query, and child_tasks depth checks; use the same pin-depth primitive from the MCP tool. core.resolve and api_credits are unchanged. Explicit launcher models already pass through session.resolve_model to sub/<model>.

## Decisions
- Family-to-band hints use tiering.band_references; versioned names in the same Claude family share that hint. It is never a candidate filter.
- Existing sensitive-routing protections remain prior to subscription fallback.
- Independent review is a parent-orchestrator responsibility; this worker cannot approve its own candidate.
