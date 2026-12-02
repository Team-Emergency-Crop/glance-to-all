"""후보 발화(candidate_*) 처리: 빈 전사 ignore, 전사 있음 request, STT 오류, 폐기 규칙을 확인한다.

가짜 voice·RAG만 쓰며 네트워크는 쓰지 않는다. 판별 로직은 CandidateResolver를 직접 구동해 확인하고,
WebSocket 연결(capabilities, 이벤트 순서, 기능 끔)은 마지막 클래스에서 본다.
"""

import asyncio
import json
import os
import unittest
from unittest import mock

from fake_rag import FakeRag
from fastapi.testclient import TestClient
from glance.v1 import common_pb2, vision_pb2

from glance_core.clients.vision import VisionReply
from glance_core.main import app
from glance_core.orchestration.auto_commentary import AutoCommentary
from glance_core.orchestration.candidate_audio import (
    CANDIDATE_STT_TIMEOUT,
    CANDIDATE_STT_TIMEOUT_S,
    ENV_NAME,
    CandidateResolver,
    STT_TIMEOUT_ENV_NAME,
    candidate_input_enabled,
    candidate_stt_timeout,
)
from glance_core.orchestration.sessions import CANDIDATE_INVALIDATED, CANDIDATE_MISMATCH, CANDIDATE_TOO_LONG
from glance_core.orchestration.sessions import MAX_CANDIDATE_BYTES, SessionStore
from glance_core.voice import AudioFileResult, AudioPayload, TranscriptResult, VoiceError

RECOGNIZED = vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED
PCM = b"\x00\x00" * 160
LOGGER = "glance_core.orchestration.candidate_audio"


class CandidateVoice:
    """transcribe 호출을 세고, STT·TTS를 게이트로 붙잡아 진행 중 상태를 만들 수 있는 가짜 voice."""

    def __init__(self, transcript="이 작품은 누가 그렸나요?", *, block_tts=False, block_stt=False):
        self.transcript = transcript  # 문자열, 또는 던질 예외
        self.stt_calls = 0
        self.stt_entered = asyncio.Event()
        self.stt_gate = asyncio.Event()
        if not block_stt:
            self.stt_gate.set()
        self.tts_started = asyncio.Event()
        self.tts_gate = asyncio.Event()
        if not block_tts:
            self.tts_gate.set()

    async def transcribe(self, audio):
        self.stt_calls += 1
        self.stt_entered.set()
        await self.stt_gate.wait()
        if isinstance(self.transcript, BaseException):
            raise self.transcript
        return TranscriptResult(text=self.transcript)

    async def stream_synthesize(self, text):
        yield await self.synthesize(text)

    async def synthesize(self, text):
        self.tts_started.set()
        await self.tts_gate.wait()
        audio = AudioPayload(b"\x01\x00" * 240, 24000)
        return AudioFileResult(data=audio.to_wav(), sample_rate_hz=24000, channels=1, sample_count=240)


class RecordingRag(FakeRag):
    def __init__(self):
        super().__init__()
        self.questions: list[str] = []

    async def stream_answer(self, context, question, *, is_auto_commentary=False):
        self.questions.append(question)
        async for event in super().stream_answer(context, question, is_auto_commentary=is_auto_commentary):
            yield event


class ListRecorder:
    """턴 기록기 대역. record()된 TurnRecord를 모은다."""

    def __init__(self):
        self.records = []

    def record(self, record):
        self.records.append(record)


class CandidateResolverTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = SessionStore().create()
        self.events: list[dict] = []
        self.frames: list[bytes] = []
        self.voice = CandidateVoice()
        self.rag = RecordingRag()
        self.recorder = ListRecorder()
        self.session.get_recorder = lambda: self.recorder

        async def send_event(event):
            self.events.append(event)

        async def send_binary(data):
            self.frames.append(data)

        common = dict(
            send_event=send_event, send_binary=send_binary,
            get_voice=lambda: self.voice, get_rag=lambda: self.rag, get_recorder=lambda: self.recorder,
        )
        self.session.auto = AutoCommentary(self.session, **common)
        self.resolver = CandidateResolver(self.session, **common)

    # --- helpers ----------------------------------------------------------------

    def switch_artwork(self, artwork_id):
        """확정 프레임 수만큼 관측해 작품을 확정한다(context_version이 바뀐다)."""
        ref = common_pb2.ArtworkRef(artwork_id=artwork_id)
        for _ in range(self.session.artwork.confirm_frames):
            change = self.session.artwork.observe(RECOGNIZED, ref)
        return change

    async def commentary(self, artwork_id="a", *, settle=True):
        """작품을 확정해 자동해설 턴을 시작하고 turn_id를 돌려준다."""
        change = self.switch_artwork(artwork_id)
        await self.session.auto.on_observation(RECOGNIZED, change)
        if settle:
            await self.settle()
        return self.session.turn_id

    async def settle(self):
        task = self.session.turn_task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    def begin(self, cid, held=None, pcm=PCM):
        self.session.start_candidate(cid, held)
        self.session.add_candidate_audio(cid, pcm)

    async def resolve(self, cid, held=None, pcm=PCM, *, byte_length=None, start=True):
        if start:
            self.begin(cid, held, pcm)
        ended = self.session.end_candidate(cid)
        await self.resolver.resolve(cid, len(pcm) if byte_length is None else byte_length, ended)

    def types(self):
        return [e["type"] for e in self.events]

    def results(self):
        return [e["payload"] for e in self.events if e["type"] == "candidate_result"]

    # --- ignore -----------------------------------------------------------------

    async def test_empty_transcript_is_ignored_without_side_effects(self):
        for transcript in ("", "  \n\t "):
            with self.subTest(transcript=transcript):
                self.events.clear()
                self.voice.transcript = transcript
                held = await self.commentary("a", settle=True) if self.session.turn_id is None else self.session.turn_id
                self.events.clear()
                done_before = set(self.session.auto_done)
                auto_turn_before = self.session.auto_turn_id
                history_before = len(self.session.history.snapshot())
                records_before = len(self.recorder.records)
                with self.assertLogs(LOGGER, "INFO") as logs:
                    await self.resolve(f"C-{len(transcript)}", held)
                self.assertEqual(self.types(), ["candidate_result"])
                payload = self.results()[0]
                self.assertEqual(payload["result"], "ignore")
                self.assertEqual(payload["held_turn_id"], held)
                self.assertEqual(payload["client_utterance_id"], f"C-{len(transcript)}")
                self.assertIn("stt_ms", payload["timings"])
                # 이력·해설 완료 처리·턴 기록·현재 턴 모두 그대로다.
                self.assertEqual(len(self.session.history.snapshot()), history_before)
                self.assertEqual(self.session.auto_done, done_before)
                self.assertEqual(self.session.auto_turn_id, auto_turn_before)
                self.assertEqual(self.session.turn_id, held)
                self.assertEqual(len(self.recorder.records), records_before)
                self.assertIsNone(self.session.pending_decision)
                self.assertEqual(len(logs.output), 1)
                self.assertIn("decision=ignore", logs.output[0])
                self.assertIn(f"audio_bytes={len(PCM)}", logs.output[0])
                self.assertIn("error=-", logs.output[0])

    # --- request ----------------------------------------------------------------

    async def test_request_after_playback_error_does_not_mark_artwork_done(self):
        held = await self.commentary("a")
        self.assertTrue(self.session.auto.on_playback_abort(held, "error", "playback_error"))
        await self.resolve("C1", held)
        self.assertEqual(self.results()[0]["result"], "request")
        self.assertEqual(self.session.auto_done, set())

    async def test_text_cancels_held_turn_and_starts_user_turn_with_one_stt(self):
        self.voice.tts_gate.clear()  # 보류 중인 해설을 TTS에서 멈춰 둔다.
        held = await self.commentary("a", settle=False)
        await asyncio.wait_for(self.voice.tts_started.wait(), 2)
        held_task = self.session.turn_task
        self.events.clear()
        with self.assertLogs(LOGGER, "INFO") as logs:
            await self.resolve("C1", held)
        self.voice.tts_gate.set()
        await self.settle()

        self.assertEqual(self.voice.stt_calls, 1)
        # 같은 전사로 RAG를 한 번만 부른다(앞의 질문은 자동해설의 고정 질문이다).
        self.assertEqual(self.rag.questions[1:], ["이 작품은 누가 그렸나요?"])
        self.assertEqual(
            self.types(), ["candidate_result", "turn_cancel", "turn_start", "transcript", "turn_end"]
        )
        result, cancel, start, transcript, end = (e["payload"] for e in self.events)
        self.assertEqual((result["result"], result["held_turn_id"]), ("request", held))
        self.assertEqual(cancel, {"turn_id": held, "reason": "barge_in"})
        self.assertEqual(start["trigger"], "user_speech")
        self.assertEqual(start["client_utterance_id"], "C1")
        self.assertEqual(start["artwork_id"], "a")
        self.assertNotEqual(start["turn_id"], held)
        self.assertEqual(transcript["text"], "이 작품은 누가 그렸나요?")
        self.assertIn("stt_ms", transcript["timings"])  # 후보의 STT 시간이 턴 timings에도 남는다.
        self.assertGreater(end["total_chunks"], 0)
        self.assertTrue(held_task.cancelled() or held_task.done())
        # 해설은 barge-in으로 완료 처리되고, 대화 이력에는 새 질문·답변이 남는다.
        self.assertEqual(self.session.auto_done, {"a"})
        # (취소된 해설이 이미 남긴 고정 질문 뒤에) 후보의 전사가 사용자 질문으로, 답변이 이어서 남는다.
        tail = self.session.history.snapshot()[-2:]
        self.assertEqual(
            [(m.role, m.text == "이 작품은 누가 그렸나요?") for m in tail[:1]],
            [(common_pb2.DIALOGUE_ROLE_USER, True)],
        )
        self.assertEqual(tail[1].role, common_pb2.DIALOGUE_ROLE_ASSISTANT)
        # 턴 기록: 보류한 해설은 barge_in 취소, 새 턴은 같은 전사로 완료.
        by_turn = {r.turn_id: r for r in self.recorder.records}
        self.assertEqual((by_turn[held].status, by_turn[held].reason), ("cancelled", "barge_in"))
        new = by_turn[start["turn_id"]]
        self.assertEqual((new.status, new.trigger, new.question), ("completed", "user_speech", transcript["text"]))
        # 로그 1줄: decision=request, stt_ms, audio_bytes
        self.assertEqual(len(logs.output), 1)
        self.assertIn("decision=request", logs.output[0])
        self.assertIn("stt_ms=", logs.output[0])
        self.assertIn(f"audio_bytes={len(PCM)}", logs.output[0])

    async def test_request_after_held_turn_already_finished_starts_new_turn(self):
        held = await self.commentary("a", settle=True)  # 해설이 turn_end까지 끝났다(playback_end는 아직).
        self.assertFalse(self.session.turn_active)
        self.events.clear()
        await self.resolve("C1", held)
        await self.settle()

        self.assertEqual(self.types(), ["candidate_result", "turn_start", "transcript", "turn_end"])  # 취소할 턴이 없다.
        self.assertEqual(self.results()[0]["result"], "request")
        self.assertEqual(self.voice.stt_calls, 1)
        self.assertEqual(self.session.auto_done, {"a"})
        self.assertNotEqual(self.session.turn_id, held)

    async def test_request_without_held_turn(self):
        await self.resolve("C1", None)
        await self.settle()
        self.assertEqual(self.types(), ["candidate_result", "turn_start", "transcript", "turn_end"])
        self.assertIsNone(self.events[1]["payload"]["artwork_id"])

    # --- error ------------------------------------------------------------------

    async def test_stt_failure_reports_code_and_keeps_held_turn(self):
        self.voice.tts_gate.clear()
        held = await self.commentary("a", settle=False)
        await asyncio.wait_for(self.voice.tts_started.wait(), 2)
        held_task = self.session.turn_task
        cases = (
            (VoiceError("RATE_LIMIT", "stt", "한도", retryable=True), "RATE_LIMIT"),
            (RuntimeError("provider secret"), "INTERNAL_ERROR"),
        )
        for failure, code in cases:
            with self.subTest(code=code):
                self.events.clear()
                self.voice.transcript = failure
                with self.assertLogs(LOGGER, "INFO") as logs:
                    await self.resolve(f"C-{code}", held)
                self.assertEqual(self.types(), ["candidate_result"])
                payload = self.results()[0]
                self.assertEqual((payload["result"], payload["reason"]), ("error", code))
                self.assertNotIn("secret", json.dumps(self.events))
                self.assertTrue(any("decision=error" in line and f"error={code}" in line for line in logs.output))
                # 해설 턴은 그대로 둔다.
                self.assertEqual(self.session.turn_id, held)
                self.assertFalse(held_task.done())
                self.assertEqual(self.session.auto_done, set())
        self.voice.tts_gate.set()
        await self.settle()

    async def test_stt_timeout_reports_error_and_keeps_held_turn(self):
        self.assertEqual(CANDIDATE_STT_TIMEOUT_S, 2.0)
        self.resolver._stt_timeout = 0.05
        held = await self.commentary("a", settle=True)
        self.voice.stt_gate.clear()  # STT가 끝나지 않는다.
        self.events.clear()
        with self.assertLogs("glance_core.orchestration.candidate_audio", "WARNING") as logs:
            await self.resolve("C1", held)
        self.assertIn("timeout_s=0.05", logs.output[0])
        payload = self.results()[0]
        self.assertEqual((payload["result"], payload["reason"]), ("error", CANDIDATE_STT_TIMEOUT))
        self.assertEqual(self.types(), ["candidate_result"])
        self.assertEqual(self.session.turn_id, held)
        self.assertIsNone(self.session.pending_decision)

    async def test_audio_problems_reported_without_stt(self):
        held = await self.commentary("a", settle=True)
        self.events.clear()
        await self.resolve("C1", held, byte_length=len(PCM) + 2)  # 선언한 길이와 다르다.
        await self.resolve("C2", held, pcm=PCM + b"\x00")  # 홀수 길이 PCM
        self.begin("C3", held, b"")  # 오디오 없음
        await self.resolve("C3", held, pcm=b"", byte_length=len(PCM), start=False)
        self.assertEqual(
            [(r["client_utterance_id"], r["result"], r["reason"]) for r in self.results()],
            [
                ("C1", "error", "AUDIO_LENGTH_MISMATCH"),
                ("C2", "error", "AUDIO_FORMAT_MISMATCH"),
                ("C3", "error", "AUDIO_LENGTH_MISMATCH"),
            ],
        )
        self.assertEqual(self.voice.stt_calls, 0)

    async def test_too_long_candidate_reports_error(self):
        self.begin("C1", None, b"\x00\x00" * (MAX_CANDIDATE_BYTES // 2))
        self.assertEqual(self.session.add_candidate_audio("C1", b"\x00\x00").code, CANDIDATE_TOO_LONG)
        await self.resolve("C1", None, start=False, byte_length=MAX_CANDIDATE_BYTES)
        payload = self.results()[0]
        self.assertEqual((payload["result"], payload["reason"]), ("error", CANDIDATE_TOO_LONG))
        self.assertEqual(self.voice.stt_calls, 0)
        self.assertEqual(len(self.session.history.snapshot()), 0)

    async def test_voice_not_configured_reports_error(self):
        self.voice = None
        await self.resolve("C1", None)
        payload = self.results()[0]
        self.assertEqual((payload["result"], payload["reason"]), ("error", "VOICE_NOT_CONFIGURED"))

    # --- 폐기·교체 ---------------------------------------------------------------

    async def test_artwork_change_before_end_discards_candidate(self):
        held = await self.commentary("a", settle=True)
        self.begin("C1", held)
        self.switch_artwork("b")
        self.events.clear()
        await self.resolve("C1", held, start=False)
        payload = self.results()[0]
        self.assertEqual((payload["result"], payload["reason"]), ("error", CANDIDATE_INVALIDATED))
        self.assertEqual(self.voice.stt_calls, 0)

    async def test_frame_handler_invalidation_clears_active_candidate(self):
        await self.commentary("a", settle=True)
        self.begin("C1", None)
        self.switch_artwork("b")
        self.assertTrue(self.session.invalidate_stale_candidate())  # /frames가 작품 전환 때 호출한다.
        self.assertIsNone(self.session.candidate)

    async def test_artwork_change_during_stt_discards_result(self):
        self.voice.stt_gate.clear()
        held = await self.commentary("a", settle=True)
        self.events.clear()
        task = asyncio.create_task(self.resolve("C1", held))
        await asyncio.wait_for(self.voice.stt_entered.wait(), 2)
        self.switch_artwork("b")
        self.session.invalidate_stale_candidate()
        self.voice.stt_gate.set()
        await task
        self.assertEqual(self.types(), ["candidate_result"])
        self.assertEqual(self.results()[0]["reason"], CANDIDATE_INVALIDATED)
        self.assertEqual(self.results()[0]["result"], "error")
        self.assertEqual(self.session.turn_id, held)  # 새 턴도, 취소도 없다.
        self.assertEqual(self.session.auto_done, set())

    async def test_held_turn_replaced_during_stt_discards_result(self):
        self.voice.stt_gate.clear()
        held = await self.commentary("a", settle=True)
        self.events.clear()
        task = asyncio.create_task(self.resolve("C1", held))
        await asyncio.wait_for(self.voice.stt_entered.wait(), 2)
        self.session.cancel_turn("barge_in")  # 보류하던 턴이 다른 경로로 사라졌다.
        self.voice.stt_gate.set()
        await task
        self.assertEqual(self.types(), ["candidate_result"])
        self.assertEqual(self.results()[0]["reason"], CANDIDATE_INVALIDATED)
        self.assertIsNone(self.session.turn_id)

    async def test_new_candidate_replaces_previous_before_end(self):
        held = await self.commentary("a", settle=True)
        self.events.clear()
        self.begin("C1", held)
        self.begin("C2", held)  # 최신 후보로 교체
        await self.resolve("C1", held, start=False)  # 교체된 후보의 늦은 end
        self.assertEqual(self.results()[0]["reason"], CANDIDATE_MISMATCH)
        self.assertEqual(self.voice.stt_calls, 0)
        await self.resolve("C2", held, start=False)
        self.assertEqual(self.results()[1]["result"], "request")
        self.assertEqual(self.voice.stt_calls, 1)
        await self.settle()

    async def test_new_candidate_during_stt_supersedes_in_flight_result(self):
        self.voice.stt_gate.clear()
        held = await self.commentary("a", settle=True)
        self.events.clear()
        task = asyncio.create_task(self.resolve("C1", held))
        await asyncio.wait_for(self.voice.stt_entered.wait(), 2)
        self.session.start_candidate("C2", held)
        self.voice.stt_gate.set()
        await task
        self.assertEqual(self.types(), ["candidate_result"])
        self.assertEqual((self.results()[0]["client_utterance_id"], self.results()[0]["reason"]),
                         ("C1", CANDIDATE_INVALIDATED))
        self.assertEqual(self.session.turn_id, held)
        self.assertEqual(self.session.candidate.client_utterance_id, "C2")

    async def test_cancel_discards_candidate_even_while_resolving(self):
        held = await self.commentary("a", settle=True)
        self.begin("C1", held)
        self.assertTrue(self.session.cancel_candidate("C1").ok)
        self.events.clear()
        await self.resolve("C1", held, start=False)
        self.assertEqual(self.results()[0]["reason"], CANDIDATE_MISMATCH)

        self.voice.stt_gate.clear()
        task = asyncio.create_task(self.resolve("C2", held))
        await asyncio.wait_for(self.voice.stt_entered.wait(), 2)
        self.assertTrue(self.session.cancel_candidate("C2").ok)
        self.voice.stt_gate.set()
        await task
        self.assertEqual(self.results()[1]["reason"], CANDIDATE_INVALIDATED)
        self.assertEqual(self.session.turn_id, held)


class CandidateEnvTest(unittest.TestCase):
    def test_enabled_by_default_and_switchable(self):
        with mock.patch.dict(os.environ):
            os.environ.pop(ENV_NAME, None)
            self.assertTrue(candidate_input_enabled())
            for off in ("0", "false", "OFF", " no "):
                os.environ[ENV_NAME] = off
                self.assertFalse(candidate_input_enabled(), off)
            for on in ("1", "true", ""):
                os.environ[ENV_NAME] = on
                self.assertTrue(candidate_input_enabled(), on)


class CandidateSttTimeoutEnvTest(unittest.TestCase):
    def test_default_when_unset(self):
        with mock.patch.dict(os.environ):
            os.environ.pop(STT_TIMEOUT_ENV_NAME, None)
            with self.assertNoLogs("glance_core.orchestration.candidate_audio", "WARNING"):
                self.assertEqual(candidate_stt_timeout(), 2.0)

    def test_valid_value(self):
        with mock.patch.dict(os.environ, {STT_TIMEOUT_ENV_NAME: "3.5"}):
            self.assertEqual(candidate_stt_timeout(), 3.5)

    def test_invalid_values_fall_back_with_warning(self):
        for raw in ("abc", "", "0", "-1"):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {STT_TIMEOUT_ENV_NAME: raw}):
                with self.assertLogs("glance_core.orchestration.candidate_audio", "WARNING") as logs:
                    self.assertEqual(candidate_stt_timeout(), 2.0)
                self.assertEqual(len(logs.records), 1)


class FakeVision:
    def __init__(self):
        self.queue = []

    async def recognize(self, session_id, request_id, frame_seq, image):
        return VisionReply(self.queue.pop(0))

    async def close(self):
        pass


class CandidateSocketTest(unittest.TestCase):
    """/ws/session에서 capabilities, 이벤트 순서, 오디오 경로, 기능 끔을 확인한다."""

    def open(self, env=None):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(ENV_NAME, None)
        os.environ.pop("ARTWORK_CONFIRM_FRAMES", None)
        if env is not None:
            os.environ[ENV_NAME] = env
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        self.client = client
        self.voice = CandidateVoiceSync()
        app.state.voice = self.voice
        app.state.rag = RecordingRag()
        self.vision = FakeVision()
        app.state.vision = self.vision
        context = client.websocket_connect("/ws/session")
        self.ws = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.created = self.ws.receive_json()
        self.session_id = self.created["session_id"]
        self.session = app.state.sessions.get(self.session_id)
        self.seq = 0

    def next_event(self):
        while True:
            message = self.ws.receive()
            if message.get("bytes") is None:
                return json.loads(message["text"])

    def frame(self, artwork_id):
        response = vision_pb2.RecognizeFrameResponse(outcome=RECOGNIZED)
        response.selected_artwork.artwork_id = artwork_id
        self.vision.queue.append(response)
        reply = self.client.post(
            f"/api/sessions/{self.session_id}/frames", params={"frame_seq": self.seq},
            content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg"},
        )
        self.seq += 1
        self.assertEqual(reply.status_code, 200)

    def ping_ok(self, request_id="sync"):
        self.ws.send_json({"type": "ping", "request_id": request_id})
        self.assertEqual(self.ws.receive_json()["request_id"], request_id)

    def test_capability_advertised_by_default(self):
        self.open()
        self.assertEqual(self.created["capabilities"], {"text_input": True, "candidate_input": True, "client_metrics": True})

    def test_capability_off_advertises_false_and_rejects_candidate_events(self):
        self.open("0")
        self.assertEqual(self.created["capabilities"], {"text_input": True, "candidate_input": False, "client_metrics": True})
        for message in (
            {"type": "candidate_start", "client_utterance_id": "C1", "held_turn_id": None},
            {"type": "candidate_end", "client_utterance_id": "C1", "byte_length": 320},
            {"type": "candidate_cancel", "client_utterance_id": "C1"},
        ):
            self.ws.send_json(message)
            self.assertEqual(self.ws.receive_json()["code"], "UNSUPPORTED_EVENT")
        self.assertIsNone(self.session.candidate)
        # 꺼진 상태에서 보낸 오디오는 후보로 쌓이지 않고 기존처럼 거절된다.
        self.ws.send_bytes(PCM)
        error = self.next_event()
        self.assertEqual(error["payload"]["code"], "NO_ACTIVE_UTTERANCE")
        self.assertEqual(self.voice.stt_calls, 0)

    def test_candidate_ignore_over_socket_sends_only_result(self):
        self.open()
        self.voice.transcript = "   "
        self.ws.send_json({"type": "candidate_start", "client_utterance_id": "C1", "held_turn_id": None})
        self.ws.send_bytes(PCM)
        self.ws.send_json({"type": "candidate_end", "client_utterance_id": "C1", "byte_length": len(PCM)})
        event = self.next_event()
        self.assertEqual(event["type"], "candidate_result")
        self.assertEqual(event["payload"]["result"], "ignore")
        self.assertEqual(event["payload"]["client_utterance_id"], "C1")
        self.ping_ok()  # 그 사이에 turn_start 등 다른 이벤트가 없었다.
        self.assertIsNone(self.session.turn_id)
        self.assertEqual(self.session.history.snapshot(), [])

    def test_candidate_request_over_socket_answers_with_one_stt(self):
        self.open()
        self.frame("a")
        start = self.next_event()
        self.assertEqual((start["type"], start["payload"]["trigger"]), ("turn_start", "auto_commentary"))
        held = start["payload"]["turn_id"]
        self.assertEqual(self.next_event()["type"], "turn_end")  # 전송은 끝났고 재생 중이라고 가정한다.

        self.ws.send_json({"type": "candidate_start", "client_utterance_id": "C1", "held_turn_id": held})
        self.ws.send_bytes(PCM[:100])
        self.ws.send_bytes(PCM[100:])  # 여러 조각으로 나눠 보내도 누적된다.
        self.ws.send_json({"type": "candidate_end", "client_utterance_id": "C1", "byte_length": len(PCM)})
        types = []
        while not types or types[-1] != "turn_end":
            event = self.next_event()
            types.append(event["type"])
            if event["type"] == "turn_start":
                self.assertEqual(event["payload"]["client_utterance_id"], "C1")
                self.assertNotEqual(event["payload"]["turn_id"], held)
        # 보류한 해설은 이미 turn_end까지 보내서 취소할 진행 중 턴이 없다(진행 중 취소는 CandidateResolverTest).
        self.assertEqual(types, ["candidate_result", "turn_start", "transcript", "turn_end"])
        self.assertEqual(self.voice.stt_calls, 1)
        self.assertEqual(app.state.rag.questions[1:], [self.voice.transcript])
        self.assertEqual(self.session.auto_done, {"a"})

    def test_artwork_change_over_frames_discards_candidate(self):
        self.open()
        self.ws.send_json({"type": "candidate_start", "client_utterance_id": "C1", "held_turn_id": None})
        self.ws.send_bytes(PCM)
        self.frame("a")  # 작품이 확정되면 자동해설이 시작된다.
        self.assertEqual(self.next_event()["type"], "turn_start")
        self.assertEqual(self.next_event()["type"], "turn_end")
        self.assertIsNone(self.session.candidate)
        self.ws.send_json({"type": "candidate_end", "client_utterance_id": "C1", "byte_length": len(PCM)})
        event = self.next_event()
        self.assertEqual((event["payload"]["result"], event["payload"]["reason"]), ("error", CANDIDATE_MISMATCH))
        self.assertEqual(self.voice.stt_calls, 0)

    def test_disconnect_during_stt_cancels_resolution(self):
        self.open()
        self.voice.hold = True
        self.ws.send_json({"type": "candidate_start", "client_utterance_id": "C1", "held_turn_id": None})
        self.ws.send_bytes(PCM)
        self.ws.send_json({"type": "candidate_end", "client_utterance_id": "C1", "byte_length": len(PCM)})
        self.assertTrue(self.voice.entered.wait(2))
        self.ws.close()
        self.assertTrue(self.voice.cancelled.wait(2))


class CandidateVoiceSync:
    """TestClient의 서버 이벤트 루프 안에서 도는 가짜 voice(스레드 이벤트로 테스트 스레드와 동기화한다)."""

    def __init__(self):
        import threading

        self.transcript = "이 작품은 누가 그렸나요?"
        self.stt_calls = 0
        self.hold = False
        self.entered = threading.Event()
        self.cancelled = threading.Event()

    async def transcribe(self, audio):
        self.stt_calls += 1
        self.entered.set()
        if self.hold:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
        return TranscriptResult(text=self.transcript)

    async def stream_synthesize(self, text):
        yield await self.synthesize(text)

    async def synthesize(self, text):
        audio = AudioPayload(b"\x01\x00" * 240, 24000)
        return AudioFileResult(data=audio.to_wav(), sample_rate_hz=24000, channels=1, sample_count=240)


if __name__ == "__main__":
    unittest.main()
