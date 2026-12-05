# #183 integration handback — 2026-12-04

## Identity and candidate

- Role: worker; task `t20261204220959-f28f99a6`; branch `feat-183-qwen4-r2`.
- Base: `7693112`; required source: `03172ed6ad332a8149cda337b893ce94634897cf`.
- Merge: `1a59f32`; red regression: `7880c59`; implementation: `96cc30a`.
- Full suite started on `96cc30a`. Subsequent changes are documentation only (`a833a49` and this handback).
- Builder checks pass; independent verifier/reviewer approval is NOT RUN by this worker.
- Stack: feature / built-to-last, 0.2.0. The stop gate runs after handback; its result is not claimed here.

## Merge and implementation

Only `decisions.tsv` had a textual conflict: retained both sides' appended decisions and removed conflict markers.
All other files merged automatically. Inspected the combined routing, local relay, gate/context guard, table and verification changes:
current main's model names, band definitions, local-orchestrator behavior, steering and usage balancing remain;
Qwen4 adds its exact tag and R0 rule without an invented benchmark index.

The small continuation fix reuses `routing.request_sensitivity` and `routing._stamp_sensitivity` at the existing local relay.
A later marked automatic local turn keeps its model but uses the sensitive boundary (no shell).
If continuation admission fails, marked or unknown-sensitivity history is refused rather than moved to cloud.
Pins and local-orchestrator profiles keep their existing behavior. The conversation's stored binding is unchanged.

## Commands and results

All tests used a newly created throwaway `CORTADOS_HOME` and `CORTADOS_SCARCITY_REFRESH=off`.
The command hook requires the temporary path to be computed separately and then supplied literally;
the portable equivalents below use shell variable notation only for readability.

```sh
TEST_HOME=$(mktemp -d)
export CORTADOS_HOME="$TEST_HOME" CORTADOS_SCARCITY_REFRESH=off
python3 -B -m unittest tests.test_qwen4_local tests.test_local_catalog tests.test_local_switch tests.test_provider_local_auto tests.test_provider_sensitive tests.test_local_effort_reroute tests.test_local_orchestrator
python3 -B -m unittest tests.test_qwen4_local.LowThinkingTests.test_later_sensitive_turn_keeps_qwen4_but_removes_shell
python3 -B cortados_router/core.py table
python3 -B scripts/suite_slot.py run -- python3 -B -m unittest discover -s tests -t .
git merge-base --is-ancestor 03172ed6ad332a8149cda337b893ce94634897cf HEAD
git diff --check
python3 -B scripts/tracker_check.py
```

- Red regression: 1 test failed because the later sensitive turn still offered Bash.
- Focused group: 310 tests, OK, 130.680 seconds.
- Regression after adding the failed-admission/no-cloud assertion: 1 test, OK.
- Table: `table v 28 ok`.
- Full suite: **7357 tests, OK, 20 skipped, 4248.531 seconds**; 7337 non-skipped cases. Exit 0.
- Required ancestor: exit 0.
- Whitespace check: exit 0.
- Tracker at start and final check: clean.
- Lint/static typing: NOT APPLICABLE; no configured lint or static type checker was found. Whitespace checks are not type-check evidence.

## Router verification evidence (privacy-safe summary)

Ran `python3 -B .claude/skills/verify-router/verify.py` after the full suite, under an empty environment
with only PATH, throwaway HOME/CORTADOS_HOME, scarcity refresh off and an explicitly unavailable local S1 endpoint.
No live config was read and no real scorer/model was called. The script's “live home untouched” check therefore
describes the temporary HOME, not an inspection of production.

**25 PASS, 14 BLOCKED, 0 FAIL; overall BLOCKED.** Exit 0 does not mean fully verified.

| Check | Result |
| --- | --- |
| Table validates; decision returns a route; degraded scorer never defaults to Claude | PASS |
| Trivial face stays on cheap ladder after index refresh | BLOCKED: S1 intentionally unavailable |
| Outward request floors blast radius | BLOCKED: S1 intentionally unavailable |
| Provider degraded routing; busy/timeout single-call behavior | PASS |
| Friendly pin and ambiguity; local-orchestrator boundary/no cloud fallback | PASS |
| Batch band cap on degraded request | PASS |
| Batch outward floor and required-index cap | BLOCKED: S1 intentionally unavailable |
| Band-window degraded routing; subagent not windowed | PASS |
| Band-window outward floor and hard-turn lowering | BLOCKED: S1 intentionally unavailable |
| Route-pick selection; subagent free routing | PASS |
| Route-pick escalation | BLOCKED: S1 intentionally unavailable |
| Qwen4 explicit local routing without proxy score | BLOCKED: S1 intentionally unavailable |
| Degraded auto-local refusal | PASS |
| Local availability and outward-auto-route constraints | BLOCKED: S1 intentionally unavailable |
| Degraded sensitive-local refusal | PASS |
| Scored sensitivity/outward-effect gate | BLOCKED: S1 intentionally unavailable |
| API expiry/pacing and continuation gates (fakes) | PASS |
| Local proxy-index placement; degraded index-route refusal | PASS |
| Scored index-route placement and outward refusal | BLOCKED: S1 intentionally unavailable |
| Sensitive variants and cloud notice (fakes) | PASS |
| Pool split, grant pacing and frontier selection (synthetic inputs only) | PASS |
| Scored frontier selection | BLOCKED: S1 intentionally unavailable |
| Degraded continuation refusal | PASS |
| Scored local continuation recheck | BLOCKED: S1 intentionally unavailable |
| Temporary-state containment; no vendor CLI probes | PASS |

Raw test and verification output remains outside the public checkout. This summary intentionally replaces raw
log excerpts, addresses and routing dumps, as required by the publication constraint.

## Privacy findings on the earlier published branch

Without reproducing the values:
- `docs/QWEN4-183.md` contained operational memory/utilization/swap observations and installed-model inspection metadata.
- `docs/QWEN4-183-EVIDENCE.md` contained raw verification output, endpoint details and synthetic routing/pool dumps.
- `tables/resources.example.json` contained an operational swap observation.
- Inherited `docs/LOCAL-RESOURCES.md` included aggregate hardware-pool capacities, a live timeout count and a live free-memory observation.

Those items are removed from the current tip. Public model specifications/benchmark results and explicitly illustrative
configuration placeholders remain. **The required source commit remains an ancestor: tip cleanup cannot remove earlier
published content from history.** History remediation is an owner/integrator decision; no rewrite or push was performed.

## Deployment and remaining risks

Exact ordered configuration steps, gate restart command, provider restart requirement and rollback:
[QWEN4-183.md, Switch-over](QWEN4-183.md#switch-over--instructions-only-not-executed).

The installed provider service label/domain is not in this checkout; the operator must supply it.
No live inspection, configuration change, service restart, vendor CLI, download, model request, deployment,
main merge, push, PR or issue edit was performed.

The Ollama prompt estimate is not an exact tokenizer count. Non-ASCII is held to its byte bound. ASCII is a calibration
against Qwen4's own tokenizer (QWEN4-183.md, "Context ceiling"). Text built to use only common letter pairs without
being words can still read 10-14 % low near the limit. Hardware memory safety, media and actual Ollama thinking behavior
remain operator validation, not proven by fake-backend tests. S1-backed verification and independent review remain outstanding.
The configured global instructions path was absent; the checked-in instructions, engineering standard and installed
Stack lifecycle were read.
