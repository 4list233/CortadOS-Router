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

Optional, only with a profile, the **task file's fields** (#161), written into `cstack/task.json`:

- `acceptance`: the task's acceptance command, the Stack stop gate's step `task` (`acceptance.command`). Without it,
  a worker's (or integrator's) every Stop records `BLOCKED` "step 'task' has no command" (CORE-05) and, after
  `max_repairs`, ends BLOCKED, never done: the 2026-11-29 first Stack run (t20261129225821-04d3bd69) ended that way.
  One string is passed unchanged (a compound command is fine); a list is joined with ` && `, and then no element may
  hold `||`, `;`, a background `&` or `#` (joined, `a && b` + `c || true` would read `a && b && c || true`, which
  passes when `a` fails, and the Stack's own mask check reads only the end of the line). One line per command, no
  control characters, at most 16 commands and 4000 characters in all. The stop gate runs it with `shell=True` from
  the project folder, then every command the profile requires (the overlay's `lint`, `typecheck`, `full_suite`, ...);
  the command must exit non-zero on failure.
- `owned_paths`: repo-relative paths or globs; the Stack's protect-verifier-specs hook then refuses writes outside them
  (CORE-13).
- `acceptance_paths`: the verifier-owned exam and fixtures, read-only to a worker (CORE-02).

Both path lists are non-empty lists of at most 64 entries of at most 512 characters, checked by the Stack's own
`normalize_pattern` rules (no absolute or `~` path, no backslash, no `..` segment), so a pattern the hooks would
reject is refused at start instead of failing every write closed. Any other value is refused with the reason and
nothing starts. A credential in any of them is refused, like one in `cwd`. Without them `task.json` is exactly what
it was (`id`, `goal`, `title`).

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
   prompt as redacted at start, `title`, and `acceptance` / `owned_paths` / `acceptance_paths` when given) and
   `cstack/state/`, all 0600/0700. A failure writing them (disk full, a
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
   the resolver at the pinned commit 4febf1a emits, unchanged at 03397f4 (`cstack/lib/cstack_bundle.py` `_env`): `CSTACK_HOME`,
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

Remote starts carry `profile`/`playbook`/`role`/`overlay` and the task-file fields; the HOST resolves with its own `stack.json` and pinned
commit, never the requester's. A start with a profile needs the host capability `stack` (asked in the same cached
handshake as the rest of the protocol); a host without it refuses before anything is sent. A start without a profile
does not need it. A start with a task-file field also needs the capability `stack-task-file` (#161): an older host
would drop the fields and start a worker whose stop gate is BLOCKED at every Stop. A host-side refusal settles the requester's record `start_failed` at once.

The bot gateway (`bot_gateway.py`) forwards `profile`/`playbook`/`role`/`overlay` and the task-file fields as the bot
sent them, so a bot start
naming a profile is governed or refused like the owner's, never started without the Stack. The four values are checked
against every known credential like `cwd` (a match refuses the start, naming the field only), on the requester and
again with the launch env.

## What is recorded

`meta.json` (and `task_status`) carry `stack`:

```json
{"profile": "infra-strict", "playbook": "feature", "role": "worker", "mode": "log",
 "pack_digest": "sha256:…", "bundle_sha256": "sha256:…", "pack_version": "0.2.0",
 "pack_commit": "<the host's pinned commit>", "host": "air", "mode_confirmed": false,
 "overlay": "/abs/overlay.json", "overlay_sha256": "sha256:…",
 "acceptance": ["<command>", "..."], "owned_paths": ["src/**"], "acceptance_paths": ["tests/exam/**"]}
```

The task-file fields appear only when the start gave them (`acceptance` always as a list).

- `pack_digest` is the resolver's own `cstack_digest` (sha256 over every Stack data, doc, hook and vendored file, so it
  names the exact Stack the task ran under). `bundle_sha256` is sha256 of the canonical bundle (sorted keys, no
  whitespace), which also tells profiles and roles apart.
- `host` and `pack_commit` say whose pinned commit was used.
- `mode_confirmed` is true only when the bundle itself echoes `mode`; otherwise `start_task` warns that the pinned Stack
  does not confirm it implements that mode.
- The `started` and `finished` events in `child-tasks.jsonl`, the `list_tasks` rows and the run export (#91) carry the
  same record without the overlay's path (its sha256 stays) and without the task-file fields (they stay in `meta.json`
  and `task_status`).

## The shadow trial (enforce, every refusal logged)

The owner's 2026-11-29 decision (#165 option A, the Stack's D-26) replaced the planned week of log mode: the trial runs
in `mode: "enforce"`, and every refusal any Stack hook makes (policy or trust boundary, a hook error, a failing stop
gate) appends one redacted JSON line to `$CSTACK_STATE_DIR/refusals.jsonl`, i.e. the task dir's
`cstack/state/refusals.jsonl`. `cstack trial-report` summarises those files after the trial. The Stack's resolver
refuses `CSTACK_MODE=log` unless its dev-only `CSTACK_DEV_ALLOW_LOG_MODE=1` is set (the router never sets it), and
the hooks then enforce; the dev log mode's own file is `would-block.jsonl`, which the trial does not use. The stop
gate's verdict is in `cstack/state/acceptance.json` (`PASS`, `FAIL` or `BLOCKED`).

