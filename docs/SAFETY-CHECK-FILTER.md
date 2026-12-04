# Safety-check content-filter fallback — #193

## Contract and ownership

A permission check must run; a vendor refusal is not a verdict. The existing
`anthropic_wire.classifier_mark` / `ClientTurn.safety_check` recognizer defines
the scope. Only a tool-less safety check with the Codex app-server's structured
`codexErrorInfo: "contentFilter"` signal enters this fallback. Both mid-turn
error notifications and failed turn completions are recognized. Assistant text,
generic HTTP errors, and unrecognized diagnostic shapes do not qualify; they
keep the existing error behavior. No matching of the phrase “cybersecurity risk”
in model prose or user input.

- `provider/safety_filter.py` owns the typed error, metadata-only refusal record,
  and locked, process-local run preference. It stores only run IDs and timestamps,
  not prompts or answers. At most 1,024 runs, FIFO eviction, expiry six hours from
  the first refusal (the maximum child lifetime); reads do not extend expiry.
  Provider restart clears the preference. Eviction/expiry restores normal routing,
  never bypasses a check.
- `codex_bridge.py` converts the structured error before logging vendor text.
- `server.Handler._quota_fallback` records the refusal even if retry fails,
  remembers the validated run ID, and owns the single retry. Requests without a
  run ID still retry but cannot affect another request. Explicit pins are not
  moved. The outer child side-query fallback cannot add a third attempt.
- `routing.choose` restricts only recognized safety checks of a remembered run
  (or the immediate retry) to Claude subscription routes. Normal S1/scarcity
  selection, exclusions, quota floors and capacity still apply. The band floor
  is Sonnet's and Haiku is excluded. There is no fixed model/account ordering,
  API-credit or local escape. Explicit conflicting policy fails closed, and the
  degraded-scorer invariant is unchanged.
- `quota_move.move` reuses bounded admission, client deadline and cleanup. The
  replacement receives the same complete one-shot content and system prompt,
  with no rebuild instructions, shortening, or filter-bypassing rewrite. A second
  error or timeout is returned as an error. Nothing grants permission, caches a
  refusal as a verdict, marks subscription usage exhausted, or cools the model
  globally.

## Metadata

The original routes row receives
`safety_content_filter: refused; same safety check requires Claude subscription`.
Count that exact refusal marker, not every occurrence of the prefix: later
Claude-selected rows carry `safety_content_filter: safety checks require Claude
subscription` to explain their constraint. The warning contains a route ID and
fixed category only, never the vendor diagnostic or check content.

## Acceptance and worker evidence

Base: `05904a8`. Role: worker; independent review remains with a separate task.
New fake-backend tests were run red before implementation (502 instead of a
Claude answer, missing refusal record). An exact-content test also failed
against the inherited transcript-rebuild wrapper before the safety retry was
changed to replay the unchanged one-shot content.

Runnable requested acceptance (fakes only):

```sh
CORTADOS_HOME=$(mktemp -d) CORTADOS_VENDOR_LANES_CONFIG=/nonexistent \
CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest \
  tests.test_provider tests.test_provider_codex tests.test_provider_routing \
  tests.test_side_query_cache tests.test_codex_burst_limit tests.test_quota_move_admission
```

Final requested focused acceptance passed: **706 tests in 420.543s, OK**
(0 failures, 0 errors, 0 skips), on 2026-12-04. Log: local worker artifact
`/tmp/t193-focused-final2.log`. `git diff --check` passed; tracker check was clean
at task start. No full-suite or independent-review verdict is claimed.

The burst/safety module passed: 62 tests in 49.906s, including 13 new regression
methods. Two earlier broad focused runs were stopped by their owned task IDs
when the candidate changed; neither is counted as completed evidence.

Coverage adds exact structured recognition, unchanged check replay, terminal
and mid-turn errors, negative non-check and pin cases, unavailable/non-Claude
replacement, failed/timed-out Claude, metadata-only logs, run isolation,
bounded expiry, and actual scarcity routing with a Sonnet floor.

Per the task's explicit scope: no full suite, real model turn, live state write,
restart or deployment. These focused results are worker evidence, not complete
integration acceptance. Sample comparison of Claude/Codex verdicts is not part
of this change.
