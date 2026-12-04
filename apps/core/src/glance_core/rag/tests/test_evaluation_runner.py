"""Independent rewrite/retrieval, no generation, cleanup and historical scoring."""
import asyncio
import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from glance_core.rag.config import RagSettings
from glance_core.rag.evaluation.cases import load_cases
from glance_core.rag.evaluation.runner import EvaluationInputError, LiveBackend, public_settings, run_case, run_suite
from glance_core.rag.evaluation.__main__ import main
from glance_core.rag.runtime import build_retriever, build_rag_service, build_retrieval_workflow
from glance_core.rag.schemas import Decision
from glance_core.rag.prompt import REWRITE_INSTRUCTIONS
from glance_core.rag.tests.test_evaluation_metrics import DATA
from glance_core.rag.tests.test_adapters import payload, settings, ByteStream, event_bytes


class FakeBackend:
    def __init__(self):
        self.calls = []
        self.fail = None
        self.block = False
        self.closed = False

    async def execute(self, case, question, history, *, auto=False):
        self.calls.append((case["id"], question, [m.text for m in history.snapshot()], auto))
        if self.block:
            try:
                await asyncio.Event().wait()
            finally:
                self.closed = True
        return {"status": "error" if self.fail == question else "completed",
                "answer": "왕사 실제답변 " + question, "candidates": [], "final_evidence": [],
                "retrieval_status": "not_requested", "elapsed_ms": 1}


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.data = load_cases(DATA)
        self.cases = {c["id"]: c for c in self.data["cases"]}

    async def test_dialogue_runs_one_independent_query_without_answer_history(self):
        backend = FakeBackend()
        for id in ("S01-Q1", "S01-Q2"):
            case = {**self.cases[id], "setup": [], "precondition": None}
            row = await run_case(self.data, case, backend, mode="dialogue")
            self.assertEqual(row["status"], "completed")
            self.assertIsNone(row["answer"])
            self.assertIsNone(row["first_text_ms"])
            self.assertFalse(row["answer_generation"])
            self.assertEqual(len(row["steps"]), 1)
        self.assertEqual(len(backend.calls), 2)
        self.assertTrue(all(call[2:] == ([], False) for call in backend.calls))

    async def test_legacy_dialogue_setup_is_rejected_before_backend_or_output(self):
        backend, output = FakeBackend(), io.StringIO()
        with self.assertRaisesRegex(EvaluationInputError, "independent cases"):
            await run_case(self.data, self.cases["S01-Q2"], backend, mode="dialogue")
        with self.assertRaises(EvaluationInputError):
            await run_suite(self.data, [self.cases["S01-Q1"]], backend, output,
                            mode="dialogue", settings=RagSettings())
        self.assertEqual(backend.calls, [])
        self.assertEqual(output.getvalue(), "")

    async def test_retrieval_has_no_intro_or_history(self):
        backend = FakeBackend()
        row = await run_case(self.data, self.cases["S06-Q2"], backend, mode="retrieval")
        self.assertEqual(row["status"], "completed")
        self.assertEqual(len(backend.calls), 1)
        self.assertEqual(backend.calls[0][2:], ([], False))

    async def test_timeout_cleans_task_and_records_target_timeout(self):
        backend = FakeBackend()
        backend.block = True
        case = {**self.cases["S01-Q1"], "setup": [], "precondition": None}
        row = await run_case(self.data, case, backend, mode="dialogue", turn_timeout=.01)
        self.assertEqual(row["status"], "timeout")
        self.assertEqual(row["steps"][0]["status"], "timeout")
        self.assertTrue(backend.closed)

    async def test_suite_keeps_independent_failures_and_manifest_without_secrets(self):
        backend, output = FakeBackend(), io.StringIO()
        backend.fail = self.cases["S01-Q1"]["question"]
        settings = RagSettings(llm_api_key="DO-NOT-STORE", qdrant_api_key="ALSO-PRIVATE")
        await run_suite(self.data, [self.cases["S01-Q1"], self.cases["S01-P1"]], backend, output,
                        mode="retrieval", settings=settings)
        rows = [json.loads(l) for l in output.getvalue().splitlines()]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1]["status"], "error")
        self.assertEqual(rows[2]["status"], "completed")
        self.assertNotIn("DO-NOT-STORE", output.getvalue())
        self.assertNotIn("ALSO-PRIVATE", output.getvalue())

    async def test_live_retrieval_uses_room_filter_and_never_calls_generator(self):
        calls = []
        p = payload()
        config = settings(retrieval_mode="dense")
        corpus = {p["chunk_id"]: p}
        case = {"id": "test", "artwork_id": "record-1", "title": "test",
                "room": p["metadata"]["rooms"][0]}
        def handle(request):
            calls.append(request.url.path)
            if request.url.path == "/v1/embeddings":
                return httpx.Response(200, json={"model": config.embedding_model,
                      "data": [{"index": 0, "embedding": [1, 0]}]})
            if request.url.path.endswith("/points/scroll"):
                return httpx.Response(200, json={"result": {"points": [{"payload": p}], "next_page_offset": None}})
            if request.url.path.endswith("/points/query"):
                body = json.loads(request.content)
                self.assertIn("nested", body["filter"]["must"][0])
                return httpx.Response(200, json={"result": {"points": [{"payload": p, "score": .8}]}})
            self.fail("Unexpected request")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            backend = LiveBackend(config, {"cases": [case]}, corpus, "retrieval", client=client)
            from glance_core.orchestration.turn_context import DialogueHistory
            result = await backend.execute(case, "질문", DialogueHistory())
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(result["candidates"])
        self.assertNotIn("/v1/responses", calls)

    async def test_retrieval_factory_does_not_require_llm_or_decision_keys(self):
        async with httpx.AsyncClient() as client:
            config = RagSettings(retrieval_mode="bm25", embedding_api_key="", llm_api_key="", decision_api_key="")
            self.assertIsNotNone(build_retriever(config, client=client))
            with self.assertRaises(ValueError):
                build_rag_service(config, client=client, artwork_to_record_ids={"a": ("a",)})

    async def test_live_dialogue_only_rewrites_then_searches_without_gold_leakage(self):
        p, requests = payload(), []
        config = settings(retrieval_mode="dense", rewrite_mode="always", rewrite_model="rewrite-only", rerank_enabled=False)
        case = {"id": "test", "artwork_id": "record-1", "title": "작품명",
                "room": p["metadata"]["rooms"][0], "expected_behavior": "GOLD-MUST-NOT-LEAK"}
        def handle(request):
            body = json.loads(request.content)
            requests.append((request.url.path, body))
            self.assertNotIn("GOLD-MUST-NOT-LEAK", json.dumps(body))
            if request.url.path == "/v1/embeddings":
                self.assertEqual(body["input"], ["재작성된 독립 검색 질문"])
                return httpx.Response(200, json={"model": config.embedding_model,
                    "data": [{"index": 0, "embedding": [1, 0]}]})
            if request.url.path.endswith("/points/scroll"):
                return httpx.Response(200, json={"result": {"points": [{"payload": p}], "next_page_offset": None}})
            if request.url.path.endswith("/points/query"):
                return httpx.Response(200, json={"result": {"points": [{"payload": p, "score": .8}]}})
            self.assertEqual(request.url.path, "/v1/responses")
            self.assertEqual(body["instructions"], REWRITE_INSTRUCTIONS)
            self.assertEqual(body["model"], "rewrite-only")
            self.assertEqual(body["service_tier"], "fast")
            return httpx.Response(200, stream=ByteStream([
                event_bytes({"type": "response.output_text.delta", "delta": "재작성된 독립 검색 질문"}),
                event_bytes({"type": "response.completed", "response": {"status": "completed"}})]))
        from glance_core.orchestration.turn_context import DialogueHistory
        history = DialogueHistory()
        history.add_assistant("고정된 이전 문맥")
        with patch("glance_core.rag.runtime.PromptAnswerGenerator", side_effect=AssertionError("answer generator")):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                backend = LiveBackend(config, {"cases": [case]}, {p["chunk_id"]: p}, "dialogue", client=client)
                row = await backend.execute(case, "원래 질문", history)
        self.assertEqual(row["status"], "completed", row)
        self.assertIsNone(row["answer"])
        self.assertIsNone(row["first_text_ms"])
        self.assertEqual(row["original_query"], "원래 질문")
        self.assertEqual(row["retrieval_query"], "재작성된 독립 검색 질문")
        self.assertEqual(row["rewritten_query"], "재작성된 독립 검색 질문")
        prompts = [body for path, body in requests if path == "/v1/responses"]
        self.assertEqual(len(prompts), 1)
        self.assertEqual(json.loads(prompts[0]["input"])["question"], "원래 질문")
        self.assertEqual(row["history"], [{"role": "assistant", "text": "고정된 이전 문맥"}])
        self.assertTrue(row["candidates"] and row["final_evidence"] and row["sources"])
        self.assertFalse(any(e["data"].get("purpose") == "answer" for e in row["events"]))

    async def test_rewrite_factory_requires_only_selected_provider_keys(self):
        with patch("glance_core.rag.runtime.PromptAnswerGenerator", side_effect=AssertionError("answer generator")):
            async with httpx.AsyncClient() as client:
                base = settings(retrieval_mode="bm25", rewrite_mode="off",
                                llm_api_key="", embedding_api_key="", decision_api_key="")
                self.assertIsNotNone(build_retrieval_workflow(base, client=client,
                                     artwork_to_record_ids={"a": ("a",)}))
                with self.assertRaisesRegex(ValueError, "RAG_LLM_API_KEY"):
                    build_retrieval_workflow(replace(base, rewrite_mode="always"), client=client,
                                             artwork_to_record_ids={"a": ("a",)})
                with self.assertRaisesRegex(ValueError, "RAG_DECISION_API_KEY"):
                    build_retrieval_workflow(replace(base, rewrite_mode="conditional", llm_api_key="rewrite"),
                                             client=client, artwork_to_record_ids={"a": ("a",)})

    async def test_confident_skip_does_not_search_rewrite_or_generate(self):
        from types import SimpleNamespace
        from glance_core.orchestration.turn_context import DialogueHistory
        p = payload()
        config = settings(retrieval_mode="dense", retrieval_policy="conditional", rewrite_mode="conditional", rerank_enabled=False)
        case = {"id": "test", "artwork_id": "record-1", "title": "작품", "room": p["metadata"]["rooms"][0]}
        decider = SimpleNamespace(decide=AsyncMock(return_value=Decision(False, False, 1, 1)))
        def handle(request):
            self.fail("Skipped workflow must not contact a provider")
        with patch("glance_core.rag.runtime.JevDecisionModel", return_value=decider), \
             patch("glance_core.rag.runtime.PromptAnswerGenerator", side_effect=AssertionError("answer generator")):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                row = await LiveBackend(config, {"cases": [case]}, {}, "dialogue", client=client).execute(
                    case, "다시 짧게", DialogueHistory())
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["retrieval_status"], "not_requested")
        self.assertIsNone(row["retrieval_query"])
        self.assertIsNone(row["answer"])
        decider.decide.assert_awaited_once()

    async def test_dialogue_off_allows_empty_retrieval_without_generation_key(self):
        from glance_core.orchestration.turn_context import DialogueHistory
        p = payload()
        config = settings(retrieval_mode="dense", rewrite_mode="off", llm_api_key="", decision_api_key="")
        case = {"id": "test", "artwork_id": "record-1", "title": "작품", "room": p["metadata"]["rooms"][0]}
        def handle(request):
            if request.url.path == "/v1/embeddings":
                return httpx.Response(200, json={"model": config.embedding_model,
                    "data": [{"index": 0, "embedding": [1, 0]}]})
            if request.url.path.endswith("/points/scroll"):
                return httpx.Response(200, json={"result": {"points": [{"payload": p}], "next_page_offset": None}})
            self.assertTrue(request.url.path.endswith("/points/query"))
            return httpx.Response(200, json={"result": {"points": []}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            row = await LiveBackend(config, {"cases": [case]}, {p["chunk_id"]: p}, "dialogue", client=client).execute(
                case, "질문", DialogueHistory())
        self.assertEqual((row["status"], row["retrieval_status"]), ("completed", "empty"))
        self.assertEqual(row["retrieval_query"], "질문")
        self.assertIsNone(row["answer"])

    async def test_rewrite_error_and_cancellation_never_start_search(self):
        from glance_core.orchestration.turn_context import DialogueHistory
        p = payload()
        config = settings(retrieval_mode="dense", rewrite_mode="always")
        case = {"id": "test", "artwork_id": "record-1", "title": "작품", "room": p["metadata"]["rooms"][0]}
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                started, paths = asyncio.Event(), []
                async def handle(request):
                    paths.append(request.url.path)
                    started.set()
                    if cancel:
                        await asyncio.Event().wait()
                    return httpx.Response(503)
                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    backend = LiveBackend(config, {"cases": [case]}, {}, "dialogue", client=client)
                    task = asyncio.create_task(backend.execute(case, "질문", DialogueHistory()))
                    if cancel:
                        await asyncio.wait_for(started.wait(), 1)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                        self.assertEqual(backend.last_record["status"], "cancelled")
                    else:
                        row = await task
                        self.assertEqual(row["status"], "error")
                    self.assertEqual(paths, ["/v1/responses"])

    async def test_new_manifest_disables_generation_and_preserves_historical_scoring(self):
        from glance_core.rag.evaluation.metrics import score_records
        case = {**self.cases["S01-Q1"], "setup": [], "precondition": None}
        dataset = {**self.data, "cases": [case]}
        output = io.StringIO()
        await run_suite(dataset, [case], FakeBackend(), output, mode="dialogue", settings=RagSettings())
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(rows[0]["mode_semantics"], "rewrite_retrieval_only")
        self.assertFalse(rows[0]["answer_generation"])
        self.assertEqual(rows[0]["history_policy"], "empty")
        self.assertEqual(rows[0]["intro_policy"], "disabled")
        self.assertNotIn("answer", rows[0]["prompt_sha256"])
        report = score_records(dataset, rows)
        self.assertIn("not_applicable", report["answer_quality"])
        self.assertEqual(report["summary"]["first_text_ms"]["n"], 0)
        del rows[0]["answer_generation"]
        self.assertIn("unreviewed", score_records(dataset, rows)["answer_quality"])

    async def test_offline_cli_scores_saved_run_and_refuses_overwrite(self):
        output = io.StringIO()
        await run_suite(self.data, [self.cases["S01-Q1"], self.cases["S01-P1"]],
                        FakeBackend(), output, mode="retrieval", settings=RagSettings())
        with tempfile.TemporaryDirectory() as folder:
            raw, report = Path(folder) / "raw.jsonl", Path(folder) / "report.json"
            raw.write_text(output.getvalue(), encoding="utf-8")
            with patch("glance_core.rag.evaluation.__main__.LiveBackend", side_effect=AssertionError("network")), \
                 patch("glance_core.rag.evaluation.__main__.RagSettings.from_env", side_effect=AssertionError("config")), \
                 patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(main(["score", "--cases", str(DATA), "--input", str(raw), "--output", str(report)]), 0)
                self.assertEqual(main(["score", "--cases", str(DATA), "--input", str(raw), "--output", str(report)]), 2)
            saved = json.loads(report.read_text())
            self.assertTrue(saved["complete"])
            self.assertEqual(saved["summary"]["recall_at_5"]["n"], 1)
            self.assertEqual(saved["cases"][1]["review_rubric"]["answerability"], "부분")

    async def test_collection_snapshot_verification_detects_missing_changed_and_extra_chunks(self):
        p = {**payload(), "embedding_text_hash": "embedding-hash"}
        case = {"artwork_id": "record-1"}
        for bad in ("missing", "changed", "extra", None):
            actual = {**p}
            if bad == "changed":
                actual["text"] = "changed"
            if bad == "extra":
                actual["chunk_id"] = "unknown"
            points = [] if bad == "missing" else [{"payload": actual}]
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"result": {"points": points, "next_page_offset": None}})
            )) as client:
                backend = LiveBackend(settings(), {"cases": [case]}, {p["chunk_id"]: p}, "retrieval", client=client)
                if bad:
                    with self.assertRaises(ValueError):
                        await backend._verify_corpus()
                else:
                    await backend._verify_corpus()


class CliTests(unittest.TestCase):
    def test_legacy_dialogue_is_rejected_before_configuration_or_network(self):
        from glance_core.rag.evaluation.__main__ import execute, parser
        data = load_cases(DATA)
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run.jsonl"
            args = parser().parse_args(["run", "--mode", "dialogue", "--output", str(output)])
            with patch("glance_core.rag.evaluation.__main__.RagSettings.from_env",
                       side_effect=AssertionError("configuration must not be read")):
                with self.assertRaisesRegex(EvaluationInputError, "independent cases"):
                    asyncio.run(execute(args, data, {}))
            self.assertFalse(output.exists())

    def test_validation_and_scoring_do_not_load_settings_or_open_clients(self):
        root = Path(__file__).resolve().parents[6]
        chunks = root / "data/artifacts/knowledge-index/chunks.jsonl"
        if not chunks.exists():
            self.skipTest("Local corpus unavailable")
        with patch("glance_core.rag.evaluation.__main__.RagSettings.from_env", side_effect=AssertionError("network config")), \
             patch("glance_core.rag.evaluation.__main__.LiveBackend", side_effect=AssertionError("network")), \
             patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(main(["validate", "--chunks", str(chunks)]), 0)


if __name__ == "__main__":
    unittest.main()
