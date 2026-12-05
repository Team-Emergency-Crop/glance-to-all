"""
저장된 검색 결과의 최종 근거와 대화 이력을 고정한 답변 생성 평가
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from contextlib import aclosing
from dataclasses import asdict, dataclass
from pathlib import Path
from time import monotonic
from uuid import uuid4

import httpx
from tqdm import tqdm

from ..adapters import OpenAITextModel
from ..config import RagSettings, SearchScope
from ..llm import PromptAnswerGenerator
from ..prompt import ANSWER_INSTRUCTIONS, ANSWER_INSTRUCTIONS_FEW_SHOT
from ..schemas import (
    DialogueMessage,
    Evidence,
    ExhibitionRoom,
    RagAdapterError,
    RagRequest,
    RetrievalResult,
    RetrievalScope,
)
from .cases import CHUNK_SCHEMA, digest
from .metrics import manifest_search_scope
from .queries import context_digest
from .runner import EvaluationInputError


@dataclass(frozen=True)
class GenerationCase:
    case_id: str
    question_type: str
    request: RagRequest
    retrieval: RetrievalResult


def restore_case(case, row, corpus, search_scope):
    key = case["id"]
    if (row.get("status") != "completed" or row.get("answer_generation") is not False
            or row.get("retrieval_status") not in ("found", "empty")
            or row.get("input_context_sha256") != context_digest(case)
            or row.get("question") != case["question"] or row.get("history") != case["history"]):
        raise EvaluationInputError(f"{key}: incomplete retrieval or mismatched question/history")

    artwork_id = case["artwork_id"]
    room = ExhibitionRoom(**case["room"]) if search_scope == SearchScope.ROOM else None
    scope = RetrievalScope(artwork_id, (artwork_id,), room, search_scope)

    # 초기 전시실 평가 결과에는 retrieval_scope가 없습니다. 당시의 명시적 작품 매핑을 사용한다.
    expected_scope = {**asdict(scope), "record_ids": [artwork_id]}
    if (row.get("search_scope", search_scope) != search_scope
            or row.get("retrieval_scope", expected_scope) != expected_scope):
        raise EvaluationInputError(f"{key}: retrieval scope differs")

    evidence = []
    seen = set()
    if not isinstance(row.get("final_evidence"), list):
        raise EvaluationInputError(f"{key}: missing final evidence")
    
    for saved in row["final_evidence"]:
        chunk_id = saved["chunk_id"]
        if chunk_id not in corpus or chunk_id in seen:
            raise EvaluationInputError(f"{key}: unknown or repeated final chunk")
        
        item = Evidence.from_payload(corpus[chunk_id], score=saved.get("score"))
        restored = Evidence(**{**saved, "rooms": ExhibitionRoom.parse_many(saved["rooms"])})
        if restored != item or not scope.accepts(item):
            raise EvaluationInputError(f"{key}: final evidence differs from the frozen corpus or scope")
        
        evidence.append(item)
        seen.add(chunk_id)

    request = RagRequest(
        session_id="",
        request_id="",
        turn_id=key,
        artwork_context_version=1,
        artwork_id=artwork_id,
        artwork_title=case["title"],
        artist_id="",
        language="ko-KR",
        question=case["question"],
        recent_dialogue=tuple(DialogueMessage(m["role"], m["content"]) for m in case["history"]),
    )
    return GenerationCase(
        key,
        case["type"],
        request,
        RetrievalResult(row["retrieval_status"], tuple(evidence), scope=scope)
    )


def load_frozen_run(path: Path, dataset, corpus, case_ids=None):
    """
    모델 호출 전에 전체 입력을 확인합니다.
    큰 후보·trace 목록은 행마다 해제합니다.
    """
    cases = {case["id"]: case for case in dataset["cases"]}
    selected = list(cases) if case_ids is None else case_ids
    if (dataset["schema_version"] != CHUNK_SCHEMA or not selected
            or len(set(selected)) != len(selected) or not set(selected) <= cases.keys()):
        raise EvaluationInputError("Generation needs chunk evaluation cases and unique known case IDs")
    
    jobs = {}
    seen = set()
    source_hash = hashlib.sha256()
    with path.open("rb") as source:
        first = source.readline()
        source_hash.update(first)
        manifest = json.loads(first)
        if (manifest.get("type") != "manifest" or not manifest.get("run_id")
                or manifest.get("answer_generation") is not False
                or manifest.get("dataset_sha256") != dataset["sha256"]
                or manifest.get("corpus_sha256") != dataset["corpus_sha256"]):
            raise EvaluationInputError("Retrieval manifest does not match the dataset and corpus")
        
        scope = manifest_search_scope(manifest)
        expected = manifest["expected_case_ids"]
        if (not isinstance(expected, list) or len(expected) != len(set(expected))
                or not set(expected) <= cases.keys() or not set(selected) <= set(expected)):
            raise EvaluationInputError("Retrieval run does not cover the requested case IDs")
        
        selected_ids = set(selected)
        for line in source:
            source_hash.update(line)
            if not line.strip():
                continue
            
            row = json.loads(line)
            key = row["case_id"]
            if (row.get("type") != "case" or row.get("run_id") != manifest["run_id"]
                    or key not in expected or key in seen):
                raise EvaluationInputError("Duplicate, foreign or unexpected retrieval row")
            
            seen.add(key)
            if key in selected_ids:
                jobs[key] = restore_case(cases[key], row, corpus, scope)
    
    if jobs.keys() != selected_ids:
        raise EvaluationInputError("Selected retrieval rows are missing")
    
    return [jobs[key] for key in selected], {
        "run_id": manifest["run_id"],
        "sha256": source_hash.hexdigest(),
        "search_scope": scope,
    }


async def generate_case(job, settings, client, instructions):
    row = {
        "type": "case",
        "case_id": job.case_id,
        "question_type": job.question_type,
        "answer": None,
        "first_text_ms": None,
        "served_service_tier": None,
    }

    def capture(kind, data):
        if kind == "prompt" and data["purpose"] == "answer":
            row["input_sha256"] = digest(data["input_text"])
            row["input"] = json.loads(data["input_text"])
        elif kind == "generation_response":
            row["served_service_tier"] = data.get("service_tier")
            row.update({k: data[k] for k in ("input_tokens", "cached_tokens", "cache_write_tokens") if k in data})
        elif kind == "generation_first_text":
            row["generation_first_text_ms"] = data["duration_ms"]

    model = OpenAITextModel.for_answer(settings, client, instructions, observer=capture)
    generator = PromptAnswerGenerator(model, answer_instructions=instructions, observer=capture)
    parts = []
    started = monotonic()
    try:
        async with asyncio.timeout(settings.timeout_seconds), aclosing(generator.stream(job.request, job.retrieval)) as stream:
            async for delta in stream:
                if row["first_text_ms"] is None and delta.strip():
                    row["first_text_ms"] = round((monotonic() - started) * 1000)
                parts.append(delta)

        answer = "".join(parts)
        if not answer.strip():
            raise RagAdapterError("Empty answer")
        
        row.update(status="completed", answer=answer)

    except (TimeoutError, RagAdapterError) as error:
        row.update(
            status="timeout" if isinstance(error, TimeoutError) else "error",
            error_type=type(error).__name__
        )

    row["elapsed_ms"] = round((monotonic() - started) * 1000)
    return row


async def execute_generation(args, dataset, corpus):
    jobs, source = load_frozen_run(args.retrieval_from, dataset, corpus, args.case_id)
    prompt_name = args.prompt or "few_shot"
    instructions = ANSWER_INSTRUCTIONS_FEW_SHOT if prompt_name == "few_shot" else ANSWER_INSTRUCTIONS
    
    if args.prompt_file:
        prompt_name = "custom"
        instructions = args.prompt_file.read_text(encoding="utf-8")
    
    if not instructions.strip():
        raise EvaluationInputError("Generation prompt is empty")
    
    settings = RagSettings.from_env({key: os.environ[key] for key in
                                     ("RAG_LLM_MODEL", "RAG_LLM_API_KEY", "RAG_TIMEOUT_SECONDS", "RAG_GENERATION_SERVICE_TIER",
                                      "RAG_GENERATION_PROMPT_CACHE")
                                     if key in os.environ})
    if not settings.llm_api_key:
        raise EvaluationInputError("Generation requires RAG_LLM_API_KEY")

    manifest = {
        "type": "manifest",
        "schema_version": "gta-generation-run-v1",
        "run_id": str(uuid4()),
        "dataset_sha256": dataset["sha256"],
        "corpus_sha256": dataset["corpus_sha256"],
        "retrieval_source": source,
        "model": settings.llm_model,
        "requested_service_tier": settings.generation_service_tier or None,
        "generation_prompt_cache": settings.cache_answers,
        "prompt": prompt_name,
        "instructions": instructions,
        "prompt_sha256": digest(instructions),
        "timeout_seconds": settings.timeout_seconds,
        "expected_case_ids": [j.case_id for j in jobs]
    }
    failed = 0
    async with httpx.AsyncClient() as client:
        with args.output.open("x", encoding="utf-8") as output:
            output.write(json.dumps(manifest, ensure_ascii=False) + "\n")
            output.flush()
            for job in tqdm(jobs, desc="Generating answers", unit="case", disable=None):
                row = await generate_case(job, settings, client, instructions)
                row["run_id"] = manifest["run_id"]
                output.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
                output.flush()
                failed += row["status"] != "completed"
                
    print(json.dumps({
        "cases": len(jobs),
        "completed": len(jobs) - failed,
        "failed": failed
    }))
    return 2 if failed else 0
