# Hybrid harness, slice 1: one whole task in Cursor's own agent, in Docker

Status 2026-12-04: **arm64 image built; checksum recorded. No sign-in or live run.** The official Linux package
is 176,297,701 bytes (HTTP Content-Length), SHA-256
`716f0f243dc10201a239497494eafbefeabed5b7ec6d78e72235c2bb20a4d933`.
The image's `cursor-agent --version` reports `2026.12.02-8b70b6c`; only `--version` and `--help` were run,
in hardened containers with `--network none`. The local harness switch is `pins: true, auto: false` (0600).
No login volume was created and no model turn was run. x64 remains pending.

Design source: the plan in task `t20261204085546-4b495073` (sections 1–4), checked against the installed
`cursor-agent` 2026.12.02-8b70b6c (macOS bundle, read as code, never run), `docs/PRD-HYBRID-HARNESS-CONTAINERS.md` and
`docs/CONTAINER-PER-TASK.md`. Corrections to the plan are in §7.

This slice is a **standalone command-line launcher**. It does not touch `child_tasks.py`, `container_runner.py` or
`isolation.py` (#195 changes them); `start_task(harness="cursor")` is slice 2.

## 1. What it does

```sh
export CORTADOS_DOCKER_BIN=/Applications/Docker.app/Contents/Resources/bin/docker
python3 -B -m cortados_router.native_harness run --harness cursor \
  --repo <host clone> --base <commit> --task-file task.md \
  --owned <path> [--owned <path> ...] --protected <path> [...] \
  --accept '<acceptance command>' [--max-s 3600] [--model <cursor model id>]
```

1. **Switch.** Refused (`harness_disabled`) unless `~/.config/cortados/harnesses.json` (override:
   `CORTADOS_HARNESSES_CONFIG`) is valid JSON and says `"cursor": {"pins": true, ...}`. Missing, unreadable, unknown
   keys or wrong types: refused, the fixed reason names the problem, never the file's contents.
2. **Pins.** `integrations/container/cursor-pins.json` pins the cursor-agent version, the package URL template, its
   SHA-256 per architecture and the egress allow-list. While the checksum for the Docker server's architecture is
   `pending-first-build` every run is refused (`cursor_pins_pending`). The local image `cortados-harness-cursor:latest` must carry the label
   `cortados.cursor-pins` = SHA-256 of the pin entry and `cortados.base-pins` = the `cortados-task` pin hash
   (`container_images.expected_label`); otherwise `image_missing` / `image_pins_mismatch`.
3. **Inputs.** `--repo` is a git work tree or bare clone, `--base` a commit in it; `--owned` / `--protected` are
   repo-relative, normalised paths (no `..`, no absolute paths, no `.git`); owned and protected do not overlap;
   `--accept` is required; the task file is UTF-8, at most 200 000 bytes.
4. **Score.** S1 scores the task text once (`core.decide`, then `core.resolve` for band and required index). Refused:
   a degraded scorer (`scorer_degraded`), `outward` not exactly false (`outward_effect`), blast radius above 1
   (`blast_radius`), band R3 or R4 (`band_too_high`).
5. **Model.** The best-scoring model of Cursor's **own** pool (`pool: cursor-models` in `model-scores.generated.json`)
   whose use-case index clears the required index and which is in the Cursor inventory. `--model` (the owner's pin)
   must be such a model too. None: `no_model_clears_band`.
6. **One run at a time.** A non-blocking `flock` on `$CORTADOS_HOME/native-harness/cursor.lock` (`busy`).
7. **Resources**, all named `cortados-nh-<run>-*` and labelled `cortados.native-run=<run>`: an internal network (no
   route out), an outside network (the proxy only), the proxy container, and volumes `work`, `home` (the per-run
   token), `gate`.
8. **Egress proxy** (`cortados_router/egress_proxy.py`, its source passed to `python3 -I -c` in the proxy container, so
   the proxy is always the reviewed repo copy): HTTP `CONNECT` only, to the pinned `host:443` list only. Refused: any
   other host or port, IP literals in every spelling (dotted, integer, hex, octal, IPv6, bracketed), userinfo,
   percent-encoding, trailing dots, plain HTTP requests (so no request is relayed and no redirect is followed), and an
   allowed name that resolves to any address that is not globally routable (DNS rebinding to the host, the Docker
   networks, loopback, link-local, metadata 169.254.169.254). It connects to the address it checked, never re-resolves.
9. **Stage.** A container with `--network none` receives the repo as a git bundle of the base commit plus the prompt
   on stdin (a tar stream) and clones it into the `work` volume. The host clone is never mounted. A base whose files
   would take more than `TREE_MAX_BYTES` (4 GiB) is refused here (`setup_failed`), before any model turn.
10. **Token.** A container holding the login volume `cortados-cursor-login` (rw) and the run's `home` volume, behind the
    proxy, runs `cursor-agent status` (lets the CLI refresh its session), then writes only the **access token** into
    `home` in the CLI's given-token form (`accessToken` = `refreshToken` = the token, `givenTokenDigest` = its SHA-256
    hex; the form `CURSOR_AUTH_TOKEN` produces, read from the CLI code). It reports the token's `exp` only. A run that
    would outlast the token (`exp < now + max_s + 300`) is refused (`token_lifetime`) before any model turn.
11. **Agent.** The task container: `--network` internal only, `--cap-drop ALL`, `no-new-privileges`, read-only root,
    tmpfs `/tmp`, uid 1000, memory = swap = 1024 MiB, 1 CPU, 512 pids, volumes `work` and `home` only; no host folder,
    no Docker socket, no keychain, no GitHub token, no router token, no API key in its environment (the init builds the
    environment from an allow-list). It runs
    `cursor-agent -p --output-format stream-json --force --trust --sandbox disabled --model <id>` with the prompt on
    stdin, under `max_s`. After the agent ends the init (PID 1) kills every other process in the container, commits
    leftovers (`cursor: uncommitted work`, hooks and fsmonitor off) and writes `result.bundle` = `base..HEAD`.
    While the agent runs, the init's volume watch (§4 "Size limits") stops it once `work` + `home` pass
    8 GiB: `FAIL:volume_limit`, nothing committed, bundled or delivered. The init's own `git add`, `commit` and
    `bundle create` afterwards run under the same watch and a timeout.
12. **Export.** A fresh container (`--network none`, `work` read-only) streams `result.bundle` to the host, only if it
    is at most 512 MiB (`RESULT_MAX_BYTES`); a larger one is not streamed at all and the run ends
    `FAIL:result_too_large` (the host checks the file's size again before anything reads it).
13. **Quarantine.** The host checks the bundle before the clone sees it: its size; its header (v2/v3, sha1, exactly
    one ref, `refs/cortados/result`; no tags, no other refs); its objects, by `git index-pack --strict --fix-thin
    --max-input-size` in a throwaway bare repository that borrows the clone's objects through `alternates` (git does
    not fsck a bundle's objects on `fetch`, even with `fetch.fsckObjects`; checked with git 2.50); and the size its
    files would have when checked out, at most `TREE_MAX_BYTES` (4 GiB; over: `FAIL:result_too_large`). Then it fetches
    with hooks off, no submodule recursion, `--no-tags`, no `FETCH_HEAD`, no auto maintenance, and only into the
    quarantine ref `refs/cortados-native/<run>/result` (not forced, not under `refs/heads` or `refs/tags`). The object
    check, the tree check and the fetch may take `DELIVERY_GIT_S` (300 s) each; a timeout ends git and its children.
    A failed or timed-out export, object check or fetch keeps the `work` volume (named in the report) and ends
    `delivery_failed`.
14. **Owned-path audit, on the host** from git data only (`git diff --raw -z base result`): every changed path is
    owned (`FAIL:owned_paths`), none is protected (`FAIL:protected_paths`), no symlink or submodule is added or changed
    (`FAIL:special_file`), and the result descends from the base (`FAIL:not_descendant`). This audit is the
    enforcement point for protected paths.
15. **Acceptance**, in a fresh container with `--network none`, no credentials and the `gate` volume: clone base, fetch
    the result, measure its tree again (over the limit: refused before the checkout), check out the exact result
    commit under the volume watch and a timeout, restore the protected paths from the base commit (extra protection
    only; step 14 already failed any result that touched them), run the acceptance command with `sh -c` under the
    same volume watch (the `gate` volume, 8 GiB). Exit 0 → `PASS`, otherwise `FAIL:acceptance` (124:
    `FAIL:acceptance_timeout`; over the volume limit: `FAIL:volume_limit`).
    `/tmp` there is Docker's default tmpfs (`noexec`); the acceptance is not moved to another `TMPDIR`.
16. **Deliver**, only after `PASS`: the host creates branch `cursor/<run>` at the result (`update-ref` with the zero
    old value: never over an existing branch). **Nothing is pushed.** On every other outcome no branch is made; the
    inert `result.bundle` stays in the run's directory for inspection (`result_bundle` and `result_commit` in the
    summary; read it with `git bundle list-heads`, or fetch it by hand into a scratch clone).
17. **Cleanup**, always: every container, network and volume of the run is removed (the `home` volume with the token
    in every case), then listed by label again; anything left is reported (`leftovers`), never hidden. The quarantine
    and base refs are deleted in every case. Objects of a failed result stay in the clone's object store, unreachable
    and unreferenced, until git's own gc prunes them.

Output: one JSON summary line (also `$CORTADOS_HOME/native-harness/runs/<run>/summary.json`) with `verdict`,
`commit`, `branch` (both set only on `PASS`), `result_commit`, `result_bundle` (kept on a failure), `remove_kept` (the commands that remove what was kept), `model`, `band`, `usage` (from the stream's final `result`), `token_exp`, `leftovers`,
`kept_volume`, `truncated_outputs` (outputs cut at their cap, §4 "Output limits"). Exit: 0 `PASS`; 1 a `FAIL:*`; 2 refused before any model turn (input, switch, pins, score, busy,
token lifetime); 3 an error, `harness_auth` or `delivery_failed`.

## 2. Files

| File | What |
|---|---|
| `cortados_router/native_harness.py` | config switch, pins, scoring and model choice, the docker seam, the run, the event parser, the CLI (`run`, `check`, `login`, `image`) |
| `cortados_router/egress_proxy.py` | the allow-list CONNECT proxy (stdlib, standalone: no package import) |
| `integrations/container/native_init.py` | the in-container init: `stage`, `token`, `agent`, `export`, `gate` (stdlib, standalone) |
| `integrations/container/Dockerfile.cursor` | `cortados-task` + the pinned cursor-agent package; records the checksum on the first build, enforces it after |
| `integrations/container/cursor-pins.json` | version, URL template, SHA-256 per arch, egress allow-list |
| `tests/test_native_harness.py`, `tests/test_egress_proxy.py` | the exam (fakes only) |

## 3. Acceptance check (this slice)

```sh
CORTADOS_HOME=$(mktemp -d) CORTADOS_VENDOR_LANES_CONFIG=/nonexistent CORTADOS_SCARCITY_REFRESH=off \
  python3 -B -m unittest tests.test_native_harness tests.test_egress_proxy
```

What the exam covers: the switch (missing / invalid / off / on), pins pending and label mismatch, input validation,
every scoring refusal and the model choice, the busy lock; the proxy's allow-list, ports, IP literals, DNS answers
that point inward, plain HTTP and redirects, oversized requests; the `docker` argv of every step (no host path, no
socket, no privileged flag, no token in any argument, caps and network as specified); the init's modes run for real
against temporary directories with a fake `cursor-agent`; owned paths, protected paths, special files, a failed
acceptance command, a failed delivery (work volume kept), the quarantine (no branch before audit and gate pass; a
malformed object, extra or wrong refs, a non-bundle and an oversize bundle refused before the clone gets anything;
the fetch's flags and timeouts), the size limits (export, the agent's and the gate's volume watch, tiny bundles that
expand, attributes and filters), the output limits (an endless line, both pipes full, stderr, the agent's and the
gate's log past the cap, a cut proxy log, bounded read-back with small limits), and cleanup of every labelled resource on success and on
every failure path; the owner's `login` command's argv. An optional smoke test (`CORTADOS_NATIVE_SMOKE=1` and
`CORTADOS_NATIVE_SMOKE_DOCKER=<docker binary>`, skipped by default) runs the init's stage, agent (a fake agent committed
in the test repo) and export modes in the local `cortados-task:latest` image, hardened and with `--network none`, checks
the export limit, takes the exported bundle through the host's quarantine, checks that the volume watch stops a fake
agent writing past a 4 MiB limit, and removes its volumes. It passed on the Air on 2026-12-04 (Docker 29.10.1, arm64).

## 4. Security limits (what the task container gets and does not get)

| Gets | Does not get |
|---|---|
| the `work` volume (a clone of the base commit; the prompt) | any host folder, the host clone, the task dir, the router checkout |
| the `home` volume: the run's access token only | the refresh token, the login volume, the Mac's Cursor login, the keychain |
| the internal network: only the proxy is reachable | the Docker socket, the host (`host.docker.internal`), the provider, GitHub, every other host |
| an allow-listed env: `HOME`, `PATH`, `XDG_CONFIG_HOME`, `AGENT_CLI_CREDENTIAL_STORE=file`, proxy variables, `NO_OPEN_BROWSER`, `LANG`, `TMPDIR` | `CURSOR_API_KEY`, `CURSOR_AUTH_TOKEN`, `ANTHROPIC_*`, `GH_TOKEN`, `GITHUB_TOKEN`, the router or provider token |

Residual risk (owner decision 1 in the plan): the agent can read its own access token and send it to the allow-listed
Cursor hosts, which issued it.

**Size limits.** Docker Desktop's named volumes (local driver on the VM's ext4 disk) take no size quota (`--opt size`
needs xfs with project quotas; a tmpfs volume does not outlive one container), and `--storage-opt size` limits only
the read-only root. So the limit is a watcher: a thread of the init, PID 1 of the agent and gate containers (the agent
cannot signal or ptrace it: same container, non-dumpable, no capabilities), walks the writable volumes every 2 s
(longer if a walk is slow), counts allocated blocks per inode, and kills every other process in the container when
they pass `VOLUME_MAX_BYTES` (8 GiB; agent: `work` + `home`, gate: `gate`), hold more than 1,000,000 entries, or
hold a directory it cannot read. The exported bundle is limited to `RESULT_MAX_BYTES` (512 MiB) by the export step
and again by the host. What remains:
- Overshoot: between two walks a fast writer can write past the limit (a few GB at disk speed); the VM's disk is shared
  with every other container and volume, so a run can still fill it briefly before it is stopped.
- The bundles copied onto a volume from the host (each at most 4 GiB) are written before the watch starts.
- The host's checks can hold up to 640 MiB per allocation (`GIT_ALLOC_LIMIT`); a delta that names a larger object fails.
- `/tmp` is a tmpfs of 1 GiB in each container and counts against its memory, not the volumes.

**Output limits.** Everything a container prints reaches the host through one reader (`run_capped`, used by every
non-interactive docker call). It drains stdout and stderr together, so a full pipe never blocks the container, and
counts bytes, not lines, so one endless line without a newline meets the same cap. Caps: each log file on the host
(`stream.log`, `gate.log`, `proxy.log`) `LOG_MAX_BYTES` (64 MiB); the exported bundle `RESULT_MAX_BYTES`; stdout kept in
memory (init status lines, `docker logs` while waiting for the proxy, name lists) `CAPTURE_MAX_BYTES` (1 MiB); stderr of
every call `STDERR_MAX_BYTES` (1 MiB; `proxy.log` merges it into the file instead). **Past a cap the docker CLI's whole
process group is killed at once, the container is `docker kill`ed, and the run ends with a named failure**: the agent
step `FAIL:log_limit` (`detail` names `stream.log`), the gate step `FAIL:log_limit` (`gate.log`), the export
`FAIL:result_too_large`, stage or token `setup_failed` / `harness_error`; a cut `proxy.log` is diagnostics only (the
verdict stands). Every cut is listed in the summary's `truncated_outputs`, and the file holds exactly the first cap
bytes. Why stop rather than drain on: a task past 64 MiB of output is broken or hostile, the init's final status line
and the stream's final `result` would be lost either way, so the run cannot succeed; draining would only let it spend
model turns and host CPU until `max_s`. A cut log is never parsed into a success: the cap check comes before the init's
`ok`. The logs are read back line by line (`log_lines`): a line over `LINE_MAX_BYTES` (4 MiB) is skipped in 64 KiB
reads, never held whole, and a log under the cap still yields its final `result` event and usage.

**Expansion.** A pack stays compressed on disk (`index-pack`, `fetch`, also on the host), but a checkout inflates it, and
a few KB can become many GB. So before every checkout in a container, and on the host before the clone gets the result,
`check_tree` adds up the tree from `git ls-tree -l`: sizes from the object headers (nothing is inflated), in 4 KiB blocks,
once per path, directories included. It refuses over `TREE_MAX_BYTES` (4 GiB), 1,000,000 entries, 256 MiB of listing, or
its time limit. The checkout itself then runs under the volume watch. All git steps of one phase (stage; after the agent;
before the acceptance command) share 300 s (`GIT_PHASE_S`).
In the gate, `.git/info/attributes` turns off `text`, `eol`, `ident`, `working-tree-encoding` and filters, so files are
written exactly as stored and cannot grow. Consequence: a repository that relies on `eol=crlf` sees LF files there.

## 5. What is not in this slice

`start_task(harness=...)`, status/cancel/recovery/capacity/export through the task runner (slice 2), steering (slice 3),
automatic harness choice (slice 4), Codex and Antigravity (slices 5, 6), pushes of any kind.

## 6. Runbook (owner; arm64 build completed, sign-in still pending)

Decisions first: the plan's §5 decisions 1 (a Cursor task container may hold a short-term access token) and 2 (Cursor
containers may run while the general container switch stays off). Until then, do not do steps 3 onward.

