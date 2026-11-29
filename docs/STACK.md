# CortadOS Stack for child tasks (#133, stage 1)

The CortadOS Stack (cstack, repo `4list233/cortados-stack`, folder `cstack/`) is the process pack: rules, hooks, roles,
playbooks and profiles that control HOW an agent works. The router decides who runs where; for a task that asks for it,
`start_task` hands the child the Stack's bundle. Code: `cortados_router/stack.py`, wired in `child_tasks._start_task` /
`_prepare` and `session.settings_content(extra_hooks=...)`. Tests: `tests/test_stack.py` (a fake Stack in
`tests/fixtures/fake-cstack`).

## Opt-in per task

`start_task` takes `profile`, `playbook` and `role` (all three or none: the Stack's resolver needs all three and has no
default, so the router invents none) and optionally `overlay`, the absolute path of a project overlay file on the
execution host (e.g. `<repo>/.cstack/overlay.json`; profiles that `require` project commands or banned APIs resolve
only with one).

A task without them behaves exactly as before: nothing in `stack.py` runs, `stack.json` is never read, the settings
file and env are what they were (`test_no_profile_start_is_unchanged_and_never_reads_the_config`). One change applies to
every child: Stack variables (`CSTACK_*`, `PACK_*`, `CC_SAFETY_NET_*`) are never inherited from the launching process,
so a worker started by a Stack-run sub-orchestrator does not inherit its role, bundle or state dir. Without a Stack
parent there are none, so that env is unchanged. A sub-orchestrator passes `profile`/`playbook`/`role` to each worker
that needs them; nothing is inherited implicitly.

Not yet with `chrome: true` (login mode writes its own settings; refused with a reason).

## Per-host config `~/.config/cortados/stack.json`

The same shape on every host (Pro, Air, Studio):

```json
{"pack_home": "/Users/<user>/code/cortados-stack",
 "pack_commit": "<40-hex commit>",
 "pack_node": "/Users/<user>/.local/share/cortados-stack/node/bin/node",
 "mode": "log"}
```

- `pack_home`: the top level of a cortados-stack checkout; the resolver is `<pack_home>/cstack/bin/cstack`.
- `pack_commit`: the commit that checkout must be at. The router refuses unless `git rev-parse HEAD` equals it and
  `git status --porcelain --untracked-files=all` is empty (ignored files, e.g. the hooks' `__pycache__`, are allowed).
  A pinned commit, not a moving branch: updating the Stack is a deliberate edit of this file.
- `pack_node`: the pinned Node >= 22 the safety-net hook runs on (passed to the resolver as `CSTACK_NODE`; the Stack
  checks the version and reports `env.CSTACK_NODE` unresolved otherwise).
- `mode`: `log` or `enforce`, exported to the child as `CSTACK_MODE` and `PACK_MODE`.

The file must be a regular file of this user that no one else can write (it decides which code runs as the child's
hooks), with exactly these four keys. Missing file, bad JSON, another key, a missing node binary, a wrong commit or a
dirty tree refuses the start with the reason. There is never a fallback to running without the Stack. The router never
writes this file.

## What happens at start

On the execution host, before anything about the task exists:

1. `stack.json` is read and checked, and the checkout's commit and cleanliness are checked.
2. `python3 -I -B <pack_home>/cstack/bin/cstack resolve --profile P --playbook B --role R [--overlay O]` runs with a
   small explicit env (`PATH`, `HOME`, `LANG`, `CSTACK_NODE`, `CSTACK_MODE`) and a 60 s limit. A non-zero exit is refused
   with the Stack's own `cstack: error:` text (unknown profile, playbook, role, a playbook not serving the profile, an
   invalid overlay). A bundle with anything in `unresolved` is refused too (cstack README, Router contract 2: the task is
   BLOCKED on the overlay or the host, not run with a guess).
