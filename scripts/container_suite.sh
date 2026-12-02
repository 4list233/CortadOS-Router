#!/usr/bin/env bash
# Run the complete stdlib suite in the pinned Linux task image.
# This is intentionally owner-run: a missing Docker daemon is a blocking error.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IMAGE="cortados-task"
MEMORY="1536m"
CPUS="1.5"
PIDS="512"
DOCKER_BIN="${CORTADOS_DOCKER_BIN:-docker}"

usage() {
  printf 'Usage: %s [--image IMAGE] [--memory MEMORY] [--cpus CPUS] [--pids-limit COUNT]\n' "$0" >&2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --image) [[ $# -ge 2 ]] || { usage; exit 2; }; IMAGE="$2"; shift 2 ;;
    --memory) [[ $# -ge 2 ]] || { usage; exit 2; }; MEMORY="$2"; shift 2 ;;
    --cpus) [[ $# -ge 2 ]] || { usage; exit 2; }; CPUS="$2"; shift 2 ;;
    --pids-limit) [[ $# -ge 2 ]] || { usage; exit 2; }; PIDS="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'Unknown argument: %s\n' "$1" >&2; usage; exit 2 ;;
  esac
done

[[ "$MEMORY" =~ ^[1-9][0-9]*[mMgG]$ ]] || { printf 'Invalid memory: %s\n' "$MEMORY" >&2; exit 2; }
[[ "$CPUS" =~ ^(0[.]([2-9][0-9]*)|[1-9][0-9]*([.][0-9]+)?)$ ]] || { printf 'Invalid cpus: %s\n' "$CPUS" >&2; exit 2; }
[[ "$PIDS" =~ ^[1-9][0-9]*$ ]] || { printf 'Invalid pids-limit: %s\n' "$PIDS" >&2; exit 2; }

if ! command -v "$DOCKER_BIN" >/dev/null 2>&1; then
  printf 'Docker is unavailable; Linux container suite is BLOCKED (install/enable Docker on the owner host).\n' >&2
  exit 127
fi

# Production images carry the stage-1 pins label. Non-production images are useful only for
# launcher tests and deliberately do not bypass this check for cortados-task.
if [[ "$IMAGE" == "cortados-task" ]]; then
  expected="$({ PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" python3 -B -c 'from cortados_router.container_images import expected_label; print(expected_label("cortados-task"))'; })" || {
    printf 'Pinned image contract unavailable: stage1 container_images is required.\n' >&2
    exit 1
  }
  actual="$($DOCKER_BIN image inspect --format '{{index .Config.Labels "cortados.pins"}}' "$IMAGE")" || {
    printf 'Unable to inspect pinned image: %s\n' "$IMAGE" >&2
    exit 1
  }
  [[ "$actual" == "$expected" ]] || {
    printf 'Image pins mismatch for %s; run the stage1 image verifier.\n' "$IMAGE" >&2
    exit 1
  }
fi

name="cortados-suite-$(date +%s)-$$-${RANDOM}"
# No inherited environment is passed. The only env entries are throwaway test state and
# the suite's existing vendor-probe safety switches. Repo and tmpfs paths are absolute.
args=(
  run --rm
  --name="$name"
  --network none
  --read-only
  --tmpfs /tmp:rw,noexec,nosuid,nodev,size=512m
  --cap-drop ALL
  --security-opt no-new-privileges
  --user 1000:1000
  --memory "$MEMORY"
  --memory-swap "$MEMORY"
  --cpus "$CPUS"
  --pids-limit "$PIDS"
  --mount "type=bind,src=$ROOT,dst=/workspace,readonly"
  --workdir /workspace
  --env PATH=/usr/bin:/bin
  --env HOME=/tmp/home
  --env CORTADOS_HOME=/tmp/cortados-home
  --env CORTADOS_TASKS_DIR=/tmp/cortados-tasks
  --env CORTADOS_SCARCITY_REFRESH=off
  --env CORTADOS_VENDOR_LANES_CONFIG=/nonexistent
  "$IMAGE" python3 -B -m unittest discover -s tests -t /workspace
)

set +e
"$DOCKER_BIN" "${args[@]}"
status=$?
set -e
if [[ $status -ne 0 ]]; then
  printf 'container suite failed (exit %s)\n' "$status" >&2
else
  printf 'container suite passed in %s\n' "$IMAGE"
fi
exit "$status"
