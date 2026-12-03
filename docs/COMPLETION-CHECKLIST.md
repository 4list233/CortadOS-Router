# Documentation completion checklist

Refreshed 2026-12-02 from main `5603669` for #57, #58, #81 and #51. The old `docs-checklist` ref/file was absent; this recreates its purpose without merging or reviving that branch. This is a bounded documentation acceptance checklist, **not another project todo list**: [#60](https://github.com/4list233/CortadOS-Router/issues/60) remains the sole live index.

- [x] README current-source summary distinguishes implementation from deployed fleet status; supplied Pro baseline is labelled owner-reported, not a local run.
- [x] Provider plan describes continuous cycles and labels its old manual-training proposal historical.
- [x] No pins unless owner names the model; child defaults and side queries use S1/scarcity across vendors; nested pins refused.
- [x] Document cost-bound local-to-cloud effect moves, grant-based API credits and v2 shadow flag/polling/tie-breaks by linking canonical detail.
- [x] S1 operator page covers supervisor versus cycle settings, URL/token rotation, persistent stop, legacy nohup cutover and logs; README and AGENTS link it. No real tokens included.
- [x] Versioned `/cortados` command and orchestrator directive cover connectors, permission modes, Chrome login mode and child delegation rules.
- [ ] Separate verifier/reviewer checks exact candidate SHA; builder evidence is not approval.
- [ ] Owner-authorized integration/issue disposition. No merge, deploy, restart or live configuration edit is part of this branch; #58 remains open pending that decision.

Acceptance: `git diff --check`; source-check against the referenced runtime files; focused `tests.test_mod_directive` and `tests.test_child_tasks`; full suite with isolated `CORTADOS_HOME`/`CORTADOS_TASKS_DIR` and refresh off; table and verify-router evidence. Runtime behavior is unchanged, so a red/green code-test pair is not applicable to this docs-only correction.
