"""제한된 메모리 세션과 실행 수명. 상세 기록은 스트림으로 전달하고 파일로 저장하지 않습니다."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from uuid import uuid4

import httpx
from glance.v1 import common_pb2

from glance_core.orchestration.turn_context import DialogueHistory, build_turn_context
from glance_core.orchestration.voice_turn import UNKNOWN_ARTWORK_MESSAGE
from .. import cohere
from ..adapters import OpenAITextModel, QdrantBM25Store, QdrantDenseStore, QdrantRoomScopeResolver
from ..config import RagConfigurationError, RagSettings, RetrievalMode, SearchScope
from ..lexical import KiwiTextProcessor, create_warmed_kiwi_processor
from ..prompt import ANSWER_INSTRUCTIONS, ANSWER_INSTRUCTIONS_FEW_SHOT, REWRITE_INSTRUCTIONS, answer_instructions_for_turn
from ..retriever import StaticArtworkResolver
from ..runtime import build_rag_service
from ..schemas import ArtworkIdentificationRequired, DisplaySummary, RagAdapterError, SourcesFound, TextDelta
from ..service import RagService
from ..trace import TraceObserver
from .scenarios import BY_ID, INTRO_QUESTION_TEMPLATE


ANSWER_PROMPTS = {
    "zero_shot": ANSWER_INSTRUCTIONS,
    "few_shot": ANSWER_INSTRUCTIONS_FEW_SHOT
}


class LabError(Exception):
    """
    실험 API에 전달할 제한된 공개 오류입니다.
    """

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class LabLimits:
    session_ttl: float = 1800
    max_sessions: int = 50
    max_active_runs: int = 4
    max_question_chars: int = 2000
    max_answer_chars: int = 12000
    run_timeout: float = 120
    queue_size: int = 128


@dataclass
class LabRun:
    run_id: str
    queue: asyncio.Queue
    started: float = field(default_factory=time.monotonic)
    seq: int = 0
    task: asyncio.Task | None = None
    terminal: dict | None = None
    delivered: bool = False
    timings: dict[str, dict] = field(default_factory=dict)
    pin_artwork_description: bool = False
    include_display_summary: bool = False
    unconfirmed_artwork: bool = False

    def event(self, kind: str, data: dict) -> dict:
        elapsed_ms = round((time.monotonic() - self.started) * 1000, 1)
        stage = data.get("stage")
        if kind == "stage_started" and stage in ("routing", "rewriting", "retrieval", "embedding", "dense_search",
                                                  "bm25_tokenization", "bm25_search", "fusion", "reranking", "generation"):
            self.timings[stage] = {"status": "running", "started_ms": elapsed_ms}
        elif kind == "stage_finished" and stage in self.timings:
            self.timings[stage].update(status=data["status"], duration_ms=data["duration_ms"])
        elif kind == "embedding_response" and "embedding" in self.timings:
            # 서버 처리 시간은 전체 Embedding 구간에 포함되는 보고값이며 별도 실행 단계가 아닙니다.
            # 취소로 이벤트 큐를 비워도 종료 snapshot과 JSONL에 이 값(null 포함)을 남깁니다.
            self.timings["embedding"]["openai_processing_ms"] = data.get("openai_processing_ms")

        if kind in ("run_finished", "run_error", "run_cancelled"):
            # 취소는 대기 큐를 비울 수 있으므로 최종 단계 시간은 종료 이벤트에도 보존합니다.
            timings = {name: dict(timing) for name, timing in self.timings.items()}
            for timing in timings.values():
                if timing["status"] == "running":
                    timing.update(status="cancelled" if kind == "run_cancelled" else "error",
                                  duration_ms=round(max(0, elapsed_ms - timing["started_ms"]), 1))
            data = {**data, "elapsed_ms": elapsed_ms, "timings": timings}

        value = {"run_id": self.run_id, "seq": self.seq, "type": kind, "elapsed_ms": elapsed_ms, "data": data}
        self.seq += 1
        
        return value


@dataclass
class LabSession:
    session_id: str
    artwork_id: str
    history: DialogueHistory = field(default_factory=DialogueHistory)
    touched: float = field(default_factory=time.monotonic)
    active: LabRun | None = None


def history_data(history: DialogueHistory) -> list[dict]:
    return [{"role": "user" if m.role == common_pb2.DIALOGUE_ROLE_USER else "assistant", "text": m.text}
            for m in history.snapshot()]


class LabRuntime:
    """
    Core lifespan이 소유하는 실험 상태. RAG 서비스나 공유 HTTP 클라이언트에 이력을 두지 않습니다.
    """

    def __init__(
            self,
            settings: RagSettings | None,
            *,
            client: httpx.AsyncClient | None = None,
            error: str | None = None,
            limits: LabLimits | None = None,
            service_factory: Callable | None = None,
            store=None,
            bm25_store=None,
            lexical_processor=None
        ):
        self.settings, self.client, self.error = settings, client, error
        self._prewarming = False
        self.limits = limits or LabLimits()
        self.sessions: dict[str, LabSession] = {}
        self.store = store if store is not None else (
            QdrantDenseStore(settings, client) if settings is not None and client is not None else None
        )
        # 모든 실험 세션이 기동 시 준비한 프로세서를 공유합니다.
        self.lexical_processor = lexical_processor if lexical_processor is not None else KiwiTextProcessor()
        self.bm25_store = bm25_store if bm25_store is not None else (
            QdrantBM25Store(
                settings,
                client,
                lexical_processor=self.lexical_processor
            )
            if settings is not None and client is not None else None
        )
        self.service_factory = service_factory or self._make_service
        self._sweeper: asyncio.Task | None = None
        self._closed = False

    @classmethod
    async def from_env(cls) -> LabRuntime:
        """
        설정 오류는 실험실에만 표시합니다. 생성·임베딩 API는 시작 시 호출하지 않습니다.
        """
        client = None
        try:
            settings = RagSettings.from_answer_env()
            processor = None
            if settings.llm_api_key:
                # 실험실은 기본 검색 방식과 관계없이 실행마다 BM25·Hybrid를 선택할 수 있습니다.
                try:
                    processor = await create_warmed_kiwi_processor()
                except (ImportError, OSError, ValueError, RuntimeError) as error:
                    # Dense는 계속 제공하고 BM25 요청 시 기존 토큰화 오류 처리 경로로 재시도합니다.
                    logging.getLogger(__name__).warning("Kiwi 워밍업 실패 (%s)", type(error).__name__)
            client = httpx.AsyncClient(timeout=settings.timeout_seconds, follow_redirects=False,
                                       limits=httpx.Limits(max_connections=16, max_keepalive_connections=8))
            return cls(settings, client=client, lexical_processor=processor)
        except (RagConfigurationError, ValueError):
            if client is not None:
                await client.aclose()
            return cls(None, error="RAG_* 설정 형식이나 폐기된 설정 이름을 확인하세요.")

    def start(self) -> None:
        if self._sweeper is None:
            self._sweeper = asyncio.create_task(self._expire_loop())

    async def _expire_loop(self) -> None:
        while True:
            await asyncio.sleep(30)
            self.expire_sessions()

    def expire_sessions(self) -> None:
        now = time.monotonic()
        for sid, session in list(self.sessions.items()):
            if session.active is None and now - session.touched >= self.limits.session_ttl:
                self.sessions.pop(sid, None)

    def get_session(self, sid: str) -> LabSession:
        self.expire_sessions()
        session = self.sessions.get(sid)
        if session is None:
            raise LabError(404, "실험 세션이 없거나 만료됐습니다. 새 대화를 시작하세요.")
        session.touched = time.monotonic()
        return session

    def create_session(self, artwork_id: str) -> dict:
        if artwork_id not in BY_ID:
            raise LabError(422, "시나리오에 등록된 작품을 선택하세요.")
        self.expire_sessions()
        if len(self.sessions) >= self.limits.max_sessions:
            raise LabError(429, "실험 세션 한도에 도달했습니다. 기존 대화를 종료한 뒤 다시 시도하세요.")
        sid = str(uuid4())
        self.sessions[sid] = LabSession(sid, artwork_id)
        return {"session_id": sid, "artwork": {"id": artwork_id, "title": BY_ID[artwork_id]["title"]},
                "history_limit": 8}

    async def delete_session(self, sid: str) -> None:
        session = self.sessions.pop(sid, None)
        if session is not None and session.active is not None:
            await self._cancel(session.active)

    async def _cancel(self, run: LabRun) -> None:
        if run.task is not None and not run.task.done():
            run.task.cancel()
            await asyncio.gather(run.task, return_exceptions=True)
        # task가 첫 실행 전에 취소되면 _produce의 finally에도 진입하지 않습니다.
        if not run.delivered:
            run.terminal = run.event("run_cancelled", {"status": "cancelled",
                "elapsed_ms": round((time.monotonic() - run.started) * 1000, 1)})
            while not run.queue.empty():
                run.queue.get_nowait()

    async def finish(self, run: LabRun) -> None:
        """
        HTTP 응답 종료 시 호출합니다. 생성 완료만으로 세션·동시 실행 슬롯을 풀지 않습니다.
        """
        await self._cancel(run)
        for session in self.sessions.values():
            if session.active is run:
                session.active = None
                session.touched = time.monotonic()

    async def cancel(self, sid: str, run_id: str) -> dict:
        session = self.get_session(sid)
        run = session.active
        # 늦은 중단 요청이 다음 실행을 취소하지 않도록 ID를 대조합니다.
        cancelled = run is not None and run.run_id == run_id
        if cancelled:
            await self._cancel(run)
        return {"cancelled": cancelled}

    async def prewarm(self, prompt_mode: str, generation_service_tier: str | None) -> dict:
        s = self.settings
        if self._closed or self.client is None or s is None or not s.cache_answers or not s.llm_api_key:
            raise LabError(503, "답변 프롬프트 캐시 설정과 생성 키를 확인하세요.")
        if self._prewarming:
            raise LabError(409, "프롬프트 예열이 진행 중입니다.")
        if generation_service_tier is not None:
            s = replace(s, generation_service_tier=generation_service_tier)
        model = OpenAITextModel.for_answer(s, self.client, ANSWER_PROMPTS[prompt_mode])
        self._prewarming = True
        try:
            async with asyncio.timeout(s.timeout_seconds):
                usage = await model.prewarm()
            return {"prompt_mode": prompt_mode, "requested_service_tier": s.generation_service_tier or None, **usage}
        except RagAdapterError as error:
            raise LabError(502, str(error)) from error
        except TimeoutError as error:
            raise LabError(504, "프롬프트 예열 시간이 초과됐습니다.") from error
        finally:
            self._prewarming = False

    def public_settings(self, settings: RagSettings | None = None) -> dict:
        s = settings or self.settings
        if s is None:
            return {}
        return {
            "embedding_model": s.embedding_model,
            "embedding_dimensions": s.embedding_dimensions,
            "llm_model": s.llm_model,
            "generation_service_tier": s.generation_service_tier or None,
            "generation_prompt_cache": s.cache_answers,
            "rewrite_model": s.rewrite_model,
            "rewrite_service_tier": s.rewrite_service_tier or None,
            "decision_model": s.decision_model,
            "collection": s.qdrant_collection,
            "retrieval_policy": s.retrieval_policy.value,
            "rewrite_mode": s.rewrite_mode.value,
            "retrieval_mode": s.retrieval_mode.value,
            "rerank_enabled": bool(settings and s.rerank_enabled),
            "reranker_model": s.reranker_model or cohere.DEFAULT_MODEL,
            "rerank_candidates": s.rerank_candidates,
            "search_scope": s.search_scope.value,
            "dense_candidates": s.dense_candidates,
            "bm25_candidates": s.bm25_candidates,
            "final_k": s.final_k,
            "rrf_k": s.rrf_k,
            "bm25_field": s.bm25_field,
            "bm25_k1": s.bm25_k1,
            "bm25_b": s.bm25_b,
            "min_decision_confidence": s.min_decision_confidence
        }

    @staticmethod
    def _candidate_limit(settings: RagSettings, mode: RetrievalMode) -> int:
        if mode == RetrievalMode.BM25:
            return settings.bm25_candidates
        
        if mode == RetrievalMode.HYBRID:
            return max(settings.dense_candidates, settings.bm25_candidates)
        
        return settings.dense_candidates

    def _configuration_error(self, mode: RetrievalMode) -> str | None:
        s = self.settings
        if self.error or s is None:
            return self.error or "RAG 실험실 설정이 없습니다."
        
        if not s.llm_api_key:
            return "답변 생성 API 키 설정이 필요합니다."
        
        if mode != RetrievalMode.BM25 and not s.embedding_api_key:
            return "Dense 검색에 필요한 임베딩 API 키 설정이 없습니다."
        
        return None

    def _collection_error(self, operation: str, error: Exception) -> LabError:
        # httpx 예외 원문에는 URL이 들어갈 수 있다. 어댑터의 정규화된 메시지와 상태코드만 공개한다.
        cause = error.__cause__
        if isinstance(cause, httpx.HTTPStatusError):
            status = cause.response.status_code
            hints = {
                401: "인증에 실패했습니다. RAG_QDRANT_API_KEY 설정을 확인하세요.",
                403: "접근이 거부됐습니다. Qdrant 읽기 권한을 확인하세요.",
                404: "요청 경로를 찾을 수 없습니다. 대상 Qdrant의 컬렉션 목록과 이름을 확인하세요.",
                429: "Qdrant 요청 한도에 도달했습니다.",
            }
            detail = f"HTTP {status} · " + hints.get(status, "Qdrant 요청이 실패했습니다. 서버 로그를 확인하세요.")
        elif isinstance(cause, httpx.ConnectTimeout):
            detail = "Qdrant 연결 시간이 초과됐습니다. 서비스 주소와 네트워크를 확인하세요."
        elif isinstance(error, TimeoutError) or isinstance(cause, httpx.TimeoutException):
            detail = "Qdrant 응답 대기 시간이 초과됐습니다."
        elif isinstance(cause, httpx.ConnectError):
            detail = "Qdrant에 연결하지 못했습니다. RAG_QDRANT_URL과 서비스 실행 상태, 네트워크를 확인하세요."
        elif isinstance(cause, httpx.RequestError):
            detail = "Qdrant와 통신하는 중 전송 오류가 발생했습니다."
        elif isinstance(error, RagAdapterError):
            detail = str(error)
        else:
            detail = "Qdrant 검색 설정이 올바르지 않습니다."
        collection = self.settings.qdrant_collection if self.settings else "미설정"
        return LabError(503, f"{operation} 실패 · 컬렉션 {collection} · {detail}")

    async def _check_collections(self, mode: RetrievalMode) -> dict:
        stores = {"dense": self.store} if mode == RetrievalMode.DENSE else {"bm25": self.bm25_store}
        if mode == RetrievalMode.HYBRID:
            stores = {"dense": self.store, "bm25": self.bm25_store}

        results = {}
        for branch, store in stores.items():
            try:
                if store is None:
                    raise RagAdapterError("검색 저장소가 설정되지 않았습니다.")
                results[branch] = await store.check_collection()
            except (RagAdapterError, RagConfigurationError, TimeoutError) as error:
                raise self._collection_error(f"{branch.upper()} 준비 상태 확인", error) from error

        return results

    async def status(self) -> dict:
        s = self.settings
        configured = {
            "embedding": bool(s and s.embedding_api_key),
            "llm": bool(s and s.llm_api_key),
            "decision": bool(s and s.decision_api_key),
            "reranker": bool(s and s.reranker_api_key)
        }
        async def inspect(mode: RetrievalMode) -> tuple[dict, dict | None]:
            try:
                if error := self._configuration_error(mode):
                    return {"ready": False, "error": error}, None
                
                async with asyncio.timeout(5):
                    result = await self._check_collections(mode)

                return {"ready": True, "error": None}, result[mode.value]
            
            except LabError as error:
                return {"ready": False, "error": str(error)}, None
            except TimeoutError as error:
                failure = self._collection_error(f"{mode.value.upper()} 준비 상태 확인", error)
                return {"ready": False, "error": str(failure)}, None

        # 한 검색 방식의 준비 실패가 다른 방식을 막지 않습니다. Hybrid는 둘 다 필요합니다.
        dense, bm25 = await asyncio.gather(inspect(RetrievalMode.DENSE), inspect(RetrievalMode.BM25))
        modes = {"dense": dense[0], "bm25": bm25[0]}
        modes["hybrid"] = {
            "ready": dense[0]["ready"] and bm25[0]["ready"],
            "error": dense[0]["error"] or bm25[0]["error"]
        }
        if s:
            for mode in RetrievalMode:
                modes[mode.value]["final_k_limit"] = self._candidate_limit(s, mode)

        default = modes[s.retrieval_mode.value if s else "dense"]
        return {
            **default,
            "modes": modes,
            "configured": configured,
            "settings": self.public_settings(),
            "collection": dense[1],
            "limits": asdict(self.limits)
        }

    async def documents(self, artwork_id: str) -> dict:
        if artwork_id not in BY_ID:
            raise LabError(404, "시나리오에 없는 작품입니다.")
        
        if self.store is None:
            raise LabError(503, self.error or "연결 자료 조회용 Qdrant 저장소가 설정되지 않았습니다.")
        
        scope = StaticArtworkResolver({artwork_id: (artwork_id,)}).resolve(artwork_id)
        try:
            async with asyncio.timeout(15):
                # Payload 조회에는 임베딩 키나 특정 검색 색인 계약이 필요하지 않습니다.
                # 존재하지 않는 collection의 scroll 오류는 아래에서 명시적으로 보고합니다.
                return await self.store.list_documents(scope)
            
        except (RagAdapterError, RagConfigurationError, TimeoutError) as error:
            raise self._collection_error(f"작품 {artwork_id} 연결 자료 조회", error) from error

    def start_run(
            self,
            sid: str,
            *,
            run_id: str,
            kind: str,
            question: str,
            preset: str,
            retrieval_mode: str = "dense",
            search_scope: str | None = None,
            rerank_enabled: bool = False,
            prompt_mode: str = "zero_shot",
            final_k: int | None = None,
            pin_artwork_description: bool = False,
            include_display_summary: bool = False,
            unconfirmed_artwork: bool = False,
            rewrite_service_tier: str | None = None,
            generation_service_tier: str | None = None,
        ) -> LabRun:
        session = self.get_session(sid)
        if self._closed:
            raise LabError(503, "실험실이 종료 중입니다.")
        
        if session.active is not None:
            raise LabError(409, "이 대화에서 실행 중인 요청을 먼저 종료하세요.")
        
        if sum(s.active is not None for s in self.sessions.values()) >= self.limits.max_active_runs:
            raise LabError(429, "동시 실행 한도에 도달했습니다. 잠시 후 다시 시도하세요.")
        
        rewrite_modes = {"baseline": "off", "conditional": "conditional", "always_rewrite": "always"}
        if kind not in ("intro", "question") or preset not in rewrite_modes:
            raise LabError(422, "실행 종류 또는 프리셋이 올바르지 않습니다.")
        
        if kind == "intro" and unconfirmed_artwork:
            raise LabError(422, "작품 미확정은 질문에서만 선택할 수 있습니다.")
        
        if prompt_mode not in ANSWER_PROMPTS:
            raise LabError(422, "답변 프롬프트는 zero_shot 또는 few_shot이어야 합니다.")
        try:
            mode = RetrievalMode(retrieval_mode)
        except ValueError as error:
            raise LabError(422, "검색 방식은 dense, bm25, hybrid 중 하나여야 합니다.") from error
        try:
            scope = SearchScope(search_scope) if search_scope is not None else None
        except (ValueError, TypeError) as error:
            raise LabError(422, "검색 범위는 room, corpus 중 하나여야 합니다.") from error
        
        # 사전 해설 미적중 시 실시간 검색에 사용할 질문에는 작품 제목을 넣습니다.
        question = (INTRO_QUESTION_TEMPLATE.format(title=BY_ID[session.artwork_id]["title"])
                    if kind == "intro" else question.strip())
        if not question or len(question) > self.limits.max_question_chars:
            raise LabError(422, "질문은 1~2000자여야 합니다.")
        
        s = self.settings
        if error := self._configuration_error(mode):
            raise LabError(503, error)
        
        conditional = kind == "question" and preset == "conditional"
        if conditional and not s.decision_api_key:
            raise LabError(503, "조건부 실행에는 Jev API 키 설정이 필요합니다.")
        
        if rerank_enabled and not s.reranker_api_key:
            raise LabError(503, "Cohere 재정렬에는 RAG_RERANKER_API_KEY 설정이 필요합니다.")
        
        limit = self._candidate_limit(s, mode)
        if rerank_enabled:
            limit = min(limit, s.rerank_candidates)
        if final_k is None:
            final_k = min(s.final_k, limit)
        elif type(final_k) is not int or not 1 <= final_k <= limit:
            raise LabError(422, f"최종 근거 수는 1~{limit} 사이의 정수여야 합니다.")
        
        settings = replace(
            s,
            retrieval_policy="conditional" if conditional else "always",
            rewrite_mode=rewrite_modes[preset] if kind == "question" else "off",
            rewrite_service_tier=s.rewrite_service_tier if rewrite_service_tier is None else rewrite_service_tier,
            generation_service_tier=s.generation_service_tier if generation_service_tier is None else generation_service_tier,
            retrieval_mode=mode,
            search_scope=s.search_scope if scope is None else scope,
            rerank_enabled=rerank_enabled,
            reranker_model=s.reranker_model or cohere.DEFAULT_MODEL,
            final_k=final_k
        )
        run = LabRun(
            run_id,
            asyncio.Queue(maxsize=self.limits.queue_size),
            pin_artwork_description=pin_artwork_description,
            include_display_summary=include_display_summary,
            unconfirmed_artwork=unconfirmed_artwork
        )
        session.active = run
        run.task = asyncio.create_task(self._produce(session, run, settings, kind, question, prompt_mode))
        return run

    def _make_service(
            self,
            settings: RagSettings,
            observer: TraceObserver,
            prompt_mode: str
        ) -> RagService:
        assert self.client is not None
        return build_rag_service(
            settings,
            client=self.client,
            artwork_to_record_ids={key: (key,) for key in BY_ID},
            observer=observer,
            lexical_processor=self.lexical_processor,
            answer_instructions=ANSWER_PROMPTS[prompt_mode],
        )

    async def _produce(
            self,
            session: LabSession,
            run: LabRun,
            settings: RagSettings,
            kind: str,
            question: str,
            prompt_mode: str
        ) -> None:
        first_text_ms = None
        answer: list[str] = []
        length = 0
        terminal_kind, terminal_data = "run_error", {"status": "error", "message": "실행이 종료되지 않았습니다."}

        def observer(event_type: str, data: dict) -> None:
            # 상세 기록을 무제한 적재하지 않습니다. 느린 소비자는 실행을 종료합니다.
            run.queue.put_nowait(run.event(event_type, data))

        try:
            async with asyncio.timeout(self.limits.run_timeout):
                artwork = None if run.unconfirmed_artwork else common_pb2.ArtworkRef(
                    artwork_id=session.artwork_id,
                    title=BY_ID[session.artwork_id]["title"],
                )
                context = build_turn_context(session.session_id, run.run_id, artwork, 1, session.history)
                observer(
                    "run_started", {
                        "session_id": session.session_id,
                        "kind": kind,
                        "question": question,
                        "artwork": {"id": artwork.artwork_id, "title": artwork.title} if artwork is not None else None,
                        "history": history_data(session.history),
                        "settings": {
                            **self.public_settings(settings),
                            "prompt_mode": prompt_mode,
                            "pin_artwork_description": run.pin_artwork_description,
                            "include_display_summary": run.include_display_summary,
                        },
                        "started_at": datetime.now(timezone.utc).isoformat(),
                        "prompt_sha256": {
                            "answer": hashlib.sha256(answer_instructions_for_turn(
                                ANSWER_PROMPTS[prompt_mode], run.include_display_summary,
                            ).encode()).hexdigest(),
                            "rewrite": hashlib.sha256(REWRITE_INSTRUCTIONS.encode()).hexdigest()
                        }
                    }
                )
                if kind == "question":
                    session.history.add_user(question)

                collection = await self._check_collections(settings.retrieval_mode)
                observer(
                    "collection", {
                        "collection": settings.qdrant_collection,
                        "info": collection
                    }
                )
                service = self.service_factory(settings, observer, prompt_mode)
                if run.pin_artwork_description:
                    resolver = QdrantRoomScopeResolver(settings, self.client)
                    service.load_pinned_descriptions = resolver.resolve_with_descriptions
                
                identification_required = False
                async with aclosing(service.stream_answer(
                    context, question, is_auto_commentary=(kind == "intro"), rerank_enabled=settings.rerank_enabled,
                    include_display_summary=run.include_display_summary,
                )) as stream:
                    async for event in stream:
                        if isinstance(event, ArtworkIdentificationRequired):
                            identification_required = True
                            break

                        if isinstance(event, TextDelta):
                            length += len(event.text)
                            if length > self.limits.max_answer_chars:
                                raise RagAdapterError("답변 길이 제한을 초과했습니다.")
                            
                            if first_text_ms is None:
                                first_text_ms = round((time.monotonic() - run.started) * 1000, 1)
                            
                            answer.append(event.text)
                            await run.queue.put(run.event("text_delta", {"text": event.text}))
                        elif isinstance(event, SourcesFound):
                            await run.queue.put(run.event("sources", {"sources": event.sources}))
                        elif isinstance(event, DisplaySummary):
                            await run.queue.put(run.event("display_summary", asdict(event)))
                
                text = "".join(answer).strip()
                history = history_data(session.history)
                if identification_required:
                    text = ""
                    result = {"outcome": "artwork_identification_required", "notice": UNKNOWN_ARTWORK_MESSAGE}
                elif text:
                    result = {}
                    history = (history + [{"role": "assistant", "text": text}])[-8:]
                else:
                    raise RagAdapterError("생성된 답변이 비어 있습니다.")
                
                terminal_kind, terminal_data = "run_finished", {
                    "status": "completed",
                    "answer": text,
                    "history": history,
                    **result,
                    "first_text_ms": first_text_ms
                }
        except asyncio.CancelledError:
            terminal_kind, terminal_data = "run_cancelled", {"status": "cancelled"}
        except TimeoutError:
            terminal_data = {"status": "error", "message": "RAG 실행 시간이 초과됐습니다."}
        except (RagAdapterError, LabError) as error:
            # 어댑터는 민감한 공급자 오류 본문을 제거한 메시지만 반환합니다.
            terminal_data = {"status": "error", "message": str(error)}
        except asyncio.QueueFull:
            terminal_data = {"status": "error", "message": "화면으로 결과를 전달하는 속도가 느려 실행을 종료했습니다."}
        except Exception:
            terminal_data = {"status": "error", "message": "RAG 실행 중 내부 오류가 발생했습니다."}
        finally:
            terminal_data["elapsed_ms"] = round((time.monotonic() - run.started) * 1000, 1)
            run.terminal = run.event(terminal_kind, terminal_data)
            session.touched = time.monotonic()

    async def events(self, run: LabRun) -> AsyncIterator[dict]:
        """
        소비자가 끊어지면 공급자 작업도 종료합니다. 정상 종료 표식은 큐 용량과 독립적입니다.
        """
        assert run.task is not None
        sent_seq = 0

        def outgoing(event: dict) -> dict:
            nonlocal sent_seq
            value = {**event, "seq": sent_seq}
            sent_seq += 1
            return value

        try:
            while True:
                if run.task.done() and run.queue.empty():
                    if run.terminal is not None:
                        terminal = run.terminal
                        yield outgoing(terminal)
                        # 소비자가 완료 이벤트를 전송한 다음에만 정상 답변을 이력에 반영합니다.
                        if run.terminal is terminal:
                            if terminal["type"] == "run_finished" and terminal["data"]["answer"]:
                                for session in self.sessions.values():
                                    if session.active is run:
                                        session.history.add_assistant(terminal["data"]["answer"])
                            run.delivered = True
                    return
                
                pending = asyncio.create_task(run.queue.get())
                try:
                    await asyncio.wait((pending, run.task), return_when=asyncio.FIRST_COMPLETED)
                    if pending.done():
                        yield outgoing(pending.result())
                finally:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
        finally:
            await self.finish(run)

    async def aclose(self) -> None:
        self._closed = True
        if self._sweeper is not None:
            self._sweeper.cancel()
            await asyncio.gather(self._sweeper, return_exceptions=True)
            
        await asyncio.gather(*(self.delete_session(sid) for sid in list(self.sessions)))
        if self.client is not None:
            await self.client.aclose()