The router only passes the mode through; it does not interpret it. The hooks read `CSTACK_MODE`; `PACK_MODE` is a
deprecated alias, and the two set to different values fail closed (enforce). The router sets `CSTACK_MODE` and a
`PACK_MODE` with the identical value, so there is never a conflict. Since the pinned commit 03397f4 the resolver echoes
the effective `mode` in the bundle, so `mode_confirmed` is true and `start_task` no longer warns.

## Changing the mode

The mode is `stack.json`'s `mode`, per host. Nothing in the router changes; new tasks get the new `CSTACK_MODE` and
their records say so. Running tasks keep the mode they started with.

## Outward effects (push) are the Stack's, not the task file's

A Stack worker cannot push, and nothing the router writes can change that (#161 finding, checked against the pinned
pack 03397f4 and live on the Pro, 2026-11-29). Allowed outward categories are the playbook's `outward_effects`
intersected with the role's grants in `cstack/policy/outward.json` (`cstack_bundle.allowed_outward`), exported as
`CSTACK_ALLOWED_OUTWARD`. `push` and `merge` are granted only to `integrator` (no token) and `executor` (with a token),
so a `feature` worker's bundle has `CSTACK_ALLOWED_OUTWARD=""`, and `deny_outward` checks the role's grant again
whatever that variable says (`cstack_outward.decide`). Separately, the worker's safety-net home `policy/ccsn/no-outward`
has a hard-stop rule `cstack-outward-git/git-push` ("Workers do not push; hand back to the integrator"). No hook reads
any task-file field about outward effects, and the router may not set `CSTACK_ALLOWED_OUTWARD` itself (bundle env
allowlist, step 5). So `start_task` has no `allowed_outward` field: it would look like a grant and grant nothing.

### The router pushes a worker's branch on PASS (#161 part 2, orchestrator decision 2026-11-29)

Of the two ways to get a worker's branch to the remote, (a) the router pushes it after the task ends, or (b) a
cortados-stack change adds a narrow task-file push grant, the orchestrator chose (a) on 2026-11-29: no Stack change, and
the Stack's own design ("hand back to the integrator"). Code: `stack.read_acceptance`, `workspaces.push_task_branch`,
`child_tasks._stack_push` (called by the runner's `_settle_workspace` before `workspaces.settle`). Tests:
`tests/test_stack_push.py`.

Only for a task started with a profile whose role is `worker` (`stack.PUSH_ROLES`) and a `repo` workspace. Every other
task, with or without the Stack, settles exactly as before and has no `stack_push` field. After the child exits, the
runner pushes only when ALL of these hold. Any one that fails means no push, the folder is held (settle finds unpushed
work) and the reason is recorded:

1. `<task dir>/cstack/state/acceptance.json` is the stop gate's trustworthy record: `cstack` and `state` are this
   user's own real directories, opened one by one without following a symlink (a parent swapped for a symlink is
   refused, not only the last component), and the file is a regular file opened without following symlinks, with one
   link, of this user, at most 256 KiB, a JSON object whose `result` is exactly `PASS`. `FAIL`, `BLOCKED`, missing,
   malformed, symlinked or hard-linked records do not push.
