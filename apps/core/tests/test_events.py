import unittest

from pydantic import ValidationError

from glance_core.api.events import (
    MAX_SPEECH_BYTES,
    CandidateResultPayload,
    SessionCreatedEvent,
    build_server_event,
    client_event_adapter,
)


class ClientCandidateEventTest(unittest.TestCase):
    def test_parses_candidate_events(self):
        start = client_event_adapter.validate_json('{"type":"candidate_start","client_utterance_id":"u1","held_turn_id":"t1"}')
        self.assertEqual((start.client_utterance_id, start.held_turn_id), ("u1", "t1"))
        start = client_event_adapter.validate_json('{"type":"candidate_start","client_utterance_id":"u1"}')
        self.assertIsNone(start.held_turn_id)
        end = client_event_adapter.validate_json('{"type":"candidate_end","client_utterance_id":"u1","byte_length":320}')
        self.assertEqual(end.byte_length, 320)
        cancel = client_event_adapter.validate_json('{"type":"candidate_cancel","client_utterance_id":"u1"}')
        self.assertEqual(cancel.type, "candidate_cancel")

    def test_rejects_invalid_candidate_events(self):
        for raw in (
            '{"type":"candidate_start"}',
            '{"type":"candidate_start","client_utterance_id":""}',
            '{"type":"candidate_start","client_utterance_id":"u1","held_turn_id":""}',
            '{"type":"candidate_start","client_utterance_id":"u1","extra":1}',
            '{"type":"candidate_end","client_utterance_id":"u1","byte_length":0}',
            f'{{"type":"candidate_end","client_utterance_id":"u1","byte_length":{MAX_SPEECH_BYTES + 1}}}',
            '{"type":"candidate_cancel"}',
        ):
            with self.subTest(raw=raw), self.assertRaises(ValidationError):
                client_event_adapter.validate_json(raw)


class ServerCandidateEventTest(unittest.TestCase):
    def test_candidate_result_envelope(self):
        event = build_server_event(
            "s1", 3, CandidateResultPayload(client_utterance_id="u1", held_turn_id="t1", result="ignore")
        )
        self.assertEqual(event["type"], "candidate_result")
        self.assertEqual(event["seq"], 3)
        self.assertEqual(
            event["payload"],
            {"client_utterance_id": "u1", "held_turn_id": "t1", "result": "ignore", "reason": None},
        )

    def test_candidate_result_with_reason_and_timings(self):
        payload = CandidateResultPayload(
            client_utterance_id="u1", result="error", reason="STT_TIMEOUT", timings={"stt_ms": 12.5}
        )
        event = build_server_event("s1", 0, payload)
        self.assertEqual(event["payload"]["reason"], "STT_TIMEOUT")
        self.assertEqual(event["payload"]["timings"], {"stt_ms": 12.5})

    def test_candidate_result_rejects_unknown_result(self):
        with self.assertRaises(ValidationError):
            CandidateResultPayload(client_utterance_id="u1", result="maybe")


class SessionCreatedTest(unittest.TestCase):
    def test_question_text_requires_nonblank_bounded_text_and_utterance(self):
        import json
        event = {"type": "question_text", "client_utterance_id": "u1", "text": "  질문  "}
        self.assertEqual(client_event_adapter.validate_json(json.dumps(event)).text, "질문")
        for changes in ({"text": " "}, {"text": "x" * 1001}, {"client_utterance_id": ""}, {"text": 1}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                client_event_adapter.validate_json(json.dumps({**event, **changes}))

    def test_default_wire_form_is_unchanged(self):
        self.assertEqual(
            SessionCreatedEvent(session_id="s1").to_wire(),
            {"type": "session.created", "session_id": "s1", "mode": "scaffold"},
        )

    def test_capabilities_when_set(self):
        wire = SessionCreatedEvent(session_id="s1", capabilities={"candidate_input": True}).to_wire()
        self.assertEqual(wire["capabilities"], {"candidate_input": True})


if __name__ == "__main__":
    unittest.main()
