"""짧은 발화의 단발 STT/TTS. 턴·작품 상태와 WebSocket은 Core가 관리한다."""

import asyncio
import base64
import binascii

from google import genai
from google.genai import types

from .audio import AudioFileResult, AudioPayload, TranscriptResult, VoiceError, read_pcm16_wav
from .config import VoiceSettings


MAX_TTS_CHARACTERS = 1000
MAX_OUTPUT_BYTES = 10 * 1024 * 1024


class GeminiVoice:
    def __init__(self, settings: VoiceSettings, *, client: genai.Client | None = None):
        self.settings = settings
        self._client = client or genai.Client(
            vertexai=False,
            api_key=settings.api_key,
            http_options=types.HttpOptions(
                timeout=int(settings.timeout_seconds * 1000),
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        self._interactions = self._client.aio.interactions
        # SDK 2.31의 Interactions는 attempts=1을 재시도 1회로 번역한다.
        # 이 경로도 명시적으로 끈다. SDK 변경 시 HTTP 429/500의 1회 호출 검사를 유지한다.
        self._interactions.sdk_configuration.retry_config.strategy = "none"
        self._closed = False

    async def __aenter__(self) -> "GeminiVoice":
        return self

    async def __aexit__(self, *_):
        await self.aclose()

    async def aclose(self):
        if not self._closed:
            self._closed = True
            try:
                await self._client.aio.aclose()
            finally:
                self._client.close()

    async def _request(self, stage: str, **body):
        if self._closed:
            raise VoiceError("VOICE_CLOSED", stage, "음성 어댑터가 종료됐습니다.")
        try:
            async with asyncio.timeout(self.settings.timeout_seconds):
                result = await self._interactions.create(
                    **body, store=False, stream=False,
                )
        except TimeoutError:
            raise VoiceError(f"{stage.upper()}_TIMEOUT", stage, "음성 API 응답 대기 시간이 초과됐습니다.", retryable=True) from None
        except Exception as error:
            # SDK 오류 원문에는 요청/키/음성이 포함될 수 있으므로 공개 오류로 복사하지 않는다.
            status = getattr(error, "status_code", None) or getattr(error, "code", None)
            if type(error).__name__ == "APITimeoutError":
                failure = VoiceError(f"{stage.upper()}_TIMEOUT", stage, "음성 API 응답 대기 시간이 초과됐습니다.", retryable=True)
            elif type(error).__name__ == "APIConnectionError":
                failure = VoiceError("NETWORK_ERROR", stage, "음성 API 연결을 확인한 뒤 다시 시도하세요.", retryable=True)
            elif status == 429:
                failure = VoiceError("RATE_LIMIT", stage, "API 사용 한도에 도달했습니다. 한도를 확인한 뒤 다시 시도하세요.", retryable=True)
            elif status in (401, 403):
                failure = VoiceError("API_ACCESS_DENIED", stage, "API 키와 프로젝트의 모델 접근 권한을 확인하세요.")
            elif status == 404:
                failure = VoiceError("MODEL_UNAVAILABLE", stage, "모델 이름과 계정의 모델 지원 여부를 확인하세요.")
            else:
                failure = VoiceError("PROVIDER_ERROR", stage, "음성 API 요청을 완료하지 못했습니다.", retryable=isinstance(status, int) and status >= 500)
            raise failure from None
        # CancelledError는 BaseException이므로 위에서 삼키지 않고 호출자에게 전달된다.
        if result.status != "completed":
            raise VoiceError("PROVIDER_RESPONSE_INVALID", stage, "음성 API가 정상 완료 결과를 반환하지 않았습니다.")
        return result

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
        if not isinstance(text, str):
            raise VoiceError("INVALID_TEXT", "tts", "낭독 텍스트는 문자열로 전달하세요.")
        text = text.strip()
        if not text or len(text) > MAX_TTS_CHARACTERS:
            raise VoiceError("INVALID_TEXT", "tts", "낭독 텍스트는 1~1,000자로 전달하세요.")
        result = await self._request(
            "tts",
            model=self.settings.tts_model,
            input=[{"type": "user_input", "content": [{"type": "text", "text": text}]}],
            # delivery 옵션은 실제 TTS API에서 HTTP 400으로 거부하므로 생략한다.
            response_format={"type": "audio", "mime_type": "audio/wav"},
            generation_config={"speech_config": [{"voice": self.settings.tts_voice}]},
        )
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
