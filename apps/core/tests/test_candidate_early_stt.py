"""후보 발화의 STT 미리 시작(candidate_draft): 재사용·폐기·재시도·무효화·기본 꺼짐을 확인한다.

기존 test_candidate_audio.py는 수정하지 않고 그 가짜 voice·RAG만 가져다 쓴다. 네트워크는 쓰지 않는다.
"""

import asyncio
import json
import os
import unittest
from unittest import mock

from fastapi.testclient import TestClient
from glance.v1 import common_pb2, vision_pb2
from test_candidate_audio import PCM, CandidateVoice, CandidateVoiceSync, FakeVision, ListRecorder, RecordingRag

from glance_core.main import app
from glance_core.orchestration.auto_commentary import AutoCommentary
from glance_core.orchestration.candidate_audio import (
    EARLY_STT_ENV_NAME,
    ENV_NAME,
    CandidateResolver,
    early_stt_enabled,
)
from glance_core.orchestration.sessions import CANDIDATE_INVALIDATED, CANDIDATE_MISMATCH, SessionStore
from glance_core.voice import TranscriptResult, VoiceError

RECOGNIZED = vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED
LOGGER = "glance_core.orchestration.candidate_audio"


class FailFirstVoice(CandidateVoice):
    """호출마다 받은 PCM 길이를 기록하고, first_error가 있으면 첫 호출만 그 예외로 실패한다."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.lengths: list[int] = []
        self.first_error: BaseException | None = None

    async def transcribe(self, audio):
        self.lengths.append(len(audio.data))
        self.stt_calls += 1
        self.stt_entered.set()
        await self.stt_gate.wait()
        if self.stt_calls == 1 and self.first_error is not None:
            raise self.first_error
        if isinstance(self.transcript, BaseException):
            raise self.transcript
        return TranscriptResult(text=self.transcript)


class EarlySttResolverTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = SessionStore().create()
        self.events: list[dict] = []
        self.voice = FailFirstVoice()
        self.rag = RecordingRag()
        self.recorder = ListRecorder()
        self.session.get_recorder = lambda: self.recorder

        async def send_event(event):
            self.events.append(event)

        async def send_binary(data):
            pass

        common = dict(
            send_event=send_event, send_binary=send_binary,
            get_voice=lambda: self.voice, get_rag=lambda: self.rag, get_recorder=lambda: self.recorder,
        )
        self.session.auto = AutoCommentary(self.session, **common)
        self.resolver = CandidateResolver(self.session, **common)

    # --- helpers ----------------------------------------------------------------

    def switch_artwork(self, artwork_id):
        ref = common_pb2.ArtworkRef(artwork_id=artwork_id)
        for _ in range(self.session.artwork.confirm_frames):
            change = self.session.artwork.observe(RECOGNIZED, ref)
        return change

    async def tick(self):
        for _ in range(5):
            await asyncio.sleep(0)

    def draft(self, cid="C1", held=None, pcm=PCM):
        self.session.start_candidate(cid, held)
        self.session.add_candidate_audio(cid, pcm)
        return self.resolver.start_draft(cid, len(pcm))

    async def end(self, cid="C1", length=len(PCM)):
        ended = self.session.end_candidate(cid)
        await self.resolver.resolve(cid, length, ended)

    def results(self):
        return [e["payload"] for e in self.events if e["type"] == "candidate_result"]

    def types(self):
        return [e["type"] for e in self.events]

    # --- 재사용 ------------------------------------------------------------------

    async def test_draft_reused_when_length_unchanged_calls_stt_once(self):
        self.assertTrue(self.draft())
        await self.tick()
        with self.assertLogs(LOGGER, "INFO") as logs:
            await self.end()
        self.assertEqual(self.voice.stt_calls, 1)
        self.assertEqual(self.voice.lengths, [len(PCM)])
        self.assertEqual(self.results()[0]["result"], "request")
        await asyncio.gather(self.session.turn_task)
        self.assertEqual(self.rag.questions, [self.voice.transcript])
        timings = self.results()[0]["timings"]
        self.assertEqual((timings["stt_drafts"], timings["stt_drafts_wasted"]), (1, 0))
        self.assertIn("stt_wait_ms", timings)
        self.assertIn("stt_drafts=1 stt_drafts_wasted=0", logs.output[-1])

    async def test_empty_draft_transcript_is_ignored(self):
        self.voice.transcript = " "
        self.assertTrue(self.draft())
        await self.end()
        self.assertEqual(self.voice.stt_calls, 1)
        self.assertEqual(self.results()[0]["result"], "ignore")
        self.assertEqual(self.types(), ["candidate_result"])

    async def test_end_waits_for_running_draft_without_second_stt(self):
        self.voice.stt_gate.clear()
        self.assertTrue(self.draft())
        await asyncio.wait_for(self.voice.stt_entered.wait(), 2)
        resolving = asyncio.create_task(self.end())
        await self.tick()
        self.assertFalse(resolving.done())
        self.voice.stt_gate.set()
        await resolving
        self.assertEqual(self.voice.stt_calls, 1)
        self.assertEqual(self.results()[0]["result"], "request")

    # --- 폐기·재시도 ----------------------------------------------------------------

    async def test_length_mismatch_discards_draft_and_retranscribes_full_audio(self):
        self.assertTrue(self.draft())
        await self.tick()
        extra = b"\x01\x00" * 80
        self.session.add_candidate_audio("C1", extra)
        with self.assertLogs("glance_core.orchestration", "INFO") as logs:
            await self.end(length=len(PCM) + len(extra))
        self.assertEqual(self.voice.lengths, [len(PCM), len(PCM) + len(extra)])
        self.assertEqual(self.results()[0]["result"], "request")
        timings = self.results()[0]["timings"]
        self.assertEqual((timings["stt_drafts"], timings["stt_drafts_wasted"]), (1, 1))
        self.assertTrue(any("candidate_draft_wasted" in line and "length_changed" in line for line in logs.output))

    async def test_failed_draft_is_retried_once_at_end(self):
        self.voice.first_error = VoiceError("RATE_LIMIT", "stt", "limit")
        self.assertTrue(self.draft())
        await self.tick()
        await self.end()
        self.assertEqual(self.voice.stt_calls, 2)
        self.assertEqual(self.results()[0]["result"], "request")
        self.assertEqual(self.results()[0]["timings"]["stt_drafts_wasted"], 1)

    async def test_retry_failure_is_reported_without_third_stt(self):
        self.voice.transcript = VoiceError("RATE_LIMIT", "stt", "limit")
        self.assertTrue(self.draft())
        await self.tick()
        await self.end()
        self.assertEqual(self.voice.stt_calls, 2)
        self.assertEqual((self.results()[0]["result"], self.results()[0]["reason"]), ("error", "RATE_LIMIT"))

    async def test_draft_timeout_is_per_call_and_retried_at_end(self):
        self.resolver._stt_timeout = 0.05
        self.voice.stt_gate.clear()
        self.assertTrue(self.draft())
        await asyncio.sleep(0.15)  # draft가 시간 초과로 끝난다.
        self.voice.stt_gate.set()
        await self.end()
        self.assertEqual(self.voice.stt_calls, 2)
        self.assertEqual(self.results()[0]["result"], "request")

    # --- 무효화 -------------------------------------------------------------------

    async def test_artwork_change_cancels_draft_before_end(self):
        self.voice.stt_gate.clear()
        self.assertTrue(self.draft())
        await asyncio.wait_for(self.voice.stt_entered.wait(), 2)
        task = self.session.candidate.draft.task
        self.switch_artwork("b")
        self.session.invalidate_stale_candidate()
        await self.tick()
        self.assertTrue(task.cancelled())
        self.assertIsNone(self.session.candidate)
        ended = self.session.end_candidate("C1")
        self.assertEqual(ended.code, CANDIDATE_MISMATCH)
        self.assertEqual(self.voice.stt_calls, 1)

    async def test_artwork_change_while_end_waits_discards_late_result(self):
        self.voice.stt_gate.clear()
        self.assertTrue(self.draft())
        await asyncio.wait_for(self.voice.stt_entered.wait(), 2)
        resolving = asyncio.create_task(self.end())
        await self.tick()
        self.switch_artwork("b")
        self.session.invalidate_stale_candidate()
        await resolving
        self.assertEqual(self.results()[0]["reason"], CANDIDATE_INVALIDATED)
        self.assertEqual(self.voice.stt_calls, 1)
        self.assertNotIn("turn_start", self.types())
        self.assertEqual(self.rag.questions, [])

    async def test_held_turn_replacement_cancels_draft(self):
        self.voice.tts_gate.clear()
        change = self.switch_artwork("a")
        await self.session.auto.on_observation(RECOGNIZED, change)
        held = self.session.turn_id
        self.voice.stt_gate.clear()
        self.assertTrue(self.draft("C1", held))
        await asyncio.wait_for(self.voice.stt_entered.wait(), 2)
        task = self.session.candidate.draft.task
        self.session.cancel_turn("barge_in")
        await self.tick()
        self.assertTrue(task.cancelled())
        self.assertIsNone(self.session.candidate)

    async def test_new_candidate_and_cancel_discard_previous_draft(self):
        self.voice.stt_gate.clear()
        self.assertTrue(self.draft("C1"))
        first = self.session.candidate.draft.task
        self.session.start_candidate("C2")
        await self.tick()
        self.assertTrue(first.cancelled())
        self.assertTrue(self.draft("C3"))
        second = self.session.candidate.draft.task
        self.session.cancel_candidate("C3")
        await self.tick()
        self.assertTrue(second.cancelled())

    async def test_cancel_candidate_while_pending_discards_draft_and_result(self):
        self.voice.stt_gate.clear()
        self.assertTrue(self.draft())
        await asyncio.wait_for(self.voice.stt_entered.wait(), 2)
        task = self.session.candidate.draft.task
        resolving = asyncio.create_task(self.end())
        await self.tick()
        self.session.cancel_candidate("C1")
        await resolving
        self.assertTrue(task.cancelled())
        self.assertEqual(self.results()[0]["reason"], CANDIDATE_INVALIDATED)
        self.assertNotIn("turn_start", self.types())

    async def test_disconnect_clears_candidates_and_draft(self):
        self.voice.stt_gate.clear()
        self.assertTrue(self.draft())
        task = self.session.candidate.draft.task
        self.session.clear_candidates("disconnect")
        await self.tick()
        self.assertTrue(task.cancelled())
        self.assertIsNone(self.session.candidate)

    # --- draft 자체의 거절 -----------------------------------------------------------

    async def test_invalid_drafts_are_ignored(self):
        self.session.start_candidate("C1")
        self.session.add_candidate_audio("C1", PCM)
        self.assertFalse(self.resolver.start_draft("C1", len(PCM) - 2))  # 누적 길이와 다름
        self.assertFalse(self.resolver.start_draft("other", len(PCM)))
        self.assertTrue(self.resolver.start_draft("C1", len(PCM)))
        await self.tick()
        self.session.start_candidate("C2")
        self.session.add_candidate_audio("C2", b"\x00" * 3)
        self.assertFalse(self.resolver.start_draft("C2", 3))  # PCM16 길이가 아님
        await self.tick()
        self.assertEqual(self.voice.stt_calls, 1)

    async def test_second_draft_replaces_previous_and_end_compares_latest(self):
        self.voice.stt_gate.clear()
        self.assertTrue(self.draft())
        await asyncio.wait_for(self.voice.stt_entered.wait(), 2)
        first = self.session.candidate.draft.task
        extra = b"\x01\x00" * 80
        self.session.add_candidate_audio("C1", extra)
        with self.assertLogs("glance_core.orchestration", "INFO") as logs:
            self.assertTrue(self.resolver.start_draft("C1", len(PCM) + len(extra)))
            await self.tick()
        self.assertTrue(first.cancelled())
        self.assertIsNot(self.session.candidate.draft.task, first)
        self.assertEqual(self.session.candidate.draft.byte_length, len(PCM) + len(extra))
        self.assertTrue(any("candidate_draft_wasted" in line and "replaced_by_new_draft" in line
                            for line in logs.output))
        self.voice.stt_gate.set()
        await self.end(length=len(PCM) + len(extra))  # 최신 draft와 같으므로 재사용한다.
        self.assertEqual(self.voice.lengths, [len(PCM), len(PCM) + len(extra)])
        self.assertEqual(self.results()[0]["result"], "request")
        timings = self.results()[0]["timings"]
        self.assertEqual((timings["stt_drafts"], timings["stt_drafts_wasted"]), (2, 1))

    async def test_end_length_matching_only_replaced_draft_retranscribes(self):
        self.assertTrue(self.draft())
        await self.tick()
        extra = b"\x01\x00" * 80
        self.session.add_candidate_audio("C1", extra)
        self.assertTrue(self.resolver.start_draft("C1", len(PCM) + len(extra)))
        await self.tick()
        more = b"\x02\x00" * 40
        self.session.add_candidate_audio("C1", more)
        await self.end(length=len(PCM) + len(extra) + len(more))  # 최신 draft와도 달라 전체로 다시 한다.
        self.assertEqual(self.voice.lengths, [len(PCM), len(PCM) + len(extra), len(PCM) + len(extra) + len(more)])
        timings = self.results()[0]["timings"]
        self.assertEqual((timings["stt_drafts"], timings["stt_drafts_wasted"]), (2, 2))

    async def test_without_draft_counts_are_zero(self):
        self.session.start_candidate("C1")
        self.session.add_candidate_audio("C1", PCM)
        with self.assertLogs(LOGGER, "INFO") as logs:
            await self.end()
        self.assertIn("stt_drafts=0 stt_drafts_wasted=0", logs.output[-1])
        self.assertIn("stt_wait_ms=", logs.output[-1])
        timings = self.results()[0]["timings"]
        self.assertEqual((timings["stt_drafts"], timings["stt_drafts_wasted"]), (0, 0))
        self.assertEqual(self.voice.stt_calls, 1)


class EarlySttEnvTest(unittest.TestCase):
    def test_off_by_default_and_switchable(self):
        with mock.patch.dict(os.environ):
            os.environ.pop(EARLY_STT_ENV_NAME, None)
            self.assertFalse(early_stt_enabled())
            for off in ("", "0", "false", "off", "garbage"):
                os.environ[EARLY_STT_ENV_NAME] = off
                self.assertFalse(early_stt_enabled(), off)
            for on in ("1", "true", " ON ", "Yes"):
                os.environ[EARLY_STT_ENV_NAME] = on
                self.assertTrue(early_stt_enabled(), on)


class EarlySttSocketTest(unittest.TestCase):
    """/ws/session: capability 알림, draft 처리, 기본 꺼짐일 때 draft 무시."""

    def open(self, early=None, candidate=None):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in (ENV_NAME, EARLY_STT_ENV_NAME, "ARTWORK_CONFIRM_FRAMES"):
            os.environ.pop(name, None)
        if early is not None:
            os.environ[EARLY_STT_ENV_NAME] = early
        if candidate is not None:
            os.environ[ENV_NAME] = candidate
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        self.voice = CandidateVoiceSync()
        app.state.voice = self.voice
        app.state.rag = RecordingRag()
        app.state.vision = FakeVision()
        context = client.websocket_connect("/ws/session")
        self.ws = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.created = self.ws.receive_json()

    def next_event(self):
        while True:
            message = self.ws.receive()
            if message.get("bytes") is None:
                return json.loads(message["text"])

    def send_candidate(self, draft: bool):
        self.ws.send_json({"type": "candidate_start", "client_utterance_id": "C1", "held_turn_id": None})
        self.ws.send_bytes(PCM)
        if draft:
            self.ws.send_json({"type": "candidate_draft", "client_utterance_id": "C1", "byte_length": len(PCM)})

    def test_capability_absent_by_default(self):
        self.open()
        self.assertEqual(self.created["capabilities"], {"text_input": True, "candidate_input": True, "client_metrics": True})

    def test_capability_advertised_when_on(self):
        self.open(early="1")
        self.assertEqual(self.created["capabilities"], {"text_input": True, "candidate_input": True, "early_stt": True, "client_metrics": True})

    def test_capability_not_advertised_when_candidate_input_off(self):
        self.open(early="1", candidate="0")
        self.assertEqual(self.created["capabilities"], {"text_input": True, "candidate_input": False, "client_metrics": True})
        self.ws.send_json({"type": "candidate_draft", "client_utterance_id": "C1", "byte_length": len(PCM)})
        self.assertEqual(self.ws.receive_json()["code"], "UNSUPPORTED_EVENT")

    def test_draft_starts_stt_before_end_and_is_reused(self):
        self.open(early="1")
        self.send_candidate(draft=True)
        self.assertTrue(self.voice.entered.wait(2))  # candidate_end 전에 STT가 시작됐다.
        self.ws.send_json({"type": "candidate_end", "client_utterance_id": "C1", "byte_length": len(PCM)})
        types = []
        while not types or types[-1] != "turn_end":
            types.append(self.next_event()["type"])
        self.assertEqual(types, ["candidate_result", "turn_start", "transcript", "turn_end"])
        self.assertEqual(self.voice.stt_calls, 1)

    def test_draft_is_ignored_when_off_and_stt_runs_once_at_end(self):
        self.open()
        self.send_candidate(draft=True)
        self.ws.send_json({"type": "ping", "request_id": "sync"})
        self.assertEqual(self.ws.receive_json()["request_id"], "sync")  # 오류 응답 없이 무시된다.
        self.assertEqual(self.voice.stt_calls, 0)
        self.ws.send_json({"type": "candidate_end", "client_utterance_id": "C1", "byte_length": len(PCM)})
        self.assertEqual(self.next_event()["type"], "candidate_result")
        self.assertEqual(self.voice.stt_calls, 1)

    def test_disconnect_cancels_running_draft(self):
        self.open(early="1")
        self.voice.hold = True
        self.send_candidate(draft=True)
        self.assertTrue(self.voice.entered.wait(2))
        self.ws.close()
        self.assertTrue(self.voice.cancelled.wait(2))


if __name__ == "__main__":
    unittest.main()
