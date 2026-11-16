"""짧은 발화의 단발 STT/TTS. 턴·작품 상태와 WebSocket은 Core가 관리한다."""

import asyncio
import base64
import binascii
from collections.abc import AsyncIterator, Callable, Sequence
import logging
import time

from google import genai
from google.genai import types

from .audio import AudioFileResult, AudioPayload, TranscriptResult, VoiceError, read_pcm16_wav
from .config import VoiceSettings


logger = logging.getLogger(__name__)

MAX_TTS_CHARACTERS = 1000
MAX_OUTPUT_BYTES = 10 * 1024 * 1024
TTS_SAMPLE_RATE = 24000
TTS_CHUNK_BYTES = TTS_SAMPLE_RATE * 2  # 1초 PCM16. API의 작은 조각을 WAV마다 재생하지 않는다.
# 첫 WAV는 1초를 다 모으기 전에 보내 첫 소리를 앞당긴다. 이후는 1초로 Web 큐의 개수 상한을 아낀다.
TTS_FIRST_CHUNK_BYTES = TTS_CHUNK_BYTES // 4  # 250ms


def _tts_body(text: str, settings: VoiceSettings, mime_type: str) -> dict:
    if not isinstance(text, str):
        raise VoiceError("INVALID_TEXT", "tts", "낭독 텍스트는 문자열로 전달하세요.")
    text = text.strip()
    if not text or len(text) > MAX_TTS_CHARACTERS:
        raise VoiceError("INVALID_TEXT", "tts", "낭독 텍스트는 1~1,000자로 전달하세요.")
    return {
        "model": settings.tts_model,
        "input": [{"type": "user_input", "content": [{"type": "text", "text": text}]}],
        # delivery 옵션은 실제 TTS API에서 HTTP 400으로 거부된다.
        "response_format": {"type": "audio", "mime_type": mime_type},
        "generation_config": {"speech_config": [{"voice": settings.tts_voice}]},
    }


def _provider_failure(error: object, stage: str) -> VoiceError:
    # SDK 오류 원문에는 요청/키/음성이 포함될 수 있으므로 공개 오류로 복사하지 않는다.
    status = getattr(error, "status_code", None) or getattr(error, "code", None)
    if isinstance(error, TimeoutError) or type(error).__name__ == "APITimeoutError":
        return VoiceError(f"{stage.upper()}_TIMEOUT", stage, "음성 API 응답 대기 시간이 초과됐습니다.", retryable=True)
    if type(error).__name__ == "APIConnectionError":
        return VoiceError("NETWORK_ERROR", stage, "음성 API 연결을 확인한 뒤 다시 시도하세요.", retryable=True)
    if status in (429, "RESOURCE_EXHAUSTED") or getattr(error, "status", None) == "RESOURCE_EXHAUSTED":
        return VoiceError("RATE_LIMIT", stage, "API 사용 한도에 도달했습니다. 한도를 확인한 뒤 다시 시도하세요.", retryable=True)
    if status in (401, 403):
        return VoiceError("API_ACCESS_DENIED", stage, "API 키와 프로젝트의 모델 접근 권한을 확인하세요.")
    if status == 404:
        return VoiceError("MODEL_UNAVAILABLE", stage, "모델 이름과 계정의 모델 지원 여부를 확인하세요.")
    return VoiceError("PROVIDER_ERROR", stage, "음성 API 요청을 완료하지 못했습니다.", retryable=isinstance(status, int) and status >= 500)


class _KeySlot:
    """키 하나와 그 클라이언트. 키 값은 클라이언트 내부에만 있고 repr에는 번호만 나온다."""

    def __init__(self, number: int, client: genai.Client):
        self.number = number
        self.client = client
        self.interactions = client.aio.interactions
        # SDK 2.31의 Interactions는 attempts=1을 재시도 1회로 번역한다.
        # 이 경로도 명시적으로 끈다. SDK 변경 시 HTTP 429/500의 1회 호출 검사를 유지한다.
        self.interactions.sdk_configuration.retry_config.strategy = "none"
        self.cooldown_until = 0.0

    def __repr__(self) -> str:
        return f"<_KeySlot #{self.number}>"


