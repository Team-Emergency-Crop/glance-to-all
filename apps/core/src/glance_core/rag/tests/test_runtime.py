"""공통 조립 경로의 HTTP 경계·Core 이벤트·클라이언트 수명을 네트워크 없이 검사합니다."""

import asyncio
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import httpx

from glance.v1 import common_pb2

from glance_core.rag import ArtworkIdentificationRequired, DisplaySummary, RagConfigurationError, SourcesFound, TextDelta, open_rag
from glance_core.rag.adapters import QdrantRoomScopeResolver
from glance_core.rag.prompt import ANSWER_INSTRUCTIONS_FEW_SHOT, REWRITE_INSTRUCTIONS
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
        self.exhibit_chunks = [payload()]
        self.requests = []
        self.empty = False
        self.fail_path = None
        self.block_path = None
        self.waiting = asyncio.Event()
        self.response_stream = None
        self.bm25_ready = True
        self.decision_body = decision_response()
        self.lexical_processor = SimpleNamespace(query_text_async=AsyncMock(side_effect=lambda query: query))
        self.processor_patch = patch("glance_core.rag.lexical.KiwiTextProcessor", return_value=self.lexical_processor)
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
            filters = json.loads(request.content)["filter"]["must"]
            records = next(f["match"]["any"] for f in filters if f.get("key") == "metadata.record_ids")
            points = [{"payload": chunk} for chunk in self.exhibit_chunks
                      if set(records).intersection(chunk["metadata"]["record_ids"])]
            return httpx.Response(200, json={"result": {"points": points, "next_page_offset": None}})
        if path == "/v1/systemone":
            return httpx.Response(200, json=self.decision_body)
        if path == "/v2/rerank":
            return httpx.Response(200, json={"results": [{"index": 0}]})
        if path == "/v1/responses":
            body = json.loads(request.content)
            text = "재작성한 검색 질문" if body.get("instructions") == REWRITE_INSTRUCTIONS else "테스트 답변입니다."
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

    async def collect(self, service, artwork_id="art-1", **turn_options):
        return [event async for event in service.stream_answer(make_context(artwork_id), "어떤 작품인가요?", **turn_options)]

    async def test_public_runtime_returns_core_events_and_reuses_client(self):
        async with self.open() as service:
            self.assertEqual([r.method for r in self.requests], ["GET"])
            # Core가 넘긴 카탈로그 사본을 사용합니다.
            self.mapping["art-1"].append("unrelated-record")
            for _ in range(2):
                events = await self.collect(service)
                self.assertEqual(json.loads(self.requests[-1].content)["input"][0]["content"][0]["text"], ANSWER_INSTRUCTIONS_FEW_SHOT)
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

    async def test_optional_startup_prewarm_runs_once_and_failure_allows_live_answers(self):
        with patch("glance_core.rag.runtime.OpenAITextModel.prewarm", new_callable=AsyncMock,
                   side_effect=RagAdapterError("예열 실패")) as prewarm:
            async with self.open(retrieval_mode="dense", generation_prewarm=True) as service:
                events = await self.collect(service)
                self.assertTrue(any(isinstance(event, TextDelta) for event in events))
                prewarm.assert_awaited_once()

    async def test_public_runtime_reads_environment_when_settings_omitted(self):
        with patch.dict("os.environ", {"RAG_EMBEDDING_API_KEY": "embedding-key",
                "RAG_LLM_API_KEY": "llm-key", "RAG_DECISION_API_KEY": "decision-key",
                "RAG_EMBEDDING_DIMENSIONS": "2", "RAG_RERANK_ENABLED": "true"}, clear=True):
            async with open_rag(self.mapping) as service:
                self.assertFalse(service.settings.rerank_enabled)
                self.assertEqual(service.settings.embedding_api_key, "embedding-key")
                self.assertEqual(service.settings.retrieval_policy.value, "conditional")
                self.assertEqual(service.settings.rewrite_mode.value, "conditional")
                self.assertIsNotNone(service.decision_model)
                self.assertIsNotNone(service.rewriter)
        self.assertTrue(self.client.is_closed)

    async def test_public_runtime_pins_current_artwork_across_turns(self):
        self.mapping["art-2"] = ["record-2"]
        self.exhibit_chunks = [
            dict(payload(f"desc-{record}", record_id=record), parent_doc_id=f"exhibit:{record}:description")
            for record in ("record-1", "record-2")
        ]
        async with self.open(final_k=1) as service:
            for version, artwork in enumerate(("art-1", "art-2", "art-1"), 1):
                with self.subTest(turn=version, artwork=artwork):
                    context = make_context(artwork, turn_id=f"turn-{version}")
                    context.ref.artwork_context_version = version
                    events = [event async for event in service.stream_answer(context, "어떤 작품인가요?")]
                    pinned_id = f"desc-{self.mapping[artwork][0]}"
                    prompt = json.loads(json.loads(self.requests[-1].content)["input"][-1]["content"])
                    self.assertEqual([(item["chunk_id"], item["origin"]) for item in prompt["evidence"]],
                                     [(pinned_id, "pinned_description"), ("chunk-a", "retrieval")])
                    self.assertIsInstance(events[0], SourcesFound)
                    self.assertEqual(len(events[0].sources), 2)
                    self.assertIn(pinned_id, events[0].sources[0])
                    self.assertIn("chunk-a", events[0].sources[1])
                    search = next(r for r in reversed(self.requests) if r.url.path.endswith("/points/query"))
                    self.assertEqual(json.loads(search.content)["filter"]["must_not"],
                                     [{"key": "chunk_id", "match": {"any": [pinned_id]}}])

    async def test_public_runtime_serves_packaged_intro_without_turn_http_calls(self):
        # 기동 시 collection 검사는 유지하고, 적중한 턴에서만 외부 호출을 생략합니다.
        mapping = {"760_27001": ("760_27001",)}
        config = replace(self.settings, retrieval_mode="dense")
        async with open_rag(mapping, settings=config) as service:
            self.assertEqual([request.method for request in self.requests], ["GET"])
            self.requests.clear()
            events = [event async for event in service.stream_answer(
                make_context("760_27001"), "이 작품에 대해 설명해 주세요.", is_auto_commentary=True, rerank_enabled=True,
            )]
            self.assertIs(type(events[0]), SourcesFound)
            self.assertIn("exhibit:760_27001:description", events[0].sources[0])
            self.assertTrue(all(type(event) is TextDelta for event in events[1:]))
            self.assertIn("가야", "".join(event.text for event in events[1:]))
            context = make_context("760_27001")
            context.artwork.title = "뿔잔"
            display_events = [event async for event in service.stream_answer(
                context, "소개해 주세요.", is_auto_commentary=True, include_display_summary=True,
            )]
            self.assertEqual(display_events, [*events, DisplaySummary(
                "뿔잔", "의례 때 술을 담는 데 쓰인 것으로 추정됩니다.",
            )])
            self.assertEqual(self.requests, [])
        self.assertTrue(self.client.is_closed)

    async def test_missing_cohere_key_only_affects_a_turn_that_reranks(self):
        async with self.open(retrieval_mode="dense") as service:
            with self.assertRaisesRegex(RagConfigurationError, "RAG_RERANKER_API_KEY"):
                await self.collect(service, rerank_enabled=True)
            self.assertIsInstance((await self.collect(service))[0], SourcesFound)
        self.assertFalse(any(r.url.host == "api.cohere.com" for r in self.requests))

    async def test_public_reranking_uses_owned_client_only_for_nonempty_candidates(self):
        config = replace(self.settings, retrieval_mode="dense", reranker_api_key="dummy-rerank")
        async with open_rag(self.mapping, settings=config) as service:
            self.assertTrue(all(r.method == "GET" for r in self.requests))
            self.block_path = "/v2/rerank"
            enabled = asyncio.create_task(self.collect(service, rerank_enabled=True))
            try:
                await asyncio.wait_for(self.waiting.wait(), 1)
                self.assertIsInstance((await asyncio.wait_for(self.collect(service), 1))[0], SourcesFound)
            finally:
                enabled.cancel()
                await asyncio.gather(enabled, return_exceptions=True)
            self.block_path = None
            self.assertIsInstance((await self.collect(service, rerank_enabled=True))[0], SourcesFound)
            self.empty = True
            await self.collect(service, rerank_enabled=True)
        calls = [r for r in self.requests if r.url.host == "api.cohere.com"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].headers["Authorization"], "Bearer dummy-rerank")
        self.assertEqual(json.loads(calls[0].content)["model"], "rerank-v5.0-fast")
        self.assertTrue(self.client.is_closed)

    def set_decision(self, *, search, rewrite, retrieval_confidence=0.9, rewrite_confidence=0.9):
        for name, enabled, confidence in (("needs_retrieval", search, retrieval_confidence),
                                          ("needs_rewrite", rewrite, rewrite_confidence)):
            top_probability = (1 + confidence) / 2
            self.decision_body["answers"][name] = {
                "type": "choice", "choice": "yes" if enabled else "no", "confidence": confidence,
                "probabilities": {"yes": top_probability if enabled else 1 - top_probability,
                                  "no": 1 - top_probability if enabled else top_probability}}

    async def check_conditional_workflow(self, mode):
        env = {"RAG_LLM_API_KEY": "llm-key", "RAG_DECISION_API_KEY": "decision-key",
               "RAG_EMBEDDING_DIMENSIONS": "2", "RAG_RETRIEVAL_POLICY": "conditional",
               "RAG_REWRITE_MODE": "conditional", "RAG_RETRIEVAL_MODE": mode}
        if mode != "bm25":
            env["RAG_EMBEDDING_API_KEY"] = "embedding-key"
        context = make_context()
        context.recent_dialogue.add(role=common_pb2.DIALOGUE_ROLE_ASSISTANT, text="지금 보고 있는 작품은 뿔잔입니다.")
        original_context = context.SerializeToString()
        question = "그 작품을 더 설명해 주세요."
        with patch.dict("os.environ", env, clear=True):
            async with open_rag(self.mapping) as service:
                self.assertEqual([r.method for r in self.requests], ["GET"] * (2 if mode == "hybrid" else 1))
                self.assertEqual(service.settings.retrieval_policy.value, "conditional")
                for search, rewrite in ((False, True), (True, False), (True, True)):
                    with self.subTest(mode=mode, search=search, rewrite=rewrite):
                        self.set_decision(search=search, rewrite=rewrite)
                        start = len(self.requests)
                        tokenizations = self.lexical_processor.query_text_async.await_count
                        events = [event async for event in service.stream_answer(context, question)]
                        calls = self.requests[start:]
                        paths = [r.url.path for r in calls]
                        self.assertEqual(paths.count("/v1/systemone"), 1)
                        self.assertEqual(context.SerializeToString(), original_context)
                        prompts = [json.loads(r.content) for r in calls if r.url.path == "/v1/responses"]
                        self.assertEqual(sum(p.get("instructions") == REWRITE_INSTRUCTIONS for p in prompts), int(search and rewrite))
                        answer_input = json.loads(prompts[-1]["input"][-1]["content"])
                        self.assertEqual(answer_input["question"], question)
                        self.assertEqual(answer_input["recent_dialogue"], [
                            {"role": "assistant", "text": "지금 보고 있는 작품은 뿔잔입니다."}])
                        self.assertEqual(answer_input["retrieval"]["status"], "found" if search else "not_requested")
                        self.assertEqual(self.lexical_processor.query_text_async.await_count - tokenizations,
                                         int(search and mode != "dense"))
                        if not search:
                            self.assertEqual(paths, ["/v1/systemone", "/v1/responses"])
                            self.assertEqual(answer_input["evidence"], [])
                            self.assertTrue(events and all(isinstance(event, TextDelta) for event in events))
                            continue
                        self.assertIsInstance(events[0], SourcesFound)
                        self.assertEqual(sum(path.endswith("/points/scroll") for path in paths), 1)
                        queries = [json.loads(r.content) for r in calls if r.url.path.endswith("/points/query")]
                        self.assertEqual(len(queries), 2 if mode == "hybrid" else 1)
                        self.assertTrue(all(body["filter"] == ROOM_FILTER for body in queries))
                        expected = "재작성한 검색 질문" if rewrite else question
                        embeddings = [json.loads(r.content) for r in calls if r.url.path == "/v1/embeddings"]
                        self.assertEqual(len(embeddings), int(mode != "bm25"))
                        if embeddings:
                            self.assertEqual(embeddings[0]["input"], [expected])
                        for body in queries:
                            if "using" in body:
                                self.assertEqual(body["query"]["text"]["query"], expected)
        self.assertTrue(self.client.is_closed)

    async def test_public_dense_conditional_workflow_from_environment(self):
        await self.check_conditional_workflow("dense")

    async def test_public_bm25_conditional_workflow_from_environment(self):
        await self.check_conditional_workflow("bm25")

    async def test_public_hybrid_conditional_workflow_from_environment(self):
        await self.check_conditional_workflow("hybrid")

    async def test_conditional_routing_skips_always_rewrite_when_search_is_unnecessary(self):
        self.set_decision(search=False, rewrite=True)
        async with self.open(retrieval_policy="conditional", rewrite_mode="always", decision_api_key="decision-key") as service:
            start = len(self.requests)
            events = await self.collect(service)
            self.assertTrue(events and all(isinstance(event, TextDelta) for event in events))
            calls = self.requests[start:]
            self.assertEqual([r.url.path for r in calls], ["/v1/systemone", "/v1/responses"])
            answer = json.loads(json.loads(calls[-1].content)["input"][-1]["content"])
            self.assertEqual(answer["retrieval"]["status"], "not_requested")
            self.assertEqual(answer["evidence"], [])

    async def test_public_conditional_routing_requires_key_even_with_rewriting_off(self):
        with self.assertRaisesRegex(RagConfigurationError, "RAG_DECISION_API_KEY"):
            async with self.open(retrieval_policy="conditional", rewrite_mode="off"):
                self.fail("검색 판단 키 없이 조건부 검색을 시작하면 안 됩니다")
        self.assertTrue(self.client.is_closed)
        self.assertEqual(self.requests, [])

    async def test_public_routing_fallback_searches_and_runs_enabled_rewriting(self):
        async with self.open(retrieval_policy="conditional", rewrite_mode="conditional",
                             retrieval_mode="hybrid", decision_api_key="decision-key") as service:
            for failure in ("low-confidence", "http-error"):
                with self.subTest(failure=failure):
                    self.set_decision(search=False, rewrite=True, retrieval_confidence=0.6, rewrite_confidence=0.6)
                    self.fail_path = "/v1/systemone" if failure == "http-error" else None
                    start = len(self.requests)
                    with self.assertLogs("glance_core.rag.service", level="INFO"):
                        events = await self.collect(service)
                    self.assertIsInstance(events[0], SourcesFound)
                    calls = self.requests[start:]
                    self.assertEqual(sum(r.url.path == "/v1/systemone" for r in calls), 1)
                    prompts = [json.loads(r.content) for r in calls if r.url.path == "/v1/responses"]
                    self.assertEqual(len(prompts), 2)
                    self.assertEqual(prompts[0]["instructions"], REWRITE_INSTRUCTIONS)
                    self.assertEqual(json.loads(prompts[-1]["input"][-1]["content"])["question"], "어떤 작품인가요?")
                    embedding = next(json.loads(r.content) for r in calls if r.url.path == "/v1/embeddings")
                    self.assertEqual(embedding["input"], ["재작성한 검색 질문"])
                    queries = [json.loads(r.content) for r in calls if r.url.path.endswith("/points/query")]
                    self.assertEqual(len(queries), 2)
                    self.assertEqual(next(q["query"]["text"]["query"] for q in queries if "using" in q), "재작성한 검색 질문")

    async def test_public_routing_cancellation_does_not_fallback_to_search_or_generation(self):
        async with self.open(retrieval_policy="conditional", rewrite_mode="conditional", decision_api_key="decision-key") as service:
            self.block_path = "/v1/systemone"
            start = len(self.requests)
            task = asyncio.create_task(self.collect(service))
            try:
                await asyncio.wait_for(self.waiting.wait(), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self.assertEqual([r.url.path for r in self.requests[start:]], ["/v1/systemone"])
            self.assertFalse(self.client.is_closed)
        self.assertTrue(self.client.is_closed)

    async def test_public_and_direct_factory_have_equivalent_workflow_with_description_pinning(self):
        config = replace(self.settings, retrieval_policy="conditional", rewrite_mode="conditional",
                         retrieval_mode="hybrid", decision_api_key="decision-key")
        context = make_context()
        context.recent_dialogue.add(role=common_pb2.DIALOGUE_ROLE_ASSISTANT, text="뿔잔을 설명했습니다.")
        question = "그 내용에 대해 더 알려주세요."

        def requests_signature(calls):
            # Hybrid의 두 분기 실행 순서 대신 실제 요청 내용과 호출 횟수를 비교합니다.
            return sorted((r.method, r.url.path, json.dumps(json.loads(r.content), sort_keys=True)) for r in calls)

        def events_signature(events):
            return [(type(event).__name__, event.sources if isinstance(event, SourcesFound) else event.text)
                    for event in events]

        async with open_rag(self.mapping, settings=config) as public:
            direct = build_rag_service(config, client=self.client, artwork_to_record_ids=self.mapping,
                                       lexical_processor=self.lexical_processor,
                                       answer_instructions=ANSWER_INSTRUCTIONS_FEW_SHOT)
            direct.load_pinned_descriptions = QdrantRoomScopeResolver(config, self.client).resolve_with_descriptions
            for search, rewrite, retrieval_confidence, rewrite_confidence, expected_search, expected_rewrite in (
                (False, True, 0.9, 0.16, False, False),
                (False, False, 0.16, 0.9, True, False),
                (True, False, 0.9, 0.16, True, True),
                (True, True, 0.16, 0.16, True, True),
                (True, True, 0.9, 0.9, True, True),
            ):
                with self.subTest(search=search, rewrite=rewrite,
                                  retrieval_confidence=retrieval_confidence, rewrite_confidence=rewrite_confidence):
                    self.set_decision(search=search, rewrite=rewrite,
                                      retrieval_confidence=retrieval_confidence, rewrite_confidence=rewrite_confidence)
                    start = len(self.requests)
                    public_events = [event async for event in public.stream_answer(context, question)]
                    public_calls = self.requests[start:]
                    start = len(self.requests)
                    direct_events = [event async for event in direct.stream_answer(context, question)]
                    self.assertEqual(requests_signature(public_calls), requests_signature(self.requests[start:]))
                    self.assertEqual(events_signature(public_events), events_signature(direct_events))
                    self.assertEqual(sum(r.url.path == "/v1/systemone" for r in public_calls), 1)
                    queries = [r for r in public_calls if r.url.path.endswith("/points/query")]
                    self.assertEqual(len(queries), 2 if expected_search else 0)
                    prompts = [json.loads(r.content) for r in public_calls if r.url.path == "/v1/responses"]
                    self.assertEqual(sum(p.get("instructions") == REWRITE_INSTRUCTIONS for p in prompts), int(expected_rewrite))
                    if not expected_search:
                        self.assertEqual([r.url.path for r in public_calls], ["/v1/systemone", "/v1/responses"])
            self.assertFalse(self.client.is_closed)

    async def test_low_confidence_positive_rewrite_is_applied_to_followup_question(self):
        self.set_decision(search=True, rewrite=True, retrieval_confidence=0.95, rewrite_confidence=0.16)
        context = make_context()
        context.artwork.title = "뿔잔"
        context.recent_dialogue.add(role=common_pb2.DIALOGUE_ROLE_ASSISTANT, text="가야에서 만든 것으로 추정되는 뿔잔입니다.")
        question = "왜 가야에서 만들었다고 보나요?"
        async with self.open(retrieval_policy="conditional", rewrite_mode="conditional",
                             decision_api_key="decision-key") as service:
            events = [event async for event in service.stream_answer(context, question)]
        self.assertIsInstance(events[0], SourcesFound)
        prompts = [json.loads(r.content) for r in self.requests if r.url.path == "/v1/responses"]
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[0]["instructions"], REWRITE_INSTRUCTIONS)
        rewrite_input = json.loads(prompts[0]["input"])
        self.assertEqual(prompts[0]["service_tier"], "fast")
        self.assertNotIn("service_tier", prompts[1])
        self.assertEqual(rewrite_input["question"], question)
        self.assertEqual(rewrite_input["artwork"]["title"], "뿔잔")
        self.assertTrue(rewrite_input["recent_dialogue"])
        embedding = next(json.loads(r.content) for r in self.requests if r.url.path == "/v1/embeddings")
        self.assertEqual(embedding["input"], ["재작성한 검색 질문"])
        self.assertEqual(json.loads(prompts[-1]["input"][-1]["content"])["question"], question)

    async def test_public_runtime_always_rewrites_from_environment_without_jev(self):
        env = {"RAG_EMBEDDING_API_KEY": "embedding-key", "RAG_LLM_API_KEY": "llm-key",
               "RAG_EMBEDDING_DIMENSIONS": "2", "RAG_RETRIEVAL_POLICY": "always", "RAG_REWRITE_MODE": "always",
               "RAG_REWRITE_MODEL": "rewrite-test-model", "RAG_GENERATION_SERVICE_TIER": "fast",
               "RAG_REWRITE_SERVICE_TIER": "default"}
        with patch.dict("os.environ", env, clear=True):
            async with open_rag(self.mapping) as service:
                self.assertTrue(all(r.method == "GET" for r in self.requests))
                self.assertIsNone(service.decision_model)
                context = make_context()
                context.recent_dialogue.add(role=common_pb2.DIALOGUE_ROLE_ASSISTANT, text="지금 보고 있는 작품은 뿔잔입니다.")
                original_context = context.SerializeToString()
                question = "그건 어떤 용도인가요?"
                events = [event async for event in service.stream_answer(context, question)]
                self.assertEqual(context.SerializeToString(), original_context)
                self.assertIsInstance(events[0], SourcesFound)
                self.assertFalse(self.client.is_closed)
        self.assertTrue(self.client.is_closed)
        self.assertFalse(any(r.url.path == "/v1/systemone" for r in self.requests))
        prompts = [json.loads(r.content) for r in self.requests if r.url.path == "/v1/responses"]
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[0]["instructions"], REWRITE_INSTRUCTIONS)
        self.assertEqual(prompts[0]["model"], "rewrite-test-model")
        self.assertNotIn("prompt_cache_options", prompts[0])
        self.assertEqual(prompts[0]["service_tier"], "default")
        self.assertEqual(prompts[1]["service_tier"], "fast")
        rewritten_input = json.loads(prompts[0]["input"])
        answer_input = json.loads(prompts[1]["input"][-1]["content"])
        self.assertEqual(rewritten_input["question"], question)
        self.assertEqual(answer_input["question"], question)
        self.assertEqual(rewritten_input["artwork"], answer_input["artwork"])
        self.assertEqual(rewritten_input["recent_dialogue"], answer_input["recent_dialogue"])
        self.assertEqual(rewritten_input["recent_dialogue"], [{"role": "assistant", "text": "지금 보고 있는 작품은 뿔잔입니다."}])
        embedding = next(json.loads(r.content) for r in self.requests if r.url.path == "/v1/embeddings")
        self.assertEqual(embedding["input"], ["재작성한 검색 질문"])

    async def test_public_hybrid_conditional_rewrite_from_environment_keeps_retrieval_always(self):
        env = {"RAG_EMBEDDING_API_KEY": "embedding-key", "RAG_LLM_API_KEY": "llm-key",
               "RAG_EMBEDDING_DIMENSIONS": "2", "RAG_RETRIEVAL_POLICY": "always", "RAG_REWRITE_MODE": "conditional",
               "RAG_RETRIEVAL_MODE": "hybrid", "RAG_DECISION_API_KEY": "decision-key"}
        with patch.dict("os.environ", env, clear=True):
            async with open_rag(self.mapping) as service:
                self.assertEqual([r.method for r in self.requests], ["GET", "GET"])
                self.assertEqual(service.settings.retrieval_policy.value, "always")
                for rewrite in (False, True):
                    with self.subTest(rewrite=rewrite):
                        self.set_decision(search=False, rewrite=rewrite)
                        start = len(self.requests)
                        self.assertIsInstance((await self.collect(service))[0], SourcesFound)
                        calls = self.requests[start:]
                        self.assertEqual(sum(r.url.path == "/v1/systemone" for r in calls), 1)
                        expected = "재작성한 검색 질문" if rewrite else "어떤 작품인가요?"
                        embedding = next(json.loads(r.content) for r in calls if r.url.path == "/v1/embeddings")
                        self.assertEqual(embedding["input"], [expected])
                        searches = [json.loads(r.content) for r in calls if r.url.path.endswith("/points/query")]
                        self.assertEqual(len(searches), 2)
                        self.assertEqual(next(body["query"]["text"]["query"] for body in searches if "using" in body), expected)
                        prompts = [json.loads(r.content) for r in calls if r.url.path == "/v1/responses"]
                        self.assertEqual(sum(p.get("instructions") == REWRITE_INSTRUCTIONS for p in prompts), int(rewrite))
                        self.assertEqual(json.loads(prompts[-1]["input"][-1]["content"])["question"], "어떤 작품인가요?")
        self.assertTrue(self.client.is_closed)

    async def test_public_bm25_rewriting_needs_no_embedding_or_decision_key(self):
        async with self.open(retrieval_mode="bm25", rewrite_mode="always", embedding_api_key="") as service:
            self.assertIsInstance((await self.collect(service))[0], SourcesFound)
        self.assertFalse(any(r.url.path in ("/v1/embeddings", "/v1/systemone") for r in self.requests))
        self.assertEqual(self.lexical_processor.query_text_async.await_args_list,
                         [call("안녕하세요"), call("재작성한 검색 질문")])

    async def test_public_conditional_rewrite_requires_decision_key_and_closes_client(self):
        with self.assertRaisesRegex(RagConfigurationError, "RAG_DECISION_API_KEY"):
            async with self.open(rewrite_mode="conditional"):
                self.fail("조건부 재작성의 판단 키가 없으면 초기화에 실패해야 합니다")
        self.assertTrue(self.client.is_closed)
        self.assertEqual(self.requests, [])

    async def test_public_rewrite_error_and_cancellation_do_not_start_search_or_generation(self):
        async with self.open(rewrite_mode="always") as service:
            start = len(self.requests)
            self.fail_path = "/v1/responses"
            with self.assertRaises(RagAdapterError):
                await self.collect(service)
            self.assertEqual([r.url.path for r in self.requests[start:]], ["/v1/responses"])
            self.fail_path, self.block_path = None, "/v1/responses"
            start = len(self.requests)
            task = asyncio.create_task(self.collect(service))
            try:
                await asyncio.wait_for(self.waiting.wait(), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self.assertEqual([r.url.path for r in self.requests[start:]], ["/v1/responses"])
            self.assertFalse(self.client.is_closed)
        self.assertTrue(self.client.is_closed)

    async def test_build_validates_keys_mapping_and_modes_without_network(self):
        cases = [
            (self.settings, {}), (self.settings, {"art-1": "record-1"}),
            (replace(self.settings, embedding_api_key=""), self.mapping),
            (replace(self.settings, llm_api_key="  "), self.mapping),
            (replace(self.settings, retrieval_policy="conditional"), self.mapping),
            (replace(self.settings, retrieval_mode="hybrid", embedding_api_key=""), self.mapping),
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
            self.processor_factory.assert_called_once_with(eager=True)
            self.lexical_processor.query_text_async.assert_awaited_once_with("안녕하세요")
            for _ in range(2):
                events = await self.collect(service)
                self.assertIsInstance(events[0], SourcesFound)
                self.assertEqual("".join(event.text for event in events[1:]), "테스트 답변입니다.")
            self.assertFalse(self.client.is_closed)
        self.assertTrue(self.client.is_closed)
        self.processor_factory.assert_called_once()
        self.assertEqual(self.lexical_processor.query_text_async.await_args_list,
                         [call("안녕하세요"), call("어떤 작품인가요?"), call("어떤 작품인가요?")])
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
        self.lexical_processor.query_text_async.assert_awaited_once_with("안녕하세요")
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

    async def test_unconfirmed_artwork_calls_only_jev_when_retrieval_is_required(self):
        self.set_decision(search=True, rewrite=True)
        async with self.open(retrieval_mode="dense", retrieval_policy="conditional", rewrite_mode="conditional",
                             decision_api_key="decision-key") as service:
            start = len(self.requests)
            events = await self.collect(service, "UNKNOWN", include_display_summary=True, rerank_enabled=True)
            self.assertEqual(events, [ArtworkIdentificationRequired()])
            self.assertEqual([r.url.path for r in self.requests[start:]], ["/v1/systemone"])

    async def test_empty_and_unmapped_are_distinct_generation_inputs(self):
        self.empty = True
        async with self.open(retrieval_mode="dense") as service:
            for artwork, status, reason in (("art-1", "empty", None),
                    ("unregistered", "unavailable", "unmapped_artwork")):
                with self.subTest(artwork=artwork):
                    start = len(self.requests)
                    events = await self.collect(service, artwork)
                    self.assertTrue(events)
                    self.assertTrue(all(isinstance(e, TextDelta) for e in events))
                    sent = json.loads(self.requests[-1].content)
                    data = json.loads(sent["input"][-1]["content"])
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
