"""
설정에 따라 검색·RRF 결합·reranking을 수행하는 공급자 독립 검색기입니다.

실제 Qdrant/BM25 SDK 호출은 주입한 Store가 담당합니다. 이 모듈은 선택한
경로만 실행하며, 모든 경로의 검색 범위와 근거 계약을 동일하게 검사합니다.
BM25 색인이 없을 때 Dense로 조용히 대체하지 않습니다.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping, Sequence
from dataclasses import replace
from numbers import Real

from .config import RagConfigurationError, RagSettings, RetrievalMode
from .interfaces import BM25Store, DenseStore, QueryEmbedder, Reranker
from .schemas import Evidence, RagAdapterError, RetrievalScope
from .trace import TraceObserver, evidence_data, observe, observe_stage


class StaticArtworkResolver:
    """
    명시적으로 전달된 카탈로그 사본에서 작품 ID와 KB ID를 연결합니다.

    개발·실험용 작은 매핑을 위한 구현입니다. 식별자가 우연히 같다는 이유로
    미등록 artwork_id를 record_id로 사용하지 않으며, 입력 배열도 복사합니다.
    """

    def __init__(self, mapping: Mapping[str, Sequence[str]]) -> None:
        """
        잘못된 카탈로그는 시작 시 거절하고 외부 변경과 분리해 보관합니다.
        """
        self._scopes: dict[str, RetrievalScope] = {}

        for artwork_id, record_ids in mapping.items():
            if not isinstance(artwork_id, str) or not artwork_id.strip():
                raise RagConfigurationError("카탈로그의 artwork_id는 빈 문자열일 수 없습니다")
            if isinstance(record_ids, (str, bytes)) or not isinstance(record_ids, Sequence):
                raise RagConfigurationError("카탈로그의 record_ids는 문자열 배열이어야 합니다")
            
            try:
                self._scopes[artwork_id] = RetrievalScope(artwork_id, tuple(record_ids))
            except ValueError as error:
                raise RagConfigurationError("카탈로그의 record_ids가 올바르지 않습니다") from error

    def resolve(self, artwork_id: str) -> RetrievalScope | None:
        """
        등록된 작품의 불변 검색 범위 또는 미매핑을 나타내는 None을 반환합니다.
        """
        return self._scopes.get(artwork_id)


def _same_content(left: Evidence, right: Evidence) -> bool:
    """
    검색기별 점수를 제외한 본문·메타데이터·출처가 모두 같은지 비교합니다.
    """
    return replace(left, score=None) == replace(right, score=None)


def _validated_results(
    rows: Sequence[Evidence], scope: RetrievalScope, *, limit: int,
) -> list[Evidence]:
    """
    어댑터 결과를 검증하고 같은 청크의 중복 순위를 한 건으로 정리합니다.

    필터 누출은 계약 오류로 처리합니다. 전시실 모드에서는 위치를 제한하고,
    전체 KB 모드에서도 근거 형식·중복·후보 수 검증은 유지합니다.
    """
    if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence):
        raise RagAdapterError("검색 어댑터는 Evidence 배열을 반환해야 합니다")
    
    if len(rows) > limit:
        raise RagAdapterError("검색 어댑터가 요청한 후보 수를 초과했습니다")
    
    unique: dict[str, Evidence] = {}

    for row in rows:
        if not isinstance(row, Evidence):
            raise RagAdapterError("검색 결과에 Evidence가 아닌 값이 있습니다")
        if not scope.accepts(row):
            raise RagAdapterError("검색 결과가 요청한 검색 범위를 벗어났습니다")
        previous = unique.get(row.chunk_id)
        if previous is not None and not _same_content(previous, row):
            raise RagAdapterError("같은 chunk_id의 검색 근거가 서로 다릅니다")
        # 첫 출현의 순위와 점수를 보존하며 중복으로 RRF 점수를 높이지 않는다.
        unique.setdefault(row.chunk_id, row)

    return list(unique.values())


def reciprocal_rank_fusion(
    rankings: Sequence[Sequence[Evidence]], *, k: int,
) -> list[Evidence]:
    """
    0부터 시작한 순위에 1/(k+rank)를 부여합니다. (동점은 chunk_id순)

    - raw Dense/BM25 점수를 더하지 않습니다.
    - 반환 score는 RRF 점수이며, 두 입력에 동시에 등장하는 청크도 한 번만 반환합니다.
    """
    if type(k) is not int or k < 1:
        raise RagConfigurationError("RRF k는 양의 정수여야 합니다")
    
    scores: dict[str, float] = {}
    evidence: dict[str, Evidence] = {}

    for ranking in rankings:
        seen: set[str] = set()
        for row in ranking:
            previous = evidence.get(row.chunk_id)
            if previous is not None and not _same_content(previous, row):
                raise RagAdapterError("검색기 사이에 같은 chunk_id의 내용 충돌이 있습니다")
            if row.chunk_id in seen:
                continue

            # 중복 후보를 제거한 순위로 계산하여 어댑터의 반복 결과에 영향받지 않음
            rank = len(seen)
            seen.add(row.chunk_id)
            evidence.setdefault(row.chunk_id, row)
            scores[row.chunk_id] = scores.get(row.chunk_id, 0.0) + 1.0 / (k + rank)

    return [
        replace(evidence[chunk_id], score=scores[chunk_id])
        for chunk_id in sorted(scores, key=lambda chunk_id: (-scores[chunk_id], chunk_id))
    ]


class ConfigurableRetriever:
    """
    Dense/BM25/Hybrid와 선택적 reranker를 공통 retrieve()로 제공한다.

    공급자 클라이언트는 caller가 소유한다. 요청마다 상태를 로컬 변수로
    유지하므로 같은 인스턴스로 여러 턴을 처리해도 질문·근거를 공유하지 않는다.
    """

    def __init__(
        self,
        settings: RagSettings,
        *,
        embedder: QueryEmbedder | None = None,
        dense_store: DenseStore | None = None,
        bm25_store: BM25Store | None = None,
        reranker: Reranker | None = None,
        observer: TraceObserver | None = None,
    ) -> None:
        """
        실제로 사용할 경로의 의존성이 모두 있는지 먼저 검사합니다.
        """
        if settings.retrieval_mode in (RetrievalMode.DENSE, RetrievalMode.HYBRID):
            if embedder is None or dense_store is None:
                raise RagConfigurationError("Dense 검색에는 embedder와 dense_store가 필요합니다")
            
        if settings.retrieval_mode in (RetrievalMode.BM25, RetrievalMode.HYBRID):
            if bm25_store is None:
                raise RagConfigurationError("BM25 검색에는 bm25_store와 준비된 색인이 필요합니다")
            
        if settings.rerank_enabled and reranker is None:
            raise RagConfigurationError("재정렬 활성화에는 reranker가 필요합니다")
        
        self.settings = settings
        self.embedder = embedder
        self.dense_store = dense_store
        self.bm25_store = bm25_store
        self.reranker = reranker
        self.observer = observer

    async def _dense(self, query: str, scope: RetrievalScope) -> list[Evidence]:
        """
        Query embedding을 검증한 뒤 Dense 검색을 실행합니다.
        - 두 호출의 제한 시간은 각각 적용합니다.
        """
        assert self.embedder is not None and self.dense_store is not None

        with observe_stage(self.observer, "embedding"):
            vector = await asyncio.wait_for(
                self.embedder.embed(query), timeout=self.settings.timeout_seconds,
            )
            if isinstance(vector, (str, bytes)) or not isinstance(vector, Sequence):
                raise RagAdapterError("질의 임베딩은 숫자 배열이어야 합니다")
            if len(vector) != self.settings.embedding_dimensions:
                raise RagAdapterError("질의 임베딩 차원이 색인 설정과 다릅니다")
            if any(isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value) for value in vector):
                raise RagAdapterError("질의 임베딩에는 유한한 숫자만 허용합니다")
            if not any(value != 0 for value in vector):
                raise RagAdapterError("질의 임베딩은 영벡터일 수 없습니다")
        
        # 입력 벡터가 변경될 가능성을 차단하고 표준 float로 어댑터에 전달한다.
        with observe_stage(self.observer, "dense_search"):
            rows = await asyncio.wait_for(
                self.dense_store.search(tuple(float(value) for value in vector), scope, self.settings.dense_candidates),
                timeout=self.settings.timeout_seconds,
            )
            result = _validated_results(rows, scope, limit=self.settings.dense_candidates)
        observe(self.observer, "retrieval_branch", branch="dense", query=query, candidates=evidence_data(result))
        return result

    async def _bm25(self, query: str, scope: RetrievalScope) -> list[Evidence]:
        """
        Dense 임베딩 API를 거치지 않고 BM25 어댑터에 query를 전달합니다.
        """
        assert self.bm25_store is not None
        rows = await asyncio.wait_for(
            self.bm25_store.search(query, scope, self.settings.bm25_candidates),
            timeout=self.settings.timeout_seconds,
        )

        result = _validated_results(rows, scope, limit=self.settings.bm25_candidates)
        observe(self.observer, "retrieval_branch", branch="bm25", query=query, candidates=evidence_data(result))
        return result

    async def _hybrid(self, query: str, scope: RetrievalScope) -> list[Evidence]:
        """
        두 검색을 병렬로 실행하며 한 쪽의 실패·취소 시 다른 작업까지 정리합니.
        """
        tasks = [
            asyncio.create_task(self._dense(query, scope)),
            asyncio.create_task(self._bm25(query, scope)),
        ]

        try:
            rankings = await asyncio.gather(*tasks)
        except BaseException:
            # CancelledError도 전파하지만 생성한 자식 task를 남겨 두지 않는다.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        with observe_stage(self.observer, "fusion"):
            result = reciprocal_rank_fusion(rankings, k=self.settings.rrf_k)
        observe(self.observer, "retrieval_fusion", candidates=evidence_data(result),
                rrf_k=self.settings.rrf_k, rank_base=0)
        return result

    async def retrieve(self, query: str, scope: RetrievalScope, *, rerank_enabled: bool | None = None) -> tuple[Evidence, ...]:
        """
        Search → Reranking(Optional) → 최종 개수 제한 순서로 근거를 반환합니다.
        """
        if not isinstance(query, str) or not query.strip():
            raise ValueError("검색 질의가 비어 있습니다")
        if not isinstance(scope, RetrievalScope):
            raise TypeError("scope는 RetrievalScope여야 합니다")
        if scope.search_scope != self.settings.search_scope:
            scope = replace(scope, search_scope=self.settings.search_scope)
        
        query = query.strip()
        mode = self.settings.retrieval_mode

        if mode is RetrievalMode.DENSE:
            candidates = await self._dense(query, scope)
        elif mode is RetrievalMode.BM25:
            candidates = await self._bm25(query, scope)
        else:
            candidates = await self._hybrid(query, scope)

        observe(self.observer, "retrieval_candidates", mode=mode.value,
                candidates=evidence_data(candidates))
        
        if rerank_enabled is None:
            rerank_enabled = self.settings.rerank_enabled
        if rerank_enabled and candidates:
            if self.reranker is None:
                raise RagConfigurationError("재정렬 활성화에는 reranker가 필요합니다")

            shortlist = tuple(candidates[:self.settings.rerank_candidates])
            with observe_stage(self.observer, "reranking"):
                reranked = await asyncio.wait_for(
                    self.reranker.rerank(query, shortlist), timeout=self.settings.timeout_seconds,
                )
                candidates = self._validate_reranking(shortlist, reranked, scope)
            
        return tuple(candidates[:self.settings.final_k])

    @staticmethod
    def _validate_reranking(
        original: Sequence[Evidence], reranked: Sequence[Evidence], scope: RetrievalScope,
    ) -> list[Evidence]:
        """
        새 청크·변조된 본문·중복 출력을 거절하고, 새 similarity score는 허용합니다.
        """
        result = _validated_results(reranked, scope, limit=len(original))
        if len(result) != len(reranked):
            raise RagAdapterError("reranker가 같은 청크를 중복 반환했습니다")
        
        by_id = {row.chunk_id: row for row in original}
        for row in result:
            source = by_id.get(row.chunk_id)
            if source is None or not _same_content(source, row):
                raise RagAdapterError("reranker가 입력에 없는 근거를 만들거나 내용을 변경했습니다")
            
        return result
