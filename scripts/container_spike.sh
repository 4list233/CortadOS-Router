#!/usr/bin/env bash
# Manual, synthetic spike only; no credentials, provider calls or proxy.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if ! command -v docker >/dev/null 2>&1; then
  printf 'Docker is missing. See docs/runbooks/CONTAINER-HOST-SETUP.md (owner action).\n' >&2
  exit 1
fi
report="${1:-$(mktemp /tmp/cortados-spike-results.XXXXXX)}"
[[ $# -le 1 ]] || { printf 'Usage: %s [results-file]\n' "$0" >&2; exit 2; }
# Never overwrite an existing report.
if [[ -e "$report" && -s "$report" ]]; then printf 'Report already exists: %s\n' "$report" >&2; exit 2; fi
exec > >(tee "$report") 2>&1
tasks_root="${CORTADOS_SPIKE_TASKS_ROOT:-$HOME/CortadOS}"
mkdir -p "$tasks_root/active"
scratch="$(mktemp -d "$tasks_root/active/container-spike.XXXXXX")"
task="$scratch/task"
workspace="$scratch/workspace"
mkdir "$task" "$workspace"
# Synthetic mounts only: permit image uid 1000 even when macOS owner uid is 501.
chmod 0777 "$task" "$workspace"
# Unique per invocation (mktemp suffix + pid): cleanup removes only what carries it.
run_id="${scratch##*.}-$$"
run_label="cortados.spike.run=$run_id"
name="cortados-spike-$run_id"
network="$name"
cleanup() {
  status=$?
  trap - EXIT
  fail() { printf 'cleanup: %s\n' "$1" >&2; [[ "$status" -ne 0 ]] || status=1; }
  # A failed process substitution is invisible to set -e: capture status explicitly.
  if ! ids="$(docker ps -aq --filter "label=$run_label")"; then
    ids=""; fail "container enumeration failed"
  fi
  while IFS= read -r id; do
    [[ -n "$id" ]] || continue
    docker rm -f "$id" >/dev/null 2>&1 || fail "container removal failed: $id"
  done <<< "$ids"
  if ! ids="$(docker network ls -q --filter "label=$run_label")"; then
    ids=""; fail "network enumeration failed"
  fi
  while IFS= read -r id; do
    [[ -n "$id" ]] || continue
    docker network rm "$id" >/dev/null 2>&1 || fail "network removal failed: $id"
  done <<< "$ids"
  # Any spike container still here (this run's or another's) is reported and fails
  # the spike. Another run's container is never removed.
  printf '\ncleanup remaining spike containers (any run; must be empty):\n'
  docker ps -a --filter label=cortados.spike=1 || fail "final listing failed"
  if ! ids="$(docker ps -aq --filter label=cortados.spike=1)"; then
    fail "could not confirm zero remaining spike containers"
  elif [[ -n "$ids" ]]; then
    fail "spike containers remain (left in place)"
  fi
  printf 'spike_exit=%s; synthetic artifacts retained at %s\n' "$status" "$scratch"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
printf 'Container stage 1 spike — %s\n' "$(date -u)"
docker version
"$ROOT/scripts/container_image.sh" verify cortados-task
docker image inspect --format 'id={{.Id}} digests={{json .RepoDigests}}' cortados-task
docker network create --internal --label cortados.spike=1 --label "$run_label" "$network"
# This sentinel must NOT be visible: its parent is deliberately not mounted.
printf 'host-only\n' > "$scratch/not-mounted"
# Wall clock: Python 3.9 on macOS starts its monotonic clock per process, so that cannot
# be compared across processes. A negative reading fails.
start="$(python3 -c 'import time; print(time.time())')"
docker run -d --name "$name" --label cortados.spike=1 --label "$run_label" \
  --network "$network" --read-only --cap-drop ALL --security-opt no-new-privileges \
  --pids-limit 128 --memory 768m --cpus 1 --user 1000:1000 --tmpfs /tmp:rw,nosuid,nodev \
  --mount "type=bind,src=$task,dst=$task" \
  --mount "type=bind,src=$workspace,dst=$workspace" \
  -e TASK="$task" -e WORKSPACE="$workspace" -e HIDDEN="$scratch/not-mounted" \
  cortados-task bash -c '
    set -eu
    printf "fake-child stdout\n"
    printf "owned\n" > "$WORKSPACE/owned"
    test -d "$TASK" && test -d "$WORKSPACE" && test ! -e "$HIDDEN"
    test ! -e /Users/4list/.ssh && test ! -e /var/run/docker.sock
    printf "mount-check=PASS\n"
    id
    grep " /tmp " /proc/mounts
    # network-check begin
    # By name and by address, so a DNS failure alone proves nothing. Only 6 (resolve),
    # 7 (connect) and 28 (timeout) mean blocked; e.g. a missing curl (127) fails.
    for url in https://example.com https://1.1.1.1; do
      rc=0
      curl -sS -o /dev/null -m 5 --connect-timeout 5 "$url" || rc=$?
      printf "network %s curl-exit=%s\n" "$url" "$rc"
      case "$rc" in
        6|7|28) ;;
        *) printf "network-check=FAIL\n"; exit 1 ;;
      esac
    done
    printf "network-check=PASS\n"
    # network-check end
    setsid env -i nohup sleep 100000 >/tmp/orphan.log 2>&1 &
    printf "%s\n" "$!" > "$TASK/orphan.pid"
    printf "orphan-started\n"
    touch "$TASK/ready"
    exec sleep 100001
  '
python3 -c 'import sys,time; elapsed=time.time()-float(sys.argv[1]); print("boot_seconds="+str(elapsed)); assert 0 < elapsed < 5, "boot time invalid or over the PRD 5-second budget"' "$start"
# Readiness bounded at 15 seconds; boot budget is separately <5 seconds.
for ((i=0; i<150; i++)); do
  [[ ! -f "$task/ready" ]] || break
  sleep 0.1
done
docker logs "$name" | tee "$scratch/stdout.txt"
test -f "$task/ready"
python3 -c 'import sys,time; elapsed=time.time()-float(sys.argv[1]); print("ready_seconds="+str(elapsed)); print("Includes both network checks (up to 5s each); boot measured separately from StartedAt below.")' "$start"
docker inspect --format 'created={{.Created}} started={{.State.StartedAt}}' "$name"
docker inspect --format '{{json .Mounts}}' "$name" | tee "$scratch/mounts.json"
python3 -c 'import json,sys; m=json.load(open(sys.argv[1])); assert {x["Source"] for x in m if x["Type"]=="bind"}==set(sys.argv[2:]); print("named-bind-mounts=PASS")' "$scratch/mounts.json" "$task" "$workspace"
python3 -c 'import os,sys; s=os.stat(sys.argv[1]); print("mount_file_uid="+str(s.st_uid)+" gid="+str(s.st_gid)); assert s.st_uid==os.getuid(), "virtiofs ownership mismatch"' "$workspace/owned"
# cgroup peak is authoritative; stats is a single instantaneous RSS-like sample.
docker stats --no-stream "$name"
docker exec "$name" sh -c 'cat /sys/fs/cgroup/memory.peak'
docker exec "$name" python3 -c 'import pathlib,sys; pid=pathlib.Path(sys.argv[1]).read_text().strip(); command=(pathlib.Path("/proc")/pid/"cmdline").read_bytes().replace(bytes([0]), b" ").strip(); assert command == b"sleep 100000", "orphan was not running"; print("detached-orphan-alive=PASS")' "$task/orphan.pid"
docker network inspect --format '{{.Internal}}' "$network" | python3 -c 'import sys; assert sys.stdin.read().strip()=="true"; print("internal-network=PASS")'
docker kill "$name"
# macOS ps cannot see processes inside the VM: the stopped container (pid 0, SIGKILL)
# is the evidence that its pid namespace, orphan included, is gone.
state="$(docker inspect --format '{{.State.Running}} {{.State.Pid}} {{.State.ExitCode}}' "$name")"
printf 'state after kill (running pid exit): %s\n' "$state"
test "$state" = "false 0 137"
printf 'killed-state=PASS\n'
docker rm "$name"
printf 'Host ORPHAN scan (must be empty):\n'
# Never saved to disk: host command lines may hold private arguments.
ps -ax -o pid=,command= | python3 -c 'import re,sys; s=sys.stdin.read(); assert s.strip(), "empty process list"; matches=[x for x in s.splitlines() if re.search(r"(?:^|[ /])sleep 100000\s*$",x)]; print("\n".join(matches)); assert not matches, "orphan sleep found on host"'
printf 'All remaining containers (empty required on dedicated spike host):\n'
docker ps -a
remaining="$(docker ps -aq)"
test -z "$remaining"
printf 'ORPHAN=PASS\n'
printf 'Results file: %s\n' "$report"
