"""Core 서버 환경변수에서만 Gemini 음성 설정을 읽는다."""

from dataclasses import dataclass, field
import math
import os

from .audio import VoiceError


@dataclass(frozen=True)
class VoiceSettings:
    # 단일 키(기존 호환). api_keys가 비어 있으면 이 값을 쓰고, 있으면 api_keys가 우선한다.
    api_key: str = field(default="", repr=False)
    stt_model: str = "gemini-3.5-transcribe"
    tts_model: str = "gemini-3.8-flash-lite-tts"
    tts_voice: str = "Kore"
    timeout_seconds: float = 30
    stt_language: str | None = None
    api_keys: tuple[str, ...] = field(default=(), repr=False)
    key_cooldown_seconds: float = 60

    def __post_init__(self):
        # 공백·중복 키는 제거하고 순서는 유지한다. 키 값은 오류 메시지에 넣지 않는다.
        candidates = self.api_keys if self.api_keys else (self.api_key,)
        keys = tuple(dict.fromkeys(key.strip() for key in candidates if key and key.strip()))
        if not keys:
            raise VoiceError("VOICE_NOT_CONFIGURED", "config", "GEMINI_API_KEYS 또는 GEMINI_API_KEY를 로컬 환경변수에 설정하세요.")
        object.__setattr__(self, "api_keys", keys)
        object.__setattr__(self, "api_key", keys[0])
        if not math.isfinite(self.key_cooldown_seconds) or not 0 <= self.key_cooldown_seconds <= 3600:
            raise VoiceError("INVALID_CONFIG", "config", "VOICE_KEY_COOLDOWN_SECONDS는 0초 이상, 3600초 이하여야 합니다.")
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
        try:
            cooldown = float(os.getenv("VOICE_KEY_COOLDOWN_SECONDS", "60"))
        except ValueError:
            raise VoiceError("INVALID_CONFIG", "config", "VOICE_KEY_COOLDOWN_SECONDS는 숫자여야 합니다.") from None
        # GEMINI_API_KEYS(쉼표 구분)가 비어 있지 않으면 GEMINI_API_KEY보다 우선한다.
        keys = tuple(key.strip() for key in os.getenv("GEMINI_API_KEYS", "").split(",") if key.strip())
        return cls(
            api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            api_keys=keys,
            key_cooldown_seconds=cooldown,
            stt_model=os.getenv("GEMINI_STT_MODEL", "gemini-3.5-transcribe").strip(),
            tts_model=os.getenv("GEMINI_TTS_MODEL", "gemini-3.8-flash-lite-tts").strip(),
            tts_voice=os.getenv("GEMINI_TTS_VOICE", "Kore").strip(),
            timeout_seconds=timeout,
            stt_language=os.getenv("GEMINI_STT_LANGUAGE", "").strip() or None,
        )
