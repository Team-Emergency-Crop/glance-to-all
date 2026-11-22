"""후보 발화 판별: 해설 턴을 유지한 채 STT를 한 번 실행해 요청 여부를 정한다.

candidate_end를 받으면 Session이 비운 후보(pending_decision)의 PCM을 전사한다.
- 전사가 비어 있음 → ignore. 대화 이력·해설 완료 처리·턴 기록을 건드리지 않는다.
- 전사가 있음 → request. 보류 중인 해설 턴을 barge_in으로 취소하고, 같은 전사로 사용자 턴을 시작한다.
- STT 실패·시간 초과·검증 실패 → error(reason에 코드). 해설 턴은 그대로 둔다.
요청 결과는 candidate_result → turn_cancel(보류 턴이 진행 중이었을 때) → turn_start → transcript … 순서로 보낸다.
판별 중에 새 후보·취소·작품 변경·보류 턴 교체가 생기면 늦은 결과를 버리고 CANDIDATE_INVALIDATED로 알린다.

STT 미리 시작(선택, 기본 꺼짐): capabilities.early_stt가 true이면 Web이 후보 중 0.5초 무음에 candidate_draft를 보내고,
Core는 그때까지의 PCM으로 STT를 먼저 시작한다. 새 draft가 오면 이전 draft task를 취소하고 새로 시작한다.
candidate_end의 byte_length가 최신 draft와 같으면 그 전사를 쓰고(STT 재호출 없음),
다르면 draft 결과를 버리고 최종 PCM으로 STT를 한 번 한다. draft가 실패·시간 초과여도 candidate_end에서 한 번만 다시 시도한다.
"""

import asyncio
import logging
import math
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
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
    CandidateDraft,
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

# STT 미리 시작을 켜는 환경 변수. 1/true/on/yes일 때만 켜진다(기본 꺼짐).
EARLY_STT_ENV_NAME = "CANDIDATE_EARLY_STT_ENABLED"
_ON_VALUES = frozenset({"1", "true", "on", "yes"})

CANDIDATE_STT_TIMEOUT = "CANDIDATE_STT_TIMEOUT"
VOICE_NOT_CONFIGURED = "VOICE_NOT_CONFIGURED"
AUDIO_LENGTH_MISMATCH = "AUDIO_LENGTH_MISMATCH"
AUDIO_FORMAT_MISMATCH = "AUDIO_FORMAT_MISMATCH"
INTERNAL_ERROR = "INTERNAL_ERROR"


def candidate_input_enabled() -> bool:
    """후보 발화를 처리하고 capabilities.candidate_input으로 알릴지. 연결마다 읽는다."""
    return os.environ.get(ENV_NAME, "").strip().lower() not in _OFF_VALUES


def early_stt_enabled() -> bool:
    """후보의 STT 미리 시작(candidate_draft)을 처리하고 capabilities.early_stt로 알릴지. 연결마다 읽는다."""
    return os.environ.get(EARLY_STT_ENV_NAME, "").strip().lower() in _ON_VALUES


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


