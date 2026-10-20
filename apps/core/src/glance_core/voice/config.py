"""Core 서버 환경변수에서만 Gemini 음성 설정을 읽는다."""

from dataclasses import dataclass, field
import math
import os

from .audio import VoiceError


@dataclass(frozen=True)
class VoiceSettings:
    api_key: str = field(repr=False)
    stt_model: str = "gemini-3.5-transcribe"
    tts_model: str = "gemini-3.8-flash-lite-tts"
    tts_voice: str = "Kore"
    timeout_seconds: float = 30
    stt_language: str | None = None

    def __post_init__(self):
        if not self.api_key.strip():
            raise VoiceError("VOICE_NOT_CONFIGURED", "config", "GEMINI_API_KEY를 로컬 환경변수에 설정하세요.")
        if not all(value.strip() for value in (self.stt_model, self.tts_model, self.tts_voice)):
            raise VoiceError("INVALID_CONFIG", "config", "모델과 목소리 설정은 비어 있을 수 없습니다.")
        if not math.isfinite(self.timeout_seconds) or not 0 < self.timeout_seconds <= 120:
            raise VoiceError("INVALID_CONFIG", "config", "VOICE_TIMEOUT_SECONDS는 0초 초과, 120초 이하여야 합니다.")

    @classmethod
    def from_env(cls) -> "VoiceSettings":
        try:
            timeout = float(os.getenv("VOICE_TIMEOUT_SECONDS", "30"))
        except ValueError:
            raise VoiceError("INVALID_CONFIG", "config", "VOICE_TIMEOUT_SECONDS는 숫자여야 합니다.") from None
        return cls(
            api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            stt_model=os.getenv("GEMINI_STT_MODEL", "gemini-3.5-transcribe").strip(),
            tts_model=os.getenv("GEMINI_TTS_MODEL", "gemini-3.8-flash-lite-tts").strip(),
            tts_voice=os.getenv("GEMINI_TTS_VOICE", "Kore").strip(),
            timeout_seconds=timeout,
            stt_language=os.getenv("GEMINI_STT_LANGUAGE", "").strip() or None,
        )
