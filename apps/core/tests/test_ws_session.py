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
        self.assertEqual(self.ws.receive_json()["type"], "session.created")

    def expect_error(self, code):
        event = self.ws.receive_json()
        self.assertEqual(set(event), {"event_id", "seq", "session_id", "type", "ts", "payload"})
        self.assertEqual(event["type"], "error")
        self.assertEqual(event["payload"]["code"], code)
        return event

    def test_ping_and_unsupported_event_keep_flat_format(self):
        self.ws.send_json({"type": "ping", "request_id": "r1"})
        self.assertEqual(self.ws.receive_json()["request_id"], "r1")
        self.ws.send_json({"type": "speech.started"})
        error = self.ws.receive_json()
        self.assertEqual(error["code"], "UNSUPPORTED_EVENT")
        self.assertIn("speech_start", error["message"])

    def test_valid_utterance_without_voice_reports_not_configured(self):
        self.ws.send_json({"type": "speech_start"})
        self.ws.send_bytes(b"\x00\x00" * 160)
        self.ws.send_json({"type": "speech_end", "byte_length": 320})
        self.expect_error("VOICE_NOT_CONFIGURED")
        self.ws.send_json({"type": "ping", "request_id": "after"})
        self.assertEqual(self.ws.receive_json()["request_id"], "after")

    def test_length_mismatch_then_recovery_increments_seq(self):
        self.ws.send_json({"type": "speech_start"})
        self.ws.send_bytes(b"\x00\x00" * 160)
        self.ws.send_json({"type": "speech_end", "byte_length": 640})
        first = self.expect_error("AUDIO_LENGTH_MISMATCH")
        self.ws.send_json({"type": "speech_end", "byte_length": 320})
        second = self.expect_error("NO_ACTIVE_UTTERANCE")
        self.assertEqual(second["seq"], first["seq"] + 1)

    def test_end_without_binary(self):
        self.ws.send_json({"type": "speech_start"})
        self.ws.send_json({"type": "speech_end", "byte_length": 320})
        self.expect_error("INVALID_AUDIO")

    def test_binary_without_start(self):
        self.ws.send_bytes(b"\x00\x00")
        self.expect_error("NO_ACTIVE_UTTERANCE")

    def test_duplicate_odd_and_too_long_binary(self):
        self.ws.send_json({"type": "speech_start"})
        self.ws.send_bytes(b"\x00\x00")
        self.ws.send_bytes(b"\x00\x00")
        self.expect_error("AUDIO_DUPLICATE")
        self.ws.send_json({"type": "speech_start"})
        self.ws.send_bytes(b"\x00")
        self.expect_error("AUDIO_FORMAT_MISMATCH")
        self.ws.send_json({"type": "speech_start"})
        self.ws.send_bytes(b"\x00" * 480_002)
        self.expect_error("AUDIO_TOO_LONG")

    def test_new_speech_start_discards_previous_silently(self):
        self.ws.send_json({"type": "speech_start"})
        self.ws.send_bytes(b"\x00\x00" * 160)
        self.ws.send_json({"type": "speech_start"})
        self.ws.send_json({"type": "speech_end", "byte_length": 320})
        self.expect_error("INVALID_AUDIO")

    def ping_ok(self):
        self.ws.send_json({"type": "ping", "request_id": "sync"})
        self.assertEqual(self.ws.receive_json()["request_id"], "sync")

    def test_end_with_same_id_is_accepted(self):
        self.ws.send_json({"type": "speech_start", "client_utterance_id": "U1"})
        self.ws.send_bytes(b"\x00\x00" * 160)
        self.ws.send_json({"type": "speech_end", "byte_length": 320, "client_utterance_id": "U1"})
        # 검증을 통과했으므로 voice 유무만 문제가 된다(오디오 오류가 아니다).
        error = self.expect_error("VOICE_NOT_CONFIGURED")
        self.assertEqual(error["payload"]["client_utterance_id"], "U1")
        self.ping_ok()

    def test_late_end_with_other_id_is_ignored(self):
        self.ws.send_json({"type": "speech_start", "client_utterance_id": "U2"})
        self.ws.send_bytes(b"\x00\x00" * 160)
        self.ws.send_json({"type": "speech_end", "byte_length": 999, "client_utterance_id": "U1"})
        self.ping_ok()  # 오류 없이 무시되고 U2는 계속 열려 있다
        self.ws.send_json({"type": "speech_end", "byte_length": 320, "client_utterance_id": "U2"})
        self.expect_error("VOICE_NOT_CONFIGURED")
        self.ping_ok()

    def test_misfire_discards_matching_utterance_only(self):
        self.ws.send_json({"type": "speech_start", "client_utterance_id": "U1"})
        self.ws.send_json({"type": "speech_misfire", "client_utterance_id": "U9"})
        self.ping_ok()  # 다른 ID는 무시
        self.ws.send_json({"type": "speech_misfire", "client_utterance_id": "U1"})
        self.ws.send_json({"type": "speech_end", "byte_length": 320, "client_utterance_id": "U1"})
        self.expect_error("NO_ACTIVE_UTTERANCE")

    def test_empty_audio_is_invalid_and_keeps_connection(self):
        self.ws.send_json({"type": "speech_start", "client_utterance_id": "U1"})
        self.ws.send_json({"type": "speech_end", "byte_length": 320, "client_utterance_id": "U1"})
        self.expect_error("INVALID_AUDIO")
        self.ping_ok()

    def test_error_carries_client_utterance_id(self):
        self.ws.send_json({"type": "speech_start", "client_utterance_id": "U7"})
        self.ws.send_bytes(b"\x00\x00" * 160)
        self.ws.send_json({"type": "speech_end", "byte_length": 640, "client_utterance_id": "U7"})
        self.assertEqual(
            self.expect_error("AUDIO_LENGTH_MISMATCH")["payload"]["client_utterance_id"], "U7"
        )
        self.ws.send_json({"type": "speech_start", "client_utterance_id": "U8"})
        self.ws.send_bytes(b"\x00")
        self.assertEqual(
            self.expect_error("AUDIO_FORMAT_MISMATCH")["payload"]["client_utterance_id"], "U8"
        )
        self.ws.send_bytes(b"\x00\x00")
        self.assertIsNone(self.expect_error("NO_ACTIVE_UTTERANCE")["payload"]["client_utterance_id"])


if __name__ == "__main__":
    unittest.main()
