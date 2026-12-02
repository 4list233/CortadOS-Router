#!/usr/bin/env bash
# Offline until explicitly invoked by an owner with Docker installed.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
action="${1:-}"
image="${2:-cortados-task}"
if [[ $# -gt 2 || "$image" != cortados-task || ( "$action" != build && "$action" != verify ) ]]; then
  printf 'Usage: %s build|verify [cortados-task]\n' "$0" >&2
  exit 2
fi
if ! command -v docker >/dev/null 2>&1; then
  printf 'Docker is missing. Owner setup: docs/runbooks/CONTAINER-HOST-SETUP.md\n' >&2
  exit 1
fi
base="$(python3 -B -c 'from cortados_router.container_images import load_table; print(load_table()["images"]["cortados-task"]["base"]["image"])')"
digest="$(python3 -B -c 'from cortados_router.container_images import load_table; print(load_table()["images"]["cortados-task"]["base"]["digest"])')"
if [[ "$action" == build && "$digest" == pending-first-build ]]; then
  docker pull "$base"
  resolved="$(docker image inspect --format '{{index .RepoDigests 0}}' "$base")"
  digest="${resolved##*@}"
  # Record the first registry digest BEFORE computing the label; review the table diff.
  python3 -B -c 'import json,re,sys; from cortados_router.container_images import TABLE_PATH,load_table; t=load_table(); d=sys.argv[1]; assert re.fullmatch(r"sha256:[0-9a-f]{64}",d), "missing registry digest"; t["images"]["cortados-task"]["base"]["digest"]=d; TABLE_PATH.write_text(json.dumps(t,indent=2)+"\n")' "$digest"
  printf 'Recorded first-build base digest in tables/container-images.json; review and commit it.\n' >&2
fi
label="$(python3 -B -c 'import sys; from cortados_router.container_images import expected_label; print(expected_label(sys.argv[1]))' "$image")"
if [[ "$action" == verify ]]; then
  [[ "$digest" != pending-first-build ]] || { printf 'Base digest pending: build first.\n' >&2; exit 1; }
  actual="$(docker image inspect --format '{{index .Config.Labels "cortados.pins"}}' "$image")"
  [[ "$actual" == "$label" ]] || { printf 'Image pins mismatch: rebuild %s.\n' "$image" >&2; exit 1; }
  printf '%s verified: cortados.pins=%s\n' "$image" "$label"
  exit 0
fi
args=()
while IFS= read -r line; do args+=(--build-arg "$line"); done < <(
  python3 -B -c 'from cortados_router.container_images import load_table
e=load_table()["images"]["cortados-task"]
for k,v in {"BASE":e["base"]["image"]+"@"+e["base"]["digest"],
"PACKAGES":" ".join(k+"="+v for k,v in e["packages"].items()),
"NODE_VERSION":e["node"]["version"],"NODE_ARM64_SHA256":e["node"]["sha256"]["arm64"],
"NODE_AMD64_SHA256":e["node"]["sha256"]["amd64"],"CLAUDE_VERSION":e["claude"]["apt_version"],
"CLAUDE_APT_URL":e["claude"]["apt_url"],"CLAUDE_KEY_FINGERPRINT":e["claude"]["fingerprint"]}.items(): print(k+"="+v)'
)
[[ ${#args[@]} -eq 16 ]] || { printf 'Cannot load build pins.\n' >&2; exit 1; }
docker build "${args[@]}" --label "cortados.pins=$label" -t "$image" -f integrations/container/Dockerfile integrations/container
"$0" verify "$image"
