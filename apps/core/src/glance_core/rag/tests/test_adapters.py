"""실제 네트워크 없이 HTTP 요청·payload·SSE 수명과 오류 경계를 확인합니다."""

import asyncio
import copy
import json
import unittest
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from glance_core.rag.adapters import (
    JevDecisionModel, OpenAIQueryEmbedder, OpenAITextModel, QdrantBM25Store, QdrantDenseStore,
)
from glance_core.rag.config import RagConfigurationError, RagSettings
from glance_core.rag.lexical import BM25_CONTRACT_KEY, BM25_CORPUS_KEY, BM25_FIELD, BM25_INDEX_SCHEMA, get_bm25_contract
from glance_core.rag.schemas import ExhibitionRoom, RagAdapterError, RagRequest, RetrievalScope
from glance_core.rag.tests.fakes import make_context


ROOM = ExhibitionRoom("중·근세관", "고려1")
ROOM_FILTER = {"must": [{"nested": {"key": "metadata.rooms", "filter": {"must": [
    {"key": "gallery", "match": {"value": "중·근세관"}},
    {"key": "room", "match": {"value": "고려1"}},
]}}}]}


def settings(**changes):
    return replace(RagSettings(
        retrieval_policy="always", rewrite_mode="off",
        qdrant_collection="glance_text_v1",
        embedding_dimensions=2, embedding_api_key="secret-embedding",
        llm_api_key="secret-llm", decision_api_key="secret-decision",
    ), **changes)


def payload(chunk_id="chunk-a", index=0, record_id="record-1"):
    return {
        "chunk_id": chunk_id, "parent_doc_id": "doc-a", "chunk_index": index,
        "title": "뿔잔", "doc_type": "exhibit", "text": "곡선적인 굽다리 형태입니다.",
        "metadata": {"source": "박물관", "source_url": None, "record_ids": [record_id], "rooms": [asdict(ROOM)]},
        "provenance": {"indexable": True, "preprocessing_status": "completed"},
        "embedding_text": "전시품: 뿔잔\n곡선적인 굽다리 형태입니다.",
    }


def collection_info():
    return {"result": {"status": "green", "points_count": 362, "config": {
        "params": {"vectors": {"size": 2, "distance": "Cosine"}},
        "metadata": {"glance_index": {"embedding_model": "text-embedding-3-small",
            "embedding_model_version": None, "dimensions": 2, "distance": "Cosine",
            "indexing_version": "rag-indexing-v1"}},
    }}}


def bm25_collection_info():
    body = collection_info()
    body["result"]["config"]["metadata"][BM25_CONTRACT_KEY] = get_bm25_contract()
    body["result"]["config"]["metadata"][BM25_CORPUS_KEY] = {
        "chunks_sha256": "a" * 64, "embeddings_sha256": "b" * 64,
        "point_count": 362, "status": "ready",
    }
    body["result"]["payload_schema"] = {
        BM25_FIELD: {"data_type": "text", "points": 362, "params": copy.deepcopy(BM25_INDEX_SCHEMA)},
    }
    return body


def decision_response():
    return {"answers": {
        "needs_retrieval": {"type": "choice", "choice": "yes", "confidence": 0.9,
                            "probabilities": {"yes": 0.95, "no": 0.05}},
        "needs_rewrite": {"type": "choice", "choice": "no", "confidence": 0.8,
                          "probabilities": {"yes": 0.1, "no": 0.9}},
    }}


