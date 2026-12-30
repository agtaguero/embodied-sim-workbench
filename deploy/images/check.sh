#!/usr/bin/env bash
# Run from a checkout, without exposing its Git metadata or private inputs.
set -euo pipefail
cd "$(dirname "$0")/../.."
target=${1:-readback}
case "$target" in
  dev|readback) ;;
  *) echo "usage: $0 [dev|readback] [command ...]" >&2; exit 2 ;;
esac
if (( $# )); then shift; fi
mounts=()
for path in apps contracts src workers tests tools deploy/images/roles.json; do
  mounts+=(--mount "type=bind,src=$PWD/$path,dst=/workspace/$path,readonly")
done
exec docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --user "$(id -u):$(id -g)" --cpus=4 --memory=8g \
  --tmpfs /tmp:rw,nosuid,nodev,size=2g "${mounts[@]}" "workbench-contracts:$target" "$@"
