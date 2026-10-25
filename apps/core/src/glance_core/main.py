import json
from contextlib import asynccontextmanager
from itertools import count
from uuid import uuid4

import grpc
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from google.protobuf.json_format import MessageToDict
from pydantic import ValidationError

from glance_core.api.events import (
    MAX_SPEECH_BYTES,
    ErrorPayload,
    PingEvent,
    SpeechEndEvent,
    SpeechMisfireEvent,
    SpeechStartEvent,
    build_server_event,
    client_event_adapter,
)
from glance_core.clients.vision import VisionClient
from glance_core.config import Settings
from glance_core.orchestration.sessions import SessionStore

MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_EVENT_BYTES = 4096


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings()
    app.state.vision = VisionClient(settings.vision_address, settings.vision_timeout)
    app.state.sessions = SessionStore()
    try:
        yield
    finally:
        await app.state.vision.close()


app = FastAPI(title="Glance-To-All Core", version="0.1.0", lifespan=lifespan)


@app.get("/api/health")
async def health():
    return {
        "service": "core",
        "status": "ok",
        "mode": "scaffold",
        "features": {"recognition": False, "voice": False, "rag": False},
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


@app.post("/api/sessions/{session_id}/frames")
async def recognize_frame(session_id: str, request: Request, frame_seq: int = Query(ge=0)):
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
    try:
        response = await request.app.state.vision.recognize(
            session_id, str(uuid4()), frame_seq, bytes(image)
        )
    except grpc.aio.AioRpcError as error:
        status = {
            grpc.StatusCode.UNIMPLEMENTED: 501,
            grpc.StatusCode.DEADLINE_EXCEEDED: 504,
            grpc.StatusCode.INVALID_ARGUMENT: 422,
            grpc.StatusCode.RESOURCE_EXHAUSTED: 429,
            grpc.StatusCode.UNAVAILABLE: 503,
        }.get(error.code(), 502)
        raise HTTPException(
            status, detail={"code": error.code().name, "message": error.details()}
        ) from error
    return MessageToDict(response, preserving_proto_field_name=True)


@app.websocket("/ws/session")
async def session_socket(websocket: WebSocket):
    await websocket.accept()
    store = websocket.app.state.sessions
    session = store.create()
    # TODO(sessions.py): seq와 열린 발화 상태를 Session/voice_turn으로 옮긴다.
    seq = count()
    utterance_open = False
    utterance_id: str | None = None
    pcm: bytes | None = None

    async def emit_error(code: str, message: str) -> None:
        # TODO(voice_turn): 턴이 생기면 turn_id를 채운다.
        # 열린 발화의 ID를 싣기 위해 호출 전에 발화 상태를 정리하지 않는다.
        event = build_server_event(
            session.session_id,
            next(seq),
            ErrorPayload(
                code=code,
                message=message,
                client_utterance_id=utterance_id if utterance_open else None,
            ),
        )
        await websocket.send_json(event)

    try:
        await websocket.send_json(
            {"type": "session.created", "session_id": session.session_id, "mode": "scaffold"}
        )
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            data = message.get("bytes")
            if data is not None:
                if not utterance_open:
                    await emit_error("NO_ACTIVE_UTTERANCE", "speech_start 없이 오디오를 보냈습니다.")
                elif pcm is not None:
                    await emit_error("AUDIO_DUPLICATE", "한 발화에 오디오를 두 번 보냈습니다.")
                    utterance_open, utterance_id, pcm = False, None, None
                elif len(data) > MAX_SPEECH_BYTES:
                    await emit_error("AUDIO_TOO_LONG", "음성은 최대 15초입니다.")
                    utterance_open, utterance_id = False, None
                elif len(data) % 2:
                    await emit_error("AUDIO_FORMAT_MISMATCH", "PCM16 오디오 길이가 홀수입니다.")
                    utterance_open, utterance_id = False, None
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
                await websocket.send_json(
                    {
                        "type": "error",
                        "code": "UNSUPPORTED_EVENT",
                        "message": "현재 ping, speech_start, speech_end, speech_misfire만 구현되어 있습니다.",
                    }
                )
                continue
            if isinstance(event, PingEvent):
                await websocket.send_json(
                    {"type": "pong", "session_id": session.session_id, "request_id": event.request_id}
                )
            elif isinstance(event, SpeechStartEvent):
                # TODO(voice_turn): turn_id(uuid4) 발급, 이전 턴이 있으면 turn_cancel(barge_in).
                utterance_open, utterance_id, pcm = True, event.client_utterance_id, None
            elif isinstance(event, SpeechMisfireEvent):
                if utterance_open and event.client_utterance_id == utterance_id:
                    utterance_open, utterance_id, pcm = False, None, None
            elif isinstance(event, SpeechEndEvent):
                if not utterance_open:
                    await emit_error("NO_ACTIVE_UTTERANCE", "speech_start 없이 speech_end를 보냈습니다.")
                    continue
                if event.client_utterance_id is not None and event.client_utterance_id != utterance_id:
                    # 이미 버린 발화의 늦은 speech_end라서 오류 없이 무시한다.
                    continue
                received = pcm
                if received is None:
                    await emit_error("INVALID_AUDIO", "speech_end 전에 오디오를 받지 못했습니다.")
                elif len(received) != event.byte_length:
                    await emit_error(
                        "AUDIO_LENGTH_MISMATCH",
                        f"byte_length {event.byte_length}와 받은 오디오 "
                        f"{len(received)}바이트가 다릅니다.",
                    )
                else:
                    # TODO(STT): voice.transcribe(AudioPayload(received, 16000)) 후 turn_start/transcript.
                    pass
                utterance_open, utterance_id, pcm = False, None, None
    except WebSocketDisconnect:
        pass
    finally:
        store.remove(session.session_id)
