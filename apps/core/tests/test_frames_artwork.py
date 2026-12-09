"""POST /frames가 Vision 관측을 세션의 ArtworkTracker로 넘기는지, HTTP 응답은 그대로인지 확인한다."""

import os
import unittest
from unittest import mock

import grpc
from fastapi.testclient import TestClient
from glance.v1 import common_pb2, vision_pb2

from glance_core.clients.vision import VisionReply, parse_target, target_from_metadata
from glance_core.main import app
from glance_core.orchestration.live_state import live_store

TIMINGS = {"decode": 2.0, "detect": 38.0, "embed": 25.3, "decide": 0.2, "total": 66.0}
BOX = (0.25, 0.2, 0.75, 0.9, 0.91)


class FakeVision:
    def __init__(self):
        self.queue = []

    async def recognize(self, session_id, request_id, frame_seq, image):
        response = self.queue.pop(0)
        if isinstance(response, Exception):
            raise response
        selected = response.HasField("selected_artwork")
        return VisionReply(response, TIMINGS if selected else {}, BOX if selected else None)

    async def close(self):
        pass


def recognized(artwork_id):
    return vision_pb2.RecognizeFrameResponse(
        outcome=vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED,
        selected_artwork=common_pb2.ArtworkRef(artwork_id=artwork_id),
    )


class FrameClientTest(unittest.TestCase):
    """세션 하나와 가짜 Vision으로 /frames를 보내는 준비만 한다(테스트는 하위 클래스에)."""

    def setUp(self):
        # 이 파일은 3프레임 확정을 전제로 한다. 세션이 만들어질 때 환경 변수를 읽는다.
        patcher = mock.patch.dict(os.environ, {"ARTWORK_CONFIRM_FRAMES": "3"})
        patcher.start()
        self.addCleanup(patcher.stop)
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

    def send(self, response, status_code=200):
        self.vision.queue.append(response)
        reply = self.client.post(
            f"/api/sessions/{self.session_id}/frames",
            params={"frame_seq": self.seq},
            content=b"\xff\xd8jpeg",
            headers={"content-type": "image/jpeg"},
        )
        self.seq += 1
        self.assertEqual(reply.status_code, status_code)
        return reply


class FramesArtworkTest(FrameClientTest):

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

    def test_core_and_vision_timings_are_reported_in_server_timing(self):
        header = self.send(recognized("a")).headers["server-timing"]
        self.assertRegex(header, r"^core;dur=\d+\.\d;desc=\"[^\"]+\", vision;dur=\d+\.\d;desc=\"[^\"]+\"")
        # Vision 단계 시간은 trailing metadata 값을 그대로 옮긴다.
        self.assertIn(", v_decode;dur=2.0, v_detect;dur=38.0, v_embed;dur=25.3, v_decide;dur=0.2, v_total;dur=66.0", header)
        core_ms = float(header.split(";")[1].split("=")[1])
        vision_ms = float(header.split("vision;dur=")[1].split(";")[0])
        self.assertGreaterEqual(core_ms, vision_ms)

    def test_missing_vision_stage_timings_leave_only_core_and_round_trip(self):
        header = self.send(vision_pb2.RecognizeFrameResponse(outcome=vision_pb2.RECOGNITION_OUTCOME_NO_ARTWORK)).headers[
            "server-timing"
        ]
        self.assertNotIn("v_", header)
        self.assertEqual(header.count(","), 1)

    def test_vision_error_still_reports_server_timing(self):
        error = grpc.aio.AioRpcError(
            grpc.StatusCode.DEADLINE_EXCEEDED, grpc.aio.Metadata(), grpc.aio.Metadata(), "timeout"
        )
        reply = self.send(error, status_code=504)
        self.assertRegex(reply.headers["server-timing"], r"^core;dur=\d+\.\d;desc=\"[^\"]+\", vision;dur=\d+\.\d;")


if __name__ == "__main__":
    unittest.main()


class LiveFrameTest(FrameClientTest):
    """RECOGNIZED 프레임만 /live용 마지막 프레임으로 남고, 사진은 버전 주소로 받는다."""

    def setUp(self):
        super().setUp()
        live_store.frame = None
        self.addCleanup(setattr, live_store, "frame", None)

    def test_recognized_frame_is_kept_with_box_and_served_by_version(self):
        self.send(vision_pb2.RecognizeFrameResponse(outcome=vision_pb2.RECOGNITION_OUTCOME_NO_ARTWORK))
        self.assertIsNone(self.client.get("/api/live/latest").json()["frame"])
        self.send(vision_pb2.RecognizeFrameResponse(
            outcome=vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED,
            selected_artwork=common_pb2.ArtworkRef(artwork_id="a", title="작품 A"),
        ))
        frame = self.client.get("/api/live/latest").json()["frame"]
        self.assertEqual((frame["version"], frame["artwork_id"], frame["title"], frame["frame_seq"]), (1, "a", "작품 A", 1))
        self.assertEqual(frame["box"], {"x1": 0.25, "y1": 0.2, "x2": 0.75, "y2": 0.9, "conf": 0.91})
        image = self.client.get(frame["image"])
        self.assertEqual((image.status_code, image.content), (200, b"\xff\xd8jpeg"))
        self.assertEqual(image.headers["cache-control"], "no-store")
        # 인식되지 않은 프레임은 마지막 인식 프레임을 바꾸지 않는다.
        self.send(vision_pb2.RecognizeFrameResponse(outcome=vision_pb2.RECOGNITION_OUTCOME_UNCERTAIN))
        self.assertEqual(self.client.get("/api/live/latest").json()["frame"]["version"], 1)
        self.send(recognized("b"))
        self.assertEqual(self.client.get("/api/live/latest").json()["frame"]["version"], 2)
        self.assertEqual(self.client.get("/api/live/frame/1").status_code, 404)


class TargetMetadataTest(unittest.TestCase):
    def test_parses_valid_box_and_rejects_bad_values(self):
        self.assertEqual(parse_target("0.1250,0.2000,0.6000,0.9000,0.912"), (0.125, 0.2, 0.6, 0.9, 0.912))
        for bad in ("", "0.1,0.2,0.3", "0.5,0.2,0.4,0.9,0.9", "0.1,0.2,1.5,0.9,0.9", "a,b,c,d,e"):
            self.assertIsNone(parse_target(bad))
        self.assertEqual(target_from_metadata((("vision-timing", "total=1.0"), ("vision-target", "0,0,1,1,0.5"))),
                         (0.0, 0.0, 1.0, 1.0, 0.5))
        self.assertIsNone(target_from_metadata(None))


class FrameSaveTest(FrameClientTest):
    def test_saves_frame_and_result_when_enabled(self):
        import json
        import tempfile
        from pathlib import Path

        from glance_core.orchestration.frame_store import FrameSaver

        with tempfile.TemporaryDirectory() as tmp:
            saver = FrameSaver(Path(tmp))
            app.state.frame_saver = saver
            self.addCleanup(setattr, app.state, "frame_saver", None)
            response = recognized("a")
            response.candidates.add(artwork=common_pb2.ArtworkRef(artwork_id="a"), similarity_score=0.71234)
            self.send(response)
            saver.join()
            line = json.loads((Path(tmp) / "frames.jsonl").read_text())
            self.assertEqual(line["outcome"], "RECOGNIZED")
            self.assertEqual(line["candidates"], [{"artwork_id": "a", "score": 0.7123}])
            self.assertEqual(line["target_box"], list(BOX))
            self.assertEqual((Path(tmp) / line["file"]).read_bytes(), b"\xff\xd8jpeg")
