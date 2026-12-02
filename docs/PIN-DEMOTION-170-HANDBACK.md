# Handback: t20261202111038-49a5b85d — #170

| Field | Value |
|---|---|
| Role | worker; built-to-last; bug-fix |
| Stack | 0.2.0; digest 105621741f548d5871ebdb494f6624e16cd802bfca3689c7a77b5249c5da8ea9 |
| Branch | task/t20261202111038-49a5b85d |
| Base | 75f7d2e |
| Regression commit | d14ed91 |
| Tested implementation | 2b3e0154224462af6ed2e9d782c110315520c83c |
| Status | Implementation committed; focused/full tests pass; live-S1 verification BLOCKED; independent verification/review pending |
| Outward effects | None: no push, issue edits, deployment or live-file edits |

## What changed and why

Extended session.launcher_env, routing.choose/choose_side_query, and the existing requester/remote depth checks.
The root causes were session.SMALL_FAST_MODEL's implicit Haiku pin, choose's unconditional #162 side-query
subscription path, and the lack of caller-depth pin authority in start_task/route_task.
Explicit launcher owner pins already use session.resolve_model -> sub/<model>, unchanged.

- Five production files: session.py, child_tasks.py, subagent_mcp.py, provider/routing.py, provider/server.py.
- Tests: test_session.py, test_provider_routing.py, test_provider.py, test_nested_tasks.py, test_subagent_mcp.py;
  supplemental real-scorer scenario tests/verify_pin_demotion.py.
- Documentation: README.md, AGENTS.md, docs/NESTED-TASKS.md, docs/ORCHESTRATOR-ROUTE-PICKER.md,
  docs/PIN-DEMOTION-170.md and this handback.
- No core.resolve, api_credits, local-continuation/rebind regions, generated tables, protected acceptance paths,
  Stack state or .claude configuration changed.

## Reproduction and tests

Before implementation, committed regressions failed:
- Missing ANTHROPIC_DEFAULT_OPUS_MODEL: None != cortados.
- Child routing: choose() got an unexpected keyword argument 'run_id'.
- Command: isolated unittest invocation of
  tests.test_session.SessionTests.test_all_internal_model_defaults_route_and_login_drops_them and
  tests.test_provider_routing.SideQueryTests.test_child_bare_claude_is_scored_with_family_floor_and_non_claude_winner.
  Ran 2; failures=1, errors=2 (one secondary unbound result after the rejected argument).
- Red commit d14ed91 precedes fix 2b3e015.

Final focused command (fresh literal mktemp paths substituted because the Stack shell hook refuses command substitutions):
```sh
env -u CORTADOS_CHILD_TASK -u CORTADOS_WHOLE_SESSION -u CORTADOS_DELEGATE_BUDGET \
  CORTADOS_HOME=/tmp/cortados-170-accept-home.mtuvLG \
  CORTADOS_TASKS_DIR=/tmp/cortados-170-accept-tasks.nTfHSy \
  CORTADOS_SCARCITY_REFRESH=off CORTADOS_VENDOR_LANES_CONFIG=/nonexistent nice -n 10 \
  python3 -B -m unittest tests.test_session tests.test_session_route tests.test_provider_routing \
  tests.test_nested_tasks tests.test_child_tasks tests.test_subagent_mcp
```
Result: **523 run, OK, zero skips**, 276.907 s. Log: /tmp/cortados-170-focused-final.log.
Additional focused HTTP/fallback/authority run: 34 tests, OK.

Final full command:
```sh
env -u CORTADOS_CHILD_TASK -u CORTADOS_WHOLE_SESSION -u CORTADOS_DELEGATE_BUDGET \
  CORTADOS_HOME=/tmp/cortados-170-full-home.ZuST6b \
  CORTADOS_TASKS_DIR=/tmp/cortados-170-full-tasks.W01OkJ \
  CORTADOS_SCARCITY_REFRESH=off CORTADOS_VENDOR_LANES_CONFIG=/nonexistent nice -n 10 \
  python3 -B -m unittest discover -s tests -t .
```
Result: **5548 run, OK, skipped=17**; 5531 executed, 3153.763 s. No #182 flake.
Log: /tmp/cortados-170-full-retry.log. An earlier full run was intentionally stopped before the final candidate;
the first final full run hit the tool's 20-minute timeout and had no verdict. The successful retry had a 60-minute
limit; nothing was skipped or waived. All tests used throwaway state and fake vendor processes.

