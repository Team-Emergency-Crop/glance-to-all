import json
from contextlib import asynccontextmanager
from uuid import uuid4

import grpc
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from google.protobuf.json_format import MessageToDict
from pydantic import ValidationError

from glance_core.api.events import PingEvent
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
    try:
        await websocket.send_json(
            {"type": "session.created", "session_id": session.session_id, "mode": "scaffold"}
        )
        while True:
            raw = await websocket.receive_text()
            if len(raw.encode("utf-8")) > MAX_EVENT_BYTES:
                await websocket.close(code=1009)
                return
            try:
                event = PingEvent.model_validate_json(raw)
            except (ValidationError, ValueError, json.JSONDecodeError):
                await websocket.send_json(
                    {"type": "error", "code": "UNSUPPORTED_EVENT", "message": "현재 ping만 구현되어 있습니다."}
                )
                continue
            await websocket.send_json(
                {"type": "pong", "session_id": session.session_id, "request_id": event.request_id}
            )
    except WebSocketDisconnect:
        pass
    finally:
        store.remove(session.session_id)
