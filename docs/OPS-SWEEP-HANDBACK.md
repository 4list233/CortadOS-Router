# Ops sweep handback — #80 / #82 / #53 / #52

## Identity and status
- Worker task: `t20261202230952-8da96b36`; branch `wip-sweep-ops`.
- Pack: cstack 0.2.0, bug-fix / built-to-last; digest `105621741f548d5871ebdb494f6624e16cd802bfca3689c7a77b5249c5da8ea9`.
- Saved implementation: `b6d3608` (regressions), `bcb547e` (fixes); resumed from `bcb547ea03422f4a0a499956c6cad9b6dbee06d6`.
- Resume commits: `e9541d2` (regression), `c394c94` (fix). This handback is a subsequent documentation-only commit.
- Status: **BLOCKED for final acceptance**. Full suite explicitly withheld pending owner steering; independent verification and review have not run. No ready comment posted.

## What changed and why
The saved commits already implement external generated tables (#80), comprehensive token-rotation tooling (#82), Codex pair-drift warnings (#53), and dry-run housekeeping plus launchd templates (#52). They were retained rather than rebuilt.

Resume found one additional #80 failure path: `bin/refresh-inventory.sh` took the status of the filter pipeline, hiding a failed Cursor command that printed a partial list. It now captures the vendor command's exit before publishing, adopting the existing agy/Ollama pattern. The existing focused regression now covers Cursor too. Decision recorded in `decisions.tsv`.

## Evidence (2026-12-02)
All Python checks used an allocated throwaway `CORTADOS_HOME` and `CORTADOS_SCARCITY_REFRESH=off`; no live state or subscriptions were used.

```sh
CORTADOS_HOME=<temporary-home> CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_generated_tables.RefreshLeavesCheckoutCleanTest.test_failed_inventory_sources_keep_the_previous_lists
```
Before fix: 1 test, FAIL; actual inventory `partial-model - Partial\n`, expected `kept\n`. Regression committed as `e9541d2` before production change.

```sh
CORTADOS_HOME=<temporary-home> CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_generated_tables tests.test_rotate_s1_token tests.test_codex_install_check tests.test_air_housekeeping
```
After fix: **54 tests in 7.618 s, OK**, no skips. Before additional regression/fix: same 54 tests in 7.893 s, OK. The generated-tables integration fixture runs refresh twice in a throwaway git checkout and asserts clean status, with fake vendor commands and a stub network fetch.

```sh
CORTADOS_HOME=<temporary-home> CORTADOS_SCARCITY_REFRESH=off python3 -B -m unittest tests.test_standard_usage
```
**24 tests in 0.012 s, OK**, no skips.

```text
core.py table: table v 25 ok
python3 -B scripts/tracker_check.py: result: clean (77 open issues; no unmentioned or merged-open branches)
bash -n bin/refresh-inventory.sh bin/refresh-tiers.sh: exit 0
git diff --check: exit 0
```
Full suite: **NOT RUN**, owner instruction. verify-router: **NOT RUN**, requires full-suite pass first. No configured static type checker; no type-check evidence claimed. Independent acceptance/review: **NOT RUN**, must be a different task.

## Choices, deviations, risks and open items
- [BOUNDED] Extend the existing failed-source fixture, not a second implementation or test harness. Preserve previous inventory on command failure as the script already promises.
- Standard paths `~/code/...` were absent on this host; read standards 00/01 from `/Users/4list/CortadOS/repos/Ai-Coding-std-workflow/standards/`, and lifecycle/template from `/Users/4list/CortadOS/repos/cortados-stack/pack/` (the local checkout uses `pack`, not `cstack`).
- #80: real Studio nightly and subsequent pull remain operational verification, not performed here. Fake-checkout refresh cleanliness is proven locally.
- #82: real host dry-run review and owner-present rotation/restarts remain outstanding. No real token files were read or changed during this resume.
- #53: real install verification, recopy, and baseline recording remain owner operations; tests use fakes.
- #52: installation/scheduling, remote sync verification, and any leftover deletion remain owner operations. Saved runbook documents copy/truncate's narrow concurrent-writer loss window; this is not lossless audit-log rotation.
- No merges, deploys, restarts, live config changes, real `~/.cortados` changes, or issue edits. No full-suite gate bypass. Stop-gate result is not claimed PASS.
- Candidate can be handed to a separate verifier after suite authorization, followed by independent review; it is not finally accepted or merge-ready.
