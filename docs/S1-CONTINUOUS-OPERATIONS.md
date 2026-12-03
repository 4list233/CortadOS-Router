# S1 continuous operations

Source-checked 2026-12-02; this page is instructions for an approved operator, not authorization to change a live service. No credentials or live host addresses belong here. See [design §4d.1](ROUTER-DESIGN.md) for guard policy.

## Settings and secrets

On the Studio's training checkout, `s1/data/train-config.env` is sourced and exported by `s1/nightly.sh` at each cycle. It is executable shell configuration: trusted owner edits only, mode 0600, never commit it or paste its contents into issues. It can override inherited variables for cycle subprocesses.

The continuous **Python supervisor does not source that file**. Its scorer URL/token must be in its own launch environment. The versioned template is `integrations/launchd/com.cortados.s1-continuous.plist`; the installed job is normally `~/Library/LaunchAgents/com.cortados.s1-continuous.plist`. Its `EnvironmentVariables` include `CORTADOS_S1_URL` (scorer base URL, **without** `/score`; `overnight.scorer_url()` appends that path) and `CORTADOS_S1_TOKEN`. Render placeholders privately; installed plists containing secrets must be owner-readable only. Never print the plist's environment to collect evidence.

The supervisor resolves the URL through `cortados_router/s1_endpoint.py`: explicit `CORTADOS_S1_URL`, named endpoint selection, endpoints default, then loopback. `CORTADOS_S1_TOKEN` supplies Bearer authentication for probes. The scorer itself reads the same token variable at startup (`s1/serve.py`); it does not read the training config. Its default plist is `~/Library/LaunchAgents/com.cortados.s1-scorer.plist` (override `CORTADOS_S1_SCORER_PLIST`). Router consumers have their own environment/endpoint configuration; changing training settings does not update them.

## Safe URL or token rotation (approved maintenance only)

1. Record the current job labels, configuration locations and rollback reference privately, never the token value in a log. Inventory every scorer consumer, including the supervisor, cycle config and provider.
2. Stop training with the supported command below. Confirm no cycle/trainer remains before changing settings. Keep scoring available unless the maintenance approval includes a scorer interruption.
3. Update the scorer and every consumer coherently through protected configuration. A single-token scorer has no overlapping-token grace period: token changes require a coordinated cutover and scorer restart. Supervisor environment changes require reloading its job, not merely editing `train-config.env`. Do not assume `kickstart` reloads an edited plist.
4. With separate approval for service operations, reload affected jobs, verify `/health` and authenticated `/latency` using the intended URL without printing credentials, then check the guard is reading timings. Never put a token in a URL, command argument, shell history, issue or evidence artifact.
5. Resume training only after the probes work. On failure leave training stopped and restore the coordinated protected configuration; do not disable authentication or the latency guard.

## Stop and resume

Run on the training host, in its active checkout (not this documentation task):

```sh
cd /path/to/CortadOS-Router/s1
/bin/bash nightly.sh --stop
```

`--stop` writes `data/nightly.stop`, continues paused processes before TERM, and stops the cycle and trainer. The supervisor observes the flag and exits successfully, so `KeepAlive: SuccessfulExit=false` does not relaunch it. The flag survives cycles and reboots. A bare TERM, logout, or `kickstart -k` is **not** a persistent stop and can be relaunched. Confirm the process tree and guard state, not just a successful shell exit.

To resume after approval, inspect and remove only that stop flag, then start the already-loaded job:

```sh
rm /path/to/CortadOS-Router/s1/data/nightly.stop
launchctl kickstart gui/$(id -u)/com.cortados.s1-continuous
```

These commands describe operations; none were executed for this docs update. Do not remove `no-promote`, `no-train-tonight` or sweep files as part of resume: they are different controls. A persisted latency day-stop also survives supervisor restart.

## Cutover from a legacy nohup loop

Do not run a nohup supervisor and launchd supervisor together. In an approved maintenance window: stop with `nightly.sh --stop`; identify the exact old supervisor and its startup mechanism, disable that mechanism, and confirm its process tree has exited. Avoid broad `pkill` patterns. Keep the stop flag present while privately rendering and validating the LaunchAgent template (absolute repo/training paths, WorkingDirectory `s1`, URL/token, log path, Background/Nice settings). Bootstrap the job only after the old loop is gone; it should exit while stopped. Then follow resume above and confirm exactly one supervisor/cycle tree. The cycle PID file alone does not prove the old supervisor is gone. Rollback must stop/unload the new job before restoring any old launcher. The historical old-port correction is not a current endpoint value; resolve the configured endpoint, never copy an old address from a log.

## Reading logs

`StandardOutPath`/`StandardErrorPath` in the template point to `__TRAIN__/s1-continuous.log`. Inspect the installed paths privately. The pipeline also maintains `s1/data/status.json`; the live view exposes `s1.guard`. Metadata evidence should omit addresses, tokens and request text.

- `stop flag ... present ... not relaunching` / `stop requested`: deliberate persistent stop; remove the flag only on approved resume.
- `ended 130 without a stop flag (external TERM)`: interruption, treated as failure, not an operator stop.
- `worked`: useful cycle; next cycle can start immediately. `idle`: default 900-second wait. `quota stop, cooling down`: quota cooldown, not a scorer outage. Nonzero failures back off exponentially, capped at four hours.
- Guard pause/resume messages: the cycle's process groups are paused while latency, busy/timeouts or other guard policy is unsafe; resume requires consecutive good readings. `guard_scorer_unreadable` means configuration/connectivity/auth must be investigated, not permission to bypass the guard.
- `stopped for the day ... next cycle at once, labelling only`: training held, not the whole supervisor stopped. `stopped at the night-window end`: the next cycle can label; training waits for its allowed window.
- Recovery/unresolved-group alerts mean a prior stopped process could not be confirmed continued. Investigate before declaring a healthy cutover.

Source anchors: `s1/overnight.py` (`main`, `run_continuous`, `Guard`), `s1/nightly.sh` (config import and `--stop`), `cortados_router/s1_endpoint.py`, `overnight.scorer_url` (base URL → `/score`), and the LaunchAgent template. This page does not change guard policy or live configuration.
