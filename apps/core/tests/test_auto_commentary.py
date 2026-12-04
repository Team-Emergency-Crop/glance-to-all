"""작품 확정 자동해설 규칙을 확인한다. 가짜 voice·RAG만 쓰며 네트워크는 쓰지 않는다."""

import asyncio
import json
import os
import unittest
from unittest import mock

from fastapi.testclient import TestClient
from glance.v1 import common_pb2, vision_pb2

from glance_core.api.events import PLAYBACK_END_EVENT, PlaybackEndEvent
from glance_core.clients.vision import VisionReply
from glance_core.main import app
from glance_core.orchestration.artwork_state import (
    DEFAULT_CLEAR_FRAMES,
    DEFAULT_CONFIRM_FRAMES,
    ArtworkTracker,
    tracker_from_env,
)
from glance_core.orchestration.auto_commentary import MAX_AUTO_RETRIES, AutoCommentary
from fake_rag import FakeRag
from glance_core.orchestration.sessions import SessionStore
from glance_core.orchestration.voice_turn import (
    AUTO_COMMENTARY_QUESTION,
    UNKNOWN_ARTWORK_MESSAGE,
    playback_end_grace,
    run_transcribed_turn,
)
from glance_core.voice import AudioFileResult, AudioPayload, TranscriptResult, VoiceError

RECOGNIZED = vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED
UNCERTAIN = vision_pb2.RECOGNITION_OUTCOME_UNCERTAIN
UNKNOWN = vision_pb2.RECOGNITION_OUTCOME_UNKNOWN
NO_ARTWORK = vision_pb2.RECOGNITION_OUTCOME_NO_ARTWORK
PCM = b"\x00\x00" * 160


class FakeVoice:
    async def stream_synthesize(self, text):
        yield await self.synthesize(text)

    def __init__(self, fail_times=0, block=False):
        self.fail_times = fail_times
        self.gate = asyncio.Event() if block else None
        self.synthesized: list[str] = []

    async def transcribe(self, audio):
        return TranscriptResult(text="질문입니다.")

    async def synthesize(self, text):
        self.synthesized.append(text)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise VoiceError("TTS_FAILED", "tts", "합성 실패", retryable=True)
        if self.gate is not None:
            await self.gate.wait()
        audio = AudioPayload(b"\x01\x00" * 240, 24000)
        return AudioFileResult(data=audio.to_wav(), sample_rate_hz=24000, channels=1, sample_count=240)


class RecordingRag(FakeRag):
    def __init__(self):
        super().__init__()
        self.questions: list[str] = []
        self.auto_flags: list[bool] = []

    async def stream_answer(self, context, question, *, is_auto_commentary=False):
        self.questions.append(question)
        self.auto_flags.append(is_auto_commentary)
        async for event in super().stream_answer(context, question, is_auto_commentary=is_auto_commentary):
            yield event


class AutoCommentaryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = SessionStore().create()
        self.events: list[dict] = []
        self.frames: list[bytes] = []
        self.voice: FakeVoice | None = FakeVoice()
        self.rag = RecordingRag()

        async def send_event(event):
            self.events.append(event)

        async def send_binary(data):
            self.frames.append(data)

        self.send_event, self.send_binary = send_event, send_binary
        self.auto = AutoCommentary(
            self.session,
            send_event=send_event,
            send_binary=send_binary,
            get_voice=lambda: self.voice,
            get_rag=lambda: self.rag,
        )
        self.session.auto = self.auto

    async def see(self, outcome, artwork_id=None, title=None):
        """/frames 처리와 같은 순서로 관측 하나를 반영하고 시작된 턴이 끝나길 기다린다."""
        selected = None
        if artwork_id is not None:
            selected = common_pb2.ArtworkRef(artwork_id=artwork_id)
            if title is not None:
                selected.title = title
        change = self.session.artwork.observe(outcome, selected)
        await self.auto.on_observation(outcome, change)
        await self.settle()

    async def settle(self):
        task = self.session.turn_task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    def types(self):
        return [e["type"] for e in self.events]

    def of_type(self, event_type):
        return [e for e in self.events if e["type"] == event_type]

    async def clear(self):
        for _ in range(DEFAULT_CLEAR_FRAMES):
            await self.see(NO_ARTWORK)

    async def test_first_confirm_starts_auto_commentary(self):
        await self.see(RECOGNIZED, "a", "작품 A")
        self.assertEqual(self.types(), ["turn_start", "turn_end"])
        start, end = (e["payload"] for e in self.events)
        self.assertEqual(start["trigger"], "auto_commentary")
        self.assertEqual(start["artwork_id"], "a")
        self.assertIsNone(start["client_utterance_id"])
        self.assertEqual(end["turn_id"], start["turn_id"])
        self.assertEqual(end["total_chunks"], len(self.frames))
        self.assertGreater(len(self.frames), 0)
        self.assertEqual(self.rag.questions, [AUTO_COMMENTARY_QUESTION])
        self.assertEqual(self.rag.auto_flags, [True])
        # 서버 전송이 끝났어도 재생 완료 전에는 완료가 아니다.
        self.assertEqual(self.session.auto_done, set())

    async def test_playback_end_marks_done(self):
        await self.see(RECOGNIZED, "a")
        turn_id = self.of_type("turn_start")[0]["payload"]["turn_id"]
        self.auto.on_playback_end(turn_id)
        self.assertEqual(self.session.auto_done, {"a"})

    async def test_revisit_after_done_skips_commentary(self):
        await self.see(RECOGNIZED, "a")
        self.auto.on_playback_end(self.of_type("turn_start")[0]["payload"]["turn_id"])
        await self.clear()
        self.events.clear()
        await self.see(RECOGNIZED, "a")
        self.assertEqual(self.events, [])

    async def test_clear_after_clear_frames_and_no_artwork_send_no_events(self):
        await self.see(NO_ARTWORK)
        self.assertEqual(self.events, [])
        await self.see(RECOGNIZED, "a")
        self.events.clear()
        for _ in range(DEFAULT_CLEAR_FRAMES - 1):
            await self.see(NO_ARTWORK)
        self.assertEqual(self.events, [])
        await self.see(NO_ARTWORK)
        self.assertEqual(self.events, [])
        self.assertIsNone(self.session.artwork.current)

    async def test_switch_during_auto_cancels_previous_and_starts_new(self):
        self.voice = FakeVoice(block=True)
        await self.see_without_waiting("a")
        first = self.of_type("turn_start")[0]["payload"]["turn_id"]
        self.voice.gate.set()  # 새 작품의 해설은 막지 않는다.
        await self.see(RECOGNIZED, "b")
        self.assertEqual(
            self.types(),
            ["turn_start", "turn_cancel", "turn_start", "turn_end"],
        )
        cancel = self.of_type("turn_cancel")[0]["payload"]
        self.assertEqual(cancel, {"turn_id": first, "reason": "artwork_changed"})
        start = self.of_type("turn_start")[1]["payload"]
        self.assertEqual((start["trigger"], start["artwork_id"]), ("auto_commentary", "b"))
        self.assertEqual(self.session.auto_done, {"a"})
        # 취소된 이전 턴의 늦은 playback_end는 b를 완료로 만들지 않는다.
        self.auto.on_playback_end(first)
        self.assertEqual(self.session.auto_done, {"a"})

    async def see_without_waiting(self, artwork_id):
        selected = common_pb2.ArtworkRef(artwork_id=artwork_id)
        change = self.session.artwork.observe(RECOGNIZED, selected)
        await self.auto.on_observation(RECOGNIZED, change)
        while not self.voice.synthesized:
            await asyncio.sleep(0)

    async def test_switch_to_done_artwork_cancels_but_does_not_restart(self):
        await self.see(RECOGNIZED, "b")
        self.auto.on_playback_end(self.of_type("turn_start")[0]["payload"]["turn_id"])
        self.voice = FakeVoice(block=True)
        await self.see_without_waiting("a")
        self.events.clear()
        await self.see(RECOGNIZED, "b")
        self.assertEqual(self.types(), ["turn_cancel"])
        self.assertEqual(self.session.auto_done, {"a", "b"})

    async def test_late_or_foreign_playback_end_is_ignored(self):
        self.voice = FakeVoice(block=True)
        await self.see_without_waiting("a")
        turn_id = self.of_type("turn_start")[0]["payload"]["turn_id"]
        self.auto.on_playback_end("unknown-turn")
        self.auto.on_playback_end("")
        self.assertEqual(self.session.auto_done, set())
        # 사용자 발화로 턴이 교체된 뒤 도착한 이전 턴의 playback_end도 무시한다.
        self.session.start_turn("U1")
        self.auto.on_playback_end(turn_id)
        self.assertEqual(self.session.auto_done, set())

    async def test_playback_end_of_user_turn_is_ignored(self):
        user_turn = self.session.start_turn("U1")
        self.auto.on_playback_end(user_turn)
        self.assertEqual(self.session.auto_done, set())

    # --- 직전 답변 재생이 끝나기 전에는 자동해설을 시작하지 않는다 -------------------------------

    async def finish_user_answer(self):
        """사용자 질문에 답을 끝까지 보낸다. 재생 완료 신호는 아직 받지 않은 상태다."""
        turn_id = self.session.start_turn("U1")
        task = asyncio.create_task(run_transcribed_turn(
            self.session, turn_id, "질문입니다.", self.voice, self.rag, self.send_event, self.send_binary,
        ))
        self.session.set_turn_task(turn_id, task)
        await task
        self.assertFalse(self.session.turn_active)
        return turn_id

    async def let_resume_run(self):
        await asyncio.sleep(0.05)
        await self.settle()

    async def test_identification_notice_playback_defers_auto_commentary(self):
        self.rag.unidentified = True
        user_turn = await self.finish_user_answer()
        self.rag.unidentified = False
        self.assertEqual(self.voice.synthesized, [UNKNOWN_ARTWORK_MESSAGE])
        await self.see(RECOGNIZED, "a")
        self.assertEqual(self.auto_starts(), [])
        self.auto.on_playback_end(user_turn)
        await self.let_resume_run()
        self.assertEqual(self.auto_starts(), ["a"])

    async def test_identification_notice_is_not_repeated_by_unknown_frames(self):
        self.rag.unidentified = True
        user_turn = await self.finish_user_answer()
        self.auto.on_playback_end(user_turn)
        self.events.clear()
        await self.see(UNKNOWN)
        await self.see(UNCERTAIN)
        self.assertEqual(self.events, [])
        self.assertEqual(self.voice.synthesized, [UNKNOWN_ARTWORK_MESSAGE])
        # NO_ARTWORK를 본 뒤의 미확정 관측은 기존 규칙대로 다시 안내한다.
        await self.see(NO_ARTWORK)
        await self.see(UNKNOWN)
        self.assertEqual(self.voice.synthesized, [UNKNOWN_ARTWORK_MESSAGE] * 2)

    async def test_identification_notice_in_auto_turn_does_not_mark_artwork_done(self):
        self.rag.unidentified = True
        await self.see(RECOGNIZED, "a")
        self.assertEqual(self.types(), ["turn_start", "turn_end"])
        self.assertEqual(self.voice.synthesized, [UNKNOWN_ARTWORK_MESSAGE])
        self.auto.on_playback_end(self.of_type("turn_start")[0]["payload"]["turn_id"])
        self.assertEqual(self.session.auto_done, set())

    def auto_starts(self):
        return [e["payload"]["artwork_id"] for e in self.of_type("turn_start")
                if e["payload"]["trigger"] == "auto_commentary"]

    async def test_auto_commentary_waits_for_user_answer_playback_end(self):
        user_turn = await self.finish_user_answer()
        await self.see(RECOGNIZED, "b")
        self.assertEqual(self.auto_starts(), [])  # 재생 중일 수 있으니 시작하지 않는다.
        self.auto.on_playback_end(user_turn)
        await self.let_resume_run()
        self.assertEqual(self.auto_starts(), ["b"])

    async def test_auto_commentary_waits_for_user_answer_playback_abort(self):
        user_turn = await self.finish_user_answer()
        await self.see(RECOGNIZED, "b")
        self.assertEqual(self.auto_starts(), [])
        self.auto.on_playback_abort(user_turn, "stopped", "user_stop")
        await self.let_resume_run()
        self.assertEqual(self.auto_starts(), ["b"])

    async def test_playback_end_of_other_turn_does_not_release_wait(self):
        await self.finish_user_answer()
        await self.see(RECOGNIZED, "b")
        self.auto.on_playback_end("other-turn")
        await self.let_resume_run()
        self.assertEqual(self.auto_starts(), [])

    async def test_playback_end_timeout_releases_wait(self):
        with mock.patch.dict(os.environ, {"PLAYBACK_END_GRACE_SECONDS": "0.1"}):
            user_turn = await self.finish_user_answer()
        await self.see(RECOGNIZED, "b")
        self.assertEqual(self.auto_starts(), [])
        await asyncio.sleep(0.3)  # playback_end 없이 한계 시각이 지난다.
        await self.settle()
        self.assertEqual(self.auto_starts(), ["b"])
        self.assertNotEqual(self.session.playback_turn_id, user_turn)  # 새 자동해설 턴이 새 재생 대기를 만든다.

    async def test_playback_end_grace_env_is_validated(self):
        for raw, expected in (("2.5", 2.5), ("0", 10.0), ("-1", 10.0), ("abc", 10.0), ("nan", 10.0), ("", 10.0)):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"PLAYBACK_END_GRACE_SECONDS": raw}):
                self.assertEqual(playback_end_grace(), expected)
        with mock.patch.dict(os.environ):
            os.environ.pop("PLAYBACK_END_GRACE_SECONDS", None)
            self.assertEqual(playback_end_grace(), 10.0)

    async def test_new_user_question_is_not_blocked_by_pending_playback(self):
        await self.finish_user_answer()
        self.auto.on_user_speech_start()
        second = self.session.start_turn("U2")  # barge_in과 같은 경로: 이전 턴을 취소하고 새 턴을 연다.
        self.assertTrue(self.session.turn_active)
        self.assertIsNone(self.session.playback_turn_id)
        self.assertTrue(self.session.is_current(second))

    async def test_cancelled_turn_stops_waiting_for_its_playback(self):
        await self.finish_user_answer()
        self.session.cancel_turn("misfire")
        await self.see(RECOGNIZED, "b")
        self.assertEqual(self.auto_starts(), ["b"])

    async def test_artwork_change_still_cancels_unplayed_auto_turn_and_starts_next(self):
        await self.see(RECOGNIZED, "a")  # 전송은 끝났지만 playback_end는 아직 없다.
        await self.see(RECOGNIZED, "b")
        self.assertEqual(self.auto_starts(), ["a", "b"])
        self.assertEqual([e["payload"]["reason"] for e in self.of_type("turn_cancel")], ["artwork_changed"])

    async def test_deferred_artwork_is_dropped_if_it_changes_before_release(self):
        user_turn = await self.finish_user_answer()
        await self.see(RECOGNIZED, "b")
        await self.clear()  # 재생이 끝나기 전에 작품이 해제됐다.
        self.auto.on_playback_end(user_turn)
        await self.let_resume_run()
        self.assertEqual(self.auto_starts(), [])

    async def test_user_speech_during_auto_marks_done_and_blocks_restart(self):
        self.voice = FakeVoice(block=True)
        await self.see_without_waiting("a")
        self.auto.on_user_speech_start()
        self.assertEqual(self.session.auto_done, {"a"})
        self.session.start_turn("U1")
        await self.clear()
        self.events.clear()
        await self.see(RECOGNIZED, "a")
        self.assertEqual(self.events, [])

    async def test_playback_error_is_not_done_and_user_speech_does_not_mark_it(self):
        await self.see(RECOGNIZED, "a")
        turn_id = self.of_type("turn_start")[0]["payload"]["turn_id"]
        self.assertTrue(self.auto.on_playback_abort(turn_id, "error", "playback_error"))
        self.assertEqual(self.session.auto_done, set())
        self.assertEqual(self.session.auto_attempts["a"], 1)
        self.assertIsNone(self.session.auto_turn_id)
        # 이어지는 사용자 발화(후보 request도 같은 함수를 거친다)가 이 턴 때문에 제공 처리하지 않는다.
        self.auto.on_user_speech_start()
        self.assertEqual(self.session.auto_done, set())
        # 같은 작품이 다시 확정되면 오류 횟수 한도(MAX_AUTO_RETRIES) 안에서 한 번 다시 시도한다.
        self.session.start_turn("U1")
        self.session.cancel_turn("barge_in")
        await self.clear()
        self.events.clear()
        await self.see(RECOGNIZED, "a")
        self.assertEqual(self.types(), ["turn_start", "turn_end"])

    async def test_playback_errors_share_attempt_limit_with_generation_errors(self):
        await self.see(RECOGNIZED, "a")
        self.auto.on_playback_abort(self.of_type("turn_start")[0]["payload"]["turn_id"], "error", "x")
        await self.clear()
        await self.see(RECOGNIZED, "a")
        self.auto.on_playback_abort(self.of_type("turn_start")[1]["payload"]["turn_id"], "error", "x")
        self.assertEqual(self.session.auto_attempts["a"], MAX_AUTO_RETRIES + 1)
        await self.clear()
        self.events.clear()
        await self.see(RECOGNIZED, "a")
        self.assertEqual(self.events, [])
        self.assertEqual(self.session.auto_done, set())

    async def test_playback_error_while_generating_cleans_up_turn_without_done(self):
        self.voice = FakeVoice(block=True)
        await self.see_without_waiting("a")
        turn_id = self.of_type("turn_start")[0]["payload"]["turn_id"]
        task = self.session.turn_task
        self.assertTrue(self.auto.on_playback_abort(turn_id, "error", "playback_error"))
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(task.cancelled())
        self.assertIsNone(self.session.turn_id)
        self.assertEqual(self.session.auto_done, set())
        self.assertEqual(self.session.auto_attempts["a"], 1)

    async def test_playback_stopped_marks_done_like_playback_end(self):
        await self.see(RECOGNIZED, "a")
        turn_id = self.of_type("turn_start")[0]["payload"]["turn_id"]
        self.assertTrue(self.auto.on_playback_abort(turn_id, "stopped", "local_stop"))
        self.assertEqual(self.session.auto_done, {"a"})
        self.assertNotIn("a", self.session.auto_attempts)

    async def test_duplicate_playback_abort_is_handled_once(self):
        await self.see(RECOGNIZED, "a")
        turn_id = self.of_type("turn_start")[0]["payload"]["turn_id"]
        self.assertTrue(self.auto.on_playback_abort(turn_id, "error", "playback_error"))
        self.assertFalse(self.auto.on_playback_abort(turn_id, "error", "playback_error"))
        self.assertFalse(self.auto.on_playback_abort(turn_id, "stopped", "local_stop"))
        self.assertEqual(self.session.auto_attempts["a"], 1)
        self.assertEqual(self.session.auto_done, set())

    async def test_unknown_or_late_playback_abort_changes_nothing(self):
        await self.see(RECOGNIZED, "a")
        first = self.of_type("turn_start")[0]["payload"]["turn_id"]
        self.auto.on_playback_end(first)
        self.voice = FakeVoice(block=True)
        await self.see_without_waiting("b")
        current = self.session.auto_turn_id
        self.assertFalse(self.auto.on_playback_abort("unknown-turn", "error", "x"))
        # 이전 턴(작품 a)의 늦은 error가 새 턴(작품 b)을 바꾸지 않는다.
        self.assertFalse(self.auto.on_playback_abort(first, "error", "x"))
        self.assertEqual(self.session.auto_turn_id, current)
        self.assertEqual(self.session.turn_id, current)
        self.assertEqual(self.session.auto_done, {"a"})
        self.assertEqual(self.session.auto_attempts, {})
        # 사용자 턴의 통지도 무시한다.
        user_turn = self.session.start_turn("U1")
        self.assertFalse(self.auto.on_playback_abort(user_turn, "error", "x"))
        self.assertEqual(self.session.auto_attempts, {})

    async def test_no_auto_commentary_while_user_turn_is_active(self):
        self.session.start_turn("U1")  # 발화 중인 사용자 턴
        await self.see(RECOGNIZED, "a")
        self.assertEqual(self.events, [])
        self.assertEqual(self.session.auto_done, set())
        self.assertIsNone(self.session.auto_turn_id)

    async def test_error_is_not_done_and_retries_once_then_stops(self):
        self.voice = FakeVoice(fail_times=2)
        await self.see(RECOGNIZED, "a")
        self.assertEqual(
            self.types(),
            ["turn_start", "error", "turn_start", "error"],
        )
        starts = [e["payload"] for e in self.of_type("turn_start")]
        self.assertNotEqual(starts[0]["turn_id"], starts[1]["turn_id"])
        self.assertEqual(self.session.auto_attempts["a"], MAX_AUTO_RETRIES + 1)
        self.assertEqual(self.session.auto_done, set())
        # 늦은 playback_end나 같은 작품의 재확정으로도 더 시도하지 않는다.
        self.auto.on_playback_end(starts[1]["turn_id"])
        self.assertEqual(self.session.auto_done, set())
        await self.clear()
        self.events.clear()
        await self.see(RECOGNIZED, "a")
        self.assertEqual(self.events, [])

    async def test_missing_rag_follows_error_and_retry_path(self):
        self.rag = None
        await self.see(RECOGNIZED, "a")
        self.assertEqual(self.types(), ["turn_start", "error", "turn_start", "error"])
        self.assertEqual({e["payload"]["code"] for e in self.of_type("error")}, {"RAG_NOT_CONFIGURED"})
        self.assertEqual(self.session.auto_attempts["a"], MAX_AUTO_RETRIES + 1)
        self.assertEqual(self.session.auto_done, set())
        self.assertEqual(self.frames, [])

    async def test_retry_success_after_one_error_can_complete(self):
        self.voice = FakeVoice(fail_times=1)
        await self.see(RECOGNIZED, "a")
        self.assertEqual(
            self.types(), ["turn_start", "error", "turn_start", "turn_end"]
        )
        self.auto.on_playback_end(self.of_type("turn_start")[1]["payload"]["turn_id"])
        self.assertEqual(self.session.auto_done, {"a"})

    async def test_unknown_plays_fixed_tts_once_until_no_artwork(self):
        await self.see(UNKNOWN)
        self.assertEqual(self.types(), ["turn_start", "turn_end"])
        start = self.events[0]["payload"]
        self.assertEqual((start["trigger"], start["artwork_id"]), ("auto_commentary", None))
        self.assertEqual("".join(self.voice.synthesized), UNKNOWN_ARTWORK_MESSAGE)
        self.assertEqual(self.rag.questions, [])
        self.assertEqual(self.session.history.snapshot(), [])
        self.auto.on_playback_end(start["turn_id"])
        self.assertEqual(self.session.auto_done, set())

        self.events.clear()
        await self.see(UNCERTAIN)
        await self.see(UNKNOWN)
        self.assertEqual(self.events, [])
        await self.see(NO_ARTWORK)
        self.assertEqual(self.events, [])  # NO_ARTWORK는 아무 이벤트도 보내지 않는다.
        await self.see(UNCERTAIN)
        self.assertEqual(self.types(), ["turn_start", "turn_end"])

    async def test_unknown_after_confirmed_artwork_is_silent(self):
        await self.see(RECOGNIZED, "a")
        self.events.clear()
        await self.see(UNKNOWN)
        self.assertEqual(self.events, [])

    async def test_without_voice_does_not_start_or_mark_done(self):
        self.voice = None
        await self.see(RECOGNIZED, "a")
        self.assertEqual(self.events, [])
        await self.see(UNKNOWN)
        self.assertEqual(self.events, [])
        self.assertEqual(self.session.auto_done, set())


