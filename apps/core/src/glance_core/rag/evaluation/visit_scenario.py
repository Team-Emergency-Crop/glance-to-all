"""
한 Core WebSocket 연결에서 관측·발화·재생 완료를 순서대로 재생한다.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, replace
from pathlib import Path

import httpx
from fastapi import FastAPI
from glance.v1 import common_pb2, vision_pb2

from glance_core.clients.vision import VisionReply
from glance_core.main import app as core_app
from glance_core.orchestration.sessions import SessionStore
from glance_core.voice import AudioFileResult, AudioPayload, TranscriptResult

from ..catalog import ARTWORK_TO_RECORD_IDS
from ..cohere import DEFAULT_MODEL as DEFAULT_RERANKER_MODEL
from ..config import RagSettings
from ..lab.scenarios import BY_ID
from ..llm import request_data
from ..runtime import open_rag
from ..schemas import RagAdapterError, RagRequest
from .runner import EvaluationInputError, public_settings

SCENARIO = Path(__file__).with_name("data") / "visit_scenario_4_artworks.json"
PCM = bytes(320)


def write_row(output, **row):
    output.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
    output.flush()


class VisitDevices:
    """
    장치 경계에서만 작품 관측과 전사를 제공한다. 합성 출력은 짧은 유효 WAV다.
    """

    artwork_id: str
    question: str

    async def recognize(self, session_id, request_id, frame_seq, image):
        artwork = common_pb2.ArtworkRef(artwork_id=self.artwork_id, title=BY_ID[self.artwork_id]["title"])
        return VisionReply(vision_pb2.RecognizeFrameResponse(
            metadata=common_pb2.RequestMetadata(session_id=session_id, request_id=request_id),
            frame_seq=frame_seq,
            outcome=vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED,
            selected_artwork=artwork,
        ))

    async def transcribe(self, audio):
        return TranscriptResult(text=self.question)

    async def stream_synthesize(self, text):
        yield AudioFileResult(AudioPayload(bytes(480), 24000).to_wav(), 24000, 1, 240)


class VisitTrace:
    """
    직렬 관람 실행의 실제 RAG 입력·검색 관찰과 Core가 완료한 턴 기록을 연결한다.
    """

    def __init__(self):
        self.inputs = {}
        self.records = {}
        self.active = None

    def record(self, turn):
        self.records[turn.turn_id] = asdict(turn)

    def observe(self, kind, data):
        if self.active is None:
            return
        
        if kind == "retrieval_candidates":
            self.active["candidate_ids"] = [item["chunk_id"] for item in data["candidates"]]
        elif kind in ("decision", "rewrite", "retrieval", "auto_commentary", "generation_first_text", "generation_response"):
            self.active[kind] = data

    def wrap(self, rag, rerank):
        trace = self

        class ObservedRag:
            def stream_answer(
                    self,
                    context,
                    question,
                    *,
                    is_auto_commentary=False
                ):
                request = RagRequest.from_core(context, question)
                trace.active = {"context": request_data(request), "auto": is_auto_commentary}
                trace.inputs[request.turn_id] = trace.active
                if rerank:
                    return rag.stream_answer(
                        context,
                        question,
                        is_auto_commentary=is_auto_commentary,
                        rerank_enabled=True
                    )
                return rag.stream_answer(
                    context, 
                    question,
                    is_auto_commentary=is_auto_commentary
                )

        return ObservedRag()


class VisitSocket:
    """
    실제 ASGI WebSocket 엔드포인트를 네트워크 없이 구동하는 관람 클라이언트.
    """

    def __init__(self):
        self.to_core = asyncio.Queue()
        self.from_core = asyncio.Queue()

    def send(self, **event):
        self.to_core.put_nowait({"type": "websocket.receive", "text": json.dumps(event)})

    async def receive(self):
        message = await self.from_core.get()
        if message["type"] != "websocket.send":
            raise EvaluationInputError(f"Unexpected WebSocket message: {message['type']}")
        
        if "bytes" in message:
            return message["bytes"]
        
        return json.loads(message["text"])

    @asynccontextmanager
    async def connect(self, app):
        scope = {
            "type": "websocket",
            "path": "/ws/session",
            "scheme": "ws",
            "headers": [],
            "query_string": b"",
            "subprotocols": [],
            "root_path": "",
            "asgi": {"version": "3.0"}
        }
        self.to_core.put_nowait({"type": "websocket.connect"})
        task = asyncio.create_task(app(scope, self.to_core.get, self.from_core.put))
        try:
            async with asyncio.timeout(10):
                accepted = await self.from_core.get()
                if accepted["type"] != "websocket.accept":
                    raise EvaluationInputError("Core rejected the visit session")
                
                created = await self.receive()
                if created["type"] != "session.created":
                    raise EvaluationInputError("Missing session.created")
                
            yield created["session_id"]
        finally:
            self.to_core.put_nowait({"type": "websocket.disconnect", "code": 1000})
            await asyncio.wait_for(task, 10)

    async def sync(self):
        self.send(type="ping", request_id="visit-sync")
        reply = await self.receive()
        if not isinstance(reply, dict) or (reply.get("type"), reply.get("request_id")) != ("pong", "visit-sync"):
            raise EvaluationInputError("Unexpected outstanding Core event during visit")

    def speak(self, step):
        self.send(type="speech_start", client_utterance_id=step)
        self.to_core.put_nowait({"type": "websocket.receive", "bytes": PCM})
        self.send(type="speech_end", client_utterance_id=step, byte_length=len(PCM))

    async def finish_turn(
            self,
            session_id,
            artwork_id,
            trigger,
            step,
            question=None
        ):
        start = await self.receive()
        if not isinstance(start, dict) or start.get("type") != "turn_start":
            raise EvaluationInputError(f"{step}: missing turn_start")
        
        meta = start["payload"]
        if (start["session_id"] != session_id or meta["artwork_id"] != artwork_id or meta["trigger"] != trigger
                or meta.get("client_utterance_id") != (step if question is not None else None)):
            raise EvaluationInputError(f"{step}: unexpected session, artwork or turn trigger")
        
        turn = meta["turn_id"]
        chunks = 0
        transcript = None
        while True:
            event = await self.receive()
            if isinstance(event, bytes):
                offset = 4 + int.from_bytes(event[:4], "big")
                header = json.loads(event[4:offset])
                if ((header["session_id"], header["turn_id"], header["chunk_seq"]) != (session_id, turn, chunks)
                        or event[offset:offset + 4] != b"RIFF"):
                    raise EvaluationInputError(f"{step}: invalid audio chunk")
                
                chunks += 1
                continue

            payload = event.get("payload", {})
            if event.get("session_id") != session_id or payload.get("turn_id") != turn:
                raise EvaluationInputError(f"{step}: foreign event")
            
            if event["type"] == "transcript":
                transcript = payload["text"]
            elif event["type"] == "turn_end":
                if chunks == 0 or chunks != payload["total_chunks"] or transcript != question:
                    raise EvaluationInputError(f"{step}: incomplete audio or transcript")
                break
            else:
                raise EvaluationInputError(f"{step}: {event['type']} {payload.get('code', '')}")
            
        self.send(type="playback_end", turn_id=turn)
        await self.sync()
        return turn


async def run_visit(
        scenario,
        rag,
        trace,
        output,
        *,
        rerank=False,
        explicit=False
    ):
    # 같은 HTTP·WS 라우트에 이 실행만의 앱 상태를 제공한다. 운영 DB·Lab·장치 클라이언트를 열지 않는다.
    app = FastAPI()
    app.router.routes.extend(core_app.router.routes)
    devices = VisitDevices()
    app.state.sessions = SessionStore()
    app.state.voice = app.state.vision = devices
    app.state.rag = trace.wrap(rag, rerank)
    app.state.turn_recorder = trace
    ws = VisitSocket()
    answers = {}
    skipped = []
    frame_seq = 0
    visited = set()
    async with (httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://core") as http,
                ws.connect(app) as sid):
        async def capture(step, trigger, question=None, review=None):
            turn = await ws.finish_turn(sid, artwork_id, trigger, step, question)
            record = trace.records[turn]
            if record["status"] != "completed":
                raise EvaluationInputError(f"{step}: Core did not complete this turn")
            
            write_row(output, type="turn", step=step, **record, **trace.inputs[turn], review=review)
            answers[step] = record["answer"]

        for index, stop in enumerate(scenario["stops"], 1):
            artwork_id = devices.artwork_id = stop["artwork_id"]
            step = f"intro-{index}"
            try:
                async with asyncio.timeout(180):
                    session = app.state.sessions.get(sid)
                    for _ in range(session.artwork.confirm_frames):
                        response = await http.post(
                            f"/api/sessions/{sid}/frames",
                            params={"frame_seq": frame_seq},
                            content=b"\xff\xd8fixture\xff\xd9",
                            headers={"content-type": "image/jpeg"}
                        )
                        response.raise_for_status()
                        frame_seq += 1

                    if session.artwork.current is None or session.artwork.current.artwork_id != artwork_id:
                        raise EvaluationInputError(f"{step}: Core did not confirm the expected artwork")
                    
                    if artwork_id in visited:
                        await ws.sync()  # 재방문에 예상치 않은 자동 턴이 있으면 실패한다.
                        write_row(output, type="revisit", step=step, session_id=sid, artwork_id=artwork_id)
                    else:
                        await capture(step, "auto_commentary")
                        visited.add(artwork_id)

                for item in stop["questions"]:
                    step = item["id"]
                    question = item.get("explicit_question", item["question"]) if explicit else item["question"]
                    req = item.get("requires")
                    if req and not any(word in answers.get(req["step"], "") for word in req["any"]):
                        skipped.append(step)
                        write_row(
                            output,
                            type="question",
                            step=step,
                            session_id=sid,
                            artwork_id=artwork_id,
                            question=question,
                            status="precondition_unmet",
                            requires=req
                        )
                        continue

                    devices.question = question
                    ws.speak(step)
                    async with asyncio.timeout(180):
                        await capture(
                            step,
                            "user_speech",
                            question,
                            {
                                "expected": item["expected"],
                                "compare_with": item.get("compare_with"),
                                "reference_chunk_ids": item["reference_chunk_ids"]
                            }
                        )
            except (TimeoutError, EvaluationInputError) as error:
                write_row(output, type="failure", step=step, session_id=sid, artwork_id=artwork_id,
                          error=str(error) or type(error).__name__)
                raise

    return {
        "session_id": sid,
        "auto_turns": len(visited),
        "answered_questions": len(answers) - len(visited),
        "precondition_unmet": skipped
    }


async def execute_visit(args):
    if args.output.exists():
        raise EvaluationInputError(f"Output already exists; choose a new JSONL path: {args.output}")
    
    settings = RagSettings.from_answer_env()
    overrides = {name: getattr(args, name) for name in ("search_scope", "retrieval_mode", "final_k")
                 if getattr(args, name) is not None}
    settings = replace(settings, **overrides)
    if args.rerank and (not settings.reranker_api_key or settings.final_k > settings.rerank_candidates):
        raise EvaluationInputError("Visit reranking requires RAG_RERANKER_API_KEY and final_k <= rerank_candidates")
    
    scenario = json.loads(SCENARIO.read_text(encoding="utf-8"))
    trace = VisitTrace()
    async with AsyncExitStack() as stack:
        try:
            rag = await stack.enter_async_context(open_rag(ARTWORK_TO_RECORD_IDS, settings=settings, observer=trace.observe))
        except (RagAdapterError, TimeoutError) as error:
            reason = str(error) if isinstance(error, RagAdapterError) else "collection check timed out"
            raise EvaluationInputError(
                f"Visit RAG startup: {reason}. Check RAG_QDRANT_URL and RAG_QDRANT_COLLECTION. "
                "For a host CLI using local Compose, use the published Qdrant port on 127.0.0.1."
            ) from error
        
        output = stack.enter_context(args.output.open("x", encoding="utf-8"))
        run_settings = {
            **public_settings(settings),
            "rerank_enabled": args.rerank,
            "reranker_model": settings.reranker_model or DEFAULT_RERANKER_MODEL,
            "rerank_candidates": settings.rerank_candidates,
            "llm_model": settings.llm_model,
            "generation_service_tier": settings.generation_service_tier or None,
            "generation_prompt_cache": settings.cache_answers,
        }
        write_row(
            output,
            type="manifest",
            scenario=scenario["version"],
            settings=run_settings,
            explicit_references=args.explicit_references,
            simulated=["vision", "stt", "tts", "playback"]
        )
        summary = await run_visit(
            scenario,
            rag,
            trace,
            output,
            rerank=args.rerank,
            explicit=args.explicit_references
        )
        write_row(output, type="summary", **summary)
    print(json.dumps(summary, ensure_ascii=False))
    return 0
