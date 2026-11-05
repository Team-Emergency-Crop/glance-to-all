"""DB/API 없이 검색 분기·작품 범위·결합·재정렬·취소 계약을 검증한다."""

import asyncio
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from glance_core.rag.config import RagConfigurationError, RagSettings
from glance_core.rag.retriever import ConfigurableRetriever, StaticArtworkResolver, reciprocal_rank_fusion
from glance_core.rag.schemas import Evidence, RagAdapterError, RetrievalScope


def evidence(chunk_id: str, *, records: tuple[str, ...] = ("record-1",), score: float = 0.8) -> Evidence:
    """출처 URL이 없는 백과사전 자료도 정상 근거로 사용하는 fixture."""
    return Evidence(
        chunk_id=chunk_id, parent_doc_id="doc-" + chunk_id,
        text="자료에 기록된 설명입니다.", title="청자 기와", doc_type="exhibit",
        source="박물관", source_url=None, record_ids=records, score=score,
    )


def settings(**overrides) -> RagSettings:
    """작은 벡터와 후보 수로 실제 경로를 확인하며 모델을 호출하지 않는다."""
    return replace(RagSettings(embedding_dimensions=2, final_k=2), **overrides)


class RetrieverTest(unittest.IsolatedAsyncioTestCase):
    """선택한 경로의 호출과 최종 근거에 대한 동작 테스트."""

    def setUp(self):
        """각 테스트마다 독립적인 범위·공급자 대역을 구성한다."""
        self.scope = RetrievalScope("artwork-1", ("record-1",))
        self.embedder = SimpleNamespace(embed=AsyncMock(return_value=[0.5, 0.1]))
        self.dense = SimpleNamespace(search=AsyncMock(return_value=[evidence("a"), evidence("b"), evidence("c")]))
        self.bm25 = SimpleNamespace(search=AsyncMock(return_value=[evidence("b"), evidence("c"), evidence("a")]))

    async def test_dense_only_uses_embedding_and_dense_with_same_scope(self):
        """Dense 모드에서는 BM25와 비활성 reranker를 호출하지 않는다."""
        reranker = SimpleNamespace(rerank=AsyncMock())
        retriever = ConfigurableRetriever(
            settings(), embedder=self.embedder, dense_store=self.dense,
            bm25_store=self.bm25, reranker=reranker,
        )
        rows = await retriever.retrieve("  기와의 용도  ", self.scope)
        self.assertEqual([row.chunk_id for row in rows], ["a", "b"])
        self.assertEqual(rows[0].source, "박물관")
        self.assertIsNone(rows[0].source_url)
        self.embedder.embed.assert_awaited_once_with("기와의 용도")
        self.dense.search.assert_awaited_once_with((0.5, 0.1), self.scope, 20)
        self.bm25.search.assert_not_awaited()
        reranker.rerank.assert_not_awaited()

    async def test_bm25_only_does_not_require_or_call_embedder(self):
        """BM25는 Dense 어댑터 없이 동작하고 원래 검색 문자열을 사용한다."""
        retriever = ConfigurableRetriever(settings(retrieval_mode="bm25"), bm25_store=self.bm25)
        rows = await retriever.retrieve("기와의 용도", self.scope)
        self.assertEqual([row.chunk_id for row in rows], ["b", "c"])
        self.bm25.search.assert_awaited_once_with("기와의 용도", self.scope, 20)

    async def test_embedding_and_dense_search_have_separate_sequential_timings(self):
        events, now = [], [10.0]

        async def embed(query):
            now[0] += 2.5
            return [0.5, 0.1]

        async def search(vector, scope, limit):
            now[0] += 0.025
            return [evidence("a")]

        self.embedder.embed.side_effect = embed
        self.dense.search.side_effect = search
        retriever = ConfigurableRetriever(settings(), embedder=self.embedder, dense_store=self.dense,
            observer=lambda kind, data: events.append((kind, data)))
        # trace가 사용하는 시계만 바꾸며 asyncio의 시계는 그대로 둡니다.
        with patch("glance_core.rag.trace.time", SimpleNamespace(monotonic=lambda: now[0])):
            rows = await retriever.retrieve("질문", self.scope)
        boundaries = [(kind, data) for kind, data in events if kind.startswith("stage_")]
        self.assertEqual(boundaries, [
            ("stage_started", {"stage": "embedding"}),
            ("stage_finished", {"stage": "embedding", "status": "completed", "duration_ms": 2500.0}),
            ("stage_started", {"stage": "dense_search"}),
            ("stage_finished", {"stage": "dense_search", "status": "completed", "duration_ms": 25.0}),
        ])
        self.assertEqual([row.chunk_id for row in rows], ["a"])
        self.embedder.embed.assert_awaited_once()
        self.dense.search.assert_awaited_once()

    async def test_invalid_embedding_finishes_with_error_without_starting_search_timer(self):
        events = []
        self.embedder.embed.return_value = [0, 0]
        retriever = ConfigurableRetriever(settings(), embedder=self.embedder, dense_store=self.dense,
            observer=lambda kind, data: events.append((kind, data)))
        with self.assertRaises(RagAdapterError):
            await retriever.retrieve("질문", self.scope)
        self.assertEqual([(k, d["stage"]) for k, d in events],
                         [("stage_started", "embedding"), ("stage_finished", "embedding")])
        self.assertEqual(events[-1][1]["status"], "error")
        self.dense.search.assert_not_awaited()

    async def test_dense_search_failure_preserves_successful_embedding_time(self):
        events = []
        self.dense.search.side_effect = RagAdapterError("검색 오류")
        retriever = ConfigurableRetriever(settings(), embedder=self.embedder, dense_store=self.dense,
            observer=lambda kind, data: events.append((kind, data)))
        with self.assertRaisesRegex(RagAdapterError, "검색 오류"):
            await retriever.retrieve("질문", self.scope)
        finished = [d for k, d in events if k == "stage_finished"]
        self.assertEqual([(d["stage"], d["status"]) for d in finished],
                         [("embedding", "completed"), ("dense_search", "error")])

    async def test_cancellation_closes_the_active_retrieval_substage(self):
        for stage in ("embedding", "dense_search"):
            with self.subTest(stage=stage):
                events, started, stopped = [], asyncio.Event(), asyncio.Event()

                async def blocked(*args):
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        stopped.set()

                self.embedder.embed.side_effect = blocked if stage == "embedding" else None
                self.dense.search.side_effect = blocked if stage == "dense_search" else None
                retriever = ConfigurableRetriever(settings(), embedder=self.embedder, dense_store=self.dense,
                    observer=lambda kind, data: events.append((kind, data)))
                task = asyncio.create_task(retriever.retrieve("질문", self.scope))
                await asyncio.wait_for(started.wait(), timeout=1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(stopped.is_set())
                self.assertEqual(events[-1][0], "stage_finished")
                self.assertEqual(events[-1][1]["stage"], stage)
                self.assertEqual(events[-1][1]["status"], "cancelled")

    async def test_hybrid_rrf_uses_same_scope_and_deduplicates(self):
        """두 검색기의 원점수 크기와 무관하게 순위를 합쳐 B를 최상위로 둔다."""
        observations = []
        self.bm25.search.return_value = [
            evidence("b", score=100), evidence("c", score=80), evidence("a", score=30),
        ]
        retriever = ConfigurableRetriever(
            settings(retrieval_mode="hybrid", final_k=3),
            embedder=self.embedder, dense_store=self.dense, bm25_store=self.bm25,
            observer=lambda kind, data: observations.append((kind, data)),
        )
        rows = await retriever.retrieve("질문", self.scope)
        self.assertEqual([row.chunk_id for row in rows], ["b", "a", "c"])
        self.assertAlmostEqual(rows[0].score, 1 / 3 + 1 / 2)
        self.assertIs(self.dense.search.await_args.args[1], self.scope)
        self.assertIs(self.bm25.search.await_args.args[1], self.scope)
        branches = {data["branch"]: data["candidates"] for kind, data in observations if kind == "retrieval_branch"}
        self.assertEqual(branches["dense"][0]["score"], 0.8)
        self.assertEqual(branches["bm25"][0]["score"], 100)
        fusion = next(data for kind, data in observations if kind == "retrieval_fusion")
        self.assertEqual((fusion["rrf_k"], fusion["rank_base"]), (2, 0))
        self.assertEqual([row["chunk_id"] for row in fusion["candidates"]], ["b", "a", "c"])
        self.assertEqual([data["stage"] for kind, data in observations if kind == "stage_started"].count("fusion"), 1)

    async def test_reranks_wider_shortlist_before_final_limit(self):
        """최종 두 개로 자르기 전에 세 후보를 재정렬하여 C를 살릴 수 있다."""
        reranker = SimpleNamespace(rerank=AsyncMock(
            side_effect=lambda query, rows: [replace(rows[2], score=0.99), rows[0]],
        ))
        retriever = ConfigurableRetriever(
            settings(rerank_enabled=True, reranker_model="test", rerank_candidates=3),
            embedder=self.embedder, dense_store=self.dense, reranker=reranker,
        )
        rows = await retriever.retrieve("질문", self.scope)
        self.assertEqual([row.chunk_id for row in rows], ["c", "a"])
        self.assertEqual(len(reranker.rerank.await_args.args[1]), 3)
        self.assertEqual(rows[0].score, 0.99)

    async def test_empty_search_skips_reranker_and_returns_empty(self):
        """근거 없음은 정상적인 빈 결과이며 불필요한 재정렬을 하지 않는다."""
        self.dense.search.return_value = []
        reranker = SimpleNamespace(rerank=AsyncMock())
        retriever = ConfigurableRetriever(
            settings(rerank_enabled=True, reranker_model="test"),
            embedder=self.embedder, dense_store=self.dense, reranker=reranker,
        )
        self.assertEqual(await retriever.retrieve("질문", self.scope), ())
        reranker.rerank.assert_not_awaited()

    async def test_invalid_vectors_never_reach_store(self):
        """차원·유한수·영벡터 오류를 DB 호출 전에 발견한다."""
        retriever = ConfigurableRetriever(settings(), embedder=self.embedder, dense_store=self.dense)
        for vector in ([1], [0, 0], [float("nan"), 1], [float("inf"), 1], ["1", 2], [True, 1], "12"):
            with self.subTest(vector=vector):
                self.embedder.embed.return_value = vector
                with self.assertRaises(RagAdapterError):
                    await retriever.retrieve("질문", self.scope)
        self.dense.search.assert_not_awaited()

    async def test_wrong_artwork_result_is_contract_error(self):
        """작품 필터가 적용되지 않은 어댑터 결과를 조용히 받아들이지 않는다."""
        self.bm25.search.return_value = [evidence("foreign", records=("record-2",))]
        retriever = ConfigurableRetriever(settings(retrieval_mode="bm25"), bm25_store=self.bm25)
        with self.assertRaisesRegex(RagAdapterError, "범위"):
            await retriever.retrieve("질문", self.scope)

    async def test_shared_background_record_is_allowed(self):
        """여러 전시품과 연결된 background는 대상 record_id가 포함되면 유효하다."""
        row = replace(evidence("background", records=("record-2", "record-1")), doc_type="background")
        self.bm25.search.return_value = [row]
        retriever = ConfigurableRetriever(settings(retrieval_mode="bm25"), bm25_store=self.bm25)
        self.assertEqual(await retriever.retrieve("질문", self.scope), (row,))

    async def test_duplicate_search_results_do_not_inflate_rank(self):
        """같은 청크의 반복은 제거하고 첫 출현 순서를 유지한다."""
        self.dense.search.return_value = [evidence("a"), evidence("a", score=0.5), evidence("b")]
        retriever = ConfigurableRetriever(settings(), embedder=self.embedder, dense_store=self.dense)
        rows = await retriever.retrieve("질문", self.scope)
        self.assertEqual([row.chunk_id for row in rows], ["a", "b"])

    async def test_conflicting_payloads_across_searches_are_rejected(self):
        """같은 ID의 근거가 색인 사이에서 다르면 결합하지 않는다."""
        self.bm25.search.return_value = [replace(evidence("a"), text="변경된 설명")]
        retriever = ConfigurableRetriever(
            settings(retrieval_mode="hybrid"), embedder=self.embedder,
            dense_store=self.dense, bm25_store=self.bm25,
        )
        with self.assertRaisesRegex(RagAdapterError, "충돌"):
            await retriever.retrieve("질문", self.scope)

    async def test_reranker_cannot_create_modify_or_duplicate_evidence(self):
        """reranker는 점수와 순서만 바꾸며 본문·출처를 변조할 수 없다."""
        invalid_results = [
            [evidence("new")],
            [replace(evidence("a"), text="새로운 주장")],
            [replace(evidence("a"), source="다른 출처")],
            [evidence("a"), evidence("a")],
        ]
        for result in invalid_results:
            with self.subTest(result=result):
                reranker = SimpleNamespace(rerank=AsyncMock(return_value=result))
                retriever = ConfigurableRetriever(
                    settings(rerank_enabled=True, reranker_model="test"),
                    embedder=self.embedder, dense_store=self.dense, reranker=reranker,
                )
                with self.assertRaises(RagAdapterError):
                    await retriever.retrieve("질문", self.scope)

    async def test_hybrid_failure_cancels_other_search(self):
        """한 검색의 장애 이후 다른 검색 task가 백그라운드에 남지 않는다."""
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def blocked_embed(query):
            """취소 시 finally 진입 여부를 관찰하는 외부 호출 대역."""
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def broken_bm25(query, scope, limit):
            """다른 호출이 시작된 뒤 장애를 발생시킨다."""
            await started.wait()
            raise RuntimeError("BM25 unavailable")

        self.embedder.embed.side_effect = blocked_embed
        self.bm25.search.side_effect = broken_bm25
        retriever = ConfigurableRetriever(
            settings(retrieval_mode="hybrid"), embedder=self.embedder,
            dense_store=self.dense, bm25_store=self.bm25,
        )
        with self.assertRaisesRegex(RuntimeError, "BM25 unavailable"):
            await retriever.retrieve("질문", self.scope)
        self.assertTrue(cancelled.is_set())
        self.dense.search.assert_not_awaited()

    async def test_cancel_hybrid_propagates_and_cleans_both_tasks(self):
        """Core 턴 취소가 두 검색 호출 모두에 전달된다."""
        starts = [asyncio.Event(), asyncio.Event()]
        stops = [asyncio.Event(), asyncio.Event()]

        async def block(index):
            """시작과 종료를 알리는 취소 가능한 작업."""
            starts[index].set()
            try:
                await asyncio.Event().wait()
            finally:
                stops[index].set()

        async def embed(query):
            """Dense 경로의 임베딩 단계에서 대기한다."""
            await block(0)

        async def bm25(query, scope, limit):
            """BM25 경로에서 대기한다."""
            await block(1)

        self.embedder.embed.side_effect = embed
        self.bm25.search.side_effect = bm25
        retriever = ConfigurableRetriever(
            settings(retrieval_mode="hybrid"), embedder=self.embedder,
            dense_store=self.dense, bm25_store=self.bm25,
        )
        task = asyncio.create_task(retriever.retrieve("질문", self.scope))
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in starts)), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(all(event.is_set() for event in stops))

    async def test_timeout_is_not_reported_as_empty_evidence(self):
        """공급자 시간 초과는 빈 근거가 아닌 오류로 전파한다."""
        async def blocked(query, scope, limit):
            """시간 제한보다 오래 대기한다."""
            await asyncio.Event().wait()

        self.bm25.search.side_effect = blocked
        retriever = ConfigurableRetriever(
            settings(retrieval_mode="bm25", timeout_seconds=0.01), bm25_store=self.bm25,
        )
        with self.assertRaises(TimeoutError):
            await retriever.retrieve("질문", self.scope)

    def test_missing_selected_adapters_fail_at_construction(self):
        """선택한 경로가 다른 방식으로 조용히 fallback하지 않도록 한다."""
        cases = [
            (settings(), {}),
            (settings(retrieval_mode="bm25"), {"dense_store": self.dense, "embedder": self.embedder}),
            (settings(retrieval_mode="hybrid"), {"dense_store": self.dense, "embedder": self.embedder}),
            (settings(rerank_enabled=True, reranker_model="test"), {"dense_store": self.dense, "embedder": self.embedder}),
        ]
        for config, adapters in cases:
            with self.subTest(config=config):
                with self.assertRaises(RagConfigurationError):
                    ConfigurableRetriever(config, **adapters)


