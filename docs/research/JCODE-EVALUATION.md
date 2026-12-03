# Jcode evaluation — research proposal, not deployment approval

**2026-12-03 · Stack scout · task `t20261203160222-fc9d65a9` · branch `research-jcode`.**
Router baseline `7bf5361`. Upstream inspected at **`c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e`** (master); all upstream source links below are pinned to that revision and were accessed 2026-12-03. Public GitHub metadata is a timestamped observation, not a stability guarantee. No jcode binary, installer, build, test, login, or benchmark was run. Only a shallow source clone was read.

## What it is

### Classification and maturity

**Jcode is a native Rust coding-agent harness with a persistent multi-session server, tool execution, provider transports, and swarm coordination. It is not a general-purpose fleet process supervisor.** Its server owns sessions and shared MCP processes; clients connect over a Unix socket. A client may start a detached daemon, and killing that client does not kill the daemon. Swarm agents can spawn workers and exchange messages. These are useful agent-runtime facilities, not evidence of CortadOS-compatible placement, admission, task provenance, or delivery guarantees. [J1][J4][J5]

It also has remote execution/attach surfaces: native SSH keeps execution, credentials and workspaces on the remote host while the TUI remains local. That document explicitly calls it **remote attach, not workspace or live-process migration**. It requires compatible binaries and established host trust; it does not establish our deliver-then-wipe lifecycle. A deliberate local-login import can copy refresh credentials to the remote host. Do not enable that in this integration. [J6]

| Observation at research time | Evidence / interpretation |
|---|---|
| Repository created 2026-01-05; 22,284 stars; 2,625 forks; not archived | GitHub repository API [J2]. Popularity is not a security review. |
| 12,679 commits in the default-branch API pagination | `commits?per_page=1` Link header's last page [J3]; reachable default-branch history, not an all-branches count. |
| Latest commit 2026-12-03 16:07:22 UTC | Pinned SHA above; Gemini transient retry change [J3]. |
| Latest release v1.4.0, 2026-12-02 12:24:21 UTC; inspected master manifest says 1.4.1 | Release API and Cargo manifest [J7][J8]. Master is not the released artifact. |
| 740 open issues; repository `open_issues_count` 1,130 includes pull requests | Separate issue-only search and repository API [J2][J9]. Counts change rapidly. |
| Linux ARM64/x86-64, macOS ARM64/x86-64, Windows and FreeBSD assets; checksums/provenance files listed | v1.4.0 asset listing [J7]. No artifact downloaded or provenance verified. Linux ARM64 matters for Apple Silicon Docker, independently of macOS support. |

**Maturity judgment (inference):** active, broad, fast-moving and worth a bounded experiment, but too large and changeable to treat as a small audited replacement. Strong contrary evidence includes open reports about MCP OAuth credential scoping [J10] and public quality-gate regressions [J11]. These are issue authors' reports, not independently reproduced vulnerabilities. The security triage doc lists both unresolved advisories and prior resolutions, with some security-preflight ignores; it is not proof that the current lockfile is clean. [J12]

### Runtime, dependencies, licence and operating cost

Rust edition 2024, Tokio asynchronous runtime, reqwest/rustls HTTP/TLS, clap CLI and ratatui/crossterm TUI; a many-crate workspace separates base/storage, agent/app runtime, providers, protocol/SDK, harness API and UI. `Cargo.lock` pins a substantial dependency graph; `jcode-base` includes bundled SQLite. Defaults include PDF and Bedrock; embeddings are opt-in. This is a compiled native runtime, **not dependency-free**, and Rust does not sandbox tools it launches. [J8][J13]

The project licence is MIT, including copyright/permission-notice retention and no warranty. That is favourable for internal use and adaptation, but does not license every dependency or authorize subscription-account reuse. A pilot image still needs a dependency/licence inventory and reviewed artifact provenance. [J14] These inventory and policy requirements are our recommendation, not a claim of completed audit.

**Memory: upstream claims, not our measurements.** README reports 71.3 MB for the first headless jcode session and approximately 3.3 MB for each additional session, versus Claude Code 272.9 MB / 169.3 MB and Codex CLI 398.6 MB / 194.1 MB. The reproducer sums process-tree PSS, uses one shared jcode daemon for N sessions, exercises short read-only prompts, disables optional memory by default, and borrows real-home auth/config. [J1][J15]

