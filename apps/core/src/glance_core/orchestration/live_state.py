import logging
import math
import time
from collections import deque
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


def _server_timings(turn: "LiveTurn", timings) -> dict[str, float]:
    # 서버 값은 통째로 갈아 끼우되, 먼저 도착한 안경 측정 값은 남긴다.
    values = {key: float(value) for key, value in (timings or {}).items()}
    values.update({key: turn.timings[key] for key in CLIENT_METRIC_KEYS if key in turn.timings})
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


class LiveStore:
    def __init__(self) -> None:
        self.session_id: str | None = None
        self.turns: deque[LiveTurn] = deque(maxlen=MAX_TURNS)

    def _turn(self, session_id: str, turn_id: str, trigger: str, artwork_id: str | None) -> LiveTurn:
        if session_id != self.session_id:
            self.session_id = session_id
            self.turns.clear()
        if self.turns and self.turns[-1].turn_id == turn_id:
            return self.turns[-1]
        turn = LiveTurn(turn_id, trigger, artwork_id)
        self.turns.append(turn)
        return turn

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

    def get_audio(self, turn_id: str, seq: int) -> bytes | None:
        for turn in reversed(self.turns):
            if turn.turn_id == turn_id:
                return turn.audio[seq] if 0 <= seq < len(turn.audio) else None
        return None


live_store = LiveStore()