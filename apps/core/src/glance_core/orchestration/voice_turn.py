"""speech_end 이후의 한 턴: STT, RAG 해설, 구절별 TTS를 Web으로 보낸다."""

import json
import logging
import math
import os
import struct
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing, contextmanager
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from time import monotonic

from pydantic import BaseModel

from glance_core.api.events import (
    ErrorPayload,
    TranscriptPayload,
    TurnEndPayload,
    build_server_event,
)
from glance_core.orchestration.live_state import live_store
from glance_core.orchestration.rag_port import RagAnswerer, text_deltas
from glance_core.orchestration.sessions import Session
from glance_core.orchestration.tts_audio import TurnAudio
from glance_core.orchestration.turn_context import build_turn_context
from glance_core.orchestration.turn_record import TurnRecord, TurnRecorder
from glance_core.voice import (
    AudioPayload,
    GeminiVoice,
    PhraseSettings,
    SynthesizedPhrase,
    VoiceError,
    iter_streamed_speech,
)

INPUT_SAMPLE_RATE_HZ = 16000
INSUFFICIENT_EVIDENCE_MESSAGE = "죄송해요, 이 질문에 답할 만한 근거를 찾지 못했어요."
# 자동해설이 RAG에 보내는 고정 질문과, 작품을 식별하지 못했을 때 읽어 주는 고정 안내.
AUTO_COMMENTARY_QUESTION = "이 작품에 대해 설명해 주세요."
UNKNOWN_ARTWORK_MESSAGE = "식별할 수 없습니다."

logger = logging.getLogger(__name__)

# turn_end 뒤 Web의 playback_end·playback_abort를 기다리는 여유(초). 남은 재생 길이에 더해 한계 시각을 정한다.
PLAYBACK_END_GRACE_ENV = "PLAYBACK_END_GRACE_SECONDS"
DEFAULT_PLAYBACK_END_GRACE_S = 10.0
MAX_PLAYBACK_END_GRACE_S = 600.0


