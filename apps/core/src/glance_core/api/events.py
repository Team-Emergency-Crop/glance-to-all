from datetime import UTC, datetime
from typing import Annotated, Final, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

TimingValues = dict[str, Annotated[float, Field(ge=0, allow_inf_nan=False)]]

# 16kHz mono PCM16LE, 여유 구간 포함 최대 15초 (voice.audio.MAX_UTTERANCE_SECONDS와 같다)
MAX_SPEECH_BYTES = 16000 * 2 * 15

# Web이 턴의 마지막 음성 재생을 끝냈을 때 보내는 이벤트 이름. 이름은 여기서만 정의한다.
PLAYBACK_END_EVENT: Final = "playback_end"
# Web 재생이 오류나 명시적 중단으로 끝났을 때 보내는 이벤트 이름.
PLAYBACK_ABORT_EVENT: Final = "playback_abort"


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


class QuestionTextEvent(BaseModel):
    """클라이언트 STT의 확정 전사. speech_start로 열린 동일 발화에 한 번 제출한다."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["question_text"]
    client_utterance_id: str = Field(min_length=1, max_length=128)
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class PlaybackEndEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal[PLAYBACK_END_EVENT]  # type: ignore[valid-type]
    turn_id: str = Field(min_length=1, max_length=128)


class PlaybackAbortEvent(BaseModel):
    """Web 재생이 끝까지 가지 못했다. error는 재생 실패(제공 처리 X), stopped는 오류 아닌 중단(제공 처리)."""

    model_config = ConfigDict(extra="forbid")
    type: Literal[PLAYBACK_ABORT_EVENT]  # type: ignore[valid-type]
    turn_id: str = Field(min_length=1, max_length=128)
    outcome: Literal["error", "stopped"]
    reason: str = Field(min_length=1, max_length=128)  # 로그용 사유 코드


# 후보 발화: 해설 턴을 유지한 채 요청 여부를 판별받는 입력. capabilities.candidate_input이 true일 때만 처리하고,
# 꺼져 있으면 UNSUPPORTED_EVENT로 거절한다. 처리는 orchestration/candidate_audio.py.
class CandidateStartEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["candidate_start"]
    client_utterance_id: str = Field(min_length=1, max_length=128)
    held_turn_id: str | None = Field(default=None, min_length=1, max_length=128)  # 보류한 해설 턴


class CandidateEndEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["candidate_end"]
    client_utterance_id: str = Field(min_length=1, max_length=128)
    byte_length: int = Field(gt=0, le=MAX_SPEECH_BYTES)


class CandidateDraftEvent(BaseModel):
    """후보 발화 중 0.5초 무음 시점에 보낸다. 새 draft는 이전 draft를 대체한다. capabilities.early_stt가 true일 때만 처리하고, 아니면 무시한다."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["candidate_draft"]
    client_utterance_id: str = Field(min_length=1, max_length=128)
    byte_length: int = Field(gt=0, le=MAX_SPEECH_BYTES)  # 그 시점까지 보낸 누적 PCM 길이


class CandidateCancelEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["candidate_cancel"]
    client_utterance_id: str = Field(min_length=1, max_length=128)


ClientMetricKey = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,48}$")]


class ClientMetricsEvent(BaseModel):
    """안경·Web이 한 턴(또는 버린 입력)의 측정을 끝냈을 때 한 번 보낸다. capabilities.client_metrics가 true일 때만 보낸다.

    클라이언트 시계로 잰 구간(ms)이며 서버 시각과 빼지 않는다. 턴 기록 DB에만 남기고 응답은 없다.
    """

    model_config = ConfigDict(extra="forbid")
    type: Literal["client_metrics"]
    turn_id: str | None = Field(default=None, min_length=1, max_length=128)
    client_utterance_id: str | None = Field(default=None, min_length=1, max_length=128)
    input_mode: Literal["aiui_stt", "core_stt", "none"]
    status: Literal["completed", "cancelled", "error", "discarded", "timed_out", "disconnected"]
    reason: str | None = Field(default=None, min_length=1, max_length=128)
    timings: dict[ClientMetricKey, Annotated[float, Field(ge=0, allow_inf_nan=False)]] = Field(max_length=16)
    counts: dict[ClientMetricKey, Annotated[int, Field(ge=0)]] = Field(default_factory=dict, max_length=8)