Other checks:
- core.py table: **table v 24 ok**.
- git diff --check: clean.
- AST syntax check: 6 changed production/verification files OK.
- Static typing: NOT APPLICABLE: no static type checker configured for this stdlib-only project; not type-check evidence.
- tracker_check.py: exit 1, existing unrelated unindexed branch **tiebreak-integrate**; no merged open issue, Live status
  2026-12-01. Not called clean. No tracker edits.
- Separate performance measurement was not completed (the shell hook rejected its heredoc form); no performance
  budget or production quota-saving claim is asserted.

## Provider demonstration

The regression test test_child_bare_claude_is_scored_with_family_floor_and_non_claude_winner uses real provider
choose/execution selection/core resolution with fake S1 and fake spent Claude quota, for both tools and no tools.
It asserts S1 was called, band >= R2, provider codex-cli, engine != pin, pin_demoted == claude-sonnet-5,
and the persisted SQLite hard_rules contains "pin_demoted: claude-sonnet-5".
Other tests cover Opus [1m] with a lower window, Haiku side-query Sonnet floor, explicit sub/ preservation,
unchanged no-run-id #162 behavior, unavailable selection, buffered HTTP/SSE lane failure (including incomplete SSE),
and no fallback for sensitive/restricting picks. The HTTP fake-backend test confirms run-id propagation and
subscription retry before any failed response is published.

Supplemental real core.decide run, no inference:
```
Child pin demotion: BLOCKED {"band": "R2", "degraded": true, "error": null, "model": "gpt-6.1-sol", "pin_demoted": "claude-sonnet-5", "provider": "codex-cli"}
```
This proves the degraded path, not healthy live-S1 selection.

## Installed Claude environment-name check

strings /Users/<user>/.local/bin/claude | grep -oE
'ANTHROPIC_DEFAULT_[A-Z_]+_MODEL|ANTHROPIC_SMALL_FAST_MODEL|CLAUDE_CODE_SUBAGENT_MODEL' | sort -u
The symlink targets versions/2.1.334. Output:
```
ANTHROPIC_DEFAULT_FABLE_MODEL
ANTHROPIC_DEFAULT_HAIKU_MODEL
ANTHROPIC_DEFAULT_OPUS_MODEL
ANTHROPIC_DEFAULT_SONNET_MODEL
ANTHROPIC_SMALL_FAST_MODEL
CLAUDE_CODE_SUBAGENT_MODEL
```
All six set to cortados. AUTO_MODE_MODEL is not set. FORCE and WORKFLOW_SUBAGENT_MODEL retained.
Login-mode inherited variables are stripped by its existing prefix denylist; conflicting settings are refused.

## Verification evidence

The existing verify-router script was run AFTER the full suite, with HOME, CORTADOS_HOME and CORTADOS_TASKS_DIR
set to a fresh /tmp directory and refresh off. Consequently its "~/.cortados untouched" line below refers to that
isolated HOME, not an audit of the actual live home. The real live home was not accessed. S1 configuration was not
read from live provider.env; no endpoint was available in the inherited environment/default loopback.

The worker does not own .claude/skills/verify-router/verify.py; rather than violate the path boundary to add its
scenario there, tests/verify_pin_demotion.py supplies the supplemental real-S1 scenario. Both correctly report BLOCKED.

