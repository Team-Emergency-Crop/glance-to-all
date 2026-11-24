"""공통 검색 문자열 규칙·승인 번역·실제 한국어 토큰화의 회귀 검사."""

import asyncio
import gc
import hashlib
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

from glance_core.rag.lexical import (
    BM25_FIELD, BM25_INDEX_SCHEMA, KiwiTextProcessor, bm25_index_matches,
    get_bm25_contract, is_hanja_only_body,
)

INKSTONE_TEXT = "脚 13本中 1本缺失. (脚數 13個中 1個缺)"
INKSTONE_KO = "다리 13개 중 1개 결손. (다리 수 13개 중 1개 결손)"


def payload(text, *, parent_doc_id="exhibit:test:description", title="전시품"):
    return {
        "parent_doc_id": parent_doc_id, "title": title, "text": text,
        "text_hash": hashlib.sha256(text.encode()).hexdigest(),
        "embedding_text": "보존할 Dense 입력", "embedding_text_hash": "original-embedding-hash",
        "metadata": {"record_ids": ["record-1"], "source": "원출처"},
    }


class LexicalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.processor = KiwiTextProcessor()

    def test_same_content_word_matches_korean_particle_variants(self):
        for text in ("청자의 무늬", "청자로 만들었나요", "청자를 설명해주세요"):
            with self.subTest(text=text):
                self.assertIn("청자", self.processor.query_text(text).split())

    def test_copula_is_excluded_but_negative_meaning_is_preserved(self):
        self.assertNotIn("이", self.processor.query_text("청자의 상감 기법은 무엇인가요?").split())
        self.assertIn("아니", self.processor.query_text("금은 아닌가요?").split())

    def test_document_input_and_query_share_tokenization_and_keep_frequency(self):
        original = payload("고려 청자 고려 청자", title="청자")
        enriched = self.processor.enrich_payload(original)
        self.assertEqual(enriched[BM25_FIELD], self.processor.query_text("청자 고려 청자 고려 청자"))
        self.assertEqual(enriched[BM25_FIELD].split().count("청자"), 3)
        self.assertEqual(enriched["bm25"]["token_count"], len(enriched[BM25_FIELD].split()))

    def test_approved_override_changes_search_input_only(self):
        original = payload(INKSTONE_TEXT, parent_doc_id="exhibit:760_26990:collection_description", title="벼루")
        before = deepcopy(original)
        enriched = self.processor.enrich_payload(original)
        self.assertEqual(original, before)
        for key, value in original.items():
            self.assertEqual(enriched[key], value)
        self.assertEqual(enriched["bm25_source_text"], "벼루 " + INKSTONE_KO)
        self.assertEqual(enriched["bm25"]["override_id"], "inkstone-legs-ko-v1")
        self.assertIn("결손", enriched[BM25_FIELD].split())
        self.assertEqual(enriched[BM25_FIELD].split().count("13"), 2)
        self.assertFalse(enriched["bm25"]["untranslated_hanja_only"])

    def test_changed_approved_source_and_invalid_hash_are_rejected(self):
        changed = payload(INKSTONE_TEXT + ".", parent_doc_id="exhibit:760_26990:collection_description")
        with self.assertRaisesRegex(ValueError, "원문이 변경"):
            self.processor.enrich_payload(changed)
        wrong_hash = payload("정상 본문")
        wrong_hash["text_hash"] = "not-the-source-hash"
        with self.assertRaisesRegex(ValueError, "원문 해시"):
            self.processor.enrich_payload(wrong_hash)

    def test_mixed_text_is_preserved_without_duplicate_hangul_alias(self):
        original = payload("혜근惠勤은 나옹懶翁으로도 알려져 있습니다.", title="혜근")
        enriched = self.processor.enrich_payload(original)
        self.assertEqual(enriched["bm25_source_text"], "혜근 " + original["text"])
        self.assertEqual(enriched[BM25_FIELD].split().count("혜근"), 2)
        self.assertIn("惠勤", enriched[BM25_FIELD].split())
        self.assertIsNone(enriched["bm25"]["override_id"])

    def test_unapproved_hanja_body_is_reported_without_translation(self):
        original = payload("方形透彫", title="한글 제목")
        enriched = self.processor.enrich_payload(original)
        self.assertEqual(enriched["bm25_source_text"], "한글 제목 方形透彫")
        self.assertTrue(enriched["bm25"]["untranslated_hanja_only"])
        self.assertTrue(is_hanja_only_body(INKSTONE_TEXT))
        self.assertFalse(is_hanja_only_body("方形透彫 器台上에"))

    def test_empty_or_punctuation_query_has_no_search_tokens(self):
        self.assertEqual(self.processor.query_text("  \n "), "")
        self.assertEqual(self.processor.query_text("!? ..."), "")

    def test_lazy_initialization_is_shared_and_serializes_worker_calls(self):
        created, active, maximum = [], [0], [0]
        state_lock = threading.Lock()

        class Tokenizer:
            def tokenize(self, text):
                with state_lock:
                    active[0] += 1
                    maximum[0] = max(maximum[0], active[0])
                time.sleep(0.005)
                with state_lock:
                    active[0] -= 1
                return [SimpleNamespace(form=text, tag="NNG")]

        def factory():
            created.append(True)
            return Tokenizer()

        processor = KiwiTextProcessor(tokenizer_factory=factory)
        self.assertEqual(created, [])
        self.assertEqual(processor.query_text(""), "")
        self.assertEqual(created, [])
        with ThreadPoolExecutor(max_workers=4) as workers:
            self.assertEqual(list(workers.map(processor.query_text, ["ONE", "TWO", "THREE", "FOUR"])),
                             ["one", "two", "three", "four"])
        self.assertEqual(created, [True])
        self.assertEqual(maximum[0], 1)

    def test_eager_processor_creates_once_without_tokenizing_until_first_query(self):
        tokenizer = Mock()
        tokenizer.tokenize.side_effect = lambda text: [SimpleNamespace(form=text, tag="NNG")]
        factory = Mock(return_value=tokenizer)
        processor = KiwiTextProcessor(tokenizer_factory=factory, eager=True)
        factory.assert_called_once_with()
        tokenizer.tokenize.assert_not_called()
        self.assertEqual(processor.query_text("유물"), "유물")
        self.assertEqual(processor.query_text("작품"), "작품")
        factory.assert_called_once_with()
        self.assertEqual(tokenizer.tokenize.call_count, 2)

    def test_oversized_token_is_not_silently_dropped_by_qdrant(self):
        tokenizer = SimpleNamespace(tokenize=lambda text: [SimpleNamespace(form="x" * 513, tag="SL")])
        processor = KiwiTextProcessor(tokenizer_factory=lambda: tokenizer)
        with self.assertRaisesRegex(ValueError, "512"):
            processor.query_text("test")

    def test_contract_and_qdrant_schema_allow_equivalent_empty_settings(self):
        contract = get_bm25_contract()
        self.assertEqual(contract["field"], BM25_FIELD)
        self.assertEqual(contract["tokenizer"]["name"], "kiwi")
        self.assertTrue(contract["tokenizer"]["package_version"])
        self.assertEqual(len(contract["overrides_sha256"]), 64)
        params = deepcopy(BM25_INDEX_SCHEMA)
        schema = {"data_type": "text", "params": params}
        self.assertTrue(bm25_index_matches(schema))
        params.update(scoring={"type": "bm25"}, stemmer=None, stopwords={"languages": [], "custom": []})
        self.assertTrue(bm25_index_matches(schema))
        for key, value in (("scoring", False), ("tokenizer", "word"), ("lowercase", True),
                           ("min_token_len", 2), ("max_token_len", 40), ("stopwords", {"custom": ["아니"]})):
            changed = deepcopy(schema)
            changed["params"][key] = value
            with self.subTest(key=key):
                self.assertFalse(bm25_index_matches(changed))


