"""프레임의 Vision 처리 시간이 해설 턴의 /live timings에 붙는지 확인한다. 네트워크는 쓰지 않는다."""

import os
import unittest
from unittest.mock import patch

import grpc
from fastapi.testclient import TestClient
from glance.v1 import common_pb2, vision_pb2

from fake_rag import FakeRag
from glance_core.clients.vision import VisionReply
from glance_core.main import app
from glance_core.orchestration import live_state
from glance_core.orchestration.live_state import FRAME_VISION_TTL_SECONDS, MAX_VISION_SESSIONS, LiveStore
from test_voice_turn import FakeVoice

TIMINGS = {"decode": 2.0, "detect": 38.0, "embed": 25.3, "total": 66.0}
VISION = {"v_detect": 38.0, "v_embed": 25.3}


def record(store, session_id="S1", turn_id="T1", trigger="user_speech", timings=None):
    store.record_phrase(session_id, turn_id, trigger, None, "구절", timings or {})
    return store.turns[-1]


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.store = LiveStore()
        self.now = 1000.0
        self.enterContext(patch.object(live_state.time, "monotonic", lambda: self.now))

    def test_keeps_latest_value_per_session_without_touching_turns(self):
        self.store.record_frame_vision("S1", 3, TIMINGS)
        self.store.record_frame_vision("S1", 4, {"detect": 40, "embed": 0})
        latest = self.store.frame_vision["S1"]
        self.assertEqual((latest.frame_seq, latest.timings, latest.at), (4, {"v_detect": 40.0, "v_embed": 0.0}, 1000.0))
        self.assertEqual((self.store.session_id, len(self.store.turns), self.store.frame), (None, 0, None))

    def test_rejects_invalid_values(self):
        for value in (-1, "12", None, True, float("nan"), float("inf")):
            self.store.record_frame_vision("S1", 1, {"detect": value, "embed": value})
            self.assertEqual(self.store.frame_vision, {}, repr(value))
        self.store.record_frame_vision("S1", 2, {"detect": -1, "embed": 7})
        self.assertEqual(self.store.frame_vision["S1"].timings, {"v_embed": 7.0})

    def test_failure_is_logged_not_raised(self):
        with self.assertLogs(live_state.logger, "ERROR"):
            self.store.record_frame_vision("S1", 1, ["잘못된 형식"])
        self.store.frame_vision["S1"] = object()
        with self.assertLogs(live_state.logger, "ERROR"):
            turn = record(self.store, timings={"tts_ms": 1})
        self.assertEqual(turn.timings, {"tts_ms": 1.0})

    def test_session_count_is_bounded(self):
        for number in range(MAX_VISION_SESSIONS + 2):
            self.store.record_frame_vision(f"S{number}", 0, TIMINGS)
        self.assertEqual(len(self.store.frame_vision), MAX_VISION_SESSIONS)
        self.assertNotIn("S0", self.store.frame_vision)

    def test_value_older_than_sixty_seconds_is_not_attached(self):
        self.store.record_frame_vision("S1", 1, TIMINGS)
        self.now += FRAME_VISION_TTL_SECONDS
        self.assertEqual(record(self.store, turn_id="T1").timings, VISION)
        self.now += 0.1
        self.assertEqual(record(self.store, turn_id="T2").timings, {})

    def test_user_question_takes_the_frame_at_first_record_only(self):
        self.store.record_frame_vision("S1", 1, TIMINGS)
        turn = record(self.store)
        self.store.record_frame_vision("S1", 2, {"detect": 999, "embed": 999})
        record(self.store, timings={"tts_ms": 4})
        self.assertEqual(turn.timings, {"tts_ms": 4.0, **VISION})
        self.store.finish_turn("S1", "T1", "completed", {"server_elapsed_ms": 5})
        self.assertEqual(turn.timings, {"server_elapsed_ms": 5.0, **VISION})

    def test_turn_recorded_before_any_frame_gets_no_later_value(self):
        turn = record(self.store)
        self.store.record_frame_vision("S1", 1, TIMINGS)
        record(self.store)
        self.assertEqual(turn.timings, {})

    def test_sessions_do_not_mix(self):
        self.store.record_frame_vision("S1", 1, TIMINGS)
        self.store.record_frame_vision("S2", 1, {"detect": 1, "embed": 2})
        self.assertEqual(record(self.store, "S1", "T1").timings, VISION)
        self.assertEqual(record(self.store, "S2", "T2").timings, {"v_detect": 1.0, "v_embed": 2.0})
        self.assertEqual(record(self.store, "S3", "T3").timings, {})

    def test_rag_and_glasses_values_stay(self):
        self.store.record_frame_vision("S1", 1, TIMINGS)
        self.store.record_rag_stage("S1", "T1", "rag_decision_ms", 3)
        turn = record(self.store)
        self.store.record_client_metrics("S1", "T1", {"stop_to_submit_ms": 11})
        self.store.record_rag_stage("S1", "T1", "rag_generation_ms", 7)
        expected = {**VISION, "rag_decision_ms": 3.0, "stop_to_submit_ms": 11.0, "rag_generation_ms": 7.0}
        self.assertEqual(turn.timings, expected)
        record(self.store, timings={"tts_ms": 4})
        self.store.finish_turn("S1", "T1", "completed", {"server_elapsed_ms": 5})
        self.assertEqual(turn.timings, {**expected, "server_elapsed_ms": 5.0})


