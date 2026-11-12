"""
실제 RAG 조립과 Core RAG 인스턴스의 생성·종료.

Core는 open_rag()의 블록 안에서 서비스를 사용합니다. 실험실처럼 클라이언트
수명을 이미 관리하는 호출자는 build_rag_service()로 같은 어댑터를 조립합니다.
세션·턴·history와 진행 중인 작업의 종료 정책은 호출자가 소유합니다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager

import httpx

from .adapters import JevDecisionModel, OpenAIQueryEmbedder, OpenAITextModel, QdrantBM25Store, QdrantDenseStore, QdrantRoomScopeResolver
from .config import RagConfigurationError, RagSettings, RetrievalMode, RewriteMode
from .llm import PromptAnswerGenerator, PromptQueryRewriter
from .lexical import KiwiTextProcessor
from .retriever import ConfigurableRetriever, StaticArtworkResolver
from .service import RagService
from .trace import TraceObserver


def build_retriever(settings: RagSettings, *, client: httpx.AsyncClient,
                    observer: TraceObserver | None = None, lexical_processor=None) -> ConfigurableRetriever:
    """운영·평가가 공유하는 검색기. 검색 전용 실행은 생성·판단 키를 요구하지 않습니다."""
    if settings.rerank_enabled:
        raise RagConfigurationError("실제 검색 조립은 재정렬 끔만 지원합니다")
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
        observer=observer,
    )


def build_rag_service(
    settings: RagSettings,
    *,
    client: httpx.AsyncClient,
    artwork_to_record_ids: Mapping[str, Sequence[str]],
    observer: TraceObserver | None = None,
    lexical_processor=None,
) -> RagService:
    """
    주입된 클라이언트로 선택한 검색 서비스를 조립합니다. 외부 호출이나 종료는 하지 않습니다.

    조건부 정책·재작성은 설정에 따라 기존 어댑터를 연결합니다. collection 검사는
    호출자가 실행 전에 수행하며, 한 턴의 취소로 공유 클라이언트를 닫지 않습니다.
    """
    if settings.rerank_enabled:
        raise RagConfigurationError("실제 RAG 조립은 재정렬 끔만 지원합니다")
    if not artwork_to_record_ids:
        raise RagConfigurationError("확정한 작품과 KB record_ids의 매핑이 필요합니다")
    resolver = StaticArtworkResolver(artwork_to_record_ids)
    dense = settings.retrieval_mode in (RetrievalMode.DENSE, RetrievalMode.HYBRID)
    required = {"RAG_LLM_API_KEY": settings.llm_api_key}

    if dense:
        required["RAG_EMBEDDING_API_KEY"] = settings.embedding_api_key
        
    if settings.requires_decision:
        required["RAG_DECISION_API_KEY"] = settings.decision_api_key
    missing = [name for name, value in required.items() if not isinstance(value, str) or not value.strip()]
    if missing:
        raise RagConfigurationError("필수 RAG 설정 누락: " + ", ".join(missing))
    if client.is_closed:
        raise RagConfigurationError("RAG 조립에는 열린 HTTP 클라이언트가 필요합니다")

    retriever = build_retriever(settings, client=client, observer=observer,
                                lexical_processor=lexical_processor)
    return RagService(
        settings, resolver=resolver, retriever=retriever,
        room_resolver=QdrantRoomScopeResolver(settings, client),
        generator=PromptAnswerGenerator(OpenAITextModel(settings, client), observer=observer),
        decision_model=JevDecisionModel(settings, client) if settings.requires_decision else None,
        rewriter=PromptQueryRewriter(
            OpenAITextModel(settings, client, model=settings.rewrite_model), observer=observer,
        ) if settings.rewrite_mode != RewriteMode.OFF else None,
        observer=observer,
    )


@asynccontextmanager
async def open_rag(
    artwork_to_record_ids: Mapping[str, Sequence[str]],
    *,
    settings: RagSettings | None = None,
) -> AsyncIterator[RagService]:
    """
    실험실과 같은 공통 workflow를 조립하고 블록 종료 시 소유한 HTTP 클라이언트를 닫습니다.

    - 설정을 생략하면 RAG_* 환경변수를 읽습니다.
    - Dense·BM25·Hybrid 검색 방식, always/conditional 검색 정책과 off/always/conditional 재작성을 조합합니다.
    - 조건부 정책이 하나라도 있으면 Jev 판단과 RAG_DECISION_API_KEY가 필요합니다.
    - 지원 여부와 필수 키 검사는 build_rag_service()에 공통으로 맡깁니다.
    - 시작 시 기존 collection만 조회하며, 모델 호출·색인 생성은 하지 않습니다. 초기화 실패와 취소도 그대로 전파합니다.
    - 반환 스트림과 진행 중인 Core 턴은 이 블록을 나가기 전에 정리해야 합니다.
    """
    if settings is None:
        settings = RagSettings.from_env()

    async with httpx.AsyncClient(
        timeout=settings.timeout_seconds, follow_redirects=False,
        limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
    ) as client:
        processor = KiwiTextProcessor() if settings.retrieval_mode != RetrievalMode.DENSE else None
        service = build_rag_service(settings, client=client, artwork_to_record_ids=artwork_to_record_ids,
                                    lexical_processor=processor)
        
        async with asyncio.timeout(settings.timeout_seconds):
            if settings.retrieval_mode in (RetrievalMode.DENSE, RetrievalMode.HYBRID):
                await QdrantDenseStore(settings, client).check_collection()
            if settings.retrieval_mode in (RetrievalMode.BM25, RetrievalMode.HYBRID):
                await QdrantBM25Store(settings, client, lexical_processor=processor).check_collection()
                
        yield service
