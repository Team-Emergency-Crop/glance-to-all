"""실험실의 HTTP·history·메모리 제한·취소를 대역으로 확인합니다. 외부 API는 호출하지 않습니다."""

import asyncio
import hashlib
import json
import time
import unittest
from dataclasses import replace
from uuid import uuid4
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from glance_core.rag.auto_commentary import load_precomputed_intros
from glance_core.rag.config import RagSettings
from glance_core.rag.lab.api import LabStreamResponse, router
from glance_core.rag.lab.runtime import LabError, LabLimits, LabRun, LabRuntime, history_data
from glance_core.rag.lab.scenarios import SCENARIOS
from glance_core.rag.prompt import ANSWER_INSTRUCTIONS, ANSWER_INSTRUCTIONS_FEW_SHOT, DISPLAY_SENTENCE_INSTRUCTIONS
from glance_core.rag.schemas import DisplaySummary, RagAdapterError, TextDelta
from glance_core.rag.trace import observe_stage
from glance_core.rag.tests.test_adapters import ByteStream, collection_info, decision_response, event_bytes, payload


class Store:
    async def check_collection(self):
        return {"points_count": 362, "status": "green"}

    async def list_documents(self, scope):
        return {"artwork_id": scope.artwork_id, "documents": [], "total_chunks": 0}


class Answerer:
    def __init__(self):
        self.calls = []
        self.auto_flags = []
        self.closed = 0
        self.started = asyncio.Event()
        self.block = False
        self.error = False

    async def stream_answer(self, context, question, *, is_auto_commentary=False, rerank_enabled=False,
                            include_display_summary=False):
        self.calls.append((context, question))
        self.auto_flags.append(is_auto_commentary)
        self.started.set()
        try:
            yield TextDelta("실제 테스트 ")
            if self.block:
                await asyncio.Event().wait()
            if self.error:
                raise RuntimeError("private-provider-detail")
            yield TextDelta("답변입니다.")
            if include_display_summary:
                yield DisplaySummary(context.artwork.title, "화면 문구입니다.")
        finally:
            self.closed += 1