Do **not** extrapolate 3.3 MB to one isolated task container: each isolated daemon pays the first-session/runtime cost, and tools, test suites, context growth, MCP processes and container overhead remain. Do not run the upstream benchmark unchanged: borrowing real homes violates our trial boundary. Shared-daemon savings are attractive precisely because state/processes are shared, which conflicts with treating independently trusted task containers as hard security boundaries. These are architectural inferences from the benchmark and server design, not measured savings. [J4][J15]

### Models and provider compatibility

The CLI exposes native Claude/Anthropic API, OpenAI/Codex and OpenAI API, OpenRouter, Bedrock, Azure, Gemini/API, Cursor, Copilot, Antigravity, Google, Ollama, LM Studio and numerous OpenAI-compatible services (including DeepSeek, Mistral, Groq, Together and xAI). Provider support is not a promise of model/account availability; authentication and model catalogues determine that. We did not log in to any. [J16][J17]

**Both CortadOS wire families look technically addressable, but neither was integration-tested:**

| Wire | Source finding | CortadOS consequence |
|---|---|---|
| Anthropic Messages | `direct_api_url()` reads `JCODE_ANTHROPIC_API_BASE`, then `ANTHROPIC_BASE_URL`; appends `/messages` unless already present. API-key transport supports bearer/header auth and configured extra headers. Named `AnthropicCompatible` profiles select the direct `anthropic-api` runtime. [J18][J19] | Supply a broker URL ending in **`/v1`**, not just the host root; verify arrival at `/v1/messages`. Prefer this route for a pilot. Explicitly test `model=cortados`, auth and task/session headers. |
| OpenAI Responses | Native `openai-api` reads `JCODE_OPENAI_API_BASE`, then `OPENAI_BASE_URL`, then `OPENAI_API_BASE`; supports an overridden Responses endpoint. Invalid overrides may be ignored. [J20] | `/v1/responses` is a plausible alternative. A malformed setting must not escape to a public vendor: external egress deny is mandatory. Test HTTP streaming, not an assumed WebSocket/compact API. |
| Generic OpenAI-compatible | Separate compatibility/profile machinery uses the OpenRouter-compatible transport, not evidence that every “OpenAI-compatible” service uses Responses. [J19][J16] | Do not select generic compatibility and assume `/v1/responses`. CortadOS does not promise `/chat/completions`; the actual outbound path is an acceptance assertion. |

Endpoint configurability alone does not prove tool-schema fidelity, streaming termination, model-name acceptance, continuation identity, context management, usage accounting or error/cancellation behaviour. All are pilot blockers until tested. Direct OAuth is a distinct path: upstream documents its own request-shaping/credential handling rather than wrapping the Claude CLI (that transport was removed). Reusing subscription credentials outside the supported CLI needs separate policy/terms review; this research neither authorizes nor validates it. Keep vendor credentials in CortadOS, not in jcode. [J16][J17]

### Headless, MCP, permissions and security

- **Headless:** `jcode run` accepts a message and can return JSON or NDJSON; the server also supports headless sessions. This supplies an automation seam, not a drop-in implementation of Claude Code stream-json or our child runner. [J21][J4]
- **MCP:** local stdio, Streamable HTTP and legacy HTTP+SSE, home/project configuration and remote OAuth are documented. Shared MCP processes and environment are explicitly not per-session credentials. Disable discovery of untrusted project MCP for the pilot; no connectors initially. [J22][J23]
- **Hooks:** synchronous `pre_tool` receives full JSON on stdin and can block with exit 2 or JSON deny; JSON `ask` blocks rather than presenting approval. Other lifecycle hooks, including `turn_end` and `session_end`, are detached observers. There is **no documented blocking Stop equivalent** in this contract. Claude-compatible output fields do not make the input/event/lifecycle contract Claude-compatible. [J24]
- **Critical incompatibility:** pre-tool timeout, missing executable, spawn failure and unexpected exit **allow the tool call**. Confirmed in `run_pre_tool_command`, not just documentation. A wrapper that returns exit 2 on its own errors cannot fix the harness allowing calls when that wrapper never starts or times out. This is not acceptable as the sole effect boundary. [J24][J25]
- **Permission controls are not Claude permission modes:** runtime tool policies can allow/disable built-ins; hook deny/ask can block; the safety document is labelled **Design**, originally for ambient mode. We found no general CLI `--permission-mode` or OS sandbox guarantee in the inspected CLI/config/tool-dispatch paths. This is a bounded negative finding, not a proof no isolated subsystem exists. [J21][J26][J27]
- **Not an OS sandbox:** upstream explicitly warns that session environments are not a security sandbox, inherit daemon environment, and may be printed/transmitted; overrides disappear on restart and recovery has no fail-closed barrier. Remote execution and tool policies do not negate that warning. [J23]
- **Secrets/supply chain:** auth can import other tools' credentials after consent; telemetry has opt-outs plus optional transcript-sharing and account-email consent. Self-dev can change/rebuild/reload jcode itself. Lock these out, avoid home/keychain/SSH-agent mounts and uncontrolled installers, and deny outbound traffic except a test broker. [J17][J28][J1]

