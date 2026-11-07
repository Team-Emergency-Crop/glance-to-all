"""턴 기록(SQLite)과 jsonl 내보내기를 확인한다. 네트워크는 쓰지 않는다."""

import asyncio
import io
import json
import os
import sqlite3
import sys
import tempfile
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
        self.recorder = TurnRecorder(os.path.join(self.dir.name, "turns.db"))
        self.addCleanup(self.recorder.close)
        self.session = SessionStore().create()
        self.events = []

    async def send_event(self, event):
        self.events.append(event)

    async def send_binary(self, data):
        pass

    def rows(self):
        db = self.recorder._db
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("SELECT * FROM turn_records ORDER BY id")]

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
        self.assertNotIn(turn_id, self.session.cancel_reasons)

    async def test_recorder_failure_does_not_affect_turn(self):
        self.recorder.close()
        turn_id = self.session.start_turn("U1")
        with self.assertLogs("glance_core.orchestration.voice_turn", "WARNING") as logs:
            await run_voice_turn(
                self.session, turn_id, PCM, FakeVoice(), FakeRag(), self.send_event, self.send_binary,
                recorder=self.recorder,
            )
        self.assertEqual(self.events[-1]["type"], "turn_end")
        # 본문(질문·답변)은 로그에 나가지 않는다.
        self.assertNotIn("유물", "\n".join(logs.output))
        self.assertNotIn("돋보이는", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
