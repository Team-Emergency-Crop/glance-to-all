#!/usr/bin/env bash
set -euo pipefail
INFRA_DIR=$(cd "$(dirname "$0")" && pwd)
if [[ -f "$INFRA_DIR/server.env" ]]; then source "$INFRA_DIR/server.env"; fi
cd "${APP_DIR:-$INFRA_DIR/..}"

if [[ "${1:-}" == --check ]]; then
  echo "SSH connected: $(hostname) / $(id -un)"
  git rev-parse HEAD
  docker compose version
  if ! docker info --format '{{.ServerVersion}}'; then
    echo 'Docker access is pending; SSH connectivity is confirmed.'
  fi
  echo 'No deployment was performed.'
  exit 0
fi

sha=${1:?Commit SHA is required}
[[ "$sha" =~ ^[0-9a-f]{40}$ ]]
docker info >/dev/null
mkdir -p .runtime
exec 9> .runtime/deploy.lock
flock -n 9 || { echo 'Another deployment is running.' >&2; exit 1; }
test -z "$(git status --porcelain)"
bundle=$(mktemp)
trap 'rm -f "$bundle"' EXIT
cat > "$bundle"
git fetch "$bundle" HEAD
test "$(git rev-parse FETCH_HEAD)" = "$sha"
git switch --detach "$sha"
bash "$INFRA_DIR/deploy.sh"
