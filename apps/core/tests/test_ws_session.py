"""/ws/session의 ping, 발화 이벤트, binary PCM 검증을 확인한다."""

import unittest

from fastapi.testclient import TestClient

from glance_core.main import app


class SessionSocketTest(unittest.TestCase):
    def setUp(self):
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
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

    def test_valid_utterance_has_no_reply(self):
        self.ws.send_json({"type": "speech_start"})
        self.ws.send_bytes(b"\x00\x00" * 160)
        self.ws.send_json({"type": "speech_end", "byte_length": 320})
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
        self.expect_error("AUDIO_LENGTH_MISMATCH")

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
        self.expect_error("AUDIO_LENGTH_MISMATCH")


if __name__ == "__main__":
    unittest.main()
