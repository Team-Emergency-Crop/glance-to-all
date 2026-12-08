"""가짜 voice로 세션 턴 관리와 run_voice_turn 왕복을 확인한다. 네트워크는 쓰지 않는다."""

import asyncio
import json
import struct
import unittest
from unittest.mock import patch

from glance.v1 import common_pb2

from fake_rag import FakeRag
from glance_core.orchestration.rag_port import TextDelta
from glance_core.orchestration.sessions import SessionStore
from glance_core.orchestration.voice_turn import (
    AUDIO_TEXT_MAX_CHARS, INSUFFICIENT_EVIDENCE_MESSAGE, UNKNOWN_ARTWORK_MESSAGE,
    pack_audio_frame, run_auto_turn, run_fixed_speech_turn, run_transcribed_turn, run_voice_turn,
)
from glance_core.voice import AudioFileResult, AudioPayload, PhraseSettings, TranscriptResult, VoiceError

PCM = b"\x00\x00" * 160


def wav_result() -> AudioFileResult:
    audio = AudioPayload(b"\x01\x00" * 240, 24000)
    return AudioFileResult(data=audio.to_wav(), sample_rate_hz=24000, channels=1, sample_count=240)


class FakeVoice:
    async def stream_synthesize(self, text):
        yield await self.synthesize(text)

    def __init__(self, text="이 유물은 무엇인가요?", transcribe_error=None):
        self.text = text
        self.transcribe_error = transcribe_error
        self.synthesized: list[str] = []
        self.on_synthesize = None

    async def transcribe(self, audio):
        if self.transcribe_error:
            raise self.transcribe_error
        return TranscriptResult(text=self.text)

    async def synthesize(self, text):
        self.synthesized.append(text)
        if self.on_synthesize:
            await self.on_synthesize()
        return wav_result()


def unpack(frame: bytes):
    (length,) = struct.unpack(">I", frame[:4])
    return json.loads(frame[4 : 4 + length].decode("utf-8")), frame[4 + length :]


