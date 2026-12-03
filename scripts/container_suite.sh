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

[[ -n "$IMAGE" && "$IMAGE" != -* && "$IMAGE" != *[[:space:]]* ]] || { printf 'Invalid image: %s\n' "$IMAGE" >&2; exit 2; }
[[ "$MEMORY" =~ ^[1-9][0-9]*[mMgG]$ ]] || { printf 'Invalid memory: %s\n' "$MEMORY" >&2; exit 2; }
[[ "$CPUS" =~ ^(0[.]([2-9][0-9]*)|[1-9][0-9]*([.][0-9]+)?)$ ]] || { printf 'Invalid cpus: %s\n' "$CPUS" >&2; exit 2; }
[[ "$PIDS" =~ ^[1-9][0-9]*$ ]] || { printf 'Invalid pids-limit: %s\n' "$PIDS" >&2; exit 2; }

if ! command -v "$DOCKER_BIN" >/dev/null 2>&1; then
  printf 'Docker is unavailable; Linux container suite is BLOCKED (install/enable Docker on the owner host).\n' >&2
  exit 127
fi

# All tags, including --image overrides, must attest the canonical stage-1 pins.
# Isolated Python ignores the caller's cwd/PYTHONPATH; only this checkout supplies the API.
expected="$(python3 -I -B -c '
import sys
sys.path.insert(0, sys.argv[1])
from cortados_router.container_images import expected_label, load_table
if load_table()["images"]["cortados-task"]["base"]["digest"] == "pending-first-build":
    sys.exit("Base digest pending: build and verify stage1 first.")
print(expected_label("cortados-task"))
' "$ROOT")" || {
  printf 'Pinned image contract unavailable: a resolved stage1 container_images is required.\n' >&2
  exit 1
}
inspection="$("$DOCKER_BIN" image inspect --format '{{index .Config.Labels "cortados.pins"}} {{.Id}}' "$IMAGE")" || {
  printf 'Unable to inspect pinned image: %s\n' "$IMAGE" >&2
  exit 1
}
read -r actual image_id extra <<< "$inspection"
[[ "$actual" == "$expected" && -z "$extra" && "$image_id" =~ ^sha256:[a-f0-9]{64}$ ]] || {
  printf 'Image pins mismatch or invalid image ID for %s; run the stage1 image verifier.\n' "$IMAGE" >&2
  exit 1
}

name="cortados-suite-$(date +%s)-$$-${RANDOM}"
# No inherited environment is passed. The only env entries are throwaway test state and
# the suite's existing vendor-probe safety switches. Repo and tmpfs paths are absolute.
args=(
  run --rm --pull never
  --name="$name"
  --network none
  --read-only
  # Owner approval (Forest, 2026-12-03, issue #138 comment 7394443322): noexec is removed from this
  # one mount, the test-suite container's private /tmp, because the suite runs fake executables there.
  # It covers no other mount or container. exec is explicit: Docker's tmpfs default is noexec.
  --tmpfs /tmp:rw,exec,nosuid,nodev,size=512m,mode=1777
  --ipc=private
  --cap-drop ALL
  --security-opt no-new-privileges
  --user 1000:1000
  --memory "$MEMORY"
  --memory-swap "$MEMORY"
  --cpus "$CPUS"
  --pids-limit "$PIDS"
  --mount "type=bind,src=$ROOT,dst=/workspace,readonly"
  --workdir /workspace
  --env PATH=/opt/cortados/node/bin:/usr/bin:/bin
  --env TMPDIR=/tmp
  --env HOME=/tmp/home
  --env CORTADOS_HOME=/tmp/cortados-home
  --env CORTADOS_TASKS_DIR=/tmp/cortados-tasks
  --env CORTADOS_SCARCITY_REFRESH=off
  --env CORTADOS_VENDOR_LANES_CONFIG=/nonexistent
  --entrypoint /bin/sh
  "$image_id" -eu -c 'mkdir -p "$HOME" "$CORTADOS_HOME" "$CORTADOS_TASKS_DIR"; exec python3 -B -m unittest discover -s tests -t /workspace'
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
