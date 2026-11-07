"""턴 기록(SQLite)과 jsonl 내보내기를 확인한다. 네트워크는 쓰지 않는다."""

import asyncio
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fake_rag import FakeRag
from glance_core.orchestration.sessions import SessionStore
from glance_core.orchestration.turn_record import TurnRecord, TurnRecorder
from glance_core.orchestration.voice_turn import (
    AUTO_COMMENTARY_QUESTION,
    run_auto_turn,
    run_fixed_speech_turn,
    run_voice_turn,
)
from glance_core.voice import VoiceError
from test_voice_turn import PCM, FakeVoice

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import export_turn_records  # noqa: E402


def read_rows(path):
    db = sqlite3.connect(path)
    try:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("SELECT * FROM turn_records ORDER BY id")]
    finally:
        db.close()


class RecorderTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "sub", "turns.db")

    def test_empty_env_disables_recording(self):
        with patch.dict(os.environ, {"TURN_RECORD_DB": "  "}):
            self.assertIsNone(TurnRecorder.from_env())
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TURN_RECORD_DB", None)
            self.assertIsNone(TurnRecorder.from_env())

    def test_record_and_export_jsonl(self):
        with patch.dict(os.environ, {"TURN_RECORD_DB": self.path}):
            recorder = TurnRecorder.from_env()
        recorder.record(
            TurnRecord(
                "S1", "T1", "user_speech", "completed", artwork_id="A1", context_version=2,
                question="질문", answer="답변", sources=["s1"], timings={"stt_ms": 1.5},
            )
        )
        recorder.close()
        out = io.StringIO()
        self.assertEqual(export_turn_records.export(self.path, out), 1)
        row = json.loads(out.getvalue())
        self.assertEqual(
            {k: row[k] for k in ("session_id", "turn_id", "trigger", "artwork_id", "context_version",
                                 "question", "answer", "status", "sources", "timings")},
            {"session_id": "S1", "turn_id": "T1", "trigger": "user_speech", "artwork_id": "A1",
             "context_version": 2, "question": "질문", "answer": "답변", "status": "completed",
             "sources": ["s1"], "timings": {"stt_ms": 1.5}},
        )
        self.assertIn("ts", row)
        self.assertEqual(export_turn_records.export(self.path, io.StringIO(), since="9999"), 0)


class TurnRecordIntegrationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "turns.db")
        self.recorder = TurnRecorder(self.path)
        self.addCleanup(self.recorder.close)
        self.session = SessionStore().create()
        self.session.get_recorder = lambda: self.recorder
        self.events = []

    async def send_event(self, event):
        self.events.append(event)

    async def send_binary(self, data):
        pass

    def rows(self):
        self.assertTrue(self.recorder.flush())
        return read_rows(self.path)

    def assert_session_clean(self):
        self.assertEqual(self.session.cancel_reasons, {})
        self.assertEqual(self.session.open_turns, {})

    async def test_user_turn_completed_with_sources_and_timings(self):
        turn_id = self.session.start_turn("U1")
        voice = FakeVoice()
        await run_voice_turn(
            self.session, turn_id, PCM, voice, FakeRag(), self.send_event, self.send_binary,
            recorder=self.recorder,
        )
        (row,) = self.rows()
        self.assertEqual((row["turn_id"], row["trigger"], row["status"]), (turn_id, "user_speech", "completed"))
        self.assertEqual(row["question"], voice.text)
        self.assertIn("돋보이는 그림입니다.", row["answer"])
        self.assertEqual(json.loads(row["sources"]), FakeRag.SOURCES)
        self.assertIn("stt_ms", json.loads(row["timings"]))
        self.assertIsNone(row["reason"])

    async def test_auto_turn_uses_fixed_question(self):
        turn_id = self.session.start_turn()
        await run_auto_turn(
            self.session, turn_id, FakeVoice(), FakeRag(), self.send_event, self.send_binary,
            recorder=self.recorder,
        )
        (row,) = self.rows()
        self.assertEqual((row["trigger"], row["question"]), ("auto_commentary", AUTO_COMMENTARY_QUESTION))

    async def test_fixed_notice_turn(self):
        turn_id = self.session.start_turn()
        await run_fixed_speech_turn(
            self.session, turn_id, "식별할 수 없습니다.", FakeVoice(), self.send_event, self.send_binary,
            recorder=self.recorder,
        )
        (row,) = self.rows()
        self.assertEqual((row["trigger"], row["status"], row["artwork_id"]), ("fixed_notice", "completed", None))
        self.assertIsNone(row["question"])
        self.assertEqual(row["answer"], "식별할 수 없습니다.")

    async def test_error_turn_records_code(self):
        turn_id = self.session.start_turn("U1")
        voice = FakeVoice(transcribe_error=VoiceError("RATE_LIMIT", "stt", "한도", retryable=True))
        await run_voice_turn(
            self.session, turn_id, PCM, voice, FakeRag(), self.send_event, self.send_binary,
            recorder=self.recorder,
        )
        (row,) = self.rows()
        self.assertEqual((row["status"], row["reason"]), ("error", "RATE_LIMIT"))

    async def test_cancelled_turn_records_reason_and_partial_answer(self):
        gate = asyncio.Event()
        voice = FakeVoice()

        async def block():
            await gate.wait()

        voice.on_synthesize = block
        turn_id = self.session.start_turn("U1")
        task = asyncio.create_task(
            run_voice_turn(
                self.session, turn_id, PCM, voice, FakeRag(), self.send_event, self.send_binary,
                recorder=self.recorder,
            )
        )
        self.session.set_turn_task(turn_id, task)
        while not voice.synthesized:
            await asyncio.sleep(0)
        self.session.cancel_turn("barge_in")
        with self.assertRaises(asyncio.CancelledError):
            await task
        (row,) = self.rows()
        self.assertEqual((row["status"], row["reason"]), ("cancelled", "barge_in"))
        self.assertTrue(row["answer"])
        self.assert_session_clean()

    async def test_task_cancelled_before_first_step_is_recorded_once(self):
        turn_id = self.session.start_turn("U1")
        task = asyncio.create_task(
            run_voice_turn(
                self.session, turn_id, PCM, FakeVoice(), FakeRag(), self.send_event, self.send_binary,
                recorder=self.recorder,
            )
        )
        self.session.set_turn_task(turn_id, task)
        self.session.cancel_turn("barge_in")  # task가 한 번도 실행되기 전에 취소한다.
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.session.cancel_turn("disconnect")  # 이미 끝난 턴을 다시 취소해도 늘지 않는다.
        (row,) = self.rows()
        self.assertEqual((row["turn_id"], row["status"], row["reason"]), (turn_id, "cancelled", "barge_in"))
        self.assert_session_clean()

    async def test_running_task_cancel_is_recorded_once_even_if_cancelled_repeatedly(self):
        gate = asyncio.Event()
        voice = FakeVoice()

        async def block():
            await gate.wait()

        voice.on_synthesize = block
        turn_id = self.session.start_turn("U1")
        task = asyncio.create_task(
            run_voice_turn(
                self.session, turn_id, PCM, voice, FakeRag(), self.send_event, self.send_binary,
                recorder=self.recorder,
            )
        )
        self.session.set_turn_task(turn_id, task)
        while not voice.synthesized:
            await asyncio.sleep(0)
        self.session.cancel_turn("barge_in")
        self.session.cancel_turn("disconnect")
        with self.assertRaises(asyncio.CancelledError):
            await task
        (row,) = self.rows()
        self.assertEqual((row["turn_id"], row["reason"]), (turn_id, "barge_in"))
        self.assert_session_clean()

    # --- task가 만들어지기 전에 끝나는 턴 ---------------------------------------------

    async def test_misfire_before_speech_end_is_recorded_once_and_repeats_do_not_accumulate(self):
        turn_ids = []
        for i in range(5):
            turn_ids.append(self.session.start_turn(f"U{i}"))
            self.session.cancel_turn("misfire")
            self.assert_session_clean()
        rows = self.rows()
        self.assertEqual([r["turn_id"] for r in rows], turn_ids)
        for row in rows:
            self.assertEqual((row["trigger"], row["status"], row["reason"]), ("user_speech", "cancelled", "misfire"))
            self.assertEqual(row["context_version"], self.session.artwork.context_version)
            self.assertIn("server_elapsed_ms", json.loads(row["timings"]))

    async def test_input_error_keeps_original_error_code(self):
        self.session.start_turn("U1")
        self.session.cancel_turn("input_error", error_code="INVALID_AUDIO")
        (row,) = self.rows()
        self.assertEqual((row["status"], row["reason"]), ("error", "INVALID_AUDIO"))
        self.assert_session_clean()

    async def test_replaced_turn_is_recorded_once(self):
        first = self.session.start_turn("U1")
        second = self.session.start_turn("U2")  # 첫 턴은 speech_end 전에 교체된다.
        rows = self.rows()
        self.assertEqual([(r["turn_id"], r["status"], r["reason"]) for r in rows], [(first, "cancelled", "replaced")])
        self.session.cancel_turn("barge_in")
        self.assertEqual([r["turn_id"] for r in self.rows()], [first, second])
        self.assert_session_clean()

    async def test_disconnect_before_task_is_recorded_once(self):
        turn_id = self.session.start_turn("U1")
        self.session.cancel_turn("disconnect")
        self.session.cancel_turn("disconnect")
        (row,) = self.rows()
        self.assertEqual((row["turn_id"], row["reason"]), (turn_id, "disconnect"))
        self.assert_session_clean()

    async def test_auto_turn_keeps_trigger_when_cancelled_before_task(self):
        self.session.start_turn(trigger="fixed_notice")
        self.session.cancel_turn("artwork_changed")
        (row,) = self.rows()
        self.assertEqual(row["trigger"], "fixed_notice")

    async def test_without_recorder_cancel_reasons_are_still_cleared(self):
        self.session.get_recorder = lambda: None
        self.session.start_turn("U1")
        self.session.cancel_turn("misfire")
        turn_id = self.session.start_turn("U2")
        await run_voice_turn(
            self.session, turn_id, PCM, FakeVoice(), FakeRag(), self.send_event, self.send_binary, recorder=None
        )
        self.assert_session_clean()

    async def test_recorder_failure_does_not_affect_turn(self):
        self.recorder.close()
        turn_id = self.session.start_turn("U1")
        with self.assertLogs("glance_core.orchestration.turn_record", "WARNING") as logs:
            await run_voice_turn(
                self.session, turn_id, PCM, FakeVoice(), FakeRag(), self.send_event, self.send_binary,
                recorder=self.recorder,
            )
        self.assertEqual(self.events[-1]["type"], "turn_end")
        # 본문(질문·답변)은 로그에 나가지 않는다.
        self.assertNotIn("유물", "\n".join(logs.output))
        self.assertNotIn("돋보이는", "\n".join(logs.output))
        self.assertIn("RecorderClosed", "\n".join(logs.output))
        self.assert_session_clean()


class WriterThreadTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "turns.db")

    def make(self, **kwargs):
        recorder = TurnRecorder(self.path, **kwargs)
        self.addCleanup(recorder.close)
        return recorder

    def hold_write_lock(self):
        lock = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        lock.execute("BEGIN IMMEDIATE")
        return lock

    async def test_locked_db_does_not_block_event_loop_or_other_session_cancel(self):
        recorder = self.make()
        other = SessionStore().create()
        other.get_recorder = lambda: recorder
        lock = self.hold_write_lock()
        try:
            recorder.record(TurnRecord("S1", "T1", "user_speech", "completed"))
            worst = 0.0
            started = time.monotonic()
            while time.monotonic() - started < 0.4:
                tick = time.monotonic()
                await asyncio.sleep(0.01)
                other.start_turn("U1")
                other.cancel_turn("barge_in")  # 기록이 큐에 들어갈 뿐 쓰기 잠금을 기다리지 않는다.
                worst = max(worst, time.monotonic() - tick)
            self.assertLess(worst, 0.25)
            self.assertEqual(read_rows(self.path), [])  # 잠금 때문에 아직 못 썼다.
        finally:
            lock.rollback()
            lock.close()
        self.assertTrue(recorder.flush())
        self.assertGreaterEqual(len(read_rows(self.path)), 2)

    async def test_full_queue_drops_without_waiting_and_logs_class_only(self):
        recorder = self.make(queue_size=1)
        lock = self.hold_write_lock()
        try:
            recorder.record(TurnRecord("S1", "T0", "user_speech", "completed"))
            await asyncio.sleep(0.1)  # writer가 첫 기록을 꺼내 잠금에서 대기한다.
            recorder.record(TurnRecord("S1", "T1", "user_speech", "completed"))  # 큐에 남는다.
            started = time.monotonic()
            with self.assertLogs("glance_core.orchestration.turn_record", "WARNING") as logs:
                recorder.record(TurnRecord("S1", "T2", "user_speech", "completed", question="비밀 질문"))
            self.assertLess(time.monotonic() - started, 0.1)
            self.assertIn("QueueFull", "\n".join(logs.output))
            self.assertNotIn("비밀", "\n".join(logs.output))
        finally:
            lock.rollback()
            lock.close()
        recorder.close()
        self.assertEqual([r["turn_id"] for r in read_rows(self.path)], ["T0", "T1"])

    async def test_failed_write_does_not_stop_later_records(self):
        recorder = self.make()
        with self.assertLogs("glance_core.orchestration.turn_record", "WARNING") as logs:
            recorder.record(TurnRecord("S1", "BAD", "user_speech", "completed", timings={"x": object()}))
            self.assertTrue(recorder.flush())
        self.assertIn("TypeError", "\n".join(logs.output))
        recorder.record(TurnRecord("S1", "GOOD", "user_speech", "completed"))
        self.assertTrue(recorder.flush())
        self.assertEqual([r["turn_id"] for r in read_rows(self.path)], ["GOOD"])

    async def test_records_accepted_just_before_close_are_written_before_db_closes(self):
        recorder = self.make()
        lock = self.hold_write_lock()
        threading.Timer(0.2, lambda: (lock.rollback(), lock.close())).start()
        for i in range(50):
            recorder.record(TurnRecord("S1", f"T{i}", "user_speech", "completed"))
        await recorder.aclose()  # 잠금이 풀리길 기다리며 수락분을 모두 처리한다.
        self.assertEqual(len(read_rows(self.path)), 50)
        with self.assertLogs("glance_core.orchestration.turn_record", "WARNING"):
            recorder.record(TurnRecord("S1", "LATE", "user_speech", "completed"))
        self.assertEqual(len(read_rows(self.path)), 50)


if __name__ == "__main__":
    unittest.main()
