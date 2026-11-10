"""외부 API 없이 작업 중첩·유한 큐·순서·오류·취소를 검증한다."""

import asyncio
from contextlib import aclosing
import unittest

from glance_core.voice import (
    AudioFileResult, AudioPayload, PhraseSettings, VoiceError, iter_speech, iter_streamed_speech,
)


def make_audio(text):
    pcm = AudioPayload(data=b"\x00\x00" * len(text), sample_rate_hz=8000)
    return AudioFileResult(
        data=pcm.to_wav(), sample_rate_hz=pcm.sample_rate_hz,
        channels=pcm.channels, sample_count=pcm.sample_count,
    )


async def fake_synthesize(text):
    await asyncio.sleep(0)
    return make_audio(text)


async def collect(stream):
    async with aclosing(stream):
        return [result async for result in stream]


async def cancel_task(task):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


class SpeechPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_streamed_chunks_keep_order_and_close_provider_when_input_fails(self):
        fail = asyncio.Event()
        waiting = asyncio.Event()
        closed = asyncio.Event()

        async def source():
            yield "첫 구절입니다.\n"
            await fail.wait()
            raise RuntimeError("input failed")

        async def synthesize(text):
            try:
                yield make_audio(text)
                yield make_audio(text)
                waiting.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        async with aclosing(iter_streamed_speech(source(), synthesize, self.settings)) as stream:
            self.assertEqual((await anext(stream)).index, 0)
            self.assertEqual((await anext(stream)).index, 1)
            pending = self.start(anext(stream))
            await asyncio.wait_for(waiting.wait(), 2)
            fail.set()
            with self.assertRaisesRegex(RuntimeError, "input failed"):
                await asyncio.wait_for(pending, 2)
        self.assertTrue(closed.is_set())

    def setUp(self):
        self.settings = PhraseSettings(min_chars=1, max_wait_seconds=10)

    def start(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.addAsyncCleanup(cancel_task, task)
        return task

    async def test_ordered_unary_results_include_the_final_short_phrase(self):
        active = 0
        max_active = 0
        generated = []

        async def source():
            for delta in ["첫 번째 ", "설명입니다.\n", "두 번째입니다.\n", "끝"]:
                yield delta

        async def synthesize(text):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            try:
                audio = await fake_synthesize(text)
                generated.append(audio)
                return audio
            finally:
                active -= 1

        results = await collect(iter_speech(source(), synthesize, self.settings))
        self.assertEqual([result.index for result in results], [0, 1, 2])
        self.assertEqual(
            [result.text for result in results],
            ["첫 번째 설명입니다.", "두 번째입니다.", "끝"],
        )
        self.assertEqual(max_active, 1)
        for result, audio in zip(results, generated, strict=True):
            self.assertIs(result.audio, audio)
            self.assertEqual(AudioPayload.from_wav(audio.data).sample_count, len(result.text))

    async def test_producer_reads_next_text_while_tts_is_waiting(self):
        tts_started = asyncio.Event()
        next_text_read = asyncio.Event()
        release_tts = asyncio.Event()

        async def source():
            yield "첫 구절\n"
            await tts_started.wait()
            yield "다음 구절\n"
            next_text_read.set()

        async def synthesize(text):
            if text == "첫 구절":
                tts_started.set()
                await release_tts.wait()
            return make_audio(text)

        task = self.start(collect(iter_speech(source(), synthesize, self.settings)))
        await asyncio.wait_for(next_text_read.wait(), 2)
        self.assertFalse(task.done())
        release_tts.set()
        results = await asyncio.wait_for(task, 2)
        self.assertEqual([result.text for result in results], ["첫 구절", "다음 구절"])

    async def test_full_queue_stops_reading_until_tts_can_advance(self):
        fourth_read = asyncio.Event()
        fifth_read = asyncio.Event()
        release_tts = asyncio.Event()
        calls = []

        async def source():
            for index in range(8):
                if index == 3:
                    fourth_read.set()
                if index == 4:
                    fifth_read.set()
                yield f"구절 {index}\n"

        async def synthesize(text):
            calls.append(text)
            await release_tts.wait()
            return make_audio(text)

        task = self.start(collect(iter_speech(source(), synthesize, self.settings, queue_size=2)))
        await asyncio.wait_for(fourth_read.wait(), 2)
        # 합성 중 1개 + 큐 2개 + 큐 삽입 대기 1개 이후에는 읽지 않는다.
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(fifth_read.wait(), 0.05)
        self.assertEqual(calls, ["구절 0"])
        release_tts.set()
        results = await asyncio.wait_for(task, 2)
        self.assertEqual([result.text for result in results], [f"구절 {i}" for i in range(8)])

    async def test_empty_and_whitespace_sources_do_not_call_tts(self):
        async def synthesize(text):
            self.fail("빈 입력으로 TTS를 호출하면 안 됩니다.")

        for parts in [[], ["", "  ", "\n\t"]]:
            with self.subTest(parts=parts):
                async def source():
                    for part in parts:
                        yield part

                self.assertEqual(await collect(iter_speech(source(), synthesize)), [])

    async def test_source_failure_while_queue_is_empty_does_not_hang(self):
        error = RuntimeError("RAG failed before text")

        async def source():
            raise error
            yield ""

        with self.assertRaises(RuntimeError) as raised:
            await asyncio.wait_for(collect(iter_speech(source(), fake_synthesize)), 2)
        self.assertIs(raised.exception, error)

    async def test_source_error_or_cancellation_cancels_active_tts(self):
        for error in [RuntimeError("RAG failed"), asyncio.CancelledError()]:
            with self.subTest(error=type(error).__name__):
                tts_started = asyncio.Event()
                tts_closed = asyncio.Event()
                source_closed = asyncio.Event()
                calls = []

                async def source():
                    try:
                        yield "첫 구절\n"
                        await tts_started.wait()
                        yield "미완성 잔여 텍스트"
                        raise error
                    finally:
                        source_closed.set()

                async def synthesize(text):
                    calls.append(text)
                    tts_started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        tts_closed.set()

                with self.assertRaises(type(error)):
                    await asyncio.wait_for(collect(iter_speech(source(), synthesize, self.settings)), 2)
                self.assertTrue(source_closed.is_set())
                self.assertTrue(tts_closed.is_set())
                self.assertEqual(calls, ["첫 구절"])

    async def test_tts_error_or_cancellation_closes_a_producer_blocked_on_put(self):
        for error in [VoiceError("PROVIDER_ERROR", "tts", "모의 합성 실패"), asyncio.CancelledError()]:
            with self.subTest(error=type(error).__name__):
                fourth_read = asyncio.Event()
                source_closed = asyncio.Event()
                calls = []

                async def source():
                    try:
                        for index in range(20):
                            if index == 3:
                                fourth_read.set()
                            yield f"구절 {index}\n"
                    finally:
                        source_closed.set()

                async def synthesize(text):
                    calls.append(text)
                    await fourth_read.wait()
                    raise error

                with self.assertRaises(type(error)) as raised:
                    await asyncio.wait_for(collect(iter_speech(source(), synthesize, self.settings)), 2)
                if isinstance(error, VoiceError):
                    self.assertIs(raised.exception, error)
                self.assertTrue(source_closed.is_set())
                self.assertEqual(calls, ["구절 0"])

    async def test_early_close_discards_queued_text_and_does_not_prefetch_audio(self):
        fourth_read = asyncio.Event()
        source_closed = asyncio.Event()
        calls = []

        async def source():
            try:
                for index in range(20):
                    if index == 3:
                        fourth_read.set()
                    yield f"구절 {index}\n"
            finally:
                source_closed.set()

        async def synthesize(text):
            calls.append(text)
            await fourth_read.wait()
            return make_audio(text)

        stream = iter_speech(source(), synthesize, self.settings)
        async with aclosing(stream):
            first = await asyncio.wait_for(anext(stream), 2)
            self.assertEqual(first.text, "구절 0")
            await asyncio.sleep(0)
            self.assertEqual(calls, ["구절 0"])
        self.assertTrue(source_closed.is_set())
        self.assertEqual(calls, ["구절 0"])

    async def test_caller_cancellation_closes_pending_source_read_and_tts(self):
        reading = asyncio.Event()
        tts_started = asyncio.Event()
        source_closed = asyncio.Event()
        tts_closed = asyncio.Event()

        async def source():
            try:
                yield "첫 구절\n"
                reading.set()
                await asyncio.Event().wait()
            finally:
                source_closed.set()

        async def synthesize(text):
            tts_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                tts_closed.set()

        task = self.start(collect(iter_speech(source(), synthesize, self.settings)))
        await asyncio.wait_for(reading.wait(), 2)
        await asyncio.wait_for(tts_started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(source_closed.is_set())
        self.assertTrue(tts_closed.is_set())

    async def test_caller_cancellation_while_waiting_for_first_phrase_closes_source(self):
        reading = asyncio.Event()
        source_closed = asyncio.Event()

        async def source():
            try:
                reading.set()
                await asyncio.Event().wait()
                yield ""
            finally:
                source_closed.set()

        task = self.start(collect(iter_speech(source(), fake_synthesize)))
        await asyncio.wait_for(reading.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(source_closed.is_set())

    async def test_source_failure_between_results_does_not_start_another_tts(self):
        release_error = asyncio.Event()
        source_closed = asyncio.Event()
        calls = []

        async def source():
            try:
                yield "첫 구절\n대기 구절\n"
                await release_error.wait()
                raise RuntimeError("late RAG failure")
            finally:
                source_closed.set()

        async def synthesize(text):
            calls.append(text)
            return make_audio(text)

        async with aclosing(iter_speech(source(), synthesize, self.settings)) as stream:
            self.assertEqual((await asyncio.wait_for(anext(stream), 2)).text, "첫 구절")
            release_error.set()
            await asyncio.wait_for(source_closed.wait(), 2)
            with self.assertRaisesRegex(RuntimeError, "late RAG failure"):
                await asyncio.wait_for(anext(stream), 2)
        self.assertEqual(calls, ["첫 구절"])

    async def test_invalid_queue_size_is_rejected_before_reading_input(self):
        async def source():
            self.fail("잘못된 큐 설정으로 입력을 읽으면 안 됩니다.")
            yield ""

        for queue_size in [0, -1, True, 1.5, None]:
            with self.subTest(queue_size=queue_size), self.assertRaises(ValueError):
                await collect(iter_speech(source(), fake_synthesize, queue_size=queue_size))


if __name__ == "__main__":
    unittest.main()
