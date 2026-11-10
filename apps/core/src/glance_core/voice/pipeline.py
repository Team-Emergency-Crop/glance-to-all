"""텍스트 수신·구절화와 TTS 오디오 수신을 유한 큐로 연결한다."""

import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import TypeVar

from .audio import AudioFileResult
from .phrases import PhraseSettings, iter_phrases


@dataclass(frozen=True)
class SynthesizedPhrase:
    """한 구절 또는 구절 일부의 완성 WAV. index는 0부터 연속 증가한다."""

    index: int
    text: str
    audio: AudioFileResult


_T = TypeVar("_T")


async def _await_with_producer(
    operation: Awaitable[_T], producer: asyncio.Task[None],
) -> _T:
    """입력 실패를 큐 대기·TTS 합성 중에도 확인하고 진행 중 작업을 정리한다."""
    pending = asyncio.ensure_future(operation)
    try:
        if not producer.done():
            await asyncio.wait({pending, producer}, return_when=asyncio.FIRST_COMPLETED)
        # 두 작업이 함께 끝나도 입력 오류·취소를 우선해 새 결과를 내보내지 않는다.
        if producer.done():
            producer.result()
        return await pending
    except BaseException:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        raise


async def iter_speech(
    deltas: AsyncIterable[str],
    synthesize: Callable[[str], Awaitable[AudioFileResult]],
    settings: PhraseSettings | None = None,
    *,
    queue_size: int = 2,
) -> AsyncIterator[SynthesizedPhrase]:
    """완성 WAV를 반환하는 기존 호출부를 위한 구절 파이프라인."""
    async def stream(text: str) -> AsyncIterator[AudioFileResult]:
        yield await synthesize(text)

    async with aclosing(iter_streamed_speech(deltas, stream, settings, queue_size=queue_size)) as speech:
        async for phrase in speech:
            yield phrase


async def iter_streamed_speech(
    deltas: AsyncIterable[str],
    synthesize: Callable[[str], AsyncIterator[AudioFileResult]],
    settings: PhraseSettings | None = None,
    *,
    queue_size: int = 2,
) -> AsyncIterator[SynthesizedPhrase]:
    """구절 생산자와 TTS 소비자를 겹쳐 실행하고, 완성 WAV를 순서대로 반환한다.

    queue_size는 대기 구절 수의 상한이다. 합성 중 구절과 생산자 내부의 현재
    delta·미완성 버퍼·큐 삽입 대기는 별도다. 결과를 받는 쪽이 다음 값을 요청해야
    다음 TTS를 시작하므로 완성 오디오를 별도 큐에 계속 쌓지 않는다.

    정상 EOF는 잔여 구절까지 합성한다. 오류·취소·aclose는 입력과 진행 중 TTS를
    정리하고 남은 구절을 버린다. 중도 종료하는 호출부는 aclosing으로 감싸야 한다.
    주입한 synthesize의 클라이언트 수명과 세션·턴 유효성은 호출부가 관리한다.
    """
    if type(queue_size) is not int or queue_size <= 0:
        raise ValueError("queue_size는 1 이상의 정수여야 합니다.")
    queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=queue_size)

    async def produce() -> None:
        async with aclosing(iter_phrases(deltas, settings)) as phrases:
            async for phrase in phrases:
                await queue.put(phrase)
        # 정상 EOF에만 종료 표식을 넣는다. 실패는 producer task에서 직접 전달한다.
        await queue.put(None)

    producer = asyncio.create_task(produce())
    try:
        index = 0
        while True:
            phrase = await _await_with_producer(queue.get(), producer)
            if phrase is None:
                await producer
                return
            async with aclosing(synthesize(phrase)) as audio_stream:
                while True:
                    try:
                        audio = await _await_with_producer(anext(audio_stream), producer)
                    except StopAsyncIteration:
                        break
                    yield SynthesizedPhrase(index=index, text=phrase, audio=audio)
                    index += 1
    finally:
        producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)
