"""speech_end 이후의 한 턴: STT, RAG 해설, 구절별 TTS를 Web으로 보낸다."""

import json
import logging
import struct
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing

from pydantic import BaseModel

from glance_core.api.events import (
    ErrorPayload,
    TranscriptPayload,
    TurnEndPayload,
    build_server_event,
)
from glance_core.orchestration.rag_port import RagAnswerer, text_deltas
from glance_core.orchestration.sessions import Session
from glance_core.orchestration.turn_context import build_turn_context
from glance_core.voice import (
    AudioPayload,
    GeminiVoice,
    PhraseSettings,
    SynthesizedPhrase,
    VoiceError,
    iter_speech,
)

INPUT_SAMPLE_RATE_HZ = 16000
INSUFFICIENT_EVIDENCE_MESSAGE = "죄송해요, 이 질문에 답할 만한 근거를 찾지 못했어요."

logger = logging.getLogger(__name__)


def pack_audio_frame(session_id: str, turn_id: str, chunk_seq: int, phrase: SynthesizedPhrase) -> bytes:
    """[4바이트 헤더 길이(빅엔디안)][UTF-8 JSON 헤더][WAV 바이트]. 헤더에는 공통 필드를 쓰지 않는다."""
    audio = phrase.audio
    header = json.dumps(
        {
            "session_id": session_id,
            "turn_id": turn_id,
            "chunk_seq": chunk_seq,
            "mime_type": audio.mime_type,
            "sample_rate_hz": audio.sample_rate_hz,
            "sample_count": audio.sample_count,
            "duration_ms": audio.duration_ms,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return struct.pack(">I", len(header)) + header + audio.data


async def run_voice_turn(
    session: Session,
    turn_id: str,
    pcm: bytes,
    voice: GeminiVoice,
    rag: RagAnswerer,
    send_event: Callable[[dict], Awaitable[None]],
    send_binary: Callable[[bytes], Awaitable[None]],
    *,
    phrase_settings: PhraseSettings | None = None,
) -> None:
    """검증을 통과한 발화 하나를 처리한다. voice(공유 SDK 클라이언트)는 닫지 않는다.

    보내기 직전마다 현재 턴인지 확인해 취소·교체된 턴의 늦은 출력은 버린다.
    VoiceError와 그 밖의 예외는 error 이벤트로 바꾸며 재시도하지 않는다(그 밖의 예외는 INTERNAL_ERROR).
    CancelledError는 그대로 전파한다. 사용자 발화는 transcript 확정 시, 어시스턴트 답변은
    turn_end까지 정상 완료했을 때만 session.history에 남긴다.
    """

    async def emit(payload: BaseModel) -> bool:
        if not session.is_current(turn_id):
            return False
        await send_event(build_server_event(session.session_id, session.next_event_seq(), payload))
        return True

    try:
        transcript = await voice.transcribe(AudioPayload(data=pcm, sample_rate_hz=INPUT_SAMPLE_RATE_HZ))
        text = transcript.text.strip()
        if not await emit(TranscriptPayload(turn_id=turn_id, text=text)):
            return
        if not text:
            await emit(TurnEndPayload(turn_id=turn_id, total_chunks=0))
            return
        # 현재 질문은 question으로 따로 넘기므로, context에는 이전 대화만 담기도록 add_user보다 먼저 만든다.
        context = build_turn_context(
            session.session_id,
            turn_id,
            session.artwork.current,
            session.artwork.context_version,
            session.history,
        )
        session.history.add_user(text)
        answer: list[str] = []

        async def answer_deltas() -> AsyncIterator[str]:
            deltas = text_deltas(rag.stream_answer(context, text), lambda: INSUFFICIENT_EVIDENCE_MESSAGE)
            async with aclosing(deltas) as stream:
                async for delta in stream:
                    answer.append(delta)
                    yield delta

        chunks = 0
        speech = iter_speech(answer_deltas(), voice.synthesize, phrase_settings)
        async with aclosing(speech) as phrases:
            async for phrase in phrases:
                if not session.is_current(turn_id):
                    return
                # SynthesizedPhrase.index가 아니라 Core가 턴마다 센 번호를 쓴다.
                await send_binary(pack_audio_frame(session.session_id, turn_id, chunks, phrase))
                chunks += 1
        # turn_end는 서버 전송이 끝났다는 뜻이며 Web 재생 완료가 아니다.
        if await emit(TurnEndPayload(turn_id=turn_id, total_chunks=chunks)):
            session.history.add_assistant("".join(answer).strip())
    except VoiceError as error:
        await emit(
            ErrorPayload(
                turn_id=turn_id,
                client_utterance_id=session.utterance_id,
                code=error.code,
                message=str(error),
                retryable=error.retryable,
            )
        )
    except Exception:
        logger.exception("voice turn failed: turn_id=%s", turn_id)
        await emit(
            ErrorPayload(
                turn_id=turn_id,
                client_utterance_id=session.utterance_id,
                code="INTERNAL_ERROR",
                message="음성 응답을 만드는 중 내부 오류가 발생했습니다.",
                retryable=False,
            )
        )
