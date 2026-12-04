"""테스트 전용 가짜 RAG. 운영 코드(main.py)에서는 쓰지 않고, 테스트가 app.state.rag에 직접 주입한다."""

from collections.abc import AsyncIterator

from glance.v1 import common_pb2

from glance_core.orchestration.rag_port import (
    ArtworkIdentificationRequired, InsufficientEvidence, RagEvent, SourcesFound, TextDelta,
)


class FakeRag:
    """고정 문장을 여러 TextDelta로 내보낸 뒤 SourcesFound로 끝낸다."""

    DELTAS = (
        "이 작품은 ", "부드러운 색감과 ", "섬세한 붓질이 ",
        "돋보이는 그림입니다. ", "화면 중앙의 인물에 ", "시선이 모입니다.",
    )
    SOURCES = ["fake-source-1", "fake-source-2"]

    def __init__(self, insufficient: bool = False, unidentified: bool = False) -> None:
        self.insufficient = insufficient
        self.unidentified = unidentified

    async def stream_answer(
        self, context: common_pb2.TurnContext, question: str, *, is_auto_commentary: bool = False,
    ) -> AsyncIterator[RagEvent]:
        if self.unidentified:
            yield ArtworkIdentificationRequired()
            return
        if self.insufficient:
            yield InsufficientEvidence(reason="fake: 근거 부족")
            return
        for text in self.DELTAS:
            yield TextDelta(text)
        yield SourcesFound(list(self.SOURCES))