class AsyncLexicalTest(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_cancel_does_not_enqueue_new_workers_behind_active_work(self):
        started, release, calls = asyncio.Event(), threading.Event(), []
        loop = asyncio.get_running_loop()

        class BlockingProcessor(KiwiTextProcessor):
            def query_text(self, text):
                calls.append(text)
                if text == "first":
                    loop.call_soon_threadsafe(started.set)
                    release.wait(5)
                return text

        processor = BlockingProcessor()
        try:
            first = asyncio.create_task(processor.query_text_async("first"))
            await asyncio.wait_for(started.wait(), 1)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            for index in range(12):
                waiting = asyncio.create_task(processor.query_text_async(f"cancelled-{index}"))
                await asyncio.sleep(0)
                waiting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting
            next_call = asyncio.create_task(processor.query_text_async("next"))
            await asyncio.sleep(0.01)
            self.assertEqual(calls, ["first"])
            self.assertFalse(next_call.done())
            release.set()
            self.assertEqual(await asyncio.wait_for(next_call, 1), "next")
            self.assertEqual(calls, ["first", "next"])
        finally:
            release.set()

    async def test_cancelled_call_worker_error_is_retrieved_and_gate_is_released(self):
        started, release, unhandled = asyncio.Event(), threading.Event(), []
        loop = asyncio.get_running_loop()
        old_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda loop, context: unhandled.append(context))

        class FailingProcessor(KiwiTextProcessor):
            def query_text(self, text):
                if text == "first":
                    loop.call_soon_threadsafe(started.set)
                    release.wait(5)
                    raise ValueError("late tokenizer failure")
                return text

        processor = FailingProcessor()
        try:
            first = asyncio.create_task(processor.query_text_async("first"))
            await asyncio.wait_for(started.wait(), 1)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            release.set()
            self.assertEqual(await asyncio.wait_for(processor.query_text_async("next"), 1), "next")
            await asyncio.sleep(0)
            gc.collect()
            self.assertEqual(unhandled, [])
        finally:
            release.set()
            loop.set_exception_handler(old_handler)


class ProcessorLoopTest(unittest.TestCase):
    def test_async_processor_requires_one_event_loop(self):
        tokenizer = SimpleNamespace(tokenize=lambda text: [SimpleNamespace(form=text, tag="NNG")])
        processor = KiwiTextProcessor(tokenizer_factory=lambda: tokenizer)
        self.assertEqual(asyncio.run(processor.query_text_async("첫질문")), "첫질문")
        with self.assertRaisesRegex(RuntimeError, "하나의 event loop"):
            asyncio.run(processor.query_text_async("다른루프"))


if __name__ == "__main__":
    unittest.main()
