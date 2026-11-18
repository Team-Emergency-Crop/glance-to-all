"""개발용 FakeVision과 VISION_FAKE 환경변수 스위치를 확인한다."""

import asyncio
import os
import unittest
from unittest import mock

from fastapi.testclient import TestClient
from glance.v1 import vision_pb2

from glance_core.clients.fake_vision import FAKE_ARTWORK_ID, FAKE_ARTWORK_TITLE, FakeVision
from glance_core.clients.vision import VisionClient
from glance_core.main import app


class FakeVisionTest(unittest.TestCase):
    def test_recognize_returns_fixed_artwork_and_echoes_request(self):
        reply = asyncio.run(FakeVision().recognize("s1", "r1", 7, b"jpeg"))
        response = reply.response
        self.assertEqual(set(reply.timings), {"decode", "detect", "embed", "decide", "total"})
        self.assertEqual(response.outcome, vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED)
        self.assertEqual(response.frame_seq, 7)
        self.assertEqual(response.metadata.session_id, "s1")
        self.assertEqual(response.metadata.request_id, "r1")
        self.assertEqual(response.selected_artwork.artwork_id, FAKE_ARTWORK_ID)
        self.assertEqual(response.selected_artwork.title, FAKE_ARTWORK_TITLE)


class VisionFakeSwitchTest(unittest.TestCase):
    def run_app(self, env):
        with mock.patch.dict(os.environ, env):
            if "VISION_FAKE" not in env:
                os.environ.pop("VISION_FAKE", None)
            client = TestClient(app)
            client.__enter__()
            self.addCleanup(client.__exit__, None, None, None)
        return client

    def test_enabled_uses_fake_and_confirms_artwork_after_three_frames(self):
        with self.assertLogs("glance_core", level="WARNING") as logs:
            client = self.run_app({"VISION_FAKE": "1"})
        self.assertTrue(any("FAKE VISION 사용 중(개발용)" in line for line in logs.output))
        self.assertIsInstance(app.state.vision, FakeVision)
        app.state.voice = None
        # 세션이 만들어질 때 환경 변수를 읽으므로 연결 전에 3프레임 확정으로 맞춘다.
        with mock.patch.dict(os.environ, {"ARTWORK_CONFIRM_FRAMES": "3"}), client.websocket_connect(
            "/ws/session"
        ) as ws:
            session_id = ws.receive_json()["session_id"]
            session = app.state.sessions.get(session_id)
            for seq in range(3):
                self.assertIsNone(session.artwork.current)
                reply = client.post(
                    f"/api/sessions/{session_id}/frames",
                    params={"frame_seq": seq},
                    content=b"\xff\xd8jpeg",
                    headers={"content-type": "image/jpeg"},
                )
                self.assertEqual(reply.status_code, 200)
                # proto3 JSON: 기본값 0은 생략되고 uint64는 문자열로 직렬화된다.
                self.assertEqual(int(reply.json().get("frame_seq", 0)), seq)
            self.assertEqual(session.artwork.current.artwork_id, FAKE_ARTWORK_ID)

    def test_unset_uses_real_client(self):
        self.run_app({})
        self.assertIsInstance(app.state.vision, VisionClient)

    def test_other_value_uses_real_client(self):
        self.run_app({"VISION_FAKE": "0"})
        self.assertIsInstance(app.state.vision, VisionClient)


if __name__ == "__main__":
    unittest.main()
