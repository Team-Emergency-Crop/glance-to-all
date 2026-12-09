"""안경이 보낸 프레임과 Vision 판정을 갤러리 보강용으로 남긴다(표준 라이브러리만 사용).

FRAME_SAVE_DIR가 비어 있으면 저장하지 않는다. 켜면 프레임마다 JPEG 한 장과 frames.jsonl 한 줄(판정·후보 점수·박스)을 쓴다.
프레임에는 관람객이 찍힐 수 있으므로 필요한 동안만 켜고, 서버 밖으로 옮기거나 커밋하지 않는다.
파일 쓰기는 전용 스레드가 상한 있는 큐에서 꺼내 처리한다. save()는 큐에 넣고 바로 돌아오므로 프레임 응답 지연에 닿지 않으며,
쓰기 실패·큐 포화·저장 상한 도달은 warning만 남긴다.
"""

import json
import logging
import os
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

ENV_NAME = "FRAME_SAVE_DIR"
MAX_ENV_NAME = "FRAME_SAVE_MAX"
DEFAULT_MAX_FRAMES = 5000  # 켜 둔 채 잊어도 디스크를 계속 채우지 않도록 하는 상한
QUEUE_SIZE = 64
_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")


@dataclass
class SavedFrame:
    session_id: str
    frame_seq: int
    jpeg: bytes = field(repr=False)
    result: dict  # outcome, candidates, target_box 등 JSON으로 쓸 판정 요약
    at: float = field(default_factory=time.time)


def frame_file_name(frame: SavedFrame) -> str:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(frame.at))
    return f"{stamp}_{_UNSAFE.sub('-', frame.session_id)[:64] or 'unknown'}_{frame.frame_seq:06d}.jpg"


class FrameSaver:
    def __init__(self, directory: Path, max_frames: int = DEFAULT_MAX_FRAMES):
        self.directory = directory
        self.max_frames = max_frames
        directory.mkdir(parents=True, exist_ok=True)
        self.saved = sum(1 for _ in directory.glob("*.jpg"))
        self._queue: queue.Queue = queue.Queue(maxsize=QUEUE_SIZE)
        self._thread = threading.Thread(target=self._run, name="frame-saver", daemon=True)
        self._thread.start()

    @classmethod
    def from_env(cls) -> "FrameSaver | None":
        value = os.environ.get(ENV_NAME, "").strip()
        if not value:
            return None
        try:
            max_frames = int(os.environ.get(MAX_ENV_NAME, "").strip() or DEFAULT_MAX_FRAMES)
        except ValueError:
            max_frames = DEFAULT_MAX_FRAMES
        return cls(Path(value), max_frames)

    def save(self, frame: SavedFrame) -> None:
        try:
            self._queue.put_nowait(frame)
        except queue.Full:
            logger.warning("프레임 저장 큐가 가득 차 프레임 하나를 버렸습니다.")

    def _run(self) -> None:
        while True:
            frame = self._queue.get()
            try:
                if self.saved < self.max_frames:
                    self._write(frame)
                    self.saved += 1
                    if self.saved == self.max_frames:
                        logger.warning("프레임 저장 상한(%d장)에 도달해 더 저장하지 않습니다.", self.max_frames)
            except OSError as error:
                logger.warning("프레임을 저장하지 못했습니다(%s).", type(error).__name__)
            finally:
                self._queue.task_done()

    def _write(self, frame: SavedFrame) -> None:
        name = frame_file_name(frame)
        (self.directory / name).write_bytes(frame.jpeg)
        line = {"file": name, "at": round(frame.at, 3), "session_id": frame.session_id,
                "frame_seq": frame.frame_seq, **frame.result}
        with (self.directory / "frames.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False) + "\n")

    def join(self, timeout: float = 5.0) -> None:
        """테스트용: 큐에 넣은 프레임을 다 쓸 때까지 기다린다."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
