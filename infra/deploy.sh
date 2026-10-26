#!/usr/bin/env bash
# Run from a checkout of the desired commit; remote checkout/SSH is added later.
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ -n "$(git status --porcelain)" ]]; then
  echo "Commit or stash checkout changes before deploying." >&2
  exit 1
fi

# The CLI flag also handles Compose versions that ignore build.provenance=false.
docker compose build --provenance=false
docker compose up -d --wait --wait-timeout 120
docker compose exec -T \
  -e SMOKE_BASE_URL="${SMOKE_BASE_URL:-http://web}" \
  -e SMOKE_CHECK_WEB=1 \
  core python /app/scripts/smoke.py

mkdir -p .runtime
git rev-parse HEAD > .runtime/last-successful-deploy
echo "Compose deployment and transport smoke passed."
