"""후보 발화 판별: 해설 턴을 유지한 채 STT를 한 번 실행해 요청 여부를 정한다.

candidate_end를 받으면 Session이 비운 후보(pending_decision)의 PCM을 전사한다.
- 전사가 비어 있음 → ignore. 대화 이력·해설 완료 처리·턴 기록을 건드리지 않는다.
- 전사가 있음 → request. 보류 중인 해설 턴을 barge_in으로 취소하고, 같은 전사로 사용자 턴을 시작한다.
- STT 실패·시간 초과·검증 실패 → error(reason에 코드). 해설 턴은 그대로 둔다.
요청 결과는 candidate_result → turn_cancel(보류 턴이 진행 중이었을 때) → turn_start → transcript … 순서로 보낸다.
판별 중에 새 후보·취소·작품 변경·보류 턴 교체가 생기면 늦은 결과를 버리고 CANDIDATE_INVALIDATED로 알린다.
"""

import asyncio
import logging
import math
import os
from collections.abc import Awaitable, Callable
from time import monotonic

from pydantic import BaseModel

from glance_core.api.events import (
    CandidateResultPayload,
    TurnCancelPayload,
    TurnStartPayload,
    build_server_event,
)
from glance_core.orchestration.rag_port import RagAnswerer
from glance_core.orchestration.sessions import (
    CANDIDATE_INVALIDATED,
    Candidate,
    CandidateResult,
    Session,
)
from glance_core.orchestration.turn_record import TurnRecorder
from glance_core.orchestration.voice_turn import INPUT_SAMPLE_RATE_HZ, run_transcribed_turn
from glance_core.voice import AudioPayload, GeminiVoice, VoiceError

logger = logging.getLogger(__name__)

# 후보 판별(STT 포함)에 쓸 수 있는 최대 시간. 넘으면 CANDIDATE_STT_TIMEOUT으로 응답하고 해설 턴은 그대로 둔다.
CANDIDATE_STT_TIMEOUT_S = 2.0

# 기능을 끄는 환경 변수. 비어 있거나 0/false/off/no가 아니면 켜진다(기본 켜짐).
ENV_NAME = "CANDIDATE_INPUT_ENABLED"
_OFF_VALUES = frozenset({"0", "false", "off", "no"})

# STT 제한 시간(초)을 바꾸는 환경 변수. 비어 있거나 숫자가 아니거나 0 이하이면 기본값을 쓴다.
STT_TIMEOUT_ENV_NAME = "CANDIDATE_STT_TIMEOUT_S"

CANDIDATE_STT_TIMEOUT = "CANDIDATE_STT_TIMEOUT"
VOICE_NOT_CONFIGURED = "VOICE_NOT_CONFIGURED"
AUDIO_LENGTH_MISMATCH = "AUDIO_LENGTH_MISMATCH"
AUDIO_FORMAT_MISMATCH = "AUDIO_FORMAT_MISMATCH"
INTERNAL_ERROR = "INTERNAL_ERROR"


def candidate_input_enabled() -> bool:
    """후보 발화를 처리하고 capabilities.candidate_input으로 알릴지. 연결마다 읽는다."""
    return os.environ.get(ENV_NAME, "").strip().lower() not in _OFF_VALUES


def candidate_stt_timeout() -> float:
    """후보 STT 제한 시간(초). 환경 변수가 없으면 기본값, 잘못된 값이면 경고 후 기본값. 연결마다 읽는다."""
    raw = os.environ.get(STT_TIMEOUT_ENV_NAME)
    if raw is None:
        return CANDIDATE_STT_TIMEOUT_S
    try:
        value = float(raw.strip())
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        logger.warning("invalid %s=%r: using default %.1fs", STT_TIMEOUT_ENV_NAME, raw, CANDIDATE_STT_TIMEOUT_S)
        return CANDIDATE_STT_TIMEOUT_S
    return value


