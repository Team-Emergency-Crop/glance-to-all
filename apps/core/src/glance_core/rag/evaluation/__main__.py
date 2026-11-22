"""
로컬 자료 검증, 실제 시나리오 실행, 저장된 결과의 재채점을 제공하는 CLI입니다.

run은 선택한 판단·재작성·검색 서비스를, prepare-queries는 판단·재작성 서비스만 사용합니다.
validate, score, export-queries, validate-queries는 외부 API를 호출하지 않습니다.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
from collections import Counter
from dataclasses import replace
from pathlib import Path
import sys

from tqdm import tqdm

from ..config import RagSettings
from .cases import load_cases, load_corpus
from .metrics import judgment_coverage, score_records
from .runner import EvaluationInputError, LiveBackend, run_suite, validate_execution_cases
from .queries import export_queries, load_query_replay
from .prepare_queries import prepare_queries

DEFAULT_CASES = Path(__file__).resolve().parent / "data/scenrio_cases_v2.json"
DEFAULT_CHUNKS = Path("data/artifacts/knowledge-index/chunks.jsonl")


def label_coverage(dataset, selected, search_scope):
    """미판정 청크에 관련성 0을 임의로 부여하지 않고 판정 누락 현황을 반환합니다."""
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
    평가와 검색어 준비·내보내기·검증 명령의 인자와 기본 경로를 정의합니다.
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
                           help="Frozen queries JSON (context-matched across KBs) or legacy run JSONL; retrieval/always/off only")
            q.add_argument("--no-progress", action="store_true",
                           help="Disable progress on stderr (automatically hidden when stderr is not a terminal)")
            q.add_argument("--turn-timeout", type=float, default=120)
            q.add_argument("--repeat-index", type=int, default=1, help="Positive repetition number recorded in the manifest")
            q.add_argument("--output", type=Path, required=True, help="New raw JSONL file")
            q.add_argument("--report", type=Path, help="New summary JSON file; can also score later")

        if name == "score":
            q.add_argument("--input", type=Path, required=True)
            q.add_argument("--output", type=Path, required=True)

    for name in ("prepare-queries", "export-queries", "validate-queries"):
        q = sub.add_parser(name)
        q.add_argument("--cases", type=Path, default=DEFAULT_CASES)
        q.add_argument("--case-id", action="append")
        q.add_argument("--question-type", choices=("T1", "T2", "T3", "T4", "T5", "T6"), action="append")
        if name == "prepare-queries":
            q.add_argument("--rewrite-mode", choices=("off", "always", "conditional"), default="conditional")
            q.add_argument("--turn-timeout", type=float, default=120)
            q.add_argument("--no-progress", action="store_true")
        else:
            q.add_argument("--input", type=Path, required=True)
        if name != "validate-queries":
            q.add_argument("--output", type=Path, required=True)
    return p


def select_cases(dataset, args):
    requested = getattr(args, "case_id", None)
    by_id = {c["id"]: c for c in dataset["cases"]}
    if requested and (len(requested) != len(set(requested)) or any(k not in by_id for k in requested)):
        raise EvaluationInputError("Unknown or repeated case ID")
    selected = [by_id[k] for k in requested] if requested else dataset["cases"]
    types = getattr(args, "question_type", None)
    if types:
        selected = [case for case in selected if case.get("type") in types]
    if not selected:
        raise EvaluationInputError("No cases match the selection")
    return selected


async def prepare_selected(args, dataset, selected):
    settings = replace(RagSettings.from_env(), rewrite_mode=args.rewrite_mode)
    with tqdm(total=len(selected), desc="Preparing queries (no retrieval)", file=sys.stderr,
              disable=args.no_progress or not sys.stderr.isatty()) as bar:
        def progress(case_id):
            bar.update(1)
            bar.set_postfix({"case": case_id})
        return await prepare_queries(dataset, selected, settings,
                                     turn_timeout=args.turn_timeout, progress=progress)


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
    
    selected = select_cases(dataset, args)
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
        dataset = load_cases(args.cases)
        if args.command in ("prepare-queries", "export-queries", "validate-queries"):
            if dataset.get("schema_version") != "gta-retrieval-cases-v2":
                raise EvaluationInputError("Frozen queries require chunk evaluation cases")
            selected = select_cases(dataset, args)
            if args.command == "validate-queries":
                queries, source = load_query_replay(args.input, dataset, selected)
                print(json.dumps({"queries": len(queries), "source": source}, ensure_ascii=False))
                return 0
            if args.output.exists():
                raise EvaluationInputError("Query output already exists")
            if not args.output.parent.is_dir():
                raise EvaluationInputError("Query output parent directory must exist")
            if args.command == "prepare-queries":
                if not math.isfinite(args.turn_timeout) or args.turn_timeout <= 0:
                    raise EvaluationInputError("turn-timeout must be finite and positive")
                artifact = asyncio.run(prepare_selected(args, dataset, selected))
            else:
                artifact = export_queries(args.input, dataset, selected)
            save_report(args.output, artifact)
            print(json.dumps({"status": "completed", "queries": len(artifact["queries"]),
                              "output": str(args.output)}, ensure_ascii=False))
            return 0
        if args.command == "score":
            report = score_records(dataset, load_results(args.input))
            save_report(args.output, report)
            print(json.dumps({"complete": report["complete"], "summary": report["summary"]}, ensure_ascii=False))

            return 0 if report["complete"] else 2
        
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
        print("Interrupted; completed raw rows can be scored separately.", file=sys.stderr)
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