def playback_end_grace() -> float:
    """재생 완료 신호 대기 여유(초). 없으면 기본값, 잘못된 값이면 경고 후 기본값. 턴마다 읽는다."""
    raw = os.environ.get(PLAYBACK_END_GRACE_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_PLAYBACK_END_GRACE_S
    try:
        value = float(raw.strip())
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or not 0 < value <= MAX_PLAYBACK_END_GRACE_S:
        logger.warning("invalid %s=%r: using default %.1fs", PLAYBACK_END_GRACE_ENV, raw, DEFAULT_PLAYBACK_END_GRACE_S)
        return DEFAULT_PLAYBACK_END_GRACE_S
    return value


# 첫 구절에만 적용하는 TTS 최소 글자 수. 미설정이면 PhraseSettings.min_chars를 그대로 쓴다.
FIRST_PHRASE_MIN_CHARS_ENV = "TTS_FIRST_PHRASE_MIN_CHARS"


@lru_cache(maxsize=1)
def default_phrase_settings() -> PhraseSettings:
    """환경 변수를 반영한 구절 설정. 처음 한 번만 읽고 이후 모든 세션·턴이 같은 값을 쓴다.

    미설정·빈 값·공백이면 기본 설정, 1 이상 max_chars 미만의 정수가 아니면 경고 후 기본 설정.
    """
    defaults = PhraseSettings()
    raw = os.environ.get(FIRST_PHRASE_MIN_CHARS_ENV)
    if raw is None or not raw.strip():
        return defaults
    try:
        return PhraseSettings(first_min_chars=int(raw.strip()))
    except ValueError:
        logger.warning(
            "invalid %s=%r: expected an integer from 1 to %d, not applying a first phrase minimum",
            FIRST_PHRASE_MIN_CHARS_ENV, raw, defaults.max_chars - 1,
        )
        return defaults


@contextmanager
def _at_stage(stage: str):
    """생성·합성이 겹쳐도 실제 실패한 경계에 단계를 붙이고 원인은 서버에만 남긴다."""
    try:
        yield
    except VoiceError:
        raise
    except Exception as error:
        raise VoiceError("INTERNAL_ERROR", stage, "음성 응답을 만드는 중 내부 오류가 발생했습니다.") from error


@dataclass
class _Timings:
    started: float = field(default_factory=lambda: monotonic())
    values: dict[str, float] = field(default_factory=dict)
    rag_started: float | None = None
    first_text_at: float | None = None

    def elapsed(self, started: float | None = None) -> float:
        return round((monotonic() - (self.started if started is None else started)) * 1000, 1)

    def snapshot(self) -> dict[str, float]:
        return {**self.values, "server_elapsed_ms": self.elapsed()}


@dataclass
class _Trace:
    """턴 기록용으로 턴 도중 모아 두는 값. 오디오는 담지 않는다."""

    trigger: str
    artwork_id: str | None
    context_version: int
    question: str | None = None
    answer: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    error_code: str | None = None

    @classmethod
    def start(cls, session: Session, trigger: str, question: str | None = None) -> "_Trace":
        current = session.artwork.current
        return cls(
            trigger, current.artwork_id if current else None, session.artwork.context_version, question
        )


def _record_turn(
    recorder: TurnRecorder | None,
    session: Session,
    turn_id: str,
    outcome: "TurnOutcome | None",
    trace: _Trace,
    timings: _Timings,
) -> None:
    """턴 종료 시 한 줄을 남긴다. 실패해도 턴에는 영향을 주지 않으며 본문은 로그에 내지 않는다.

    종료 처리권(close_turn)을 가져온 쪽만 기록하므로 같은 턴이 두 번 저장되지 않고,
    기록기가 없어도 cancel_reasons 항목은 항상 정리된다.
    """
    live_store.finish_turn(session.session_id, turn_id, outcome.value if outcome else "cancelled", timings.snapshot())
    closed = session.close_turn(turn_id)
    if closed is None or recorder is None:
        return
    cancel_reason, error_code = closed
    try:
        if outcome is TurnOutcome.COMPLETED:
            status, reason = "completed", None
        elif outcome is TurnOutcome.ERROR:
            status, reason = "error", trace.error_code
        elif error_code:  # 입력 오류 등으로 끝난 턴은 원래 오류 코드를 보존한다.
            status, reason = "error", error_code
        else:  # CANCELLED이거나 CancelledError로 끝난 경우
            status, reason = "cancelled", cancel_reason or "unspecified"
        recorder.record(
            TurnRecord(
                session_id=session.session_id,
                turn_id=turn_id,
                trigger=trace.trigger,
                status=status,
                artwork_id=trace.artwork_id,
                context_version=trace.context_version,
                question=trace.question,
                answer="".join(trace.answer).strip() or None,
                reason=reason,
                sources=trace.sources,
                timings=timings.snapshot(),
            )
        )
    except Exception as error:
        logger.warning("turn record failed: turn_id=%s error=%s", turn_id, type(error).__name__)


def _save_audio(session: Session, turn_id: str, trigger: str, chunks: list[bytes]) -> None:
    """전송한 TTS 청크를 저장 writer에 넘긴다. 실패해도 턴에는 영향을 주지 않는다."""
    if session.tts_audio is None or not chunks:
        return
    try:
        session.tts_audio.save(TurnAudio(session.session_id, turn_id, trigger, chunks))
    except Exception as error:
        logger.warning("tts audio failed: turn_id=%s error=%s", turn_id, type(error).__name__)


# 자막 text 상한. 이스케이프 후 한 글자 최대 6바이트라 클라이언트 헤더 한도(4KiB) 안에 든다.
AUDIO_TEXT_MAX_CHARS = 300


def pack_audio_frame(
    session_id: str, turn_id: str, chunk_seq: int, phrase: SynthesizedPhrase,
    timings: dict[str, float] | None = None,
) -> bytes:
    """[4바이트 헤더 길이(빅엔디안)][UTF-8 JSON 헤더][WAV 바이트]. 헤더에는 공통 필드를 쓰지 않는다.

    text는 이 청크가 읽는 구절(자막용)이다. 헤더는 ASCII로 보낸다(한글은 \\uXXXX 이스케이프):
    TextDecoder가 없는 안경 런타임은 ASCII 헤더만 해석하므로 text를 추가해도 기존 클라이언트가 깨지지 않는다.
    """
    audio = phrase.audio
    text = phrase.text.strip()[:AUDIO_TEXT_MAX_CHARS]
    header = json.dumps(
        {
            "session_id": session_id,
            "turn_id": turn_id,
            "chunk_seq": chunk_seq,
            "mime_type": audio.mime_type,
            "sample_rate_hz": audio.sample_rate_hz,
            "sample_count": audio.sample_count,
            "duration_ms": audio.duration_ms,
            **({"text": text} if text else {}),
            **({"timings": timings} if timings is not None else {}),
        },
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return struct.pack(">I", len(header)) + header + audio.data


class TurnOutcome(Enum):
    COMPLETED = "completed"  # turn_end까지 전송했다.
    CANCELLED = "cancelled"  # 취소·교체돼 더 보내지 않았다.
    ERROR = "error"  # error 이벤트로 끝났다.


async def _guarded_turn(
    session: Session,
    turn_id: str,
    send_event: Callable[[dict], Awaitable[None]],
    work: Callable[[Callable[[BaseModel], Awaitable[bool]]], Awaitable[bool]],
    timings: _Timings,
    trace: _Trace,
    recorder: TurnRecorder | None,
) -> TurnOutcome:
    """work(emit)을 실행하고 예외를 error 이벤트로 바꾼다. work는 turn_end를 보냈으면 True를 돌려준다.

    emit은 현재 턴일 때만 보낸다. CancelledError는 그대로 전파하며, 어느 경우든 끝날 때 턴을 기록한다.
    """

    async def emit(payload: BaseModel) -> bool:
        if not session.is_current(turn_id):
            return False
        with _at_stage("send"):
            await send_event(build_server_event(session.session_id, session.next_event_seq(), payload))
        return True

    async def fail(code: str, message: str, retryable: bool, stage: str) -> TurnOutcome:
        logger.warning(
            "turn error: session_id=%s turn_id=%s artwork_id=%s stage=%s code=%s retryable=%s",
            session.session_id, turn_id, trace.artwork_id, stage, code, retryable,
        )
        sent = await emit(
            ErrorPayload(
                turn_id=turn_id,
                client_utterance_id=session.utterance_id,
                code=code,
                message=message,
                retryable=retryable,
                stage=stage,
                artwork_id=trace.artwork_id,
                timings=timings.snapshot(),
            )
        )
        return TurnOutcome.ERROR if sent else TurnOutcome.CANCELLED

    outcome: TurnOutcome | None = None  # None으로 빠져나가면 CancelledError이다.
    # await 전에 표시한다. 이 뒤의 종료 기록은 아래 finally가 맡고, 이전이면 Session이 직접 기록한다.
    session.mark_turn_running(turn_id)
    try:
        try:
            completed = await work(emit)
            outcome = TurnOutcome.COMPLETED if completed else TurnOutcome.CANCELLED
        except VoiceError as error:
            if error.__cause__ is not None:
                logger.exception("voice turn failed: turn_id=%s stage=%s", turn_id, error.stage)
            trace.error_code = error.code
            outcome = await fail(error.code, str(error), error.retryable, error.stage)
        except Exception:
            logger.exception("voice turn failed: turn_id=%s", turn_id)
            trace.error_code = "INTERNAL_ERROR"
            outcome = await fail("INTERNAL_ERROR", "음성 응답을 만드는 중 내부 오류가 발생했습니다.", False, "turn")
        return outcome
    finally:
        _record_turn(recorder, session, turn_id, outcome, trace, timings)


async def _deliver(
    session: Session,
    turn_id: str,
    deltas: AsyncIterator[str],
    voice: GeminiVoice,
    send_binary: Callable[[bytes], Awaitable[None]],
    emit: Callable[[BaseModel], Awaitable[bool]],
    phrase_settings: PhraseSettings | None,
    timings: _Timings,
    trace: _Trace,
) -> str | None:
    """텍스트 조각을 구절별 TTS로 보내고 turn_end를 낸다. 끝까지 보냈으면 전체 텍스트, 아니면 None."""
    answer = trace.answer  # 취소·오류로 끝나도 부분 답변이 기록되도록 공유한다.

    async def collected() -> AsyncIterator[str]:
        with _at_stage("rag"):
            async with aclosing(deltas) as stream:
                async for delta in stream:
                    if delta.strip() and timings.first_text_at is None:
                        timings.first_text_at = monotonic()
                        if timings.rag_started is not None:
                            timings.values["rag_first_text_ms"] = timings.elapsed(timings.rag_started)
                    answer.append(delta)
                    yield delta

    async def synthesize(text: str):
        first = "tts_ms" not in timings.values
        if first and timings.first_text_at is not None:
            timings.values["first_phrase_ms"] = timings.elapsed(timings.first_text_at)
        started = monotonic()
        previous = timings.values.get("tts_ms", 0)
        try:
            async with aclosing(voice.stream_synthesize(text)) as stream:
                while True:
                    with _at_stage("tts"):
                        try:
                            audio = await anext(stream)
                        except StopAsyncIteration:
                            break
                    duration = timings.elapsed(started)
                    timings.values["tts_ms"] = round(previous + duration, 1)
                    if first and "tts_first_chunk_ms" not in timings.values:
                        timings.values["tts_first_chunk_ms"] = duration
                    yield audio
        finally:
            duration = timings.elapsed(started)
            timings.values["tts_ms"] = round(previous + duration, 1)
            if first:
                timings.values["tts_first_ms"] = duration

    chunks = 0
    audio_ms = 0.0
    first_sent_at: float | None = None
    speech = iter_streamed_speech(collected(), synthesize, phrase_settings or default_phrase_settings())
    sent_audio: list[bytes] = []  # TTS_AUDIO_DIR가 켜졌을 때만, 전송을 마친 청크를 모은다.
    try:
        async with aclosing(speech) as phrases:
            async for phrase in phrases:
                if not session.is_current(turn_id):
                    return None
                # SynthesizedPhrase.index가 아니라 Core가 턴마다 센 번호를 쓴다.
                if chunks == 0:
                    timings.values["server_first_audio_ms"] = timings.elapsed()
                    first_sent_at = monotonic()
                with _at_stage("send"):
                    await send_binary(pack_audio_frame(session.session_id, turn_id, chunks, phrase, timings.snapshot()))
                live_store.record_phrase(
                    session.session_id, turn_id, trace.trigger, trace.artwork_id,
                    phrase.text, timings.snapshot(), phrase.audio.data,
                )
                if session.tts_audio is not None:
                    sent_audio.append(phrase.audio.data)
                chunks += 1
                audio_ms += phrase.audio.duration_ms
    finally:
        # 취소·오류로 중단돼도 그때까지 보낸 분량은 저장한다.
        _save_audio(session, turn_id, trace.trigger, sent_audio)
    # turn_end는 서버 전송이 끝났다는 뜻이며 Web 재생 완료가 아니다.
    if await emit(TurnEndPayload(turn_id=turn_id, total_chunks=chunks, timings=timings.snapshot())):
        if chunks and first_sent_at is not None:
            # 재생 완료(playback_end·playback_abort)를 기다린다. 아직 재생될 분량에 여유를 더한 시각까지만 기다린다.
            now = monotonic()
            remaining_s = max(0.0, audio_ms / 1000 - (now - first_sent_at))
            session.expect_playback(turn_id, now + remaining_s + playback_end_grace())
        return "".join(answer).strip()
    return None


async def run_voice_turn(
    session: Session,
    turn_id: str,
    pcm: bytes,
    voice: GeminiVoice,
    rag: RagAnswerer | None,
    send_event: Callable[[dict], Awaitable[None]],
    send_binary: Callable[[bytes], Awaitable[None]],
    *,
    phrase_settings: PhraseSettings | None = None,
    recorder: TurnRecorder | None = None,
) -> TurnOutcome:
    """검증을 통과한 발화 하나를 처리한다. voice(공유 SDK 클라이언트)는 닫지 않는다.

    보내기 직전마다 현재 턴인지 확인해 취소·교체된 턴의 늦은 출력은 버린다.
    VoiceError와 그 밖의 예외는 error 이벤트로 바꾸며 재시도하지 않는다(그 밖의 예외는 INTERNAL_ERROR).
    CancelledError는 그대로 전파한다. 사용자 발화는 transcript 확정 시, 어시스턴트 답변은
    turn_end까지 정상 완료했을 때만 session.history에 남긴다(작품 미식별 안내는 남기지 않는다).
    """

    timings = _Timings()
    trace = _Trace.start(session, "user_speech")

    async def work(emit: Callable[[BaseModel], Awaitable[bool]]) -> bool:
        started = monotonic()
        try:
            with _at_stage("stt"):
                transcript = await voice.transcribe(AudioPayload(data=pcm, sample_rate_hz=INPUT_SAMPLE_RATE_HZ))
        finally:
            timings.values["stt_ms"] = timings.elapsed(started)
        return await _respond_to_transcript(
            session, turn_id, transcript.text.strip(), voice, rag, send_binary, emit, phrase_settings, timings, trace
        )

    return await _guarded_turn(session, turn_id, send_event, work, timings, trace, recorder)


async def run_transcribed_turn(
    session: Session,
    turn_id: str,
    text: str,
    voice: GeminiVoice,
    rag: RagAnswerer | None,
    send_event: Callable[[dict], Awaitable[None]],
    send_binary: Callable[[bytes], Awaitable[None]],
    *,
    stt_ms: float | None = None,
    phrase_settings: PhraseSettings | None = None,
    recorder: TurnRecorder | None = None,
    extra_timings: dict[str, float] | None = None,
) -> TurnOutcome:
    """이미 전사한 텍스트에서 시작하는 사용자 턴. STT를 다시 호출하지 않고 transcript부터 보낸다.

    후보 발화처럼 호출자가 STT를 이미 실행한 경우에 쓰며, 그 소요 시간은 stt_ms로 받아 턴 timings에 남긴다.
    이후(transcript → RAG → TTS → turn_end)는 run_voice_turn과 같은 경로이다.
    """

    timings = _Timings()
    if stt_ms is not None:
        timings.values["stt_ms"] = stt_ms
    if extra_timings:
        timings.values.update(extra_timings)  # 후보 판별의 stt_wait_ms 등
    trace = _Trace.start(session, "user_speech")

    async def work(emit: Callable[[BaseModel], Awaitable[bool]]) -> bool:
        return await _respond_to_transcript(
            session, turn_id, text.strip(), voice, rag, send_binary, emit, phrase_settings, timings, trace
        )

    return await _guarded_turn(session, turn_id, send_event, work, timings, trace, recorder)


async def _respond_to_transcript(
    session: Session,
    turn_id: str,
    text: str,
    voice: GeminiVoice,
    rag: RagAnswerer | None,
    send_binary: Callable[[bytes], Awaitable[None]],
    emit: Callable[[BaseModel], Awaitable[bool]],
    phrase_settings: PhraseSettings | None,
    timings: _Timings,
    trace: _Trace,
) -> bool:
    """확정된 전사를 알리고(transcript) 질문으로 답한다. 전사가 비어 있으면 답 없이 턴을 끝낸다."""
    trace.question = text
    if not await emit(TranscriptPayload(turn_id=turn_id, text=text, timings=timings.snapshot())):
        return False
    if not text:
        return await emit(TurnEndPayload(turn_id=turn_id, total_chunks=0, timings=timings.snapshot()))
    return await _answer(session, turn_id, text, voice, rag, send_binary, emit, phrase_settings, timings, trace)


async def _answer(
    session: Session,
    turn_id: str,
    question: str,
    voice: GeminiVoice,
    rag: RagAnswerer | None,
    send_binary: Callable[[bytes], Awaitable[None]],
    emit: Callable[[BaseModel], Awaitable[bool]],
    phrase_settings: PhraseSettings | None,
    timings: _Timings,
    trace: _Trace,
    *,
    is_auto_commentary: bool = False,
) -> bool:
    if rag is None:
        # RAG 시작에 실패한 상태. history를 건드리기 전에 기존 오류 경로(error 이벤트)로 끝낸다.
        raise VoiceError("RAG_NOT_CONFIGURED", "rag", "RAG가 설정되지 않아 해설을 만들 수 없습니다.")
    # 현재 질문은 question으로 따로 넘기므로, context에는 이전 대화만 담기도록 add_user보다 먼저 만든다.
    context = build_turn_context(
        session.session_id,
        turn_id,
        session.artwork.current,
        session.artwork.context_version,
        session.history,
    )
    # RAG에 실제로 넘긴 작품 문맥을 기록한다.
    current = session.artwork.current
    trace.artwork_id = current.artwork_id if current else None
    trace.context_version = session.artwork.context_version
    session.history.add_user(question)
    timings.rag_started = monotonic()
    unidentified = False

    def identification_notice() -> str:
        nonlocal unidentified
        unidentified = True
        session.unknown_notified = True  # 재생 뒤 UNKNOWN 프레임이 같은 안내를 다시 읽지 않게 한다.
        # 미식별 안내로 끝나는 자동해설은 그 작품의 해설 제공으로 기록하지 않는다.
        if session.auto_turn_id == turn_id:
            session.auto_turn_artwork_id = None
        return UNKNOWN_ARTWORK_MESSAGE

    deltas = text_deltas(
        rag.stream_answer(context, question, is_auto_commentary=is_auto_commentary),
        lambda: INSUFFICIENT_EVIDENCE_MESSAGE,
        lambda sources: trace.sources.extend(sources),
        identification_notice,
    )
    answer = await _deliver(session, turn_id, deltas, voice, send_binary, emit, phrase_settings, timings, trace)
    if answer is None:
        return False
    if not unidentified:
        session.history.add_assistant(answer)
    return True


async def run_auto_turn(
    session: Session,
    turn_id: str,
    voice: GeminiVoice,
    rag: RagAnswerer | None,
    send_event: Callable[[dict], Awaitable[None]],
    send_binary: Callable[[bytes], Awaitable[None]],
    *,
    phrase_settings: PhraseSettings | None = None,
    recorder: TurnRecorder | None = None,
) -> TurnOutcome:
    """사용자 발화 없이 고정 질문으로 현재 작품 해설을 만든다(STT·transcript 없음)."""

    timings = _Timings()
    trace = _Trace.start(session, "auto_commentary", AUTO_COMMENTARY_QUESTION)

    async def work(emit: Callable[[BaseModel], Awaitable[bool]]) -> bool:
        return await _answer(
            session, turn_id, AUTO_COMMENTARY_QUESTION, voice, rag, send_binary, emit, phrase_settings, timings, trace,
            is_auto_commentary=True,
        )

    return await _guarded_turn(session, turn_id, send_event, work, timings, trace, recorder)


async def run_fixed_speech_turn(
    session: Session,
    turn_id: str,
    text: str,
    voice: GeminiVoice,
    send_event: Callable[[dict], Awaitable[None]],
    send_binary: Callable[[bytes], Awaitable[None]],
    *,
    phrase_settings: PhraseSettings | None = None,
    recorder: TurnRecorder | None = None,
) -> TurnOutcome:
    """RAG 없이 고정 문장을 TTS로 읽어 준다. 대화 기록에는 남기지 않는다."""

    timings = _Timings()
    trace = _Trace.start(session, "fixed_notice")

    async def one_text() -> AsyncIterator[str]:
        yield text

    async def work(emit: Callable[[BaseModel], Awaitable[bool]]) -> bool:
        spoken = await _deliver(
            session, turn_id, one_text(), voice, send_binary, emit, phrase_settings, timings, trace
        )
        return spoken is not None

    return await _guarded_turn(session, turn_id, send_event, work, timings, trace, recorder)
