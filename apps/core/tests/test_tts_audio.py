"""TTS 음성 턴별 WAV 저장을 확인한다. 네트워크는 쓰지 않는다."""

import asyncio
import os
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from glance_core.main import app
from glance_core.orchestration.sessions import SessionStore
from glance_core.orchestration.tts_audio import TtsAudioWriter, TurnAudio, file_name
from glance_core.orchestration.voice_turn import run_fixed_speech_turn, run_voice_turn
from glance_core.voice import AudioPayload
from fake_rag import FakeRag
from test_voice_turn import PCM, FakeVoice, wav_result


def chunk(value: int, samples: int) -> bytes:
    return AudioPayload(value.to_bytes(2, "little") * samples, 24000).to_wav()


def read_wav(path: Path):
    with wave.open(str(path), "rb") as reader:
        return reader.getframerate(), reader.getnchannels(), reader.getsampwidth(), reader.readframes(reader.getnframes())


class WriterTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.target = self.root / "tts"

    def writer(self, **options):
        writer = TtsAudioWriter(str(self.target), **options)
        self.addCleanup(writer.close)
        return writer

    def test_empty_or_missing_env_disables_without_warning(self):
        with self.assertNoLogs("glance_core", level="WARNING"):
            for value in ("", "  "):
                with patch.dict(os.environ, {"TTS_AUDIO_DIR": value}):
                    self.assertIsNone(TtsAudioWriter.from_env())
            with patch.dict(os.environ):
                os.environ.pop("TTS_AUDIO_DIR", None)
                self.assertIsNone(TtsAudioWriter.from_env())

    def test_env_creates_directory(self):
        with patch.dict(os.environ, {"TTS_AUDIO_DIR": f" {self.target} "}):
            writer = TtsAudioWriter.from_env()
        self.addCleanup(writer.close)
        self.assertEqual(writer.directory, self.target)
        self.assertTrue(self.target.is_dir())

    def test_joins_pcm_of_chunks_into_one_wav(self):
        writer = self.writer()
        writer.save(TurnAudio("S1", "T1", "user_speech", [chunk(1, 240), chunk(2, 480)]))
        writer.close()
        (path,) = self.target.iterdir()
        rate, channels, width, pcm = read_wav(path)
        self.assertEqual((rate, channels, width), (24000, 1, 2))
        self.assertEqual(pcm, b"\x01\x00" * 240 + b"\x02\x00" * 480)
        self.assertEqual(path.stat().st_size, 44 + 720 * 2)  # 청크 헤더가 섞이지 않았다.

    def test_file_name_cannot_escape_directory(self):
        audio = TurnAudio("../../etc", "a/b\\c:d.e\0" + "x" * 200, "user_speech", [chunk(1, 10)])
        name = file_name(audio)
        self.assertRegex(name, r"^\d{8}T\d{12}Z_------etc_a-b-c-d-e-x{54}_user_speech\.wav$")
        self.assertIn("_unknown_", file_name(TurnAudio("", "T", "fixed_notice", [])))
        writer = self.writer()
        writer.save(audio)
        writer.close()
        self.assertEqual([p.name for p in self.target.iterdir()], [name])
        self.assertEqual([p.name for p in self.root.iterdir()], ["tts"])

    def test_write_failures_only_warn_and_writer_keeps_going(self):
        writer = self.writer()
        with self.assertLogs("glance_core", level="WARNING") as logs:
            with patch("glance_core.orchestration.tts_audio.os.replace", side_effect=OSError("disk full")):
                writer.save(TurnAudio("S", "T1", "user_speech", [chunk(1, 10)]))
                self.assertTrue(writer.flush())
            writer.save(TurnAudio("S", "T2", "user_speech", [b"not a wav"]))
            self.assertTrue(writer.flush())
        self.assertEqual(len(logs.records), 2)
        self.assertEqual(list(self.target.iterdir()), [])  # 임시 파일도 남기지 않는다.
        writer.save(TurnAudio("S", "T3", "user_speech", [chunk(1, 10)]))
        writer.close()
        self.assertEqual(len(list(self.target.iterdir())), 1)
        with self.assertLogs("glance_core", level="WARNING"):
            writer.save(TurnAudio("S", "T4", "user_speech", [chunk(1, 10)]))  # 종료 후에도 예외 없음


class AppEnvTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch.dict(os.environ, {"VISION_FAKE": "1", "TURN_RECORD_DB": ""}))
        self.enterContext(patch("glance_core.main.open_rag", side_effect=RuntimeError("off")))

    def test_app_without_env_has_no_writer(self):
        with patch.dict(os.environ, {"TTS_AUDIO_DIR": ""}), TestClient(app):
            self.assertIsNone(app.state.tts_audio)

    def test_app_with_env_opens_and_closes_writer(self):
        with patch.dict(os.environ, {"TTS_AUDIO_DIR": str(self.root / "tts")}), TestClient(app):
            writer = app.state.tts_audio
            self.assertIsInstance(writer, TtsAudioWriter)
        self.assertFalse(writer._thread.is_alive())

    def test_app_starts_without_saving_when_directory_cannot_be_made(self):
        blocker = self.root / "file"
        blocker.write_text("x")
        with patch.dict(os.environ, {"TTS_AUDIO_DIR": str(blocker / "tts")}):
            with self.assertLogs("glance_core", level="WARNING"), TestClient(app):
                self.assertIsNone(app.state.tts_audio)


class TurnAudioIntegrationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.target = Path(directory.name) / "tts"
        self.session = SessionStore().create()
        self.sent: list[bytes] = []

    async def send_event(self, event):
        pass

    async def send_binary(self, data):
        self.sent.append(data)

    def enable(self):
        writer = TtsAudioWriter(str(self.target))
        self.addCleanup(writer.close)
        self.session.tts_audio = writer
        return writer

    def saved(self, writer):
        self.assertTrue(writer.flush())
        return sorted(self.target.iterdir())

    def speak(self, voice, send_binary=None):
        turn_id = self.session.start_turn()
        return turn_id, run_fixed_speech_turn(
            self.session, turn_id, "고정 문장입니다.", voice, self.send_event, send_binary or self.send_binary
        )

    async def test_disabled_creates_no_file(self):
        with patch("glance_core.orchestration.tts_audio.write_turn_wav") as write:
            await self.speak(FakeVoice())[1]
        self.assertEqual(len(self.sent), 1)
        self.assertIsNone(self.session.tts_audio)
        write.assert_not_called()
        self.assertFalse(self.target.exists())

    async def test_user_turn_saves_only_tts_output_with_summed_length(self):
        class TwoChunks(FakeVoice):
            async def stream_synthesize(self, text):
                yield wav_result()
                yield wav_result()

        writer = self.enable()
        turn_id = self.session.start_turn("U1")
        await run_voice_turn(
            self.session, turn_id, PCM, TwoChunks(), FakeRag(), self.send_event, self.send_binary
        )
        (path,) = self.saved(writer)
        self.assertTrue(path.name.endswith(f"_{self.session.session_id}_{turn_id}_user_speech.wav"), path.name)
        pcm = read_wav(path)[3]
        self.assertEqual(len(pcm) // 2, 240 * len(self.sent))
        self.assertEqual(pcm, b"\x01\x00" * (240 * len(self.sent)))  # 마이크 PCM(0)은 없다.

    async def test_cancelled_turn_saves_only_sent_chunks(self):
        waiting = asyncio.Event()

        class Stalls(FakeVoice):
            async def stream_synthesize(self, text):
                yield wav_result()
                waiting.set()
                await asyncio.Event().wait()

        writer = self.enable()
        task = asyncio.create_task(self.speak(Stalls())[1])
        await asyncio.wait_for(waiting.wait(), 2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        (path,) = self.saved(writer)
        self.assertEqual(len(read_wav(path)[3]), 240 * 2)

    async def test_replaced_turn_saves_only_sent_chunks(self):
        class TwoChunks(FakeVoice):
            async def stream_synthesize(self, text):
                yield wav_result()
                yield wav_result()

        async def send_then_barge_in(data):
            self.sent.append(data)
            self.session.cancel_turn("barge_in")

        writer = self.enable()
        await self.speak(TwoChunks(), send_then_barge_in)[1]
        (path,) = self.saved(writer)
        self.assertEqual(len(read_wav(path)[3]), 240 * 2)

    async def test_failed_send_is_not_saved(self):
        async def broken(data):
            raise ConnectionError("closed")

        writer = self.enable()
        with self.assertLogs("glance_core", level="WARNING"):
            await self.speak(FakeVoice(), broken)[1]
        self.assertEqual(self.saved(writer), [])

    async def test_save_error_does_not_affect_turn(self):
        writer = self.enable()
        with patch.object(writer, "save", side_effect=RuntimeError("boom")):
            with self.assertLogs("glance_core", level="WARNING"):
                outcome = await self.speak(FakeVoice())[1]
        self.assertEqual(outcome.value, "completed")
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()
