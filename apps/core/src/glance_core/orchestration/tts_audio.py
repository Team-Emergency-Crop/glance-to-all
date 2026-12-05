"""서버가 보낸 TTS 음성을 턴마다 WAV 파일 하나로 남긴다(표준 라이브러리만 사용).

TTS_AUDIO_DIR가 비어 있으면 저장하지 않는다. 받는 것은 Web으로 전송을 마친 TTS 청크뿐이며,
사용자 마이크 음성·영상·API 키는 받지도 저장하지도 않는다. 끼어들기·취소로 중단된 턴은 보낸 분량까지만 남는다.
WAV 해석과 파일 쓰기는 전용 writer 스레드 하나가 상한 있는 큐에서 꺼내 처리한다. save()는 큐에 넣고 바로 돌아오며
(취소 중인 task의 finally에서도 await 없이 끝난다) 디스크 지연은 이벤트 루프에 닿지 않는다.
쓰기 실패·큐 포화·종료 후 호출은 warning만 남기고 턴 처리와 음성 전달에는 영향을 주지 않는다.
"""

import asyncio
import logging
import os
import queue
import re
import threading
import time
import wave
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from glance_core.voice.audio import read_pcm16_wav

logger = logging.getLogger(__name__)

ENV_NAME = "TTS_AUDIO_DIR"
SAMPLE_RATE_HZ = 24000
DEFAULT_QUEUE_SIZE = 32  # 대기 중인 턴 수. 넘으면 버려 메모리가 계속 늘지 않게 한다.
DEFAULT_CLOSE_TIMEOUT_S = 10.0
MAX_NAME_PART = 64
_STOP = object()
_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")


@dataclass
class TurnAudio:
    session_id: str
    turn_id: str
    trigger: str
    chunks: list[bytes] = field(repr=False)  # 전송한 순서의 청크별 WAV(헤더 포함)
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def _safe_part(value: str) -> str:
    """영문·숫자·_·-만 남긴다. 경로 구분자와 점이 없으므로 저장 폴더 밖을 가리킬 수 없다."""
    return _UNSAFE.sub("-", value)[:MAX_NAME_PART] or "unknown"


def file_name(audio: TurnAudio) -> str:
    stamp = audio.ts.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{stamp}_{turn_audio_suffix(audio.session_id, audio.turn_id, audio.trigger)}"


def turn_audio_suffix(session_id: str, turn_id: str, trigger: str) -> str:
    """기존 저장 파일도 같은 규칙으로 턴에 연결한다."""
    return f"{_safe_part(session_id)}_{_safe_part(turn_id)}_{_safe_part(trigger)}.wav"


def write_turn_wav(directory: Path, audio: TurnAudio) -> Path:
    """청크마다 PCM만 꺼내 이어 붙여 24kHz mono PCM16 WAV 하나로 쓴다. 임시 파일을 다 쓴 뒤 이름을 바꾼다."""
    pcm = bytearray()
    for chunk in audio.chunks:
        data, rate, _, _ = read_pcm16_wav(chunk, stage="tts")
        if rate != SAMPLE_RATE_HZ:
            raise ValueError("Unexpected TTS sample rate")
        pcm += data
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / file_name(audio)
    partial = target.with_name(target.name + ".part")
    try:
        with partial.open("wb") as stream, wave.open(stream, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(SAMPLE_RATE_HZ)
            writer.writeframes(pcm)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    return target


class TtsAudioWriter:
    def __init__(self, directory: str, *, queue_size: int = DEFAULT_QUEUE_SIZE) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._queue: queue.Queue = queue.Queue(maxsize=queue_size)
        # _closed와 큐 삽입을 묶어, 수락한 음성이 항상 종료 신호보다 앞에 오게 한다.
        self._lock = threading.Lock()
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="tts-audio-writer", daemon=True)
        self._thread.start()

    @classmethod
    def from_env(cls) -> "TtsAudioWriter | None":
        directory = os.environ.get(ENV_NAME, "").strip()
        return cls(directory) if directory else None

    def save(self, audio: TurnAudio) -> None:
        """큐에 넣고 바로 돌아온다. 큐가 가득 찼거나 이미 닫혔으면 버리고 이유만 남긴다."""
        with self._lock:
            if self._closed:
                reason = "WriterClosed"
            else:
                try:
                    self._queue.put_nowait(audio)
                    return
                except queue.Full:
                    reason = "QueueFull"
        logger.warning("tts audio dropped: turn_id=%s reason=%s", audio.turn_id, reason)

    def flush(self, timeout: float = 5.0) -> bool:
        """지금까지 수락한 음성이 모두 처리될 때까지 기다린다(블로킹 호출. 테스트·점검용)."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)
        return True

    def close(self, timeout: float = DEFAULT_CLOSE_TIMEOUT_S) -> None:
        """수락한 음성을 모두 쓴 뒤 writer를 멈춘다. 여러 번 불러도 안전하다."""
        with self._lock:
            first, self._closed = not self._closed, True
        if first:
            try:
                self._queue.put(_STOP, timeout=timeout)
            except queue.Full:
                logger.warning("tts audio close failed: reason=QueueFull")
        self._thread.join(timeout)
        if self._thread.is_alive():
            logger.warning("tts audio close timed out")

    async def aclose(self, timeout: float = DEFAULT_CLOSE_TIMEOUT_S) -> None:
        await asyncio.to_thread(self.close, timeout)

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is _STOP:
                    return
                try:
                    write_turn_wav(self.directory, item)
                except Exception as error:
                    logger.warning("tts audio failed: turn_id=%s error=%s", item.turn_id, type(error).__name__)
            finally:
                self._queue.task_done()
