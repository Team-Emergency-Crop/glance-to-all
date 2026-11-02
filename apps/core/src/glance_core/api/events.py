from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

# 16kHz mono PCM16LE, 여유 구간 포함 최대 15초 (voice.audio.MAX_UTTERANCE_SECONDS와 같다)
MAX_SPEECH_BYTES = 16000 * 2 * 15


class PingEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["ping"]
    request_id: str = Field(min_length=1, max_length=128)


class SpeechStartEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["speech_start"]
    client_utterance_id: str | None = Field(default=None, min_length=1, max_length=128)


class SpeechEndEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["speech_end"]
    byte_length: int = Field(gt=0, le=MAX_SPEECH_BYTES)
    client_utterance_id: str | None = Field(default=None, min_length=1, max_length=128)


class SpeechMisfireEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["speech_misfire"]
    client_utterance_id: str = Field(min_length=1, max_length=128)


ClientEvent = Annotated[
    PingEvent | SpeechStartEvent | SpeechEndEvent | SpeechMisfireEvent,
    Field(discriminator="type"),
]
client_event_adapter: TypeAdapter[ClientEvent] = TypeAdapter(ClientEvent)


class TurnStartPayload(BaseModel):
    turn_id: str
    client_utterance_id: str | None = None


class TranscriptPayload(BaseModel):
    turn_id: str
    text: str


class TurnEndPayload(BaseModel):
    turn_id: str
    total_chunks: int = Field(ge=0)


class TurnCancelPayload(BaseModel):
    turn_id: str
    reason: Literal["barge_in", "misfire", "input_error"]


class ErrorPayload(BaseModel):
    turn_id: str | None = None
    client_utterance_id: str | None = None
    code: str
    message: str
    retryable: bool = False


class ServerEvent(BaseModel):
    """Vision 설계서 5절 공통 필드 형식의 서버 이벤트 봉투."""

    event_id: str
    seq: int = Field(ge=0)
    session_id: str
    type: Literal["turn_start", "transcript", "turn_end", "turn_cancel", "error"]
    ts: str
    payload: dict


_PAYLOAD_TYPES: dict[str, type[BaseModel]] = {
    "turn_start": TurnStartPayload,
    "transcript": TranscriptPayload,
    "turn_end": TurnEndPayload,
    "turn_cancel": TurnCancelPayload,
    "error": ErrorPayload,
}


def build_server_event(session_id: str, seq: int, payload: BaseModel) -> dict:
    """payload 모델에서 type을 정하고 event_id·ts를 채운 전송용 dict를 만든다."""
    event_type = next(name for name, model in _PAYLOAD_TYPES.items() if type(payload) is model)
    return ServerEvent(
        event_id=str(uuid4()),
        seq=seq,
        session_id=session_id,
        type=event_type,
        ts=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        payload=payload.model_dump(),
    ).model_dump()