@dataclass(frozen=True)
class DraftStt:
    """STT 한 번의 결과. 실패하면 code만 있고 text는 비어 있다."""

    text: str
    code: str | None
    stt_ms: float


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

        stats: dict[str, float | int] = {}

        async def fail(code: str) -> None:
            await self._send_result(client_utterance_id, held, "error", audio_bytes, started, stt_ms, code, **stats)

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

        wait_started = monotonic()
        draft = candidate.draft
        outcome: DraftStt | None = None
        if draft is not None:
            if draft.byte_length == len(pcm):
                # draft task가 무효화로 취소돼도 여기서 예외가 나지 않도록 wait로 기다린다. resolve 자체의 취소는 전파된다.
                await asyncio.wait({draft.task})
                if draft.task.cancelled() or not self._is_valid(candidate):
                    candidate.discard_draft("invalidated")
                    await fail(CANDIDATE_INVALIDATED)
                    return
                if draft.task.result().code is None:
                    outcome = draft.task.result()
                    draft.reused = True
            if outcome is None:  # 길이가 달라졌거나 draft가 실패했다. draft는 버리고 최종 PCM으로 한 번 다시 한다.
                candidate.discard_draft("length_changed" if draft.byte_length != len(pcm) else "failed")
        if outcome is None:
            outcome = await self._transcribe(voice, pcm, client_utterance_id)
        stt_ms, code, text = outcome.stt_ms, outcome.code, outcome.text
        stats.update(
            stt_wait_ms=round((monotonic() - wait_started) * 1000, 1),
            stt_drafts=candidate.drafts_started,
            stt_drafts_wasted=candidate.drafts_started - (1 if draft is not None and draft.reused else 0),
        )

        if code is not None:
            self._drop(candidate)
            await fail(code)
            return
        if not self._is_valid(candidate):
            await fail(CANDIDATE_INVALIDATED)
            return
        self._drop(candidate)
        if not text:
            await self._send_result(client_utterance_id, held, "ignore", audio_bytes, started, stt_ms, None, **stats)
            return
        await self._start_request(candidate, text, audio_bytes, started, stt_ms, stats)

    def start_draft(self, client_utterance_id: str, byte_length: int) -> bool:
        """candidate_draft: 지금까지 누적된 후보 PCM으로 STT를 먼저 시작한다. 시작했으면 True.

        후보가 없거나 다르거나 오류 상태이거나 작품이 바뀌었으면,
        byte_length가 누적 길이와 다르거나 PCM16 길이가 아니거나 Voice가 없으면 조용히 무시한다.
        이미 draft가 있으면 그 STT task를 취소하고 새로 시작한다(candidate_end 비교는 최신 draft 기준).
        """
        session = self.session
        candidate = session.candidate
        if candidate is None or candidate.client_utterance_id != client_utterance_id or candidate.error is not None:
            return False
        if session.invalidate_stale_candidate() or session.candidate is not candidate:
            return False
        if byte_length != len(candidate.pcm) or byte_length % 2:
            return False
        voice = self._get_voice()
        if voice is None:
            return False
        candidate.discard_draft("replaced_by_new_draft")  # 이전 draft가 없거나 이미 끝났으면 아무 일도 없다.
        task = asyncio.create_task(self._transcribe(voice, bytes(candidate.pcm), client_utterance_id))
        task.add_done_callback(_consume_task_result)
        candidate.draft = CandidateDraft(byte_length, task)
        candidate.drafts_started += 1
        return True

    async def _transcribe(self, voice: GeminiVoice, pcm: bytes, client_utterance_id: str) -> DraftStt:
        """STT를 제한 시간 안에서 한 번 호출한다. 실패는 예외 대신 code로 돌려주고, 취소만 전파한다."""
        started = monotonic()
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
        return DraftStt(text, code, round((monotonic() - started) * 1000, 1))

    # --- 내부 ------------------------------------------------------------------------

    def _drop(self, candidate: Candidate) -> None:
        """판별이 끝난 후보를 pending에서 내린다. 이미 다른 후보로 바뀌었으면 건드리지 않는다."""
        candidate.discard_draft("dropped")  # 재사용했거나 이미 버린 draft면 아무 일도 없다.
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
        *,
        stt_wait_ms: float | None = None,
        stt_drafts: int = 0,
        stt_drafts_wasted: int = 0,
    ) -> None:
        """측정용 로그 한 줄을 남기고 candidate_result를 보낸다. 전송에 실패해도 로그는 남는다.

        stt_wait_ms는 candidate_end 이후 전사를 받기까지 기다린 시간, stt_drafts는 미리 시작한 STT 수(0/1),
        stt_drafts_wasted는 그중 쓰지 못하고 버린 수이다. STT까지 가지 못한 오류에는 이 값들이 없다(로그는 -).
        """
        logger.info(
            "candidate_result session_id=%s candidate_id=%s decision=%s stt_ms=%s audio_bytes=%d error=%s"
            " stt_wait_ms=%s stt_drafts=%d stt_drafts_wasted=%d",
            self.session.session_id, client_utterance_id, decision,
            "-" if stt_ms is None else stt_ms, audio_bytes, code or "-",
            "-" if stt_wait_ms is None else stt_wait_ms, stt_drafts, stt_drafts_wasted,
        )
        timings = {"server_elapsed_ms": round((monotonic() - started) * 1000, 1)}
        if stt_ms is not None:
            timings["stt_ms"] = stt_ms
        if stt_wait_ms is not None:
            timings["stt_wait_ms"] = stt_wait_ms
            timings["stt_drafts"] = stt_drafts
            timings["stt_drafts_wasted"] = stt_drafts_wasted
        await self._emit(
            CandidateResultPayload(
                client_utterance_id=client_utterance_id, held_turn_id=held, result=decision,  # type: ignore[arg-type]
                reason=code, timings=timings,
            )
        )

    async def _start_request(
        self, candidate: Candidate, text: str, audio_bytes: int, started: float, stt_ms: float | None,
        stats: dict[str, float | int],
    ) -> None:
        """보류한 해설을 취소하고 같은 전사로 사용자 턴을 시작한다. STT는 다시 호출하지 않는다."""
        session = self.session
        cid = candidate.client_utterance_id
        voice = self._get_voice()
        if voice is None:  # STT와 지금 사이에 연결이 닫힌 경우 등
            await self._send_result(cid, candidate.held_turn_id, "error", audio_bytes, started, stt_ms,
                                    VOICE_NOT_CONFIGURED, **stats)
            return
        # 상태 전환은 await 없이 끝낸다. 자동해설을 끊는 발화이므로 취소 전에 그 작품을 완료로 기록한다(barge-in과 같다).
        if session.auto is not None:
            session.auto.on_user_speech_start()
        interrupted = session.turn_id if session.turn_active else None
        session.cancel_turn("barge_in")
        turn_id = session.start_turn(cid)
        current = session.artwork.current
        artwork_id = current.artwork_id if current else None

        await self._send_result(cid, candidate.held_turn_id, "request", audio_bytes, started, stt_ms, None, **stats)
        if interrupted is not None:
            await self._emit(TurnCancelPayload(turn_id=interrupted, reason="barge_in"))
        await self._emit(
            TurnStartPayload(turn_id=turn_id, trigger="user_speech", client_utterance_id=cid, artwork_id=artwork_id)
        )
        task = asyncio.create_task(
            run_transcribed_turn(
                session, turn_id, text, voice, self._get_rag(), self._send_event, self._send_binary,
                stt_ms=stt_ms, recorder=self._get_recorder(),
                extra_timings={key: float(value) for key, value in stats.items()},
            )
        )
        task.add_done_callback(_consume_task_result)
        session.set_turn_task(turn_id, task)


def _consume_task_result(task: asyncio.Task) -> None:
    # 연결이 끊긴 뒤 송신 실패 등으로 끝난 턴의 예외를 "never retrieved" 경고 없이 버린다.
    if not task.cancelled():
        task.exception()
