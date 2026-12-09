import logging
import math
import os
import time
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)
MAX_TURNS = 3
# 안경이 자기 시계로 잰 Voice 구간. 서버 timings와 같은 dict에 담는다.
CLIENT_METRIC_KEYS = (
    "stop_to_submit_ms",
    "submit_to_first_schedule_ms",
    "submit_to_first_audio_ms",
    "aim_to_first_schedule_ms",
)
# RAG observe_stage의 단계 이름과 timings 키.
RAG_STAGE_KEYS = {
    "routing": "rag_decision_ms",
    "rewriting": "rag_rewrite_ms",
    "retrieval": "rag_retrieval_ms",
    "generation": "rag_generation_ms",
}
# Vision 단계 이름과 timings 키. embed는 대상 선택·크롭·임베딩·DB 검색을 합친 시간이다.
VISION_STAGE_KEYS = {"detect": "v_detect", "embed": "v_embed"}
# 서버 timings 밖에서 들어오는 값이라 서버 값을 갈아 끼울 때 남긴다.
MERGED_KEYS = (*CLIENT_METRIC_KEYS, *RAG_STAGE_KEYS.values(), *VISION_STAGE_KEYS.values())
# 최근 프레임 Vision 값을 턴에 붙일 수 있는 시간과 보관할 세션 수.
FRAME_VISION_TTL_SECONDS = 60.0
MAX_VISION_SESSIONS = 32
# 첫 음성이 나가기 전에 끝난 단계 값을 보관할 턴 수. 넘치면 오래된 턴부터 버린다.
MAX_STAGE_TURNS = 32
# stream_answer를 부른 턴 task의 (session_id, turn_id). 그 뒤에 만드는 task는 값을 복사해 간다.
_rag_turn: ContextVar[tuple[str, str] | None] = ContextVar("live_rag_turn", default=None)


def _server_timings(turn: "LiveTurn", timings) -> dict[str, float]:
    # 서버 값은 통째로 갈아 끼우되, 먼저 도착한 안경 측정 값과 RAG 단계 값은 남긴다.
    values = {key: float(value) for key, value in (timings or {}).items()}
    values.update({key: turn.timings[key] for key in MERGED_KEYS if key in turn.timings})
    return values


@dataclass
class LiveTurn:
    turn_id: str
    trigger: str
    artwork_id: str | None
    phrases: list[str] = field(default_factory=list)
    timings: dict[str, float] = field(default_factory=dict)
    audio: list[bytes] = field(default_factory=list, repr=False)
    done: bool = False
    updated_at: float = field(default_factory=time.time)
    status: str | None = None


@dataclass(frozen=True)
class LiveFrame:
    """마지막으로 작품을 인식(RECOGNIZED)한 안경 프레임. 메모리에만 두고 파일로 저장하지 않는다."""

    version: int
    session_id: str
    frame_seq: int
    artwork_id: str
    title: str | None
    box: tuple[float, float, float, float, float] | None
    image: bytes = field(repr=False)
    at: float = field(default_factory=time.time)


@dataclass(frozen=True)
class FrameVision:
    """세션의 가장 최근 프레임에서 받은 Vision 처리 시간. 프레임에는 turn_id가 없어 세션별로 둔다."""

    frame_seq: int
    timings: dict[str, float]
    at: float


