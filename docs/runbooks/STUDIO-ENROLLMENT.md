# Mac Studio enrollment as execution host `studio` (2026-12-01)

Owner decision 2026-12-01: the Mac Studio becomes a CortadOS execution host named `studio`, so
`start_task(host: "studio")` runs a headless child Claude Code session there, routed through the provider like the
other hosts. This reverses the 2026-11-13 note "Studio is a server only: no task host entry"
(docs/runbooks/PC-RTX3060-ENROLLMENT.md §2.5 still quotes that older state).

## Enrollment steps for a macOS ssh host (what the code needs)

`cortados_router/exec_hosts.py` and `child_tasks.py --remote`:

1. The requesting machines reach the host with `ssh -o BatchMode=yes -o StrictHostKeyChecking=yes <alias>`: an ssh
   alias with a known host key on every machine that starts tasks (the Pro and the Air).
2. A cortados-router checkout on the host at `router`, on the same commit as the requesters (the protocol version
   and the `capabilities` list are checked before any start).
3. `~/.config/cortados/exec-hosts.json` on the host too, the same file: `--remote` resolves the request's host name
   there and finds its own entry by `hostnames`.
4. The `claude` CLI at the entry's `claude` path. It need not be logged in: routed children authenticate to
   `provider_url` with `~/.config/cortados/provider-token` read on the host.
5. The `root` folder with `active/`, `archive/`, `held/` (workspaces.py).
6. The entry added to the hosts file on every requester, `default` unchanged.

## What was done

| step | result |
| --- | --- |
| Claude CLI | official native installer (`curl -fsSL https://claude.ai/install.sh \| bash`) → `/Users/velox/.local/bin/claude`, 2.1.333 (same as the Air); not logged in |
| router checkout | existing `/Users/velox/cortados-router` (origin 4list233/CortadOS-Router, used by the Studio's S1 LaunchAgents), fast-forwarded 312700bc → 2d1ef18, the Air's commit. No change under `s1/` in that range; its locally modified `tables/benchmarks/*` files were untouched |
| task root | `/Users/velox/cortados-tasks/{active,archive,held}` |
| hosts file | studio entry added on the Pro and the Air (backups `exec-hosts.json.bak-20261201`), `_comment` records the decision; the same file copied to the Studio (it had none) |
| provider | from the Studio, `https://air.tailb38028.ts.net:8444/health` → 200, and the Studio's provider-token is accepted (200 on an owner-only view); Tailscale is up there (the `tailscale` CLI is not on PATH; the app is installed) |
| ssh | Pro → studio and Air → studio both succeed with BatchMode and StrictHostKeyChecking=yes |
| remote mode | `exec_hosts.call(studio, "capabilities")` from the Pro and from the Air returns the full list (depth … review_of) |

### Why the root is not `~/CortadOS`

macOS paths are case-insensitive: on the Studio `~/CortadOS` is `~/cortados`, an unrelated older repository
(4list233/CortadOS). The task root therefore is `/Users/velox/cortados-tasks`. `scripts/install_exec_host.sh` hardcodes
`ROOT="$HOME/CortadOS"`, so it was **not** run on the Studio: it would create `active/archive/held` inside that
repository and point the archive cleanup there. Consequence: the daily `com.cortados.archive-cleanup` LaunchAgent is
not installed on the Studio yet (follow-up: give the script a `--root` option, then run it there).

## Left to do

- End-to-end test: the enrolling task was itself a plain child task, and the depth rule refuses a start from it, so no
  child has run on the Studio yet. From the main session:
  `start_task(host: "studio", cwd: "/Users/velox/Desktop/Portfolios", task: "Run hostname and ls /Users/velox/Desktop/Portfolios | head -5 and report the output")`,
  then run its `watch_command` in the background and check the result shows `Forests-Mac-Studio`.
- Archive cleanup LaunchAgent on the Studio (above). After this change is on `main`, from `/Users/velox/cortados-router` on the Studio, first use `scripts/install_exec_host.sh studio --ssh studio --no-gui --provider-url https://air.tailb38028.ts.net:8444 --dry-run`, then rerun the same command without `--dry-run`; the root comes from the `studio` entry (`/Users/velox/cortados-tasks`).
- `gui` is false: no chrome or connector children on the Studio.
