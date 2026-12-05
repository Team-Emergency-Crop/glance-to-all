"""
Core의 RagAnswerer 계약을 지키는 설정 가능한 RAG workflow

Core의 session·작품·turn을 수정하지 않습니다. 자동 해설의 시작 조건도 Core 소유이며,
후속 Core가 같은 계약으로 명시적인 해설 질문을 전달하면 이 검색 흐름을 재사용합니다.
현재 코드는 공급자 SDK나 별도 자동 해설 이벤트를 만들지 않습니다.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, replace
from typing import Literal, overload

from glance.v1 import common_pb2

from .auto_commentary import PrecomputedIntro, PrecomputedIntroStore, load_precomputed_intros
from .config import RagConfigurationError, RagSettings, RetrievalPolicy, RewriteMode, SearchScope
from .interfaces import AnswerGenerator, ArtworkResolver, DecisionModel, QueryRewriter, Retriever, RoomScopeResolver
from .llm import close_stream
from .schemas import (
    AdditionalEvidenceScope, ArtworkIdentificationRequired, CoreRagEvent, Decision, DisplaySummary,
    Evidence, RagAdapterError, RagEvent, RagRequest, RetrievalResult, RetrievalScope, RetrievalStatus,
    SourcesFound, TextDelta,
)
from .trace import TraceObserver, evidence_data, observe, observe_stage

logger = logging.getLogger(__name__)

# 한 글자 앞을 확인해 delta 끝의 소수점과 닫는 따옴표를 보존한다.
# 존댓말 종결 뒤에는 모델이 다음 문장을 붙여 쓰더라도 경계를 찾는다.
_SENTENCE_END = re.compile(r"""[.!?。！？]+["'”’」』)]*(?=\s)|(?<=[다요죠까])[.!?。！？]+(?=[가-힣])""")