class LabTest(unittest.IsolatedAsyncioTestCase):
    async def test_pin_description_before_search_and_keep_additional_budget(self):
        artwork_id = "760_27001"
        description = f"exhibit:{artwork_id}:description"
        pinned = [dict(payload(f"desc-{i}", i, artwork_id), parent_doc_id=description) for i in (1, 0)]
        collection = dict(payload("collection", 0, artwork_id), parent_doc_id=f"exhibit:{artwork_id}:collection_description")
        queries = []
        prompts = []

        def handle(request):
            path = request.url.path
            if request.method == "GET":
                return httpx.Response(200, json=collection_info())
            body = json.loads(request.content)
            if path.endswith("/scroll"):
                items = pinned if any(f["key"] == "parent_doc_id" for f in body["filter"]["must"]) else pinned + [collection]
                return httpx.Response(200, json={"result": {
                    "points": [{"payload": item} for item in items], "next_page_offset": None,
                }})
            if path == "/v1/embeddings":
                return httpx.Response(200, json={"model": "text-embedding-3-small", "data": [{"index": 0, "embedding": [1, 0]}]})
            if path.endswith("/query"):
                filters = body["filter"]
                queries.append(filters)
                rows = [{"payload": collection, "score": 0.9}] if "must" in filters else []
                return httpx.Response(200, json={"result": {"points": rows}})
            self.assertEqual(path, "/v1/responses")
            prompts.append(json.loads(body["input"][-1]["content"]))
            return httpx.Response(200, stream=ByteStream([
                event_bytes({"type": "response.output_text.delta", "delta": "답변"}),
                event_bytes({"type": "response.completed", "response": {"status": "completed"}}),
            ]))

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        lab = LabRuntime(RagSettings(embedding_dimensions=2, embedding_api_key="test", llm_api_key="test"), client=client)
        self.addAsyncCleanup(lab.aclose)
        for scope, enabled in (("room", True), ("corpus", True), ("room", False)):
            with self.subTest(scope=scope, enabled=enabled):
                sid = lab.create_session(artwork_id)["session_id"]
                run = lab.start_run(sid, run_id=str(uuid4()), kind="question", question="어떤 뿔잔인가요?",
                                    preset="baseline", retrieval_mode="dense", search_scope=scope,
                                    final_k=1, pin_artwork_description=enabled)
                events = [event async for event in lab.events(run)]
                self.assertEqual(events[-1]["type"], "run_finished")
                self.assertEqual(events[0]["data"]["settings"]["pin_artwork_description"], enabled)
                retrieval = next(e["data"] for e in events if e["type"] == "retrieval")
                sources = next(e["data"]["sources"] for e in events if e["type"] == "sources")
                fixed_ids = ["desc-0", "desc-1"] if enabled else []
                other_ids = ["collection"] if scope == "room" else []
                self.assertEqual([e["chunk_id"] for e in retrieval.get("pinned_evidence", [])], fixed_ids)
                self.assertEqual([e["chunk_id"] for e in retrieval["evidence"]], other_ids)
                self.assertEqual([e["chunk_id"] for e in prompts[-1]["evidence"]], fixed_ids + other_ids)
                self.assertEqual(len(sources), len(fixed_ids + other_ids))
                self.assertEqual(prompts[-1]["retrieval"]["status"], "found")
                self.assertEqual("must" in queries[-1], scope == "room")
                self.assertEqual(queries[-1].get("must_not", []),
                                 [{"key": "chunk_id", "match": {"any": fixed_ids}}] if enabled else [])

    async def test_common_factory_preserves_lab_presets_trace_and_history(self):
        requests = []

        def handle(request):
            requests.append(request)
            if request.method == "GET":
                return httpx.Response(200, json=collection_info())
            if request.url.path == "/v1/embeddings":
                return httpx.Response(200, headers={"openai-processing-ms": "42.5"}, json={"model": "text-embedding-3-small",
                    "data": [{"index": 0, "embedding": [1, 0]}]})
            if request.url.path.endswith("/points/query"):
                return httpx.Response(200, json={"result": {"points": [
                    {"payload": payload(record_id="760_27001"), "score": 0.8},
                    {"payload": payload("chunk-b", 1, "760_27001"), "score": 0.6}]}})
            if request.url.host == "api.cohere.com":
                self.assertEqual(request.url.path, "/v2/rerank")
                self.assertEqual(request.headers["Authorization"], "Bearer dummy-cohere")
                body = json.loads(request.content)
                self.assertEqual((body["model"], body["top_n"]), ("rerank-v5.0-fast", 2))
                self.assertEqual(len(body["documents"]), 2)
                return httpx.Response(200, json={"results": [{"index": 1}, {"index": 0}]})
            if request.url.path.endswith("/points/scroll"):
                return httpx.Response(200, json={"result": {"points": [
                    {"payload": payload(record_id="760_27001")}], "next_page_offset": None}})
            if request.url.path == "/v1/systemone":
                return httpx.Response(200, json=decision_response())
            self.assertEqual(request.url.path, "/v1/responses")
            return httpx.Response(200, stream=ByteStream([
                event_bytes({"type": "response.output_text.delta", "delta": "뿔잔에 대한 답변입니다."}),
                event_bytes({"type": "response.completed", "response": {"status": "completed", "service_tier": "priority"}}),
            ]))

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        lab = LabRuntime(RagSettings(embedding_dimensions=2, embedding_api_key="embedding",
                                    llm_api_key="llm", decision_api_key="decision",
                                    reranker_api_key="dummy-cohere", final_k=5, generation_service_tier="fast"), client=client)
        try:
            sid = lab.create_session("760_27001")["session_id"]
            intro_run = lab.start_run(sid, run_id=str(uuid4()), kind="intro", question="", preset="baseline",
                                      rerank_enabled=True, pin_artwork_description=True, include_display_summary=True)
            intro_events = [event async for event in lab.events(intro_run)]
            intro = load_precomputed_intros().get("760_27001", "ko-KR")
            self.assertEqual(intro_events[-1]["type"], "run_finished")
            self.assertEqual(intro_events[-1]["data"]["answer"], intro.text)
            self.assertEqual([e["data"] for e in intro_events if e["type"] == "display_summary"],
                             [{"title": "뿔잔", "summary": intro.display_summary}])
            self.assertEqual(intro_events[-1]["data"]["timings"], {})
            cached = next(event["data"] for event in intro_events if event["type"] == "auto_commentary")
            self.assertEqual((cached["status"], cached["intro_version"]), ("hit", intro.intro_version))
            self.assertEqual(next(event["data"]["sources"] for event in intro_events if event["type"] == "sources"),
                             [source.label() for source in intro.sources])
            self.assertFalse(any(event["type"] in ("decision", "retrieval", "prompt") for event in intro_events))
            # Lab은 실행 전 collection 확인을 유지하되, 적중한 해설의 검색·모델 POST는 없습니다.
            self.assertEqual([request.method for request in requests], ["GET"])
            for index, preset in enumerate(("baseline", "conditional")):
                mode = "few_shot" if index == 0 else "zero_shot"
                instructions = ANSWER_INSTRUCTIONS_FEW_SHOT if index == 0 else ANSWER_INSTRUCTIONS
                if index == 0:
                    instructions += DISPLAY_SENTENCE_INSTRUCTIONS
                run = lab.start_run(sid, run_id=str(uuid4()), kind="question", question="이 작품은 무엇인가요?",
                                    preset=preset, rerank_enabled=index == 0, prompt_mode=mode,
                                    final_k=1 if index == 0 else None, include_display_summary=index == 0)
                events = [event async for event in lab.events(run)]
                self.assertEqual(events[-1]["type"], "run_finished")
                summaries = [e["data"] for e in events if e["type"] == "display_summary"]
                self.assertEqual(summaries, [{"title": "뿔잔", "summary": "뿔잔에 대한 답변입니다."}] if index == 0 else [])
                decision = next(e["data"] for e in events if e["type"] == "decision")
                self.assertEqual(decision["status"], "skipped" if index == 0 else "applied")
                prompts = [e["data"] for e in events if e["type"] == "prompt" and e["data"]["purpose"] == "answer"]
                self.assertEqual(len(prompts), 1)
                self.assertEqual(prompts[0]["instructions"], instructions)
                messages = json.loads(requests[-1].content)["input"]
                self.assertEqual(messages[0]["content"][0]["text"], ANSWER_INSTRUCTIONS_FEW_SHOT if index == 0 else ANSWER_INSTRUCTIONS)
                self.assertEqual(messages[0]["content"][0]["prompt_cache_breakpoint"], {"mode": "explicit"})
                if index == 0:
                    self.assertEqual(messages[1], {"role": "developer", "content": DISPLAY_SENTENCE_INSTRUCTIONS})
                self.assertEqual(messages[-1], {"role": "user", "content": prompts[0]["input_text"]})
                self.assertEqual(json.loads(requests[-1].content)["service_tier"], "fast")
                self.assertEqual(events[0]["data"]["settings"]["generation_service_tier"], "fast")
                self.assertEqual(next(e["data"]["service_tier"] for e in events if e["type"] == "generation_response"), "priority")
                self.assertEqual(events[0]["data"]["settings"]["prompt_mode"], mode)
                self.assertEqual(events[0]["data"]["prompt_sha256"]["answer"], hashlib.sha256(instructions.encode()).hexdigest())
                actual = json.loads(prompts[0]["input_text"])
                self.assertEqual(len(actual["recent_dialogue"]), 1 + index * 2)
                self.assertEqual(actual["recent_dialogue"][0], {"role": "assistant", "text": intro.text})
                self.assertFalse(any(event["type"] == "auto_commentary" for event in events))
                self.assertEqual(len(actual["evidence"]), 1 if index == 0 else 2)
                self.assertEqual(events[0]["data"]["settings"]["final_k"], 1 if index == 0 else 5)
                self.assertEqual(actual["evidence"][0]["chunk_id"], "chunk-b" if index == 0 else "chunk-a")
                retrieval = next(e["data"] for e in events if e["type"] == "retrieval")
                self.assertEqual(retrieval["evidence"][0]["record_ids"], ("760_27001",))
                timings = events[-1]["data"]["timings"]
                expected_stages = {"retrieval", "embedding", "dense_search", "generation"}
                if index:
                    expected_stages.add("routing")
                else:
                    expected_stages.add("reranking")
                self.assertEqual(set(timings), expected_stages)
                self.assertEqual(timings["embedding"]["openai_processing_ms"], 42.5)
                self.assertEqual(next(e["data"] for e in events if e["type"] == "embedding_response"),
                                 {"openai_processing_ms": 42.5})
                for timing in timings.values():
                    self.assertEqual(timing["status"], "completed")
                    self.assertGreaterEqual(timing["duration_ms"], 0)
                self.assertEqual([e["seq"] for e in events], list(range(len(events))))
                self.assertFalse(client.is_closed)
            self.assertEqual(sum(r.url.host == "api.typesafe.ai" for r in requests), 1)
            self.assertEqual(sum(r.url.host == "api.cohere.com" for r in requests), 1)
            self.assertEqual(len(history_data(lab.get_session(sid).history)), 5)
        finally:
            await lab.aclose()
        self.assertTrue(client.is_closed)

    async def asyncSetUp(self):
        self.answerer = Answerer()
        self.settings_seen = []

        def factory(settings, observer, prompt_mode):
            self.settings_seen.append(settings)
            return self.answerer

        settings = RagSettings(embedding_api_key="dummy-embedding", llm_api_key="dummy-llm", decision_api_key="dummy-decision")
        self.lab = LabRuntime(settings, service_factory=factory, store=Store())
        self.sid = self.lab.create_session("760_27001")["session_id"]
        app = FastAPI()
        app.state.rag_lab = self.lab
        app.include_router(router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.lab.aclose()

    def start_run(self, *, kind="question", question="질문", preset="conditional", sid=None, retrieval_mode="dense"):
        return self.lab.start_run(sid or self.sid, run_id=str(uuid4()), kind=kind, question=question, preset=preset,
                                  retrieval_mode=retrieval_mode)

    async def collect(self, run):
        return [event async for event in self.lab.events(run)]

    async def test_http_runs_return_ndjson_and_keep_history(self):
        response = await self.client.post(f"/api/rag-lab/sessions/{self.sid}/runs", json={
            "run_id": str(uuid4()), "kind": "question", "question": "질문", "preset": "conditional"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/x-ndjson", response.headers["content-type"])
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertEqual(events[-1]["type"], "run_finished")
        self.assertEqual([e["seq"] for e in events], list(range(len(events))))
        self.assertEqual(events[0]["data"]["history"], [])
        self.assertEqual(events[0]["data"]["settings"]["prompt_mode"], "zero_shot")
        self.assertFalse(events[0]["data"]["settings"]["include_display_summary"])
        self.assertFalse(any(event["type"] == "display_summary" for event in events))
        self.assertEqual(len(history_data(self.lab.get_session(self.sid).history)), 2)
        self.assertFalse(self.answerer.auto_flags[-1])
        self.assertIsNone(self.lab.get_session(self.sid).active)
        self.assertNotIn("dummy-", response.text)

    async def test_http_display_summary_is_separate_from_answer_and_history(self):
        path = f"/api/rag-lab/sessions/{self.sid}/runs"
        body = {"run_id": str(uuid4()), "kind": "question", "question": "질문"}
        invalid = await self.client.post(path, json={**body, "include_display_summary": "false"})
        self.assertEqual(invalid.status_code, 422)
        response = await self.client.post(path, json={**body, "include_display_summary": True})
        self.assertEqual(response.status_code, 200)
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertTrue(events[0]["data"]["settings"]["include_display_summary"])
        self.assertEqual([e["data"] for e in events if e["type"] == "display_summary"],
                         [{"title": "뿔잔", "summary": "화면 문구입니다."}])
        self.assertEqual(events[-1]["data"]["answer"], "실제 테스트 답변입니다.")
        self.assertEqual(history_data(self.lab.get_session(self.sid).history)[-1],
                         {"role": "assistant", "text": "실제 테스트 답변입니다."})

    async def test_few_shot_prewarm_matches_generation_and_measures_cache_usage(self):
        requests = []
        usage = {"input_tokens": 2100, "input_tokens_details": {"cached_tokens": 1800, "cache_write_tokens": 0}}

        def handle(request):
            body = json.loads(request.content)
            if request.url.path == "/v1/embeddings":
                return httpx.Response(200, json={"model": body["model"], "data": [{"index": 0, "embedding": [1, 0]}]})
            if request.url.path.endswith("/points/query"):
                return httpx.Response(200, json={"result": {"points": []}})
            self.assertEqual(request.url.path, "/v1/responses")
            requests.append(body)
            if body["prompt_cache_options"].get("prewarm"):
                return httpx.Response(200, json={"status": "completed", "output": [], "usage": {
                    "input_tokens": 1800, "input_tokens_details": {"cache_write_tokens": 1800}}})
            return httpx.Response(200, stream=ByteStream([
                event_bytes({"type": "response.output_text.delta", "delta": "해설입니다."}),
                event_bytes({"type": "response.completed", "response": {"status": "completed", "usage": usage}}),
            ]))

        self.lab.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.lab.settings = replace(self.lab.settings, embedding_dimensions=2)
        self.lab.service_factory = self.lab._make_service
        options = {"prompt_mode": "few_shot", "generation_service_tier": "fast"}
        warm = await self.client.post("/api/rag-lab/prewarm", json=options)
        self.assertEqual(warm.status_code, 200, warm.text)
        self.assertEqual(warm.json()["cache_write_tokens"], 1800)
        self.assertNotIn("cached_tokens", warm.json())
        self.assertEqual(history_data(self.lab.get_session(self.sid).history), [])
        result = await self.client.post(f"/api/rag-lab/sessions/{self.sid}/runs", json={
            **options, "question": "이 작품의 재료는?", "kind": "question", "run_id": str(uuid4()),
            "preset": "baseline", "search_scope": "corpus", "include_display_summary": True})
        events = [json.loads(line) for line in result.text.splitlines()]
        self.assertEqual(events[-1]["type"], "run_finished", events[-1])
        prewarm, actual = requests
        self.assertEqual(prewarm["prompt_cache_options"], {"mode": "explicit", "ttl": "30m", "prewarm": True})
        self.assertEqual(actual["prompt_cache_options"], {"mode": "explicit", "ttl": "30m"})
        self.assertEqual(prewarm["input"], actual["input"][:1])
        self.assertEqual(prewarm["input"][0]["content"][0]["text"], ANSWER_INSTRUCTIONS_FEW_SHOT)
        self.assertEqual(actual["input"][1], {"role": "developer", "content": DISPLAY_SENTENCE_INSTRUCTIONS})
        for body in requests:
            self.assertEqual(body["service_tier"], "fast")
            self.assertEqual(body["model"], self.lab.settings.llm_model)
        self.assertEqual(next(e["data"] for e in events if e["type"] == "generation_response"),
                         {"input_tokens": 2100, "cached_tokens": 1800, "cache_write_tokens": 0})
        self.assertGreaterEqual(next(e["data"]["duration_ms"] for e in events if e["type"] == "generation_first_text"), 0)

    async def test_service_tiers_are_independent_per_run(self):
        calls = []

        def handle(request):
            if request.url.path == "/v1/embeddings":
                return httpx.Response(200, json={"model": "text-embedding-3-small", "data": [{"index": 0, "embedding": [1, 0]}]})
            if request.url.path.endswith("/points/query"):
                return httpx.Response(200, json={"result": {"points": []}})
            self.assertEqual(request.url.path, "/v1/responses")
            tier = json.loads(request.content).get("service_tier")
            calls.append(tier)
            return httpx.Response(200, stream=ByteStream([
                event_bytes({"type": "response.output_text.delta", "delta": "텍스트"}),
                event_bytes({"type": "response.completed", "response": {"status": "completed", "service_tier": tier or "default"}}),
            ]))

        self.lab.settings = replace(self.lab.settings, embedding_dimensions=2, decision_api_key="")
        self.lab.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.lab.service_factory = self.lab._make_service
        path = f"/api/rag-lab/sessions/{self.sid}/runs"
        body = {"kind": "question", "question": "어떤 작품인가요?", "preset": "always_rewrite", "search_scope": "corpus"}
        for rewrite, generation in (("default", "default"), ("fast", "default"), ("default", "fast"), ("fast", "fast"), (None, None)):
            with self.subTest(rewrite=rewrite, generation=generation):
                calls.clear()
                response = await self.client.post(path, json={**body, "run_id": str(uuid4()),
                    "rewrite_service_tier": rewrite, "generation_service_tier": generation})
                self.assertEqual(response.status_code, 200)
                events = [json.loads(line) for line in response.text.splitlines()]
                self.assertEqual(events[-1]["type"], "run_finished", events[-1])
                self.assertEqual(calls, [rewrite or "fast", generation])
                settings = events[0]["data"]["settings"]
                self.assertEqual([settings["rewrite_service_tier"], settings["generation_service_tier"]], calls)
                for stage, event, expected in (("rewriting", "rewrite_response", rewrite or "fast"),
                                               ("generation", "generation_response", generation or "default")):
                    self.assertEqual(next(e["data"]["service_tier"] for e in events if e["type"] == event), expected)
                    self.assertEqual(events[-1]["data"]["timings"][stage]["status"], "completed")
        for field in ("rewrite_service_tier", "generation_service_tier"):
            response = await self.client.post(path, json={**body, "run_id": str(uuid4()), field: "unsupported"})
            self.assertEqual(response.status_code, 422)

    async def test_unconfirmed_questions_use_real_routing_and_preserve_history(self):
        requests = []

        def handle(request):
            requests.append(request.url.path)
            if request.url.path == "/v1/systemone":
                response = decision_response()
                response["answers"]["needs_retrieval"] = response["answers"]["needs_rewrite"]
                return httpx.Response(200, json=response)
            self.assertEqual(request.url.path, "/v1/responses")
            return httpx.Response(200, stream=ByteStream([
                event_bytes({"type": "response.output_text.delta", "delta": "앞서 설명한 뿔잔입니다."}),
                event_bytes({"type": "response.completed", "response": {"status": "completed"}}),
            ]))

        self.lab.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.lab.service_factory = self.lab._make_service
        path = f"/api/rag-lab/sessions/{self.sid}/runs"

        async def post(**body):
            response = await self.client.post(path, json={"run_id": str(uuid4()), **body})
            self.assertEqual(response.status_code, 200)
            return [json.loads(line) for line in response.text.splitlines()]

        intro = await post(kind="intro", preset="baseline")
        self.assertEqual(intro[0]["data"]["artwork"]["id"], "760_27001")
        intro_history = intro[-1]["data"]["history"]
        question = "지금 보는 작품의 재질은 무엇인가요?"
        events = await post(kind="question", question=question, preset="baseline",
                            unconfirmed_artwork=True, include_display_summary=True)
        self.assertIsNone(events[0]["data"]["artwork"])
        self.assertEqual(events[0]["data"]["history"], intro_history)
        self.assertEqual(events[-1]["type"], "run_finished")
        end = events[-1]["data"]
        self.assertEqual((end["status"], end["outcome"], end["notice"]),
                         ("completed", "artwork_identification_required", "식별할 수 없습니다."))
        self.assertEqual(end["answer"], "")
        self.assertIsNone(end["first_text_ms"])
        self.assertFalse(any(e["type"] in ("text_delta", "display_summary", "prompt", "sources") for e in events))
        self.assertEqual(requests, [])
        expected_history = intro_history + [{"role": "user", "text": question}]
        self.assertEqual(end["history"], expected_history)
        self.assertEqual(history_data(self.lab.get_session(self.sid).history), expected_history)

        events = await post(kind="question", question="아까 설명을 한 문장으로 요약해 주세요.",
                            preset="conditional", unconfirmed_artwork=True)
        self.assertIsNone(events[0]["data"]["artwork"])
        self.assertEqual(events[0]["data"]["history"], expected_history)
        self.assertEqual(requests, ["/v1/systemone", "/v1/responses"])
        self.assertEqual(events[-1]["type"], "run_finished")
        self.assertEqual(events[-1]["data"]["answer"], "앞서 설명한 뿔잔입니다.")
        self.assertEqual(events[-1]["data"]["history"], history_data(self.lab.get_session(self.sid).history))
        restored = await post(kind="intro", preset="baseline")
        self.assertEqual(restored[0]["data"]["artwork"], intro[0]["data"]["artwork"])

    async def test_unconfirmed_intro_rejected_and_empty_answer_remains_an_error(self):
        path = f"/api/rag-lab/sessions/{self.sid}/runs"
        response = await self.client.post(path, json={"run_id": str(uuid4()), "kind": "intro",
                                                     "unconfirmed_artwork": True})
        self.assertEqual(response.status_code, 422)

        async def empty(*args, **kwargs):
            yield TextDelta("")

        with patch.object(self.answerer, "stream_answer", empty):
            events = await self.collect(self.start_run())
        self.assertEqual(events[-1]["type"], "run_error")
        self.assertEqual(events[-1]["data"]["message"], "생성된 답변이 비어 있습니다.")

    async def test_http_reranking_requires_key_only_for_selected_run(self):
        path = f"/api/rag-lab/sessions/{self.sid}/runs"
        body = {"run_id": str(uuid4()), "kind": "question", "question": "질문", "rerank_enabled": True}
        response = await self.client.post(path, json=body)
        self.assertEqual(response.status_code, 503)
        self.assertIn("RAG_RERANKER_API_KEY", response.json()["detail"])
        self.assertIsNone(self.lab.get_session(self.sid).active)
        self.lab.settings = replace(self.lab.settings, reranker_api_key="dummy-cohere")
        response = await self.client.post(path, json=body)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.settings_seen[-1].rerank_enabled)
        self.assertNotIn("dummy-cohere", response.text)

    async def test_intro_uses_selected_title_in_all_modes_and_records_only_assistant(self):
        self.lab.bm25_store = Store()
        for artwork_id, expected_question in (
            ("760_27001", "뿔잔에 대해 짧게 소개해 주세요."),
            ("760_50001", "청자 새모양 주자에 대해 짧게 소개해 주세요."),
        ):
            for mode in ("dense", "bm25", "hybrid"):
                with self.subTest(artwork_id=artwork_id, mode=mode):
                    sid = self.lab.create_session(artwork_id)["session_id"]
                    events = await self.collect(self.start_run(
                        sid=sid, kind="intro", question="입력 무시",
                        preset="conditional", retrieval_mode=mode,
                    ))
                    context, question = self.answerer.calls[-1]
                    self.assertEqual(context.artwork.artwork_id, artwork_id)
                    self.assertEqual(question, expected_question)
                    self.assertTrue(self.answerer.auto_flags[-1])
                    self.assertEqual(events[0]["data"]["question"], question)
                    self.assertEqual(self.settings_seen[-1].retrieval_mode.value, mode)
                    self.assertEqual(self.settings_seen[-1].retrieval_policy.value, "always")
                    self.assertEqual(self.settings_seen[-1].rewrite_mode.value, "off")
                    history = history_data(self.lab.get_session(sid).history)
                    self.assertEqual([m["role"] for m in history], ["assistant"])
                    self.assertEqual(events[0]["data"]["kind"], "intro")
                    self.assertEqual(events[-1]["type"], "run_finished")

    async def test_bm25_runs_without_embedding_or_decision_key_and_reports_independent_readiness(self):
        self.lab.settings = replace(self.lab.settings, embedding_api_key="", decision_api_key="", retrieval_mode="bm25")
        self.lab.bm25_store = Store()
        status = await self.lab.status()
        self.assertTrue(status["ready"])
        self.assertTrue(status["modes"]["bm25"]["ready"])
        self.assertFalse(status["modes"]["dense"]["ready"])
        self.assertFalse(status["modes"]["hybrid"]["ready"])
        events = await self.collect(self.start_run(kind="intro", retrieval_mode="bm25"))
        self.assertEqual(events[-1]["type"], "run_finished")
        self.assertEqual(events[0]["data"]["settings"]["retrieval_mode"], "bm25")
        with self.assertRaises(LabError) as raised:
            self.start_run(retrieval_mode="bm25", preset="conditional")
        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn("Jev", str(raised.exception))
        for mode in ("dense", "hybrid"):
            with self.assertRaises(LabError):
                self.start_run(retrieval_mode=mode, preset="baseline")

    async def test_missing_bm25_index_does_not_disable_dense_and_generation_key_is_always_required(self):
        class MissingBM25(Store):
            async def check_collection(self):
                raise RagAdapterError("no BM25 index")

        self.lab.bm25_store = MissingBM25()
        status = await self.lab.status()
        self.assertTrue(status["modes"]["dense"]["ready"])
        self.assertFalse(status["modes"]["bm25"]["ready"])
        self.assertIn("BM25", status["modes"]["bm25"]["error"])
        self.assertIn("no BM25 index", status["modes"]["bm25"]["error"])
        self.assertFalse(status["modes"]["hybrid"]["ready"])
        events = await self.collect(self.start_run(retrieval_mode="bm25", preset="baseline"))
        self.assertEqual(events[-1]["type"], "run_error")
        self.assertEqual(self.answerer.calls, [])
        self.lab.settings = replace(self.lab.settings, llm_api_key="")
        self.lab.bm25_store = Store()
        status = await self.lab.status()
        self.assertTrue(all(not entry["ready"] for entry in status["modes"].values()))
        with self.assertRaises(LabError):
            self.start_run(retrieval_mode="bm25", preset="baseline")

    async def test_qdrant_failures_reach_status_documents_and_run_without_private_details(self):
        detail = "private-provider-body"

        def handle(request):
            if isinstance(failure, int):
                return httpx.Response(failure, json={"status": {"error": detail}})
            raise failure(detail, request=request)

        settings = replace(self.lab.settings, qdrant_url="http://private-qdrant-host:6333",
                           qdrant_api_key="private-qdrant-key", qdrant_collection="glance_text_hybrid_v3")
        lab = LabRuntime(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
        self.addAsyncCleanup(lab.aclose)
        app = FastAPI()
        app.state.rag_lab = lab
        app.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for failure, expected in ((404, "HTTP 404"), (401, "HTTP 401"), (403, "HTTP 403"), (500, "HTTP 500"),
                                      (httpx.ConnectError, "연결하지 못했습니다"), (httpx.ReadTimeout, "시간이 초과")):
                with self.subTest(failure=failure):
                    response = await client.get("/api/rag-lab/status")
                    self.assertEqual(response.status_code, 200)
                    modes = response.json()["modes"]
                    for mode in ("dense", "bm25", "hybrid"):
                        self.assertFalse(modes[mode]["ready"])
                        self.assertIn(expected, modes[mode]["error"])
                    docs = await client.get("/api/rag-lab/exhibits/760_27001/documents")
                    self.assertEqual(docs.status_code, 503)
                    self.assertIn("760_27001", docs.json()["detail"])
                    self.assertIn(settings.qdrant_collection, docs.json()["detail"])
                    self.assertIn(expected, docs.json()["detail"])
                    self.assertNotIn("private-", response.text + docs.text)

            failure = 404
            sid = lab.create_session("760_27001")["session_id"]
            events = await self.collect(lab.start_run(sid, run_id=str(uuid4()), kind="question",
                                                      question="질문", preset="baseline"))
            self.assertEqual(events[-1]["type"], "run_error")
            self.assertIn("HTTP 404", events[-1]["data"]["message"])
            self.assertNotIn("private-", json.dumps(events))

    async def test_qdrant_schema_errors_display_the_local_validation_reason(self):
        def handle(request):
            if request.method == "GET":
                return httpx.Response(200, json=collection_info())
            return httpx.Response(200, json={"result": {"points": "private-payload", "next_page_offset": None}})

        lab = LabRuntime(self.lab.settings, client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
        self.addAsyncCleanup(lab.aclose)
        status = await lab.status()
        self.assertIn("임베딩 모델·차원·벡터 설정", status["modes"]["dense"]["error"])
        self.assertIn("full-text 인덱스", status["modes"]["bm25"]["error"])
        with self.assertRaisesRegex(LabError, "연결 자료 payload 또는 페이지 형식 오류") as raised:
            await lab.documents("760_27001")
        self.assertNotIn("private-payload", str(raised.exception))

    async def test_payload_listing_and_bm25_do_not_require_a_compatible_dense_index(self):
        class IncompatibleDense(Store):
            async def check_collection(self):
                raise RagAdapterError("dense model mismatch")

        self.lab.settings = replace(self.lab.settings, embedding_api_key="", retrieval_mode="bm25")
        self.lab.store = IncompatibleDense()
        self.lab.bm25_store = Store()
        status = await self.lab.status()
        self.assertTrue(status["modes"]["bm25"]["ready"])
        self.assertFalse(status["modes"]["dense"]["ready"])
        documents = await self.lab.documents("760_27001")
        self.assertEqual(documents["artwork_id"], "760_27001")

        class MissingCollection(Store):
            async def list_documents(self, scope):
                raise RagAdapterError("collection missing")

        self.lab.store = MissingCollection()
        with self.assertRaises(LabError) as raised:
            await self.lab.documents("760_27001")
        self.assertEqual(raised.exception.status_code, 503)

    async def test_api_mode_and_policy_are_independent_and_final_k_uses_selected_branch_budget(self):
        self.lab.settings = replace(self.lab.settings, bm25_candidates=2)
        self.lab.bm25_store = Store()
        for mode, expected_k in (("bm25", 2), ("hybrid", 5), ("dense", 5)):
            response = await self.client.post(f"/api/rag-lab/sessions/{self.sid}/runs", json={
                "run_id": str(uuid4()), "kind": "question", "question": "질문",
                "preset": "conditional", "retrieval_mode": mode})
            self.assertEqual(response.status_code, 200)
            events = [json.loads(line) for line in response.text.splitlines()]
            settings = events[0]["data"]["settings"]
            self.assertEqual((settings["retrieval_mode"], settings["final_k"]), (mode, expected_k))
            self.assertEqual(settings["retrieval_policy"], "conditional")
            self.assertEqual(settings["rewrite_mode"], "conditional")
            self.assertEqual(events[-1]["type"], "run_finished")
        response = await self.client.post(f"/api/rag-lab/sessions/{self.sid}/runs", json={
            "run_id": str(uuid4()), "kind": "intro", "retrieval_mode": "invalid"})
        self.assertEqual(response.status_code, 422)

    async def test_api_final_k_override_and_bounds(self):
        self.lab.settings = replace(self.lab.settings, bm25_candidates=3, rerank_candidates=6, reranker_api_key="test")
        self.lab.bm25_store = Store()
        path = f"/api/rag-lab/sessions/{self.sid}/runs"
        body = {"kind": "question", "question": "질문", "preset": "baseline"}
        for mode, rerank, limit in (("dense", False, 20), ("bm25", False, 3), ("hybrid", True, 6)):
            options = {**body, "retrieval_mode": mode, "rerank_enabled": rerank}
            for invalid in (0, -1, 1.5, True, "2", limit + 1):
                with self.subTest(mode=mode, invalid=invalid):
                    response = await self.client.post(path, json={**options, "run_id": str(uuid4()), "final_k": invalid})
                    self.assertEqual(response.status_code, 422)
            response = await self.client.post(path, json={**options, "run_id": str(uuid4()), "final_k": limit})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.settings_seen[-1].final_k, limit)
        self.assertEqual(self.lab.settings.final_k, 5)

    async def test_startup_prepares_kiwi_for_selectable_modes_with_dense_default(self):
        with patch.dict("os.environ", {"RAG_LLM_API_KEY": "test", "RAG_RETRIEVAL_MODE": "dense"}, clear=True), \
                patch("glance_core.rag.lexical.KiwiTextProcessor") as factory:
            factory.return_value.query_text_async = AsyncMock()
            lab = await LabRuntime.from_env()
            try:
                factory.assert_called_once_with(eager=True)
                self.assertIs(lab.bm25_store.lexical_processor, factory.return_value)
                factory.return_value.query_text_async.assert_awaited_once_with("안녕하세요")
            finally:
                await lab.aclose()

    async def test_service_factory_reuses_lexical_processor_across_runs(self):
        processor = object()
        client = httpx.AsyncClient()
        lab = LabRuntime(self.lab.settings, client=client, lexical_processor=processor)
        try:
            with patch("glance_core.rag.lab.runtime.build_rag_service", return_value=self.answerer) as factory:
                lab._make_service(replace(lab.settings, retrieval_mode="bm25"), lambda *_: None, "zero_shot")
                lab._make_service(replace(lab.settings, retrieval_mode="hybrid"), lambda *_: None, "zero_shot")
            self.assertEqual(factory.call_count, 2)
            self.assertTrue(all(call.kwargs["lexical_processor"] is processor for call in factory.call_args_list))
        finally:
            await lab.aclose()

    async def test_current_question_excluded_and_history_bounded(self):
        for index in range(6):
            await self.collect(self.start_run(question=f"질문{index}"))
        context, question = self.answerer.calls[-1]
        self.assertEqual(question, "질문5")
        self.assertEqual(len(context.recent_dialogue), 8)
        self.assertNotIn(question, [m.text for m in context.recent_dialogue])
        self.assertEqual(len(history_data(self.lab.get_session(self.sid).history)), 8)

    async def test_generated_but_unsent_answer_keeps_slot_and_is_not_history(self):
        first = self.start_run()
        await first.task
        self.assertEqual([m["role"] for m in history_data(self.lab.get_session(self.sid).history)], ["user"])
        with self.assertRaises(LabError) as raised:
            self.start_run()
        self.assertEqual(raised.exception.status_code, 409)
        self.assertTrue((await self.lab.cancel(self.sid, first.run_id))["cancelled"])
        events = await self.collect(first)
        self.assertEqual(events[-1]["type"], "run_cancelled")
        self.assertEqual([e["seq"] for e in events], list(range(len(events))))
        self.assertEqual(len(history_data(self.lab.get_session(self.sid).history)), 1)

    async def test_immediate_cancel_before_producer_starts(self):
        run = self.start_run()
        await self.lab.cancel(self.sid, run.run_id)
        self.assertEqual((await self.collect(run))[-1]["type"], "run_cancelled")
        self.assertIsNone(self.lab.get_session(self.sid).active)
        self.assertEqual(self.answerer.calls, [])

    async def test_early_consumer_close_cancels_provider_and_drops_partial_history(self):
        self.answerer.block = True
        run = self.start_run()
        stream = self.lab.events(run)
        while (await anext(stream))["type"] != "text_delta":
            pass
        await stream.aclose()
        self.assertTrue(run.task.done())
        self.assertEqual(self.answerer.closed, 1)
        self.assertIsNone(self.lab.get_session(self.sid).active)
        self.assertEqual([m["role"] for m in history_data(self.lab.get_session(self.sid).history)], ["user"])

    async def test_stale_cancel_does_not_cancel_active_run(self):
        self.answerer.block = True
        run = self.start_run()
        self.assertFalse((await self.lab.cancel(self.sid, str(uuid4())))["cancelled"])
        self.assertIs(self.lab.get_session(self.sid).active, run)
        await self.lab.cancel(self.sid, run.run_id)
        await self.collect(run)

    async def test_timeout_and_errors_are_terminal_without_assistant_history(self):
        self.lab.limits = replace(self.lab.limits, run_timeout=0.02)
        self.answerer.block = True
        events = await self.collect(self.start_run())
        self.assertEqual(events[-1]["type"], "run_error")
        self.assertIn("초과", events[-1]["data"]["message"])
        self.answerer.block, self.answerer.error = False, True
        events = await self.collect(self.start_run())
        self.assertNotIn("private-provider-detail", json.dumps(events))
        self.assertTrue(all(m["role"] == "user" for m in history_data(self.lab.get_session(self.sid).history)))

    async def test_sessions_are_isolated_and_expire(self):
        await self.collect(self.start_run())
        other = self.lab.create_session("759_27635")["session_id"]
        await self.collect(self.start_run(sid=other))
        self.assertEqual(self.answerer.calls[-1][0].artwork.artwork_id, "759_27635")
        self.assertEqual(len(self.answerer.calls[-1][0].recent_dialogue), 0)
        self.lab.sessions[self.sid].touched = time.monotonic() - 1801
        with self.assertRaises(LabError) as raised:
            self.lab.get_session(self.sid)
        self.assertEqual(raised.exception.status_code, 404)
        self.assertIn(other, self.lab.sessions)

    async def test_session_and_global_active_limits(self):
        self.lab.limits = LabLimits(max_sessions=2, max_active_runs=1)
        other = self.lab.create_session("759_27635")["session_id"]
        with self.assertRaises(LabError) as raised:
            self.lab.create_session("759_27635")
        self.assertEqual(raised.exception.status_code, 429)
        run = self.start_run()
        await run.task
        with self.assertRaises(LabError) as raised:
            self.start_run(sid=other)
        self.assertEqual(raised.exception.status_code, 429)
        await self.collect(run)

    async def test_api_validation_and_read_only_document_listing(self):
        exhibits = (await self.client.get("/api/rag-lab/exhibits")).json()["exhibits"]
        self.assertEqual(len(exhibits), 13)
        self.assertEqual(len(SCENARIOS), 13)
        self.assertEqual((await self.client.post("/api/rag-lab/sessions", json={"artwork_id": "UNKNOWN"})).status_code, 422)
        self.assertEqual((await self.client.get("/api/rag-lab/exhibits/760_27001/documents")).status_code, 200)
        self.assertEqual((await self.client.get("/api/rag-lab/exhibits/UNKNOWN/documents")).status_code, 404)
        for question in (" ", "a" * 2001):
            response = await self.client.post(f"/api/rag-lab/sessions/{self.sid}/runs", json={
                "run_id": str(uuid4()), "kind": "question", "question": question})
            self.assertEqual(response.status_code, 422)

    async def test_missing_configuration_only_disables_lab(self):
        with patch.dict("os.environ", {"RAG_ROUTING_MODE": "rules"}, clear=True):
            disabled = await LabRuntime.from_env()
        try:
            status = await disabled.status()
            self.assertFalse(status["ready"])
            with self.assertRaises(LabError) as raised:
                sid = disabled.create_session("760_27001")["session_id"]
                disabled.start_run(sid, run_id=str(uuid4()), kind="intro", question="", preset="baseline")
            self.assertEqual(raised.exception.status_code, 503)
        finally:
            await disabled.aclose()

    async def test_new_exhibits_support_documents_intro_and_questions(self):
        exhibits = (await self.client.get("/api/rag-lab/exhibits")).json()["exhibits"]
        self.assertEqual(len({item["id"] for item in exhibits}), 13)
        for artwork_id, title in (("760_50000", "흑색 도기 크라테르"), ("760_50001", "청자 새모양 주자")):
            item = next(item for item in exhibits if item["id"] == artwork_id)
            self.assertEqual(item["title"], title)
            self.assertEqual([q["kind"] for q in item["questions"]], ["supported", "insufficient"])
            response = await self.client.post("/api/rag-lab/sessions", json={"artwork_id": artwork_id})
            self.assertEqual(response.status_code, 201)
            sid = response.json()["session_id"]
            documents = await self.client.get(f"/api/rag-lab/exhibits/{artwork_id}/documents")
            self.assertEqual(documents.json()["artwork_id"], artwork_id)
            for kind, question in [("intro", ""), *[("question", q["text"]) for q in item["questions"]]]:
                events = await self.collect(self.start_run(sid=sid, kind=kind, question=question))
                self.assertEqual(events[-1]["type"], "run_finished")
                self.assertEqual(self.answerer.calls[-1][0].artwork.artwork_id, artwork_id)

    async def test_cancel_retains_stage_time_when_pending_events_are_discarded(self):
        started = asyncio.Event()

        class TimedAnswerer:
            def __init__(self, observer):
                self.observer = observer

            async def stream_answer(self, context, question, *, is_auto_commentary=False, rerank_enabled=False,
                                    include_display_summary=False):
                with observe_stage(self.observer, "generation"):
                    yield TextDelta("부분 답변")
                    started.set()
                    await asyncio.Event().wait()

        self.lab.service_factory = lambda settings, observer, prompt_mode: TimedAnswerer(observer)
        run = self.start_run()
        await asyncio.wait_for(started.wait(), 1)
        await self.lab.cancel(self.sid, run.run_id)
        events = await self.collect(run)
        self.assertEqual([event["type"] for event in events], ["run_cancelled"])
        timing = events[-1]["data"]["timings"]["generation"]
        self.assertEqual(timing["status"], "cancelled")
        self.assertGreaterEqual(timing["duration_ms"], 0)
        self.assertEqual(events[-1]["elapsed_ms"], events[-1]["data"]["elapsed_ms"])

    async def test_status_contains_no_secrets(self):
        response = await self.client.get("/api/rag-lab/status")
        self.assertTrue(response.json()["ready"])
        self.assertNotIn("dummy-", response.text)

    async def test_invalid_url_closes_client_and_keeps_lab_unavailable(self):
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
        with patch.dict("os.environ", {"RAG_QDRANT_URL": "http://user:secret@localhost:6333"}, clear=True), \
                patch("glance_core.rag.lab.runtime.httpx.AsyncClient", return_value=client):
            disabled = await LabRuntime.from_env()
        try:
            self.assertTrue(client.is_closed)
            status = await disabled.status()
            self.assertFalse(status["ready"])
            self.assertNotIn("secret", json.dumps(status))
        finally:
            await disabled.aclose()

    async def test_core_lifespan_registers_lab_and_leaves_rag_unset_without_config(self):
        from glance_core.clients.fake_vision import FakeVision
        from glance_core.main import app, lifespan

        with patch.dict("os.environ", {"RAG_ROUTING_MODE": "removed"}, clear=True), \
                patch("glance_core.main.VisionClient", return_value=FakeVision()):
            async with lifespan(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    self.assertEqual((await client.get("/api/health")).status_code, 200)
                    self.assertEqual(len((await client.get("/api/rag-lab/exhibits")).json()["exhibits"]), 13)
                    self.assertFalse((await client.get("/api/rag-lab/status")).json()["ready"])
                    self.assertIsNone(app.state.rag)  # 설정이 없으면 가짜로 대체하지 않는다.
                    self.assertFalse((await client.get("/api/health")).json()["features"]["rag"])
            self.assertTrue(app.state.rag_lab._closed)

    async def test_http_send_failure_always_cleans_run(self):
        for fail_at in ("http.response.start", "http.response.body"):
            with self.subTest(fail_at=fail_at):
                self.answerer.block = True
                run = self.start_run()
                await self.answerer.started.wait()

                async def content():
                    async for event in self.lab.events(run):
                        yield json.dumps(event) + "\n"

                async def receive():
                    await asyncio.Event().wait()

                async def send(message):
                    if message["type"] == fail_at:
                        raise OSError("disconnected")

                response = LabStreamResponse(content(), self.lab, run)
                with self.assertRaises(Exception):
                    await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
                self.assertTrue(run.task.done())
                self.assertIsNone(self.lab.get_session(self.sid).active)


class LabTimingTest(unittest.TestCase):
    def test_server_processing_time_survives_cancellation_without_changing_embedding_total(self):
        for processing_ms in (125.5, 0.0, None):
            with self.subTest(processing_ms=processing_ms):
                run = LabRun("run", asyncio.Queue(), started=10)
                with patch("glance_core.rag.lab.runtime.time.monotonic", side_effect=[10.1, 10.2, 10.5, 10.6, 10.7]):
                    run.event("stage_started", {"stage": "embedding"})
                    run.event("embedding_response", {"openai_processing_ms": processing_ms})
                    run.event("stage_finished", {"stage": "embedding", "status": "completed", "duration_ms": 400})
                    terminal = run.event("run_cancelled", {"status": "cancelled"})
                    run.event("embedding_response", {"openai_processing_ms": 999})
                saved = json.loads(json.dumps(terminal))["data"]["timings"]["embedding"]
                self.assertEqual(saved, {"status": "completed", "started_ms": 100,
                                        "duration_ms": 400, "openai_processing_ms": processing_ms})

    def test_terminal_retains_routing_and_rewriting_timings(self):
        run = LabRun("run", asyncio.Queue(), started=10)
        with patch("glance_core.rag.lab.runtime.time.monotonic", side_effect=[10.1, 10.3, 10.31, 11]):
            run.event("stage_started", {"stage": "routing"})
            run.event("stage_finished", {"stage": "routing", "status": "completed", "duration_ms": 200})
            run.event("stage_started", {"stage": "rewriting"})
            terminal = run.event("run_cancelled", {"status": "cancelled"})
        self.assertEqual(terminal["data"]["timings"], {
            "routing": {"status": "completed", "started_ms": 100, "duration_ms": 200},
            "rewriting": {"status": "cancelled", "started_ms": 310, "duration_ms": 690},
        })

    def test_terminal_preserves_nested_retrieval_times_after_events_are_discarded(self):
        run = LabRun("run", asyncio.Queue(), started=10)
        with patch("glance_core.rag.lab.runtime.time.monotonic", side_effect=[10.1, 10.11, 12.11, 12.12, 12.2]):
            run.event("stage_started", {"stage": "retrieval"})
            run.event("stage_started", {"stage": "embedding"})
            run.event("stage_finished", {"stage": "embedding", "status": "completed", "duration_ms": 2000})
            run.event("stage_started", {"stage": "dense_search"})
            terminal = run.event("run_cancelled", {"status": "cancelled"})
        self.assertEqual(terminal["data"]["timings"], {
            "retrieval": {"status": "cancelled", "started_ms": 100, "duration_ms": 2100},
            "embedding": {"status": "completed", "started_ms": 110, "duration_ms": 2000},
            "dense_search": {"status": "cancelled", "started_ms": 2120, "duration_ms": 80},
        })

    def test_terminal_contains_independent_snapshot_and_unfinished_stage_duration(self):
        run = LabRun("run", asyncio.Queue(), started=10)
        with patch("glance_core.rag.lab.runtime.time.monotonic", side_effect=[10.1, 10.6, 11]):
            start = run.event("stage_started", {"stage": "retrieval"})
            terminal = run.event("run_error", {"status": "error"})
            run.event("stage_finished", {"stage": "retrieval", "status": "completed", "duration_ms": 900})
        self.assertEqual(start["elapsed_ms"], 100)
        self.assertEqual(terminal["data"]["timings"]["retrieval"],
                         {"started_ms": 100, "duration_ms": 500, "status": "error"})


if __name__ == "__main__":
    unittest.main()
