"""실시간 지연 시간 페이지용 메모리 저장소와 읽기 전용 API를 확인한다. 네트워크는 쓰지 않는다."""

import os
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from glance_core.api.live import router
from glance_core.main import app
from glance_core.orchestration.live_state import LiveStore


def record(store, session_id="S1", turn_id="T1", text="첫 구절", timings=None, audio=None, artwork_id=None):
    store.record_phrase(session_id, turn_id, "user_speech", artwork_id, text, timings or {}, audio)


class LiveStoreTest(unittest.TestCase):
    def setUp(self):
        self.store = LiveStore()

    def test_records_phrase(self):
        record(self.store, text=" 첫 구절 ", timings={"stt_ms": 12}, artwork_id="760_27002")
        (turn,) = self.store.turns
        self.assertEqual(self.store.session_id, "S1")
        self.assertEqual(
            (turn.turn_id, turn.trigger, turn.artwork_id, turn.phrases, turn.timings, turn.status, turn.done),
            ("T1", "user_speech", "760_27002", ["첫 구절"], {"stt_ms": 12.0}, None, False),
        )

    def test_same_turn_accumulates_and_repeated_chunk_text_is_kept_once(self):
        record(self.store, text="첫 구절", timings={"tts_ms": 1}, audio=b"a")
        record(self.store, text="첫 구절", timings={"tts_ms": 2}, audio=b"b")
        record(self.store, text="둘째 구절", timings={"tts_ms": 3}, audio=b"c")
        record(self.store, text="  ")
        (turn,) = self.store.turns
        self.assertEqual(turn.phrases, ["첫 구절", "둘째 구절"])
        self.assertEqual(turn.audio, [b"a", b"b", b"c"])

    def test_new_session_clears_turns(self):
        record(self.store)
        record(self.store, session_id="S2", turn_id="T2")
        self.assertEqual(self.store.session_id, "S2")
        self.assertEqual([turn.turn_id for turn in self.store.turns], ["T2"])

    def test_keeps_last_three_turns(self):
        for number in range(5):
            record(self.store, turn_id=f"T{number}")
        self.assertEqual([turn.turn_id for turn in self.store.turns], ["T2", "T3", "T4"])

    def test_finish_turn_updates_only_existing_turn(self):
        self.store.finish_turn("S1", "T1", "completed", {})
        self.assertEqual((self.store.session_id, len(self.store.turns)), (None, 0))
        record(self.store)
        self.store.finish_turn("S1", "T9", "completed", {})
        self.store.finish_turn("S2", "T1", "error", {})
        self.assertEqual([(t.turn_id, t.status, t.done) for t in self.store.turns], [("T1", None, False)])
        self.store.finish_turn("S1", "T1", "completed", {"server_elapsed_ms": 5})
        (turn,) = self.store.turns
        self.assertEqual((turn.status, turn.done, turn.timings), ("completed", True, {"server_elapsed_ms": 5.0}))

    def test_get_audio_outside_range_is_none(self):
        record(self.store, audio=b"wav")
        self.assertEqual(self.store.get_audio("T1", 0), b"wav")
        for turn_id, seq in (("T1", 1), ("T1", -1), ("T9", 0)):
            self.assertIsNone(self.store.get_audio(turn_id, seq))
        self.assertNotIn("wav", repr(self.store.turns[-1]))

    def test_failures_are_logged_not_raised(self):
        logger = "glance_core.orchestration.live_state"
        with self.assertLogs(logger, "ERROR"):
            record(self.store, timings={"stt_ms": "잘못된 값"})
        with self.assertLogs(logger, "ERROR"):
            self.store.finish_turn("S1", "T1", "completed", {"stt_ms": None})
        self.assertFalse(self.store.turns[-1].done)


