"""턴이 끝날 때 한 줄을 서버 SQLite에 남긴다(표준 라이브러리 sqlite3만 사용).

TURN_RECORD_DB가 비어 있으면 기록하지 않는다. 오디오·영상·API 키는 받지도 저장하지도 않는다.
질문·답변 본문은 DB에만 쓰고 logger에는 내지 않는다.
쓰기는 짧은 동기 호출이다. 취소 중인 task의 finally에서도 await 없이 끝나도록 일부러 동기로 둔다.
"""

import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

ENV_NAME = "TURN_RECORD_DB"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS turn_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    trigger TEXT NOT NULL,
    artwork_id TEXT,
    context_version INTEGER,
    question TEXT,
    answer TEXT,
    status TEXT NOT NULL,
    reason TEXT,
    sources TEXT NOT NULL,
    timings TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turn_records_turn ON turn_records (session_id, turn_id);
"""


@dataclass
class TurnRecord:
    session_id: str
    turn_id: str
    trigger: str  # user_speech / auto_commentary / fixed_notice
    status: str  # completed / cancelled / error
    artwork_id: str | None = None
    context_version: int | None = None
    question: str | None = None
    answer: str | None = None
    reason: str | None = None  # 취소 사유(barge_in 등) 또는 오류 코드
    sources: list[str] = field(default_factory=list)
    timings: dict[str, float] = field(default_factory=dict)
    ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="milliseconds"))


class TurnRecorder:
    def __init__(self, path: str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        # 이벤트 루프 스레드 하나에서만 쓰지만, 종료 처리 등 다른 스레드 접근에도 안전하게 연다.
        self._db = sqlite3.connect(path, timeout=5, isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(_SCHEMA)

    @classmethod
    def from_env(cls) -> "TurnRecorder | None":
        path = os.environ.get(ENV_NAME, "").strip()
        return cls(path) if path else None

    def record(self, row: TurnRecord) -> None:
        self._db.execute(
            "INSERT INTO turn_records (ts, session_id, turn_id, trigger, artwork_id, context_version,"
            " question, answer, status, reason, sources, timings) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                row.ts, row.session_id, row.turn_id, row.trigger, row.artwork_id, row.context_version,
                row.question, row.answer, row.status, row.reason,
                json.dumps(row.sources, ensure_ascii=False), json.dumps(row.timings),
            ),
        )

    def close(self) -> None:
        try:
            self._db.close()
        except sqlite3.Error as error:
            logger.warning("turn record close failed: %s", type(error).__name__)