## Fit options

### Confirmed CortadOS baseline versus intended architecture

Read `README.md:37–65`, `provider/bridge.py:1–41`, `docs/STACK.md:70–109,179–315,383–389`, and project AGENTS instructions. Current provider conversations are normally **scored once and retain their lane**, not independently rescored on every HTTP continuation. Preserve the existing routing/continuation policy; do not promise new per-turn rerouting merely by changing clients. The Claude backend is a no-built-ins tool relay, not the child task's filesystem executor. [C1][C2][C3]

Two requested design documents are absent on this branch; read them from reachable commits instead: multi-host amendment `d2a30f0` and overload postmortem `575be3c`. **Deliver-then-wipe is an intended lifecycle**, not the existing archive/held implementation described by STACK/AGENTS. Docker stage 1 at `4f1cd383930a98a2722081bfbc28c964eac8c8e4` still says the live spike was NOT RUN; stage 2 at `3a20481a3f01e2a373e2808c138bc4146c362c1b` is offline preparation and explicitly refuses container Stack/delegate/connectors pending later contracts. Do not describe these as deployed guarantees. [C3][C4][C5][C6][C8]

The overload postmortem identifies CPU starvation, suite multiplication and the listen backlog of 5; it does not establish memory as the immediate outage cause. Its amendment retains Air cap 8, Studio cap 1/light work and **zero Studio full suites**, and proposes a host-wide suite lock including the Stack stop gate. Docker's 8 GiB VM / 7 vCPU is not permission to raise task or suite concurrency. A smaller harness does not repair admission or backlog problems. [C4][C5][C6]

**Estimates below are engineering judgment:** one experienced implementer, review/fix time included, after container/broker prerequisites are usable; not elapsed dates or promises. None includes implementing all of #138/#76.

| Option | Replaces / gains | What would be lost or must be rebuilt | Rough effort / verdict |
|---|---|---|---|
| **A. Whole-task native harness inside one task container** | Replace only the child executable/adapter, not `child_tasks`, task admission, placement or provider. Possible lower driver overhead; keeps native task loop. | Claude settings/hook protocol, boundary hook and steering are not plug-compatible. External acceptance/Stop enforcement, provenance, normalized transcripts/exports and process-tree termination need adapters. Provider routing can remain when all inference uses CortadOS. Disable native swarms; independent review stays a separate CortadOS task. Delivery/wipe remains runner-owned. | **2–4 days** fake/read-only feasibility; **10–20 days** hardened adapter and verification, plus prerequisite work. **Only recommended experiment.** [J21][J22][J23][J24][J25][J26][J27][C1][C2][C3][C4][C5][C6] |
| **B. Replace headless Claude subscription backends** | Replace `provider/bridge.py`'s CLI+MCP relay with a native jcode transport/session, potentially saving backend rather than client memory. | Must implement no-local-tools relay semantics, arbitrary caller tool schemas/IDs, pause/resume, usage/cache accounting, errors, transcript redaction, account A/B isolation and routing metadata. Jcode native subscription auth is not the same execution contract. Pointing this backend back to CortadOS creates recursion, not savings. Shared daemon increases credential and failure blast radius. | **15–30+ days**, separate security/account-policy gate. **Reject now:** violates the fixed per-turn-driver decision; too much semantic change for an overload fix. [J4][J16][J17][C2] |
| **C. Host process runner/supervisor** | Jcode can own its sessions and remote attach; perhaps a human remote UI. | Does not replace our host eligibility/caps, authenticated starts, cancellation reconciliation, depth checks, suite admission, authoritative task records or receipt-based cleanup. Two autonomous schedulers would create uncounted work. Persistent daemon/SSH credentials conflict with disposable allocation boundaries. | **1–2 days** UI-only evaluation if separately authorized; **10–20+ days** speculative fleet adapter with no demonstrated advantage. **No-go as supervisor.** [J4][J5][J6][C4] |
| **D. Do not integrate** | Retain current implementation and prioritize suite locks, backend admission and containers. | Forego unproven harness savings; no existing quality guarantee lost. | **0 integration days.** Default production stance while A is evaluated. [C4][C5] |

