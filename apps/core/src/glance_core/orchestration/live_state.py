import logging
import time
from collections import deque
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)
MAX_TURNS = 3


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
            turn.timings = {key: float(value) for key, value in (timings or {}).items()}
            turn.updated_at = time.time()
        except Exception:
            logger.exception("live state record failed")

    def finish_turn(self, session_id, turn_id, status, timings) -> None:
        try:
            if session_id != self.session_id:
                return
            for turn in reversed(self.turns):
                if turn.turn_id == turn_id:
                    turn.timings = {key: float(value) for key, value in (timings or {}).items()}
                    turn.status = status
                    turn.done = True
                    turn.updated_at = time.time()
                    return
        except Exception:
            logger.exception("live state finish failed")

    def get_audio(self, turn_id: str, seq: int) -> bytes | None:
        for turn in reversed(self.turns):
            if turn.turn_id == turn_id:
                return turn.audio[seq] if 0 <= seq < len(turn.audio) else None
        return None


live_store = LiveStore()