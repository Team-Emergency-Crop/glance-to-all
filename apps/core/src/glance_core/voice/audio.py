"""Voice 경계의 PCM16 mono 입력과 WAV 파일 출력. 리샘플링은 하지 않는다."""

from dataclasses import dataclass, field
from io import BytesIO
import wave


MAX_UTTERANCE_SECONDS = 15
MAX_WAV_BYTES = 4 * 1024 * 1024


class VoiceError(Exception):
    """Core가 이벤트로 변환할 수 있는 오류. 공급자 원문이나 키를 포함하지 않는다."""

    def __init__(self, code: str, stage: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.retryable = retryable


@dataclass(frozen=True)
class AudioPayload:
    data: bytes = field(repr=False)
    sample_rate_hz: int
    channels: int = 1
    container: str = field(default="raw", init=False)
    encoding: str = field(default="pcm_s16le", init=False)

    def __post_init__(self):
        if (
            not isinstance(self.data, bytes)
            or not self.data
            or len(self.data) % 2
            or type(self.sample_rate_hz) is not int
            or not 8000 <= self.sample_rate_hz <= 96000
            or type(self.channels) is not int
            or self.channels != 1
        ):
            raise VoiceError("INVALID_AUDIO", "input", "8~96kHz PCM16LE mono 음성을 사용하세요.")
        if self.sample_count > self.sample_rate_hz * MAX_UTTERANCE_SECONDS:
            raise VoiceError("AUDIO_TOO_LONG", "input", "음성은 여유 구간을 포함해 최대 15초입니다.")

    @property
    def sample_count(self) -> int:
        return len(self.data) // 2

    @property
    def duration_ms(self) -> float:
        return 1000 * self.sample_count / self.sample_rate_hz

    def to_wav(self) -> bytes:
        target = BytesIO()
        with wave.open(target, "wb") as writer:
            writer.setnchannels(self.channels)
            writer.setsampwidth(2)
            writer.setframerate(self.sample_rate_hz)
            writer.writeframes(self.data)
        return target.getvalue()

    @classmethod
    def from_wav(cls, data: bytes) -> "AudioPayload":
        if len(data) > MAX_WAV_BYTES:
            raise VoiceError("INVALID_AUDIO", "input", "입력 WAV가 4MiB를 초과합니다.")
        pcm, rate, channels, _ = read_pcm16_wav(data, stage="input")
        return cls(pcm, rate, channels)


def read_pcm16_wav(data: bytes, *, stage: str) -> tuple[bytes, int, int, int]:
    """선언된 레이트를 그대로 읽고 잘린 PCM·다른 인코딩을 거부한다."""
    try:
        with wave.open(BytesIO(data), "rb") as reader:
            channels = reader.getnchannels()
            rate = reader.getframerate()
            count = reader.getnframes()
            if reader.getsampwidth() != 2 or channels != 1 or reader.getcomptype() != "NONE":
                raise ValueError("Unsupported WAV encoding")
            if not 8000 <= rate <= 96000 or count <= 0:
                raise ValueError("Invalid WAV metadata")
            pcm = reader.readframes(count)
            if len(pcm) != count * channels * 2:
                raise ValueError("Truncated WAV")
        return pcm, rate, channels, count
    except (wave.Error, EOFError, ValueError, OSError):
        raise VoiceError("AUDIO_FORMAT_MISMATCH", stage, "유효한 PCM16 mono WAV가 아닙니다.") from None


@dataclass(frozen=True)
class TranscriptResult:
    text: str
    language: str | None = None
    provider_interaction_id: str | None = None


@dataclass(frozen=True)
class AudioFileResult:
    data: bytes = field(repr=False)
    sample_rate_hz: int
    channels: int
    sample_count: int
    mime_type: str = "audio/wav"
    container: str = "wav"
    encoding: str = "pcm_s16le"
    provider_interaction_id: str | None = None

    @property
    def duration_ms(self) -> float:
        return 1000 * self.sample_count / self.sample_rate_hz