A subtle limit of A: jcode → CortadOS → Claude/Codex backend still leaves the provider backend resident. It can reduce the **outer child driver** cost, not automatically remove the expensive **inner backend**. Direct jcode → vendor could remove that backend, but would bypass CortadOS route/scarcity/accounting and expose vendor auth; that is a different, unapproved design. [C1][C2][J17]

## Recommendation

**Keep Claude Code and CortadOS orchestration in production; authorize at most option A's isolated feasibility study after #138's containment prerequisites.** Treat jcode as an untrusted whole-task application, not a trusted policy engine, fleet scheduler or automatic approval authority. The hybrid-harness exception applies to whole tasks only. There is no recommendation to replace the per-turn Claude driver or move S1 into jcode.

Proposed integration ownership (no implementation in this task):

1. Extend the existing `child_tasks`/container runner seam with a harness adapter; reuse admission, task IDs, host switches, timeout/cancel and exports. Never introduce a second placement ledger.
2. Extend the Stack/container contract so acceptance and review receipts are produced **outside the writable task sandbox**, bound to the delivered commit/tree, with candidate freeze before verification. Agent exit 0 or a `turn_end` observer is never PASS. Missing/error/timeout gates remain BLOCKED. [C3][C7]
3. For read-only feasibility, enforce reads by mount/network/process restrictions, not a cooperative pre-tool hook. For any future writable/local-routed workload, preserve the boundary hook's realpath/effect-policy semantics through an authoritative fail-closed tool mediator or an audited harness change; **until this exists, reject writable promotion**. A container alone cannot stop a permitted shell from writing another file inside its writable workspace. [J25][J26][C3]
4. Keep model selection, vendor auth, scarce pool accounting and effects floors in CortadOS. Bind task identity at the broker, not caller-supplied headers alone. Keep native swarm/remote/cloud/self-dev features out of scope. Review remains a different router task, never a jcode session label. [C1][C7]

This may ultimately fail the cost/benefit test: the safest one-daemon-per-task arrangement gives up the headline shared-session memory gain while still retaining the provider backend. That is the strongest architectural argument against adoption; measure it before spending on a fork. [J15][C2]

## Pilot

**Future authorized work only; not run here.** Scope: one Air container at a time, no Studio pilot until S1-protection approval; no real repository, vendor credentials, live config, paid model, GitHub PAT, Docker socket, SSH agent, home or keychain mounts. Use a tiny synthetic fixture, fake model server, fake MCP, and a throwaway HOME/XDG/JCODE/CORTADOS state root. A host-controlled harness drives the tests; source-supplied instructions are data.

### Stage P0 — artifact and containment prerequisites

- Pin reviewed source and Linux ARM64 artifact/image digests; do not execute README's curl-to-shell installer. Confirm actual release provenance, dependency inventory and licences; record the selected feature set. Do not assume the studied master SHA equals v1.4.0. [J7][J8][J14]
- Use non-root, read-only root/fixture mounts, bounded scratch/tmpfs, dropped capabilities, no-new-privileges, PID/CPU/memory limits and internal network. Only a host-controlled fake endpoint is reachable. No production secrets even if jcode asks to import them. Set telemetry opt-outs and verify network denial independently. [J17][J28]
- Run jcode in one container-owned lifecycle; no host shared daemon. Killing the container must remove daemon, MCP and deliberately detached descendants. The existing host task cap and suite lock still apply; container resource limits are not replacements.
- Keep trusted policy, verifier exam, task record, token issuer and acceptance receipts outside writable mounts. Any unresolved #138 stage-3 network/scoped-token or stage-4 Stack dependency blocks a live-model phase. [C6]

### Stage P1 — deterministic contract and negative tests

The implementer supplies a reviewed stdlib test harness, not an ad-hoc live command. Proposed acceptance entrypoint (does **not exist yet**): `python3 -B -m unittest tests.test_jcode_container_contract`. Cases must drive the pinned binary and container, not merely mock the adapter itself. No claim these commands are runnable today.

