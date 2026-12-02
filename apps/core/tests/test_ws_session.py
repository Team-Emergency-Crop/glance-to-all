"""/ws/session의 ping, 발화 이벤트, binary PCM 검증을 확인한다."""

import unittest

from fastapi.testclient import TestClient

from glance_core.main import app


class SessionSocketTest(unittest.TestCase):
    def setUp(self):
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        # 환경에 키가 있어도 실제 Gemini를 호출하지 않도록 voice를 비운다. voice 왕복은 test_ws_voice.py에서 본다.
        app.state.voice = None
        context = client.websocket_connect("/ws/session")
        self.ws = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        created = self.ws.receive_json()
        self.assertEqual(set(created), {"type", "session_id", "mode", "capabilities"})
        self.assertEqual(created["capabilities"], {"text_input": True, "candidate_input": True, "client_metrics": True})
        self.assertEqual(created["type"], "session.created")

    def expect_event(self, event_type):
        event = self.ws.receive_json()
        self.assertEqual(set(event), {"event_id", "seq", "session_id", "type", "ts", "payload"})
        self.assertEqual(event["type"], event_type)
        return event

    def expect_error(self, code):
        event = self.expect_event("error")
        self.assertEqual(event["payload"]["code"], code)
        return event

    def start(self, utterance_id=None):
        """speech_start를 보내고 Core가 발급한 turn_start를 받아 turn_id를 돌려준다."""
        message = {"type": "speech_start"}
        if utterance_id is not None:
            message["client_utterance_id"] = utterance_id
        self.ws.send_json(message)
        event = self.expect_event("turn_start")
        self.assertEqual(event["payload"]["client_utterance_id"], utterance_id)
        return event["payload"]["turn_id"]

    def expect_failed(self, code, turn_id, utterance_id=None, reason="input_error"):
        """입력 오류(turn_id·발화 ID 포함) 뒤에 같은 turn_id의 turn_cancel이 따라온다."""
        error = self.expect_error(code)
        self.assertEqual(error["payload"]["turn_id"], turn_id)
        self.assertEqual(error["payload"]["client_utterance_id"], utterance_id)
        cancel = self.expect_event("turn_cancel")
        self.assertEqual(cancel["payload"], {"turn_id": turn_id, "reason": reason})
        return error

    def ping_ok(self):
        self.ws.send_json({"type": "ping", "request_id": "sync"})
        self.assertEqual(self.ws.receive_json()["request_id"], "sync")

    def test_ping_and_unsupported_event_keep_flat_format(self):
        self.ws.send_json({"type": "ping", "request_id": "r1"})
        self.assertEqual(self.ws.receive_json()["request_id"], "r1")
        self.ws.send_json({"type": "speech.started"})
        error = self.ws.receive_json()
        self.assertEqual(error["code"], "UNSUPPORTED_EVENT")
        self.assertIn("speech_start", error["message"])

    def test_client_metrics_is_accepted_silently_and_recorded(self):
        recorded = []
        app.state.turn_recorder = type("Recorder", (), {"record": lambda _self, row: recorded.append(row)})()
        self.addCleanup(setattr, app.state, "turn_recorder", None)
        self.ws.send_json({
            "type": "client_metrics", "turn_id": "T1", "client_utterance_id": "U1", "input_mode": "aiui_stt",
            "status": "completed", "timings": {"stop_to_submit_ms": 640.25}, "counts": {"underrun_count": 0},
        })
        self.ping_ok()  # 응답 이벤트가 없으므로 다음 메시지가 바로 pong이다.
        self.assertEqual(len(recorded), 1)
        self.assertEqual((recorded[0].turn_id, recorded[0].timings), ("T1", {"stop_to_submit_ms": 640.25}))
        self.ws.send_json({"type": "client_metrics", "input_mode": "aiui_stt", "status": "completed",
                           "timings": {"Bad-Key": 1}})
        self.assertEqual(self.ws.receive_json()["code"], "UNSUPPORTED_EVENT")
        self.assertEqual(len(recorded), 1)

    def test_speech_start_issues_turn_id(self):
        first = self.start("U1")
        self.ws.send_json({"type": "speech_misfire", "client_utterance_id": "U1"})
        self.expect_event("turn_cancel")
        self.assertNotEqual(self.start("U2"), first)

    def test_valid_utterance_without_voice_reports_not_configured(self):
        turn_id = self.start("U1")
        self.ws.send_bytes(b"\x00\x00" * 160)
        self.ws.send_json({"type": "speech_end", "byte_length": 320, "client_utterance_id": "U1"})
        self.expect_failed("VOICE_NOT_CONFIGURED", turn_id, "U1")
        self.ping_ok()

    def test_length_mismatch_then_recovery_increments_seq(self):
        turn_id = self.start("U1")
        self.ws.send_bytes(b"\x00\x00" * 160)
        self.ws.send_json({"type": "speech_end", "byte_length": 640})
        first = self.expect_failed("AUDIO_LENGTH_MISMATCH", turn_id, "U1")
        self.ws.send_json({"type": "speech_end", "byte_length": 320})
        second = self.expect_error("NO_ACTIVE_UTTERANCE")
        self.assertEqual(second["seq"], first["seq"] + 2)  # 사이에 turn_cancel이 있다
        self.assertIsNone(second["payload"]["turn_id"])

    def test_end_without_binary(self):
        turn_id = self.start("U1")
        self.ws.send_json({"type": "speech_end", "byte_length": 320})
        self.expect_failed("INVALID_AUDIO", turn_id, "U1")

    def test_binary_without_start(self):
        self.ws.send_bytes(b"\x00\x00")
        error = self.expect_error("NO_ACTIVE_UTTERANCE")
        self.assertIsNone(error["payload"]["turn_id"])
        self.assertIsNone(error["payload"]["client_utterance_id"])
        self.ping_ok()  # 열린 발화가 없으면 취소할 턴도 없다

    def test_duplicate_odd_and_too_long_binary(self):
        turn_id = self.start("U1")
        self.ws.send_bytes(b"\x00\x00")
        self.ws.send_bytes(b"\x00\x00")
        self.expect_failed("AUDIO_DUPLICATE", turn_id, "U1")
        turn_id = self.start("U2")
        self.ws.send_bytes(b"\x00")
        self.expect_failed("AUDIO_FORMAT_MISMATCH", turn_id, "U2")
        turn_id = self.start("U3")
        self.ws.send_bytes(b"\x00" * 480_002)
        self.expect_failed("AUDIO_TOO_LONG", turn_id, "U3")

    def test_new_speech_start_cancels_unfinished_turn_as_barge_in(self):
        first = self.start("U1")
        self.ws.send_bytes(b"\x00\x00" * 160)
        self.ws.send_json({"type": "speech_start", "client_utterance_id": "U2"})
        cancel = self.expect_event("turn_cancel")
        self.assertEqual(cancel["payload"], {"turn_id": first, "reason": "barge_in"})
        second = self.expect_event("turn_start")["payload"]["turn_id"]
        self.assertNotEqual(second, first)
        self.ws.send_json({"type": "speech_end", "byte_length": 320, "client_utterance_id": "U2"})
        self.expect_failed("INVALID_AUDIO", second, "U2")  # 이전 발화의 오디오는 버려졌다

    def test_end_with_same_id_is_accepted(self):
        turn_id = self.start("U1")
        self.ws.send_bytes(b"\x00\x00" * 160)
        self.ws.send_json({"type": "speech_end", "byte_length": 320, "client_utterance_id": "U1"})
        # 검증을 통과했으므로 voice 유무만 문제가 된다(오디오 오류가 아니다).
        self.expect_failed("VOICE_NOT_CONFIGURED", turn_id, "U1")
        self.ping_ok()

    def test_late_end_with_other_id_is_ignored(self):
        turn_id = self.start("U2")
        self.ws.send_bytes(b"\x00\x00" * 160)
        self.ws.send_json({"type": "speech_end", "byte_length": 999, "client_utterance_id": "U1"})
        self.ping_ok()  # 오류 없이 무시되고 U2는 계속 열려 있다
        self.ws.send_json({"type": "speech_end", "byte_length": 320, "client_utterance_id": "U2"})
        self.expect_failed("VOICE_NOT_CONFIGURED", turn_id, "U2")
        self.ping_ok()

    def test_misfire_cancels_matching_utterance_and_turn_only(self):
        turn_id = self.start("U1")
        self.ws.send_json({"type": "speech_misfire", "client_utterance_id": "U9"})
        self.ping_ok()  # 다른 ID는 무시
        self.ws.send_json({"type": "speech_misfire", "client_utterance_id": "U1"})
        cancel = self.expect_event("turn_cancel")
        self.assertEqual(cancel["payload"], {"turn_id": turn_id, "reason": "misfire"})
        self.ws.send_json({"type": "speech_end", "byte_length": 320, "client_utterance_id": "U1"})
        self.expect_error("NO_ACTIVE_UTTERANCE")
        self.ping_ok()  # 정리된 턴의 늦은 speech_end는 turn_cancel을 또 만들지 않는다

    def test_repeated_misfire_sends_single_cancel(self):
        self.start("U1")
        self.ws.send_json({"type": "speech_misfire", "client_utterance_id": "U1"})
        self.expect_event("turn_cancel")
        self.ws.send_json({"type": "speech_misfire", "client_utterance_id": "U1"})
        self.ping_ok()

    def test_empty_audio_is_invalid_and_keeps_connection(self):
        turn_id = self.start("U1")
        self.ws.send_json({"type": "speech_end", "byte_length": 320, "client_utterance_id": "U1"})
        self.expect_failed("INVALID_AUDIO", turn_id, "U1")
        self.ping_ok()


if __name__ == "__main__":
    unittest.main()


class HealthRagFeatureTest(unittest.TestCase):
    def test_health_rag_reflects_app_state(self):
        from fake_rag import FakeRag
        from fastapi.testclient import TestClient
        from glance_core.main import app

        with TestClient(app) as client:
            app.state.rag = None
            self.assertFalse(client.get("/api/health").json()["features"]["rag"])
            app.state.rag = FakeRag()
            self.assertTrue(client.get("/api/health").json()["features"]["rag"])
            app.state.rag = None