class VoiceTurnTest(unittest.IsolatedAsyncioTestCase):
    async def test_sends_first_chunk_before_tts_finishes_and_counts_audio_chunks(self):
        release = asyncio.Event()
        waiting = asyncio.Event()
        clock = [100.0]

        class StreamingVoice(FakeVoice):
            async def stream_synthesize(self, text):
                clock[0] += 0.1
                yield wav_result()
                waiting.set()
                await release.wait()
                clock[0] += 0.3
                yield wav_result()
                clock[0] += 0.2

        turn_id = self.session.start_turn()
        with patch("glance_core.orchestration.voice_turn.monotonic", side_effect=lambda: clock[0]):
            task = asyncio.create_task(run_fixed_speech_turn(
                self.session, turn_id, "고정 문장입니다.", StreamingVoice(), self.send_event, self.send_binary,
            ))
            try:
                await asyncio.wait_for(waiting.wait(), 2)
                self.assertFalse(task.done())
                self.assertEqual([kind for kind, _ in self.out], ["binary"])
                header, _ = unpack(self.out[0][1])
                self.assertEqual(header["timings"]["tts_first_chunk_ms"], 100)
                self.assertNotIn("tts_first_ms", header["timings"])
                release.set()
                await asyncio.wait_for(task, 2)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual([unpack(data)[0]["chunk_seq"] for kind, data in self.out if kind == "binary"], [0, 1])
        payload = self.out[-1][1]["payload"]
        self.assertEqual(payload["total_chunks"], 2)
        self.assertEqual(payload["timings"]["tts_first_ms"], 600)
        self.assertEqual(payload["timings"]["tts_first_chunk_ms"], 100)

    def setUp(self):
        self.session = SessionStore().create()
        self.out: list[tuple[str, object]] = []

    async def send_event(self, event):
        self.out.append(("event", event))

    async def send_binary(self, data):
        self.out.append(("binary", data))

    def run_turn(self, voice, turn_id, rag=None):
        rag = rag or FakeRag()
        return run_voice_turn(self.session, turn_id, PCM, voice, rag, self.send_event, self.send_binary)

    async def test_round_trip_order_header_and_chunk_seq(self):
        turn_id = self.session.start_turn("U1")
        voice = FakeVoice()
        await self.run_turn(voice, turn_id)

        kinds = [kind for kind, _ in self.out]
        self.assertEqual(kinds[0], "event")
        self.assertEqual(kinds[-1], "event")
        self.assertTrue(all(kind == "binary" for kind in kinds[1:-1]))
        transcript, end = self.out[0][1], self.out[-1][1]
        self.assertEqual(transcript["type"], "transcript")
        self.assertIn("stt_ms", transcript["payload"].pop("timings"))
        self.assertEqual(transcript["payload"], {"turn_id": turn_id, "text": voice.text})
        frames = [data for kind, data in self.out if kind == "binary"]
        self.assertGreater(len(frames), 1)
        self.assertEqual(end["type"], "turn_end")
        self.assertIn("tts_ms", end["payload"].pop("timings"))
        self.assertEqual(end["payload"], {"turn_id": turn_id, "total_chunks": len(frames)})
        self.assertEqual([e["seq"] for k, e in self.out if k == "event"], [0, 1])
        for expected_seq, frame in enumerate(frames):
            header, wav = unpack(frame)
            self.assertIn("server_first_audio_ms", header.pop("timings"))
            # 각 청크는 자기가 읽는 구절을 자막용 text로 싣는다.
            self.assertEqual(header.pop("text"), voice.synthesized[expected_seq].strip())
            self.assertEqual(
                header,
                {
                    "session_id": self.session.session_id,
                    "turn_id": turn_id,
                    "chunk_seq": expected_seq,
                    "mime_type": "audio/wav",
                    "sample_rate_hz": 24000,
                    "sample_count": 240,
                    "duration_ms": 10.0,
                },
            )
            self.assertEqual(wav[:4], b"RIFF")
        self.assertEqual(len(voice.synthesized), len(frames))

    async def test_empty_transcript_skips_tts(self):
        turn_id = self.session.start_turn()
        voice = FakeVoice(text="  ")
        await self.run_turn(voice, turn_id)
        self.assertEqual(voice.synthesized, [])
        self.assertEqual([e["type"] for _, e in self.out], ["transcript", "turn_end"])
        self.assertEqual(self.out[-1][1]["payload"]["total_chunks"], 0)

    async def test_voice_error_becomes_error_event(self):
        turn_id = self.session.start_turn("U3")
        error = VoiceError("RATE_LIMIT", "stt", "호출 한도 초과", retryable=True)
        await self.run_turn(FakeVoice(transcribe_error=error), turn_id)
        self.assertEqual(len(self.out), 1)
        event = self.out[0][1]
        self.assertEqual(event["type"], "error")
        self.assertIn("stt_ms", event["payload"].pop("timings"))
        self.assertEqual(
            event["payload"],
            {
                "turn_id": turn_id,
                "client_utterance_id": "U3",
                "code": "RATE_LIMIT",
                "message": "호출 한도 초과",
                "retryable": True,
                "stage": "stt",
                "artwork_id": None,
            },
        )

    async def test_timings_measure_stt_first_text_and_tts_with_independent_auto_turn(self):
        clock = [100.0]

        class TimedVoice(FakeVoice):
            async def transcribe(self, audio):
                clock[0] += 0.12
                return await super().transcribe(audio)

            async def synthesize(self, text):
                clock[0] += 0.4
                return await super().synthesize(text)

        class TimedRag:
            async def stream_answer(self, context, question, *, is_auto_commentary=False):
                clock[0] += 0.25
                yield TextDelta("첫 ")
                clock[0] += 0.08
                yield TextDelta("설명입니다.\n")

        with patch("glance_core.orchestration.voice_turn.monotonic", side_effect=lambda: clock[0]):
            turn_id = self.session.start_turn("U1")
            await run_voice_turn(
                self.session, turn_id, PCM, TimedVoice(), TimedRag(), self.send_event, self.send_binary,
                phrase_settings=PhraseSettings(min_chars=1),
            )
            expected = {
                "stt_ms": 120, "rag_first_text_ms": 250, "first_phrase_ms": 80,
                "tts_first_ms": 400, "tts_first_chunk_ms": 400, "tts_ms": 400,
                "server_first_audio_ms": 850, "server_elapsed_ms": 850,
            }
            header, _ = unpack(next(data for kind, data in self.out if kind == "binary"))
            self.assertEqual(header["timings"], {key: value for key, value in expected.items() if key != "tts_first_ms"})
            self.assertEqual(self.out[-1][1]["payload"]["timings"], expected)

            self.out.clear()
            auto_id = self.session.start_turn()
            await run_auto_turn(
                self.session, auto_id, TimedVoice(), TimedRag(), self.send_event, self.send_binary,
                phrase_settings=PhraseSettings(min_chars=1),
            )
            auto_timings = self.out[-1][1]["payload"]["timings"]
            self.assertNotIn("stt_ms", auto_timings)
            self.assertEqual(auto_timings["server_first_audio_ms"], 730)

    async def test_tts_error_reports_partial_timings_without_claiming_audio_ready(self):
        class BrokenVoice(FakeVoice):
            async def synthesize(self, text):
                raise VoiceError("RATE_LIMIT", "tts", "quota", retryable=True)

        turn_id = self.session.start_turn("U1")
        await self.run_turn(BrokenVoice(), turn_id)
        self.assertEqual([e["type"] for _, e in self.out], ["transcript", "error"])
        timings = self.out[-1][1]["payload"]["timings"]
        self.assertTrue({"stt_ms", "rag_first_text_ms", "tts_first_ms", "tts_ms"} <= timings.keys())
        self.assertNotIn("server_first_audio_ms", timings)

    async def test_speaks_rag_answer_and_records_history(self):
        turn_id = self.session.start_turn("U1")
        voice = FakeVoice()
        await self.run_turn(voice, turn_id)
        spoken = "".join(voice.synthesized)
        self.assertEqual(spoken.replace(" ", ""), "".join(FakeRag.DELTAS).replace(" ", ""))
        roles = [(m.role, m.text) for m in self.session.history.snapshot()]
        self.assertEqual(len(roles), 2)
        self.assertEqual(roles[0][1], voice.text)
        self.assertEqual(roles[1][1].replace(" ", ""), "".join(FakeRag.DELTAS).replace(" ", ""))

    async def test_context_passed_to_rag_has_previous_dialogue_only(self):
        self.session.history.add_user("앞선 질문")
        self.session.history.add_assistant("앞선 답")
        seen = []

        class SpyRag:
            async def stream_answer(self, context, question, *, is_auto_commentary=False):
                seen.append((context, question))
                yield TextDelta("답변입니다.")

        turn_id = self.session.start_turn("U1")
        await self.run_turn(FakeVoice(), turn_id, SpyRag())
        context, question = seen[0]
        self.assertEqual(question, "이 유물은 무엇인가요?")
        self.assertEqual(context.ref.turn_id, turn_id)
        self.assertEqual([m.text for m in context.recent_dialogue], ["앞선 질문", "앞선 답"])

    async def test_insufficient_evidence_reads_notice_as_normal_result(self):
        turn_id = self.session.start_turn("U1")
        voice = FakeVoice()
        await self.run_turn(voice, turn_id, FakeRag(insufficient=True))
        self.assertEqual("".join(voice.synthesized), INSUFFICIENT_EVIDENCE_MESSAGE)
        self.assertEqual(self.out[-1][1]["type"], "turn_end")
        self.assertFalse(any(e["type"] == "error" for k, e in self.out if k == "event"))

    async def test_identification_required_speaks_notice_and_keeps_it_out_of_history(self):
        for kind in ("voice", "text"):
            with self.subTest(kind=kind):
                self.setUp()
                self.session.history.add_user("앞선 질문")
                self.session.history.add_assistant("앞선 답")
                turn_id = self.session.start_turn("U1")
                voice = FakeVoice()
                rag = FakeRag(unidentified=True)
                if kind == "voice":
                    await self.run_turn(voice, turn_id, rag)
                else:
                    await run_transcribed_turn(
                        self.session, turn_id, voice.text, voice, rag, self.send_event, self.send_binary,
                    )
                self.assertEqual(voice.synthesized, [UNKNOWN_ARTWORK_MESSAGE])
                self.assertEqual([k for k, _ in self.out], ["event", "binary", "event"])
                end = self.out[-1][1]
                self.assertEqual(end["type"], "turn_end")
                self.assertEqual(end["payload"]["total_chunks"], 1)
                self.assertEqual(self.session.playback_turn_id, turn_id)
                self.assertEqual(
                    [m.text for m in self.session.history.snapshot()], ["앞선 질문", "앞선 답", voice.text]
                )

    async def test_cancelled_turn_does_not_record_assistant(self):
        gate = asyncio.Event()
        voice = FakeVoice()

        async def block():
            await gate.wait()

        voice.on_synthesize = block
        turn_id = self.session.start_turn("U1")
        task = asyncio.create_task(self.run_turn(voice, turn_id))
        self.session.set_turn_task(turn_id, task)
        while not voice.synthesized:
            await asyncio.sleep(0)
        self.session.start_turn("U2")
        with self.assertRaises(asyncio.CancelledError):
            await task
        messages = self.session.history.snapshot()
        self.assertEqual([m.text for m in messages], [voice.text])

    async def test_unexpected_exception_becomes_internal_error_event(self):
        class BrokenRag:
            async def stream_answer(self, context, question, *, is_auto_commentary=False):
                raise RuntimeError("boom")
                yield  # pragma: no cover

        turn_id = self.session.start_turn("U9")
        await self.run_turn(FakeVoice(), turn_id, BrokenRag())
        event = self.out[-1][1]
        self.assertEqual(event["type"], "error")
        self.assertEqual(event["payload"]["code"], "INTERNAL_ERROR")
        self.assertEqual(event["payload"]["stage"], "rag")
        self.assertEqual(event["payload"]["turn_id"], turn_id)
        self.assertEqual(event["payload"]["client_utterance_id"], "U9")
        self.assertFalse(event["payload"]["retryable"])
        self.assertNotIn("boom", event["payload"]["message"])
        self.assertEqual([m.text for m in self.session.history.snapshot()], ["이 유물은 무엇인가요?"])

    async def test_unexpected_errors_report_the_failed_stage_and_artwork_without_private_details(self):
        async def broken(*args):
            raise RuntimeError("private-provider-detail")

        for stage in ("stt", "tts", "send"):
            with self.subTest(stage=stage):
                self.out.clear()
                self.session.artwork.current = common_pb2.ArtworkRef(artwork_id="art-a")
                turn_id = self.session.start_turn("U-stage")
                voice = FakeVoice(transcribe_error=RuntimeError("private-provider-detail") if stage == "stt" else None)
                if stage == "tts":
                    voice.on_synthesize = broken
                with self.assertLogs("glance_core.orchestration.voice_turn", level="WARNING") as logs:
                    await run_voice_turn(
                        self.session, turn_id, PCM, voice, FakeRag(), self.send_event,
                        broken if stage == "send" else self.send_binary,
                    )
                payload = self.out[-1][1]["payload"]
                self.assertEqual(payload["code"], "INTERNAL_ERROR")
                self.assertEqual(payload["stage"], stage)
                self.assertEqual(payload["artwork_id"], "art-a")
                self.assertNotIn("private-provider-detail", json.dumps(payload))
                self.assertIn(f"session_id={self.session.session_id}", logs.output[-1])

    async def test_new_turn_cancels_previous_task_without_late_output(self):
        gate = asyncio.Event()
        voice = FakeVoice()

        async def block():
            await gate.wait()

        voice.on_synthesize = block
        old_id = self.session.start_turn("U1")
        old_task = asyncio.create_task(self.run_turn(voice, old_id))
        self.session.set_turn_task(old_id, old_task)
        while not voice.synthesized:
            await asyncio.sleep(0)

        new_id = self.session.start_turn("U2")
        self.assertNotEqual(new_id, old_id)
        self.assertEqual(self.session.utterance_id, "U2")
        with self.assertRaises(asyncio.CancelledError):
            await old_task
        gate.set()
        await asyncio.sleep(0)
        # 이전 턴은 transcript만 보냈고 binary·turn_end는 나가지 않았다.
        self.assertEqual([e["type"] for k, e in self.out if k == "event"], ["transcript"])
        self.assertFalse(any(k == "binary" for k, _ in self.out))

    async def test_stale_turn_output_is_dropped_even_if_not_cancelled(self):
        voice = FakeVoice()
        old_id = self.session.start_turn()

        async def replace_turn():
            self.session.start_turn()  # task가 연결되지 않아 취소되지 않는 경우

        voice.on_synthesize = replace_turn
        await self.run_turn(voice, old_id)
        self.assertEqual([k for k, _ in self.out], ["event"])

    async def test_cancel_turn_clears_state(self):
        turn_id = self.session.start_turn("U1")
        task = asyncio.create_task(asyncio.sleep(10))
        self.session.set_turn_task(turn_id, task)
        self.assertTrue(self.session.is_current(turn_id))
        self.session.cancel_turn()
        self.assertIsNone(self.session.turn_id)
        self.assertIsNone(self.session.utterance_id)
        self.assertIsNone(self.session.turn_task)
        self.assertFalse(self.session.is_current(turn_id))
        with self.assertRaises(asyncio.CancelledError):
            await task