```
## Router verification evidence
repo: <worktree>  python: 3.9.6  S1: down (http://127.0.0.1:8431 via router default (no CORTADOS_S1_* in the environment, no ~/.cortados/provider.env); URLError: [Errno 61] Connection refused)
- [PASS] table loads and validates — table v 24 ok
- [PASS] decision returns a route — band=R2 chosen={"lane": "codex", "provider": "openai-codex", "model": "gpt-5.6-terra", "tier": "W-std"} degraded=True
- [PASS] degraded scorer does not default to Claude — -# router (shadow, nothing changed): R2 standard | codex · gpt-5.6-terra | no sub-agents | scorer degraded
- [BLOCKED] outward request floors blast radius (R3) — S1 unreachable at http://127.0.0.1:8431 via router default (no CORTADOS_S1_* in the environment, no ~/.cortados/provider.env) (URLError: [Errno 61] Connection refused)
- [PASS] provider routes a degraded conversation to a Codex lane, never Claude — {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "error": null}
- [PASS] S1 busy or timeout: one request, degraded, never Claude — {"busy": {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "requests": 1}, "slow": {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "requests": 1}}
- [PASS] friendly pin resolves to one model, ambiguity is refused — sub/GPT 6.1 -> codex-cli/gpt-6.1-sol | sub/GPT 6 -> sub/GPT 6 is ambiguous: it could be gpt-6-astra, gpt-6-luna, gpt-6-sol; pin one of them by its full name
- [PASS] local route pick: orchestrator profile, never a cloud fallback — up -> local-pro/verify/local:tag profile orchestrator | sensitive -> orchestrator-sensitive | down -> route pick local:verify-local: no picked local model can take this conversation now (verify-local on node pro: | cloud selects 0
- [PASS] batch hint caps the band at R1 (degraded: never Claude) — {"provider": "codex-cli", "model": "gpt-6-luna", "band": "R1", "degraded": true, "workload": "batch", "error": null, "D": null, "required_index": 13.3, "r1_cap_index": 39.6}
- [BLOCKED] batch hint never lowers an outward request (R3) — S1 unreachable at http://127.0.0.1:8431 via router default (no CORTADOS_S1_* in the environment, no ~/.cortados/provider.env) (URLError: [Errno 61] Connection refused)
- [BLOCKED] batch hint caps the required index with the band (not only the label) — S1 unreachable at http://127.0.0.1:8431 via router default (no CORTADOS_S1_* in the environment, no ~/.cortados/provider.env) (URLError: [Errno 61] Connection refused)
- [PASS] band window R2 raises/keeps the main loop at R2 (degraded: never Claude) — {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "band_window": "R2", "error": null, "D": null, "window_rules": ["band window R2: band R2 within the window"]}
- [PASS] a subagent's plain cortados is not windowed — {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "band_window": null, "error": null, "D": null, "window_rules": []}
- [BLOCKED] band window: outward stays R3 over the max; a hard request is lowered to R2 — S1 unreachable at http://127.0.0.1:8431 via router default (no CORTADOS_S1_* in the environment, no ~/.cortados/provider.env) (URLError: [Errno 61] Connection refused)
- [PASS] route pick R3:<models> keeps the main loop on the selected models — {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R3", "degraded": true, "error": null, "label": "R3:claude-opus-5-5+gpt-6.1-sol", "escalated": null, "shortfall": null, "D": null, "required_index": 79.6, "pick_rules": ["route pick R3:claude-opus-5-5+gpt-6.1-sol: 2 models, 2 routes", "route pick: local cost routes not taken"]}
- [PASS] a subagent's plain cortados carries no route pick — {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "error": null, "label": null, "escalated": null, "shortfall": null, "D": null, "required_index": 52.8, "pick_rules": []}
- [BLOCKED] route pick: a turn beyond every selected model escalates (E3), recorded; otherwise it stays — S1 unreachable at http://127.0.0.1:8431 via router default (no CORTADOS_S1_* in the environment, no ~/.cortados/provider.env) (URLError: [Errno 61] Connection refused)
- [PASS] degraded decision is never auto-routed local (nor to Claude) — {"up": {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "error": null}, "battery": {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "error": null}}
- [BLOCKED] local auto-route only when the Pro is available — no band to auto-route on (up, battery): S1 unreachable at http://127.0.0.1:8431 via router default (no CORTADOS_S1_* in the environment, no ~/.cortados/provider.env) (URLError: [Errno 61] Connection refused)
- [BLOCKED] outward (R3) request never goes local — S1 unreachable at http://127.0.0.1:8431 via router default (no CORTADOS_S1_* in the environment, no ~/.cortados/provider.env) (URLError: [Errno 61] Connection refused)
- [PASS] degraded decision is never sensitive-routed local (nor to Claude) — {"flag": {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "error": null, "bind_reason": null, "cloud_ok": null, "rule": null}, "keyword": {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "error": null, "bind_reason": null, "cloud_ok": null, "rule": null}, "plain": {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "error": null, "bind_reason": null, "cloud_ok": null, "rule": null}, "down": {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "error": null, "bind_reason": null, "cloud_ok": null, "rule": null}, "outward": {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "error": null, "bind_reason": null, "cloud_ok": null, "rule": null}, "keyword_prefer": {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "error": null, "bind_reason": null, "cloud_ok": null, "rule": null}, "prefer": {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "error": null, "bind_reason": null, "cloud_ok": null, "rule": null}}
- [BLOCKED] sensitive request goes local only with no outward effect — 7 of 7 calls degraded (flag, keyword, plain, down, outward, keyword_prefer, prefer): S1 unreachable at http://127.0.0.1:8431 via router default (no CORTADOS_S1_* in the environment, no ~/.cortados/provider.env) (URLError: [Errno 61] Connection refused)
- [PASS] 3-day API expiry preference retired by pacing (v22); outward/degraded never API (S1-free) — grant in 2 d: R2 -> ['local-pro', 'verify/local:tag'], R1 -> ['local-pro', 'verify/local:tag'] | in 20 d -> ['local-pro', 'verify/local:tag'] | past the stop line -> ['local-pro', 'verify/local:tag'] (hard stop: 95% of the budget is spent or) | outward -> ['codex-cli', 'gpt-5.6-terra'] | degraded -> ['codex-cli', 'gpt-5.6-terra'] | with fallbacks -> ['local-pro', 'verify/local:tag']
- [PASS] API credit continuations re-pass the gate before forwarding (S1-free) — clean -> forward | sensitive -> refuse | prefer -> refuse | outward -> refuse | no_check -> refuse | unbound -> refuse | not_expiring -> refuse | scored_not_expiring -> forward | scored_outward -> refuse
- [PASS] local proxy index places Qwen27b_heretic (S1-free) — code index {'qwen-27b': 15.1, 'qwen-27b-think': 39.6} | req 15.1 -> ['local-pro', 'qwen-27b'] | req 27.4 max_tokens 8192 -> ['local-pro', 'qwen-27b-think'], 1024 -> ['codex-cli', None] | outward -> ['codex-cli', None] | degraded -> ['codex-cli', None] | battery -> ['codex-cli', None]
- [PASS] degraded decision never goes local by the index (nor to Claude) — {"easy": {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "error": null, "variant": null}, "outward": {"provider": "codex-cli", "model": "gpt-6.1-sol", "band": "R2", "degraded": true, "error": null, "variant": null}}
- [BLOCKED] S1 route goes local exactly when a variant's index clears it — easy call degraded: S1 unreachable at http://127.0.0.1:8431 via router default (no CORTADOS_S1_* in the environment, no ~/.cortados/provider.env) (URLError: [Errno 61] Connection refused)
- [BLOCKED] outward request never goes local by the index — outward call degraded: S1 unreachable at http://127.0.0.1:8431 via router default (no CORTADOS_S1_* in the environment, no ~/.cortados/provider.env) (URLError: [Errno 61] Connection refused)
- [PASS] sensitive route picks the published-index variant (S1-free) — code index {'qwen-27b': 15.1, 'qwen-27b-think': 39.6} | R3 flag 8192 -> ['local-pro', 'qwen-27b-think', {'type': 'enabled', 'budget_tokens': 4096}] | 1024 -> ['local-pro', 'qwen-27b', {'type': 'disabled'}] | req 15.1 -> ['local-pro', 'qwen-27b', {'type': 'disabled'}] | refusal 8192 -> ['local-pro', 'qwen-27b-think', {'type': 'enabled', 'budget_tokens': 4096}] | thinking asked 2048: flag -> ['local-pro', 'qwen-27b', {'type': 'disabled'}], refusal -> ['local-pro', 'qwen-27b', {'type': 'disabled'}], passthrough entry -> ['local-pro', None, {'type': 'disabled'}]
- [PASS] sensitive request the Pro cannot take is answered in the cloud with a notice (S1-free) — flag+off -> ['claude-cli', {'detector': 'flag', 'reason': 'switched_off'}] | keyword+battery -> ['claude-cli', {'detector': 'keyword', 'reason': 'on_battery'}] | responses -> {'detector': 'flag', 'reason': 'responses_wire'} | plain/prefer+off -> None/None | flag+up -> local-pro | sse [[0, 'text'], [1, 'text'], [2, 'tool_use']] stop ['tool_use'] | responses ['message', 'message', 'function_call'] | history exact-only True | rebuild replays as sent True | notice-only distinct True | "⚠ CortadOS: this request was marked sensitive (flag) but the Pro couldn't take it (switched off), so it was answered by claude-verify in the cloud."
- [PASS] #143 underused pools split, API grant paced (v22), frontier for hard work (S1-free) — R1 split over 300 keys, grant lagging its pace {'codex': 55, 'anthropic-api': 206, 'claude': 39}, ahead of it {'codex': 159, 'claude': 141} | same key same route True | no key (the cheapest; the provider always passes one) -> ['codex', 'gpt-5.6-luna'] | outward on the API 0/100 | planning D7 -> ['claude', 'claude-opus-5-5', True] | code D9 -> ['codex', 'gpt-6-astra', True] needs 78.5
- [BLOCKED] hard planning/research/code reaches a frontier model (S1) — S1 unreachable at http://127.0.0.1:8431 via router default (no CORTADOS_S1_* in the environment, no ~/.cortados/provider.env) (URLError: [Errno 61] Connection refused)
- [PASS] degraded scorer admits no local continuation — degraded turns: {"outward": {"admitted": false, "why": "S1 is degraded (a degraded scorer never routes local)", "calls": [{"degraded": true, "engine_error": "URLError: <urlopen error [Errno 61] Connection refused>"}]}, "safe": {"admitted": false, "why": "S1 is degraded (a degraded scorer never routes local)", "calls": [{"degraded": true, "engine_error": "URLError: <urlopen error [Errno 61] Connection refused>"}]}}
- [BLOCKED] local-bound continuation is rescored by S1 — 2 of 2 turns had a degraded or failed S1 call (outward, safe): S1 unreachable at http://127.0.0.1:8431 via router default (no CORTADOS_S1_* in the environment, no ~/.cortados/provider.env) (URLError: [Errno 61] Connection refused)
- [PASS] live ~/.cortados untouched by verification — ~/.cortados: no new provider:verify rows in router.db; 5 other path(s) verification writes unchanged: api-credit-ledger.json, api-credit-ledger.json.lock, scarcity-history.jsonl, scarcity.json, unit-cost.json; 0 file(s) changed by the live services, not checked
- [PASS] no child wrote outside its throwaway CORTADOS_HOME — 0 of 17 throwaway HOMEs gained a .cortados
- [PASS] no vendor CLI probe opened — 17 throwaway homes checked for usage-probe folders
overall: BLOCKED
```

