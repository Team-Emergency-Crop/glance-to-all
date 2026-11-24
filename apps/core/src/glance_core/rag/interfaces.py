"""
SDK와 무관한 비동기 어댑터 계약입니다.

모든 외부 호출은 이 경계를 통해 주입하고, 구현체는 CancelledError를 삼키지 않아야 합니다.
클라이언트의 생성·종료는 주입한 쪽이 소유하며 한 턴 종료가 공유 클라이언트를 닫지 않습니다.
"""

from collections.abc import AsyncIterator, Sequence
from typing import Protocol

from .schemas import Decision, Evidence, RagRequest, RetrievalResult, RetrievalScope


class ArtworkResolver(Protocol):
    """
    Core의 확정 작품 ID를 카탈로그의 KB record_ids로 연결합니다.
    """

    def resolve(self, artwork_id: str) -> RetrievalScope | None:
        """
        미등록 작품은 None. 문자열이 같다고 자동 매핑하지 않습니다.
        """
        ...


class RoomScopeResolver(Protocol):
    """현재 작품의 KB 연결로 전시실을 조회하며 현재 작품 ID는 유지합니다."""

    async def resolve(self, scope: RetrievalScope) -> RetrievalScope:
        """위치 누락·불일치와 조회 오류를 전파하며 검색 범위를 임의로 넓히지 않습니다."""
        ...


class DecisionModel(Protocol):
    """
    공통 판단자 Jev의 어댑터 계약. 질문·작품·최근 대화를 입력으로 받습니다.
    """

    async def decide(self, request: RagRequest) -> Decision:
        """
        needs_retrieval과 needs_rewrite를 한 호출에서 판단하며 오류는 예외로 전달합니다.
        검색 필요성은 새 근거가 필요한지의 판단이며, KB에 정답이 있다는 보장이 아닙니다.
        공급자 SDK 호출/응답 오류는 RagAdapterError로 정규화해야 서비스가 기본 검색으로
        복구합니다. TimeoutError/OSError도 복구 대상이며 CancelledError는 그대로 전파합니다.
        """
        ...


class QueryRewriter(Protocol):
    """
    해결 가능한 지칭 대상을 보완하고 검색용 독립 질문을 만듭니다.
    """

    async def rewrite(self, request: RagRequest) -> str:
        """
        작품 ID를 변경하지 않으며 새로운 사실을 추측해서 추가하지 않습니다.
        """
        ...


class QueryEmbedder(Protocol):
    """
    현재 색인과 같은 모델·차원으로 검색 질의를 임베딩합니다.
    """

    async def embed(self, query: str) -> Sequence[float]:
        """
        질문 하나에 대응하는 Dense 벡터를 반환합니다.
        """
        ...


class DenseStore(Protocol):
    """
    Qdrant Dense 검색 어댑터. collection/model 호환성 확인은 구현체 책임입니다.
    """

    async def search(self, vector: Sequence[float], scope: RetrievalScope, limit: int) -> Sequence[Evidence]:
        """
        확정한 전시관·전시실 필터를 검색 시 적용한 뒤 관련도 순으로 반환합니다.
        """
        ...


class BM25Store(Protocol):
    """
    영속 BM25 색인 어댑터. 문서와 질의에 같은 토큰화 규칙을 적용합니다.
    """

    async def search(self, query: str, scope: RetrievalScope, limit: int) -> Sequence[Evidence]:
        """
        Dense와 동일한 전시실 범위를 검색합니다. Dense 대체 호출을 하지 않습니다.
        """
        ...


class Reranker(Protocol):
    """
    검색 후보의 순서만 변경합니다. 새 청크나 수정된 근거를 만들지 않습니다.
    """

    async def rerank(self, query: str, candidates: Sequence[Evidence]) -> Sequence[Evidence]:
        """
        입력 후보의 부분집합을 관련도 순으로 반환합니다.
        """
        ...


class Retriever(Protocol):
    """
    선택한 검색 방식·결합·재정렬을 숨기는 서비스용 인터페이스입니다.
    """

    async def retrieve(self, query: str, scope: RetrievalScope, *, rerank_enabled: bool = False) -> Sequence[Evidence]:
        """
        최종 근거를 반환합니다. 빈 목록은 정상적인 근거 부족을 의미합니다.
        """
        ...


class AnswerGenerator(Protocol):
    """
    모든 정상 답변의 공통 생성기. 반환 문자열은 새 텍스트 조각입니다.
    """

    def stream(self, request: RagRequest, retrieval: RetrievalResult) -> AsyncIterator[str]:
        """
        원래 질문·전체 history·검색 상태·선택적인 근거로 답변을 생성합니다.
        검색을 생략하거나 근거가 없어도 안내를 생성하며 고정 답변으로 대체하지 않습니다.
        """
        ...


class TextModel(Protocol):
    """
    LLM 공급자 어댑터가 구현할 최소 스트리밍 경계
    """

    def stream(self, *, instructions: str, input_text: str) -> AsyncIterator[str]:
        """
        프롬프트를 공급자 API로 전달하고 delta만 반환합니다.
        """
        ...
