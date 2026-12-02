"""작품이 확정되면 사용자 발화 없이 해설을 시작하는 세션별 규칙.

상태(auto_done, auto_attempts 등)는 Session에 두고, 이 모듈은 규칙과 이벤트 전송을 맡는다.
네트워크 호출은 주입받은 send/voice/rag로만 한다.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from time import monotonic

from glance.v1 import vision_pb2
from pydantic import BaseModel

from glance_core.api.events import (
    TurnCancelPayload,
    TurnStartPayload,
    build_server_event,
)
from glance_core.orchestration.artwork_state import ArtworkChange
from glance_core.orchestration.rag_port import RagAnswerer
from glance_core.orchestration.sessions import Session
from glance_core.orchestration.voice_turn import (
    UNKNOWN_ARTWORK_MESSAGE,
    TurnOutcome,
    run_auto_turn,
    run_fixed_speech_turn,
)
from glance_core.orchestration.turn_record import TurnRecorder
from glance_core.voice import GeminiVoice

logger = logging.getLogger(__name__)

# 오류로 끝난 자동해설을 작품마다 다시 시도하는 최대 횟수.
MAX_AUTO_RETRIES = 1

_NOT_RECOGNIZED = (
    vision_pb2.RECOGNITION_OUTCOME_UNKNOWN,
    vision_pb2.RECOGNITION_OUTCOME_UNCERTAIN,
)


class AutoCommentary:
    """WebSocket 연결 하나에 붙어 /frames 관측과 playback_end, 사용자 발화를 자동해설 규칙에 반영한다."""

    def __init__(
        self,
        session: Session,
        *,
        send_event: Callable[[dict], Awaitable[None]],
        send_binary: Callable[[bytes], Awaitable[None]],
        get_voice: Callable[[], GeminiVoice | None],
        get_rag: Callable[[], RagAnswerer | None],
        get_recorder: Callable[[], TurnRecorder | None] = lambda: None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.session = session
        self._clock = clock
        # 직전 재생이 끝나길 기다리느라 시작을 미룬 작품이 있는지. 재생이 끝나거나 대기가 만료되면 다시 판단한다.
        self._deferred = False
        self._wake: asyncio.TimerHandle | None = None
        self._get_recorder = get_recorder
        self._send_event = send_event
        self._send_binary = send_binary
        self._get_voice = get_voice
        self._get_rag = get_rag
        # /frames 요청들이 겹쳐도 작품 이벤트와 턴 시작이 순서대로 처리되게 한다.
        self._lock = asyncio.Lock()

    # --- Web/사용자 입력에서 오는 신호 -------------------------------------------------

    async def on_observation(
        self,
        outcome: int,
        change: ArtworkChange,
    ) -> None:
        """프레임 하나를 ArtworkTracker에 넣은 결과를 처리한다. 전송 실패는 HTTP 응답에 영향을 주지 않는다."""
        try:
            async with self._lock:
                await self._on_observation(outcome, change)
        except Exception:
            logger.exception("자동해설 처리 실패: session_id=%s", self.session.session_id)

    def on_playback_end(self, turn_id: str) -> None:
        """현재 자동해설 턴의 재생이 끝났을 때만 그 작품을 완료로 기록한다. 그 밖의 turn_id는 무시한다."""
        session = self.session
        released = session.clear_playback(turn_id)  # 사용자 턴의 재생 완료도 다음 자동해설을 풀어 준다.
        try:
            if not self._is_current_auto_turn(turn_id):
                return
            artwork_id = session.auto_turn_artwork_id
            session.auto_turn_id = session.auto_turn_artwork_id = None
            if artwork_id is not None:
                session.auto_done.add(artwork_id)
        finally:
            if released:
                self._schedule_resume()

    def on_playback_abort(self, turn_id: str, outcome: str, reason: str) -> bool:
        """Web 재생이 끝까지 가지 못했다는 통지. 처리했으면 True.

        현재 자동해설 턴이 아니면(사용자 턴, 교체·취소된 턴의 늦은 통지, 같은 턴의 중복 통지) 무시한다.
        stopped는 오류 아닌 중단이라 playback_end처럼 제공 처리한다. error는 제공 처리하지 않고
        작품별 오류 횟수(auto_attempts)에 한 번 반영한다. 이후 사용자 발화·후보 request가 와도
        이 턴 때문에 제공 처리되지 않도록 현재 자동해설 턴 상태를 비운다.
        """
        session = self.session
        released = session.clear_playback(turn_id)
        handled = self._on_auto_playback_abort(turn_id, outcome, reason)
        if released:
            self._schedule_resume()
        return handled

    def _on_auto_playback_abort(self, turn_id: str, outcome: str, reason: str) -> bool:
        session = self.session
        if not self._is_current_auto_turn(turn_id):
            logger.info(
                "playback_abort ignored: session_id=%s turn_id=%s outcome=%s", session.session_id, turn_id, outcome
            )
            return False
        failed = outcome == "error"
        artwork_id = session.auto_turn_artwork_id
        session.auto_turn_id = session.auto_turn_artwork_id = None
        if session.turn_active:  # 아직 생성·전송 중이면 정리한다. Web이 이미 멈췄으므로 turn_cancel은 보내지 않는다.
            session.cancel_turn(
                "playback_error" if failed else "playback_stopped",
                error_code="PLAYBACK_ERROR" if failed else None,
            )
        if artwork_id is not None:
            if failed:
                session.auto_attempts[artwork_id] = session.auto_attempts.get(artwork_id, 0) + 1
            else:
                session.auto_done.add(artwork_id)
        logger.info(
            "playback_abort: session_id=%s turn_id=%s outcome=%s reason=%s", session.session_id, turn_id, outcome, reason
        )
        return True

    def on_user_speech_start(self) -> None:
        """사용자 발화가 자동해설을 끊는다(barge-in). 취소 전에 호출해 그 작품을 완료로 기록한다."""
        session = self.session
        if session.auto_turn_id is None or not session.is_current(session.auto_turn_id):
            return
        artwork_id = session.auto_turn_artwork_id
        session.auto_turn_id = session.auto_turn_artwork_id = None
        if artwork_id is not None:
            session.auto_done.add(artwork_id)

    def close(self) -> None:
        """연결이 끝났다. 예약한 재개를 취소한다."""
        self._deferred = False
        if self._wake is not None:
            self._wake.cancel()
            self._wake = None

    # --- 내부 규칙 ------------------------------------------------------------------

    def _playback_pending(self) -> bool:
        """직전 턴의 재생 완료 신호를 아직 기다려야 하는지. 한계 시각이 지나면 대기를 끝낸다."""
        session = self.session
        if session.playback_turn_id is None:
            return False
        if self._clock() >= session.playback_deadline:
            logger.warning(
                "playback end timeout: session_id=%s turn_id=%s", session.session_id, session.playback_turn_id
            )
            session.playback_turn_id = None
            return False
        return True

    def _defer(self) -> None:
        """재생이 끝나거나 대기가 만료될 때 다시 시작을 판단하도록 예약한다."""
        self._deferred = True
        if self._wake is not None:
            self._wake.cancel()
        delay = max(0.0, self.session.playback_deadline - self._clock()) + 0.01
        self._wake = asyncio.get_running_loop().call_later(delay, self._schedule_resume)

    def _schedule_resume(self) -> None:
        if not self._deferred:
            return
        try:
            task = asyncio.get_running_loop().create_task(self._resume())
        except RuntimeError:
            return
        task.add_done_callback(_consume_task_result)

    async def _resume(self) -> None:
        async with self._lock:
            if not self._deferred or self._playback_pending():
                return
            self._deferred = False
            if self._wake is not None:
                self._wake.cancel()
                self._wake = None
            try:
                await self._on_confirmed()
            except Exception:
                logger.exception("자동해설 재개 실패: session_id=%s", self.session.session_id)

    def _is_current_auto_turn(self, turn_id: str) -> bool:
        session = self.session
        return (
            session.auto_turn_id is not None
            and session.auto_turn_id == turn_id
            and session.is_current(turn_id)
        )

    async def _emit(self, payload: BaseModel) -> None:
        session = self.session
        await self._send_event(build_server_event(session.session_id, session.next_event_seq(), payload))

    async def _on_observation(self, outcome: int, change: ArtworkChange) -> None:
        session = self.session
        if outcome == vision_pb2.RECOGNITION_OUTCOME_NO_ARTWORK:
            session.unknown_notified = False
        if change is ArtworkChange.SWITCHED:
            await self._on_confirmed()
        elif change is ArtworkChange.CLEARED:
            return  # 해제는 이벤트 없이 상태만 비운다.
        elif outcome in _NOT_RECOGNIZED and session.artwork.current is None:
            await self._maybe_notify_unknown()

    async def _on_confirmed(self) -> None:
        session = self.session
        artwork = session.artwork.current
        if artwork is None:
            return
        artwork_id = artwork.artwork_id

        running = session.auto_turn_id
        if running is not None and session.is_current(running):
            if session.auto_turn_artwork_id == artwork_id:
                return  # 같은 작품이 다시 확정됐고 해설이 아직 진행 중이면 그대로 둔다.
            await self._cancel_auto_turn()
        if artwork_id in session.auto_done:
            return
        if session.auto_attempts.get(artwork_id, 0) > MAX_AUTO_RETRIES:
            return
        if session.turn_active or self._get_voice() is None:
            return  # 사용자 턴을 끊지 않는다. 음성 설정이 없으면 시작하지 않는다.
        if self._playback_pending():
            self._defer()  # 직전 답변이 아직 재생 중일 수 있다. 끝나면 이 작품으로 다시 판단한다.
            return
        await self._start_turn(artwork_id)

    async def _cancel_auto_turn(self) -> None:
        """진행 중인 자동해설 턴을 artwork_changed로 취소하고 그 작품을 완료로 기록한다."""
        session = self.session
        turn_id = session.auto_turn_id
        artwork_id = session.auto_turn_artwork_id
        session.auto_turn_id = session.auto_turn_artwork_id = None
        session.cancel_turn("artwork_changed")
        if artwork_id is not None:
            session.auto_done.add(artwork_id)
        if turn_id is not None:
            await self._emit(TurnCancelPayload(turn_id=turn_id, reason="artwork_changed"))

    async def _maybe_notify_unknown(self) -> None:
        session = self.session
        voice = self._get_voice()
        if session.unknown_notified or voice is None or session.turn_active or self._playback_pending():
            return  # 재생 중이면 시작하지 않는다. 프레임마다 다시 판단하므로 따로 예약하지 않는다.
        session.unknown_notified = True  # auto_done에는 넣지 않는다.
        await self._start_turn(None)

    async def _start_turn(self, artwork_id: str | None) -> None:
        """새 자동 턴을 발급하고 task로 돌린다. artwork_id가 None이면 UNKNOWN 고정 안내다."""
        session = self.session
        turn_id = self._begin(artwork_id)
        await self._emit(
            TurnStartPayload(turn_id=turn_id, trigger="auto_commentary", artwork_id=artwork_id)
        )
        task = asyncio.create_task(self._run(turn_id, artwork_id))
        task.add_done_callback(_consume_task_result)
        session.set_turn_task(turn_id, task)

    def _begin(self, artwork_id: str | None) -> str:
        session = self.session
        turn_id = session.start_turn(trigger="auto_commentary" if artwork_id else "fixed_notice")
        session.auto_turn_id = turn_id
        session.auto_turn_artwork_id = artwork_id
        return turn_id

    async def _run(self, turn_id: str, artwork_id: str | None) -> None:
        session = self.session
        voice = self._get_voice()
        if voice is None:
            return
        if artwork_id is None:
            await run_fixed_speech_turn(
                session, turn_id, UNKNOWN_ARTWORK_MESSAGE, voice, self._send_event, self._send_binary,
                recorder=self._get_recorder(),
            )
            return
        while True:
            outcome = await run_auto_turn(
                session, turn_id, voice, self._get_rag(), self._send_event, self._send_binary,
                recorder=self._get_recorder(),
            )
            if outcome is not TurnOutcome.ERROR:
                return  # 완료는 playback_end를 받아야 기록한다.
            attempts = session.auto_attempts.get(artwork_id, 0) + 1
            session.auto_attempts[artwork_id] = attempts
            current = session.artwork.current
            if (
                attempts > MAX_AUTO_RETRIES
                or not session.is_current(turn_id)
                or current is None
                or current.artwork_id != artwork_id
            ):
                if session.auto_turn_id == turn_id:
                    session.auto_turn_id = session.auto_turn_artwork_id = None
                return
            # 같은 task 안에서 새 turn_id로 한 번 더 시도한다.
            turn_id = self._begin(artwork_id)
            session.set_turn_task(turn_id, asyncio.current_task())  # type: ignore[arg-type]
            await self._emit(
                TurnStartPayload(turn_id=turn_id, trigger="auto_commentary", artwork_id=artwork_id)
            )


def _consume_task_result(task: asyncio.Task) -> None:
    # 연결이 끊긴 뒤 송신 실패 등으로 끝난 턴의 예외를 "never retrieved" 경고 없이 버린다.
    if not task.cancelled():
        task.exception()