3. In the task dir (outside every worktree): `cstack/bundle.json` (the bundle), `cstack/task.json` (`id`, `goal` = the
   prompt as redacted at start, `title`) and `cstack/state/`, all 0600/0700. A failure writing them (disk full, a
   permission error) refuses the start with the reason and the task dir is rolled back.
4. The bundle's `hooks` fragment is merged into the child's 0600 settings file AFTER the router's own hooks: per event,
   ours first and unchanged (the boundary hook, the steering hook), then the Stack's (SessionStart `inject_brief`,
   PreToolUse `safety-net` / `deny-outward` / `protect-verifier-specs`, Stop `stop-gate`, as the role lists). Claude
   Code runs every matching hook and any block wins, so neither side can switch the other off. The brief reaches the
   child through the Stack's own SessionStart hook, which prints `bundle.json`'s brief.
5. The child's env gets the bundle's `env` (`CSTACK_HOME`, `CSTACK_ROLE`, `CSTACK_PROFILE`, `CSTACK_PLAYBOOK`,
   `CSTACK_ALLOWED_OUTWARD`, `CSTACK_NODE`, `CC_SAFETY_NET_HOME` for the role, `CC_SAFETY_NET_LEVEL`, ...) plus
   `CSTACK_STATE_DIR`, `CSTACK_TASK_FILE`, `CSTACK_BUNDLE_FILE`, `CSTACK_MODE`, and the same values under the deprecated
   `PACK_*` names for `HOME`, `NODE`, `MODE`, `STATE_DIR`, `TASK_FILE`, `BUNDLE_FILE` (identical values: the Stack's D-15
   check sees no conflict and prints nothing). These are the router's: a bundle that sets `MODE`, `STATE_DIR`,
   `TASK_FILE`, `BUNDLE_FILE`, `APPROVAL_KEY_FILE`, `HOME` or `NODE` under either prefix is refused, except
   `CSTACK_HOME` / `CSTACK_NODE` equal to this host's own pinned `cstack/` and `pack_node` (the resolver echoes them).
   **Bundle env allowlist** (`stack.ALLOWED_BUNDLE_ENV`): besides that rule, the bundle's `env` may set only the names
   the resolver at the pinned commit 4febf1a emits (`cstack/lib/cstack_bundle.py` `_env`): `CSTACK_HOME`,
   `CSTACK_VERSION`, `CSTACK_PROFILE`, `CSTACK_PLAYBOOK`, `CSTACK_ROLE`, `CSTACK_ALLOWED_OUTWARD`,
   `CSTACK_STOP_GATE_MAX`, `CSTACK_STOP_GATE_TIMEOUT`, `CSTACK_NODE` (each also under its deprecated `PACK_*` alias, but
   `PACK_HOME`/`PACK_NODE` stay the router's), and `CC_SAFETY_NET_HOME`, `CC_SAFETY_NET_LEVEL`,
   `CC_SAFETY_NET_PROJECT_TIGHTEN_ONLY`, `CC_SAFETY_NET_NO_UPDATE_CHECK`. Any other name (another `CSTACK_*`, or
   `NODE_OPTIONS`, `PATH`, ...) refuses the start, naming the variable, never its value. `PROFILE`, `PLAYBOOK` and
   `ROLE` under either prefix must equal the validated request exactly (so the hooks enforce the identity that was
   requested and recorded); `VERSION` must equal the bundle's `cstack_version`; a `CSTACK_X`/`PACK_X` pair with
   different values is refused. The resolver emits no overlay variable, so none is allowed. A Stack release that
   emits a new name needs the list extended, deliberately.
6. `CSTACK_APPROVAL_KEY_FILE` (or `PACK_APPROVAL_KEY_FILE`) is NOT set, and a bundle naming either is refused: approval minting is #135. Without it the deny-outward hook refuses every
   outward category whose grant needs a signed token (D-02), e.g. the integrator's merge to a protected branch; grants
   without a token, and everything not outward, are unaffected.

Remote starts carry `profile`/`playbook`/`role`/`overlay`; the HOST resolves with its own `stack.json` and pinned
commit, never the requester's. A start with a profile needs the host capability `stack` (asked in the same cached
handshake as the rest of the protocol); a host without it refuses before anything is sent. A start without a profile
does not need it. A host-side refusal settles the requester's record `start_failed` at once.

