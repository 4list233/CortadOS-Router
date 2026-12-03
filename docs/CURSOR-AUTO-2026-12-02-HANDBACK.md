# Cursor automatic serving — worker handback, 2026-12-02

Task: t20261202174429-bc55a181 · role: Stack worker · bug-fix / built-to-last.
Base: 5603669. Regression-only commit: 7d3b72c.
Self-reported status: **BLOCKED on authorized live execution and independent verification**.
No deployment, push, live configuration change, or real vendor call was made.

## Specification and acceptance

An automatic Messages turn may offer Cursor only if it declares no tools, contains no
tool history, and the existing text bridge renders its complete contents within Cursor's
prompt-byte limit. Existing S1 non-degraded/outward/blast-radius gates still apply.
Other requests compete among the capable execution lanes before choice. Pins retain
their explicit text-tool bridge.

A runtime vendor failure before bytes reach the client may retry once on the existing
cloud execution lanes. Preserve the failed decision, link it to the replacement with
fixed-category notes (`vendor_<kind>: cursor`), and record actual_model and tokens only
on the serving route for that turn. Do not copy or erase earlier continuation usage.

Runnable focused acceptance (isolated state, no vendor CLIs):
```sh
CORTADOS_HOME=$(mktemp -d) CORTADOS_VENDOR_LANES_CONFIG=/nonexistent CORTADOS_SCARCITY_REFRESH=off \
  python3 -B -m unittest tests.test_provider_routing tests.test_vendor_lanes_routing tests.test_vendor_lane_driver
```
The supplied `tests.test_vendor_lane` does not exist; its maintained replacements are
`test_vendor_lanes_routing`, `test_vendor_lane_driver`, `test_cursor_vendor_lane`, and
`test_agy_vendor_lane`.

## Root cause and reuse

- `routing._choose` offered enabled vendor pairs without the text bridge's capability check.
  S1 admission alone cannot establish that a Messages shape is renderable.
- `vendor_lane._complete` maps `text_tools.Unsupported` to `LaneError("unsupported")`.
  Media, server-tool definitions, and uncarriable text are reproducible refusals.
  Not every tool definition is intrinsically unrenderable: pins support custom text tools.
  The exact private bodies behind the historical live refusals were not inspected.
- `Handler._messages_held` already retired the failed vendor session and called
  `_open_conversation` with vendor/local/API lanes excluded. That is where the cloud fallback runs.
  It created a second route row, without linking the failed Cursor decision to the serving row.

Extended the canonical renderer and adapter limits through the pure
`vendor_lane.eligible_lanes` gate, used before selection and again before automatic
execution. Extended the existing `Registry.route_note` / `core.log_route_note` seam
for linked source/serving records; existing execution and token writers remain canonical.
No core hard rules, runtime dependencies, or live config defaults changed.

## Evidence so far

- Reproduction: two new regression tests on unchanged production code, 2 tests run,
  **FAILED (failures=4)**: declared tools, image content and NUL text remained in the
  candidate list; fallback source/serving notes were absent. Committed before the fix
  in 7d3b72c.
- Fixed focused vendor modules: **103 run, OK**, including exact-byte-limit and one-byte-over
  boundaries for each lane, tool history, impossible required-tool choice, positive tool-light
  Cursor choice, pin preservation, source/serving linkage, serving model and token ownership.
- Corrected focused acceptance: **183 run, OK**.
- Full suite collected independently: **5737**. **5737 run, OK (skipped=17)**, exit 0; 5720 executed/passed, no failures or errors, 4251.219 seconds. The known Stack unsafe-clone failure did not reproduce.
- `core.py table`: **table v 25 ok**, isolated CORTADOS_HOME, refresh off.
- `scripts/tracker_check.py`: **clean**, Live status dated 2026-12-02.
- `git diff --check`: exit 0.
- Static typing: **NOT APPLICABLE** — no configured static type checker; not type-check evidence.

## Choices, deviations and pending gates

- [BOUNDED] Tool-light means no declared tools or tool history, matching the explicit
  tool-bearing-negative acceptance. Pins remain the opt-in for custom text tools.
