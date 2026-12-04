"""한국어 해설의 텍스트 조각을 TTS에 전달할 구절로 묶는다."""

import asyncio
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass
import math


_ENDINGS = frozenset(".!?。！？…\n")
_CLOSERS = frozenset(".!?。！？…\"'”’)]}」』〉》")
_SOFT_BREAKS = frozenset(",;:，；：")


@dataclass(frozen=True)
class PhraseSettings:
    """초기 실험값이며, 최적값이나 응답 시간 보장이 아니다."""

    min_chars: int = 20
    max_chars: int = 120
    max_wait_seconds: float = 0.8
    # 첫 구절에만 적용하는 최소 길이. None이면 min_chars를 쓴다.
    first_min_chars: int | None = None

    def __post_init__(self):
        if (
            type(self.min_chars) is not int
            or type(self.max_chars) is not int
            or not 1 <= self.min_chars <= self.max_chars <= 1000
        ):
            raise ValueError("구절 길이는 1 <= min_chars <= max_chars <= 1000이어야 합니다.")
        if self.first_min_chars is not None and (
            type(self.first_min_chars) is not int
            or not 1 <= self.first_min_chars < self.max_chars
        ):
            raise ValueError("첫 구절 길이는 1 <= first_min_chars < max_chars이어야 합니다.")
        if (
            type(self.max_wait_seconds) not in (int, float)
            or not math.isfinite(self.max_wait_seconds)
            or self.max_wait_seconds <= 0
        ):
            raise ValueError("구절 대기 시간은 유한한 양수여야 합니다.")


class PhraseSplitter:
    """분할된 텍스트를 순서대로 받고, 길이가 제한된 구절을 반환한다."""

    def __init__(self, settings: PhraseSettings | None = None):
        self.settings = settings or PhraseSettings()
        self._buffer = ""
        self._first_emitted = False

    @property
    def _min_chars(self) -> int:
        if self._first_emitted or self.settings.first_min_chars is None:
            return self.settings.min_chars
        return self.settings.first_min_chars

    @property
    def buffered_chars(self) -> int:
        return len(self._buffer)

    @property
    def has_pending(self) -> bool:
        return bool(self._buffer.strip())

    def _sentence_end(self) -> int | None:
        limit = min(len(self._buffer), self.settings.max_chars)
        for index in range(limit):
            char = self._buffer[index]
            if char not in _ENDINGS:
                continue
            # 3.14처럼 조각 사이에 걸친 소수점을 문장 끝으로 확정하지 않는다.
            if char == "." and index and self._buffer[index - 1].isdigit():
                if index + 1 == len(self._buffer) or self._buffer[index + 1].isdigit():
                    continue
            end = index + 1
            if char != "\n":
                while end < limit and self._buffer[end] in _CLOSERS:
                    end += 1
                # 다음 조각의 마침표·닫는 따옴표까지 확인한다. EOF/timeout은 flush한다.
                if end == len(self._buffer):
                    continue
            if len(self._buffer[:end].strip()) >= self._min_chars:
                return end
        return None

    def _length_end(self) -> int:
        for index in range(self.settings.max_chars - 1, self._min_chars - 2, -1):
            char = self._buffer[index]
            if char.isspace() or char in _SOFT_BREAKS:
                if len(self._buffer[:index + 1].strip()) >= self._min_chars:
                    return index + 1
        return self.settings.max_chars

    def feed(self, delta: str) -> list[str]:
        if not isinstance(delta, str):
            raise TypeError("텍스트 조각은 문자열이어야 합니다.")
        self._buffer += delta
        phrases = []
        while self._buffer:
            end = self._sentence_end()
            if end is None:
                if len(self._buffer) < self.settings.max_chars:
                    break
                end = self._length_end()
            phrase = self._buffer[:end].strip()
            self._buffer = self._buffer[end:]
            if phrase:
                phrases.append(phrase)
                self._first_emitted = True
        return phrases

    def flush(self) -> str:
        """정상 종료 또는 대기 시간 만료 시 남은 구절을 확정한다."""
        phrase = self._buffer.strip()
        self._buffer = ""
        if phrase:
            self._first_emitted = True
        return phrase


async def iter_phrases(
    deltas: AsyncIterable[str], settings: PhraseSettings | None = None,
) -> AsyncIterator[str]:
    """텍스트·정상 종료·대기 만료를 처리한다. 오류·취소 시 잔여 텍스트는 버린다.

    읽기는 한 번에 하나만 진행하며, 종료할 때 진행 중인 읽기와 입력 iterator를 정리한다.
    소비자가 중간에 break하는 경우 contextlib.aclosing으로 명시적으로 닫아야 한다.
    """
    splitter = PhraseSplitter(settings)
    source = aiter(deltas)
    loop = asyncio.get_running_loop()
    started_at: float | None = None
    pending: asyncio.Future[str] | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(anext(source))
            timeout = None
            if started_at is not None:
                timeout = max(0.0, started_at + splitter.settings.max_wait_seconds - loop.time())
            # wait_for의 시간 초과는 입력 읽기까지 취소하므로, wait로 대기 기한만 확인한다.
            done, _ = await asyncio.wait({pending}, timeout=timeout)
            if not done:
                phrase = splitter.flush()
                started_at = None
                if phrase:
                    yield phrase
                continue

            completed, pending = pending, None
            try:
                delta = completed.result()
            except StopAsyncIteration:
                phrase = splitter.flush()
                if phrase:
                    yield phrase
                return

            # 입력 읽기가 이벤트 루프를 오래 점유했다면, 완료된 읽기가 있어도 기한을 지킨다.
            if started_at is not None and loop.time() >= started_at + splitter.settings.max_wait_seconds:
                phrase = splitter.flush()
                started_at = None
                if phrase:
                    yield phrase

            old_chars = splitter.buffered_chars
            phrases = splitter.feed(delta)
            if not splitter.has_pending:
                started_at = None
            else:
                consumed = old_chars + len(delta) - splitter.buffered_chars
                # 새 delta마다 기한을 연장하지 않고 기존 잔여 텍스트의 기한을 유지한다.
                if started_at is None or consumed >= old_chars:
                    started_at = loop.time()
            for phrase in phrases:
                yield phrase
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        close = getattr(source, "aclose", None)
        if close is not None:
            await close()