## Decisions / deviations / handoff

```tsv
ts	phase	decision	why	evidence	result
2026-12-02	BUILD	Extend canonical choose and check_depth owners	No duplicated core routing or authority rule	PIN-DEMOTION-170.md	Implemented
2026-12-02	BUILD	Buffer tool-less child responses before one subscription fallback	A terminal lane error must not block Bash	server._child_side_query; transport tests	Implemented
2026-12-02	VERIFY	Supplement protected verify script in owned tests path	Worker cannot edit .claude paths	tests/verify_pin_demotion.py	BLOCKED: S1 unavailable
2026-12-02	VERIFY	Retry timed-out full suite unchanged	Timeout is not a pass	5548 run / 17 skipped	Full suite OK
```

[BOUNDED] A 1 MiB in-memory spool rolls to an automatically deleted private temporary file for larger replies;
it is not an output cap and truncates nothing. A single fallback avoids retry loops; standard lane accounting
and cleanup remain the execution owners. Family/version hints use the table's family band references rather than
a vendor candidate filter. Existing unknown-family requests fail closed when no band reference is available.

Remaining: healthy-S1 verification and independent verifier/reviewer tasks on this exact implementation.
No self-approval, merge or deployment. The parent owns tracker drift disposition and any protected verification-script
integration. The full suite and focused acceptance passed; the overall router verification remains BLOCKED.