1. `export CORTADOS_DOCKER_BIN=/Applications/Docker.app/Contents/Resources/bin/docker` (it is not on PATH).
2. Check the base image: `scripts/container_image.sh verify` must pass for `cortados-task`.
3. **First build (records the checksum).**
   `python3 -B -m cortados_router.native_harness image build` downloads
   `https://downloads.cursor.com/lab/2026.12.02-8b70b6c/linux/<arm64|x64>/agent-cli-package.tar.gz` inside the build,
   prints `CURSOR_PACKAGE_SHA256=<hex>` and stores it in the image. Then
   `python3 -B -m cortados_router.native_harness image record` writes that hex into
   `integrations/container/cursor-pins.json` for this architecture. Review and commit the change (a PR, like any pin).
4. **Second build (enforces it).** Run `image build` again: the Dockerfile now checks the download against the pinned
   SHA-256 and fails on any difference; the image is labelled with the pin hash. `python3 -B -m
   cortados_router.native_harness check` must print `ready`. (On amd64 hosts repeat 3–4 for `x64`.)
5. **Turn the switch on**: `~/.config/cortados/harnesses.json` = `{"cursor": {"pins": true, "auto": false}}`.
6. **Sign in once**: `python3 -B -m cortados_router.native_harness login --harness cursor`. It creates the login
   volume `cortados-cursor-login` and runs `NO_OPEN_BROWSER=1 cursor-agent login` in a container behind the proxy;
   open the printed URL in your browser. Never copy the Mac's login into it (a refresh of a copy can sign the Mac out).
