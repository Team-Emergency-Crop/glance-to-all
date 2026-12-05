"""사전 해설의 근거·호환성·외부 호출 생략과 실패 정책을 검사합니다."""

import json
import unittest
from dataclasses import FrozenInstanceError
from importlib.resources import files
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from glance.v1 import common_pb2
from glance_core.orchestration.rag_port import text_deltas
from glance_core.rag.auto_commentary import PrecomputedIntroStore, load_precomputed_intros
from glance_core.rag.catalog import CATALOG_ARTWORK_IDS
from glance_core.rag.config import RagConfigurationError, RagSettings
from glance_core.rag.retriever import StaticArtworkResolver
from glance_core.rag.schemas import ArtworkIdentificationRequired, DisplaySummary, RetrievalStatus, SourcesFound, TextDelta
from glance_core.rag.service import RagService
from glance_core.rag.tests.fakes import (
    FakeDecisionModel, FakeGenerator, FakeRetriever, FakeRewriter, make_context, make_evidence,
)


def intro_row():
    return {
        "schema_version": "gta-auto-intro-v1", "artwork_id": "art-1", "language": "ko-KR",
        "intro_version": "v1", "text": "근거를 확인해 미리 준비한 소개입니다.", "kb_version": "a" * 64,
        "sources": [{"parent_doc_id": "exhibit:759_9256:description", "chunk_id": "chunk-1",
                     "title": "청자로 만든 기와", "source": "박물관", "source_url": None,
                     "record_ids": ["759_9256"], "text_hash": "b" * 64}],
    }


class IntroStoreTests(unittest.TestCase):
    def test_package_covers_only_catalog_artworks_with_prepared_evidence(self):
        content = files("glance_core.rag").joinpath("auto_commentaries.jsonl").read_text(encoding="utf-8")
        rows = [json.loads(line) for line in content.splitlines() if line.strip()]
        self.assertEqual({row["artwork_id"] for row in rows}, set(CATALOG_ARTWORK_IDS) - {"760_29938"})
        self.assertEqual(len(rows), 16)
        store = load_precomputed_intros()
        for row in rows:
            with self.subTest(artwork=row["artwork_id"]):
                entry = store.get(row["artwork_id"], "ko-KR")
                self.assertIsNotNone(entry)
                self.assertTrue(100 <= len(entry.text) <= 200)
                self.assertTrue(20 <= len(entry.display_summary) <= 30)
                self.assertTrue(all(entry.artwork_id in source.record_ids for source in entry.sources))
                self.assertIsNone(row["generation_model"])
                self.assertEqual(row["preparation"], "kb_grounded_editorial_summary")
        for artwork_id in ("760_27092", "756_29590"):
            self.assertIn("촉각 전시물", store.get(artwork_id, "ko-KR").text)
        self.assertIsNone(store.get("760_29938", "ko-KR"))
        self.assertIsNone(store.get("760_27001", "en-US"))

    def test_store_is_immutable_and_preserves_source_identity(self):
        row = intro_row()
        store = PrecomputedIntroStore.from_jsonl(json.dumps(row))
        entry = store.get("art-1", "ko-KR")
        row["sources"][0]["record_ids"].append("other-record")
        self.assertEqual(entry.sources[0].record_ids, ("759_9256",))
        self.assertIn("exhibit:759_9256:description; chunk-1", entry.sources[0].label())
        self.assertNotIn("None", entry.sources[0].label())
        with self.assertRaises(FrozenInstanceError):
            entry.text = "다른 소개"

    def test_athena_cites_the_selected_collection(self):
        old = load_precomputed_intros("glance_text_hybrid_v3").get("756_27555", "ko-KR")
        new = load_precomputed_intros("glance_text_hybrid_v4").get("756_27555", "ko-KR")
        self.assertEqual(old.text, new.text)
        self.assertEqual(new.sources[0].parent_doc_id, old.sources[0].parent_doc_id)
        self.assertNotEqual(new.kb_version, old.kb_version)
        self.assertNotEqual(new.sources[0].chunk_id, old.sources[0].chunk_id)

    def test_bad_jsonl_is_an_error_not_an_empty_store(self):
        malformed = ["", "\n", "{", "[]", '{"schema_version":"x","schema_version":"gta-auto-intro-v1"}']
        for field, value in (("schema_version", "old"), ("artwork_id", "UNKNOWN"),
                             ("text", " "), ("language", ""), ("intro_version", ""),
                             ("sources", []), ("kb_version", "not-a-hash")):
            malformed.append(json.dumps({**intro_row(), field: value}))
        for field, value in (("record_ids", "759_9256"), ("record_ids", []),
                             ("record_ids", ["x", "x"]), ("text_hash", "wrong"),
                             ("source", ""), ("source_url", 7), ("chunk_id", "")):
            row = intro_row()
            row["sources"][0][field] = value
            malformed.append(json.dumps(row))
        row = intro_row()
        row["sources"] *= 2
        malformed.append(json.dumps(row))
        # 같은 작품·언어의 두 버전을 임의로 덮어쓰거나 선택하지 않습니다.
        malformed.append(json.dumps(intro_row()) + "\n" + json.dumps({**intro_row(), "intro_version": "v2"}))
        for content in malformed:
            with self.subTest(content=content), self.assertRaises(RagConfigurationError):
                PrecomputedIntroStore.from_jsonl(content)


class PrecomputedServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.row = intro_row()
        self.store = PrecomputedIntroStore.from_jsonl(json.dumps(self.row))
        self.context = make_context()
        self.retriever, self.generator = FakeRetriever(), FakeGenerator()
        self.decider, self.rewriter = FakeDecisionModel(), FakeRewriter()
        self.observations = []
        self.service = RagService(
            RagSettings(retrieval_policy="conditional", rewrite_mode="conditional"),
            resolver=StaticArtworkResolver({"art-1": ("759_9256",)}),
            retriever=self.retriever, generator=self.generator, decision_model=self.decider,
            rewriter=self.rewriter, intro_store=self.store,
            observer=lambda kind, data: self.observations.append((kind, data)),
        )

    async def collect(self, context=None, question="이 작품에 대해 설명해 주세요.", **kwargs):
        return [event async for event in self.service.stream_answer(
            self.context if context is None else context, question, **kwargs,
        )]

    async def test_default_and_false_keep_live_behavior_even_for_intro_question(self):
        # 저장 파일에 의존하지 않는 기존 두 인자 호출도 유지합니다.
        self.service.intro_store = None
        with patch("glance_core.rag.service.load_precomputed_intros", side_effect=AssertionError("unexpected load")):
            implicit = await self.collect()
            explicit = await self.collect(is_auto_commentary=False)
        self.assertEqual(implicit, explicit)
        self.assertEqual(len(self.decider.calls), 2)
        self.assertEqual(len(self.retriever.calls), 2)
        self.assertEqual(len(self.generator.calls), 2)
        self.assertFalse(any(kind == "auto_commentary" for kind, _ in self.observations))

    async def test_optional_prepared_summary_preserves_old_rows_and_skips_generation(self):
        options = dict(is_auto_commentary=True, include_display_summary=True)
        old_events = await self.collect(**options)
        self.assertEqual(old_events[1:], [TextDelta(self.row["text"])])
        summary = "건물 지붕을 덮는 데 쓴 고려 시대 청자 기와입니다."
        self.service.intro_store = PrecomputedIntroStore.from_jsonl(json.dumps({
            **self.row, "display_summary": summary,
        }))
        current_events = await self.collect(**options)
        self.assertEqual(current_events, [*old_events, DisplaySummary(self.context.artwork.title, summary)])
        self.assertEqual(await self.collect(is_auto_commentary=True), old_events)
        self.assertEqual(self.generator.calls, [])
        self.assertEqual(self.retriever.calls, [])

    async def test_hit_returns_core_events_without_any_external_stage(self):
        room = SimpleNamespace(resolve=AsyncMock(side_effect=AssertionError("unexpected room lookup")))
        self.service.room_resolver = room
        original = self.context.SerializeToString()
        # Vision 제목 누락이나 이전 대화가 있어도 명시한 작품 ID의 소개문을 사용합니다.
        self.context.artwork.title = ""
        self.context.recent_dialogue.add(role=common_pb2.DIALOGUE_ROLE_ASSISTANT, text="이전 작품의 답변")
        snapshot = self.context.SerializeToString()
        events = await self.collect(is_auto_commentary=True)
        self.assertIs(type(events[0]), SourcesFound)
        self.assertEqual(events[1:], [TextDelta(self.row["text"])])
        self.assertEqual(self.context.SerializeToString(), snapshot)
        self.assertNotEqual(original, snapshot)
        self.assertEqual(self.decider.calls, [])
        self.assertEqual(self.rewriter.calls, [])
        self.assertEqual(self.retriever.calls, [])
        self.assertEqual(self.generator.calls, [])
        room.resolve.assert_not_awaited()
        self.assertEqual(self.observations[0][0], "auto_commentary")
        self.assertEqual(self.observations[0][1]["origin"], "precomputed")
        self.assertEqual(self.observations[0][1]["intro_version"], "v1")
        self.assertFalse(any(kind == "retrieval" for kind, _ in self.observations))

    async def test_sources_are_fresh_and_core_text_consumer_receives_full_intro(self):
        events = await self.collect(is_auto_commentary=True)
        events[0].sources.clear()
        seen_sources = []
        texts = [text async for text in text_deltas(
            self.service.stream_answer(self.context, "소개", is_auto_commentary=True),
            lambda: self.fail("unexpected insufficient evidence"), seen_sources.extend,
        )]
        self.assertEqual(texts, [self.row["text"]])
        self.assertEqual(len(seen_sources), 1)

    async def test_missing_artwork_or_language_falls_back_without_cross_language_substitution(self):
        for language in ("en-US", "ko-KR"):
            with self.subTest(language=language):
                self.context.language = language
                if language == "ko-KR":
                    self.context.artwork.artwork_id = "art-2"
                    self.service.resolver = StaticArtworkResolver({"art-2": ("759_9256",)})
                events = await self.collect(is_auto_commentary=True)
                self.assertNotIn(TextDelta(self.row["text"]), events)
                self.assertEqual(self.generator.calls[-1][0].language, language)
                self.assertEqual(self.generator.calls[-1][1].status, RetrievalStatus.FOUND)
        self.assertEqual(len(self.retriever.calls), 2)

    async def test_intro_miss_distinguishes_unconfirmed_and_unmapped(self):
        for artwork_id in ("", "UNKNOWN"):
            with self.subTest(artwork_id=artwork_id):
                events = await self.collect(make_context(artwork_id), is_auto_commentary=True, include_display_summary=True)
                self.assertEqual(events, [ArtworkIdentificationRequired()])
        self.assertEqual(self.generator.calls, [])
        events = await self.collect(make_context("unmapped"), is_auto_commentary=True)
        self.assertTrue(events and all(isinstance(event, TextDelta) for event in events))
        self.assertEqual(self.generator.calls[0][1].reason, "unmapped_artwork")
        self.assertEqual(self.retriever.calls, [])

    async def test_changed_kb_mapping_does_not_serve_old_intro(self):
        self.service.resolver = StaticArtworkResolver({"art-1": ("new-record",)})
        self.retriever.evidence = (make_evidence(record_id="new-record"),)
        events = await self.collect(is_auto_commentary=True)
        self.assertNotIn(TextDelta(self.row["text"]), events)
        self.assertEqual(self.observations[0][1]["reason"], "record_mapping_changed")
        self.assertEqual(len(self.generator.calls), 1)

    async def test_validation_and_empty_question_are_not_bypassed(self):
        self.assertEqual(await self.collect(common_pb2.TurnContext(), "  ", is_auto_commentary=True), [])
        for value in (None, 1, "true"):
            with self.subTest(flag=value), self.assertRaises(TypeError):
                await self.collect(is_auto_commentary=value)
        with self.assertRaises(TypeError):
            await self.collect({}, is_auto_commentary=True)
        with self.assertRaises(TypeError):
            await self.collect(question=None, is_auto_commentary=True)
        for field in ("session_id", "turn_id"):
            context = make_context()
            if field == "session_id":
                context.ref.metadata.session_id = ""
            else:
                context.ref.turn_id = ""
            with self.subTest(field=field), self.assertRaises(ValueError):
                await self.collect(context, is_auto_commentary=True)
        self.assertEqual(self.generator.calls, [])

    async def test_early_close_does_not_start_live_work(self):
        stream = self.service.stream_answer(self.context, "소개", is_auto_commentary=True)
        self.assertIsInstance(await anext(stream), SourcesFound)
        await stream.aclose()
        with self.assertRaises(StopAsyncIteration):
            await anext(stream)
        self.assertEqual(self.generator.calls, [])

    async def test_invalid_asset_propagates_instead_of_silently_generating(self):
        self.service.intro_store = None
        with patch("glance_core.rag.service.load_precomputed_intros", side_effect=RagConfigurationError("bad asset")):
            with self.assertRaises(RagConfigurationError):
                await self.collect(is_auto_commentary=True)
        self.assertEqual(self.generator.calls, [])


if __name__ == "__main__":
    unittest.main()
