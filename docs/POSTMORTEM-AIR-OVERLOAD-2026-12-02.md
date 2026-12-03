# Post-mortem: Air overload, 2026-12-02 (about 17:36–20:50 EST)

Status: findings and proposals only (Stack scout, task t20261202205806-9341885e). Nothing was killed, restarted or
configured. Investigated 20:58–21:30 EST on the Air (Mac14,2, 8 cores, 16 GB, macOS 26.6.2, up 24 days, no reboot).
Times are EST unless they end in Z. Labels: **[M]** measured or read directly, **[D]** deduced from measurements plus
code, **[I]** inference or estimate, not proven.

Code references are to `5603669`, the commit checked out in `~/cortados-router` and in this worktree. The provider
(pid 27369) started at 17:07:20 and did not restart during the incident.

## Summary

1. **macOS's memory killer did not send the kills.** Of 988 kernel kill records between 17:30 and 21:00, all are
   `idle-exit` of Apple daemons; none names claude, codex, python or node, and available memory never read below 6.3 GB
   in those records. [M] #103's "out of memory" explanation does not fit this incident.
2. **The kills most likely came from our own bridge.** The MCP shim fails closed: one failed `POST /bridge/call` makes
   it ask the provider to abort, and if that request fails too it SIGKILLs its claude CLI. One of the nine deaths
   (7ce77e28) is tied to that abort path by the log; a second (2a71fb2d) was not a provider `close()`. The other seven
   fit but are not individually proven. [D]
3. **Why a local POST would fail:** the provider listens with a backlog of 5 (observed). In a test on this machine a
   full backlog of 5 made new loopback connections fail after about 7 s. The shim tries once, with no retry. [M]+[I]
4. **The load came from suites multiplying.** The Stack stop gate runs a full suite with a 3600 s limit; under load
   a suite took 3531–4365 s. Every worker's gate therefore timed out and was started again, up to 3 attempts. [M]
5. **Two claims in the brief do not hold.** The two 26 h "orphan suites" are idle decoy processes from a #110 review
   harness, not suites. The peak load was higher than 50: 76 (1 min) at 18:37. [M]
6. **New:** `$TMPDIR` holds 1,144,755 entries, and 2 grounds-capture processes use about 1 core of 8 all the time. [M]

## 1. Timeline

Load is from `uptime` output in the children's own logs (`~/.config/cortados/tasks/*/stdout.log`); task counts are from
`~/.cortados/child-tasks.jsonl` (started minus finished on this host).