7. **First live run** (#196): a separate verifier first commits a failing test to `tests/test_verify_router.py`; then
   ```sh
   python3 -B -m cortados_router.native_harness run --harness cursor \
     --repo <clone> --base <sha-with-failing-test> --task-file task.md \
     --owned .claude/skills/verify-router/verify.py \
     --protected tests/test_verify_router.py \
     --accept 'python3 -B -m unittest tests.test_verify_router'
   ```
   It passes when: the test fails on the base and passes on the result (check both by hand once); the command exits 0
   and prints verdict, commit, model and token use; `docker ps -a`, `docker network ls`, `docker volume ls` filtered
   by `label=cortados.native-run` are empty; a different task reviews `cursor/<run>`.
8. **Live checks to record in the first run's report** (unverified until then):
   - from the task container, `example.com`, `github.com` and `host.docker.internal:8432` are unreachable (the proxy's
     refusal log shows them; `getent hosts example.com` fails on the internal network);
   - the token's `exp` (the access token's lifetime; the plan estimated a day to 60 days);
   - whether Cursor accepts the access token without the login's `dpopKey` (the CLI has key-bound refresh). If it
     refuses (`harness_auth`), stop and ask the owner; do not copy the full session in;
   - whether cursor-agent honours `HTTPS_PROXY`. Its bundled `global-agent` reads `GLOBAL_AGENT_HTTPS_PROXY`; the
     init sets both. If HTTP/2 to the agent host fails through the proxy, re-run with `--http1` (writes
     `network.useHttp1ForAgent: true` in the run's CLI config);
   - that `/tmp` in the task and gate containers is `noexec` (Docker's tmpfs default) and the #196 test still runs;
   - that new named volumes take uid 1000 from the image's `/work`, `/home/agent`, `/login` (the smoke test showed
     it for `/home/cortados` in `cortados-task`);
   - whether the allow-list is complete: refused hosts are in the run's `proxy.log`. Add a host only by a reviewed
     change to `cursor-pins.json`.
9. Cleanup check after any failure: `docker ps -a --filter label=cortados.native-run`, the same for `network ls` and
   `volume ls`. After a delivery failure the `work` volume is kept (up to 8 GiB; `kept_volume`); after any other failure
   with a readable result only `result.bundle` is. Nothing removes them later: run the commands in the summary's
   `remove_kept` once you have the work. A kept bundle of a `FAIL:result_too_large` run may expand to many GB: do not
   check it out.

## 7. Corrections to the plan (from the code)

- The Linux login file is `$XDG_CONFIG_HOME/cursor/auth.json` (default `~/.config/cursor/auth.json`): confirmed in the
  CLI's `getAuthFilePath`. The PRD's `~/.cursor/auth.json` is the macOS path.
- The given-token form is confirmed (`setGivenAuthentication`: `accessToken` = `refreshToken` = token,
  `givenTokenDigest` = SHA-256 hex). The CLI also accepts `CURSOR_AUTH_TOKEN` / `--auth-token`; this slice writes the
  file instead, so the token never appears in `docker inspect` or argv.
- The auth record can carry a `dpopKey` (key-bound refresh): an access token alone may be refused. Live check 8.
- `agentn.global.api5.cursor.sh` is not in the CLI code; it comes from the server config the CLI caches
  (`serverConfigCache.agentUrlConfig`). It can change server-side; a refusal shows in `proxy.log`.
- The CLI's proxy library is `global-agent` (namespace `GLOBAL_AGENT_`), so both `HTTPS_PROXY` and
  `GLOBAL_AGENT_HTTPS_PROXY` are set. Either way the internal network has no route out, so a CLI that ignores the
  proxy fails closed.
- The init and the proxy are not copied into the image: their source is passed with `python3 -I -c`, so the code that
  runs is always the reviewed repo copy and a code change (`native_init.py` too) needs no image rebuild. The image pins only the vendor CLI.
- The arm64 Linux package satisfies the Dockerfile's requirement of exactly one `cursor-agent` entry point;
  no layout repair was needed. The Dockerfile uses Docker's built-in frontend rather than an external
  `docker/dockerfile:1` image: the latter attempted a registry credential lookup and failed in the headless
  session's locked Keychain. No Docker settings or credentials were changed. A regression assertion forbids
  reintroducing the external frontend directive.
- The pin-recording tests use explicit pending fixtures rather than assuming the shipped arm64 pin remains pending.
  Focused tests: 81 run, OK (one default-skipped Docker smoke); opt-in Docker smoke alone: one run, OK.
  Full suite intentionally not run for this owner-scoped image build. Independent verification/review remains
  the parent orchestrator's next gate; this worker does not approve its own candidate.
