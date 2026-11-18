#!/usr/bin/env bash
# Whole-KB experiments share validation, replay and output handling with validate.sh.
set -euo pipefail

evaluation_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
for argument in "$@"; do
  case "$argument" in
    --help|-h)
      cat <<'USAGE'
Usage: bash validate_kb.sh [options]
Search scope is fixed to corpus; runs Dense, BM25 and Hybrid.
Default dataset: scenario_cases_v2_corpus.json
  --validate-only                 Local data checks only
  --queries-from FILE             Reuse the room experiment's raw query-source JSONL
  --rewrite-mode off|always|conditional (default: conditional)
  --cases FILE --chunks FILE --env-file FILE --qdrant-url URL --output-dir DIR
  --case-id ID --question-type T1..T6 (repeatable)
  --turn-timeout SECONDS --repeat-index NUMBER --no-progress
Paths are relative to the repository root. Default execution calls external APIs.
USAGE
      exit 0 ;;
    --search-scope|--search-scope=*)
      printf '%s\n' 'validate_kb.sh의 검색 범위는 corpus로 고정됩니다. 다른 범위는 validate.sh를 사용해주세요.' >&2
      exit 2 ;;
  esac
done

exec bash "${evaluation_dir}/validate.sh" --search-scope corpus "$@"