2. The task's process group is gone (the same probe settle uses), so nothing of the task can commit during or after.
3. The branch is the one the task was started on (`meta.json`'s workspace branch, `task/<task_id>` when none was
   named), is not protected (`main`, `master`, `trunk`, `develop`, `development`, `production`, `prod`, `release`,
   `stable`, `gh-pages`, compared case-insensitively) and is not the remote's default branch, asked of the remote
   itself (`git ls-remote --symref <push URL> HEAD`, in the push's isolated environment, a timeout). Never the clone's cached
   `origin/HEAD`: the worker can delete or repoint it, and it goes stale. When the remote's default cannot be
   established (git fails, times out, or reports no symbolic HEAD) the push is refused, `skipped:default_branch_unknown`,
   and the folder is held.
4. **No git process of the push path runs in the clone or the worktree** (#161 review round 5). Reason: a concurrent
   confined worker on the same clone can change its `.git/config` at any moment (`git config filter.x.clean <program>`,
   `core.fsmonitor`, `include.path`, ...), after any check, so any git call there could run a program it chose;
   rechecking only narrows the race. Every git call runs in the router's own bare repository (step 6); what the push
   needs from the clone is read by the router as files: `refs/replace/`, `packed-refs`, `info/grafts`, the branch's ref
   and the config, each opened without following a symlink. The clone's config is still checked against an allowlist
   (what clone, `protect_clone` and `worktree add` write, plus `user.name`/`user.email`; else `git_config`) as defence
   in depth: a key outside it says someone tampered with the clone. It is not load-bearing: nothing applies that config.
   The router reads the file itself and hands the bytes to `git config --file - --no-includes --list -z` in its own
   bare repository, which parses them as data.
5. **PASS is bound to an immutable commit** (#161 review round 1). The stop gate of a Stack with the
   `acceptance-head` change (cortados-stack branch `acceptance-head`; the host's pinned commit must include it) records

   ```json
   "head": {"commit": "<hex>", "tree": "<hex>", "branch": "<name|null>", "clean": true}
   ```

   computed with replacement objects off, and refuses PASS when HEAD or its tree moved during the run or the
   repository has `refs/replace/*` or `info/grafts`. The router pushes only when:
   - `head` is present. A record without it (an older pinned Stack) pushes nothing: `skipped:stack_too_old`, held;
   - `head.commit` and `head.tree` are object ids, `head.clean` is `true` (else `dirty_worktree`) and `head.branch` is
     the task's own branch (else `branch_mismatch`);
   - every git call of the push path runs in the isolated environment of step 6 (nothing inherited, replacement
     objects and hooks off);
   - the clone holds no `refs/replace/*` and no `info/grafts` (`replace_refs`), read from the file system: any entry
     under `refs/replace/` (lstat, nothing followed), any `packed-refs` line naming `refs/replace/...`, or an
     `info/grafts` entry of any kind; a symlinked or irregular `packed-refs` is refused too. Reason: with `refs/replace/<candidate>`
     naming another commit, a worker could be tested on the replacement's tree while `rev-parse` still answers the
     candidate's id, and the push would send the candidate, never tested;
   - the clone's `.git`, its `worktrees` dir, the task's admin dir and the worktree are real directories, with no
     symlink anywhere below the workspace root; the worktree is registered and its HEAD is `ref: refs/heads/<branch>`;
   - `head.commit` is a commit (`git cat-file -t`) and `git rev-parse <commit>^{tree}` is `head.tree` (else
     `tree_mismatch`), both in the router's bare repository with replacement off; and `refs/heads/<branch>` is exactly
     `head.commit` (else `head_moved_after_pass`: a commit, reset or rebase after the gate). The branch tip is read
     without git (`workspaces._branch_tip`): the loose ref file when one exists (every directory from `.git/refs` down a
     real directory, the file regular and exactly one object id), else the single `packed-refs` line naming it; a
     symlinked component, a symbolic or malformed ref or two packed lines is `git_state`. The commit id is the proof,
     not a file time;
   - the worktree's current files are **not** read and do not affect what is pushed: only `head.commit` is pushed,
     from the router's bare repository. The stop gate's own `head.clean: true` is required (above). A worktree dirtied
     after PASS still has the tested commit pushed, and settle then holds the folder for the uncommitted files (the
     earlier extra `git status` check ran git in the worktree, so it is gone, #161 review round 5);
   - the push URL is the runner's own (#161 review rounds 3 and 4). The runner decides it in `_prepare_run`, before
     the child is spawned (`workspaces.trusted_push_url`), and keeps it in memory only: `workspace.json`, `meta.json`
     and the clone's config are all writable by a process of the same user. It is the start request's own clone URL
     (the `repo` argument) and nothing else: a start that named an existing clone by name only is never pushed
     (`url_unverified`, held), because the clones under `repos/` are shared and an earlier or concurrent task could
     have set that clone's origin. A settle without it (a run recovered by another process) pushes nothing either.
     The URL must be `https://github.com/<owner>/<name>[.git]` (no user, port, query; `workspaces.push_url_problem`),
     pushed as `https://github.com/<owner>/<name>.git`; anything else, ssh included, is `url_scheme`. `workspace.json`'s
     `url` and the clone's single `remote.origin.url` must each equal it (trailing `/` and `.git` ignored, as
     `prepare()` does; else `url_mismatch`). There is no `repo: "owner/name"` form: `workspaces.parse_repo` takes a
     string with a `/` as a clone path, so such a start clones nothing useful and is never pushed.
   The earlier design inferred "nothing changed since PASS" from file ctimes. The review showed two holes (replacement
   objects; a ref file's ctime does not prove its path stayed the same: a parent directory replaced or symlinked after
   PASS). The ctime inference is gone; only the `acceptance_touched` check on the record itself remains, as an extra
   refusal.
6. The push runs in an isolated git (`workspaces._PushSandbox`, #161 review round 4):
   - the environment is built from nothing: `PATH=/usr/bin:/bin:/usr/sbin:/sbin`, `HOME`, `XDG_CONFIG_HOME` and
     `TMPDIR` = a fresh 0700 directory made for this one push inside the task's runner directory (`mkdtemp`, removed
     afterwards), `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL` = an empty file in it, `GIT_TERMINAL_PROMPT=0`,
     `GIT_NO_REPLACE_OBJECTS=1`, `LC_ALL=C`. No other variable: no `GIT_SSH*`, `SSH_*`, `*_PROXY`, `GIT_ASKPASS`,
     `GIT_CONFIG_*` parameters, repository-locating `GIT_*`. git runs by absolute path (resolved on the runner's PATH);
   - every call carries `-c core.useReplaceRefs=false -c core.hooksPath=/dev/null -c gc.auto=0
     -c maintenance.auto=false -c core.fsmonitor=false -c core.askPass=/usr/bin/false -c core.sshCommand=/usr/bin/false
     -c protocol.allow=never -c protocol.https.allow=always -c credential.helper= -c credential.helper=<the helper>`
     (the empty value clears every helper read before it; command-line config is read last);
   - **auth** is preserved exactly as the hosts authenticate today: the system git config of the Xcode / Homebrew git
     sets `credential.helper osxkeychain` (checked on the Pro 2026-11-30; `gh` is logged in to the keyring but is not
     git's helper). The system file is no longer read, so the router names the same helper itself: the git
     installation's own `git-credential-osxkeychain` from `git --exec-path`, by absolute path, a regular file not
     writable by group or others, run as `!HOME=<the user's home from the password database> <path>`, because the
     macOS keychain lookup follows `$HOME` (with the sandbox's HOME it finds nothing) while git itself keeps the
     sandbox's HOME. A host without that helper gets none: the push fails to authenticate (`failed:git`) and is held,
     never authenticated by an inherited helper. Checked on the Pro: `git credential fill` in the sandbox returns the
     github.com credential, and a `--dry-run` push of this branch through the sandbox authenticates;
   - **every** git command of the push path runs in a **bare repository the router makes inside that directory**
     (`git init --bare --template=`, the one call run with no repository), with `GIT_DIR` set to it: whose config is the
     router's own and which borrows the clone's objects through `objects/info/alternates`. The calls carry
     `-c core.alternateRefsCommand=/usr/bin/true -c core.alternateRefsPrefixes=` (git does not run `for-each-ref` inside
     the clone and read its config) and `-c core.commitGraph=false -c pack.useBitmaps=false -c core.multiPackIndex=false`
     (auxiliary files a worker could plant beside the objects, e.g. a commit-graph that records each commit's tree, are
     not consulted). Objects are named by their ids and re-hashed by the remote: a rewritten object file cannot land
     under the tested id. `_PushSandbox.run` refuses any other working directory. The git calls, in order:
     `init --bare` (no repository), `config --file - --no-includes --list -z` (the clone's config bytes on stdin, as
     data), `ls-remote --symref <url> HEAD`, `cat-file -t <commit>`, `rev-parse --verify <commit>^{tree}`, `push`.
     Before them, `git --exec-path` (in `/`, no repository) finds the credential helper;
   - the command: `git push --porcelain --no-verify --no-follow-tags --recurse-submodules=no <the runner's push URL>
     <head.commit>:refs/heads/<branch>`. Exactly one ref, at exactly the tested commit, never forced (a remote that
     moved rejects it: `failed:rejected`), no tags, no submodules.

Then settle runs as usual: pushed and clean → `archive/`, else `held/`.

**Recorded** as `stack_push` (`pushed`, `skipped:<code>` or `failed:<code>`), `stack_push_detail` (why, at most 400
characters) and `stack_push_sha` in the workspace record (`workspace.json`, `index.jsonl`, `task_status`'s
`workspace`, with `stack_push` also at the top level of `task_status`), in the `finished` event of `child-tasks.jsonl`
and in the run export's `workspace`. Codes: `skipped:` `acceptance_missing`, `acceptance_not_regular`,
`acceptance_malformed`, `acceptance_touched`, `acceptance_not_pass`, `acceptance_fail`, `acceptance_blocked`,
`stack_too_old`, `writers_running`, `branch_mismatch`, `protected_branch`, `git_config`, `git_state`, `replace_refs`,
`tree_mismatch`, `head_moved_after_pass`, `dirty_worktree`, `no_repository`, `url_unverified`, `url_scheme`,
`url_mismatch`, `default_branch_unknown`; `failed:` `rejected`, `timeout`, `git`, `error`.

**Remote hosts**: the host's runner settles and pushes, so nothing travels. A start whose role is `worker` with a
`repo` needs the host capability `stack-push`. A host without it is refused before anything is sent, because it would
hold every such worker's branch unpushed.

**Known limits.** The push proves only that the commit pushed is the commit the record names; that the record is
the stop gate's own is the Stack's trust boundary (acceptance.json is a trust path no tool call may write). A process
that left the task's process group (e.g. `setsid`) could write a PASS with any `head` outright; file checks cannot tell
that apart. The binding needs the host's pinned Stack to include `acceptance-head`: until it does, every worker is held
with `stack_too_old` and nothing is pushed. `head.clean` is the gate's own reading at PASS time. See the threat model
below for what the push does and does not defend.

### Automatic push: threat model

Written for #161 review round 4 so later reviews judge the push against a stated model, not against every same-user
action imaginable.

**Who the worker is.** A Stack worker is a Claude Code child running as the owner's own macOS user. It already holds
the owner's git credentials (the keychain, `gh`'s keyring token) and network access. A worker that **escapes** the
Stack's rules (an interpreter, a computed command, a detached process: cortados-stack `cstack/README.md` §Limits; no OS
sandbox yet, Router #138) can push anywhere itself. The automatic push therefore has two goals:

1. **No capability beyond an escaped worker.** Whatever the router's push does, an escaped worker could already have
   done with its own process. Nothing more is claimed against it.
2. **Hold against a worker confined by the Stack's rules.** A confined worker is one whose every action passes the
   pinned Stack's hooks (cortados-stack `cstack/hooks/`, pinned commit in `stack.json`): `deny_outward` and
   cc-safety-net's `no-outward` home refuse `git push` and other outward effects for the `worker` role;
   `protect_verifier_specs` limits file tools (checked exactly) and shell writes it can read to the worktree and the
   system temp dir, and refuses the trust paths (the task file, bundle, state dir incl. `acceptance.json`, the Stack
   itself, `~/.claude`, any `.claude` directory). For the confined worker, the automatic push must not let it choose
   **where** the work goes, **how** it travels (transport, proxy, credential) or **any program** the push runs.

**What a confined worker can still influence** (read from the pinned Stack, commit 0246408): its hooks only see paths
a command names. They do not see what git commands write by themselves, and `git config` is not a writer the shell
reader lists. So a confined worker can still change:
- the worktree's files, the task's branch and its commits;
- **the shared clone's `.git`** (refs, objects, `objects/info/alternates`, `info/grafts`, `refs/replace`, and
  `.git/config` through `git config` / `git remote set-url`), shared with every other task on that clone;
- **the user's global and XDG git config** (`git config --global ...`: `credential.helper`, `core.sshCommand`,
  `include.path`, `url.*.insteadOf`, `http.proxy`, ...), so every file under `$HOME` that git reads by default;
- files in the system temp dir;
- `workspace.json` / `meta.json` only by escaping (they are outside the worktree), but the push treats them as
  writable anyway.
It cannot change the runner's environment or memory (the runner starts before the child), the task's runner directory
(outside the worktree and temp: refused), the git installation, or the pinned Stack's hooks.

**Every input of the push and who decides it.**

| Input | Decided by | Why the worker cannot steer it |
|---|---|---|
| Destination URL | the start request's `repo` URL, held in the runner's memory | name-only starts not pushed; workspace.json and the clone's origin must only *agree* (else held) |
| Transport | `protocol.allow=never`, https only, `github.com` URLs only | ssh/ext/file refused by git and by `push_url_problem` |
| Credential | the git installation's own osxkeychain helper, absolute path | global/system config not read; `credential.helper=` clears any other |
| Proxy, askpass, ssh command | not set (env built from nothing); `core.askPass`/`core.sshCommand` forced to `/usr/bin/false` | the worker's global config is not read |
| Config read by git | an empty global file in a fresh 0700 dir, no system file, the router's bare repository's own config, `-c` overrides | `GIT_CONFIG_NOSYSTEM`, `GIT_CONFIG_GLOBAL`, `HOME`/`XDG_CONFIG_HOME` replaced; no git call runs in the clone or the worktree, so their config is never applied |
| Hooks | `core.hooksPath=/dev/null`, `--no-verify` | |
| What is pushed | `head.commit` from the stop gate's record, bound to `head.tree`, equal to the branch tip | replacement objects off; replace refs and grafts refused; the remote checks ids |
| Branch | the start's branch (meta), not protected, not the remote's default (asked of the remote) | |
| git binary | absolute path on the runner's PATH | the runner's environment is fixed before the child exists |

**What remains, stated plainly.**
- No git process of the push path loads the clone's or the worktree's config (#161 review round 5): a concurrent
  worker on the same clone (another task, still confined) may rewrite `.git/config` at any moment, and nothing the push
  runs applies it. The clone's refs, `packed-refs`, `info/grafts` and config are read by the router as files; a
  change after a read can only make the push refuse (the branch tip is read last, just before the push), or, for the
  config, change nothing.
- The objects are the clone's (alternates). A forged loose object cannot make the remote accept a ref to content that
  does not hash to the tested commit.
- `prepare()` and `settle()` (clone, fetch, worktree, the unpushed-work check) are not outward steps of the push and
  still use the ordinary environment: they read the user's global config, and a confined worker's `git config --global`
  can make them run its programs or fetch from elsewhere. Those programs run as the owner, which the worker already is
  (goal 1). A redirected fetch can make settle *hold* work, never push it.
- Hosts that do not authenticate through osxkeychain (none today) get no credential, so the push fails and the work is
  held. Adding a helper is a code change, never configuration a worker can reach.
- An escaped worker can read the runner's memory where the OS allows a same-user debugger, or push the work itself.
  The OS sandbox (Router #138) is what closes those.

## What it lacks (stage 1)

- Overlay auto-detection for `repo` workspaces: the worktree exists only once the runner prepares it, after the start
  has resolved; pass `overlay` explicitly.
- Stack follow-ups: the router reads `acceptance.json` after a worker ends only to push on PASS (above); it still has to spawn verifiers,
  map `tiers` to models, run `waste_guards`, mint approval tokens (#135) and run the agent in a sandbox (cstack README,
  Router contract 7-9).
