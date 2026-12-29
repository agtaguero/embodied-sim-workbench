#!/usr/bin/env bash
# Trusted, operator-owned launcher. No pull, no fetch and no implicit Docker socket.
set -euo pipefail
umask 077
: "${WB_BOOTSTRAP:?pinned offline bootstrap image}" "${WB_RECORDS:?site records directory}"
: "${WB_MAIN:?trusted local bare repository}" "${WB_SITE:?approved site configuration}"
: "${WB_OPTIONS:?operator-owned Docker run options}"
[[ "$WB_BOOTSTRAP" =~ ^[a-z0-9][a-z0-9.:_/-]*/[a-z0-9._/-]+@sha256:[a-f0-9]{64}$ ]]
[[ -d "$WB_RECORDS" && -d "$WB_MAIN" && -f "$WB_SITE" && ! -L "$WB_SITE" && -f "$WB_OPTIONS" ]]
# Bind the dedicated parent so atomic replacement of the approved policy is visible.
approval=$(realpath -e "$(dirname "$WB_SITE")")
name=$(basename "$WB_SITE")
[[ "$name" =~ ^[a-zA-Z0-9_.-]+$ && "$approval" != / ]]
common=(--rm --pull never --read-only --user "$(id -u):$(id -g)" --cap-drop ALL
        --security-opt no-new-privileges --entrypoint python)
image=$(docker run "${common[@]}" --network none \
  --mount "type=bind,src=$WB_RECORDS,dst=/records,readonly" \
  "$WB_BOOTSTRAP" -P -m tools.delivery.records /records)
mapfile -t options < "$WB_OPTIONS"
for opt in "${options[@]}"; do
  [[ "$opt" =~ ^--(mount|tmpfs|group-add|network|add-host|env|cpus|memory|pids-limit|ulimit)=.+$ ]] ||
    { echo 'expected one approved --option=value per line' >&2; exit 1; }
done
exec docker run "${options[@]}" "${common[@]}" \
  --mount "type=bind,src=$WB_MAIN,dst=/mirror,readonly" \
  --mount "type=bind,src=$approval,dst=/approval,readonly" \
  --mount "type=bind,src=$WB_RECORDS,dst=$WB_RECORDS" \
  -e "WB_TOOL_IMAGE=$image" -w /mirror "$image" -P -m tools.delivery "/approval/$name" auto
