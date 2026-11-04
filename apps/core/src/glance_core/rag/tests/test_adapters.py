"""실제 네트워크 없이 HTTP 요청·payload·SSE 수명과 오류 경계를 확인합니다."""

import asyncio
import copy
import json
import unittest
from dataclasses import replace

import httpx

from glance_core.rag.adapters import (
    JevDecisionModel, OpenAIQueryEmbedder, OpenAITextModel, QdrantDenseStore,
)
from glance_core.rag.config import RagConfigurationError, RagSettings
from glance_core.rag.schemas import RagAdapterError, RagRequest, RetrievalScope
from glance_core.rag.tests.fakes import make_context


def settings(**changes):
    return replace(RagSettings(
        embedding_dimensions=2, embedding_api_key="secret-embedding",
        llm_api_key="secret-llm", decision_api_key="secret-decision",
    ), **changes)


def payload(chunk_id="chunk-a", index=0, record_id="record-1"):
    return {
        "chunk_id": chunk_id, "parent_doc_id": "doc-a", "chunk_index": index,
        "title": "뿔잔", "doc_type": "exhibit", "text": "곡선적인 굽다리 형태입니다.",
        "metadata": {"source": "박물관", "source_url": None, "record_ids": [record_id]},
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


def decision_response():
    return {"answers": {
        "needs_retrieval": {"type": "choice", "choice": "yes", "confidence": 0.9,
                            "probabilities": {"yes": 0.9, "no": 0.1}},
        "needs_rewrite": {"type": "choice", "choice": "no", "confidence": 0.8,
                          "probabilities": {"yes": 0.2, "no": 0.8}},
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
            rows = await store.search((1, 0), RetrievalScope("art-1", ("record-1",)), 5)
            self.assertEqual(rows[0].record_ids, ("record-1",))
            self.assertEqual(rows[0].score, 0.8)
            self.assertFalse(client.is_closed)
        body = json.loads(requests[1].content)
        self.assertEqual(body["filter"], {"must": [{"key": "metadata.record_ids", "match": {"any": ["record-1"]}}]})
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
            result = await QdrantDenseStore(settings(), client).list_documents(RetrievalScope("art-1", ("record-1",)))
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
                        RetrievalScope("art-1", ("record-1",)), max_chunks=limit,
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
                await QdrantDenseStore(settings(), client).list_documents(RetrievalScope("art-1", ("record-1",)))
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
        self.assertEqual(decision.confidence, 0.8)
        sent = json.loads(requests[0].content)
        self.assertEqual(set(sent["questions"]), {"needs_retrieval", "needs_rewrite"})
        self.assertEqual(sent["state"]["question"], request.question)
        self.assertNotIn("session_id", sent["state"])

    async def test_jev_invalid_choice_probabilities_and_confidence_are_errors(self):
        for key, value in (("choice", "maybe"), ("confidence", True), ("probabilities", {"yes": 0.9, "no": 0.9})):
            body = decision_response()
            body["answers"]["needs_rewrite"][key] = value
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))) as client:
                with self.subTest(key=key), self.assertRaises(RagAdapterError):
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