class ClientMetricsTest(unittest.TestCase):
    def setUp(self):
        self.store = LiveStore()
        record(self.store, timings={"tts_ms": 3})

    def timings(self, index=-1):
        return self.store.turns[index].timings

    def test_merges_allowed_keys_into_server_timings(self):
        self.store.record_client_metrics("S1", "T1", {
            "stop_to_submit_ms": 640.25, "submit_to_first_schedule_ms": 0,
        })
        self.store.record_client_metrics("S1", "T1", {
            "submit_to_first_audio_ms": 900, "aim_to_first_schedule_ms": 1200,
        })
        self.assertEqual(self.timings(), {
            "tts_ms": 3.0, "stop_to_submit_ms": 640.25, "submit_to_first_schedule_ms": 0.0,
            "submit_to_first_audio_ms": 900.0, "aim_to_first_schedule_ms": 1200.0,
        })

    def test_rejects_other_keys(self):
        self.store.record_client_metrics("S1", "T1", {"tts_ms": 999, "total_ms": 5, "stt_ms": 1})
        self.assertEqual(self.timings(), {"tts_ms": 3.0})

    def test_rejects_invalid_values(self):
        for value in (-1, -0.5, "12", None, True, False, float("nan"), float("inf")):
            self.store.record_client_metrics("S1", "T1", {"stop_to_submit_ms": value})
            self.assertEqual(self.timings(), {"tts_ms": 3.0}, repr(value))
        self.store.record_client_metrics("S1", "T1", {"stop_to_submit_ms": -1, "submit_to_first_audio_ms": 7})
        self.assertEqual(self.timings(), {"tts_ms": 3.0, "submit_to_first_audio_ms": 7.0})

    def test_drops_when_turn_is_missing(self):
        for session_id, turn_id in (("S1", "T9"), ("S1", None), ("S2", "T1")):
            self.store.record_client_metrics(session_id, turn_id, {"stop_to_submit_ms": 1})
        self.assertEqual((self.store.session_id, [t.turn_id for t in self.store.turns]), ("S1", ["T1"]))
        self.assertEqual(self.timings(), {"tts_ms": 3.0})

    def test_late_values_join_their_turn_after_newer_turns(self):
        self.store.finish_turn("S1", "T1", "completed", {"server_elapsed_ms": 5})
        record(self.store, turn_id="T2")
        record(self.store, turn_id="T3")
        self.store.record_client_metrics("S1", "T1", {"stop_to_submit_ms": 11})
        self.assertEqual(self.timings(0), {"server_elapsed_ms": 5.0, "stop_to_submit_ms": 11.0})
        self.assertEqual([self.timings(1), self.timings(2)], [{}, {}])
        record(self.store, turn_id="T4")  # 최근 3턴만 보관하므로 T1은 밀려난다.
        self.store.record_client_metrics("S1", "T1", {"stop_to_submit_ms": 22})
        self.assertEqual([t.turn_id for t in self.store.turns], ["T2", "T3", "T4"])
        self.assertEqual([t.timings for t in self.store.turns], [{}, {}, {}])

    def test_later_server_timings_keep_client_values(self):
        self.store.record_client_metrics("S1", "T1", {"stop_to_submit_ms": 11})
        record(self.store, timings={"tts_ms": 4})
        self.assertEqual(self.timings(), {"tts_ms": 4.0, "stop_to_submit_ms": 11.0})
        self.store.finish_turn("S1", "T1", "cancelled", {"server_elapsed_ms": 5})
        self.assertEqual(self.timings(), {"server_elapsed_ms": 5.0, "stop_to_submit_ms": 11.0})

    def test_failure_is_logged_not_raised(self):
        with self.assertLogs("glance_core.orchestration.live_state", "ERROR"):
            self.store.record_client_metrics("S1", "T1", ["잘못된 형식"])
        self.assertEqual(self.timings(), {"tts_ms": 3.0})


class ClientMetricsSocketTest(unittest.TestCase):
    def test_reaches_live_store_without_turn_record_db(self):
        store = LiveStore()
        with patch.dict(os.environ, {"TURN_RECORD_DB": ""}), patch("glance_core.main.live_store", store):
            with TestClient(app) as client, client.websocket_connect("/ws/session") as ws:
                self.assertIsNone(app.state.turn_recorder)
                record(store, session_id=ws.receive_json()["session_id"])
                ws.send_json({
                    "type": "client_metrics", "turn_id": "T1", "input_mode": "aiui_stt", "status": "completed",
                    "timings": {"stop_to_submit_ms": 640.25, "total_ms": 9},
                })
                ws.send_json({"type": "ping", "request_id": "sync"})
                self.assertEqual(ws.receive_json()["request_id"], "sync")
        self.assertEqual(store.turns[-1].timings, {"stop_to_submit_ms": 640.25})


class LiveApiTest(unittest.TestCase):
    def setUp(self):
        self.store = LiveStore()
        patcher = patch("glance_core.api.live.live_store", self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_latest_without_turn(self):
        body = self.client.get("/api/live/latest").json()
        self.assertEqual((body["session_id"], body["turn"]), (None, None))
        self.assertIsInstance(body["now"], float)

    def test_latest_turn(self):
        record(self.store, turn_id="T0")
        record(self.store, text="첫 구절", artwork_id="760_27002", audio=b"a")
        record(self.store, text="둘째 구절", artwork_id="760_27002", audio=b"b")
        self.store.finish_turn("S1", "T1", "completed", {"server_elapsed_ms": 7})
        body = self.client.get("/api/live/latest").json()
        self.assertEqual(body["session_id"], "S1")
        turn = body["turn"]
        self.assertIsInstance(turn.pop("updated_at"), float)
        self.assertEqual(turn, {
            "turn_id": "T1",
            "trigger": "user_speech",
            "status": "completed",
            "done": True,
            "artwork": {
                "id": "760_27002",
                "title": "뚜껑 있는 굽다리 접시",
                "image": "/docent-artworks/760_27002.webp",
            },
            "text": "첫 구절 둘째 구절",
            "chunks": 2,
            "timings": {"server_elapsed_ms": 7.0},
        })

    def test_unlisted_artwork_is_null(self):
        record(self.store, artwork_id="unknown")
        self.assertIsNone(self.client.get("/api/live/latest").json()["turn"]["artwork"])

    def test_audio(self):
        record(self.store, audio=b"RIFFdata")
        response = self.client.get("/api/live/audio/T1/0")
        self.assertEqual((response.status_code, response.content), (200, b"RIFFdata"))
        self.assertEqual(response.headers["content-type"], "audio/wav")
        self.assertEqual(response.headers["cache-control"], "no-store")
        for path in ("T1/1", "T1/-1", "T9/0"):
            self.assertEqual(self.client.get(f"/api/live/audio/{path}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