def event_bytes(event):
    return ("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode()


class ByteStream(httpx.AsyncByteStream):
    def __init__(self, chunks, *, block=False):
        self.chunks, self.block = chunks, block
        self.closed = False
        self.waiting = asyncio.Event()

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.block:
            self.waiting.set()
            await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    def test_answer_cache_defaults_and_startup_opt_in(self):
        luna = RagSettings.from_env({})
        self.assertTrue(luna.cache_answers)
        self.assertFalse(luna.generation_prewarm)
        self.assertFalse(RagSettings.from_env({"RAG_LLM_MODEL": "other-model"}).cache_answers)
        self.assertFalse(RagSettings.from_env({"RAG_GENERATION_PROMPT_CACHE": "false"}).cache_answers)
        self.assertTrue(RagSettings.from_env({"RAG_GENERATION_PREWARM": "true"}).generation_prewarm)
        with self.assertRaises(RagConfigurationError):
            RagSettings.from_env({"RAG_GENERATION_PREWARM": "true", "RAG_GENERATION_PROMPT_CACHE": "false"})

    async def test_embedding_sends_current_model_and_checks_vector(self):
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={"model": "text-embedding-3-small",
                "data": [{"index": 0, "embedding": [0.25, 0.75]}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            vector = await OpenAIQueryEmbedder(settings(), client).embed("뿔잔의 제작지")
            self.assertEqual(vector, (0.25, 0.75))
            self.assertFalse(client.is_closed)
        request = requests[0]
        self.assertEqual(request.url.path, "/v1/embeddings")
        self.assertEqual(request.headers["authorization"], "Bearer secret-embedding")
        self.assertEqual(json.loads(request.content), {"model": "text-embedding-3-small",
            "input": ["뿔잔의 제작지"], "dimensions": 2, "encoding_format": "float"})

    async def test_embedding_rejects_wrong_indices_dimensions_and_values(self):
        valid = {"model": "text-embedding-3-small", "data": [{"index": 0, "embedding": [1, 0]}]}
        cases = []
        for field, value in (("index", 1), ("index", True), ("embedding", [1]),
                             ("embedding", [0, 0]), ("embedding", [True, 1]),
                             ("embedding", [10 ** 400, 1])):
            body = copy.deepcopy(valid)
            body["data"][0][field] = value
            cases.append(body)
        cases.extend([{**valid, "model": "other"}, {**valid, "data": []}])
        for body in cases:
            with self.subTest(body=body):
                async with httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, json=body),
                )) as client:
                    with self.assertRaises(RagAdapterError):
                        await OpenAIQueryEmbedder(settings(), client).embed("질문")

    async def test_embedding_reports_only_valid_server_time_and_never_reuses_previous_header(self):
        events = []
        response_headers = {}
        body = {"model": "text-embedding-3-small", "data": [{"index": 0, "embedding": [1, 0]}]}

        def handle(request):
            return httpx.Response(200, headers=response_headers, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            embedder = OpenAIQueryEmbedder(settings(), client, observer=lambda kind, data: events.append((kind, data)))
            for raw, expected in (("123.45", 123.45), (None, None), ("0", 0.0), (" 2.5 ", 2.5),
                                  ("", None), ("bad", None), ("-1", None), ("NaN", None),
                                  ("Infinity", None), ("1e309", None), ("1, 2", None)):
                with self.subTest(header=raw):
                    response_headers.clear()
                    response_headers["x-private-header"] = "secret-response"
                    if raw is not None:
                        response_headers["OpenAI-Processing-Ms"] = raw
                    previous = len(events)
                    self.assertEqual(await embedder.embed("질문"), (1.0, 0.0))
                    self.assertEqual(events[previous:], [("embedding_response", {"openai_processing_ms": expected})])
        self.assertNotIn("secret", json.dumps(events))

    async def test_embedding_header_is_preserved_on_http_error_and_body_cancellation(self):
        events = []
        stream = ByteStream([b'{"model":"text-embedding-3-small"}'], block=True)

        def handle(request):
            if json.loads(request.content)["input"] == ["error"]:
                return httpx.Response(429, headers={"openai-processing-ms": "12.5"},
                                      json={"error": {"message": "secret-error"}})
            return httpx.Response(200, headers={"openai-processing-ms": "34.5"}, stream=stream)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            embedder = OpenAIQueryEmbedder(settings(), client, observer=lambda kind, data: events.append((kind, data)))
            with self.assertRaises(RagAdapterError):
                await embedder.embed("error")
            self.assertEqual(events[-1][1], {"openai_processing_ms": 12.5})
            task = asyncio.create_task(embedder.embed("cancel"))
            try:
                await asyncio.wait_for(stream.waiting.wait(), 1)
                self.assertEqual(events[-1][1], {"openai_processing_ms": 34.5})
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(stream.closed)
                self.assertFalse(client.is_closed)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_embedding_connection_failure_does_not_invent_server_time(self):
        events = []

        def handle(request):
            raise httpx.ConnectError("private-detail", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            embedder = OpenAIQueryEmbedder(settings(), client, observer=lambda kind, data: events.append((kind, data)))
            with self.assertRaises(RagAdapterError):
                await embedder.embed("질문")
        self.assertEqual(events, [])

    async def test_concurrent_embedding_runs_keep_server_times_separate(self):
        events = {"slow": [], "fast": []}
        slow_started, fast_done = asyncio.Event(), asyncio.Event()

        async def handle(request):
            name = json.loads(request.content)["input"][0]
            if name == "slow":
                slow_started.set()
                await asyncio.wait_for(fast_done.wait(), 1)
            else:
                await asyncio.wait_for(slow_started.wait(), 1)
                fast_done.set()
            return httpx.Response(200, headers={"openai-processing-ms": "200" if name == "slow" else "10"},
                                  json={"model": "text-embedding-3-small", "data": [{"index": 0, "embedding": [1, 0]}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            embedders = {name: OpenAIQueryEmbedder(settings(), client,
                observer=lambda kind, data, name=name: events[name].append((kind, data))) for name in events}
            await asyncio.gather(*(embedder.embed(name) for name, embedder in embedders.items()))
        self.assertEqual(events["slow"], [("embedding_response", {"openai_processing_ms": 200.0})])
        self.assertEqual(events["fast"], [("embedding_response", {"openai_processing_ms": 10.0})])

    async def test_http_failure_is_safe_and_redirect_is_not_followed(self):
        for status in (302, 403, 429):
            calls = []

            def handle(request):
                calls.append(request)
                return httpx.Response(status, headers={"Location": "https://other.example"},
                    json={"error": {"message": "secret-embedding secret prompt", "code": "model_not_found"}})

            async with httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
                with self.subTest(status=status), self.assertRaises(RagAdapterError) as raised:
                    await OpenAIQueryEmbedder(settings(), client).embed("secret prompt")
                self.assertEqual(len(calls), 1)
                self.assertIn(str(status), str(raised.exception))
                self.assertNotIn("secret", str(raised.exception))
                cause = raised.exception.__cause__
                self.assertIsInstance(cause, httpx.HTTPStatusError)
                self.assertEqual(cause.response.status_code, status)
                self.assertNotIn("secret", str(cause))

    async def test_timeout_is_normalized_without_request_details(self):
        def handle(request):
            raise httpx.ReadTimeout("secret-decision and request contents", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with self.assertRaises(RagAdapterError) as raised:
                await JevDecisionModel(settings(), client).decide(RagRequest.from_core(make_context(), "질문"))
            self.assertNotIn("secret", str(raised.exception))
            self.assertIn("timeout", str(raised.exception))
            self.assertIsInstance(raised.exception.__cause__, httpx.ReadTimeout)

    async def test_collection_contract_and_filter_are_preserved(self):
        requests = []
        collection = collection_info()
        collection["result"]["status"] = "grey"

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json=collection if request.method == "GET" else
                                  {"result": {"points": [{"payload": payload(), "score": 0.8}]}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            store = QdrantDenseStore(settings(qdrant_api_key="qdrant-secret"), client)
            info = await store.check_collection()
            self.assertEqual(info["points_count"], 362)
            self.assertEqual(info["status"], "grey")
            rows = await store.search((1, 0), RetrievalScope("art-1", ("record-1",), room=ROOM), 5)
            self.assertEqual(rows[0].record_ids, ("record-1",))
            self.assertEqual(rows[0].score, 0.8)
            self.assertFalse(client.is_closed)
        body = json.loads(requests[1].content)
        self.assertEqual(body["filter"], ROOM_FILTER)
        self.assertEqual(body["limit"], 5)
        self.assertFalse(body["with_vector"])
        self.assertEqual(requests[1].headers["api-key"], "qdrant-secret")

    async def test_collection_rejects_invalid_contracts_or_unavailable_states(self):
        bodies = []
        for key, value in (("embedding_model", "other"), ("dimensions", 3), ("distance", "Dot")):
            body = collection_info()
            body["result"]["status"] = "grey"
            body["result"]["config"]["metadata"]["glance_index"][key] = value
            bodies.append(body)
        body = collection_info()
        body["result"]["config"]["params"]["vectors"] = {"named": {"size": 2, "distance": "Cosine"}}
        bodies.append(body)
        bodies.append({"result": {"config": {}}})
        for status in ("red", "unknown", None):
            body = collection_info()
            body["result"]["status"] = status
            bodies.append(body)
        for body in bodies:
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))) as client:
                with self.subTest(body=body), self.assertRaises(RagAdapterError):
                    await QdrantDenseStore(settings(), client).check_collection()

    async def test_qdrant_url_rejects_credentials_and_query(self):
        async with httpx.AsyncClient() as client:
            for url in ("file:///tmp/db", "http://user:secret@localhost:6333", "http://localhost:6333?key=secret"):
                with self.subTest(url=url), self.assertRaises(RagConfigurationError):
                    QdrantDenseStore(settings(qdrant_url=url), client)

    async def test_bm25_checks_index_without_embedding_key_or_loading_tokenizer(self):
        processor = SimpleNamespace(query_text_async=AsyncMock(return_value="뿔잔 가야"))
        for status in ("green", "yellow", "grey"):
            body = bm25_collection_info()
            body["result"]["status"] = status
            # Qdrant는 요청의 scoring=true와 빈 stopwords를 아래처럼 정규화할 수 있습니다.
            params = body["result"]["payload_schema"][BM25_FIELD]["params"]
            params["scoring"] = {"type": "bm25"}
            params["stopwords"] = {"languages": [], "custom": []}
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=body),
            )) as client:
                store = QdrantBM25Store(settings(embedding_api_key="", embedding_dimensions=999), client,
                                       lexical_processor=processor)
                info = await store.check_collection()
                self.assertEqual((info["status"], info["field"]), (status, BM25_FIELD))
        processor.query_text_async.assert_not_awaited()

    async def test_bm25_requires_ready_corpus_marker_before_accepting_partial_index(self):
        ready = bm25_collection_info()["result"]["config"]["metadata"][BM25_CORPUS_KEY]
        for marker in (None, {}, {**ready, "status": "building"}, {**ready, "status": "failed"}):
            body = bm25_collection_info()
            if marker is None:
                del body["result"]["config"]["metadata"][BM25_CORPUS_KEY]
            else:
                body["result"]["config"]["metadata"][BM25_CORPUS_KEY] = marker
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=body),
            )) as client:
                with self.subTest(marker=marker), self.assertRaisesRegex(RagAdapterError, "준비가 완료되지"):
                    await QdrantBM25Store(settings(), client).check_collection()

    async def test_bm25_corpus_marker_validates_fingerprints_but_not_approximate_count_equality(self):
        for key, invalid in (("chunks_sha256", "broken"), ("embeddings_sha256", None),
                             ("point_count", -1), ("point_count", True)):
            body = bm25_collection_info()
            body["result"]["config"]["metadata"][BM25_CORPUS_KEY][key] = invalid
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=body),
            )) as client:
                with self.subTest(key=key, invalid=invalid), self.assertRaisesRegex(RagAdapterError, "fingerprint"):
                    await QdrantBM25Store(settings(), client).check_collection()
        body = bm25_collection_info()
        body["result"]["points_count"] = 360  # GET 통계는 근사치이며 marker는 적재 후 exact count입니다.
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=body),
        )) as client:
            info = await QdrantBM25Store(settings(), client).check_collection()
        self.assertEqual(info["bm25_corpus"]["point_count"], 362)

    async def test_bm25_rejects_missing_or_incompatible_index_contract(self):
        bodies = []
        for field, value in (("tokenizer", "word"), ("scoring", False), ("lowercase", True),
                             ("min_token_len", 2), ("max_token_len", 40),
                             ("stemmer", {"type": "snowball", "language": "english"}),
                             ("stopwords", {"languages": ["english"]})):
            body = bm25_collection_info()
            body["result"]["payload_schema"][BM25_FIELD]["params"][field] = value
            bodies.append(body)
        body = bm25_collection_info()
        body["result"]["config"]["metadata"][BM25_CONTRACT_KEY]["tokenizer"]["rules_version"] = "old"
        bodies.append(body)
        body = bm25_collection_info()
        body["result"]["config"]["metadata"][BM25_CONTRACT_KEY]["overrides_sha256"] = "different"
        bodies.append(body)
        bodies.extend([collection_info(), {"result": {"config": {}}}])
        for status in ("red", "unknown", None):
            body = bm25_collection_info()
            body["result"]["status"] = status
            bodies.append(body)
        for body in bodies:
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=body),
            )) as client:
                with self.subTest(body=body), self.assertRaises(RagAdapterError):
                    await QdrantBM25Store(settings(), client).check_collection()

    async def test_bm25_sends_actual_kiwi_text_and_filter_with_native_parameters(self):
        requests, events = [], []
        original = payload()
        original.update(text="脚 13本中 1本缺失.", bm25_source_text="다리 13개 중 1개 결손", bm25_text="다리 13 개 1 개 결손")
        processor = SimpleNamespace(query_text_async=AsyncMock(return_value="벼루 다리 결손"))

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={"result": {"points": [{"payload": original, "score": 2.75}]}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            store = QdrantBM25Store(settings(embedding_api_key="", bm25_k1=1.5, bm25_b=0.6), client,
                lexical_processor=processor, observer=lambda kind, data: events.append((kind, data)))
            rows = await store.search("벼루의 다리가 결손인가요?", RetrievalScope("art-1", ("record-1",), room=ROOM), 7)
            self.assertEqual(rows[0].text, original["text"])
            self.assertEqual(rows[0].score, 2.75)
            self.assertFalse(client.is_closed)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].url.path, "/collections/glance_text_v1/points/query")
        self.assertEqual(json.loads(requests[0].content), {
            "query": {"text": {"query": "벼루 다리 결손", "scoring": {"bm25": {"k": 1.5, "b": 0.6}}}},
            "using": BM25_FIELD, "filter": ROOM_FILTER,
            "limit": 7, "with_payload": True, "with_vector": False,
        })
        self.assertEqual(next(data["query"] for kind, data in events if kind == "bm25_query"), "벼루 다리 결손")
        self.assertEqual([data["stage"] for kind, data in events if kind == "stage_started"],
                         ["bm25_tokenization", "bm25_search"])
        processor.query_text_async.assert_awaited_once_with("벼루의 다리가 결손인가요?")

    async def test_bm25_empty_tokens_make_no_request_and_no_match_returns_empty(self):
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={"result": {"points": []}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            for text in ("  ", "없는 검색어"):
                store = QdrantBM25Store(settings(), client,
                    lexical_processor=SimpleNamespace(query_text_async=AsyncMock(return_value=text)))
                self.assertEqual(await store.search("질문", RetrievalScope("art", ("record-1",), room=ROOM), 5), [])
        self.assertEqual(len(requests), 1)

    async def test_bm25_tokenizer_errors_are_safe_and_never_become_empty_results(self):
        processor = SimpleNamespace(query_text_async=AsyncMock(side_effect=ValueError("private-query")))
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("HTTP must not run"))) as client:
            with self.assertRaises(RagAdapterError) as raised:
                await QdrantBM25Store(settings(), client, lexical_processor=processor).search(
                    "질문", RetrievalScope("art", ("record-1",), room=ROOM), 5)
            self.assertNotIn("private-query", str(raised.exception))

    async def test_bm25_request_cancellation_propagates(self):
        waiting = asyncio.Event()
        events = []

        async def handle(request):
            waiting.set()
            await asyncio.Event().wait()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            store = QdrantBM25Store(settings(), client,
                lexical_processor=SimpleNamespace(query_text_async=AsyncMock(return_value="뿔잔")),
                observer=lambda kind, data: events.append((kind, data)))
            task = asyncio.create_task(store.search("질문", RetrievalScope("art", ("record-1",), room=ROOM), 5))
            await asyncio.wait_for(waiting.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(client.is_closed)
        self.assertEqual(events[-1][1]["status"], "cancelled")

    async def test_bm25_tokenization_cancellation_does_not_start_qdrant_request(self):
        waiting = asyncio.Event()
        events = []

        async def tokenize(query):
            waiting.set()
            await asyncio.Event().wait()

        processor = SimpleNamespace(query_text_async=AsyncMock(side_effect=tokenize))
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("HTTP must not run"))) as client:
            store = QdrantBM25Store(settings(), client, lexical_processor=processor,
                observer=lambda kind, data: events.append((kind, data)))
            task = asyncio.create_task(store.search("질문", RetrievalScope("art", ("record-1",), room=ROOM), 5))
            await asyncio.wait_for(waiting.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual([data["stage"] for kind, data in events if kind == "stage_started"], ["bm25_tokenization"])
        self.assertEqual(events[-1][1]["status"], "cancelled")

    def test_bm25_configuration_validates_native_parameters(self):
        configured = RagSettings.from_env({"RAG_BM25_K1": "1.5", "RAG_BM25_B": "0.5", "RAG_BM25_FIELD": BM25_FIELD})
        self.assertEqual((configured.bm25_k1, configured.bm25_b, configured.bm25_field), (1.5, 0.5, BM25_FIELD))
        for changes in ({"bm25_k1": -1}, {"bm25_k1": float("inf")}, {"bm25_k1": True},
                        {"bm25_b": -0.1}, {"bm25_b": 1.1}, {"bm25_b": float("nan")}, {"bm25_field": ""}):
            with self.subTest(changes=changes), self.assertRaises(RagConfigurationError):
                settings(**changes)

    async def test_document_listing_paginates_groups_and_preserves_payload(self):
        requests = []
        first, second = payload("chunk-b", 1), payload("chunk-a", 0)
        first["provenance"]["custom_reference"] = "preserved"

        def handle(request):
            body = json.loads(request.content)
            requests.append(body)
            page = ({"points": [{"id": "1", "payload": first}], "next_page_offset": "next"}
                    if "offset" not in body else
                    {"points": [{"id": "2", "payload": second}], "next_page_offset": None})
            return httpx.Response(200, json={"result": page})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            result = await QdrantDenseStore(settings(), client).list_documents(RetrievalScope("art-1", ("record-1",), room=ROOM))
        self.assertEqual(result["total_chunks"], 2)
        self.assertEqual(len(result["documents"]), 1)
        self.assertEqual(result["documents"][0]["chunks"], [second, first])
        self.assertEqual(requests[1]["offset"], "next")
        self.assertTrue(all(r["filter"]["must"][0]["match"]["any"] == ["record-1"] for r in requests))
        self.assertTrue(all(r["with_payload"] and not r["with_vector"] for r in requests))

    async def test_document_listing_rejects_leak_duplicate_and_overflow(self):
        for values, limit in (([payload(record_id="wrong")], 500),
                              ([payload(), payload()], 500),
                              ([payload("a"), payload("b", 1)], 1)):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200,
                json={"result": {"points": [{"payload": v} for v in values], "next_page_offset": None}},
            ))) as client:
                with self.subTest(values=values, limit=limit), self.assertRaises(RagAdapterError):
                    await QdrantDenseStore(settings(), client).list_documents(
                        RetrievalScope("art-1", ("record-1",), room=ROOM), max_chunks=limit,
                    )

    async def test_document_listing_rejects_repeated_offset(self):
        calls = 0

        def handle(request):
            nonlocal calls
            calls += 1
            return httpx.Response(200, json={"result": {
                "points": [{"payload": payload(str(calls), calls)}], "next_page_offset": "same",
            }})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with self.assertRaisesRegex(RagAdapterError, "페이지"):
                await QdrantDenseStore(settings(), client).list_documents(RetrievalScope("art-1", ("record-1",), room=ROOM))
        self.assertEqual(calls, 2)

    async def test_jev_returns_both_decisions_and_uses_history(self):
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json=decision_response())

        request = RagRequest.from_core(make_context(), "그 무늬는 무엇인가요?")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            decision = await JevDecisionModel(settings(), client).decide(request)
        self.assertTrue(decision.needs_retrieval)
        self.assertFalse(decision.needs_rewrite)
        self.assertEqual(decision.retrieval_confidence, 0.9)
        self.assertEqual(decision.rewrite_confidence, 0.8)
        sent = json.loads(requests[0].content)
        self.assertEqual(set(sent["questions"]), {"needs_retrieval", "needs_rewrite"})
        self.assertEqual(sent["state"]["question"], request.question)
        self.assertNotIn("session_id", sent["state"])

    async def test_jev_preserves_independent_confidences_including_zero(self):
        for retrieval_confidence, rewrite_confidence in ((0.95, 0.16), (0.16, 0.95), (0.0, 1.0), (1.0, 0.0)):
            body = decision_response()
            for name, confidence in (("needs_retrieval", retrieval_confidence), ("needs_rewrite", rewrite_confidence)):
                selected = body["answers"][name]["choice"]
                top_probability = (1 + confidence) / 2
                body["answers"][name].update(confidence=confidence, probabilities={
                    selected: top_probability, "no" if selected == "yes" else "yes": 1 - top_probability})
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))) as client:
                with self.subTest(retrieval_confidence=retrieval_confidence, rewrite_confidence=rewrite_confidence):
                    decision = await JevDecisionModel(settings(), client).decide(RagRequest.from_core(make_context(), "질문"))
                    self.assertEqual(decision.retrieval_confidence, retrieval_confidence)
                    self.assertEqual(decision.rewrite_confidence, rewrite_confidence)

    async def test_jev_invalid_choice_probabilities_and_each_confidence_are_errors(self):
        for name in ("needs_retrieval", "needs_rewrite"):
            for key, value in (("choice", "maybe"), ("confidence", True), ("confidence", None),
                               ("confidence", -0.1), ("confidence", 1.1),
                               ("probabilities", {"yes": 0.9, "no": 0.9})):
                body = decision_response()
                body["answers"][name][key] = value
                async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))) as client:
                    with self.subTest(answer=name, key=key, value=value), self.assertRaises(RagAdapterError):
                        await JevDecisionModel(settings(), client).decide(RagRequest.from_core(make_context(), "질문"))

    async def test_text_stream_parses_split_multiline_sse_and_completion(self):
        text = (': comment\r\ndata: {"type":"response.output_text.delta",\r\n'
                'data: "delta":"안녕하세요"}\r\n\r\n'
                'data: {"type":"response.completed","response":{"status":"completed"}}')
        encoded = text.encode()
        stream = ByteStream([encoded[:65], encoded[65:67], encoded[67:]])
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            result = [part async for part in OpenAITextModel(settings(), client, model="configured-rewriter").stream(
                instructions="지침", input_text="입력",
            )]
            self.assertEqual(result, ["안녕하세요"])
            self.assertTrue(stream.closed)
            self.assertFalse(client.is_closed)
        body = json.loads(requests[0].content)
        self.assertEqual(body["model"], "configured-rewriter")
        self.assertFalse(body["store"])
        self.assertTrue(body["stream"])
        self.assertEqual(body["reasoning"], {"effort": "none"})
        self.assertNotIn("service_tier", body)

    async def test_text_stream_requires_normal_nonempty_completion(self):
        cases = [
            event_bytes({"type": "response.output_text.delta", "delta": "부분 답변"}),
            event_bytes({"type": "response.completed", "response": {"status": "completed"}}),
            event_bytes({"type": "response.failed", "error": {"message": "secret-llm"}}),
            event_bytes({"type": "response.incomplete"}),
            event_bytes({"type": "response.refusal.delta"}),
            b'data: {secret-llm}\n\n',
        ]
        for content in cases:
            stream = ByteStream([content])
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))) as client:
                with self.subTest(content=content), self.assertRaises(RagAdapterError) as raised:
                    _ = [part async for part in OpenAITextModel(settings(), client).stream(instructions="x", input_text="y")]
                self.assertNotIn("secret-llm", str(raised.exception))
                self.assertTrue(stream.closed)

    async def test_text_stream_early_close_and_cancel_release_response_only(self):
        for cancel in (False, True):
            stream = ByteStream([event_bytes({"type": "response.output_text.delta", "delta": "첫 답변"})], block=True)
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))) as client:
                result = OpenAITextModel(settings(), client).stream(instructions="x", input_text="y")
                self.assertEqual(await anext(result), "첫 답변")
                if cancel:
                    task = asyncio.create_task(anext(result))
                    await asyncio.wait_for(stream.waiting.wait(), 1)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                await result.aclose()
                self.assertTrue(stream.closed)
                self.assertFalse(client.is_closed)


if __name__ == "__main__":
    unittest.main()
