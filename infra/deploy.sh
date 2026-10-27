#!/usr/bin/env bash
# Build and verify a clean application checkout, locally or through CD.
set -euo pipefail
INFRA_DIR=$(cd "$(dirname "$0")" && pwd)
if [[ -f "$INFRA_DIR/server.env" ]]; then source "$INFRA_DIR/server.env"; fi
cd "${APP_DIR:-$INFRA_DIR/..}"

if [[ -n "$(git status --porcelain)" ]]; then
  echo "Commit or stash checkout changes before deploying." >&2
  exit 1
fi

# The CLI flag also handles Compose versions that ignore build.provenance=false.
docker compose build --provenance=false
docker compose up -d --wait --wait-timeout 120
docker compose exec -T \
  -e SMOKE_BASE_URL="${SMOKE_BASE_URL:-${PUBLIC_URL:-http://web}}" \
  -e SMOKE_CHECK_WEB=1 \
  core python /app/scripts/smoke.py

mkdir -p .runtime
git rev-parse HEAD > .runtime/last-successful-deploy
echo "Compose deployment and transport smoke passed."
