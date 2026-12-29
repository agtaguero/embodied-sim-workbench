#!/usr/bin/env bash
# Bootstrap from the approved, locally staged media. Never replace an installed image.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
revision="${1:?expected full, trusted source commit}"
tag="${2:?expected a fresh localhost repository and tag}"
[[ "$revision" =~ ^[a-f0-9]{40}$ && "$(git rev-parse "$revision^{commit}")" == "$revision" ]]
[[ "$tag" =~ ^localhost/[a-z0-9._/-]+:[a-zA-Z0-9._-]+$ ]]
if docker image inspect "$tag" >/dev/null 2>&1; then
  echo "existing image $tag" >&2
  exit 1
fi
python_image=localhost/workbench-python:cf2dad23925e
pg_image=localhost/workbench-postgres:76500a7555b1
test "$(docker image inspect "$python_image" --format '{{.Id}}')" = sha256:cf2dad23925ed51a00735f57606b2998aedf4705a1634cb9ae1053b5c145d5ba
test "$(docker image inspect "$pg_image" --format '{{.Id}}')" = sha256:76500a7555b1f245546af93974bb208366013cf537fa3038f0bdd493efe0c612
export WHEELS REQUEST_WHEELS OPERATIONS_PACKAGES
WHEELS=$(realpath -e "${WHEELS:?expected developer wheels}")
REQUEST_WHEELS=$(realpath -e "${REQUEST_WHEELS:?expected API wheels}")
OPERATIONS_PACKAGES=$(realpath -e "${OPERATIONS_PACKAGES:?expected approved tool packages}")
work=$(mktemp -d "${TMPDIR:-/tmp}/wb-operations.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
export OPERATIONS_SOURCE="$work/source"
mkdir "$OPERATIONS_SOURCE"
git archive "$revision" -- contracts src tools deploy/images | tar -xC "$OPERATIONS_SOURCE"
cd "$OPERATIONS_SOURCE"
if [[ -n "$(find . ! -type d ! -type f -print -quit)" ]]; then
  echo "unexpected source file type" >&2
  exit 1
fi
(cd "$OPERATIONS_PACKAGES" && sha256sum -c "$OPERATIONS_SOURCE/deploy/images/operations.sha256")
docker buildx bake -f deploy/images/docker-bake.hcl --load --no-cache --progress=plain \
  --set "*.contexts.pythonbase=docker-image://$python_image" --set "operations.tags=$tag" \
  --allow="fs.read=$WHEELS" --allow="fs.read=$REQUEST_WHEELS" \
  --allow="fs.read=$OPERATIONS_PACKAGES" operations
docker image inspect "$tag" --format '{{.Id}}'
