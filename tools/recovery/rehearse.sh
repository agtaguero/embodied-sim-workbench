#!/usr/bin/env bash
# Only disposable services and newly created directories, never credentials or a database from a site.
set -euo pipefail
cd "$(dirname "$0")/../.."
umask 077
: "${RECOVERY_NVME:?}" "${RECOVERY_HDD:?}" "${NVME_UUID:?}" "${HDD_UUID:?}"
: "${WEED:?}" "${OPS_IMAGE:?use the approved sha256 configuration digest}" "${OCI_UV:?}" "${OCI_NODE:?}"
test "$(findmnt -no UUID -T "$RECOVERY_NVME")" = "$NVME_UUID"
test "$(findmnt -no UUID -T "$RECOVERY_HDD")" = "$HDD_UUID"
test "$NVME_UUID" != "$HDD_UUID"
test "$(docker image inspect "$OPS_IMAGE" --format '{{.Id}}')" = "$OPS_IMAGE"
pg=sha256:76500a7555b1f245546af93974bb208366013cf537fa3038f0bdd493efe0c612
python=sha256:cf2dad23925ed51a00735f57606b2998aedf4705a1634cb9ae1053b5c145d5ba
docker image inspect "$pg" "$python" workbench-contracts:readback >/dev/null
echo "9ba1eab118374fed1fd39ba864c4bad315f8496c9ff562b359248d35f004b662  $WEED" | sha256sum --check -
test -f "$OCI_UV/index.json" && test -f "$OCI_NODE/index.json" || exit 2
nvme=$(mktemp -d "$RECOVERY_NVME/wb-recovery-XXXXXXXX")
hdd=$(mktemp -d "$RECOVERY_HDD/wb-recovery-XXXXXXXX")
run="wb-recovery-$(openssl rand -hex 8)"
network=
ids=()
stop_services() {
    if ((${#ids[@]})); then
        docker stop --time 45 "${ids[@]}" >/dev/null || return 1
        ids=()
    fi
    if [[ -n "$network" ]]; then
        docker network rm "$network" >/dev/null || return 1
        network=
    fi
}
cleanup() {
    local status=$?
    stop_services || status=1
    if ((status==0)); then
        rm -rf -- "$nvme" "$hdd"
    else
        echo "Preserved isolated test directories $nvme and $hdd" >&2
    fi
    exit "$status"
}
trap cleanup EXIT
mkdir "$nvme/fixtures" "$nvme/run" "$hdd/run"
deploy/images/check.sh readback sh -ec 'cd tests && python -m integration.scenario >&2 && cat /tmp/prefixes.zip' > "$nvme/fixtures/prefixes.zip"
network=$(docker network create --internal "$run")
test "$(docker network inspect "$network" --format '{{.Internal}}')" = true
uid=$(id -u)
gid=$(id -g)
common=(--pull never --rm --read-only --user "$uid:$gid" --cap-drop ALL --security-opt no-new-privileges
    --tmpfs /tmp:rw,nosuid,nodev,size=1g)
services=("${common[@]}" --network "$network")
# Each test gets a fresh pair of buckets (up to seven volumes each).
# Leave two extra pairs for isolated retries and multipart growth.
volume_limit=$(python3 -IB -c 'import runpy; print(14 * (len(runpy.run_path("tools/recovery/rehearsal.py")["CASES"]) + 2))')
for side in "" 2; do
    mkdir "$nvme/db$side" "$hdd/sea$side"
    openssl rand -hex 32 >"$nvme/fixtures/password$side"
    printf '{"accessKey":"%s","secretKey":"%s"}' "$(openssl rand -hex 10)" "$(openssl rand -hex 20)" >"$nvme/fixtures/bootstrap$side.json"
    printf '{"identities":[{"name":"fixture","credentials":[%s],"actions":["Admin","List","Read","Write"]}]}' \
        "$(cat "$nvme/fixtures/bootstrap$side.json")" >"$nvme/s3$side.json"
    ids+=("$(docker run -d "${services[@]}" --cpus=0.5 --memory=1g --name "$run-db$side" \
        --network-alias "db$side" -e POSTGRES_PASSWORD_FILE=/password -e POSTGRES_USER=postgres \
        --mount "type=bind,src=$nvme/db$side,dst=/var/lib/postgresql/data" \
        --tmpfs "/var/run/postgresql:rw,uid=$uid,gid=$gid,mode=0700" \
        --mount "type=bind,src=$nvme/fixtures/password$side,dst=/password,readonly" "$pg")")
    ids+=("$(docker run -d "${services[@]}" --cpus=0.8 --memory=2g --name "$run-sea$side" \
        --network-alias "sea$side" -e HOME=/tmp -e GOMAXPROCS=1 --workdir /data \
        --mount "type=bind,src=$hdd/sea$side,dst=/data" \
        --mount "type=bind,src=$WEED,dst=/weed,readonly" \
        --mount "type=bind,src=$nvme/s3$side.json,dst=/s3.json,readonly" \
        "$python" /weed server -dir=/data -ip="sea$side" -ip.bind=0.0.0.0 -s3 -s3.config=/s3.json \
        -s3.iam=false -master.volumeSizeLimitMB=32 -volume.max="$volume_limit")")
done
mounts=()
for dir in apps workers contracts src tests tools; do
    mounts+=(--mount "type=bind,src=$PWD/$dir,dst=/workspace/$dir,readonly")
done
docker run "${services[@]}" --cpus=2 --memory=4g --name "$run-test" --workdir /workspace \
    "${mounts[@]}" --mount "type=bind,src=$nvme/run,dst=/nvme" --mount "type=bind,src=$hdd/run,dst=/hdd" \
    --mount "type=bind,src=$nvme/fixtures,dst=/fixtures,readonly" \
    --mount "type=bind,src=$OCI_UV,dst=/oci/uv,readonly" --mount "type=bind,src=$OCI_NODE,dst=/oci/node,readonly" \
    -e PYTHONPATH=/workspace:/workspace/src -e WB_RECOVERY_LAB=1 "$OPS_IMAGE" \
    python -m pytest -p no:cacheprovider -q -rP -o junit_logging=system-out \
    --junitxml=/nvme/results.xml tests/integration/requests/recovery.py
du -sh "$nvme" "$hdd"
stop_services
sets=("$nvme"/run/*/readback)
test "${#sets[@]}" = 1
docker run "${common[@]}" --network none --cpus=4 --memory=8g --name "$run-read" \
    "${mounts[@]}" --mount "type=bind,src=${sets[0]},dst=/readback,readonly" \
    workbench-contracts:readback sh -ec 'cd tests && python -m integration.recovery_readback' | tee "$nvme/readback.log"
if [[ -n "${RECOVERY_REPORT:-}" ]]; then
    python3 tools/recovery/rehearsal.py "$nvme/run/results.xml" "$nvme/readback.log" \
        "$RECOVERY_REPORT" "$(du -s -B1 "$nvme" | cut -f1)" "$(du -s -B1 "$hdd" | cut -f1)"
fi