| Time | Load 1/5/15 min | Tasks running | What happened |
| --- | --- | --- | --- |
| 17:30 | – | 3 | Quiet. 17:30–18:00 S1 calls were already slow: 17:00 hour p50 8.5 s, p90 13.6 s, 50 degraded |
| 17:36–17:53 | 7.6 / 8.1 / 7.6 (17:43) | 9 → 14 at 17:50 | **Wave 1**, 18 starts: sub-orchestrators 173620-d6327ba6 (#138) and 173620-12b012da (#76), 174449-a2f1d108 (bug sweep), their workers, and direct workers |
| 18:03–18:10 | – | 17 → 21 | **Wave 2**, 5 starts: 180321-8375377b (docs + ops batch) and 4 workers |
| 18:13 on | – | 21–22 | Classifier timeouts begin (12 in 18:10–18:19, see §3) |
| 18:17:38 | – | 22 | First `-9` (conversation b2a517a6) |
| 18:31–18:42 | **76.1 / 64.1 / 46.7** (18:37); 33.5 / 47.8 / 44.0 (18:41) | 20–22 | **Wave 3**, 4 starts |
| 18:45–18:57 | 68.7 / 68.9 / 60.9 (18:55) | 23 (peak) | The other eight `-9` |
| 18:56:50 | – | 23 → 16 | 173620-12b012da dies of 2a71fb2d; its five workers are cancelled by design |
| 19:12–19:48 | 33 / 51 / 58 → 27 / 32 / 38 | 14–15 | Load falls slowly; stop gates time out and restart suites |
| 20:22 | 23.9 / 25.1 / 27.7 | 14 | |
| 20:38–20:53 | – | 14 → 5 | Ten tasks hit the 3 h cap (exit 143, 10803–10811 s) |
| 20:58 / 21:08 / 21:22 | 11.1 / 6.5 / 3.8 | 1–5 | This task starts; load clears |

The ten capped tasks: 173811-ca90b744, 173835-98a97f79, 173858-f1d194ca, 173859-d598d601, 174430-591d2b77,
174910-ddf92e68, 174945-5c29b95b, 175008-d8d9bb26, 175036-4fced81c, 175347-e3177015 (all `t20261202…`).

Two ids from the brief, t20261202173919-aa9317c1 and t20261202180320-e6b85cf7, have **no task directory on the Air**.
They probably ran on another host with their model traffic on the Air's provider [I]. Commit `ef5d319` on
`fix-110-concurrent-suite-kill-r2` (18:18:24) says the first "died on a backend exit", matching b2a517a6 at 18:17:38.

Memory, from the kernel's own records: available 6.3–6.9 GB and compressor 6.8–7.4 GB throughout 18:10–20:30 [M].
I could not reconstruct per-process counts at the peak; the brief's 49 claude, 74 codex and 14.8 GB RSS were not
re-measured. RSS summed over processes counts shared pages several times, so it is an upper bound.

## 2. Who sent SIGKILL

### The nine deaths (provider.out, all `the headless CLI exited with code -9`)

| Logged | Conversation | Blocks in its last `tool_use` | Seconds since it | Evidence beyond the exit |
| --- | --- | --- | --- | --- |
| 18:17:38 | b2a517a6 | 1 | 163 | – |
| 18:45:43 | 178478bd | 3 | 164 | task 183848-5239e287 (exit 1) |
| 18:46:25 | a7a966db | 5 | 95 | same second as the next |
| 18:46:25 | 981bd39a | 3 | 31 | 7 ms after a7a966db |
| 18:48:49 | 151d36ac | 2 | 155 | – |
| 18:52:27 | b0bfd049 | 1 | 30 | 4 ms before the next |
| 18:52:27 | a36f0715 | 3 | 25 | – |
| 18:56:33 | 2a71fb2d | 2 | 38 | **`backend exited; removed`** (18:56:30); killed task 173620-12b012da |
| 18:57:11 | 7ce77e28 | 1 | 44 | **abort reply to a dead shim**; killed task 180648-f1626af2 |

Nine deaths, not "at least 6". Earlier `-9` episodes in the same log: 3 on 2026-11-13, 5 on 2026-11-24.

### Candidates

**a. Jetsam: ruled out. [M]** `log show` worked without extra privileges (the user is in `admin`). Filter: kernel
messages with "memorystatus", "jetsam", "low swap" or "killing". 988 kills, every one `due to idle-exit`; the top name
is cfprefsd (91). No JetsamEvent report exists in `/Library/Logs/DiagnosticReports`.

**b. Provider timeouts and caps: no match. [M]** `write_line` (`bridge.py:134`) would log "did not read its input …
killed"; a turn timeout would log "produced nothing"; `tool_result_expired` needs 3 h and the provider had been up at
most 1 h 50. None appears for these conversations.

**c. Task runner cleanup: no match for the backends. [D]** `_stop_group` (`child_tasks.py:5319`) signals the child's
own process group. Backends are children of the provider, not of a runner. The 18:56:50 cancels come *after* 2a71fb2d.

**d. The shim's fail-closed path: best fit. [D]** `mcp_shim._forward`: any `URLError`/`OSError` on `POST /bridge/call`
→ `_abort` → if unconfirmed, `_terminate_owner` = `os.kill(os.getppid(), SIGKILL)` (`mcp_shim.py:125`). If the abort
*is* received, the provider drops the conversation and `BridgeSession.close()` closes stdin, waits 5 s, then
`proc.kill()` (`bridge.py:411`). Both end as `-9` with no reason logged.
  - *7ce77e28*: the only traceback of the night in which the reply `{"closed": True}` hit a broken pipe
    (`server.py:3030`) is written immediately before this conversation's failure. Only the shim sends that abort, and
    its fail-closed path (`_fail_closed`) waits for the reply, so the shim was in `_forward`. The traceback itself
    carries no conversation id, so the link is by adjacency.
  - *2a71fb2d*: `backend exited; removed` is logged only when the provider was not already closing the session, so
    the signal came from outside `close()`: the shim's direct kill, or some unknown sender.
  - *The other seven*: consistent with either branch. Nothing in the log separates them.

**Why would a loopback POST fail? [M]+[I]** `ProviderServer(ThreadingHTTPServer)` (`server.py:5099`) sets no
`request_queue_size`, so Python's default 5 applies; `netstat -Lan` shows `0/0/5` for 127.0.0.1:8432. `local_gate.py:479`
already sets 128. I opened 40 connections to a private listener with backlog 5 that did not accept: 5 connected and
**35 failed with `ETIMEDOUT` after about 7 s**. Two such failures (call, then abort) are about 14 s; every measured
gap above is at least 25 s. One starved accept thread would also explain pairs dying in the same second. The kernel's
listen-overflow counter cannot confirm it: `netstat -s -p tcp` prints 0 for everything without privileges.

**e. PID reuse (#110): possible, unproven.** The unpatched probe reaper SIGKILLs listed descendants 1.5 s after listing
them, without rechecking start times (`probe_reaper.py:186-189`). Pids moved from 22576 to 44653 in 139 s at 18:48, so
the pid space wraps in roughly 10 minutes. But reuse inside a 1.5 s window needs nearly a whole wrap. #110's own
two-lane harness reported no stray signal (commit e0b6d73: both lanes OK, 888 s).

**f. A kill typed by a session: none found here. [M]** The recorded commands of 31 session transcripts and 31 task logs
contain one kill, at 20:55:59 (`kill 98027`), after all the deaths. Commands sent over ssh from another machine would
not appear in these files.

### Contrary evidence and limits

- Deaths stop at 18:57 while load stayed at 33–58 until 19:12 and 27 at 19:48. Tasks fell from 23 to 16 at 18:57, so
  bridge traffic fell too, but that is correlation.
- The shim's stderr went to a scratch dir that `close()` deletes (`shutil.rmtree`), so direct proof is gone.
- **Cheapest proof next time:** have the shim write its reason (exception type, elapsed time) to the provider's log dir
  before it kills, and have `close()` log when it had to SIGKILL.

## 3. Why the classifier timed out

**Measured.** 166 tool calls were refused with "cortados is temporarily unavailable (timed out), so auto mode cannot
determine the safety of …": 124 Bash, 27 `cortados-route`, 6 SendMessage, 4 Monitor,
3 Write and 2 WebFetch, in 17 tasks.

| EST | 18:10s | 18:20s | 18:30s | 18:40s | 18:50s | 19:00s | 19:10s | 19:30s | 20:00s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Denials | 12 | 37 | 38 | 29 | 28 | 10 | 5 | 6 | 1 |

From the child's side a denied call took about 70–240 s (e.g. 18:26:55 → 18:28:05, 18:47:22 → 18:49:23,
19:32:53 → 19:36:55).

**Where the time went** (`routes` rows in router.db; turn time covers all turns, side queries included):

| Hour | Routes | S1 p50 / p90 (s) | S1 degraded | Turn p50 / p90 / max (s) |
| --- | --- | --- | --- | --- |
| 14 | 326 | 2.8 / 5.1 | 0 | 5.4 / 40.7 / 148 |
| 17 | 588 | 8.5 / 13.6 | 50 | 1.9 / 6.4 / 117 |
| 18 | 680 | 5.9 / 12.4 | 28 | 5.9 / 16.2 / **768** |
| 19 | 342 | 3.5 / 6.5 | 0 | 10.9 / **104** / 518 |
| 20 | 401 | 3.4 / 6.8 | 2 | 7.2 / 14.9 / 68 |

- **The provider did answer some after the client had left:** 60 `BrokenPipe` in `_child_side_query`
  (`server.py:4116`), 17:30–21:00. It buffers the whole answer before sending a byte, so a slow query gives the client
  nothing to hold on to.
- **Scoring every side query is an added cost.** Since `5603669` they go through S1 (`pin_demoted: claude-sonnet-5`
  lines), adding 6 s median and 12 s at p90 in the 18:00 hour. Alone that does not explain a timeout of a minute or
  more. S1 was also slow at 17:00–18:00, before any denial, so S1 was not sufficient.
- **The provider was one saturated Python process.** 161.0 CPU minutes in 231 wall minutes at 20:58 (0.70 core since
  17:07), then 26.2 more in the next 25.5 (1.03 cores, 20:58–21:22). One GIL bounds it near one core. The 18:00 hour
  was not sampled.
- **Much of its work was thrown away.** 3452 abandoned `/v1/cortados/live/session` replies (the pulse pane), 503
  Office tree, 341 `/resources`, and 535 connections reset before their request was read. `router.db` was locked 875
  times in the usage view. "node pc unreachable: TimeoutError" was logged 3607 times out of 13661 log lines in 18–20 h.

**Conclusion [D]:** mainly CPU starvation and queueing in the provider (load 34–76 on 8 cores, one GIL, backlog of 5),
made worse by the new S1 step and by poll traffic. Side-query lane failures were a minor part: "scored side-query lane
failed; trying Claude subscription" is logged 8 times between 17:51 and 20:35 (twice in 18:10–18:59), against 166
denials. The split between accept queue, GIL and S1
cannot be measured afterwards, because the provider records no per-stage timing for side queries.

## 4. Resources per kind of process

A 90 s sample at about 21:24, load about 4. CPU there is the mostly **idle** cost. RSS counts shared pages.

| Process | Count | RSS each | Cores each | Notes |
| --- | --- | --- | --- | --- |
| claude backend (`-p`, provider child) | 15 | 244 MB | 0.003 | 20 at 21:08, 235 MB each, largest 655 MB |
| claude child task (client CLI) | 3 | 375 MB | 0.24 | includes this task; one live task = 1 child + at least 1 backend |
| codex app-server | 30 | 103 MB | 0.001 | idle ones are kept: 30 → 3.1 GB |
| mcp_shim | 15 | 11 MB | 0 | one per claude backend |
| full suite (main process only) | 1 | 100 MB | 0.03 | its short-lived children are not counted |
| provider | 1 | 198–206 MB | 0.70–1.03 | lifetime / 20:58–21:22 averages |
| grounds-capture | 3 | 80 MB | **1.09 in total** | two at 10,418 and 8,038 CPU min over 24 days (0.30 and 0.23 core on average) |
| XprotectService | 1 | 46–50 MB | 0.09–0.49 | 269 CPU min in 32 h (0.14 average) |
| mds / mdworker | 7 | 54 MB | 0.54 in total | Spotlight |
| fileproviderd | 1 | 16 MB | 0.00 | 681 CPU min in 24 days (0.02); not a factor when sampled |

**Suite wall time** (`Ran N tests in …`):

| Run | Window | Tests | Wall | Result |
| --- | --- | --- | --- | --- |
| 0e17ce2 (historical, issue #103 comment) | – | 3588 | 1653 s | OK |
| 173835-98a97f79's output (run time unknown) | seen 17:42 | 5571 | 3816 s | – |
| 174429-bc55a181 | 17:56–19:07 | 5737 | 4251 s | OK |
| 174430-591d2b77 | 17:56–19:09 | 5742 | 4365 s | 2 failures |
| 183101-e54bb081 | 20:05–21:04 | 5739 | 3531 s | 1 failure |

- The suite's main process is mostly waiting: pid 79984 used 4.0 CPU min in 53 wall min; pid 88824 36 s in 18 min.
- I have **no clean uncontended run of today's 5.7k tests**; 1653 s is for 3588. Scaled by count, about 2640 s [I].
- macOS scanned the suites' throwaway executables: AppleSystemPolicy rejected `…/T/tmp…/fake-claude` repeatedly. The
  link from that to XprotectService's CPU is [I].
- The machine is fanless and one diagnostic (19:24) records `ThermalPressure -> 2`, so 8 cores overstates it.
- pid 71838 (a python) dirtied 8.6 GB of file-backed memory in 4640 s, 18:06–19:24 (macOS disk-writes report).

**`$TMPDIR`: 1,144,755 entries [M].** The directory itself is 36.6 MB, and two plain `ls` calls ran past 120 s. 918,271 are Python `tmpXXXXXXXX`; the
named prefixes are the test suite's (`cortados-provider-local-` 81,724, `-pin` 19,592, `-exclude` 13,272). The tests
call `mkdtemp(` 293 times, several with no cleanup (e.g. `tests/test_provider_local.py:192`,
`tests/test_provider_routing.py:208`). Cause of the slowness at the peak: unmeasured. Disk: 20 GB free of 228 (90 %).

## 5. Why so many suites ran

1. **No per-host limit.** #110 is about suites killing each other, not a limit. Some tasks waited on
   `/tmp/cortados-air-unittest.lock` or a `pgrep` loop, by convention only, and `pgrep` matched their own shells.
2. **The stop gate doubles and repeats them.** Each worker runs its own suite, then `stop_gate.py` runs another at
   Stop. Example: 175008-d8d9bb26, `step 'full_suite' timed out after 3600s` at 19:07 (attempt 1/3) and 20:07 (2/3),
   capped at 20:50. Same for 173858-f1d194ca (19:06, 20:14) and 175036-4fced81c (19:20, 20:22). Of the 13
   `acceptance.json` files from this wave, 12 are FAIL and 1 BLOCKED; not all are timeouts.
3. **A feedback loop [D].** More suites → longer suites (3531–4365 s) → past the 3600 s limit → retry. It cannot end
   while enough workers are at the gate. An `ok` at 4251 s would still have been a gate failure.
4. **Retries after tool timeouts.** 173859-d598d601 started the suite at 17:51 (600 s tool limit hit at 18:02), again at
   18:03 and again at 18:07. 175347-e3177015 hit the same 600 s limit at 18:26.
5. **Timed-out gate suites may linger [I].** `subprocess.run(shell=True, timeout=…)` (`stop_gate.py:504`) kills only
   the shell on timeout and starts no process group, so a suite below it can survive. Not caught in the act.
6. **Counts.** Listings in the task logs show 7 (17:55), 11 (17:57), 12 (18:26), 11 (19:21). These include shell
   wrappers and the two decoys, so the real number is lower. I could not re-derive 13.

**The two "orphans".** `ps` at 20:21 (in 183101-e54bb081's log) shows pids 2825 and 2826, ppid 1, age 1 d 1 h 33,
0.0 % CPU, command `/private/tmp/review-110-plant/tests/test_concurrent_suites.py --c…`. [M] That is #110's **canary**,
whose argv deliberately ends `-B -m unittest discover -s tests -t .`. They escaped because each lane uses
`start_new_session=True` and the planted copy has no parent check; the `-r2` branch adds one
(`while os.getppid() == parent`). They are gone at 21:15. They cost nothing, but any `pgrep 'unittest discover'` loop
waiting for zero would have waited for ever.

## 6. Sizing model

Estimates to start from, then measure. [I] unless a number is cited above.

    RAM_tasks = (RAM − OS_reserve − fixed) / per_task      per_task ≈ 0.375 child + 1.5 × 0.244 backends + 2 × 0.10 codex + 0.02 ≈ 0.95 GB
    CPU_tasks = (cores − fixed_cores) / c_task             c_task   ≈ 0.25 core while active
    suites    = max(1, floor((cores − fixed_cores) / 4))   and never above 1 where the provider or S1 runs
    tasks     = min(RAM_tasks, CPU_tasks) − 2 × suites

- `per_task`: one child, 1–2 backends and about 2 cached codex servers. The peak (49 claude, 74 codex, about 15 running
  tasks per the brief) is about 1.2 GB by RSS, so 0.95 is not conservative.
- `c_task` is one sample of a working child (0.24). The "2 tasks per suite" charge and "4 cores per suite" are guesses:
  no suite's children were measured.
- Memory was *not* the limit on 12-02 (§2a), CPU was; caps chosen on RAM alone would have missed this incident.

| Host | Fixed cost | RAM bound | CPU bound | Proposed: tasks / suites |
| --- | --- | --- | --- | --- |
| **Air** 8c / 16 GB | OS 4 GB, provider 0.2 GB, grounds 0.24 GB; 1.0 core provider, 1.1 grounds, 0.5 Spotlight | (16 − 4.5) / 0.95 = 12 | (8 − 2.6) / 0.25 = 21; about 10 at 4–5 sustained fanless cores | **8 / 1** (at most 6 tasks while a suite runs) |
| **Pro** M5 Max, 48 GB | OS 6, local model 15 + cache about 8 GB; owner's interactive use | (48 − 29) / 0.95 = 20 | not measured (core count not read) | **4 / 1**; branch default is 2 tasks: keep 2 until measured |
| **Studio** | S1 must stay within its latency budget (#116) | not limiting [I] | S1 first | **1 / 0** |
| **Windows PC**, 32 GB, RTX 3060, Linux containers | Windows + Docker about 8 GB | (32 − 8) / 0.95 = 25 | core count not known to me | **8 / 2**, suites in containers; best place for suites |

Where a backend runs is the provider's host, not the task's. A task moved to the Pro still leaves its backends on the
Air, so a task cap on other hosts does not protect the Air: cap **live backends** there too (start at about 20 claude
and 20 codex: 6.9 GB by the RSS above). `MAX_SESSIONS` is 128 today (`server.py:82`).

## 7. Fixes, ranked

| # | Fix | Issue | Why here |
| --- | --- | --- | --- |
| 1 | Set `request_queue_size = 128` on `ProviderServer`, as `local_gate.py:479` does | NEW | One line; removes the demonstrated failure mode |
| 2 | Shim: retry connect-stage failures with backoff (only before the request was sent, so no repeated effect) and before SIGKILL; keep the fail-closed rule | NEW | One failed connect should not end a paid conversation; changes a safety invariant, so needs review |
| 3 | Log the killer: shim reason in a kept file, `close()` logs its SIGKILL, per-conversation exit reason | NEW | Without it the next `-9` is guesswork again |
| 4 | One suite slot per host: a kernel lock (`flock`) with queue and owner, used by workers **and** the stop gate; waiting must not consume the gate's timeout | #110 (widen it; today it is about kills) | Cuts the multiplier |
| 5 | Stop gate: run the command in its own process group and kill the group on timeout; accept a recorded PASS for the same commit and tree instead of re-running; do not retry an unchanged timeout | NEW (cortados-stack) | Ends the feedback loop |
| 6 | Host task cap: ship the branch, with **Air = 8**, not `null` | `feat-host-toggle-cap` | Its doc leaves the Air uncapped for want of evidence; this is the evidence |
| 7 | Backend admission on the provider: cap live backends, shorten idle codex servers' life | #103 (retitle: CPU and queueing, not only memory) | Task caps do not count backends |
| 8 | Side queries: own small worker lane ahead of poll traffic, skip or bound S1 (about 3 s) with fallback, stage timings in `routes` | NEW (related #170) | 166 denials |
| 9 | Make polls cheap: longer pulse interval and shared cached body for `/live/session`; back off on an unreachable node `pc`; end the `database is locked` retries | NEW | 3452 abandoned replies |
| 10 | Merge the #110 reaper fix (start-time recheck, scoped kills, canary parent check) | #110, branch `fix-110-concurrent-suite-kill-r2` | Closes candidate (e); branch holds unfinished work |
| 11 | Test temp dirs: remove every `mkdtemp`; a suite-level temp root deleted at the end; one owner-approved cleanup of `$TMPDIR` | NEW (near #52) | 1.14 M entries |
| 12 | Backends on more than one host, suites on the PC in Linux containers | multi-host backends; #138 | Removes the single point |
| 13 | Find out why two grounds-capture processes use about 1 core | NEW | 12 % of the Air, permanently |
| 14 | Restart survival | #107 | Recovers conversations after a kill or restart; does not prevent them |

Order for a first day: 1, 3, 6 (small and reversible), then 4 and 5, then 2 after review.

## What was not checked

- Other hosts' logs (Pro, Studio, PC); ssh commands sent from them.
- CPU and memory per process at the peak: no samples were kept.
- Whether fix 1 alone stops the deaths. It needs a load test, not run here.
- Suite cost with its children, and an uncontended wall time of the current suite.
- The full-suite step of the Stack gate for this branch: not run by me; this branch changes one document.

## How it was checked

Read-only: `/usr/bin/log show` (17:30–21:00), `~/.cortados/provider.out`, `child-tasks.jsonl`, `router.db` (query-only), the
task dirs' `meta.json`, `stdout.log` and `cstack/state/acceptance.json`, `ps`, `netstat`, `sysctl`, `gh issue view`, and
the branches named above. Analysis scripts (not committed) are in `/tmp/pm-9341885e/`. `pgrep` and `uptime` figures are point readings. The one experiment was a private loopback listener on a
random port for about 10 s. No vendor CLI, no `scarcity.py`, no kills, restarts or config edits.
