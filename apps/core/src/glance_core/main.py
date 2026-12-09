import asyncio
import json
import logging
import os
import time
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import uuid4

import grpc
import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from google.protobuf.json_format import MessageToDict
from glance.v1 import vision_pb2
from pydantic import BaseModel, ValidationError

from glance_core.api.docent import router as docent_router
from glance_core.api.events import (
    MAX_SPEECH_BYTES,
    Capabilities,
    CandidateCancelEvent,
    CandidateDraftEvent,
    CandidateEndEvent,
    CandidateStartEvent,
    ClientMetricsEvent,
    ErrorPayload,
    PingEvent,
    PlaybackAbortEvent,
    PlaybackEndEvent,
    QuestionTextEvent,
    SessionCreatedEvent,
    SpeechEndEvent,
    SpeechMisfireEvent,
    SpeechStartEvent,
    TurnCancelPayload,
    TurnStartPayload,
    build_server_event,
    client_event_adapter,
)
from glance_core.api.live import router as live_router
from glance_core.api.turn_records import router as turn_records_router
from glance_core.clients.fake_vision import FakeVision
from glance_core.clients.vision import TIMING_STAGES, VisionClient
from glance_core.config import Settings
from glance_core.orchestration.auto_commentary import AutoCommentary
from glance_core.orchestration.candidate_audio import (
    CandidateResolver,
    candidate_input_enabled,
    candidate_stt_timeout,
    early_stt_enabled,
)
from glance_core.orchestration.live_state import (
    LiveRagTurns,
    live_rag_stages_enabled,
    live_store,
    observe_rag_stage,
)
from glance_core.orchestration.sessions import SessionStore
from glance_core.orchestration.frame_store import FrameSaver, SavedFrame
from glance_core.orchestration.tts_audio import TtsAudioWriter
from glance_core.orchestration.turn_record import ClientMetricsRecord, TurnRecorder
from glance_core.orchestration.voice_turn import default_phrase_settings, run_transcribed_turn, run_voice_turn
from glance_core.voice import GeminiVoice, VoiceSettings

# [RAG 실험실] 기존 음성 세션과 별도의 라우터·메모리 실행부입니다.
from glance_core.rag.lab.api import router as rag_lab_router
from glance_core.rag.lab.runtime import LabRuntime
from glance_core.rag import open_rag
from glance_core.rag.catalog import ARTWORK_TO_RECORD_IDS


logger = logging.getLogger("glance_core")


def describe_failure(error: BaseException) -> str:
    """예외 클래스와 cause 체인의 클래스 이름, HTTP 상태코드만 요약한다. 메시지·헤더·URL은 담지 않는다."""
    names: list[str] = []
    status: int | None = None
    current: BaseException | None = error
    while current is not None and len(names) < 8:
        names.append(type(current).__name__)
        if status is None and isinstance(current, httpx.HTTPStatusError):
            status = current.response.status_code
        current = current.__cause__
    text = " <- ".join(names)
    return f"{text} status={status}" if status is not None else text

MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_EVENT_BYTES = 4096
UNSUPPORTED_EVENT_MESSAGE = (
    "현재 ping, speech_start, speech_end, question_text, speech_misfire, playback_end, playback_abort, "
    "client_metrics를 지원합니다. "
    "candidate_start, candidate_end, candidate_cancel은 session.created의 "
    "capabilities.candidate_input이 true일 때만 처리합니다."
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings()
    if os.environ.get("VISION_FAKE") == "1":
        logger.warning("FAKE VISION 사용 중(개발용)")
        app.state.vision = FakeVision()
    else:
        app.state.vision = VisionClient(settings.vision_address, settings.vision_timeout)
    app.state.sessions = SessionStore()
    # 실제 RAG는 앱 수명 동안 열어 두고 종료 때 닫는다. 실패해도 Core는 뜨며, 그동안 턴은 RAG_NOT_CONFIGURED로 끝난다.
    rag_stack = AsyncExitStack()
    app.state.rag = None
    try:
        stages = live_rag_stages_enabled()
        rag = await rag_stack.enter_async_context(
            open_rag(ARTWORK_TO_RECORD_IDS, observer=observe_rag_stage if stages else None)
        )
        app.state.rag = LiveRagTurns(rag) if stages else rag
    except Exception as error:
        # 키·URL 값이 섞일 수 있는 예외 메시지는 남기지 않고 종류·원인 클래스·상태코드만 기록한다.
        logger.error("RAG를 시작하지 못했습니다(%s). RAG 없이 기동합니다.", describe_failure(error))
        app.state.rag = None
    # 키가 없거나 설정이 잘못돼도 Core는 뜨고, 음성 응답만 VOICE_NOT_CONFIGURED로 거절한다.
    voice: GeminiVoice | None
    try:
        voice = GeminiVoice(VoiceSettings.from_env())
    except Exception:
        voice = None
    app.state.voice = voice
    default_phrase_settings()  # 구절 설정은 기동 때 한 번 읽어, 잘못된 값의 경고를 바로 남긴다.
    # TURN_RECORD_DB가 비면 기록하지 않는다. 열지 못해도 Core는 기록 없이 뜬다.
    try:
        # SQLite 연결과 쓰기는 전용 스레드가 맡는다. 시작 때의 열기만 스레드에서 기다린다.
        app.state.turn_recorder = await asyncio.to_thread(TurnRecorder.from_env)
    except Exception as error:
        logger.warning("턴 기록을 시작하지 못했습니다(%s). 기록 없이 기동합니다.", type(error).__name__)
        app.state.turn_recorder = None
    # TTS_AUDIO_DIR가 비면 저장하지 않는다. 폴더를 만들지 못해도 Core는 저장 없이 뜬다.
    try:
        app.state.tts_audio = await asyncio.to_thread(TtsAudioWriter.from_env)
    except Exception as error:
        logger.warning("TTS 음성 저장을 시작하지 못했습니다(%s). 저장 없이 기동합니다.", type(error).__name__)
        app.state.tts_audio = None
    # FRAME_SAVE_DIR가 비면 프레임을 저장하지 않는다(갤러리 보강용으로 잠시만 켠다).
    try:
        app.state.frame_saver = FrameSaver.from_env()
    except Exception as error:
        logger.warning("프레임 저장을 시작하지 못했습니다(%s). 저장 없이 기동합니다.", type(error).__name__)
        app.state.frame_saver = None

    # [RAG 실험실] 설정·DB 미준비는 실험실 상태에서 표시하며 Core 기동은 유지합니다.
    app.state.rag_lab = await LabRuntime.from_env()
    app.state.rag_lab.start()

    try:
        yield
    finally:
        # 진행 중인 턴을 먼저 취소·대기한 뒤 RAG 클라이언트를 닫는다.
        turn_tasks = []
        for session in app.state.sessions.active():
            if session.turn_task is not None:
                turn_tasks.append(session.turn_task)
            session.cancel_turn("shutdown")
        if turn_tasks:
            await asyncio.gather(*turn_tasks, return_exceptions=True)
        # 기록 생산 task가 모두 끝난 뒤, 수락한 기록을 drain하고 writer를 멈춘 다음 DB를 닫는다.
        recorder, app.state.turn_recorder = app.state.turn_recorder, None
        if recorder is not None:
            await recorder.aclose()
        tts_audio, app.state.tts_audio = app.state.tts_audio, None
        if tts_audio is not None:
            await tts_audio.aclose()
        app.state.rag = None
        await rag_stack.aclose()

        # [RAG 실험실] 종료: 활성 요청·메모리 세션·공유 HTTP 클라이언트를 정리합니다.
        await app.state.rag_lab.aclose()

        if voice is not None:
            await voice.aclose()
        await app.state.vision.close()


app = FastAPI(title="Glance-To-All Core", version="0.1.0", lifespan=lifespan)

# [RAG 실험실] 경로 등록. 기존 /ws/session 이벤트 계약은 사용하지 않습니다.
app.include_router(rag_lab_router)
app.include_router(docent_router)
app.include_router(live_router)
app.include_router(turn_records_router)


@app.get("/api/health")
async def health(request: Request):
    return {
        "service": "core",
        "status": "ok",
        "mode": "scaffold",
        "features": {
            "recognition": False,
            "voice": getattr(request.app.state, "voice", None) is not None,
            "rag": getattr(request.app.state, "rag", None) is not None,
        },
    }


@app.get("/api/vision/status")
async def vision_status(request: Request):
    try:
        status = await request.app.state.vision.transport_status()
    except grpc.aio.AioRpcError as error:
        raise HTTPException(503, detail={"code": error.code().name}) from error
    return {"transport": status, "recognition_ready": False, "mode": "scaffold"}


@app.get("/api/ready")
async def ready():
    raise HTTPException(503, detail="인식·음성·RAG 구현은 아직 연결되지 않았습니다.")


def server_timing(core_ms: float, vision_ms: float, stages: dict[str, float] | None = None) -> str:
    """개발용 측정 헤더. core=요청 수신→응답 직전, vision=Core↔Vision gRPC 왕복, v_*=Vision이 알린 단계별 처리 시간."""
    items = [
        f'core;dur={core_ms:.1f};desc="Core handling"',
        f'vision;dur={vision_ms:.1f};desc="Core-Vision gRPC round trip"',
    ]
    for stage in TIMING_STAGES:
        if stages and stage in stages:
            items.append(f"v_{stage};dur={stages[stage]:.1f}")
    return ", ".join(items)


@app.post("/api/sessions/{session_id}/frames")
async def recognize_frame(
    session_id: str, request: Request, http_response: Response, frame_seq: int = Query(ge=0)
):
    core_started = time.perf_counter()
    session = request.app.state.sessions.get(session_id)
    if session is None:
        raise HTTPException(404, detail="활성 세션이 없습니다.")
    if request.headers.get("content-type", "").split(";")[0] != "image/jpeg":
        raise HTTPException(415, detail="image/jpeg 본문을 사용하세요.")
    image = bytearray()
    async for chunk in request.stream():
        image.extend(chunk)
        if len(image) > MAX_FRAME_BYTES:
            raise HTTPException(413, detail="프레임이 4 MiB를 초과합니다.")
    if not image:
        raise HTTPException(422, detail="빈 프레임입니다.")
    if frame_seq < session.next_frame_seq:
        raise HTTPException(409, detail="이미 수신한 프레임보다 오래된 요청입니다.")
    session.next_frame_seq = frame_seq + 1
    # Vision 왕복 시간: gRPC 요청 전송 시작부터 응답 도착까지(전송·Vision 처리 포함). 개발용 측정값으로
    # 응답 본문 계약은 바꾸지 않고 Server-Timing 헤더로 알린다.
    started = time.perf_counter()

    def elapsed_ms(since: float) -> float:
        return (time.perf_counter() - since) * 1000

    try:
        jpeg = bytes(image)
        reply = await request.app.state.vision.recognize(session_id, str(uuid4()), frame_seq, jpeg)
    except grpc.aio.AioRpcError as error:
        vision_ms = elapsed_ms(started)
        status = {
            grpc.StatusCode.UNIMPLEMENTED: 501,
            grpc.StatusCode.DEADLINE_EXCEEDED: 504,
            grpc.StatusCode.INVALID_ARGUMENT: 422,
            grpc.StatusCode.RESOURCE_EXHAUSTED: 429,
            grpc.StatusCode.UNAVAILABLE: 503,
        }.get(error.code(), 502)
        raise HTTPException(
            status,
            detail={"code": error.code().name, "message": error.details()},
            headers={"Server-Timing": server_timing(elapsed_ms(core_started), vision_ms)},
        ) from error
    vision_ms = elapsed_ms(started)
    response = reply.response
    if reply.timings:
        # 이 프레임이 여는 자동해설 턴에도 붙도록 on_observation보다 먼저 남긴다.
        live_store.record_frame_vision(session_id, frame_seq, reply.timings)
    frame_saver = getattr(request.app.state, "frame_saver", None)
    if frame_saver is not None:
        frame_saver.save(SavedFrame(session_id, frame_seq, jpeg, {
            "outcome": vision_pb2.RecognitionOutcome.Name(response.outcome).removeprefix("RECOGNITION_OUTCOME_"),
            "candidates": [{"artwork_id": c.artwork.artwork_id, "score": round(c.similarity_score, 4)}
                           for c in response.candidates],
            "target_box": reply.target_box, "model_version": response.model_version}))
    selected = response.selected_artwork if response.HasField("selected_artwork") else None
    change = session.artwork.observe(response.outcome, selected)
    if response.outcome == vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED and selected is not None:
        # /live 시연 화면용 마지막 인식 프레임. 이미 받은 바이트의 참조만 바꾸며 그리기·인코딩은 브라우저가 한다.
        live_store.record_frame(session_id, frame_seq, selected.artwork_id, selected.title, reply.target_box, jpeg)
    session.invalidate_stale_candidate()  # 작품이 바뀌면 후보 발화(수신·판별 중 포함)를 폐기한다.
    # 자동해설은 WebSocket 연결이 붙인 실행기가 처리한다.
    if session.auto is not None:
        await session.auto.on_observation(response.outcome, change)
    http_response.headers["Server-Timing"] = server_timing(elapsed_ms(core_started), vision_ms, reply.timings)
    return MessageToDict(response, preserving_proto_field_name=True)


@app.websocket("/ws/session")
async def session_socket(websocket: WebSocket):
    await websocket.accept()
    store = websocket.app.state.sessions
    session = store.create()
    session.get_recorder = lambda: getattr(websocket.app.state, "turn_recorder", None)
    session.tts_audio = getattr(websocket.app.state, "tts_audio", None)
    utterance_open = False
    utterance_id: str | None = None
    pcm: bytes | None = None
    # 수신 루프와 턴 task가 같은 소켓에 동시에 쓰므로 송신을 직렬화한다.
    send_lock = asyncio.Lock()

    async def send_json(data: dict) -> None:
        async with send_lock:
            await websocket.send_json(data)

    async def send_bytes(data: bytes) -> None:
        async with send_lock:
            await websocket.send_bytes(data)

    async def emit(payload: BaseModel) -> None:
        await send_json(build_server_event(session.session_id, session.next_event_seq(), payload))

    async def cancel_current_turn(reason: str, error_code: str | None = None) -> None:
        # 진행 중인 턴이 있을 때만 turn_cancel을 보낸다. 끝난 턴의 잔여 상태는 조용히 비운다.
        interrupted = session.turn_id if session.turn_active else None
        session.cancel_turn(reason, error_code=error_code)
        if interrupted is not None:
            await emit(TurnCancelPayload(turn_id=interrupted, reason=reason))

    async def reject(code: str, message: str) -> None:
        """입력 오류를 알리고, 열린 발화가 있으면 그 발화와 턴을 정리한다."""
        nonlocal utterance_open, utterance_id, pcm
        if not utterance_open:
            await emit(ErrorPayload(code=code, message=message))
            return
        await emit(
            ErrorPayload(
                turn_id=session.turn_id, client_utterance_id=utterance_id, code=code, message=message
            )
        )
        utterance_open, utterance_id, pcm = False, None, None
        # 클라이언트에는 기존 reason(input_error)을 보내고, 기록에는 원래 오류 코드를 남긴다.
        await cancel_current_turn("input_error", error_code=code)

    def consume_turn_result(task: asyncio.Task) -> None:
        # 연결이 끊긴 뒤 송신 실패 등으로 끝난 턴의 예외를 "never retrieved" 경고 없이 버린다.
        if not task.cancelled():
            task.exception()

    candidate_enabled = candidate_input_enabled()
    early_stt = candidate_enabled and early_stt_enabled()
    candidate_tasks: set[asyncio.Task] = set()
    resolver = CandidateResolver(
        session,
        send_event=send_json,
        send_binary=send_bytes,
        get_voice=lambda: getattr(websocket.app.state, "voice", None),
        get_rag=lambda: websocket.app.state.rag,
        get_recorder=lambda: getattr(websocket.app.state, "turn_recorder", None),
        stt_timeout=candidate_stt_timeout(),
    )

    session.auto = AutoCommentary(
        session,
        send_event=send_json,
        send_binary=send_bytes,
        get_voice=lambda: getattr(websocket.app.state, "voice", None),
        get_rag=lambda: websocket.app.state.rag,
        get_recorder=lambda: getattr(websocket.app.state, "turn_recorder", None),
    )

    try:
        await send_json(
            SessionCreatedEvent(
                session_id=session.session_id,
                capabilities=Capabilities(
                    text_input=True, candidate_input=candidate_enabled,
                    early_stt=True if early_stt else None, client_metrics=True,
                ),
            ).to_wire()
        )
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            data = message.get("bytes")
            if data is not None:
                if candidate_enabled and not utterance_open and session.candidate is not None:
                    # 후보 발화 오디오. 상한 초과 등 오류는 candidate_end의 candidate_result로 알린다.
                    session.add_candidate_audio(session.candidate.client_utterance_id, data)
                elif not utterance_open:
                    await reject("NO_ACTIVE_UTTERANCE", "speech_start 없이 오디오를 보냈습니다.")
                elif pcm is not None:
                    await reject("AUDIO_DUPLICATE", "한 발화에 오디오를 두 번 보냈습니다.")
                elif len(data) > MAX_SPEECH_BYTES:
                    await reject("AUDIO_TOO_LONG", "음성은 최대 15초입니다.")
                elif len(data) % 2:
                    await reject("AUDIO_FORMAT_MISMATCH", "PCM16 오디오 길이가 홀수입니다.")
                else:
                    pcm = data
                continue
            raw = message.get("text") or ""
            if len(raw.encode("utf-8")) > MAX_EVENT_BYTES:
                await websocket.close(code=1009)
                return
            try:
                event = client_event_adapter.validate_json(raw)
            except (ValidationError, ValueError, json.JSONDecodeError):
                await send_json(
                    {
                        "type": "error",
                        "code": "UNSUPPORTED_EVENT",
                        "message": UNSUPPORTED_EVENT_MESSAGE,
                    }
                )
                continue
            if isinstance(event, (CandidateStartEvent, CandidateEndEvent, CandidateCancelEvent, CandidateDraftEvent)):
                if candidate_enabled:
                    if isinstance(event, CandidateStartEvent):
                        # 해설 턴은 취소하지 않는다. 이전 후보가 있으면 최신 후보로 교체된다.
                        session.start_candidate(event.client_utterance_id, event.held_turn_id)
                    elif isinstance(event, CandidateDraftEvent):
                        if early_stt:  # 꺼져 있으면 draft는 조용히 무시한다.
                            resolver.start_draft(event.client_utterance_id, event.byte_length)
                    elif isinstance(event, CandidateCancelEvent):
                        session.cancel_candidate(event.client_utterance_id)  # 이미 폐기된 후보의 취소는 무시한다.
                    else:
                        ended = session.end_candidate(event.client_utterance_id)
                        task = asyncio.create_task(
                            resolver.resolve(event.client_utterance_id, event.byte_length, ended)
                        )
                        candidate_tasks.add(task)
                        task.add_done_callback(candidate_tasks.discard)
                        task.add_done_callback(consume_turn_result)
                    continue
                # 기능이 꺼져 있으면 정의만 있는 이벤트로 취급한다. 기존 거절 응답과 같다.
                await send_json(
                    {
                        "type": "error",
                        "code": "UNSUPPORTED_EVENT",
                        "message": UNSUPPORTED_EVENT_MESSAGE,
                    }
                )
                continue
            if isinstance(event, PingEvent):
                await send_json(
                    {"type": "pong", "session_id": session.session_id, "request_id": event.request_id}
                )
            elif isinstance(event, SpeechStartEvent):
                # 자동해설을 끊는 발화이면 취소 전에 그 작품을 완료로 기록한다.
                session.auto.on_user_speech_start()
                await cancel_current_turn("barge_in")
                turn_id = session.start_turn(event.client_utterance_id)
                utterance_open, utterance_id, pcm = True, event.client_utterance_id, None
                await emit(
                    TurnStartPayload(
                        turn_id=turn_id,
                        trigger="user_speech",
                        client_utterance_id=utterance_id,
                        artwork_id=(
                            session.artwork.current.artwork_id if session.artwork.current else None
                        ),
                    )
                )
            elif isinstance(event, ClientMetricsEvent):
                # 측정 기록만 남기고 턴 상태는 바꾸지 않는다(응답 없음). 기록 DB가 없으면 DB 저장은 버린다.
                live_store.record_client_metrics(session.session_id, event.turn_id, event.timings)
                recorder = getattr(websocket.app.state, "turn_recorder", None)
                if recorder is not None:
                    recorder.record(ClientMetricsRecord(
                        session_id=session.session_id, turn_id=event.turn_id,
                        client_utterance_id=event.client_utterance_id, input_mode=event.input_mode,
                        status=event.status, reason=event.reason, timings=dict(event.timings),
                        counts=dict(event.counts),
                    ))
            elif isinstance(event, PlaybackEndEvent):
                session.auto.on_playback_end(event.turn_id)
            elif isinstance(event, PlaybackAbortEvent):
                session.auto.on_playback_abort(event.turn_id, event.outcome, event.reason)
            elif isinstance(event, SpeechMisfireEvent):
                if utterance_open and event.client_utterance_id == utterance_id:
                    utterance_open, utterance_id, pcm = False, None, None
                # speech_end가 이미 통과해 시작된 턴이어도 같은 발화의 턴이면 함께 취소한다.
                if session.utterance_id == event.client_utterance_id:
                    await cancel_current_turn("misfire")
            elif isinstance(event, QuestionTextEvent):
                # 재전송·취소·이전 발화의 늦은 결과가 현재 질문을 바꾸지 않게 한다.
                if not utterance_open:
                    if event.client_utterance_id != session.utterance_id:
                        await emit(ErrorPayload(
                            code="NO_ACTIVE_UTTERANCE", message="speech_start 없이 질문을 보냈습니다.",
                            client_utterance_id=event.client_utterance_id,
                        ))
                    continue
                if event.client_utterance_id != utterance_id:
                    continue
                if pcm is not None:
                    await reject("INPUT_MODE_MISMATCH", "한 발화에서 PCM과 텍스트를 함께 제출할 수 없습니다.")
                    continue
                voice = getattr(websocket.app.state, "voice", None)
                if voice is None:
                    await reject("VOICE_NOT_CONFIGURED", "답변 TTS를 위한 Voice 설정이 없습니다.")
                    continue
                turn_id = session.turn_id
                task = asyncio.create_task(run_transcribed_turn(
                    session, turn_id, event.text, voice, websocket.app.state.rag, send_json, send_bytes,
                    recorder=getattr(websocket.app.state, "turn_recorder", None),
                ))
                task.add_done_callback(consume_turn_result)
                session.set_turn_task(turn_id, task)
                utterance_open, utterance_id, pcm = False, None, None
            elif isinstance(event, SpeechEndEvent):
                if not utterance_open:
                    await reject("NO_ACTIVE_UTTERANCE", "speech_start 없이 speech_end를 보냈습니다.")
                    continue
                if event.client_utterance_id is not None and event.client_utterance_id != utterance_id:
                    # 이미 버린 발화의 늦은 speech_end라서 오류 없이 무시한다.
                    continue
                received = pcm
                if received is None:
                    await reject("INVALID_AUDIO", "speech_end 전에 오디오를 받지 못했습니다.")
                elif len(received) != event.byte_length:
                    await reject(
                        "AUDIO_LENGTH_MISMATCH",
                        f"byte_length {event.byte_length}와 받은 오디오 "
                        f"{len(received)}바이트가 다릅니다.",
                    )
                else:
                    voice = getattr(websocket.app.state, "voice", None)
                    if voice is None:
                        await reject(
                            "VOICE_NOT_CONFIGURED", "Voice 설정(GEMINI_API_KEY)이 없어 음성 응답을 만들 수 없습니다."
                        )
                    else:
                        # speech_start에서 발급한 turn_id를 그대로 쓴다. 수신 루프를 막지 않도록 task로 돌린다.
                        turn_id = session.turn_id
                        task = asyncio.create_task(
                            run_voice_turn(
                                session, turn_id, received, voice, websocket.app.state.rag, send_json, send_bytes,
                                recorder=getattr(websocket.app.state, "turn_recorder", None),
                            )
                        )
                        task.add_done_callback(consume_turn_result)
                        session.set_turn_task(turn_id, task)
                        utterance_open, utterance_id, pcm = False, None, None
    except WebSocketDisconnect:
        pass
    finally:
        # 판별 중인 후보 task를 먼저 멈춰야 연결이 닫힌 뒤 새 턴이 시작되지 않는다.
        for candidate_task in list(candidate_tasks):
            candidate_task.cancel()
        if candidate_tasks:
            await asyncio.gather(*candidate_tasks, return_exceptions=True)
        session.clear_candidates("disconnect")
        turn_task = session.turn_task
        if session.auto is not None:
            session.auto.close()
        session.auto = None
        session.cancel_turn("disconnect")
        if turn_task is not None:
            await asyncio.gather(turn_task, return_exceptions=True)
        store.remove(session.session_id)
