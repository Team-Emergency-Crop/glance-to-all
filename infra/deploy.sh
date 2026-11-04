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

# CD sends allowlisted application settings over SSH stdin.
if [[ "${DEPLOY_ENV_B64+x}" == x ]]; then
  python3 "$INFRA_DIR/write-core-env.py"
  unset DEPLOY_ENV_B64
elif [[ "${GEMINI_API_KEYS+x}" == x ]]; then
  python3 "$INFRA_DIR/write-core-env.py" apps/core/.env
  unset GEMINI_API_KEYS
fi

# The training operator only changes ~/deploy-models/vision/{detection,embedding}.
# A restricted local SSH key runs the snapshot as the source owner, following links
# without granting gta_deploy access to all training data.
if [[ -n "${VISION_MODELS_PUBLISH_TARGET:-}" && "${VISION_MODELS_SKIP_SYNC:-0}" != 1 ]]; then
  VISION_MODELS_HOST_PATH=$(python3 "$INFRA_DIR/sync-vision-models.py" \
    --repo "$PWD" \
    --target "$VISION_MODELS_PUBLISH_TARGET" \
    --port "${VISION_MODELS_PUBLISH_PORT:-22}" \
    --identity "${VISION_MODELS_PUBLISH_KEY:?Set the restricted model publishing key}" \
    --known-hosts "${VISION_MODELS_PUBLISH_KNOWN_HOSTS:?Set trusted publishing host keys}")
  export VISION_MODELS_HOST_PATH
fi

# Resolve current once so a concurrent publish cannot change this deployment's pair.
models_source=$(docker compose config --format json | python3 -c '
import json, sys
mounts = json.load(sys.stdin)["services"]["vision"].get("volumes", [])
print(next((m["source"] for m in mounts if m.get("type") == "bind"
            and m["target"] == "/app/data/artifacts/vision"), ""))
')
if [[ -n "$models_source" ]]; then
  VISION_MODELS_HOST_PATH=$(python3 -c '
from pathlib import Path
import sys
path = Path(sys.argv[1]).resolve(strict=True)
if not path.is_dir():
    raise SystemExit("Vision model source must be a directory")
print(path)
' "$models_source")
  export VISION_MODELS_HOST_PATH
  echo "Using Vision models: $VISION_MODELS_HOST_PATH"
fi

# The CLI flag also handles Compose versions that ignore build.provenance=false.
docker compose build --provenance=false
if [[ -n "$models_source" ]]; then
  # Validate hashes, gallery and ONNX loading before replacing running services.
  docker compose run --rm --no-deps vision python -c \
    'from glance_vision.pipeline import VisionPipeline; p = VisionPipeline(); p.load(); print("Vision models verified:", p.model_version)'
fi
docker compose --profile rag up -d --wait --wait-timeout 120
docker compose exec -T \
  -e SMOKE_BASE_URL="${SMOKE_BASE_URL:-${PUBLIC_URL:-http://web}}" \
  -e SMOKE_CHECK_WEB=1 \
  -e SMOKE_EXPECT_VISION_MODELS="$([[ -n "$models_source" ]] && echo 1 || echo 0)" \
  core python /app/scripts/smoke.py

mkdir -p .runtime
git rev-parse HEAD > .runtime/last-successful-deploy
if [[ -n "$models_source" ]]; then
  printf '%s\n' "$VISION_MODELS_HOST_PATH" > .runtime/last-successful-vision-models
fi
echo "Compose deployment and transport smoke passed."
