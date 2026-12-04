"""외부 API 없이 구절 경계·대기 시간·입력 스트림 수명을 검증한다."""

import asyncio
import time
import unittest

from glance_core.voice.phrases import PhraseSettings, PhraseSplitter, iter_phrases


class PhraseSplitterTests(unittest.TestCase):
    def collect(self, parts, settings=None):
        splitter = PhraseSplitter(settings)
        phrases = []
        for part in parts:
            phrases.extend(splitter.feed(part))
        tail = splitter.flush()
        if tail:
            phrases.append(tail)
        self.assertFalse(splitter.has_pending)
        return phrases

    def test_korean_decimal_and_quotes_survive_arbitrary_delta_boundaries(self):
        text = '이 작품의 높이는 3.14m입니다. "조선 시대 작품입니다." 마지막 설명'
        expected = ['이 작품의 높이는 3.14m입니다.', '"조선 시대 작품입니다."', '마지막 설명']
        settings = PhraseSettings(min_chars=4, max_chars=80)
        for index in range(len(text) + 1):
            with self.subTest(index=index):
                self.assertEqual(self.collect([text[:index], text[index:]], settings), expected)
        self.assertEqual(self.collect(list(text), settings), expected)

    def test_length_limit_prefers_word_boundaries(self):
        settings = PhraseSettings(min_chars=4, max_chars=12)
        result = self.collect(["고려 시대 청자를 자세히 살펴보세요"], settings)
        self.assertEqual(result, ["고려 시대 청자를", "자세히 살펴보세요"])

    def test_long_unbroken_text_is_bounded_without_losing_characters(self):
        settings = PhraseSettings(min_chars=4, max_chars=12)
        text = "가" * 1001
        splitter = PhraseSplitter(settings)
        result = splitter.feed(text)
        self.assertLess(splitter.buffered_chars, settings.max_chars)
        result.append(splitter.flush())
        self.assertEqual("".join(result), text)
        self.assertTrue(all(0 < len(phrase) <= 12 for phrase in result))

    def test_short_sentences_wait_until_flush(self):
        splitter = PhraseSplitter()
        self.assertEqual(splitter.feed("네. 맞아요."), [])
        self.assertEqual(splitter.flush(), "네. 맞아요.")
        self.assertEqual(splitter.flush(), "")

    def test_whitespace_does_not_produce_tts_input(self):
        self.assertEqual(self.collect(["", "  ", "\n\t"]), [])

    def test_newline_can_finish_a_phrase(self):
        settings = PhraseSettings(min_chars=4)
        self.assertEqual(PhraseSplitter(settings).feed("첫 번째 설명입니다\n"), ["첫 번째 설명입니다"])

    def test_invalid_settings_are_rejected(self):
        for options in [
            {"min_chars": 0}, {"min_chars": True}, {"max_chars": 10},
            {"max_chars": 1001}, {"max_wait_seconds": 0},
            {"first_min_chars": 0}, {"first_min_chars": -1}, {"first_min_chars": True},
            {"first_min_chars": 10.0}, {"first_min_chars": 120}, {"first_min_chars": 121},
            {"max_wait_seconds": float("nan")}, {"max_wait_seconds": float("inf")},
        ]:
            with self.subTest(options=options), self.assertRaises(ValueError):
                PhraseSettings(**options)

    def test_omitted_first_min_chars_keeps_default_behavior(self):
        self.assertEqual(PhraseSettings().min_chars, 20)
        self.assertIsNone(PhraseSettings().first_min_chars)
        # 생략한 경우에는 min_chars == max_chars 설정도 계속 허용한다.
        PhraseSettings(min_chars=12, max_chars=12)
        text = "이 작품은 청자입니다. 고려 시대의 것입니다. 끝"
        expected = ["이 작품은 청자입니다. 고려 시대의 것입니다.", "끝"]
        self.assertEqual(self.collect(list(text)), expected)
        self.assertEqual(self.collect(list(text), PhraseSettings(first_min_chars=20)), expected)

    def test_first_min_chars_shortens_only_the_first_phrase(self):
        text = "이 작품은 청자입니다. 고려의 것입니다. 비색이 아주 아름답습니다. 끝"
        expected = ["이 작품은 청자입니다.", "고려의 것입니다. 비색이 아주 아름답습니다.", "끝"]
        settings = PhraseSettings(first_min_chars=10)
        self.assertEqual(self.collect([text], settings), expected)
        self.assertEqual(self.collect(list(text), settings), expected)

    def test_first_min_chars_applies_to_length_limit_only_once(self):
        settings = PhraseSettings(min_chars=10, max_chars=12, first_min_chars=3)
        splitter = PhraseSplitter(settings)
        # 두 입력 모두 공백은 3자 뒤에만 있다. 첫 구절만 그 공백에서 끊는다.
        self.assertEqual(splitter.feed("청자를 " + "가" * 8), ["청자를"])
        self.assertEqual(splitter.flush(), "가" * 8)
        self.assertEqual(splitter.feed("백자도 " + "나" * 8), ["백자도 " + "나" * 8])

    def test_only_a_non_empty_flush_consumes_the_first_phrase(self):
        sentence = "이 작품은 청자입니다. "
        settings = PhraseSettings(first_min_chars=10)

        splitter = PhraseSplitter(settings)
        splitter.feed("  ")
        self.assertEqual(splitter.flush(), "")
        self.assertEqual(splitter.feed(sentence), ["이 작품은 청자입니다."])

        # 대기 만료로 확정한 구절도 첫 구절이므로 이후에는 min_chars를 쓴다.
        splitter = PhraseSplitter(settings)
        splitter.feed("음")
        self.assertEqual(splitter.flush(), "음")
        self.assertEqual(splitter.feed(sentence), [])

    def test_first_phrase_keeps_decimals_and_quotes_across_delta_boundaries(self):
        settings = PhraseSettings(first_min_chars=10)
        cases = [
            # "42."와 "1" 사이에서 조각이 나뉘어도 첫 구절을 확정하지 않는다.
            ("이 작품의 높이는 42.1cm입니다. 끝", ["이 작품의 높이는 42.1cm입니다.", "끝"]),
            ('"이 작품은 청자입니다." 끝', ['"이 작품은 청자입니다."', "끝"]),
        ]
        for text, expected in cases:
            for index in range(len(text) + 1):
                with self.subTest(text=text, index=index):
                    self.assertEqual(self.collect([text[:index], text[index:]], settings), expected)
            self.assertEqual(self.collect(list(text), settings), expected)

    def test_invalid_delta_does_not_erase_pending_text(self):
        splitter = PhraseSplitter()
        splitter.feed("설명 중")
        with self.assertRaises(TypeError):
            splitter.feed(None)
        self.assertEqual(splitter.flush(), "설명 중")


class PhraseStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_normal_completion_flushes_the_last_short_phrase(self):
        async def source():
            for delta in ["", "이 작품은 ", "청자입니다. ", "끝"]:
                yield delta

        phrases = [phrase async for phrase in iter_phrases(source(), PhraseSettings(min_chars=4))]
        self.assertEqual(phrases, ["이 작품은 청자입니다.", "끝"])

    async def test_timeout_flush_keeps_the_pending_source_read_alive(self):
        release = asyncio.Event()
        closed = asyncio.Event()
        cancelled = False

        async def source():
            nonlocal cancelled
            try:
                yield "첫 구절"
                await release.wait()
                yield "다음 구절"
            except asyncio.CancelledError:
                cancelled = True
                raise
            finally:
                closed.set()

        stream = iter_phrases(source(), PhraseSettings(max_wait_seconds=0.01))
        try:
            self.assertEqual(await asyncio.wait_for(anext(stream), 2), "첫 구절")
            self.assertFalse(closed.is_set())
            self.assertFalse(cancelled)
            release.set()
            self.assertEqual([phrase async for phrase in stream], ["다음 구절"])
            self.assertTrue(closed.is_set())
        finally:
            await stream.aclose()

    async def test_cancellation_closes_the_source_without_emitting_pending_text(self):
        reading = asyncio.Event()
        closed = asyncio.Event()

        async def source():
            try:
                yield "아직 완성되지 않은 설명"
                reading.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        stream = iter_phrases(source(), PhraseSettings(max_wait_seconds=10))
        task = asyncio.create_task(anext(stream))
        try:
            await asyncio.wait_for(reading.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(closed.is_set())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await stream.aclose()

    async def test_a_late_ready_delta_does_not_extend_the_previous_phrase_deadline(self):
        async def source():
            yield "첫 구절"
            # 의도적으로 루프를 지연시켜, 기한 뒤 입력 읽기가 완료된 상황을 재현한다.
            time.sleep(0.03)
            yield "다음 구절"

        phrases = [
            phrase async for phrase in iter_phrases(source(), PhraseSettings(max_wait_seconds=0.01))
        ]
        self.assertEqual(phrases, ["첫 구절", "다음 구절"])

    async def test_early_close_does_not_read_the_rest_of_the_response(self):
        closed = asyncio.Event()

        async def source():
            try:
                yield "첫 설명입니다. 다음 설명"
                self.fail("소비자가 닫은 뒤에는 다음 delta를 읽으면 안 됩니다.")
            finally:
                closed.set()

        stream = iter_phrases(source(), PhraseSettings(min_chars=4))
        self.assertEqual(await anext(stream), "첫 설명입니다.")
        await stream.aclose()
        self.assertTrue(closed.is_set())

    async def test_source_error_is_propagated_without_flushing_the_unfinished_tail(self):
        async def source():
            yield "완성 문장입니다. 미완성"
            raise RuntimeError("RAG failed")

        phrases = []
        with self.assertRaisesRegex(RuntimeError, "RAG failed"):
            async for phrase in iter_phrases(source(), PhraseSettings(min_chars=4)):
                phrases.append(phrase)
        self.assertEqual(phrases, ["완성 문장입니다."])

    async def test_source_cancellation_is_not_normal_completion(self):
        async def source():
            yield "미완성"
            raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            _ = [phrase async for phrase in iter_phrases(source())]

    async def test_empty_source_produces_no_phrases(self):
        async def source():
            if False:
                yield ""

        self.assertEqual([phrase async for phrase in iter_phrases(source())], [])


if __name__ == "__main__":
    unittest.main()