class GeminiVoice:
    def __init__(
        self,
        settings: VoiceSettings,
        *,
        client: genai.Client | None = None,
        clients: Sequence[genai.Client] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.settings = settings
        self._clock = clock
        if clients is None:
            clients = [client] if client is not None else [
                genai.Client(
                    vertexai=False,
                    api_key=key,
                    http_options=types.HttpOptions(
                        timeout=int(settings.timeout_seconds * 1000),
                        retry_options=types.HttpRetryOptions(attempts=1),
                    ),
                )
                for key in settings.api_keys
            ]
        self._slots = [_KeySlot(index + 1, item) for index, item in enumerate(clients)]
        self._current = 0
        self._closed = False

    async def __aenter__(self) -> "GeminiVoice":
        return self

    async def __aexit__(self, *_):
        await self.aclose()

    async def aclose(self):
        if not self._closed:
            self._closed = True
            for slot in self._slots:
                try:
                    await slot.client.aio.aclose()
                finally:
                    slot.client.close()

    async def _call(self, slot: _KeySlot, stage: str, body: dict):
        try:
            async with asyncio.timeout(self.settings.timeout_seconds):
                result = await slot.interactions.create(
                    **body, store=False, stream=False,
                )
        except Exception as error:
            raise _provider_failure(error, stage) from None
        # CancelledError는 BaseException이므로 위에서 삼키지 않고 호출자에게 전달된다.
        if result.status != "completed":
            raise VoiceError("PROVIDER_RESPONSE_INVALID", stage, "음성 API가 정상 완료 결과를 반환하지 않았습니다.")
        return result

    async def _request(self, stage: str, **body):
        """현재 키부터 쉬지 않는 키를 한 번씩 시도한다. 한도 오류일 때만 다음 키로 넘어간다.

        요청은 비스트리밍이라 응답 전 실패만 존재하므로, 한도 오류는 항상 안전하게 재시도할 수 있다.
        """
        if self._closed:
            raise VoiceError("VOICE_CLOSED", stage, "음성 어댑터가 종료됐습니다.")
        count = len(self._slots)
        last: VoiceError | None = None
        failed_number: int | None = None
        for offset in range(count):
            slot = self._slots[(self._current + offset) % count]
            if slot.cooldown_until > self._clock():
                continue
            if failed_number is not None:
                logger.warning("Gemini 키 #%d 한도 도달, 키 #%d로 전환", failed_number, slot.number)
            try:
                result = await self._call(slot, stage, body)
            except VoiceError as failure:
                if failure.code != "RATE_LIMIT":
                    raise
                slot.cooldown_until = self._clock() + self.settings.key_cooldown_seconds
                last = failure
                failed_number = slot.number
                continue
            self._current = (self._current + offset) % count
            return result
        raise last or VoiceError("RATE_LIMIT", stage, "API 사용 한도에 도달했습니다. 한도를 확인한 뒤 다시 시도하세요.", retryable=True)

    async def transcribe(self, audio: AudioPayload) -> TranscriptResult:
        wav = audio.to_wav()
        result = await self._request(
            "stt",
            model=self.settings.stt_model,
            input=[{"type": "audio", "data": base64.b64encode(wav).decode("ascii"), "mime_type": "audio/wav"}],
            generation_config={
                "transcription_config": {
                    "language_codes": [self.settings.stt_language] if self.settings.stt_language else [],
                },
            },
        )
        # 무음의 빈 결과는 유지한다. Core는 빈 전사로 RAG를 호출하지 않아야 한다.
        return TranscriptResult(
            text=(result.output_text or "").strip(),
            provider_interaction_id=result.id or None,
        )

    async def synthesize(self, text: str) -> AudioFileResult:
        result = await self._request("tts", **_tts_body(text, self.settings, "audio/wav"))
        audio = result.output_audio
        if audio is None or audio.mime_type != "audio/wav" or not audio.data:
            raise VoiceError("AUDIO_FORMAT_MISMATCH", "tts", "TTS가 WAV 음성을 반환하지 않았습니다.")
        if len(audio.data) > 4 * ((MAX_OUTPUT_BYTES + 2) // 3):
            raise VoiceError("AUDIO_TOO_LARGE", "tts", "TTS 결과가 실험용 출력 상한을 초과했습니다.")
        try:
            data = base64.b64decode(audio.data, validate=True)
        except (ValueError, binascii.Error):
            raise VoiceError("AUDIO_FORMAT_MISMATCH", "tts", "TTS 음성 인코딩이 유효하지 않습니다.") from None
        if len(data) > MAX_OUTPUT_BYTES:
            raise VoiceError("AUDIO_TOO_LARGE", "tts", "TTS 결과가 실험용 출력 상한을 초과했습니다.")
        _, rate, channels, count = read_pcm16_wav(data, stage="tts")
        if (audio.sample_rate is not None and audio.sample_rate != rate) or (audio.channels is not None and audio.channels != channels):
            raise VoiceError("AUDIO_FORMAT_MISMATCH", "tts", "TTS 메타데이터와 WAV 헤더가 일치하지 않습니다.")
        return AudioFileResult(
            data=data,
            sample_rate_hz=rate,
            channels=channels,
            sample_count=count,
            provider_interaction_id=result.id or None,
        )

    async def stream_synthesize(self, text: str) -> AsyncIterator[AudioFileResult]:
        """PCM 스트림을 첫 250ms, 이후 1초 WAV로 전달한다. 전달 후에는 키를 바꿔 중복 낭독하지 않는다."""
        body = _tts_body(text, self.settings, "audio/l16")
        body["response_format"]["sample_rate"] = TTS_SAMPLE_RATE
        if self._closed:
            raise VoiceError("VOICE_CLOSED", "tts", "음성 어댑터가 종료됐습니다.")
        last = None
        for offset in range(len(self._slots)):
            slot_index = (self._current + offset) % len(self._slots)
            slot = self._slots[slot_index]
            if slot.cooldown_until > self._clock():
                continue
            emitted = False
            try:
                deadline = time.monotonic() + self.settings.timeout_seconds
                stream = await asyncio.wait_for(
                    slot.interactions.create(**body, store=False, stream=True),
                    timeout=self.settings.timeout_seconds,
                )
                buffer = bytearray()
                total = 0
                completed = False
                async with stream:
                    while True:
                        try:
                            event = await asyncio.wait_for(anext(stream), timeout=max(0, deadline - time.monotonic()))
                        except StopAsyncIteration:
                            break
                        if event.event_type == "error":
                            raise _provider_failure(event.error or Exception(), "tts")
                        if event.event_type == "interaction.completed":
                            completed = event.interaction.status == "completed"
                            break
                        if event.event_type != "step.delta" or event.delta.type != "audio":
                            continue
                        audio = event.delta
                        if audio.mime_type not in (None, "audio/l16") or audio.sample_rate not in (None, TTS_SAMPLE_RATE) or audio.channels not in (None, 1):
                            raise VoiceError("AUDIO_FORMAT_MISMATCH", "tts", "TTS 스트림은 24kHz 모노 PCM16이어야 합니다.")
                        if not audio.data:
                            continue
                        if len(audio.data) > 4 * ((MAX_OUTPUT_BYTES - total + 2) // 3):
                            raise VoiceError("AUDIO_TOO_LARGE", "tts", "TTS 결과가 출력 상한을 초과했습니다.")
                        try:
                            data = base64.b64decode(audio.data, validate=True)
                        except (ValueError, binascii.Error):
                            raise VoiceError("AUDIO_FORMAT_MISMATCH", "tts", "TTS 음성 인코딩이 유효하지 않습니다.") from None
                        total += len(data)
                        if total > MAX_OUTPUT_BYTES:
                            raise VoiceError("AUDIO_TOO_LARGE", "tts", "TTS 결과가 출력 상한을 초과했습니다.")
                        buffer.extend(data)
                        while len(buffer) >= (size := TTS_CHUNK_BYTES if emitted else TTS_FIRST_CHUNK_BYTES):
                            pcm = bytes(buffer[:size])
                            del buffer[:size]
                            emitted = True
                            self._current = slot_index
                            yield self._wav_chunk(pcm)
                if not completed or not total or len(buffer) % 2:
                    raise VoiceError("PROVIDER_RESPONSE_INVALID", "tts", "TTS 스트림이 정상 완료되지 않았습니다.")
                if buffer:
                    emitted = True
                    yield self._wav_chunk(bytes(buffer))
                self._current = slot_index
                return
            except Exception as error:
                failure = error if isinstance(error, VoiceError) else _provider_failure(error, "tts")
                if failure.code != "RATE_LIMIT":
                    raise failure from None
                slot.cooldown_until = self._clock() + self.settings.key_cooldown_seconds
                if emitted:
                    raise failure from None
                logger.warning("Gemini 키 #%d 스트림 한도 도달, 다음 가용 키로 전환", slot.number)
                last = failure
        raise last or VoiceError("RATE_LIMIT", "tts", "API 사용 한도에 도달했습니다. 잠시 후 다시 시도하세요.", retryable=True)

    @staticmethod
    def _wav_chunk(pcm: bytes) -> AudioFileResult:
        return AudioFileResult(
            data=AudioPayload(pcm, TTS_SAMPLE_RATE).to_wav(),
            sample_rate_hz=TTS_SAMPLE_RATE, channels=1, sample_count=len(pcm) // 2,
        )
