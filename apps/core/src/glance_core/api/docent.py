"""시연 참가자용 텍스트 대화. 한 연결이 한 작품의 대화 이력을 소유한다."""

import asyncio
import logging
from contextlib import aclosing
from dataclasses import asdict, dataclass
from uuid import uuid4

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from glance.v1 import common_pb2

from glance_core.orchestration.rag_port import RagAnswerer, text_deltas
from glance_core.orchestration.turn_context import DialogueHistory, build_turn_context
from glance_core.orchestration.voice_turn import INSUFFICIENT_EVIDENCE_MESSAGE, UNKNOWN_ARTWORK_MESSAGE
from glance_core.rag.auto_commentary import load_precomputed_intros

router = APIRouter()
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DocentArtwork:
    id: str
    title: str
    room: str
    questions: tuple[str, str]

    @property
    def introduction(self) -> str:
        intro = load_precomputed_intros().get(self.id, "ko-KR")
        return intro.text if intro else ""


ARTWORKS = (
    DocentArtwork("760_27002", "뚜껑 있는 굽다리 접시", "선사·고대관 · 가야",
                  ("굽다리가 무엇인가요?", "금관가야 시대에 대하여 설명해주세요.")),
    DocentArtwork("759_29229", "새로운 선풍禪風을 일으킨 선각왕사禪覺王師 혜근惠勤", "중·근세관 · 고려2",
                  ("어떤 새로운 선풍을 일으켰나요?", "무학대사와는 어떤 관계였나요?")),
    DocentArtwork("756_27555", "아테나/미네르바", "세계문화관 · 고대 그리스·로마",
                  ("아테나는 어떤 신인가요?", "아테나와 관련된 유명한 일화에 대해서 알려주세요.")),
    DocentArtwork("759_17011", "청녕사년명 동종", "중·근세관 · 고려2",
                  ("종 위에 있는 장식에는 어떤 의미가 있나요?", "문종의 주요 업적들을 알려주세요.")),
)


@router.get("/api/docent/artworks")
async def artworks() -> list[dict]:
    return [{**asdict(art), "introduction": art.introduction} for art in ARTWORKS]


async def _answer(ws: WebSocket, rag: RagAnswerer, session_id: str, artwork: DocentArtwork,
                  history: DialogueHistory, question: str) -> None:
    context = build_turn_context(session_id, str(uuid4()),
                                 common_pb2.ArtworkRef(artwork_id=artwork.id, title=artwork.title), 1, history)
    parts = []
    try:
        # 정식 Core와 동일한 서비스 및 기본 호출 옵션을 사용한다.
        async with aclosing(rag.stream_answer(context, question)) as events:
            async for delta in text_deltas(events, lambda: INSUFFICIENT_EVIDENCE_MESSAGE,
                                            on_identification_required=lambda: UNKNOWN_ARTWORK_MESSAGE):
                if delta:
                    parts.append(delta)
                    await ws.send_json({"type": "text", "text": delta})
        answer = "".join(parts)
        if not answer.strip():
            raise ValueError("empty answer")
    except WebSocketDisconnect:
        return
    except Exception as error:
        logger.warning("Docent answer failed (%s)", type(error).__name__)
        await ws.send_json({"type": "error", "text": "답변을 마치지 못했어요. 잠시 후 다시 질문해 주세요."})
        return
    await ws.send_json({"type": "done"})
    history.add_user(question)
    history.add_assistant(answer)


@router.websocket("/ws/docent/{artwork_id}")
async def docent_chat(ws: WebSocket, artwork_id: str):
    artwork = next((item for item in ARTWORKS if item.id == artwork_id), None)
    if artwork is None:
        await ws.close(code=1008)
        return
    await ws.accept()
    rag = getattr(ws.app.state, "rag", None)
    if rag is None:
        await ws.close(code=1013, reason="Docent service unavailable")
        return

    session_id, history = str(uuid4()), DialogueHistory()
    history.add_assistant(artwork.introduction)
    turn: asyncio.Task | None = None
    try:
        await ws.send_json({"type": "ready"})
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                break
            if turn is not None and not turn.done():
                await ws.send_json({"type": "busy"})
                continue
            if turn is not None:
                await turn
            question = (message.get("text") or "").strip()
            if not 1 <= len(question) <= 2000:
                await ws.send_json({"type": "error", "text": "질문을 1~2,000자로 입력해 주세요."})
                continue
            turn = asyncio.create_task(_answer(ws, rag, session_id, artwork, history, question))
    except WebSocketDisconnect:
        pass
    finally:
        if turn is not None:
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
