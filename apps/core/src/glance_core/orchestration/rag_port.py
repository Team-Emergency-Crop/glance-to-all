"""Core가 RAG에 바라는 호출 모양과 이벤트 계약.

실제 구현은 glance_core.rag(open_rag)이며, rag/schemas.py가 이 파일의 이벤트 클래스를
그대로 재사용한다. 테스트용 가짜(FakeRag)는 tests/fake_rag.py에 있다.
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
        self, context: common_pb2.TurnContext, question: str, *, is_auto_commentary: bool = False,
    ) -> AsyncIterator[RagEvent]:
        """질문에 대한 답변 이벤트를 스트리밍한다.

        is_auto_commentary=True면 작품·언어가 일치하는 사전 해설을 먼저 쓸 수 있다(없으면 실시간 RAG).

        작업 취소는 asyncio.CancelledError를 그대로 전파하는 방식이다.
        구현체는 이를 삼키거나 다른 예외로 바꾸지 않는다.
        """
        ...


async def text_deltas(
    events: AsyncIterator[RagEvent],
    on_insufficient: Callable[[], str],
    on_sources: Callable[[list[str]], None] | None = None,
) -> AsyncIterator[str]:
    """RagEvent 스트림에서 TextDelta 문자열만 내보낸다(iter_speech 입력용).

    InsufficientEvidence가 오면 on_insufficient()의 안내 문장을 한 번 내보내고 끝낸다.
    SourcesFound는 on_sources가 있을 때만 그 콜백에 넘기고, 음성 출력에는 쓰지 않는다.
    """
    async for event in events:
        if isinstance(event, TextDelta):
            yield event.text
        elif isinstance(event, SourcesFound):
            if on_sources is not None:
                on_sources(list(event.sources))
        elif isinstance(event, InsufficientEvidence):
            yield on_insufficient()
            return
