#!/usr/bin/env bash
# Validate data, prepare shared queries, and compare three retrieval methods.
set -euo pipefail

evaluation_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd -- "${evaluation_dir}/../../../../../.." && pwd)"
core_python="${project_root}/apps/core/.venv/bin/python"

usage() {
  cat <<'USAGE'
Usage: bash validate.sh [options]
  --validate-only             Local data checks only; no external services
  --rewrite-mode MODE         conditional (default), always, or off
  --queries-from FILE         Reuse queries from an existing raw JSONL run
  --env-file FILE             API configuration (default: apps/core/.env)
  --qdrant-url URL            Default: RAG_QDRANT_URL or http://127.0.0.1:6333
  --output-dir DIR            New result directory; must not exist
  --cases FILE --chunks FILE  Dataset / corpus overrides
  --case-id ID                Select a case (repeatable)
  --question-type T1..T6      Select a type (repeatable)
  --turn-timeout SECONDS --repeat-index NUMBER --no-progress
Paths are relative to the repository root. Default execution calls external APIs.
USAGE
}

data_args=()
run_args=()
validate_only=false
rewrite_mode=conditional
query_source=""
env_file="apps/core/.env"
qdrant_url="${RAG_QDRANT_URL:-http://127.0.0.1:6333}"
output_dir=""
while (( $# )); do
  case "$1" in
    --help|-h) usage; exit 0 ;;
    --validate-only) validate_only=true; shift ;;
    --no-progress) run_args+=("$1"); shift ;;
    --cases|--chunks|--case-id|--question-type|--turn-timeout|--repeat-index|--rewrite-mode|--queries-from|--env-file|--qdrant-url|--output-dir)
      if (( $# < 2 )) || [[ -z "$2" ]]; then
        printf 'Missing value for %s\n' "$1" >&2; exit 2
      fi
      case "$1" in
        --cases|--chunks) data_args+=("$1" "$2") ;;
        --rewrite-mode) rewrite_mode="$2" ;;
        --queries-from) query_source="$2" ;;
        --env-file) env_file="$2" ;;
        --qdrant-url) qdrant_url="$2" ;;
        --output-dir) output_dir="$2" ;;
        *) run_args+=("$1" "$2") ;;
      esac
      shift 2 ;;
    *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done
case "$rewrite_mode" in
  off|always|conditional) ;;
  *) printf '%s\n' 'Invalid --rewrite-mode' >&2; exit 2 ;;
esac

if [[ ! -x "${core_python}" ]]; then
  printf '%s\n' 'Core 가상환경이 없습니다. 저장소 루트에서 uv sync --project apps/core --locked를 먼저 실행해주세요.' >&2
  exit 1
fi

# Dataset source paths are relative to the repository root.
cd -- "${project_root}"
printf '%s\n' '[1] 로컬 시나리오·KB 검증' >&2
"${core_python}" -m glance_core.rag.evaluation validate "${data_args[@]}"
if "$validate_only"; then exit 0; fi

command -v uv >/dev/null || { printf '%s\n' 'uv가 필요합니다.' >&2; exit 1; }
[[ -f "$env_file" ]] || { printf '설정 파일을 찾을 수 없습니다: %s\n' "$env_file" >&2; exit 1; }
if [[ -n "$query_source" && ! -f "$query_source" ]]; then
  printf '검색어 원본 파일을 찾을 수 없습니다: %s\n' "$query_source" >&2; exit 1
fi
if [[ -n "$output_dir" ]]; then
  mkdir -p -- "$(dirname -- "$output_dir")"
  # Exclusive directory creation also protects previous runs from accidental reuse.
  mkdir -- "$output_dir"
else
  mkdir -p -- data/artifacts/knowledge-index
  output_dir="$(mktemp -d "data/artifacts/knowledge-index/evaluation-$(TZ=Asia/Seoul date +%Y%m%d-%H%M%S)-XXXXXX")"
fi
printf '결과 디렉터리: %s\n' "$output_dir" >&2

run_evaluation() {
  # uv reads dotenv as configuration, never as executable shell code.
  uv run --offline --no-sync --project apps/core --env-file "$env_file" \
    env RAG_QDRANT_URL="$qdrant_url" RAG_RERANK_ENABLED=false \
    "$core_python" -m glance_core.rag.evaluation run \
    "${data_args[@]}" "${run_args[@]}" --retrieval-policy always "$@"
}

if [[ -z "$query_source" && "$rewrite_mode" != off ]]; then
  printf '%s\n' '[2] 공통 검색어 준비: 판단·재작성 및 Dense 검색 1회' >&2
  query_source="${output_dir}/query-source.jsonl"
  run_evaluation --mode dialogue --retrieval-mode dense --rewrite-mode "$rewrite_mode" \
    --output "$query_source" --report "${output_dir}/query-source-summary.json"
fi

query_args=()
if [[ -n "$query_source" ]]; then query_args=(--queries-from "$query_source"); fi
for retrieval_mode in dense bm25 hybrid; do
  printf '[비교] %s\n' "$retrieval_mode" >&2
  run_evaluation --mode retrieval --retrieval-mode "$retrieval_mode" --rewrite-mode off \
    "${query_args[@]}" \
    --output "${output_dir}/${retrieval_mode}.jsonl" \
    --report "${output_dir}/${retrieval_mode}-summary.json"
done
printf '검증 및 세 검색 방식 비교 완료: %s\n' "$output_dir"