- [BOUNDED] Failed decision rows remain decision evidence, explicitly linked to the serving
  row. Rewriting/copying usage would corrupt or double-count earlier continuation turns.
- Legacy tool-bearing automatic binding fixtures deliberately seed the old state under
  a capability mock, then prove safe retirement; new selection cannot create that state.
- [ESCALATE] The task approves one or two real Cursor requests, but the injected worker
  brief says outward effects allowed: none and reserves pay actions for an executor.
  Live verification is **NOT RUN** pending role-scoped authorization/execution.
  Docs state configured Cursor auto ON (owner-supplied 2026-12-02 evidence), not an invented
  post-fix live success. A separate authorized executor must run the small live request.
- Full suite uses a two-hour background tool timeout because the shell's foreground limit
  is ten minutes; the worker waits and checks progress, rather than abandoning the run.
- The task-file acceptance names the nonexistent `tests.test_vendor_lane`; it is not edited
  by the worker. Independent verifier/orchestrator must use the maintained replacement modules.
- No scenario was added to `.claude/skills/verify-router/verify.py`; provider-boundary
  regressions are in the maintained test module. The scenario-extension requirement remains
  a follow-up deviation, not claimed complete.
- The first verify-router attempts were blocked by the Stack trust-boundary hook (redirection)
  and then the unavailable safety classifier. After recovery, the exact prescribed command ran:
  S1 up, every routing scenario PASS, but **overall FAIL** because the live-home comparison found
  `scarcity.json` changed during verification. Both throwaway-HOME and no-vendor-probe checks passed.
  This is not waived or described as fully verified.
- The stop gate's task command failed: 120 run, errors=1, because `tests.test_vendor_lane`
  does not exist. The task explicitly permitted the maintained replacement modules (183 passed).
  No dummy module or protected task-file acceptance edit was made.
- Separate non-author verifier and reviewer still required; the worker does not approve its work.

## Full suite / verify-router evidence

Production/test candidate: c14d162 (production files unchanged during the run; later
handback edits only). Regression-only parent: 7d3b72c.

The full suite used a fresh literal path returned by `mktemp -d`: the hook rejects
shell substitution combined with writes, so the temporary home was created in a
separate call and supplied literally. All state remained throwaway.

```text
CORTADOS_HOME=<fresh-temp-home> CORTADOS_VENDOR_LANES_CONFIG=/nonexistent \
CORTADOS_SCARCITY_REFRESH=off nice -n 10 python3 -B -m unittest discover -s tests -t .
----------------------------------------------------------------------
Ran 5737 tests in 4251.219s

OK (skipped=17)
exit: 0
collected: 5737; executed/passed: 5720; skipped: 17; failures: 0; errors: 0
```

Raw local output: `/tmp/cursor-full-suite-t20261202174429.log`, lines 4878–4881
contain the final unittest summary. Background task bvwhkg19x completed exit 0.

```text
python3 -B .claude/skills/verify-router/verify.py
## Router verification evidence
python: 3.9.6; S1: up; /health 200
All routing scenarios printed PASS, including provider routing, outward floors,
degraded never-Claude, pins, workload, route picks, local/API gates and continuations.
- [FAIL] live ~/.cortados untouched by verification — changed in the live home: scarcity.json
- [PASS] no child wrote outside its throwaway CORTADOS_HOME — 0 of 19 throwaway HOMEs gained a .cortados
- [PASS] no vendor CLI probe opened — 19 throwaway homes checked for usage-probe folders
overall: FAIL
exit: 1
```

The comparison establishes a concurrent live-file change, not which process wrote it;
this worker did not intentionally write live state. The provider's own live refresh is
one possible source; that attribution has not been proven, so the FAIL is retained.

Overall acceptance remains **BLOCKED** on authorized post-fix live Cursor proof,
the failed live-home verification check and scenario extension, the malformed stop-gate
task command, and independent verifier/reviewer receipts. The full regression gate itself
passed; no failure was waived.
