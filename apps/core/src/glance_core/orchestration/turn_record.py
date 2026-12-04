"""턴이 끝날 때 한 줄을 서버 SQLite에 남긴다(표준 라이브러리 sqlite3만 사용).

TURN_RECORD_DB가 비어 있으면 기록하지 않는다. 오디오·영상·API 키는 받지도 저장하지도 않는다.
(서버가 보낸 TTS 음성 저장은 TTS_AUDIO_DIR로 따로 켜며 tts_audio.py가 맡는다.)
질문·답변 본문은 DB에만 쓰고 logger에는 내지 않는다.
쓰기는 전용 writer 스레드 하나가 상한 있는 큐에서 꺼내 직렬화한다. record()는 큐에 넣고 바로 돌아오며
(취소 중인 task의 finally에서도 await 없이 끝난다) SQLite 잠금 대기는 이벤트 루프에 닿지 않는다.
쓰기 실패·큐 포화·종료 후 호출은 본문 없이 예외 클래스 이름만 warning으로 남기고 턴 처리에는 영향을 주지 않는다.
"""

import asyncio
import json
import logging
import os
import queue
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

ENV_NAME = "TURN_RECORD_DB"
DEFAULT_QUEUE_SIZE = 1024
DEFAULT_CLOSE_TIMEOUT_S = 10.0
_STOP = object()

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
CREATE TABLE IF NOT EXISTS client_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_id TEXT,
    client_utterance_id TEXT,
    input_mode TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    timings TEXT NOT NULL,
    counts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_client_metrics_turn ON client_metrics (session_id, turn_id);
"""


@dataclass
class TurnRecord:
    session_id: str
    turn_id: str
    trigger: str  # user_speech / auto_commentary / fixed_notice
    status: str  # completed / cancelled / error(입력 오류 포함)
    artwork_id: str | None = None
    context_version: int | None = None
    question: str | None = None
    answer: str | None = None
    reason: str | None = None  # 취소 사유(barge_in 등) 또는 오류 코드(INVALID_AUDIO 등)
    sources: list[str] = field(default_factory=list)
    timings: dict[str, float] = field(default_factory=dict)
    ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="milliseconds"))


@dataclass
class ClientMetricsRecord:
    """클라이언트가 client_metrics로 보낸 한 턴의 측정(클라이언트 시계 기준 ms). turn_records와 (session_id, turn_id)로 잇는다."""

    session_id: str
    input_mode: str
    status: str
    turn_id: str | None = None
    client_utterance_id: str | None = None
    reason: str | None = None
    timings: dict[str, float] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="milliseconds"))


class TurnRecorder:
    def __init__(
        self, path: str, *, queue_size: int = DEFAULT_QUEUE_SIZE, busy_timeout_ms: int = 5000
    ) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._queue: queue.Queue = queue.Queue(maxsize=queue_size)
        # _closed와 큐 삽입을 묶어, 수락한 기록이 항상 종료 신호보다 앞에 오게 한다.
        self._lock = threading.Lock()
        self._closed = False
        self._ready = threading.Event()
        self._init_error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._run, args=(path, busy_timeout_ms), name="turn-record-writer", daemon=True
        )
        self._thread.start()
        self._ready.wait()
        if self._init_error is not None:
            self._thread.join()
            raise self._init_error

    @classmethod
    def from_env(cls) -> "TurnRecorder | None":
        path = os.environ.get(ENV_NAME, "").strip()
        return cls(path) if path else None

    def record(self, row: TurnRecord | ClientMetricsRecord) -> None:
        """큐에 넣고 바로 돌아온다. 큐가 가득 찼거나 이미 닫혔으면 버리고 이유만 남긴다."""
        with self._lock:
            if self._closed:
                reason = "RecorderClosed"
            else:
                try:
                    self._queue.put_nowait(row)
                    return
                except queue.Full:
                    reason = "QueueFull"
        logger.warning("turn record dropped: reason=%s", reason)

    def flush(self, timeout: float = 5.0) -> bool:
        """지금까지 수락한 기록이 모두 처리될 때까지 기다린다(블로킹 호출. 테스트·점검용)."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)
        return True

    def close(self, timeout: float = DEFAULT_CLOSE_TIMEOUT_S) -> None:
        """수락한 기록을 모두 쓴 뒤 writer를 멈추고 DB를 닫는다. 여러 번 불러도 안전하다."""
        with self._lock:
            first, self._closed = not self._closed, True
        if first:
            try:
                self._queue.put(_STOP, timeout=timeout)
            except queue.Full:
                logger.warning("turn record close failed: reason=QueueFull")
        self._thread.join(timeout)
        if self._thread.is_alive():
            logger.warning("turn record close timed out")

    async def aclose(self, timeout: float = DEFAULT_CLOSE_TIMEOUT_S) -> None:
        await asyncio.to_thread(self.close, timeout)

    def _run(self, path: str, busy_timeout_ms: int) -> None:
        # SQLite 연결은 이 스레드에서만 만들고 쓴다.
        try:
            db = sqlite3.connect(path, timeout=busy_timeout_ms / 1000, isolation_level=None)
            try:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
                db.executescript(_SCHEMA)
            except BaseException:
                db.close()
                raise
        except BaseException as error:
            self._init_error = error
            self._ready.set()
            return
        self._ready.set()
        try:
            while True:
                item = self._queue.get()
                try:
                    if item is _STOP:
                        return
                    try:
                        self._insert(db, item)
                    except Exception as error:
                        logger.warning("turn record failed: error=%s", type(error).__name__)
                finally:
                    self._queue.task_done()
        finally:
            try:
                db.close()
            except sqlite3.Error as error:
                logger.warning("turn record close failed: %s", type(error).__name__)

    @staticmethod
    def _insert(db: sqlite3.Connection, row: TurnRecord | ClientMetricsRecord) -> None:
        if isinstance(row, ClientMetricsRecord):
            db.execute(
                "INSERT INTO client_metrics (ts, session_id, turn_id, client_utterance_id, input_mode, status,"
                " reason, timings, counts) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    row.ts, row.session_id, row.turn_id, row.client_utterance_id, row.input_mode, row.status,
                    row.reason, json.dumps(row.timings), json.dumps(row.counts),
                ),
            )
            return
        db.execute(
            "INSERT INTO turn_records (ts, session_id, turn_id, trigger, artwork_id, context_version,"
            " question, answer, status, reason, sources, timings) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                row.ts, row.session_id, row.turn_id, row.trigger, row.artwork_id, row.context_version,
                row.question, row.answer, row.status, row.reason,
                json.dumps(row.sources, ensure_ascii=False), json.dumps(row.timings),
            ),
        )
