"""Fixed input context and query replay are offline, isolated, and label-free."""

import asyncio
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from glance.v1 import common_pb2
from glance_core.rag.config import RagSettings
from glance_core.rag.evaluation.__main__ import execute, parser
from glance_core.rag.evaluation.queries import context_digest, load_query_replay
from glance_core.rag.evaluation.runner import LiveBackend, run_case, run_suite
from glance_core.rag.prompt import REWRITE_INSTRUCTIONS
from glance_core.rag.tests.test_adapters import ByteStream, event_bytes, payload, settings


def case_fixture(*, key="S01-T5-01", history_count=1):
    return {
        "id": key, "scenario_id": "S01", "artwork_id": "art", "title": "작품",
        "room": {"gallery": "관", "room": "실"}, "type": "T5",
        "question": "그것의 재료는 무엇인가요?",
        "history": [{"role": "user" if i % 2 == 0 else "assistant",
                     "content": "고정된 앞선 문맥 " + str(i)} for i in range(history_count)],
        "annotation_unit": "chunk", "retrieval_eligible": True, "all_evidence_eligible": True,
        "qrels": {"gold-chunk": 2},
        "gold_groups": [{"fact": "DO NOT SEND GOLD FACT", "alternatives": [["gold-chunk"]]}],
        "evidence_annotations": [{"chunk_id": "gold-chunk", "quote": "DO NOT SEND QUOTE",
                                  "reason": "DO NOT SEND REASON"}],
        "minimum_required_chunks": 1, "unanswerable_reason": None, "alternative_scope": None,
    }


def dataset_fixture(cases=None):
    return {
        "schema_version": "gta-retrieval-cases-v2", "annotation_unit": "chunk",
        "scenario_version": "test", "sha256": "dataset", "corpus_sha256": "corpus",
        "cases": cases or [case_fixture()], "references": {},
    }


class CaptureBackend:
    def __init__(self, *, rewrite=False, mutate=False):
        self.rewrite, self.mutate = rewrite, mutate
        self.calls = []

    async def execute(self, case, question, history, **kwargs):
        messages = [{"role": "user" if m.role == common_pb2.DIALOGUE_ROLE_USER else "assistant",
                     "text": m.text} for m in history.snapshot()]
        self.calls.append((copy.deepcopy(case), question, messages))
        if self.mutate:
            history.add_assistant("MUST NOT LEAK INTO NEXT CASE")
        rewritten = "문맥으로 확정한 검색어" if self.rewrite else None
        return {"status": "completed", "retrieval_status": "empty", "history": messages,
                "original_query": question, "rewritten_query": rewritten,
                "retrieval_query": rewritten or question, "candidates": [], "final_evidence": [],
                "events": [], "elapsed_ms": 1, "answer": None, "answer_generation": False}


class FixedContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_history_reaches_rewriter_and_replay_never_calls_generation(self):
        chunk = payload()
        case = case_fixture(history_count=12)
        case.update(artwork_id="record-1", room=chunk["metadata"]["rooms"][0])
        data = dataset_fixture([case])
        calls = []
        rewritten = "뿔잔 제작 재료 검색어"

        def handle(request):
            body = json.loads(request.content)
            calls.append((request.url.path, body))
            self.assertNotIn("DO NOT SEND", json.dumps(body))
            if request.url.path == "/v1/responses":
                self.assertEqual(body["instructions"], REWRITE_INSTRUCTIONS)
                prompt = json.loads(body["input"])
                self.assertEqual([m["text"] for m in prompt["recent_dialogue"]],
                                 [m["content"] for m in case["history"]])
                self.assertEqual(prompt["question"], case["question"])
                return httpx.Response(200, stream=ByteStream([
                    event_bytes({"type": "response.output_text.delta", "delta": rewritten}),
                    event_bytes({"type": "response.completed", "response": {"status": "completed"}}),
                ]))
            if request.url.path == "/v1/embeddings":
                self.assertEqual(body["input"], [rewritten])
                return httpx.Response(200, json={"model": "text-embedding-3-small",
                                               "data": [{"index": 0, "embedding": [1, 0]}]})
            if request.url.path.endswith("/points/scroll"):
                return httpx.Response(200, json={"result": {"points": [{"payload": chunk}],
                                                           "next_page_offset": None}})
            if request.url.path.endswith("/points/query"):
                return httpx.Response(200, json={"result": {"points": [{"payload": chunk, "score": .8}]}})
            self.fail("Unexpected request: " + request.url.path)

        with patch("glance_core.rag.runtime.PromptAnswerGenerator", side_effect=AssertionError("answer generator")):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                backend = LiveBackend(settings(retrieval_mode="dense", rewrite_mode="always"), data, {chunk["chunk_id"]: chunk},
                                      "dialogue", client=client)
                first = await run_case(data, case, backend, mode="dialogue")
                self.assertEqual(first["status"], "completed", first)
                self.assertEqual(len([p for p, _ in calls if p == "/v1/responses"]), 1)
                self.assertEqual(first["history"], case["history"])
                calls.clear()
                backend = LiveBackend(settings(retrieval_mode="dense", rewrite_mode="off"), data, {chunk["chunk_id"]: chunk},
                                      "retrieval", client=client)
                with patch("glance_core.rag.evaluation.runner.build_retrieval_workflow",
                           side_effect=AssertionError("replay cannot invoke rewriter")):
                    second = await run_case(data, case, backend, mode="retrieval",
                                            query_replay={"retrieval_query": rewritten, "rewritten_query": rewritten})
                self.assertEqual(second["status"], "completed", second)
                self.assertFalse(any(p == "/v1/responses" for p, _ in calls))
                self.assertEqual(second["original_query"], case["question"])
                self.assertIsNone(second["answer"])

    async def test_all_fixed_history_survives_and_gold_never_reaches_backend(self):
        case = case_fixture(history_count=12)
        data = dataset_fixture([case])
        backend = CaptureBackend()
        row = await run_case(data, case, backend, mode="dialogue")
        public, question, history = backend.calls[0]
        self.assertEqual(question, case["question"])
        self.assertEqual([m["text"] for m in history], [m["content"] for m in case["history"]])
        self.assertNotIn("qrels", public)
        self.assertNotIn("gold_groups", public)
        self.assertNotIn("evidence_annotations", public)
        self.assertNotIn("DO NOT SEND", json.dumps(public))
        self.assertEqual(row["input_context_sha256"], context_digest(case))
        self.assertIsNone(row["answer"])
        self.assertFalse(row["answer_generation"])

    async def test_history_is_fresh_per_case_and_dataset_is_not_mutated(self):
        first, second = case_fixture(), case_fixture(key="S01-T5-02")
        data = dataset_fixture([first, second])
        original = copy.deepcopy(data)
        backend, output = CaptureBackend(mutate=True), io.StringIO()
        await run_suite(data, data["cases"], backend, output, mode="dialogue",
                        settings=RagSettings(retrieval_policy="always", rewrite_mode="off"))
        self.assertEqual(data, original)
        self.assertEqual(backend.calls[0][2], backend.calls[1][2])
        self.assertNotIn("MUST NOT LEAK", json.dumps(backend.calls[1][2]))
        self.assertEqual([len(call[2]) for call in backend.calls], [1, 1])

    async def test_retrieval_baseline_keeps_fixed_context_but_searches_original_query(self):
        case = case_fixture()
        backend = CaptureBackend()
        row = await run_case(dataset_fixture([case]), case, backend, mode="retrieval")
        self.assertEqual(backend.calls[0][1], case["question"])
        self.assertEqual(len(backend.calls[0][2]), 1)
        self.assertEqual(row["original_query"], case["question"])


