#!/usr/bin/env bash
# Disposable, internal-only integration services. Never point the suite at a site.
set -euo pipefail
cd "$(dirname "$0")/../.."
weed=$(realpath "${WEED:?set WEED to the SeaweedFS 4.59 linux-amd64 executable}")
echo "9ba1eab118374fed1fd39ba864c4bad315f8496c9ff562b359248d35f004b662  $weed" | sha256sum --check -
pg=localhost/workbench-postgres:76500a7555b1
test "$(docker image inspect "$pg" --format '{{.Id}}')" = sha256:76500a7555b1f245546af93974bb208366013cf537fa3038f0bdd493efe0c612
test "$(docker image inspect localhost/workbench-python:cf2dad23925e --format '{{.Id}}')" = sha256:cf2dad23925ed51a00735f57606b2998aedf4705a1634cb9ae1053b5c145d5ba
umask 077
tmp=$(mktemp -d)
services=()
network=
cleanup() {
  local status=$?
  if (( ${#services[@]} )); then docker stop --time 40 "${services[@]}" >/dev/null || status=1; fi
  if [[ -n "$network" ]]; then docker network rm "$network" >/dev/null || status=1; fi
  rm -f "$tmp/password" "$tmp/s3.json" "$tmp/prefixes.zip"
  rmdir "$tmp"
  exit "$status"
}
trap cleanup EXIT
deploy/images/check.sh readback sh -c 'cd tests && python -m integration.scenario >&2 && cat /tmp/prefixes.zip' > "$tmp/prefixes.zip"
openssl rand -hex 32 > "$tmp/password"
# The parent directory is private. The isolated PostgreSQL UID reads a single file mount.
chmod 0444 "$tmp/password"
identity() {
  printf '{"name":"%s","credentials":[{"accessKey":"%s","secretKey":"%s"}],"actions":[%s]}' \
    "$1" "$(openssl rand -hex 10)" "$(openssl rand -hex 20)" "$2"
}
{
  printf '{"identities":['
  identity bootstrap '"Admin","List","Read","Write"'
  printf ','
  identity uploader '"Write:stage"'
  printf ','
  identity publisher '"List:stage","Read:stage","List:final","Read:final","Write:final"'
  printf ']}'
} > "$tmp/s3.json"
network=$(docker network create --internal "wb-requests-$(openssl rand -hex 8)")
test "$(docker network inspect "$network" --format '{{.Internal}}')" = true
uid=$(id -u)
gid=$(id -g)
common=(--rm --pull never --network "$network" --read-only --cap-drop ALL --cpus=3
        --security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,size=1g)
services+=("$(docker run -d "${common[@]}" --network-alias db --user postgres --memory=1g \
  --tmpfs /var/lib/postgresql/data:rw,uid=999,gid=999,mode=0700,size=512m \
  --tmpfs /var/run/postgresql:rw,uid=999,gid=999,mode=0700 \
  --mount "type=bind,src=$tmp/password,dst=/password,readonly" \
  -e POSTGRES_PASSWORD_FILE=/password "$pg")")
services+=("$(docker run -d "${common[@]}" --network-alias sea --user "$uid:$gid" --memory=4g \
  --tmpfs "/data:rw,uid=$uid,gid=$gid,size=2g" -w /data -e HOME=/tmp \
  --mount "type=bind,src=$weed,dst=/weed,readonly" \
  --mount "type=bind,src=$tmp/s3.json,dst=/s3.json,readonly" \
  localhost/workbench-python:cf2dad23925e /weed server -dir=/data -ip=sea -ip.bind=0.0.0.0 \
  -s3 -s3.config=/s3.json -s3.iam=false -master.volumeSizeLimitMB=128 -volume.max=45)")
mounts=()
for directory in apps contracts src workers tests tools; do
  mounts+=(--mount "type=bind,src=$PWD/$directory,dst=/workspace/$directory,readonly")
done
if (( $# == 0 )); then set -- tests/integration/requests; fi
docker run "${common[@]}" --memory=3g --user "$uid:$gid" "${mounts[@]}" \
  --mount "type=bind,src=$tmp,dst=/fixtures,readonly" workbench-contracts:requests \
  python -m pytest -p no:cacheprovider "$@"
