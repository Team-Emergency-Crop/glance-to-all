"""가짜 voice를 app.state.voice에 넣어 /ws/session의 음성 턴 연동을 확인한다. 네트워크는 쓰지 않는다."""

import asyncio
import json
import struct
import threading
import unittest
from contextlib import ExitStack
from unittest.mock import Mock

from fake_rag import FakeRag
from fastapi.testclient import TestClient
from glance.v1 import common_pb2

from glance_core.main import app
from glance_core.voice import AudioFileResult, AudioPayload, TranscriptResult

PCM = b"\x00\x00" * 160


class FakeVoice:
    async def stream_synthesize(self, text):
        yield await self.synthesize(text)

    def __init__(self, block_synthesis=False):
        self.transcriptions = 0
        self.synthesized = []
        self.block_synthesis = block_synthesis
        self.synthesis_started = threading.Event()
        self.synthesis_cancelled = threading.Event()

    async def transcribe(self, audio):
        self.transcriptions += 1
        return TranscriptResult(text="이 유물은 무엇인가요?")

    async def synthesize(self, text):
        self.synthesized.append(text)
        self.synthesis_started.set()
        if self.block_synthesis:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                self.synthesis_cancelled.set()
                raise
        audio = AudioPayload(b"\x01\x00" * 240, 24000)
        return AudioFileResult(data=audio.to_wav(), sample_rate_hz=24000, channels=1, sample_count=240)


class VoiceSocketTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.client = self.stack.enter_context(TestClient(app))

    def connect(self, voice):
        app.state.rag = FakeRag()  # 운영 lifespan은 실제 RAG만 연다. 테스트는 가짜를 직접 주입한다.
        app.state.voice = voice  # lifespan이 만든 값(키가 있으면 실제 클라이언트)을 덮어쓴다
        ws = self.stack.enter_context(self.client.websocket_connect("/ws/session"))
        self.assertEqual(ws.receive_json()["type"], "session.created")
        return ws

    @staticmethod
    def speak(ws, utterance_id):
        ws.send_json({"type": "speech_start", "client_utterance_id": utterance_id})
        ws.send_bytes(PCM)
        ws.send_json({"type": "speech_end", "byte_length": len(PCM), "client_utterance_id": utterance_id})

    @staticmethod
    def receive(ws):
        message = ws.receive()
        if message.get("bytes") is not None:
            return "binary", message["bytes"]
        return "event", json.loads(message["text"])

    def test_round_trip_event_order_and_binary_frames(self):
        ws = self.connect(FakeVoice())
        self.speak(ws, "U1")
        received = []
        while not received or received[-1][0] != "event" or received[-1][1]["type"] != "turn_end":
            received.append(self.receive(ws))

        events = [data for kind, data in received if kind == "event"]
        frames = [data for kind, data in received if kind == "binary"]
        self.assertEqual([e["type"] for e in events], ["turn_start", "transcript", "turn_end"])
        self.assertEqual([e["seq"] for e in events], [0, 1, 2])
        self.assertEqual(received[0][1]["type"], "turn_start")
        self.assertEqual(received[1][1]["type"], "transcript")
        self.assertTrue(all(kind == "binary" for kind, _ in received[2:-1]))
        turn_id = events[0]["payload"]["turn_id"]
        self.assertEqual(events[0]["payload"]["client_utterance_id"], "U1")
        self.assertIn("stt_ms", events[1]["payload"].pop("timings"))
        self.assertEqual(events[1]["payload"], {"turn_id": turn_id, "text": "이 유물은 무엇인가요?"})
        self.assertGreater(len(frames), 0)
        self.assertIn("tts_ms", events[2]["payload"].pop("timings"))
        self.assertEqual(events[2]["payload"], {"turn_id": turn_id, "total_chunks": len(frames)})
        for chunk_seq, frame in enumerate(frames):
            (length,) = struct.unpack(">I", frame[:4])
            header = json.loads(frame[4 : 4 + length])
            self.assertEqual(header["turn_id"], turn_id)
            self.assertEqual(header["chunk_seq"], chunk_seq)
            self.assertGreaterEqual(header["timings"]["server_first_audio_ms"], 0)
            self.assertEqual(frame[4 + length : 8 + length], b"RIFF")

    def test_new_speech_start_during_turn_sends_barge_in(self):
        voice = FakeVoice(block_synthesis=True)
        ws = self.connect(voice)
        self.speak(ws, "U1")
        turn_start = self.receive(ws)[1]
        self.assertEqual(turn_start["type"], "turn_start")
        self.assertEqual(self.receive(ws)[1]["type"], "transcript")
        self.assertTrue(voice.synthesis_started.wait(2))

        ws.send_json({"type": "speech_start", "client_utterance_id": "U2"})
        cancel = self.receive(ws)[1]
        self.assertEqual(cancel["type"], "turn_cancel")
        self.assertEqual(
            cancel["payload"], {"turn_id": turn_start["payload"]["turn_id"], "reason": "barge_in"}
        )
        new_start = self.receive(ws)[1]
        self.assertEqual(new_start["type"], "turn_start")
        self.assertNotEqual(new_start["payload"]["turn_id"], turn_start["payload"]["turn_id"])
        self.assertTrue(voice.synthesis_cancelled.wait(2))

    def test_misfire_cancels_turn_started_from_that_utterance(self):
        voice = FakeVoice(block_synthesis=True)
        ws = self.connect(voice)
        self.speak(ws, "U1")
        turn_start = self.receive(ws)[1]
        self.assertTrue(voice.synthesis_started.wait(2))
        ws.send_json({"type": "speech_misfire", "client_utterance_id": "U1"})
        self.assertTrue(voice.synthesis_cancelled.wait(2))
        while True:  # 취소 전에 이미 보낸 transcript가 있을 수 있다
            event = self.receive(ws)[1]
            if event["type"] == "turn_cancel":
                break
        self.assertEqual(
            event["payload"], {"turn_id": turn_start["payload"]["turn_id"], "reason": "misfire"}
        )

    def test_without_voice_reports_not_configured_and_starts_no_turn(self):
        ws = self.connect(None)
        self.speak(ws, "U1")
        turn_start = self.receive(ws)[1]
        event = self.receive(ws)[1]
        self.assertEqual(event["type"], "error")
        self.assertEqual(event["payload"]["code"], "VOICE_NOT_CONFIGURED")
        self.assertEqual(event["payload"]["client_utterance_id"], "U1")
        self.assertEqual(event["payload"]["turn_id"], turn_start["payload"]["turn_id"])
        cancel = self.receive(ws)[1]
        self.assertEqual(
            cancel["payload"], {"turn_id": turn_start["payload"]["turn_id"], "reason": "input_error"}
        )
        ws.send_json({"type": "ping", "request_id": "after"})
        self.assertEqual(ws.receive_json()["request_id"], "after")

    def test_disconnect_cancels_running_turn(self):
        voice = FakeVoice(block_synthesis=True)
        ws = self.connect(voice)
        self.speak(ws, "U1")
        self.assertTrue(voice.synthesis_started.wait(2))
        ws.close()
        self.assertTrue(voice.synthesis_cancelled.wait(2))

    def test_health_reflects_voice(self):
        self.connect(FakeVoice())
        self.assertTrue(self.client.get("/api/health").json()["features"]["voice"])
        app.state.voice = None
        self.assertFalse(self.client.get("/api/health").json()["features"]["voice"])

    def test_client_text_uses_existing_turn_and_tts_without_server_stt(self):
        voice = FakeVoice()
        ws = self.connect(voice)
        ws.send_json({"type": "speech_start", "client_utterance_id": "U1"})
        start = ws.receive_json()
        ws.send_json({"type": "question_text", "client_utterance_id": "U1", "text": "  누가 만들었나요?  "})
        transcript = ws.receive_json()
        self.assertEqual(transcript["type"], "transcript")
        self.assertEqual(transcript["payload"]["text"], "누가 만들었나요?")
        frames = []
        while True:
            kind, message = self.receive(ws)
            if kind == "binary":
                frames.append(message)
            elif message["type"] == "turn_end":
                break
        self.assertEqual(voice.transcriptions, 0)
        self.assertTrue(frames)
        self.assertEqual(message["payload"]["turn_id"], start["payload"]["turn_id"])
        self.assertEqual(message["payload"]["total_chunks"], len(frames))
        self.assertNotIn("stt_ms", message["payload"]["timings"])
        self.assertIn("tts_first_chunk_ms", message["payload"]["timings"])

    def test_client_text_reaches_rag_with_the_recognized_session_context(self):
        voice = FakeVoice()
        ws = self.connect(voice)
        session = app.state.sessions.active()[0]
        session.artwork.current = common_pb2.ArtworkRef(artwork_id="S1")
        rag = app.state.rag
        rag.stream_answer = Mock(wraps=rag.stream_answer)
        ws.send_json({"type": "speech_start", "client_utterance_id": "U1"})
        start = ws.receive_json()
        ws.send_json({"type": "question_text", "client_utterance_id": "U1", "text": "누가 만들었나요?"})
        while True:
            kind, message = self.receive(ws)
            if kind == "event" and message["type"] == "turn_end":
                break
        rag.stream_answer.assert_called_once()
        context, question = rag.stream_answer.call_args.args
        self.assertEqual(question, "누가 만들었나요?")
        self.assertEqual(context.artwork.artwork_id, "S1")
        self.assertEqual(context.ref.turn_id, start["payload"]["turn_id"])
        self.assertEqual(voice.transcriptions, 0)
        self.assertEqual("".join(voice.synthesized).replace(" ", ""), "".join(rag.DELTAS).replace(" ", ""))

    def test_duplicate_and_old_text_do_not_cancel_current_turn(self):
        voice = FakeVoice(block_synthesis=True)
        ws = self.connect(voice)
        ws.send_json({"type": "speech_start", "client_utterance_id": "U1"})
        ws.receive_json()
        question = {"type": "question_text", "client_utterance_id": "U1", "text": "누가 만들었나요?"}
        ws.send_json(question)
        self.assertEqual(ws.receive_json()["type"], "transcript")
        self.assertTrue(voice.synthesis_started.wait(2))
        ws.send_json(question)
        ws.send_json({"type": "ping", "request_id": "duplicate"})
        self.assertEqual(ws.receive_json()["request_id"], "duplicate")
        self.assertFalse(voice.synthesis_cancelled.is_set())
        ws.send_json({"type": "speech_start", "client_utterance_id": "U2"})
        self.assertEqual(ws.receive_json()["type"], "turn_cancel")
        self.assertEqual(ws.receive_json()["type"], "turn_start")
        ws.send_json(question)
        ws.send_json({"type": "ping", "request_id": "old"})
        self.assertEqual(ws.receive_json()["request_id"], "old")

    def test_text_without_start_and_mixed_pcm_are_rejected(self):
        ws = self.connect(FakeVoice())
        question = {"type": "question_text", "client_utterance_id": "U1", "text": "질문"}
        ws.send_json(question)
        error = ws.receive_json()["payload"]
        self.assertEqual(error["code"], "NO_ACTIVE_UTTERANCE")
        self.assertEqual(error["client_utterance_id"], "U1")
        ws.send_json({"type": "speech_start", "client_utterance_id": "U1"})
        ws.receive_json()
        ws.send_bytes(PCM)
        ws.send_json(question)
        self.assertEqual(ws.receive_json()["payload"]["code"], "INPUT_MODE_MISMATCH")
        self.assertEqual(ws.receive_json()["type"], "turn_cancel")


if __name__ == "__main__":
    unittest.main()