class QueryReplayTests(unittest.IsolatedAsyncioTestCase):
    async def source_records(self, data):
        output = io.StringIO()
        await run_suite(data, data["cases"], CaptureBackend(rewrite=True), output,
                        mode="dialogue", settings=RagSettings(retrieval_policy="always", rewrite_mode="always"))
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def save_records(self, folder, records):
        source = Path(folder) / "source.jsonl"
        source.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
        return source

    async def test_replay_reuses_exact_query_and_preserves_original_context(self):
        case = case_fixture()
        data = dataset_fixture([case])
        records = await self.source_records(data)
        with tempfile.TemporaryDirectory() as folder:
            source = self.save_records(folder, records)
            replay, provenance = load_query_replay(source, data, data["cases"])
            backend, output = CaptureBackend(), io.StringIO()
            await run_suite(data, data["cases"], backend, output, mode="retrieval",
                            settings=RagSettings(retrieval_policy="always", rewrite_mode="off"),
                            query_replay=replay, query_source=provenance)
        result = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(backend.calls[0][1], records[1]["retrieval_query"])
        self.assertEqual(result[1]["retrieval_query"], records[1]["retrieval_query"])
        self.assertEqual(result[1]["question"], case["question"])
        self.assertEqual(result[1]["original_query"], case["question"])
        self.assertEqual(result[1]["input_context_sha256"], context_digest(case))
        self.assertEqual([m["text"] for m in backend.calls[0][2]], [m["content"] for m in case["history"]])
        self.assertFalse(result[1]["answer_generation"])
        self.assertTrue(provenance)

    async def test_invalid_or_incomplete_source_queries_are_rejected_offline(self):
        data = dataset_fixture()
        original = await self.source_records(data)
        mutations = {
            "dataset version": lambda rows: rows[0].update(dataset_sha256="other"),
            "corpus version": lambda rows: rows[0].update(corpus_sha256="other"),
            "failed query": lambda rows: rows[1].update(status="timeout"),
            "missing query": lambda rows: rows.pop(),
            "duplicate query": lambda rows: rows.append(copy.deepcopy(rows[1])),
            "empty query": lambda rows: rows[1].update(retrieval_query="  "),
            "changed context": lambda rows: rows[1].update(input_context_sha256="other"),
            "foreign run": lambda rows: rows[1].update(run_id="other"),
            "changed original": lambda rows: rows[1].update(original_query="different question"),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as folder:
                rows = copy.deepcopy(original)
                mutate(rows)
                source = self.save_records(folder, rows)
                with self.assertRaises(ValueError):
                    load_query_replay(source, data, data["cases"])

    async def test_modified_history_is_not_hidden_by_unchanged_digest(self):
        data = dataset_fixture()
        records = await self.source_records(data)
        records[1]["history"][0] = {"role": "user", "text": "tampered", "content": "tampered"}
        with tempfile.TemporaryDirectory() as folder:
            source = self.save_records(folder, records)
            with self.assertRaises(ValueError):
                load_query_replay(source, data, data["cases"])


class NewCliTests(unittest.TestCase):
    def test_default_cases_select_the_chunk_dataset(self):
        args = parser().parse_args(["validate"])
        self.assertEqual(args.cases.name, "scenrio_cases_v2.json")

    def test_conditional_search_is_rejected_before_settings_and_network(self):
        data = dataset_fixture()
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "output.jsonl"
            args = parser().parse_args(["run", "--mode", "dialogue", "--retrieval-policy", "conditional",
                                       "--output", str(output)])
            with patch("glance_core.rag.evaluation.__main__.RagSettings.from_env",
                       side_effect=AssertionError("must validate policy before config")), \
                 patch("glance_core.rag.evaluation.__main__.LiveBackend",
                       side_effect=AssertionError("network forbidden")):
                with self.assertRaises(ValueError):
                    asyncio.run(execute(args, data, {}))
            self.assertFalse(output.exists())

    def test_replay_rewriting_combination_rejected_before_network(self):
        data = dataset_fixture()
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "output.jsonl"
            args = parser().parse_args(["run", "--mode", "dialogue", "--rewrite-mode", "always",
                                       "--queries-from", str(Path(folder) / "missing.jsonl"),
                                       "--output", str(output)])
            with patch("glance_core.rag.evaluation.__main__.LiveBackend",
                       side_effect=AssertionError("network forbidden")):
                with self.assertRaises(ValueError):
                    asyncio.run(execute(args, data, {}))
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