class RetrievalWorkflow:
    """
    운영 RAG와 평가가 공유하는 판단·재작성·검색 경계.
    """

    def __init__(
        self, settings: RagSettings,
        *,
        resolver: ArtworkResolver,
        retriever: Retriever,
        decision_model: DecisionModel | None = None,
        rewriter: QueryRewriter | None = None,
        observer: TraceObserver | None = None,
        room_resolver: RoomScopeResolver | None = None,
    ) -> None:
        """
        선택한 기능에 필요한 어댑터를 시작 시 확인합니다.
        - API 키 확인은 공급자 책임
        """
        self.settings = settings
        self.resolver = resolver
        self.retriever = retriever
        self.decision_model = decision_model
        self.rewriter = rewriter
        self.observer = observer
        self.room_resolver = room_resolver
        self.load_pinned_descriptions: Callable[
            [RetrievalScope],
            Awaitable[tuple[RetrievalScope, tuple[Evidence, ...]]]
        ] | None = None
        
        if settings.requires_decision and decision_model is None:
            raise RagConfigurationError("conditional 정책에는 Jev DecisionModel 어댑터가 필요합니다")
        
        if settings.rewrite_mode != RewriteMode.OFF and rewriter is None:
            raise RagConfigurationError("query rewriting 선택에는 QueryRewriter 어댑터가 필요합니다")

    async def _decisions(self, request: RagRequest) -> tuple[bool, bool]:
        """
        조건부 검색·재작성은 Jev 한 번의 판단을 공유합니다.
        각 작업은 불필요하다는 판단의 confidence가 기준값 이상일 때만 생략합니다.
        검색 생략 시 재작성도 생략하며, 고정 always/off 설정은 우선합니다.
        판단 오류에서는 검색하고 off가 아닌 재작성을 시도합니다. 취소는 그대로 전파합니다.
        """
        settings = self.settings

        def applied(
                search: bool,
                rewrite: bool,
                *,
                status: str,
                raw=None,
                reason=None,
                retrieval_reason: str,
                rewrite_reason: str
            ):
            observe(
                self.observer,
                "decision",
                status=status,
                raw_decision=raw,
                needs_retrieval=search,
                needs_rewrite=rewrite,
                reason=reason,
                retrieval_reason=retrieval_reason,
                rewrite_reason=rewrite_reason
            )
            return search, rewrite

        def conditional_action(required: bool, confidence: float) -> tuple[bool, str]:
            if required:
                return True, "decision_required"
            
            if confidence >= settings.min_decision_confidence:
                return False, "confident_skip"
            
            return True, "low_confidence"

        if not settings.requires_decision:
            return applied(
                True,
                settings.rewrite_mode == RewriteMode.ALWAYS,
                status="skipped",
                reason="fixed_policy",
                retrieval_reason="policy_always",
                rewrite_reason="policy_always" if settings.rewrite_mode == RewriteMode.ALWAYS else "policy_off"
            )

        assert self.decision_model is not None  # 시작 시 conditional 의존성을 검증했습니다.
        try:
            with observe_stage(self.observer, "routing"):
                decision = await asyncio.wait_for(self.decision_model.decide(request), settings.timeout_seconds)
                if not isinstance(decision, Decision):
                    raise RagAdapterError("판단 모델은 Decision을 반환해야 합니다")
                
        except asyncio.CancelledError:
            # 취소를 fallback으로 바꾸면 종료된 턴이 다시 검색을 시작할 수 있습니다.
            raise

        except (TimeoutError, OSError, RagAdapterError) as error:
            # 이 복구 정책은 판단 호출에만 적용합니다. 검색/재작성/생성 오류는 그대로 전파합니다.
            # 공급자 예외 본문에는 키/입력이 포함될 수 있으므로 종류만 기록합니다.
            logger.warning("RAG decision fallback: execute_enabled; error_type=%s; turn_id=%s",
                           type(error).__name__, request.turn_id)
            return applied(
                True,
                settings.rewrite_mode != RewriteMode.OFF,
                status="fallback",
                reason=f"decision_error:{type(error).__name__}",
                retrieval_reason="decision_error" if settings.retrieval_policy == RetrievalPolicy.CONDITIONAL else "policy_always",
                rewrite_reason=("decision_error" if settings.rewrite_mode == RewriteMode.CONDITIONAL
                                else "policy_always" if settings.rewrite_mode == RewriteMode.ALWAYS else "policy_off"),
            )

        if settings.retrieval_policy == RetrievalPolicy.ALWAYS:
            search, retrieval_reason = True, "policy_always"
        else:
            search, retrieval_reason = conditional_action(decision.needs_retrieval, decision.retrieval_confidence)

        if not search:
            rewrite, rewrite_reason = False, "retrieval_not_requested"
        elif settings.rewrite_mode == RewriteMode.OFF:
            rewrite, rewrite_reason = False, "policy_off"
        elif settings.rewrite_mode == RewriteMode.ALWAYS:
            rewrite, rewrite_reason = True, "policy_always"
        else:
            rewrite, rewrite_reason = conditional_action(decision.needs_rewrite, decision.rewrite_confidence)

        fallback = "low_confidence" in (retrieval_reason, rewrite_reason)
        if fallback:
            logger.info("RAG decision fallback: execute_uncertain; retrieval_reason=%s; rewrite_reason=%s; turn_id=%s",
                        retrieval_reason, rewrite_reason, request.turn_id)
            
        return applied(
            search,
            rewrite,
            status="fallback" if fallback else "applied",
            raw=asdict(decision),
            reason="low_confidence" if fallback else None,
            retrieval_reason=retrieval_reason,
            rewrite_reason=rewrite_reason
        )

    async def _prepare_scope(self, scope: RetrievalScope) -> tuple[RetrievalScope, tuple[Evidence, ...]]:
        pinned = ()
        if self.load_pinned_descriptions is not None:
            resolved, pinned = await self.load_pinned_descriptions(scope)
        elif scope.search_scope == SearchScope.ROOM and self.room_resolver is not None:
            resolved = await self.room_resolver.resolve(scope)
        else:
            return scope, pinned

        if (not isinstance(resolved, type(scope)) or resolved.artwork_id != scope.artwork_id
                or resolved.record_ids != scope.record_ids or resolved.search_scope != scope.search_scope
                or (scope.search_scope == SearchScope.ROOM and resolved.room is None)):
            raise RagAdapterError("전시실 조회가 현재 작품의 연결을 변경했거나 위치를 확정하지 못했습니다")
        
        return resolved, pinned

    async def _retrieve(self, request: RagRequest, rewrite: bool, *, rerank_enabled: bool) -> RetrievalResult:
        """
        검색 가능 여부와 결과를 생성 입력으로 정리합니다. 사용자용 문구는 만들지 않습니다.
        작품 미확정·매핑 누락은 명시적 상태로 전달하고, DB/API 실행 오류는 전파합니다.
        """
        def unavailable(reason: str) -> RetrievalResult:
            observe(
                self.observer,
                "rewrite",
                status="skipped",
                original_query=request.question,
                rewritten_query=None,
                query=None,
                reason=reason
            )
            observe(
                self.observer,
                "retrieval",
                status="unavailable",
                reason=reason,
                query=None,
                scope=None,
                evidence=[]
            )
            return RetrievalResult(RetrievalStatus.UNAVAILABLE, reason=reason)

        if not request.artwork_id or request.artwork_id.upper() == "UNKNOWN":
            return unavailable("unconfirmed_artwork")

        scope = self.resolver.resolve(request.artwork_id)
        if scope is None:
            return unavailable("unmapped_artwork")

        if scope.artwork_id != request.artwork_id:
            raise RagAdapterError("작품 resolver가 다른 작품의 범위를 반환했습니다")
        
        if scope.search_scope != self.settings.search_scope:
            scope = replace(scope, search_scope=self.settings.search_scope)

        query = request.question
        rewritten = None
        if rewrite:
            with observe_stage(self.observer, "rewriting"):
                rewritten = await asyncio.wait_for(self.rewriter.rewrite(request), self.settings.timeout_seconds)
                if not isinstance(rewritten, str):
                    raise RagAdapterError("재작성 결과는 문자열이어야 합니다")
                # 빈 결과는 원래 질문을 유지한다. 모델/네트워크 오류는 숨기지 않는다.
                query = rewritten.strip() or query

        observe(
            self.observer,
            "rewrite",
            status="applied" if rewrite else "skipped",
            original_query=request.question,
            rewritten_query=rewritten,
            query=query,
            reason=("empty_rewrite" if rewrite and not rewritten.strip() else None) if rewrite else "policy"
        )

        with observe_stage(self.observer, "retrieval"):
            async with asyncio.timeout(self.settings.timeout_seconds):
                scope, pinned = await self._prepare_scope(scope)
                search_scope = scope
                if pinned:
                    search_scope = AdditionalEvidenceScope(
                        scope.artwork_id,
                        scope.record_ids,
                        scope.room,
                        scope.search_scope,
                        excluded_chunk_ids=tuple(item.chunk_id for item in pinned),
                    )
                evidence = tuple(await self.retriever.retrieve(query, search_scope, rerank_enabled=rerank_enabled))
            result = RetrievalResult(
                RetrievalStatus.FOUND if pinned or evidence else RetrievalStatus.EMPTY,
                evidence,
                scope=scope,
                pinned_evidence=pinned
            )

            # 사용자 정의 Retriever에도 설정한 검색 범위의 검증을 동일하게 적용합니다.
            if any(not search_scope.accepts(item) for item in evidence) or any(not scope.accepts(item) for item in pinned):
                raise RagAdapterError("검색 범위 밖의 근거가 반환되었습니다")
            
        observe(
            self.observer,
            "retrieval",
            status=result.status.value,
            reason=result.reason,
            query=query,
            scope=asdict(scope),
            evidence=evidence_data(result.evidence),
            **({"pinned_evidence": evidence_data(pinned)} if self.load_pinned_descriptions is not None else {})
        )

        return result

    async def retrieve(
            self,
            request: RagRequest, 
            *,
            rerank_enabled: bool = False
        ) -> RetrievalResult:
        """
        판단·재작성·검색만 수행합니다. 답변 생성기와 사전 해설은 사용하지 않습니다.
        """
        needs_retrieval, rewrite = await self._decisions(request)
        if needs_retrieval:
            return await self._retrieve(request, rewrite, rerank_enabled=rerank_enabled)
        
        observe(
            self.observer,
            "rewrite",
            status="skipped",
            original_query=request.question,
            rewritten_query=None,
            query=None,
            reason="retrieval_not_requested"
        )
        observe(
            self.observer,
            "retrieval",
            status="not_requested",
            reason=None,
            query=None,
            scope=None,
            evidence=[]
        )
        return RetrievalResult(RetrievalStatus.NOT_REQUESTED)


