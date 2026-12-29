#!/usr/bin/env bash
# Build for Linux amd64 from the locked tarballs, offline, in a disposable directory.
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${NPM_PACKAGES:?set the path to the selected npm tarballs}"
: "${WEB_DIST:?set a new output directory}"
test "$(docker image inspect localhost/workbench-node:b0479ca92bfd --format '{{.Id}}')" = sha256:b0479ca92bfd4c96a5ea3175c8cc2e1e9469702b3bd68c2cb7ddd8d2e21e90fa
mkdir "$WEB_DIST"
exec docker run --rm --network none --pull never --read-only --cap-drop ALL \
  --security-opt no-new-privileges --user "$(id -u):$(id -g)" --memory 2g --cpus=2 \
  --tmpfs /tmp:rw,exec,nosuid,nodev,size=1g -e HOME=/tmp -e NPM_CONFIG_UPDATE_NOTIFIER=false \
  --mount "type=bind,src=$PWD/apps/web,dst=/src,readonly" \
  --mount "type=bind,src=$(realpath "$NPM_PACKAGES"),dst=/tmp/packages,readonly" \
  --mount "type=bind,src=$(realpath "$WEB_DIST"),dst=/dist" \
  localhost/workbench-node:b0479ca92bfd sh -ec '
    mkdir /tmp/web
    cd /tmp/web
    cp /src/*.* .
    npm ci --offline --no-fund --ignore-scripts --no-audit
    npm run check
    npm run build
    cp -R dist/. /dist/
  '