ClientEvent = Annotated[
    PingEvent
    | SpeechStartEvent
    | SpeechEndEvent
    | SpeechMisfireEvent
    | QuestionTextEvent
    | PlaybackEndEvent
    | PlaybackAbortEvent
    | CandidateStartEvent
    | CandidateEndEvent
    | CandidateDraftEvent
    | CandidateCancelEvent
    | ClientMetricsEvent,
    Field(discriminator="type"),
]
client_event_adapter: TypeAdapter[ClientEvent] = TypeAdapter(ClientEvent)


class TurnStartPayload(BaseModel):
    turn_id: str
    # artwork_id: auto_commentary는 해설 대상 작품(UNKNOWN 안내는 null),
    # user_speech는 현재 확정된 작품(없으면 null). client_utterance_id는 user_speech에만 있다.
    trigger: Literal["user_speech", "auto_commentary"] = "user_speech"
    client_utterance_id: str | None = None
    artwork_id: str | None = None


class TranscriptPayload(BaseModel):
    turn_id: str
    text: str
    timings: TimingValues | None = None


class TurnEndPayload(BaseModel):
    turn_id: str
    total_chunks: int = Field(ge=0)
    timings: TimingValues | None = None


class TurnCancelPayload(BaseModel):
    turn_id: str
    reason: Literal["barge_in", "misfire", "input_error", "artwork_changed"]


class ErrorPayload(BaseModel):
    turn_id: str | None = None
    client_utterance_id: str | None = None
    code: str
    message: str
    retryable: bool = False
    stage: str | None = None
    artwork_id: str | None = None
    timings: TimingValues | None = None


class CandidateResultPayload(BaseModel):
    client_utterance_id: str
    held_turn_id: str | None = None
    result: Literal["request", "ignore", "uncertain", "error"]
    reason: str | None = None  # uncertain·error일 때 사유
    timings: TimingValues | None = None


class Capabilities(BaseModel):
    text_input: bool | None = None
    candidate_input: bool = False
    early_stt: bool | None = None  # 켠 연결만 true로 알린다. 꺼져 있으면 필드를 보내지 않는다(기존 wire와 같다).
    client_metrics: bool | None = None  # client_metrics 이벤트를 받는 서버만 true. 없으면 클라이언트는 보내지 않는다.


class SessionCreatedEvent(BaseModel):
    """연결 직후의 평문 이벤트(ServerEvent 봉투 없음). capabilities가 없으면 모든 선택 기능이 미지원이다."""

    type: Literal["session.created"] = "session.created"
    session_id: str
    mode: str = "scaffold"
    capabilities: Capabilities | None = None

    def to_wire(self) -> dict:
        return self.model_dump(exclude_none=True)


class ServerEvent(BaseModel):
    """Vision 설계서 5절 공통 필드 형식의 서버 이벤트 봉투."""

    event_id: str
    seq: int = Field(ge=0)
    session_id: str
    type: Literal[
        "turn_start",
        "transcript",
        "turn_end",
        "turn_cancel",
        "candidate_result",
        "error",
    ]
    ts: str
    payload: dict


_PAYLOAD_TYPES: dict[str, type[BaseModel]] = {
    "turn_start": TurnStartPayload,
    "transcript": TranscriptPayload,
    "turn_end": TurnEndPayload,
    "turn_cancel": TurnCancelPayload,
    "candidate_result": CandidateResultPayload,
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
        payload=payload.model_dump(exclude={"timings"} if getattr(payload, "timings", None) is None else set()),
    ).model_dump()
