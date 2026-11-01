"""Core가 RAG에 바라는 호출 모양과 가짜 구현.

성연님 rag/ 구현과 맞추기 전의 Core 쪽 제안이다. 실제 RAG와 시그니처·이벤트가
다르면 이 파일을 RAG 쪽에 맞춰 조정한다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Protocol

from glance.v1 import common_pb2


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class SourcesFound:
    sources: list[str]


@dataclass(frozen=True)
class InsufficientEvidence:
    """근거 부족. 오류가 아니라 정상 결과이다."""

    reason: str


RagEvent = TextDelta | SourcesFound | InsufficientEvidence


class RagAnswerer(Protocol):
    def stream_answer(
        self, context: common_pb2.TurnContext, question: str,
    ) -> AsyncIterator[RagEvent]:
        """질문에 대한 답변 이벤트를 스트리밍한다.

        작업 취소는 asyncio.CancelledError를 그대로 전파하는 방식이다.
        구현체는 이를 삼키거나 다른 예외로 바꾸지 않는다.
        """
        ...


class FakeRag:
    """고정 문장을 여러 TextDelta로 내보낸 뒤 SourcesFound로 끝낸다."""

    DELTAS = (
        "이 작품은 ", "부드러운 색감과 ", "섬세한 붓질이 ",
        "돋보이는 그림입니다. ", "화면 중앙의 인물에 ", "시선이 모입니다.",
    )
    SOURCES = ["fake-source-1", "fake-source-2"]

    def __init__(self, insufficient: bool = False) -> None:
        self.insufficient = insufficient

    async def stream_answer(
        self, context: common_pb2.TurnContext, question: str,
    ) -> AsyncIterator[RagEvent]:
        if self.insufficient:
            yield InsufficientEvidence(reason="fake: 근거 부족")
            return
        for text in self.DELTAS:
            yield TextDelta(text)
        yield SourcesFound(list(self.SOURCES))


async def text_deltas(
    events: AsyncIterator[RagEvent], on_insufficient: Callable[[], str],
) -> AsyncIterator[str]:
    """RagEvent 스트림에서 TextDelta 문자열만 내보낸다(iter_speech 입력용).

    InsufficientEvidence가 오면 on_insufficient()의 안내 문장을 한 번 내보내고 끝낸다.
    """
    async for event in events:
        if isinstance(event, TextDelta):
            yield event.text
        elif isinstance(event, InsufficientEvidence):
            yield on_insufficient()
            return