class RagService(RetrievalWorkflow):
    """
    공통 검색 workflow에 사전 해설과 답변 생성을 연결합니다.
    """

    def __init__(
        self,
        settings: RagSettings,
        *,
        resolver: ArtworkResolver,
        retriever: Retriever,
        generator: AnswerGenerator,
        decision_model: DecisionModel | None = None,
        rewriter: QueryRewriter | None = None,
        observer: TraceObserver | None = None,
        room_resolver: RoomScopeResolver | None = None,
        intro_store: PrecomputedIntroStore | None = None,
    ) -> None:
        super().__init__(
            settings,
            resolver=resolver,
            retriever=retriever,
            decision_model=decision_model,
            rewriter=rewriter,
            observer=observer,
            room_resolver=room_resolver
        )
        self.generator = generator
        self.intro_store = intro_store

    async def _generate(
            self,
            request: RagRequest,
            retrieval: RetrievalResult
        ) -> AsyncIterator[TextDelta]:
        """
        하나의 producer task에서 공급자 스트림을 열고 읽고 닫습니다.

        Core Voice는 anext마다 다른 task를 사용하므로 공급자의 ContextVar/취소
        scope가 소비자 task를 따라 바뀌지 않게 합니다. 한 칸 큐로 읽기 선행을
        제한하고, 공급자 delta 대기에만 timeout을 적용합니다.
        """
        queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=1)

        async def produce() -> None:
            """
            정상 종료에만 표식을 넣고 오류는 task 결과를 통해 소비자에게 전달합니다.
            """
            with observe_stage(self.observer, "generation"):
                stream = self.generator.stream(request, retrieval)
                try:
                    while True:
                        try:
                            async with asyncio.timeout(self.settings.timeout_seconds):
                                delta = await anext(stream)
                        except StopAsyncIteration:
                            break
                        if not isinstance(delta, str):
                            raise RagAdapterError("생성기는 문자열 delta를 반환해야 합니다")
                        if delta:
                            await queue.put(delta)
                finally:
                    await close_stream(stream)
            await queue.put(None)

        producer = asyncio.create_task(produce())
        try:
            while True:
                pending = asyncio.create_task(queue.get())
                try:
                    await asyncio.wait((pending, producer), return_when=asyncio.FIRST_COMPLETED)
                    if producer.done():
                        # 실패 뒤 큐에 남은 부분 답변을 정상 결과처럼 내보내지 않음
                        producer.result()
                    delta = await pending
                finally:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

                if delta is None:
                    return

                yield TextDelta(delta)
        finally:
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)

    def _precomputed_intro(self, request: RagRequest) -> PrecomputedIntro | None:
        """
        실제 작품 매핑과 언어가 일치할 때만 저장 문안을 사용합니다.
        """
        reason = "unconfirmed_artwork"
        if request.artwork_id and request.artwork_id.upper() != "UNKNOWN":
            scope = self.resolver.resolve(request.artwork_id)
            reason = "unmapped_artwork"
            if scope is not None:
                if scope.artwork_id != request.artwork_id:
                    raise RagAdapterError("작품 resolver가 다른 작품의 범위를 반환했습니다")
                
                store = self.intro_store if self.intro_store is not None else load_precomputed_intros(self.settings.qdrant_collection)
                intro = store.get(request.artwork_id, request.language)
                reason = "not_prepared_for_artwork_or_language"
                if intro is not None:
                    if all(set(scope.record_ids).intersection(source.record_ids) for source in intro.sources):
                        observe(
                            self.observer,
                            "auto_commentary",
                            status="hit",
                            artwork_id=request.artwork_id,
                            language=request.language,
                            intro_version=intro.intro_version,
                            kb_version=intro.kb_version,
                            origin="precomputed"
                        )
                        return intro
                    
                    reason = "record_mapping_changed"

        observe(
            self.observer,
            "auto_commentary",
            status="miss",
            artwork_id=request.artwork_id,
            language=request.language,
            reason=reason,
            fallback="live_rag"
        )
        
        return None

    @overload
    def stream_answer(
        self, context: common_pb2.TurnContext,
        question: str,
        *,
        is_auto_commentary: bool = False,
        rerank_enabled: bool = False,
        include_display_summary: Literal[False] = False,
    ) -> AsyncIterator[CoreRagEvent | ArtworkIdentificationRequired]: ...

    @overload
    def stream_answer(
        self, context: common_pb2.TurnContext,
        question: str,
        *,
        is_auto_commentary: bool = False,
        rerank_enabled: bool = False,
        include_display_summary: bool,
    ) -> AsyncIterator[RagEvent]: ...

    async def stream_answer(
        self,
        context: common_pb2.TurnContext,
        question: str,
        *,
        is_auto_commentary: bool = False,
        rerank_enabled: bool = False,
        include_display_summary: bool = False,
    ) -> AsyncIterator[RagEvent]:
        """
        기본 호출은 기존 RAG를 사용하고 명시적인 자동 해설 요청만 사전 문안을 조회합니다.

        InsufficientEvidence는 Core에서 고정 안내문으로 대체되므로 발생시키지 않습니다.
        근거 부족도 LLM이 설명한 TextDelta로 반환합니다. 빈 질문은 무호출로 끝내고,
        CancelledError와 검색/생성 오류는 기존처럼 예외로 전파합니다.
        검색이 필요하지만 작품이 미확정이면 ArtworkIdentificationRequired 한 건으로 종료합니다.
        사전 문안 미존재·언어/매핑 불일치는 기존 RAG로 돌아갑니다. JSONL 손상은 오류입니다.
        """
        if type(is_auto_commentary) is not bool:
            raise TypeError("is_auto_commentary는 boolean이어야 합니다")
        
        if type(include_display_summary) is not bool:
            raise TypeError("include_display_summary는 boolean이어야 합니다")
        
        if type(rerank_enabled) is not bool:
            raise TypeError("rerank_enabled는 boolean이어야 합니다")
        
        request = RagRequest.from_core(context, question)
        if not request.question:
            return
        
        if not request.session_id or not request.turn_id:
            raise ValueError("Core의 session_id와 turn_id가 필요합니다")

        title = request.artwork_title.strip() or None
        if is_auto_commentary:
            intro = self._precomputed_intro(request)
            if intro is not None:
                # 출처는 이번 요청의 검색 결과가 아니라 저장 문안을 작성할 때 사용한 근거입니다.
                yield SourcesFound([source.label() for source in intro.sources])
                yield TextDelta(intro.text)
                if include_display_summary and intro.display_summary:
                    yield DisplaySummary(title, intro.display_summary)
                return

        retrieval = await self.retrieve(request, rerank_enabled=rerank_enabled)
        if retrieval.status == RetrievalStatus.UNAVAILABLE and retrieval.reason == "unconfirmed_artwork":
            yield ArtworkIdentificationRequired()
            return

        # 검색 생략·근거 없음·검색 불가에서는 새로운 출처를 주장하지 않습니다.
        if retrieval.status == RetrievalStatus.FOUND:
            yield SourcesFound([item.source_label() for item in retrieval.generation_evidence])
            
        if include_display_summary:
            request = replace(request, include_display_summary=True)
        first_sentence = "" if include_display_summary else None
        stream = self._generate(request, retrieval)

        try:
            async for event in stream:
                yield event
                if first_sentence is not None:
                    first_sentence += event.text
                    end = _SENTENCE_END.search(first_sentence)
                    if end:
                        yield DisplaySummary(title, " ".join(first_sentence[:end.end()].split()))
                        first_sentence = None
            # 종결부호 뒤에 공백 없이 정상 종료된 단문도 온전히 표시한다.
            if first_sentence and first_sentence.strip():
                yield DisplaySummary(title, " ".join(first_sentence.split()))
        finally:
            await close_stream(stream)
