"""
실제 RAG 조립과 Core RAG 인스턴스의 생성·종료.

Core는 open_rag()의 블록 안에서 서비스를 사용합니다. 실험실처럼 클라이언트
수명을 이미 관리하는 호출자는 build_rag_service()로 같은 어댑터를 조립합니다.
세션·턴·history와 진행 중인 작업의 종료 정책은 호출자가 소유합니다.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx

from . import cohere
from .adapters import CohereReranker, JevDecisionModel, OpenAIQueryEmbedder, OpenAITextModel, QdrantBM25Store, QdrantDenseStore, QdrantRoomScopeResolver
from .config import RagConfigurationError, RagSettings, RetrievalMode, RewriteMode
from .interfaces import Reranker
from .llm import PromptAnswerGenerator, PromptQueryRewriter
from .lexical import KiwiTextProcessor
from .retriever import ConfigurableRetriever, StaticArtworkResolver
from .service import RagService, RetrievalWorkflow
from .trace import TraceObserver


def build_retriever(settings: RagSettings, *, client: httpx.AsyncClient,
                    observer: TraceObserver | None = None, lexical_processor=None,
                    reranker: Reranker | None = None) -> ConfigurableRetriever:
    """운영·평가가 공유하는 검색기. 검색 전용 실행은 생성·판단 키를 요구하지 않습니다."""
    if client.is_closed:
        raise RagConfigurationError("검색 조립에는 열린 HTTP 클라이언트가 필요합니다")
    dense = settings.retrieval_mode in (RetrievalMode.DENSE, RetrievalMode.HYBRID)
    bm25 = settings.retrieval_mode in (RetrievalMode.BM25, RetrievalMode.HYBRID)
    if dense and not settings.embedding_api_key.strip():
        raise RagConfigurationError("필수 RAG 설정 누락: RAG_EMBEDDING_API_KEY")
    return ConfigurableRetriever(
        settings, embedder=OpenAIQueryEmbedder(settings, client, observer=observer) if dense else None,
        dense_store=QdrantDenseStore(settings, client) if dense else None,
        bm25_store=QdrantBM25Store(settings, client, lexical_processor=lexical_processor, observer=observer) if bm25 else None,
        reranker=reranker, observer=observer,
    )


def _retrieval_components(
    settings: RagSettings, *, client: httpx.AsyncClient,
    artwork_to_record_ids: Mapping[str, Sequence[str]],
    observer: TraceObserver | None = None, lexical_processor=None, reranker: Reranker | None = None,
) -> dict:
    """검색에 필요한 의존성만 검증·조립합니다. 네트워크 호출이나 종료는 하지 않습니다."""
    if not artwork_to_record_ids:
        raise RagConfigurationError("확정한 작품과 KB record_ids의 매핑이 필요합니다")
    resolver = StaticArtworkResolver(artwork_to_record_ids)
    required = {}
    if settings.retrieval_mode in (RetrievalMode.DENSE, RetrievalMode.HYBRID):
        required["RAG_EMBEDDING_API_KEY"] = settings.embedding_api_key
    if settings.requires_decision:
        required["RAG_DECISION_API_KEY"] = settings.decision_api_key
    if settings.rewrite_mode != RewriteMode.OFF:
        required["RAG_LLM_API_KEY"] = settings.llm_api_key
    missing = [name for name, value in required.items() if not isinstance(value, str) or not value.strip()]
    if missing:
        raise RagConfigurationError("필수 RAG 설정 누락: " + ", ".join(missing))
    if client.is_closed:
        raise RagConfigurationError("RAG 조립에는 열린 HTTP 클라이언트가 필요합니다")
    return dict(
        settings=settings, resolver=resolver,
        retriever=build_retriever(settings, client=client, observer=observer,
                                  lexical_processor=lexical_processor, reranker=reranker),
        room_resolver=QdrantRoomScopeResolver(settings, client),
        decision_model=JevDecisionModel(settings, client) if settings.requires_decision else None,
        rewriter=PromptQueryRewriter(
            OpenAITextModel(settings, client, model=settings.rewrite_model), observer=observer,
        ) if settings.rewrite_mode != RewriteMode.OFF else None,
        observer=observer,
    )


def build_retrieval_workflow(
    settings: RagSettings, *, client: httpx.AsyncClient,
    artwork_to_record_ids: Mapping[str, Sequence[str]],
    observer: TraceObserver | None = None, lexical_processor=None,
) -> RetrievalWorkflow:
    """답변 생성기 없이 공통 판단·재작성·검색만 조립합니다."""
    return RetrievalWorkflow(**_retrieval_components(
        settings, client=client, artwork_to_record_ids=artwork_to_record_ids,
        observer=observer, lexical_processor=lexical_processor,
    ))


def build_rag_service(
    settings: RagSettings, *, client: httpx.AsyncClient,
    artwork_to_record_ids: Mapping[str, Sequence[str]],
    observer: TraceObserver | None = None, lexical_processor=None, reranker: Reranker | None = None,
) -> RagService:
    """공통 검색 workflow에 답변 생성기를 연결합니다. 호출자가 클라이언트 수명을 소유합니다."""
    if not isinstance(settings.llm_api_key, str) or not settings.llm_api_key.strip():
        raise RagConfigurationError("필수 RAG 설정 누락: RAG_LLM_API_KEY")
    return RagService(
        **_retrieval_components(settings, client=client, artwork_to_record_ids=artwork_to_record_ids,
                               observer=observer, lexical_processor=lexical_processor, reranker=reranker),
        generator=PromptAnswerGenerator(OpenAITextModel(settings, client), observer=observer),
    )


@asynccontextmanager
async def open_rag(
    artwork_to_record_ids: Mapping[str, Sequence[str]],
    *,
    settings: RagSettings | None = None,
    rerank_enabled: bool = False,
) -> AsyncIterator[RagService]:
    """
    실험실과 같은 공통 workflow를 조립하고 블록 종료 시 소유한 HTTP 클라이언트를 닫습니다.

    - 설정을 생략하면 RAG_* 환경변수를 읽습니다.
    - Dense·BM25·Hybrid 검색 방식, always/conditional 검색 정책과 off/always/conditional 재작성을 조합합니다.
    - 조건부 정책이 하나라도 있으면 Jev 판단과 RAG_DECISION_API_KEY가 필요합니다.
    - 재정렬 여부는 인스턴스 단위로 이 함수의 인자가 결정합니다. 켜면 Cohere 키가 필요합니다.
    - 시작 시 기존 collection만 조회하며, 모델 호출·색인 생성은 하지 않습니다. 초기화 실패와 취소도 그대로 전파합니다.
    - 반환 스트림과 진행 중인 Core 턴은 이 블록을 나가기 전에 정리해야 합니다.
    """
    if settings is None:
        # 환경 설정을 읽는 중에도 전역 플래그가 이 인스턴스의 재정렬 검증을 켜지 않도록 합니다.
        settings = RagSettings.from_env({**os.environ, "RAG_RERANK_ENABLED": "false"})
    settings = replace(settings, rerank_enabled=rerank_enabled,
                       reranker_model=(settings.reranker_model or cohere.DEFAULT_MODEL)
                       if rerank_enabled else settings.reranker_model)
    if rerank_enabled and not settings.reranker_api_key.strip():
        raise RagConfigurationError("Cohere 재정렬에는 RAG_RERANKER_API_KEY가 필요합니다.")

    async with httpx.AsyncClient(
        timeout=settings.timeout_seconds, follow_redirects=False,
        limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
    ) as client:
        processor = KiwiTextProcessor() if settings.retrieval_mode != RetrievalMode.DENSE else None
        service = build_rag_service(settings, client=client, artwork_to_record_ids=artwork_to_record_ids,
                                    lexical_processor=processor,
                                    reranker=CohereReranker(settings, client) if rerank_enabled else None)
        
        async with asyncio.timeout(settings.timeout_seconds):
            if settings.retrieval_mode in (RetrievalMode.DENSE, RetrievalMode.HYBRID):
                await QdrantDenseStore(settings, client).check_collection()
            if settings.retrieval_mode in (RetrievalMode.BM25, RetrievalMode.HYBRID):
                await QdrantBM25Store(settings, client, lexical_processor=processor).check_collection()
                
        yield service