class ConfirmFramesConfigTest(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(DEFAULT_CONFIRM_FRAMES, 1)
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("ARTWORK_CONFIRM_FRAMES", None)
            os.environ.pop("ARTWORK_CLEAR_FRAMES", None)
            tracker = tracker_from_env()
        self.assertEqual((tracker.confirm_frames, tracker.clear_frames), (1, DEFAULT_CLEAR_FRAMES))
        self.assertEqual(ArtworkTracker().confirm_frames, 1)

    def test_environment_overrides_new_sessions(self):
        env = {"ARTWORK_CONFIRM_FRAMES": "3", "ARTWORK_CLEAR_FRAMES": "7"}
        with mock.patch.dict(os.environ, env):
            session = SessionStore().create()
        self.assertEqual((session.artwork.confirm_frames, session.artwork.clear_frames), (3, 7))

    def test_blank_or_invalid_values_fall_back_to_defaults(self):
        for value in ("", "  ", "abc", "0", "-2"):
            with self.subTest(value=value), mock.patch.dict(
                os.environ, {"ARTWORK_CONFIRM_FRAMES": value, "ARTWORK_CLEAR_FRAMES": value}
            ):
                if value.strip():
                    with self.assertLogs("glance_core.orchestration.artwork_state", "WARNING"):
                        tracker = tracker_from_env()
                else:
                    tracker = tracker_from_env()
            self.assertEqual(
                (tracker.confirm_frames, tracker.clear_frames),
                (DEFAULT_CONFIRM_FRAMES, DEFAULT_CLEAR_FRAMES),
            )


class FakeVision:
    def __init__(self):
        self.queue = []

    async def recognize(self, session_id, request_id, frame_seq, image):
        return VisionReply(self.queue.pop(0))

    async def close(self):
        pass


class WsVoice:
    async def stream_synthesize(self, text):
        yield await self.synthesize(text)

    def __init__(self):
        self.synthesis_started = asyncio.Event()

    async def transcribe(self, audio):
        return TranscriptResult(text="질문입니다.")

    async def synthesize(self, text):
        audio = AudioPayload(b"\x01\x00" * 240, 24000)
        return AudioFileResult(data=audio.to_wav(), sample_rate_hz=24000, channels=1, sample_count=240)


class AutoCommentaryWebSocketTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("ARTWORK_CONFIRM_FRAMES", None)
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        self.client = client
        app.state.voice = WsVoice()
        app.state.rag = FakeRag()
        self.vision = FakeVision()
        app.state.vision = self.vision
        context = client.websocket_connect("/ws/session")
        self.ws = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.session_id = self.ws.receive_json()["session_id"]
        self.session = app.state.sessions.get(self.session_id)
        self.seq = 0

    def frame(self, outcome, artwork_id=None, title=None):
        response = vision_pb2.RecognizeFrameResponse(outcome=outcome)
        if artwork_id is not None:
            response.selected_artwork.artwork_id = artwork_id
            if title is not None:
                response.selected_artwork.title = title
        self.vision.queue.append(response)
        reply = self.client.post(
            f"/api/sessions/{self.session_id}/frames",
            params={"frame_seq": self.seq},
            content=b"\xff\xd8jpeg",
            headers={"content-type": "image/jpeg"},
        )
        self.seq += 1
        self.assertEqual(reply.status_code, 200)

    def next_event(self):
        while True:
            message = self.ws.receive()
            if message.get("bytes") is None:
                return json.loads(message["text"])

    def test_event_name_is_defined_once_and_parsed(self):
        self.assertEqual(PLAYBACK_END_EVENT, "playback_end")
        event = PlaybackEndEvent.model_validate({"type": PLAYBACK_END_EVENT, "turn_id": "t"})
        self.assertEqual(event.turn_id, "t")

    def test_auto_commentary_over_socket_then_playback_end_completes(self):
        self.frame(RECOGNIZED, "a", "작품 A")
        start = self.next_event()
        self.assertEqual(start["type"], "turn_start")
        self.assertEqual(start["payload"]["trigger"], "auto_commentary")
        self.assertEqual(start["payload"]["artwork_id"], "a")
        self.assertEqual(self.next_event()["type"], "turn_end")
        self.assertEqual([start["seq"]], [0])

        self.ws.send_json({"type": "playback_end", "turn_id": "other-turn"})
        self.ws.send_json({"type": "ping", "request_id": "sync1"})
        self.assertEqual(self.ws.receive_json()["request_id"], "sync1")
        self.assertEqual(self.session.auto_done, set())
        self.ws.send_json({"type": PLAYBACK_END_EVENT, "turn_id": start["payload"]["turn_id"]})
        self.ws.send_json({"type": "ping", "request_id": "sync2"})
        self.assertEqual(self.ws.receive_json()["request_id"], "sync2")
        self.assertEqual(self.session.auto_done, {"a"})

    def test_barge_in_completes_artwork_and_issues_user_turn_with_utterance_id(self):
        self.frame(RECOGNIZED, "a")
        start = self.next_event()
        self.assertEqual(self.next_event()["type"], "turn_end")  # 전송은 끝났고 재생 중이라고 가정한다.

        self.ws.send_json({"type": "speech_start", "client_utterance_id": "U1"})
        user_start = self.next_event()
        self.assertEqual(user_start["type"], "turn_start")
        self.assertEqual(user_start["payload"]["trigger"], "user_speech")
        self.assertEqual(user_start["payload"]["client_utterance_id"], "U1")
        self.assertEqual(user_start["payload"]["artwork_id"], "a")
        self.assertNotEqual(user_start["payload"]["turn_id"], start["payload"]["turn_id"])
        self.assertEqual(self.session.auto_done, {"a"})
        # 교체된 자동해설 턴의 늦은 playback_end는 영향이 없다.
        self.ws.send_json({"type": "playback_end", "turn_id": start["payload"]["turn_id"]})
        self.ws.send_json({"type": "ping", "request_id": "sync"})
        self.assertEqual(self.ws.receive_json()["request_id"], "sync")
        self.assertEqual(self.session.auto_done, {"a"})

    def test_playback_abort_over_socket_error_keeps_artwork_undone_across_barge_in(self):
        self.frame(RECOGNIZED, "a")
        start = self.next_event()
        self.assertEqual(self.next_event()["type"], "turn_end")
        turn_id = start["payload"]["turn_id"]
        for bad in (
            {"type": "playback_abort", "turn_id": turn_id, "outcome": "failed", "reason": "x"},
            {"type": "playback_abort", "turn_id": turn_id, "outcome": "error"},
        ):
            self.ws.send_json(bad)
            self.assertEqual(self.ws.receive_json()["code"], "UNSUPPORTED_EVENT")
        self.ws.send_json({"type": "playback_abort", "turn_id": turn_id, "outcome": "error", "reason": "playback_error"})
        self.ws.send_json({"type": "speech_start", "client_utterance_id": "U1"})
        self.assertEqual(self.next_event()["type"], "turn_start")
        self.assertEqual(self.session.auto_done, set())
        self.assertEqual(self.session.auto_attempts["a"], 1)

    def test_playback_abort_stopped_over_socket_marks_done(self):
        self.frame(RECOGNIZED, "a")
        start = self.next_event()
        self.assertEqual(self.next_event()["type"], "turn_end")
        self.ws.send_json(
            {"type": "playback_abort", "turn_id": start["payload"]["turn_id"], "outcome": "stopped", "reason": "local_stop"}
        )
        self.ws.send_json({"type": "ping", "request_id": "sync"})
        self.assertEqual(self.ws.receive_json()["request_id"], "sync")
        self.assertEqual(self.session.auto_done, {"a"})

    def test_unsupported_event_message_lists_playback_events(self):
        self.ws.send_json({"type": "speech.started"})
        error = self.ws.receive_json()
        self.assertEqual(error["code"], "UNSUPPORTED_EVENT")
        self.assertIn("playback_end", error["message"])
        self.assertIn("playback_abort", error["message"])


if __name__ == "__main__":
    unittest.main()