if __name__ == "__main__":
    unittest.main()


class RagNotConfiguredTest(unittest.IsolatedAsyncioTestCase):
    async def test_missing_rag_ends_turn_with_error_and_keeps_history(self):
        session = SessionStore().create()
        turn_id = session.start_turn("u1")
        out = []

        async def send_event(event):
            out.append(event)

        async def send_binary(data):
            out.append(data)

        outcome = await run_voice_turn(session, turn_id, PCM, FakeVoice(), None, send_event, send_binary)
        self.assertEqual(outcome.value, "error")
        errors = [e for e in out if isinstance(e, dict) and e.get("type") == "error"]
        self.assertEqual([e["payload"]["code"] for e in errors], ["RAG_NOT_CONFIGURED"])
        self.assertFalse(any(isinstance(e, bytes) for e in out))
        self.assertEqual(session.history.snapshot(), [])


class AudioFrameTextTest(unittest.TestCase):
    def test_header_carries_phrase_text_as_ascii_json(self):
        from glance_core.voice.pipeline import SynthesizedPhrase

        frame = pack_audio_frame("s1", "t1", 0, SynthesizedPhrase(0, "  아테나 여신상입니다.  ", wav_result()))
        (length,) = struct.unpack(">I", frame[:4])
        raw = frame[4 : 4 + length]
        # TextDecoder가 없는 안경 런타임은 ASCII 헤더만 해석한다.
        self.assertTrue(raw.isascii())
        header, wav = unpack(frame)
        self.assertEqual(header["text"], "아테나 여신상입니다.")
        self.assertTrue(wav.startswith(b"RIFF"))

    def test_blank_text_is_omitted_and_long_text_is_capped(self):
        from glance_core.voice.pipeline import SynthesizedPhrase

        header, _ = unpack(pack_audio_frame("s1", "t1", 0, SynthesizedPhrase(0, "  ", wav_result())))
        self.assertNotIn("text", header)
        frame = pack_audio_frame("s1", "t1", 1, SynthesizedPhrase(1, "가" * 1000, wav_result()))
        (length,) = struct.unpack(">I", frame[:4])
        self.assertLessEqual(length, 4096)
        self.assertEqual(unpack(frame)[0]["text"], "가" * AUDIO_TEXT_MAX_CHARS)
