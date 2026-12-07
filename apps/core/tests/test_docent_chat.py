import asyncio
import threading
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from glance.v1 import common_pb2
from starlette.websockets import WebSocketDisconnect

from glance_core.api.docent import router
from glance_core.orchestration.rag_port import SourcesFound, TextDelta
from glance_core.rag.auto_commentary import load_precomputed_intros


class RecordingRag:
    def __init__(self):
        self.calls = []
        self.closed = threading.Event()

    async def stream_answer(self, context, question):
        self.calls.append((context, question))
        try:
            if question == "오류":
                raise RuntimeError("private provider detail")
            yield SourcesFound(["internal chunk"])
            yield TextDelta("첫 ")
            if question == "대기":
                await asyncio.Event().wait()
            yield TextDelta("답변")
        finally:
            self.closed.set()


class DocentChatTests(unittest.TestCase):
    def setUp(self):
        self.app = FastAPI()
        self.app.include_router(router)
        self.rag = self.app.state.rag = RecordingRag()
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def test_four_exhibits_and_core_conversation_context(self):
        artworks = self.client.get("/api/docent/artworks").json()
        self.assertEqual([a["id"] for a in artworks], ["760_27002", "759_29229", "756_27555", "759_17011"])
        for art in artworks:
            self.assertEqual(art["introduction"], load_precomputed_intros().get(art["id"], "ko-KR").text)
            with self.client.websocket_connect("/ws/docent/" + art["id"]) as ws:
                self.assertEqual(ws.receive_json(), {"type": "ready"})
                for i, question in enumerate(("첫 질문", "그건 왜요?")):
                    ws.send_text(question)
                    self.assertEqual([ws.receive_json() for _ in range(3)], [
                        {"type": "text", "text": "첫 "}, {"type": "text", "text": "답변"}, {"type": "done"},
                    ])
                    context, actual = self.rag.calls[-1]
                    self.assertEqual((context.artwork.artwork_id, context.artwork.title, actual),
                                     (art["id"], art["title"], question))
                    self.assertEqual([m.text for m in context.recent_dialogue],
                                     [art["introduction"]] + (["첫 질문", "첫 답변"] if i else []))
                    self.assertEqual(context.recent_dialogue[0].role, common_pb2.DIALOGUE_ROLE_ASSISTANT)

    def test_invalid_question_failure_and_disconnect_during_generation(self):
        with self.client.websocket_connect("/ws/docent/756_27555") as ws:
            ws.receive_json()
            for invalid in ("   ", "가" * 2001):
                ws.send_text(invalid)
                self.assertEqual(ws.receive_json()["type"], "error")
            self.assertEqual(self.rag.calls, [])
            ws.send_text("오류")
            err = ws.receive_json()
            self.assertEqual(err["type"], "error")
            self.assertNotIn("private", err["text"])
            self.rag.closed.clear()
            ws.send_text("대기")
            self.assertEqual(ws.receive_json()["type"], "text")
            ws.send_text("중복")
            self.assertEqual(ws.receive_json(), {"type": "busy"})
        self.assertTrue(self.rag.closed.wait(1))
        self.assertEqual(len(self.rag.calls), 2)
        intro = load_precomputed_intros().get("756_27555", "ko-KR").text
        self.assertEqual([m.text for m in self.rag.calls[-1][0].recent_dialogue], [intro])
        with self.client.websocket_connect("/ws/docent/756_27555") as fresh:
            fresh.receive_json()
            fresh.send_text("다시 시작")
            while fresh.receive_json()["type"] != "done":
                pass
        self.assertEqual([m.text for m in self.rag.calls[-1][0].recent_dialogue], [intro])
        self.assertNotEqual(self.rag.calls[-1][0].ref.metadata.session_id,
                            self.rag.calls[-2][0].ref.metadata.session_id)

    def test_unknown_artwork_and_rag_unavailable(self):
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/ws/docent/UNKNOWN"):
                pass
        self.app.state.rag = None
        with self.client.websocket_connect("/ws/docent/760_27002") as ws:
            with self.assertRaises(WebSocketDisconnect) as cm:
                ws.receive_json()
            self.assertEqual(cm.exception.code, 1013)