class CandidateResolver:
    """WebSocket 연결 하나에 붙어 끝난 후보를 판별한다. 판별은 수신 루프를 막지 않도록 task에서 돌린다."""

    def __init__(
        self,
        session: Session,
        *,
        send_event: Callable[[dict], Awaitable[None]],
        send_binary: Callable[[bytes], Awaitable[None]],
        get_voice: Callable[[], GeminiVoice | None],
        get_rag: Callable[[], RagAnswerer | None],
        get_recorder: Callable[[], TurnRecorder | None] = lambda: None,
        stt_timeout: float = CANDIDATE_STT_TIMEOUT_S,
    ) -> None:
        self.session = session
        self._send_event = send_event
        self._send_binary = send_binary
        self._get_voice = get_voice
        self._get_rag = get_rag
        self._get_recorder = get_recorder
        self._stt_timeout = stt_timeout

    async def resolve(self, client_utterance_id: str, byte_length: int, ended: CandidateResult) -> None:
        """end_candidate의 결과를 판별하고 candidate_result를 보낸다(요청이면 사용자 턴까지 시작한다)."""
        started = monotonic()
        candidate = ended.candidate
        held = candidate.held_turn_id if candidate is not None else None
        audio_bytes = candidate.byte_length if candidate is not None else 0
        stt_ms: float | None = None

        async def fail(code: str) -> None:
            await self._send_result(client_utterance_id, held, "error", audio_bytes, started, stt_ms, code)

        if not ended.ok or candidate is None:
            await fail(ended.code or INTERNAL_ERROR)
            return
        pcm = bytes(candidate.pcm)
        candidate.pcm = bytearray()  # 전사에 쓸 사본만 남기고 후보가 오디오를 붙들지 않게 한다.
        if len(pcm) != byte_length:
            self._drop(candidate)
            await fail(AUDIO_LENGTH_MISMATCH)
            return
        if len(pcm) % 2:
            self._drop(candidate)
            await fail(AUDIO_FORMAT_MISMATCH)
            return
        voice = self._get_voice()
        if voice is None:
            self._drop(candidate)
            await fail(VOICE_NOT_CONFIGURED)
            return
        if not self._is_valid(candidate):
            await fail(CANDIDATE_INVALIDATED)
            return

        stt_started = monotonic()
        code: str | None = None
        text = ""
        try:
            async with asyncio.timeout(self._stt_timeout):
                transcript = await voice.transcribe(AudioPayload(data=pcm, sample_rate_hz=INPUT_SAMPLE_RATE_HZ))
            text = transcript.text.strip()
        except TimeoutError:
            code = CANDIDATE_STT_TIMEOUT
            logger.warning("candidate stt timeout: session_id=%s candidate_id=%s timeout_s=%s",
                           self.session.session_id, client_utterance_id, self._stt_timeout)
        except VoiceError as error:
            code = error.code
        except Exception:
            logger.exception("candidate stt failed: session_id=%s candidate_id=%s", self.session.session_id,
                             client_utterance_id)
            code = INTERNAL_ERROR
        finally:
            stt_ms = round((monotonic() - stt_started) * 1000, 1)

        if code is not None:
            self._drop(candidate)
            await fail(code)
            return
        if not self._is_valid(candidate):
            await fail(CANDIDATE_INVALIDATED)
            return
        self._drop(candidate)
        if not text:
            await self._send_result(client_utterance_id, held, "ignore", audio_bytes, started, stt_ms, None)
            return
        await self._start_request(candidate, text, audio_bytes, started, stt_ms)

    # --- 내부 ------------------------------------------------------------------------

    def _drop(self, candidate: Candidate) -> None:
        """판별이 끝난 후보를 pending에서 내린다. 이미 다른 후보로 바뀌었으면 건드리지 않는다."""
        if self.session.pending_decision is candidate:
            self.session.pending_decision = None

    def _is_valid(self, candidate: Candidate) -> bool:
        """후보가 아직 최신이고 시작 당시의 작품·보류 턴과 같은지."""
        session = self.session
        return (
            session.pending_decision is candidate
            and candidate.context_version == session.artwork.context_version
            and (candidate.held_turn_id is None or candidate.held_turn_id == session.turn_id)
        )

    async def _emit(self, payload: BaseModel) -> None:
        session = self.session
        await self._send_event(build_server_event(session.session_id, session.next_event_seq(), payload))

    async def _send_result(
        self,
        client_utterance_id: str,
        held: str | None,
        decision: str,
        audio_bytes: int,
        started: float,
        stt_ms: float | None,
        code: str | None,
    ) -> None:
        """측정용 로그 한 줄을 남기고 candidate_result를 보낸다. 전송에 실패해도 로그는 남는다."""
        logger.info(
            "candidate_result session_id=%s candidate_id=%s decision=%s stt_ms=%s audio_bytes=%d error=%s",
            self.session.session_id, client_utterance_id, decision,
            "-" if stt_ms is None else stt_ms, audio_bytes, code or "-",
        )
        timings = {"server_elapsed_ms": round((monotonic() - started) * 1000, 1)}
        if stt_ms is not None:
            timings["stt_ms"] = stt_ms
        await self._emit(
            CandidateResultPayload(
                client_utterance_id=client_utterance_id, held_turn_id=held, result=decision,  # type: ignore[arg-type]
                reason=code, timings=timings,
            )
        )

    async def _start_request(
        self, candidate: Candidate, text: str, audio_bytes: int, started: float, stt_ms: float | None
    ) -> None:
        """보류한 해설을 취소하고 같은 전사로 사용자 턴을 시작한다. STT는 다시 호출하지 않는다."""
        session = self.session
        cid = candidate.client_utterance_id
        voice = self._get_voice()
        if voice is None:  # STT와 지금 사이에 연결이 닫힌 경우 등
            await self._send_result(cid, candidate.held_turn_id, "error", audio_bytes, started, stt_ms,
                                    VOICE_NOT_CONFIGURED)
            return
        # 상태 전환은 await 없이 끝낸다. 자동해설을 끊는 발화이므로 취소 전에 그 작품을 완료로 기록한다(barge-in과 같다).
        if session.auto is not None:
            session.auto.on_user_speech_start()
        interrupted = session.turn_id if session.turn_active else None
        session.cancel_turn("barge_in")
        turn_id = session.start_turn(cid)
        current = session.artwork.current
        artwork_id = current.artwork_id if current else None

        await self._send_result(cid, candidate.held_turn_id, "request", audio_bytes, started, stt_ms, None)
        if interrupted is not None:
            await self._emit(TurnCancelPayload(turn_id=interrupted, reason="barge_in"))
        await self._emit(
            TurnStartPayload(turn_id=turn_id, trigger="user_speech", client_utterance_id=cid, artwork_id=artwork_id)
        )
        task = asyncio.create_task(
            run_transcribed_turn(
                session, turn_id, text, voice, self._get_rag(), self._send_event, self._send_binary,
                stt_ms=stt_ms, recorder=self._get_recorder(),
            )
        )
        task.add_done_callback(_consume_task_result)
        session.set_turn_task(turn_id, task)


def _consume_task_result(task: asyncio.Task) -> None:
    # 연결이 끊긴 뒤 송신 실패 등으로 끝난 턴의 예외를 "never retrieved" 경고 없이 버린다.
    if not task.cancelled():
        task.exception()
