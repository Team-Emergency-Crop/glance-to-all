"""Branch isolation, setup failures, gates, cleanup and CLI, without external requests."""
import asyncio
import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx

from glance_core.rag.config import RagSettings
from glance_core.rag.evaluation.cases import load_cases
from glance_core.rag.evaluation.runner import LiveBackend, public_settings, run_case, run_suite
from glance_core.rag.evaluation.__main__ import main
from glance_core.rag.runtime import build_retriever, build_rag_service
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

    async def test_real_setup_answers_and_fresh_p1_branch(self):
        backend = FakeBackend()
        row = await run_case(self.data, self.cases["S01-Q2"], backend, mode="dialogue")
        self.assertEqual(row["status"], "completed")
        self.assertEqual(len(backend.calls), 3)
        self.assertEqual(backend.calls[0][2], [])
        self.assertTrue(backend.calls[0][3])
        history = backend.calls[-1][2]
        self.assertEqual(history[1], self.cases["S01-Q1"]["question"])
        self.assertTrue(history[2].startswith("왕사 실제답변"))
        self.assertNotIn(self.cases["S01-Q2"]["question"], history)
        await run_case(self.data, self.cases["S01-P1"], backend, mode="dialogue")
        self.assertEqual(backend.calls[3][2], [])
        self.assertEqual(len(backend.calls[-1][2]), 1)

    async def test_failed_setup_blocks_target_and_gate_is_explicitly_heuristic(self):
        backend = FakeBackend()
        backend.fail = self.cases["S01-Q1"]["question"]
        row = await run_case(self.data, self.cases["S01-Q2"], backend, mode="dialogue")
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(len(backend.calls), 2)
        row = await run_case(self.data, self.cases["S06-Q2"], FakeBackend(), mode="dialogue")
        self.assertEqual(row["status"], "precondition_unmet")
        self.assertEqual(row["precondition"]["method"], "lexical_gate_not_semantic_judgment")

    async def test_retrieval_has_no_intro_or_history(self):
        backend = FakeBackend()
        row = await run_case(self.data, self.cases["S06-Q2"], backend, mode="retrieval")
        self.assertEqual(row["status"], "completed")
        self.assertEqual(len(backend.calls), 1)
        self.assertEqual(backend.calls[0][2:], ([], False))

    async def test_timeout_cleans_task_and_records_blocked_setup(self):
        backend = FakeBackend()
        backend.block = True
        row = await run_case(self.data, self.cases["S01-Q1"], backend, mode="dialogue", turn_timeout=.01)
        self.assertEqual(row["status"], "blocked")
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
        config = settings()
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

    async def test_live_dialogue_collects_actual_prompt_and_stream_without_gold_leakage(self):
        p, config, requests = payload(), settings(), []
        case = {"id": "test", "artwork_id": "record-1", "title": "test",
                "room": p["metadata"]["rooms"][0], "expected_behavior": "GOLD-MUST-NOT-LEAK"}
        def handle(request):
            body = json.loads(request.content)
            requests.append((request.url.path, body))
            if request.url.path == "/v1/embeddings":
                return httpx.Response(200, json={"model": config.embedding_model,
                    "data": [{"index": 0, "embedding": [1, 0]}]})
            if request.url.path.endswith("/points/scroll"):
                return httpx.Response(200, json={"result": {"points": [{"payload": p}], "next_page_offset": None}})
            if request.url.path.endswith("/points/query"):
                return httpx.Response(200, json={"result": {"points": [{"payload": p, "score": .8}]}})
            self.assertEqual(request.url.path, "/v1/responses")
            self.assertNotIn("GOLD-MUST-NOT-LEAK", json.dumps(body))
            return httpx.Response(200, stream=ByteStream([
                event_bytes({"type": "response.output_text.delta", "delta": "실제 어댑터 답변"}),
                event_bytes({"type": "response.completed", "response": {"status": "completed"}})]))
        from glance_core.orchestration.turn_context import DialogueHistory
        history = DialogueHistory()
        history.add_assistant("이전 답변")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            backend = LiveBackend(config, {"cases": [case]}, {p["chunk_id"]: p}, "dialogue", client=client)
            row = await backend.execute(case, "후속 질문", history)
        self.assertEqual(row["status"], "completed", row)
        self.assertEqual(row["answer"], "실제 어댑터 답변")
        self.assertEqual(row["history"], [{"role": "assistant", "text": "이전 답변"}])
        self.assertTrue(row["candidates"] and row["final_evidence"] and row["sources"])
        self.assertTrue(any(e["type"] == "prompt" for e in row["events"]))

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
                self.assertEqual(main(["score", "--input", str(raw), "--output", str(report)]), 0)
                self.assertEqual(main(["score", "--input", str(raw), "--output", str(report)]), 2)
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
