"""공통 조립 경로의 HTTP 경계·Core 이벤트·클라이언트 수명을 네트워크 없이 검사합니다."""

import asyncio
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from glance_core.rag import RagConfigurationError, SourcesFound, TextDelta, open_rag
from glance_core.rag.prompt import REWRITE_INSTRUCTIONS
from glance_core.rag.runtime import build_rag_service
from glance_core.rag.schemas import RagAdapterError
from glance_core.rag.tests.fakes import make_context
from glance_core.rag.tests.test_adapters import (
    ByteStream, ROOM_FILTER, bm25_collection_info, collection_info, decision_response, event_bytes, payload, settings,
)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings = settings(decision_api_key="")
        self.mapping = {"art-1": ["record-1"]}
        self.requests = []
        self.empty = False
        self.fail_path = None
        self.block_path = None
        self.waiting = asyncio.Event()
        self.response_stream = None
        self.bm25_ready = True
        self.lexical_processor = SimpleNamespace(query_text_async=AsyncMock(side_effect=lambda query: query))
        self.processor_patch = patch("glance_core.rag.runtime.KiwiTextProcessor", return_value=self.lexical_processor)
        self.processor_factory = self.processor_patch.start()
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))
        self.client_patch = patch("glance_core.rag.runtime.httpx.AsyncClient", return_value=self.client)
        self.client_factory = self.client_patch.start()

    async def asyncTearDown(self):
        self.processor_patch.stop()
        self.client_patch.stop()
        await self.client.aclose()

    async def handle(self, request):
        self.requests.append(request)
        path = request.url.path
        if path == self.block_path:
            self.waiting.set()
            await asyncio.Event().wait()
        if path == self.fail_path:
            return httpx.Response(503, json={"error": {"message": "private-provider-detail"}})
        if request.method == "GET":
            return httpx.Response(200, json=bm25_collection_info() if self.bm25_ready else collection_info())
        if path == "/v1/embeddings":
            return httpx.Response(200, json={"model": self.settings.embedding_model,
                "data": [{"index": 0, "embedding": [1, 0]}]})
        if path.endswith("/points/query"):
            points = [] if self.empty else [{"payload": payload(), "score": 0.8}]
            return httpx.Response(200, json={"result": {"points": points}})
        if path.endswith("/points/scroll"):
            return httpx.Response(200, json={"result": {"points": [{"payload": payload()}], "next_page_offset": None}})
        if path == "/v1/systemone":
            return httpx.Response(200, json=decision_response())
        if path == "/v1/responses":
            body = json.loads(request.content)
            text = "재작성한 검색 질문" if body["instructions"] == REWRITE_INSTRUCTIONS else "테스트 답변입니다."
            stream = self.response_stream or ByteStream([
                event_bytes({"type": "response.output_text.delta", "delta": text}),
                event_bytes({"type": "response.completed", "response": {"status": "completed"}}),
            ])
            return httpx.Response(200, stream=stream)
        self.fail(f"예상하지 않은 요청 경로: {path}")

    def open(self, **changes):
        return open_rag(self.mapping, settings=replace(self.settings, **changes))

    def build(self, **changes):
        return build_rag_service(replace(self.settings, **changes), client=self.client,
                                 artwork_to_record_ids=self.mapping, lexical_processor=self.lexical_processor)

    async def collect(self, service, artwork_id="art-1"):
        return [event async for event in service.stream_answer(make_context(artwork_id), "어떤 작품인가요?")]

    async def test_public_runtime_returns_core_events_and_reuses_client(self):
        async with self.open() as service:
            self.assertEqual([r.method for r in self.requests], ["GET"])
            # Core가 넘긴 카탈로그 사본을 사용합니다.
            self.mapping["art-1"].append("unrelated-record")
            for _ in range(2):
                events = await self.collect(service)
                self.assertIsInstance(events[0], SourcesFound)
                self.assertTrue(events[0].sources)
                self.assertTrue(all(isinstance(e, TextDelta) for e in events[1:]))
                self.assertEqual("".join(e.text for e in events[1:]), "테스트 답변입니다.")
            self.assertFalse(self.client.is_closed)
        self.assertTrue(self.client.is_closed)
        self.client_factory.assert_called_once()
        searches = [json.loads(r.content) for r in self.requests if r.url.path.endswith("/points/query")]
        self.assertTrue(all(r["filter"] == ROOM_FILTER for r in searches))
        self.assertFalse(any(r.url.host == "api.typesafe.ai" for r in self.requests))

    async def test_public_runtime_reads_environment_when_settings_omitted(self):
        with patch.dict("os.environ", {"RAG_EMBEDDING_API_KEY": "embedding-key",
                "RAG_LLM_API_KEY": "llm-key", "RAG_EMBEDDING_DIMENSIONS": "2"}, clear=True):
            async with open_rag(self.mapping) as service:
                self.assertEqual(service.settings.embedding_api_key, "embedding-key")
                self.assertIsNone(service.decision_model)
                self.assertIsNone(service.rewriter)
        self.assertTrue(self.client.is_closed)

    async def test_public_runtime_rejects_nonbaseline_before_client_creation(self):
        for changes in ({"retrieval_policy": "conditional"}, {"rewrite_mode": "always"},
                        {"rewrite_mode": "conditional"},
                        {"rerank_enabled": True, "reranker_model": "unused"}):
            with self.subTest(changes=changes), self.assertRaisesRegex(RagConfigurationError, "기준선"):
                async with self.open(**changes):
                    self.fail("다른 실행 정책을 기준선으로 조용히 바꾸면 안 됩니다")
        self.client_factory.assert_not_called()
        self.assertEqual(self.requests, [])

    async def test_build_validates_keys_mapping_and_modes_without_network(self):
        cases = [
            (self.settings, {}), (self.settings, {"art-1": "record-1"}),
            (replace(self.settings, embedding_api_key=""), self.mapping),
            (replace(self.settings, llm_api_key="  "), self.mapping),
            (replace(self.settings, retrieval_policy="conditional"), self.mapping),
            (replace(self.settings, retrieval_mode="hybrid", embedding_api_key=""), self.mapping),
            (replace(self.settings, rerank_enabled=True, reranker_model="unused"), self.mapping),
        ]
        for config, mapping in cases:
            with self.subTest(config=config, mapping=mapping), self.assertRaises(RagConfigurationError):
                build_rag_service(config, client=self.client, artwork_to_record_ids=mapping)
            self.assertFalse(self.client.is_closed)
        self.assertEqual(self.requests, [])
        await self.client.aclose()
        with self.assertRaisesRegex(RagConfigurationError, "열린 HTTP"):
            self.build()

    async def test_bm25_without_embedding_key_returns_core_events_and_reuses_processor(self):
        async with self.open(retrieval_mode="bm25", embedding_api_key="", embedding_dimensions=999) as service:
            for _ in range(2):
                events = await self.collect(service)
                self.assertIsInstance(events[0], SourcesFound)
                self.assertEqual("".join(event.text for event in events[1:]), "테스트 답변입니다.")
            self.assertFalse(self.client.is_closed)
        self.assertTrue(self.client.is_closed)
        self.processor_factory.assert_called_once()
        self.assertEqual(self.lexical_processor.query_text_async.await_count, 2)
        self.assertFalse(any(request.url.path == "/v1/embeddings" for request in self.requests))
        queries = [json.loads(request.content) for request in self.requests if request.url.path.endswith("/points/query")]
        self.assertTrue(all(query["using"] == "bm25_text" for query in queries))

    async def test_hybrid_checks_both_indexes_and_calls_dense_and_bm25(self):
        async with self.open(retrieval_mode="hybrid") as service:
            self.assertEqual([request.method for request in self.requests], ["GET", "GET"])
            events = await self.collect(service)
            self.assertIsInstance(events[0], SourcesFound)
            self.assertEqual(len(events[0].sources), 1)  # 같은 청크의 두 검색 결과는 한 근거로 합친다.
        queries = [json.loads(request.content) for request in self.requests if request.url.path.endswith("/points/query")]
        self.assertEqual(len(queries), 2)
        self.assertEqual(sum("using" in query for query in queries), 1)
        self.assertEqual(sum(request.url.path == "/v1/embeddings" for request in self.requests), 1)
        self.assertTrue(all(query["filter"] == ROOM_FILTER for query in queries))

    async def test_bm25_missing_index_fails_before_query_or_generation(self):
        self.bm25_ready = False
        with self.assertRaisesRegex(RagAdapterError, "BM25"):
            async with self.open(retrieval_mode="bm25", embedding_api_key=""):
                self.fail("준비되지 않은 BM25 인덱스를 사용하면 안 됩니다")
        self.assertEqual([request.method for request in self.requests], ["GET"])
        self.lexical_processor.query_text_async.assert_not_awaited()
        self.assertTrue(self.client.is_closed)

    async def test_dense_does_not_require_bm25_contract_or_initialize_kiwi(self):
        self.bm25_ready = False
        with patch("glance_core.rag.adapters.get_bm25_contract", side_effect=AssertionError("must not read BM25 contract")):
            async with self.open() as service:
                await self.collect(service)
        self.processor_factory.assert_not_called()

    async def test_configuration_failure_closes_owned_client_without_network(self):
        with self.assertRaisesRegex(RagConfigurationError, "RAG_LLM_API_KEY"):
            async with self.open(llm_api_key=""):
                self.fail("필수 키가 없으면 서비스를 반환하면 안 됩니다")
        self.assertTrue(self.client.is_closed)
        self.assertEqual(self.requests, [])

    async def test_collection_failure_closes_client_before_yield(self):
        self.fail_path = "/collections/glance_text_v1"
        with self.assertRaisesRegex(RagAdapterError, "HTTP 503"):
            async with self.open():
                self.fail("DB 연결 실패를 숨기면 안 됩니다")
        self.assertTrue(self.client.is_closed)

    async def test_collection_contract_mismatch_closes_client(self):
        with self.assertRaises(RagAdapterError):
            async with self.open(embedding_dimensions=3):
                self.fail("색인 차원이 다르면 서비스를 반환하면 안 됩니다")
        self.assertTrue(self.client.is_closed)

    async def test_startup_timeout_closes_client(self):
        self.block_path = "/collections/glance_text_v1"
        with self.assertRaises(TimeoutError):
            async with self.open(timeout_seconds=0.02):
                self.fail("collection 검사 전체 시간을 제한해야 합니다")
        self.assertTrue(self.client.is_closed)

    async def test_startup_cancellation_closes_client(self):
        self.block_path = "/collections/glance_text_v1"

        async def start():
            async with self.open():
                self.fail("초기화 취소 후 서비스를 반환하면 안 됩니다")

        task = asyncio.create_task(start())
        await asyncio.wait_for(self.waiting.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.client.is_closed)

    async def test_body_exception_closes_client_and_propagates(self):
        with self.assertRaisesRegex(RuntimeError, "caller failure"):
            async with self.open():
                raise RuntimeError("caller failure")
        self.assertTrue(self.client.is_closed)

    async def test_body_cancellation_closes_client_and_propagates(self):
        async def use():
            async with self.open():
                self.waiting.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(use())
        await asyncio.wait_for(self.waiting.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.client.is_closed)

    async def test_empty_and_unconfirmed_and_unmapped_are_distinct_generation_inputs(self):
        self.empty = True
        async with self.open() as service:
            for artwork, status, reason in (("art-1", "empty", None),
                    ("UNKNOWN", "unavailable", "unconfirmed_artwork"),
                    ("unregistered", "unavailable", "unmapped_artwork")):
                with self.subTest(artwork=artwork):
                    start = len(self.requests)
                    events = await self.collect(service, artwork)
                    self.assertTrue(events)
                    self.assertTrue(all(isinstance(e, TextDelta) for e in events))
                    sent = json.loads(self.requests[-1].content)
                    data = json.loads(sent["input"])
                    self.assertEqual(data["retrieval"]["status"], status)
                    self.assertEqual(data["retrieval"]["reason"], reason)
                    if status == "empty":
                        self.assertEqual(data["retrieval"]["scope"]["record_ids"], ["record-1"])
                        self.assertEqual(data["retrieval"]["scope"]["room"], {"gallery": "중·근세관", "room": "고려1"})
                    else:
                        self.assertNotIn("scope", data["retrieval"])
                    self.assertEqual(data["evidence"], [])
                    if artwork != "art-1":
                        self.assertEqual([r.url.path for r in self.requests[start:]], ["/v1/responses"])

    async def test_search_and_generation_failure_propagate_without_success_fallback(self):
        async with self.open() as service:
            for path in ("/v1/embeddings", "/collections/glance_text_v1/points/query", "/v1/responses"):
                self.fail_path = path
                received = []
                with self.subTest(path=path), self.assertRaises(RagAdapterError) as raised:
                    async for event in service.stream_answer(make_context(), "질문"):
                        received.append(event)
                self.assertNotIn("private-provider-detail", str(raised.exception))
                self.assertFalse(any(isinstance(e, TextDelta) for e in received))
                self.assertFalse(self.client.is_closed)

    async def test_turn_cancel_and_early_close_release_response_but_keep_client(self):
        async with self.open() as service:
            for cancel in (True, False):
                with self.subTest(cancel=cancel):
                    self.response_stream = ByteStream([event_bytes({
                        "type": "response.output_text.delta", "delta": "부분 답변"})], block=True)
                    stream = service.stream_answer(make_context(), "질문")
                    self.assertIsInstance(await anext(stream), SourcesFound)
                    self.assertIsInstance(await anext(stream), TextDelta)
                    if cancel:
                        task = asyncio.create_task(anext(stream))
                        await asyncio.wait_for(self.response_stream.waiting.wait(), 1)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    await stream.aclose()
                    self.assertTrue(self.response_stream.closed)
                    self.assertFalse(self.client.is_closed)
            self.response_stream = None
            self.assertIsInstance((await self.collect(service))[0], SourcesFound)

    async def test_build_supports_always_rewrite_without_jev_and_keeps_borrowed_client(self):
        service = self.build(rewrite_mode="always")
        self.assertEqual(self.requests, [])
        events = await self.collect(service)
        self.assertIsInstance(events[0], SourcesFound)
        embedding = next(json.loads(r.content) for r in self.requests if r.url.path == "/v1/embeddings")
        self.assertEqual(embedding["input"], ["재작성한 검색 질문"])
        self.assertFalse(any(r.url.host == "api.typesafe.ai" for r in self.requests))
        self.assertFalse(self.client.is_closed)

    async def test_build_keeps_observers_separate_and_connects_conditional_decision(self):
        observations = [[], []]
        for index, policy in enumerate(("always", "conditional")):
            service = build_rag_service(
                replace(self.settings, retrieval_policy=policy, rewrite_mode="conditional" if index else "off",
                        decision_api_key="decision-key" if index else ""),
                client=self.client, artwork_to_record_ids=self.mapping,
                observer=lambda kind, data, target=observations[index]: target.append((kind, data)),
            )
            await self.collect(service)
        self.assertEqual([kind for kind, _ in observations[0]],
                         [kind for kind, data in observations[1] if data.get("stage") != "routing"])
        self.assertFalse(any(data.get("stage") == "routing" for _, data in observations[0]))
        self.assertEqual([(kind, data.get("status")) for kind, data in observations[1]
                          if data.get("stage") == "routing"],
                         [("stage_started", None), ("stage_finished", "completed")])
        self.assertEqual(next(data for kind, data in observations[0] if kind == "decision")["status"], "skipped")
        self.assertEqual(next(data for kind, data in observations[1] if kind == "decision")["status"], "applied")
        self.assertEqual(sum(r.url.host == "api.typesafe.ai" for r in self.requests), 1)
        self.assertFalse(self.client.is_closed)


if __name__ == "__main__":
    unittest.main()