class MappingAndFusionTest(unittest.TestCase):
    """카탈로그 매핑과 결합의 결정성을 검증한다."""

    def test_mapping_is_explicit_and_copies_records(self):
        """입력 카탈로그 변경은 이미 구성한 resolver에 영향을 주지 않는다."""
        records = ["record-1"]
        resolver = StaticArtworkResolver({"artwork-1": records})
        records.append("record-2")
        self.assertEqual(resolver.resolve("artwork-1"), RetrievalScope("artwork-1", ("record-1",)))
        self.assertIsNone(resolver.resolve("record-1"))

    def test_invalid_mapping_is_rejected(self):
        """문자열을 ID 배열로 잘못 해석하거나 빈 범위를 만들지 않는다."""
        for mapping in ({"": ["r"]}, {"a": "r"}, {"a": []}, {"a": ["r", "r"]}):
            with self.subTest(mapping=mapping):
                with self.assertRaises(RagConfigurationError):
                    StaticArtworkResolver(mapping)

    def test_rrf_ties_are_stable_and_duplicate_votes_are_ignored(self):
        """동점은 chunk_id로 결정하며 한 목록의 중복을 추가 득표로 세지 않는다."""
        result = reciprocal_rank_fusion(
            [[evidence("b"), evidence("b"), evidence("a")], [evidence("a"), evidence("b")]], k=2,
        )
        self.assertEqual([row.chunk_id for row in result], ["a", "b"])
        self.assertAlmostEqual(result[0].score, 1 / 2 + 1 / 3)


if __name__ == "__main__":
    unittest.main()