The bot gateway (`bot_gateway.py`) forwards `profile`/`playbook`/`role`/`overlay` as the bot sent them, so a bot start
naming a profile is governed or refused like the owner's, never started without the Stack. The four values are checked
against every known credential like `cwd` (a match refuses the start, naming the field only), on the requester and
again with the launch env.

## What is recorded

`meta.json` (and `task_status`) carry `stack`:

```json
{"profile": "infra-strict", "playbook": "feature", "role": "worker", "mode": "log",
 "pack_digest": "sha256:…", "bundle_sha256": "sha256:…", "pack_version": "0.2.0",
 "pack_commit": "<the host's pinned commit>", "host": "air", "mode_confirmed": false,
 "overlay": "/abs/overlay.json", "overlay_sha256": "sha256:…"}
```

- `pack_digest` is the resolver's own `cstack_digest` (sha256 over every Stack data, doc, hook and vendored file, so it
  names the exact Stack the task ran under). `bundle_sha256` is sha256 of the canonical bundle (sorted keys, no
  whitespace), which also tells profiles and roles apart.
- `host` and `pack_commit` say whose pinned commit was used.
- `mode_confirmed` is true only when the bundle itself echoes `mode`; otherwise `start_task` warns that the pinned Stack
  does not confirm it implements that mode.
- The `started` and `finished` events in `child-tasks.jsonl`, the `list_tasks` rows and the run export (#91) carry the
  same record without the overlay's path (its sha256 stays).

## Log mode and the one-week trial

The owner's 2026-11-28 decision: one week of `mode: "log"` before enforcing. In log mode the Stack's hooks (branch
`log-only-mode` of cortados-stack) allow every call and append would-block lines to `$CSTACK_STATE_DIR/would-block.jsonl`
(the task dir's `cstack/state/would-block.jsonl`); a missing or unknown mode is enforce there. The router only passes the
mode through; it does not interpret it.

The hooks read `CSTACK_MODE`; `PACK_MODE` is a deprecated alias, and the two set to different values fail closed
(enforce). The router sets `CSTACK_MODE` and a `PACK_MODE` with the identical value, so there is never a conflict.

Caveat: `mode: "log"` takes effect only when the pinned `pack_commit` contains the Stack's log mode (branch
`log-only-mode` of cortados-stack, commit 4febf1a or a descendant). With an older commit `CSTACK_MODE=log` is exported
but the hooks ENFORCE. Pin such a commit before starting the trial. The resolver at 4febf1a does not echo the mode, so
`mode_confirmed` stays false and `start_task` warns on every Stack start; that warning is the router saying it cannot
check the pin, not that log mode is missing.

## Switching to enforce

After the trial, set `"mode": "enforce"` in each host's `stack.json` (and pin the commit that passed the re-review).
Nothing in the router changes; new tasks get `CSTACK_MODE=enforce` and their records say `"mode": "enforce"`. Running
tasks keep the mode they started with.

## What it lacks (stage 1)

- Task acceptance, `owned_paths` and `acceptance_paths`: `start_task` has no field for them, so `task.json` carries only
  `id`, `goal`, `title`. The Stack's stop-gate (worker, integrator) then finds no task acceptance command and records
  BLOCKED, sending the worker back up to `max_repairs` times before it may end (in enforce mode).
- Overlay auto-detection for `repo` workspaces: the worktree exists only once the runner prepares it, after the start
  has resolved; pass `overlay` explicitly.
- Stack follow-ups: the router still has to read `.cstack/state/acceptance.json` after a worker ends, spawn verifiers,
  map `tiers` to models, run `waste_guards`, mint approval tokens (#135) and run the agent in a sandbox (cstack README,
  Router contract 7-9).
