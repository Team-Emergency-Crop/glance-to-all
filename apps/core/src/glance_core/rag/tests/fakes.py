"""
DB·외부 API 없이 분기와 Core 계약을 검사하는 기록 가능한 테스트 대역
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence

from glance.v1 import common_pb2

from glance_core.rag.schemas import Decision, Evidence, RagRequest, RetrievalResult, RetrievalScope


def make_context(artwork_id: str = "art-1", turn_id: str = "turn-1") -> common_pb2.TurnContext:
    """
    실제 protobuf 문맥을 만듭니다. KB ID와 artwork ID는 의도적으로 다르게 둡니다.
    """
    return common_pb2.TurnContext(
        ref=common_pb2.TurnRef(
            metadata=common_pb2.RequestMetadata(session_id="session-1", request_id="request-1"),
            turn_id=turn_id, artwork_context_version=1,
        ),
        artwork=common_pb2.ArtworkRef(artwork_id=artwork_id, title="청자로 만든 기와"),
        language="ko-KR",
    )


def make_evidence(chunk_id: str = "chunk-1", record_id: str = "759_9256") -> Evidence:
    """
    URL이 없는 정상 출처를 포함한 근거 fixture
    """
    return Evidence(
        chunk_id=chunk_id, parent_doc_id="exhibit:759_9256:description",
        text="고려 시대에 건물을 지을 때 사용한 청자 기와입니다.", title="청자로 만든 기와",
        doc_type="exhibit", source="국립중앙박물관", source_url=None, record_ids=(record_id,),
    )


class FakeDecisionModel:
    """
    설정한 판단을 반환하고 외부 판단 호출 횟수를 기록합니다.
    """

    def __init__(self, result: Decision = Decision()) -> None:
        """
        불변 판단 결과를 주입
        """
        self.result = result
        self.calls: list[RagRequest] = []

    async def decide(self, request: RagRequest) -> Decision:
        """
        실제 공급자 요청 없이 판단 결과를 반환
        """
        self.calls.append(request)
        return self.result


class FakeRewriter:
    """
    원래 입력과 재작성 호출 여부를 관찰합니다.
    """

    def __init__(self, text: str = "청자로 만든 기와의 용도는 무엇인가요?") -> None:
        """
        원하는 rewriting 결과를 설정
        """
        self.text = text
        self.calls: list[RagRequest] = []

    async def rewrite(self, request: RagRequest) -> str:
        """
        검색에만 사용할 문자열을 반환
        """
        self.calls.append(request)
        return self.text


class FakeRetriever:
    """
    DB 호출 대신 고정 근거를 돌려주고 질문·필터를 기록합니다.
    """

    def __init__(self, evidence: Sequence[Evidence] | None = None) -> None:
        """
        None은 기본 한 건, 빈 목록은 근거 부족으로 구분합니다.
        """
        self.evidence = tuple(evidence) if evidence is not None else (make_evidence(),)
        self.calls: list[tuple[str, RetrievalScope]] = []

    async def retrieve(self, query: str, scope: RetrievalScope, *, rerank_enabled: bool = False) -> Sequence[Evidence]:
        """
        호출이 전달한 작품 범위를 보존합니다.
        """
        self.calls.append((query, scope))
        return self.evidence


class FakeGenerator:
    """
    Text delta, 요청 snapshot, 스트림 정리를 확인하는 Generator
    """

    def __init__(self) -> None:
        """
        모든 관찰 기록은 테스트 인스턴스마다 분리합니다.
        """
        self.calls: list[tuple[RagRequest, RetrievalResult]] = []
        self.closed = False

    async def stream(self, request: RagRequest, retrieval: RetrievalResult) -> AsyncIterator[str]:
        """
        공통 생성 입력을 기록합니다. 고정 delta는 전송 검증용이며 답변 품질 판정은 하지 않습니다.
        """
        self.calls.append((request, retrieval))
        try:
            yield "고려 시대의 "
            yield "청자 기와입니다."
        finally:
            self.closed = True


class FakeTextModel:
    """
    작성된 프롬프트를 검사할 수 있는 Generator Model 대역
    """

    def __init__(self, deltas: tuple[str, ...] = ("답변", "입니다.")) -> None:
        """
        Generator delta를 설정하고 요청 원문을 기록합니다.
        """
        self.deltas = deltas
        self.calls: list[tuple[str, str]] = []
        self.closed = False

    async def stream(self, *, instructions: str, input_text: str) -> AsyncIterator[str]:
        """
        네트워크 없는 모델 계약
        """
        self.calls.append((instructions, input_text))
        try:
            for delta in self.deltas:
                yield delta
        finally:
            self.closed = True
