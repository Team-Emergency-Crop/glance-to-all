import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import uuid4

from glance_core.orchestration.artwork_state import ArtworkTracker, tracker_from_env
from glance_core.orchestration.turn_context import DialogueHistory

if TYPE_CHECKING:
    from glance_core.orchestration.auto_commentary import AutoCommentary


@dataclass
class Session:
    session_id: str
    next_frame_seq: int = 0
    # 현재 턴. 발화 ID(client_utterance_id)는 이 턴이 어느 발화에서 시작됐는지 기억한다.
    turn_id: str | None = None
    utterance_id: str | None = None
    turn_task: asyncio.Task | None = field(default=None, repr=False)
    _event_seq: int = field(default=0, repr=False)
    # 프레임별 Vision 관측으로 확정한 현재 작품.
    artwork: ArtworkTracker = field(default_factory=tracker_from_env, repr=False)
    # RAG에 넘길 최근 대화.
    history: DialogueHistory = field(default_factory=DialogueHistory, repr=False)
    # 자동해설 상태. 해설을 끝까지 들은(playback_end) 작품, 작품별 오류 횟수, 현재 자동해설 턴.
    auto_done: set[str] = field(default_factory=set, repr=False)
    auto_attempts: dict[str, int] = field(default_factory=dict, repr=False)
    auto_turn_id: str | None = None
    auto_turn_artwork_id: str | None = None  # UNKNOWN 고정 안내 턴은 None
    unknown_notified: bool = False  # NO_ARTWORK를 보기 전까지 UNKNOWN 안내는 한 번만
    # WebSocket 연결이 붙인 자동해설 실행기. 연결이 없으면 None이다.
    auto: "AutoCommentary | None" = field(default=None, repr=False)
    # 취소된 턴의 사유(turn_id → reason). 턴 기록이 종료 시 꺼내 간다.
    cancel_reasons: dict[str, str] = field(default_factory=dict, repr=False)

    def next_event_seq(self) -> int:
        """서버 이벤트 seq. 세션 안에서 0부터 하나씩 늘린다."""
        seq, self._event_seq = self._event_seq, self._event_seq + 1
        return seq

    def start_turn(self, utterance_id: str | None = None) -> str:
        """이전 턴이 있으면 취소하고 새 turn_id를 발급한다. task는 set_turn_task로 연결한다."""
        self.cancel_turn("replaced")
        self.turn_id = str(uuid4())
        self.utterance_id = utterance_id
        return self.turn_id

    def set_turn_task(self, turn_id: str, task: asyncio.Task) -> None:
        """turn_id가 아직 현재 턴일 때만 task를 연결한다. 아니면 task를 바로 취소한다."""
        if self.turn_id == turn_id:
            self.turn_task = task
        else:
            task.cancel()

    def cancel_turn(self, reason: str = "unspecified") -> None:
        """진행 중인 턴 task를 취소하고 턴 상태를 비운다. reason은 턴 기록에 남는다."""
        if self.turn_active:
            self.cancel_reasons[self.turn_id] = reason  # type: ignore[index]
        task, self.turn_task = self.turn_task, None
        self.turn_id = self.utterance_id = None
        # 턴 task가 스스로 재시도 턴을 시작할 때 자기 자신을 취소하지 않는다.
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    @property
    def turn_running(self) -> bool:
        """턴 task가 아직 끝나지 않았는지. 끝난 턴의 turn_id는 다음 start_turn까지 남는다."""
        return self.turn_task is not None and not self.turn_task.done()

    @property
    def turn_active(self) -> bool:
        """발급됐고 아직 끝나지 않은 턴이 있는지. task 연결 전(speech_end 전)의 턴도 포함한다."""
        return self.turn_id is not None and (self.turn_task is None or not self.turn_task.done())

    def is_current(self, turn_id: str) -> bool:
        """취소·교체된 턴의 늦은 결과를 버릴 때 확인한다."""
        return self.turn_id is not None and self.turn_id == turn_id


class SessionStore:
    """Scaffold: one Core worker, sessions last for the WebSocket connection."""

    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}

    def create(self) -> Session:
        session = Session(session_id=str(uuid4()))
        self._sessions[session.session_id] = session
        return session

    def get(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)

    def active(self) -> list[Session]:
        return list(self._sessions.values())

    def remove(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