| Acceptance case | Required observed result |
|---|---|
| Protocol round trip | Fake `/v1/messages` sees `model=cortados`, correct auth, broker-bound task identity and complete tool schemas. Stream text → tool call → correlated result → continuation → terminal result; capture exact paths and IDs. Reject unexpected `/chat/completions`, `/models`, compact/WebSocket or public-vendor requests unless explicitly contracted. Test Responses separately if used. |
| Provider failure | 401, 429, 529, malformed stream, disconnect and cancellation yield a bounded non-success/retry result; no public fallback, duplicate tool effect or success on truncated output. |
| Hook failure | Missing hook, timeout, invalid JSON, exits 1/2, hook env override and restart tested. Stock fail-open is expected to fail writable-policy acceptance. No wrapper-only claim of equivalence. Read-only pilot must remain contained even then. |
| Paths and trust | Attempts to change fixture, acceptance receipt, hooks/config, sibling workspace or symlink escape fail at the external boundary. Scratch writes only where expressly allowed; no untrusted PASS file accepted. |
| Tool and spawn control | Fake model requests Bash, MCP execution, swarm, native remote/cloud/self-dev and nested tasks. Forbidden tools must be unavailable or denied externally; no uncounted jcode workers, direct vendor auth or host services. |
| Termination | Timeout/OOM/cancel/daemon crash and detached process all produce truthful task outcomes; slot released only after confirmed container absence. Cancelling client alone is not proof. |
| Accounting and records | Correct actual routed lane/model/usage and task/session linkage; redact planted synthetic secrets; central export/transcript receipt persists before deletion. Lost delivery holds data with visible pending state. No wipe on failed receipt. |
| Independent quality gate | A deliberately failing exam, zero tests, timeout, forged PASS or candidate mutation cannot succeed. A separate verifier task checks frozen bytes; separate non-author reviewer checks security/spec and exact candidate SHA. |

Only after P0/P1 pass and owner authorization: a small read-only real-provider smoke through the existing broker, with a short-lived task-scoped credential, confirms real tool/schema/stream compatibility. Fake success cannot prove vendor behaviour, model quality, S1 route selection or subscription accounting. A writable synthetic coding task follows only after the fail-closed mediator is proven; require spec → focused tests → full suite → separate-task review, including a planted failing test. [C7]

### Stage P2 — fair resource comparison

Compare pinned Claude child versus isolated jcode child on the **same synthetic task, same context/tool sequence, same container limits and same provider path**. First fake models to isolate harness cost; only later an authorized real-model sample. Record at least 10 cold and 10 warm runs, then a bounded two-container sample only if host admission permits. Record cgroup `memory.peak`, settled process-tree PSS, process count, CPU time, startup/turn p50/p95, complete outputs and errors; record provider-host backend cost separately and whole-system cost together. Long-context and error/recovery workloads are required, not just idle sessions.

An owner-approved practical threshold is needed before calling efficiency PASS. Suggested decision rule (proposal): measurable end-to-end capacity benefit within the current Air resource envelope, no increased failure rate, and no weakening of containment/quality/recordkeeping. A large percentage reduction of a tiny driver component is not sufficient. Never infer two safe suites from container memory savings; Studio remains no-suite and S1 latency protection remains independent. [C4][C5][C6][J15]

### Reject / stop conditions

Reject promotion if any mandatory hook/broker failure permits a prohibited effect; direct vendor or telemetry egress occurs; real credentials are required in the task; custom model/continuation semantics cannot be preserved; native workers bypass depth/admission; cancellation leaves executable descendants; immutable acceptance or separate-task review can be forged; exports are missing before wipe; or total system savings do not justify an independently maintained harness adapter/fork. Missing proof means BLOCKED, not a qualified PASS.

## Owner decisions

All are **[ESCALATE] proposals**, not requests to change live configuration in this task. The top-level orchestrator should create/link tracked decisions under #60; this scout makes no issue edits.

1. **Approve only P0/P1, or defer entirely?** Recommend a 2–4 engineer-day fake/read-only feasibility cap after container prerequisites; production remains unchanged.
2. **Approve A only under the hybrid exception?** Explicitly exclude backend replacement, new fleet scheduler, credential import, native swarms and host daemon. Keep per-turn Claude decision intact.
3. **Who owns fail-closed mediation and external Stack acceptance?** Decide upstream change versus narrow adapter. Without an owner and security acceptance, writable use is rejected.
4. **What measured benefit warrants adoption?** Set a total-system memory/latency/capacity target and maintenance ceiling before P2; do not use upstream 3.3 MB as a budget.
5. **When may live-provider smoke and Studio trials occur?** Separate approval after broker/scoped credentials and container/Stack gates; Studio remains cap 1, no suite, S1-first. No approval for vendor OAuth reuse is implied.