class FakeVision:
    def __init__(self):
        self.next = None

    async def recognize(self, session_id, request_id, frame_seq, image):
        if isinstance(self.next, Exception):
            raise self.next
        return self.next

    async def close(self):
        pass


class FramesTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"ARTWORK_CONFIRM_FRAMES": "1", "TURN_RECORD_DB": ""}))
        self.store = LiveStore()
        self.enterContext(patch("glance_core.main.live_store", self.store))
        self.enterContext(patch("glance_core.orchestration.voice_turn.live_store", self.store))
        self.client = self.enterContext(TestClient(app))
        app.state.voice = FakeVoice()
        app.state.rag = FakeRag()
        app.state.vision = self.vision = FakeVision()
        self.ws = self.enterContext(self.client.websocket_connect("/ws/session"))
        self.session_id = self.ws.receive_json()["session_id"]

    def send(self, reply, frame_seq=0):
        self.vision.next = reply
        return self.client.post(
            f"/api/sessions/{self.session_id}/frames", params={"frame_seq": frame_seq},
            content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg"},
        )

    def test_error_and_missing_timings_are_not_recorded(self):
        error = grpc.aio.AioRpcError(
            grpc.StatusCode.UNAVAILABLE, grpc.aio.Metadata(), grpc.aio.Metadata(), "down"
        )
        self.assertEqual(self.send(error).status_code, 503)
        empty = vision_pb2.RecognizeFrameResponse(outcome=vision_pb2.RECOGNITION_OUTCOME_NO_ARTWORK)
        self.assertEqual(self.send(VisionReply(empty), 1).status_code, 200)
        self.assertEqual(self.store.frame_vision, {})

    def test_auto_commentary_started_by_the_frame_gets_its_values(self):
        response = vision_pb2.RecognizeFrameResponse(
            outcome=vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED,
            selected_artwork=common_pb2.ArtworkRef(artwork_id="art-1", title="청자"),
        )
        self.assertEqual(self.send(VisionReply(response, TIMINGS), 5).status_code, 200)
        while True:
            message = self.ws.receive()
            if message.get("text") and '"turn_end"' in message["text"]:
                break
        (turn,) = self.store.turns
        self.assertEqual(turn.trigger, "auto_commentary")
        self.assertEqual({key: turn.timings[key] for key in VISION}, VISION)
        self.assertEqual(self.store.frame_vision[self.session_id].frame_seq, 5)


if __name__ == "__main__":
    unittest.main()
