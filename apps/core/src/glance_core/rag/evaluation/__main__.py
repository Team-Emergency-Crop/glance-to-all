"""
로컬 자료 검증, 실제 시나리오 실행, 저장된 결과의 재채점을 제공하는 CLI입니다.

run은 판단·재작성·검색을 실행하고, generate는 저장된 검색 결과로 답변 모델만 호출합니다.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path

from tqdm import tqdm

from ..config import RagSettings
from .cases import load_cases, load_corpus
from .generation import execute_generation
from .metrics import judgment_coverage, score_records
from .queries import load_query_replay
from .runner import (
    EvaluationInputError,
    LiveBackend,
    run_suite,
    validate_execution_cases,
)

DEFAULT_CASES = Path(__file__).resolve().parent / "data/scenrio_cases_v2.json"
DEFAULT_CHUNKS = Path("data/artifacts/knowledge-index/chunks.jsonl")


def label_coverage(dataset, selected, search_scope):
    """관련성 판정이 누락된 범위를 집계합니다. 미판정 청크를 관련성 0으로 처리하지 않습니다."""
    rows = [judgment_coverage(case, dataset["references"], search_scope) for case in selected]
    complete = sum(row["judgment_complete"] for row in rows)
    return {"search_scope": search_scope, "cases": len(rows), "complete_cases": complete,
            "incomplete_cases": len(rows) - complete,
            "unjudged_chunk_judgments": sum(row["unjudged_scope_chunk_count"] for row in rows),
            "metrics_ready": complete == len(rows)}


def warn_incomplete(coverage):
    if coverage["incomplete_cases"]:
        print(f"평가 라벨 부족: {coverage['incomplete_cases']}문항의 검색 범위에 미판정 청크가 있습니다. "
              "검색 기록은 저장하지만 해당 문항의 품질 지표는 N/A로 처리합니다.", file=sys.stderr)


def save_report(path, value):
    """
    평가 보고서를 UTF-8 JSON으로 저장하고 마지막에 줄바꿈을 추가합니다.
    """
    # 이전 실험 결과를 덮어쓰지 않도록 새 파일만 배타적으로 생성합니다.
    with Path(path).open("x", encoding="utf-8") as output:
        json.dump(value, output, ensure_ascii=False, allow_nan=False, indent=2)
        output.write("\n")


def load_results(path):
    """
    빈 줄을 제외한 JSONL 행을 읽고, 손상된 행은 번호를 포함한 오류로 알립니다.
    manifest와 사례의 정합성 검사는 score_records에서 수행합니다.
    """
    rows = []
    with Path(path).open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    raise ValueError(f"Malformed result line {number}; preserve the original before recovery") from None
                
    return rows


def parser():
    """
    validate·run·score 하위 명령의 인자와 기본 경로를 정의한 파서를 반환합니다.
    """
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("validate", "run", "score"):
        q = sub.add_parser(name)
        q.add_argument("--cases", type=Path, default=DEFAULT_CASES)

        if name != "score":
            q.add_argument("--chunks", type=Path, default=DEFAULT_CHUNKS)
            q.add_argument("--search-scope", choices=("room", "corpus"), default="room",
                           help="Search scope; overrides RAG_SEARCH_SCOPE (default: room)")

        if name == "run":
            q.add_argument("--mode", choices=("retrieval", "dialogue"), required=True,
                           help="retrieval: raw query; dialogue: rewrite-aware retrieval, no answer generation")
            q.add_argument("--retrieval-mode", choices=("dense", "bm25", "hybrid"), default="dense")
            q.add_argument("--retrieval-policy", choices=("always", "conditional"), default="always")
            q.add_argument("--rewrite-mode", choices=("off", "always", "conditional"), default="off")
            q.add_argument("--case-id", action="append", help="Repeat to select cases; default is all cases in --cases")
            q.add_argument("--question-type", choices=("T1", "T2", "T3", "T4", "T5", "T6"),
                           action="append", help="Repeat to select question types; intersects --case-id")
            q.add_argument("--queries-from", type=Path,
                           help="Reuse retrieval queries from a saved run of the identical dataset; retrieval/always/off only")
            q.add_argument("--no-progress", action="store_true",
                           help="Disable progress on stderr (automatically hidden when stderr is not a terminal)")
            q.add_argument("--turn-timeout", type=float, default=120)
            q.add_argument("--repeat-index", type=int, default=1, help="Positive repetition number recorded in the manifest")
            q.add_argument("--output", type=Path, required=True, help="New raw JSONL file")
            q.add_argument("--report", type=Path, help="New summary JSON file; can also score later")

        if name == "score":
            q.add_argument("--input", type=Path, required=True)
            q.add_argument("--output", type=Path, required=True)

    gen = sub.add_parser("generate", help="Generate answers from frozen final evidence in a retrieval run")
    gen.add_argument("--cases", type=Path, default=DEFAULT_CASES.with_name("scenario_cases_v2_corpus.json"))
    gen.add_argument("--chunks", type=Path, default=DEFAULT_CHUNKS)
    gen.add_argument("--retrieval-from", type=Path, required=True, help="Raw retrieval JSONL from run")
    gen.add_argument("--case-id", action="append", help="Repeat to select cases; defaults to the entire dataset")
    prompt = gen.add_mutually_exclusive_group()
    prompt.add_argument("--prompt", choices=("zero_shot", "few_shot"), help="Defaults to few_shot")
    prompt.add_argument("--prompt-file", type=Path, help="Read the complete answer instructions from a UTF-8 file")
    gen.add_argument("--output", type=Path, required=True, help="New generation JSONL file")
    visit = sub.add_parser("visit", help="Run the four-artwork visit through Core with live RAG")
    visit.add_argument("--output", type=Path, required=True, help="New visit JSONL file")
    visit.add_argument("--search-scope", choices=("room", "corpus"), help="Default: Core RAG environment")
    visit.add_argument("--retrieval-mode", choices=("dense", "bm25", "hybrid"), help="Default: Core RAG environment")
    visit.add_argument("--final-k", type=int, help="Additional chunks beyond the pinned artwork description")
    visit.add_argument("--rerank", action="store_true", help="Experimental per-turn Cohere reranking")
    visit.add_argument("--explicit-references", action="store_true", help="Name both artworks in comparison questions")
    return p


async def execute(args, dataset, corpus):
    """
    실행할 질문·정책·출력 경로를 확인하고 실제 평가와 결과 채점을 수행합니다.
    원시 JSONL을 저장하고 요청 시 요약 보고서도 만듭니다.
    모든 대상이 completed이면 0, 그 외에는 2를 반환하며 실행 준비·저장 오류는 전파합니다.
    """
    if not math.isfinite(args.turn_timeout) or args.turn_timeout <= 0:
        raise ValueError("turn-timeout must be finite and positive")
    if getattr(args, "repeat_index", 1) < 1:
        raise EvaluationInputError("--repeat-index must be positive")
    search_scope = getattr(args, "search_scope", "room")
    if dataset.get("schema_version") != "gta-retrieval-cases-v2" and search_scope != "room":
        raise EvaluationInputError("Legacy evaluation supports room search only")
    
    if args.mode == "retrieval" and (args.retrieval_policy != "always" or args.rewrite_mode != "off"):
        raise ValueError("Retrieval-only comparisons require always/off")
    if dataset.get("schema_version") == "gta-retrieval-cases-v2" and args.retrieval_policy != "always":
        raise EvaluationInputError("Chunk evaluation requires --retrieval-policy always")
    
    requested = args.case_id
    by_id = {c["id"]: c for c in dataset["cases"]}

    if requested and (len(set(requested)) != len(requested) or any(k not in by_id for k in requested)):
        raise ValueError("Unknown or repeated case ID")
    
    selected = [by_id[key] for key in requested] if requested else dataset["cases"]
    question_types = getattr(args, "question_type", None)
    if question_types:
        selected = [case for case in selected if case.get("type") in question_types]
    if not selected:
        raise EvaluationInputError("No cases match the selection")
    validate_execution_cases(selected, args.mode)
    if dataset.get("schema_version") == "gta-retrieval-cases-v2":
        warn_incomplete(label_coverage(dataset, selected, search_scope))
    query_replay = query_source = None
    if getattr(args, "queries_from", None):
        if args.mode != "retrieval" or args.retrieval_policy != "always" or args.rewrite_mode != "off":
            raise EvaluationInputError("--queries-from requires --mode retrieval --retrieval-policy always --rewrite-mode off")
        query_replay, query_source = load_query_replay(args.queries_from, dataset, selected)
    settings = replace(RagSettings.from_env(), retrieval_mode=args.retrieval_mode,
                       retrieval_policy=args.retrieval_policy, rewrite_mode=args.rewrite_mode,
                       search_scope=search_scope)
    
    if settings.rerank_enabled:
        raise ValueError("Evaluation supports reranking disabled only")
    
    if args.output.exists() or (args.report and args.report.exists()):
        raise ValueError("Result path already exists")
    
    if args.report and args.output.resolve() == args.report.resolve():
        raise ValueError("Raw and summary paths must differ")
    
    # 진행은 stderr의 터미널에만 표시하며 stdout의 최종 JSON과 결과 JSONL을 보존합니다.
    # total은 선택한 평가 대상 수이며 선행 턴 수나 성공 수와 구분합니다.
    counts = Counter()
    with tqdm(total=len(selected), desc="Preparing evaluation", unit="case", file=sys.stderr,
              disable=True if getattr(args, "no_progress", False) else None,
              dynamic_ncols=True) as bar:
        def progress(case_id, status):
            if status is not None:
                counts[status] += 1
                bar.update(1)
            processed = sum(counts.values())
            bar.set_postfix({"case": case_id, "status": status or "running",
                             "completed": counts["completed"],
                             "other": processed - counts["completed"]}, refresh=True)

        async with LiveBackend(settings, dataset, corpus, args.mode) as backend:
            bar.set_description("Evaluating")
            with args.output.open("x", encoding="utf-8") as output:
                replay_options = ({"query_replay": query_replay, "query_source": query_source}
                                  if query_replay is not None else {})
                await run_suite(dataset, selected, backend, output, mode=args.mode, settings=settings,
                                turn_timeout=args.turn_timeout, progress=progress,
                                repeat_index=getattr(args, "repeat_index", 1), **replay_options)
            
    report = score_records(dataset, load_results(args.output))
    if args.report:
        save_report(args.report, report)

    print(json.dumps({"complete": report["complete"], "summary": report["summary"]}, ensure_ascii=False))

    return 0 if all(r["status"] == "completed" for r in report["cases"]) else 2


def main(argv=None):
    """
    명령을 파싱해 검증·실행·재채점을 수행하고 종료 코드를 반환합니다.
    run은 대상 실행 완료, score는 예상 결과 행의 누락 여부로 성공을 판정합니다.
    정상 처리 시 0, 실패·결과 누락 시 2, 사용자 중단 시 130을 반환합니다.
    """
    args = parser().parse_args(argv)
    try:
        if args.command == "visit":
            from .visit_scenario import execute_visit

            return asyncio.run(execute_visit(args))
        dataset = load_cases(args.cases)
        if args.command == "score":
            report = score_records(dataset, load_results(args.input))
            save_report(args.output, report)
            print(json.dumps({"complete": report["complete"], "summary": report["summary"]}, ensure_ascii=False))

            return 0 if report["complete"] else 2

        if args.command == "generate":
            return asyncio.run(execute_generation(args, dataset, load_corpus(args.chunks, dataset)))
        
        if dataset["schema_version"] != "gta-retrieval-cases-v2" and args.search_scope != "room":
            raise EvaluationInputError("Legacy evaluation supports room search only")
        corpus = load_corpus(args.chunks, dataset)
        if args.command == "validate":
            coverage = (label_coverage(dataset, dataset["cases"], args.search_scope)
                        if dataset["schema_version"] == "gta-retrieval-cases-v2" else None)
            if coverage is not None:
                warn_incomplete(coverage)
            print(json.dumps({"cases": len(dataset["cases"]), "chunks": len(corpus),
                              "dataset_sha256": dataset["sha256"],
                              "schema_version": dataset["schema_version"],
                              "label_coverage": coverage,
                              "by_type": dict(Counter(c.get("type") for c in dataset["cases"]))}))
            return 0
        
        return asyncio.run(execute(args, dataset, corpus))
    
    except KeyboardInterrupt:
        print("Interrupted; already written JSONL rows are preserved.", file=sys.stderr)
        return 130

    except EvaluationInputError as error:
        print(f"Evaluation input error: {error}", file=sys.stderr)
        return 2

    except (ValueError, KeyError, TypeError, OSError) as error:
        print(f"Evaluation failed ({type(error).__name__}); check paths, labels and corpus.", file=sys.stderr)
        return 2
    
    except Exception as error:
        print(f"Evaluation startup failed ({type(error).__name__}); check service configuration.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