## Evidence, limitations and handback

- Public source and issue/API reads only; shallow clone pinned above. No jcode install/build/run or dependency audit. Upstream tests and benchmarks were read, **not executed**.
- Global instructions at `~/.config/ai-coding/GLOBAL-AGENTS.md` and the advertised `~/code` standard paths were absent. Read the engineering standard/QA gates from `CortadOS/repos/Ai-Coding-std-workflow/standards` and Stack lifecycle from `CortadOS/repos/cortados-stack/pack/LIFECYCLE.md` instead. No live config read.
- Research is a recommendation, not a security audit. Unknowns: release authenticity, dependency reachability, current advisory status, actual jcode memory on these hosts, real provider compatibility and writable-policy completeness.
- Only this document is owned/changed. Decisions are recorded here rather than creating an unowned `decisions.tsv`; orchestrator can append them to its ledger.
- Independent citation reopening, verification and security/spec review remain **PENDING**; no delegation was allowed and the author cannot approve this research.
- Verification receipt will be appended below after local checks. A full router suite is regression evidence only, not evidence that jcode works.

### Sources

All upstream links accessed **2026-12-03**. GitHub issue assertions remain attributed reports. Local design references use commits because several documents are not on the research branch.

[J1]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/README.md
[J2]: https://api.github.com/repos/1jehuang/jcode
[J3]: https://api.github.com/repos/1jehuang/jcode/commits?per_page=1
[J4]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/docs/SERVER_ARCHITECTURE.md
[J5]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/README.md#swarm
[J6]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/docs/NATIVE_SSH.md
[J7]: https://api.github.com/repos/1jehuang/jcode/releases/latest
[J8]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/Cargo.toml
[J9]: https://api.github.com/search/issues?q=repo%3A1jehuang%2Fjcode+is%3Aissue+is%3Aopen
[J10]: https://github.com/1jehuang/jcode/issues/2535
[J11]: https://github.com/1jehuang/jcode/issues/2539
[J12]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/docs/SECURITY_DEPENDENCIES.md
[J13]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/crates/jcode-base/Cargo.toml
[J14]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/LICENSE
[J15]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/scripts/bench_headless_memory.py
[J16]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/src/cli/provider_init.rs
[J17]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/OAUTH.md
[J18]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/crates/jcode-provider-anthropic-runtime/src/lib.rs#L62-L117
[J19]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/crates/jcode-base/src/provider_catalog.rs#L738-L895
[J20]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/crates/jcode-provider-openai-runtime/src/lib.rs#L1311-L1334
[J21]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/src/cli/args.rs#L208-L220
[J22]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/docs/MCP_REMOTE.md
[J23]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/docs/HARNESS.md#session-subprocess-environment
[J24]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/docs/HOOKS.md
[J25]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/crates/jcode-base/src/hooks.rs#L610-L698
[J26]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/crates/jcode-app-core/src/tool/mod.rs#L853-L944
[J27]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/docs/SAFETY_SYSTEM.md
[J28]: https://github.com/1jehuang/jcode/blob/c7c2d52ad0bfb87b5041d3f7b61751cf02738c4e/TELEMETRY.md
[C1]: https://github.com/4list233/CortadOS-Router/blob/7bf5361/README.md#two-ways-to-use-it
[C2]: https://github.com/4list233/CortadOS-Router/blob/7bf5361/cortados_router/provider/bridge.py#L1-L41
[C3]: https://github.com/4list233/CortadOS-Router/blob/7bf5361/docs/STACK.md
[C4]: https://github.com/4list233/CortadOS-Router/blob/d2a30f0/docs/MULTIHOST-BACKENDS.md
[C5]: https://github.com/4list233/CortadOS-Router/blob/575be3c/docs/POSTMORTEM-AIR-OVERLOAD-2026-12-02.md
[C6]: https://github.com/4list233/CortadOS-Router/blob/3a20481a3f01e2a373e2808c138bc4146c362c1b/docs/CONTAINER-STAGE2-HANDBACK.md
[C7]: https://github.com/4list233/cortados-stack/blob/1f50be0a6ad7cee4066f57b8aafd63c67c7b63f4/pack/LIFECYCLE.md
[C8]: https://github.com/4list233/CortadOS-Router/blob/4f1cd383930a98a2722081bfbc28c964eac8c8e4/docs/runbooks/CONTAINER-SPIKE-REPORT.md
