from dataclasses import dataclass
from uuid import uuid4


@dataclass
class Session:
    session_id: str
    next_frame_seq: int = 0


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

    def remove(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
