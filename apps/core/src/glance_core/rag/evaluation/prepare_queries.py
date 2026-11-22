"""Qdrant 검색·임베딩·답변 생성 없이 반복 실험에 사용할 고정 검색어를 준비합니다."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime, timezone
from uuid import uuid4

import httpx

from ..adapters import JevDecisionModel, OpenAITextModel
from ..config import RagConfigurationError, RewriteMode
from ..llm import PromptQueryRewriter
from ..prompt import REWRITE_INSTRUCTIONS
from ..schemas import Decision, DialogueMessage, RagAdapterError, RagRequest
from .cases import digest
from .queries import query_artifact


async def prepare_one(case, settings, *, decision_model=None, rewriter=None):
    """항상 검색하는 워크플로와 동일한 조건부 재작성 판단 및 오류 시 대체 동작을 적용합니다."""
    request = RagRequest(
        session_id=str(uuid4()), request_id=str(uuid4()), turn_id=str(uuid4()),
        artwork_context_version=1, artwork_id=case["artwork_id"],
        artwork_title=case["title"], artist_id="", language="ko-KR",
        question=case["question"],
        recent_dialogue=tuple(DialogueMessage(m["role"], m["content"])
                              for m in case.get("history", [])),
    )
    mode, decision = settings.rewrite_mode, None
    if mode == RewriteMode.OFF:
        rewrite, reason = False, "policy_off"
    elif mode == RewriteMode.ALWAYS:
        rewrite, reason = True, "policy_always"
    else:
        if decision_model is None:
            raise RagConfigurationError("Conditional query preparation needs a decision model")
        try:
            decision = await asyncio.wait_for(
                decision_model.decide(request), settings.timeout_seconds,
            )
            if not isinstance(decision, Decision):
                raise RagAdapterError("Decision model must return Decision")
            rewrite = decision.needs_rewrite or decision.rewrite_confidence < settings.min_decision_confidence
            reason = ("decision_required" if decision.needs_rewrite else
                      "low_confidence" if rewrite else "confident_skip")
        except (TimeoutError, OSError, RagAdapterError) as error:
            decision = None
            rewrite, reason = True, "decision_error:" + type(error).__name__
    rewritten = None
    if rewrite:
        if rewriter is None:
            raise RagConfigurationError("Query preparation needs a rewriter")
        rewritten = await asyncio.wait_for(rewriter.rewrite(request), settings.timeout_seconds)
        if not isinstance(rewritten, str):
            raise RagAdapterError("Rewriter must return a string")
    return {
        "retrieval_query": (rewritten or "").strip() or case["question"],
        "rewritten_query": rewritten,
        "rewrite_applied": rewrite,
        "rewrite_reason": reason,
        "raw_decision": asdict(decision) if decision is not None else None,
    }


async def prepare_queries(dataset, selected, settings, *, turn_timeout=120, progress=None):
    """컬렉션·코퍼스 검증이나 검색 서비스 없이 질의 재작성을 수행합니다."""
    mode = settings.rewrite_mode
    if mode != RewriteMode.OFF and not settings.llm_api_key.strip():
        raise RagConfigurationError("Missing RAG_LLM_API_KEY")
    if mode == RewriteMode.CONDITIONAL and not settings.decision_api_key.strip():
        raise RagConfigurationError("Missing RAG_DECISION_API_KEY")
    queries = {}
    async with httpx.AsyncClient(timeout=settings.timeout_seconds, follow_redirects=False) as client:
        decision = JevDecisionModel(settings, client) if mode == RewriteMode.CONDITIONAL else None
        rewriter = (PromptQueryRewriter(OpenAITextModel(settings, client, model=settings.rewrite_model))
                    if mode != RewriteMode.OFF else None)
        for case in selected:
            async with asyncio.timeout(turn_timeout):
                queries[case["id"]] = await prepare_one(
                    case, settings, decision_model=decision, rewriter=rewriter,
                )
            if progress is not None:
                progress(case["id"])
    return query_artifact(selected, queries, provenance={
        "origin": "rewrite_only", "created_at": datetime.now(timezone.utc).isoformat(),
        "source_dataset_sha256": dataset["sha256"],
        "settings": {"retrieval_policy": "always", "rewrite_mode": mode.value,
                     "rewrite_model": settings.rewrite_model, "decision_model": settings.decision_model,
                     "min_decision_confidence": settings.min_decision_confidence},
        "prompt_sha256": {"rewrite": digest(REWRITE_INSTRUCTIONS) if mode != RewriteMode.OFF else None},
        "retrieval_executed": False, "answer_generation": False,
    })