class LiveStore:
    def record_frame(self, session_id, frame_seq, artwork_id, title, box, image: bytes) -> None:
        """요청 경로에서 부르므로 복사·인코딩 없이 참조만 바꾼다. 실패해도 인식 응답에 영향을 주지 않는다."""
        try:
            version = self.frame.version + 1 if self.frame else 1
            self.frame = LiveFrame(version, session_id, frame_seq, artwork_id, title or None, box, image)
        except Exception:
            logger.exception("live frame record failed")

    def __init__(self) -> None:
        self.session_id: str | None = None
        # 마지막 인식 프레임 1장. 세션과 무관하게 가장 최근 것만 둔다(시연 화면용).
        self.frame: LiveFrame | None = None
        self.turns: deque[LiveTurn] = deque(maxlen=MAX_TURNS)
        self.rag_stages: dict[tuple[str, str], dict[str, float]] = {}
        self.frame_vision: dict[str, FrameVision] = {}

    def _turn(self, session_id: str, turn_id: str, trigger: str, artwork_id: str | None) -> LiveTurn:
        if session_id != self.session_id:
            self.session_id = session_id
            self.turns.clear()
        if self.turns and self.turns[-1].turn_id == turn_id:
            return self.turns[-1]
        turn = LiveTurn(turn_id, trigger, artwork_id, timings=dict(self.rag_stages.get((session_id, turn_id), {})))
        # 턴을 처음 기록할 때만 붙인다. 이미 있는 키는 덮어쓰지 않는다.
        turn.timings = {**self._recent_vision(session_id), **turn.timings}
        self.turns.append(turn)
        return turn

    def _recent_vision(self, session_id: str) -> dict[str, float]:
        try:
            latest = self.frame_vision.get(session_id)
            if latest is None or time.monotonic() - latest.at > FRAME_VISION_TTL_SECONDS:
                return {}
            return dict(latest.timings)
        except Exception:
            logger.exception("live state frame vision lookup failed")
            return {}

    def record_frame_vision(self, session_id: str, frame_seq: int, timings) -> None:
        """프레임 요청 경로에서 부른다. 0 이상의 유한한 숫자만 받으며 예외를 내보내지 않는다."""
        try:
            accepted = {
                key: float(timings[stage])
                for stage, key in VISION_STAGE_KEYS.items()
                if isinstance(timings.get(stage), (int, float))
                and not isinstance(timings[stage], bool)
                and math.isfinite(timings[stage])
                and timings[stage] >= 0
            }
            if not accepted:
                return
            self.frame_vision.pop(session_id, None)  # 다시 넣어 오래 안 쓴 세션이 먼저 밀려나게 한다.
            self.frame_vision[session_id] = FrameVision(frame_seq, accepted, time.monotonic())
            while len(self.frame_vision) > MAX_VISION_SESSIONS:
                del self.frame_vision[next(iter(self.frame_vision))]
        except Exception:
            logger.exception("live state frame vision failed")

    def record_phrase(self, session_id, turn_id, trigger, artwork_id, text, timings, audio=None) -> None:
        try:
            turn = self._turn(session_id, turn_id, trigger, artwork_id)
            # TTS 스트림은 한 구절을 여러 청크로 나누며 청크마다 같은 text를 싣는다.
            phrase = (text or "").strip()
            if phrase and turn.phrases[-1:] != [phrase]:
                turn.phrases.append(phrase)
            if audio:
                turn.audio.append(audio)
            turn.timings = _server_timings(turn, timings)
            turn.updated_at = time.time()
        except Exception:
            logger.exception("live state record failed")

    def finish_turn(self, session_id, turn_id, status, timings) -> None:
        try:
            if session_id != self.session_id:
                return
            for turn in reversed(self.turns):
                if turn.turn_id == turn_id:
                    turn.timings = _server_timings(turn, timings)
                    turn.status = status
                    turn.done = True
                    turn.updated_at = time.time()
                    return
        except Exception:
            logger.exception("live state finish failed")

    def record_client_metrics(self, session_id, turn_id, metrics) -> None:
        try:
            if session_id != self.session_id:
                return
            for turn in reversed(self.turns):
                if turn.turn_id == turn_id:
                    accepted = {
                        key: float(value)
                        for key, value in (metrics or {}).items()
                        if key in CLIENT_METRIC_KEYS
                        and isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        and math.isfinite(value)
                        and value >= 0
                    }
                    if accepted:
                        turn.timings = {**turn.timings, **accepted}
                        turn.updated_at = time.time()
                    return
        except Exception:
            logger.exception("live state client metrics failed")

    def record_rag_stage(self, session_id: str, turn_id: str, key: str, duration_ms: float) -> None:
        try:
            self.rag_stages.setdefault((session_id, turn_id), {})[key] = float(duration_ms)
            while len(self.rag_stages) > MAX_STAGE_TURNS:
                del self.rag_stages[next(iter(self.rag_stages))]
            if session_id != self.session_id:
                return
            for turn in reversed(self.turns):
                if turn.turn_id == turn_id:
                    turn.timings = {**turn.timings, key: float(duration_ms)}
                    turn.updated_at = time.time()
                    return
        except Exception:
            logger.exception("live state rag stage failed")

    def get_audio(self, turn_id: str, seq: int) -> bytes | None:
        for turn in reversed(self.turns):
            if turn.turn_id == turn_id:
                return turn.audio[seq] if 0 <= seq < len(turn.audio) else None
        return None


live_store = LiveStore()


def live_rag_stages_enabled() -> bool:
    """LIVE_RAG_STAGES가 0/false/off/no일 때만 끈다."""
    return os.environ.get("LIVE_RAG_STAGES", "").strip().lower() not in ("0", "false", "off", "no")


def observe_rag_stage(kind: str, data: dict) -> None:
    """RAG TraceObserver. 정상 종료한 네 단계의 시간만 남기며, 음성 경로로 예외를 내보내지 않는다."""
    try:
        if kind != "stage_finished" or data.get("status") != "completed":
            return
        key = RAG_STAGE_KEYS.get(data.get("stage"))
        turn = _rag_turn.get()
        if key is not None and turn is not None:
            live_store.record_rag_stage(*turn, key, data["duration_ms"])
    except Exception:
        logger.warning("live rag stage observer failed", exc_info=True)


class LiveRagTurns:
    """RAG 서비스를 감싸 이번 호출의 턴을 observe_rag_stage에 알린다."""

    def __init__(self, rag) -> None:
        self.rag = rag

    def stream_answer(self, context, question, **options):
        # async 함수로 바꾸면 안 된다. 호출한 턴 task에서 바로 설정해야 이후 task들이 값을 물려받는다.
        try:
            _rag_turn.set((context.ref.metadata.session_id, context.ref.turn_id))
        except Exception:
            _rag_turn.set(None)
            logger.warning("live rag turn context failed", exc_info=True)
        return self.rag.stream_answer(context, question, **options)