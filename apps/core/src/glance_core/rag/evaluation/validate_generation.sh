#!/usr/bin/env bash
# 같은 검색 결과의 312문항에 두 생성 프롬프트를 적용한다.
set -euo pipefail

evaluation_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd -- "$evaluation_dir/../../../../../.."

artifacts=data/artifacts/knowledge-index
retrieval_file="$artifacts/evaluation-20261119-002434-wQ9Aw0/room-hybrid.jsonl"
baseline_file=""
output_dir=""

usage() {
  cat <<'USAGE'
Usage: validate_generation.sh [--retrieval-from FILE] [--baseline-prompt-file FILE] [--output-dir DIR]
기본 비교: zero_shot / few_shot, 각각 312문항. 전체 실행 시 생성 요청 624회.
  --retrieval-from FILE        같은 312문항·KB의 검색 결과 JSONL (기본: 11월 19일 전시실 Hybrid)
  --baseline-prompt-file FILE  zero_shot 대신 비교할 이전 버전의 전체 생성 지침(UTF-8)
  --output-dir DIR             새 결과 디렉터리 (기본: data/artifacts/knowledge-index/generation-*)
상대 경로는 저장소 루트 기준이다. RAG_LLM_API_KEY는 apps/core/.env 또는 환경변수로 설정한다.
USAGE
}

while (( $# )); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --retrieval-from|--baseline-prompt-file|--output-dir)
      if (( $# < 2 )) || [[ -z "$2" || "$2" == --* ]]; then
        printf '값이 필요합니다: %s\n' "$1" >&2; exit 2
      fi
      case "$1" in
        --retrieval-from) retrieval_file="$2" ;;
        --baseline-prompt-file) baseline_file="$2" ;;
        --output-dir) output_dir="$2" ;;
      esac
      shift 2 ;;
    *) usage >&2; exit 2 ;;
  esac
done

[[ -r "$retrieval_file" && -f "$retrieval_file" ]] || { printf '검색 결과를 읽을 수 없습니다: %s\n' "$retrieval_file" >&2; exit 1; }
if [[ -n "$baseline_file" && ! -f "$baseline_file" ]]; then
  printf '프롬프트 파일을 찾을 수 없습니다: %s\n' "$baseline_file" >&2; exit 1
fi
command -v uv >/dev/null || { printf 'uv가 필요합니다.\n' >&2; exit 1; }

env_args=()
if [[ -f apps/core/.env ]]; then env_args=(--env-file apps/core/.env); fi
if [[ -n "$output_dir" ]]; then
  mkdir -p -- "$(dirname -- "$output_dir")"
  mkdir -- "$output_dir"
else
  output_dir="$(mktemp -d "$artifacts/generation-XXXXXXXX")"
fi
printf '결과 디렉터리: %s\n' "$output_dir" >&2

generate() {
  local name="$1"
  shift
  printf '312문항 생성: %s\n' "$name" >&2
  uv run --locked --project apps/core "${env_args[@]}" \
    python -m glance_core.rag.evaluation generate --retrieval-from "$retrieval_file" \
    "$@" --output "$output_dir/$name.jsonl"
}

if [[ -n "$baseline_file" ]]; then
  generate baseline --prompt-file "$baseline_file"
else
  generate zero_shot --prompt zero_shot
fi
generate few_shot --prompt few_shot
