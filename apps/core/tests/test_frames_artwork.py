"""POST /frames가 Vision 관측을 세션의 ArtworkTracker로 넘기는지, HTTP 응답은 그대로인지 확인한다."""

import unittest

from fastapi.testclient import TestClient
from glance.v1 import common_pb2, vision_pb2

from glance_core.main import app


class FakeVision:
    def __init__(self):
        self.queue = []

    async def recognize(self, session_id, request_id, frame_seq, image):
        return self.queue.pop(0)

    async def close(self):
        pass


def recognized(artwork_id):
    return vision_pb2.RecognizeFrameResponse(
        outcome=vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED,
        selected_artwork=common_pb2.ArtworkRef(artwork_id=artwork_id),
    )


class FramesArtworkTest(unittest.TestCase):
    def setUp(self):
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        app.state.voice = None
        self.client = client
        self.vision = FakeVision()
        app.state.vision = self.vision
        context = client.websocket_connect("/ws/session")
        ws = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.session_id = ws.receive_json()["session_id"]
        self.session = app.state.sessions.get(self.session_id)
        self.seq = 0

    def send(self, response):
        self.vision.queue.append(response)
        reply = self.client.post(
            f"/api/sessions/{self.session_id}/frames",
            params={"frame_seq": self.seq},
            content=b"\xff\xd8jpeg",
            headers={"content-type": "image/jpeg"},
        )
        self.seq += 1
        self.assertEqual(reply.status_code, 200)
        return reply

    def test_three_same_artwork_frames_confirm_current(self):
        for _ in range(2):
            self.send(recognized("a"))
        self.assertIsNone(self.session.artwork.current)
        self.send(recognized("a"))
        self.assertEqual(self.session.artwork.current.artwork_id, "a")

    def test_single_other_artwork_does_not_switch(self):
        for _ in range(3):
            self.send(recognized("a"))
        self.send(recognized("b"))
        self.send(recognized("a"))
        self.assertEqual(self.session.artwork.current.artwork_id, "a")

    def test_response_json_shape_is_unchanged(self):
        response = recognized("a")
        reply = self.send(response)
        self.assertEqual(
            reply.json(),
            {"outcome": "RECOGNITION_OUTCOME_RECOGNIZED", "selected_artwork": {"artwork_id": "a"}},
        )

    def test_response_without_selected_artwork_is_accepted(self):
        reply = self.send(
            vision_pb2.RecognizeFrameResponse(outcome=vision_pb2.RECOGNITION_OUTCOME_NO_ARTWORK)
        )
        self.assertNotIn("selected_artwork", reply.json())
        self.assertIsNone(self.session.artwork.current)


if __name__ == "__main__":
    unittest.main()
