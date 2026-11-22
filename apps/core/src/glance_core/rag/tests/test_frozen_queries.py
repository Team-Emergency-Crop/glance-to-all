"""고정 검색어 추출, KB 간 문맥 일치 검사, 검색 없이 수행하는 검색어 준비를 검증합니다."""

import asyncio
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from glance_core.rag.config import RagSettings
from glance_core.rag.schemas import Decision, RagAdapterError
from glance_core.rag.evaluation.__main__ import parser
from glance_core.rag.evaluation.queries import (
    context_digest, export_queries, load_query_replay, query_artifact,
)
from glance_core.rag.evaluation.prepare_queries import prepare_one, prepare_queries
from glance_core.rag.evaluation.runner import run_case
from glance_core.rag.evaluation.cases import digest
from glance_core.rag.tests.test_evaluation_chunk_cases import chunk_fixture


def fixture():
    data, _ = chunk_fixture()
    data["sha256"] = digest("original labels")
    case = data["cases"][0]
    queries = {case["id"]: {"retrieval_query": "standalone query", "rewritten_query": "standalone query"}}
    return data, queries


class FrozenQueryTests(unittest.TestCase):
    def save(self, folder, value):
        path = Path(folder) / "queries.json"
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    def test_new_corpus_and_labels_are_allowed_only_with_same_context(self):
        data, queries = fixture()
        artifact = query_artifact(data["cases"], queries, provenance={"origin": "test"})
        changed = copy.deepcopy(data)
        changed.update(sha256=digest("new labels"), corpus_sha256=digest("new corpus"))
        with tempfile.TemporaryDirectory() as folder:
            path = self.save(folder, artifact)
            replay, source = load_query_replay(path, changed, changed["cases"])
        self.assertEqual(replay, queries)
        self.assertTrue(source["context_validated"])
        self.assertNotIn("qrels", artifact["queries"][0]["input_context"])

    def test_question_artwork_title_room_and_history_changes_are_rejected(self):
        data, queries = fixture()
        artifact = query_artifact(data["cases"], queries, provenance={})
        for field, value in (
            ("question", "changed"), ("artwork_id", "different"), ("title", "different"),
            ("room", {"gallery": "other", "room": "room"}),
            ("history", [{"role": "user", "content": "other history"}]),
        ):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as folder:
                changed = copy.deepcopy(data)
                changed["cases"][0][field] = value
                with self.assertRaises(ValueError):
                    load_query_replay(self.save(folder, artifact), changed, changed["cases"])

    def test_malformed_or_partial_files_are_rejected(self):
        data, queries = fixture()
        original = query_artifact(data["cases"], queries, provenance={})
        mutations = (
            lambda d: d.update(status="running"),
            lambda d: d.update(queries=[]),
            lambda d: d["queries"].append(copy.deepcopy(d["queries"][0])),
            lambda d: d["queries"][0].update(case_id="missing"),
            lambda d: d["queries"][0].update(retrieval_query="different"),
            lambda d: d["queries"][0].update(input_context_sha256="wrong"),
            lambda d: d["queries"][0]["input_context"].update(qrels={"leak": 2}),
        )
        for mutate in mutations:
            with self.subTest(mutation=mutate), tempfile.TemporaryDirectory() as folder:
                artifact = copy.deepcopy(original)
                mutate(artifact)
                with self.assertRaises(ValueError):
                    load_query_replay(self.save(folder, artifact), data, data["cases"])

    def test_selected_subset_can_ignore_other_artifact_cases(self):
        data, queries = fixture()
        other = {**data["cases"][0], "id": "other"}
        artifact = query_artifact([*data["cases"], other],
                                  {**queries, "other": next(iter(queries.values()))}, provenance={})
        with tempfile.TemporaryDirectory() as folder:
            replay, _ = load_query_replay(self.save(folder, artifact), data, data["cases"])
        self.assertEqual(replay, queries)

    def test_export_requires_original_run_identity_then_allows_new_kb(self):
        data, queries = fixture()
        case = data["cases"][0]
        manifest = {"type": "manifest", "run_id": "old-run", "dataset_sha256": data["sha256"],
                    "corpus_sha256": data["corpus_sha256"], "answer_generation": False,
                    "expected_case_ids": [case["id"]],
                    "settings": {"rewrite_model": "model", "llm_api_key": "DO_NOT_EXPORT"}}
        row = {"type": "case", "run_id": "old-run", "case_id": case["id"], "status": "completed",
               "retrieval_status": "found", "answer_generation": False, "answer": None,
               "input_context_sha256": context_digest(case), "question": case["question"],
               "original_query": case["question"], "history": case["history"], **queries[case["id"]]}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.jsonl"
            path.write_text(json.dumps(manifest) + "\n" + json.dumps(row) + "\n")
            changed = {**data, "corpus_sha256": digest("new corpus")}
            with self.assertRaises(ValueError):
                export_queries(path, changed, changed["cases"])
            artifact = export_queries(path, data, data["cases"])
            self.assertNotIn("DO_NOT_EXPORT", json.dumps(artifact))
            replay, _ = load_query_replay(self.save(folder, artifact), changed, changed["cases"])
        self.assertEqual(replay, queries)

    def test_query_commands_have_no_chunks_requirement(self):
        for name in ("prepare-queries", "export-queries", "validate-queries"):
            argv = [name, "--cases", "cases.json", "--question-type", "T5"]
            if name != "prepare-queries":
                argv += ["--input", "source.jsonl"]
            if name != "validate-queries":
                argv += ["--output", "queries.json"]
            args = parser().parse_args(argv)
            self.assertFalse(hasattr(args, "chunks"))
            self.assertEqual(args.question_type, ["T5"])


class QueryPreparationTests(unittest.IsolatedAsyncioTestCase):
    async def test_frozen_query_reaches_retrieval_with_original_context_and_no_labels(self):
        data, queries = fixture()
        artifact = query_artifact(data["cases"], queries, provenance={})
        changed = {**data, "sha256": digest("new labels"), "corpus_sha256": digest("new corpus")}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "queries.json"
            path.write_text(json.dumps(artifact), encoding="utf-8")
            replay, _ = load_query_replay(path, changed, changed["cases"])
        backend = AsyncMock()
        backend.execute.return_value = {"status": "completed", "retrieval_status": "empty"}
        case = changed["cases"][0]
        row = await run_case(changed, case, backend, mode="retrieval", query_replay=replay[case["id"]])
        public, query, _ = backend.execute.call_args.args
        self.assertEqual(query, "standalone query")
        self.assertEqual(public["question"], case["question"])
        self.assertNotIn("qrels", public)
        self.assertTrue(row["query_reused"])
        self.assertFalse(row["answer_generation"])

    async def test_conditional_decisions_and_unchanged_output(self):
        data, _ = fixture()
        case = data["cases"][0]
        for needed, confidence, applied in ((False, .9, False), (False, .7, False),
                                            (False, .2, True), (True, .1, True)):
            with self.subTest(needed=needed, confidence=confidence):
                decider = AsyncMock()
                decider.decide.return_value = Decision(needs_rewrite=needed, rewrite_confidence=confidence)
                rewriter = AsyncMock()
                rewriter.rewrite.return_value = case["question"]
                row = await prepare_one(case, RagSettings(), decision_model=decider, rewriter=rewriter)
                self.assertEqual(row["rewrite_applied"], applied)
                self.assertEqual(rewriter.rewrite.await_count, int(applied))
                self.assertEqual(row["retrieval_query"], case["question"])

    async def test_decision_error_falls_back_but_rewrite_error_and_cancel_propagate(self):
        data, _ = fixture()
        decider, rewriter = AsyncMock(), AsyncMock()
        decider.decide.side_effect = RagAdapterError("decision failure")
        rewriter.rewrite.return_value = "new query"
        row = await prepare_one(data["cases"][0], RagSettings(), decision_model=decider, rewriter=rewriter)
        self.assertEqual(row["rewrite_reason"], "decision_error:RagAdapterError")
        rewriter.rewrite.side_effect = RagAdapterError("rewrite failure")
        with self.assertRaises(RagAdapterError):
            await prepare_one(data["cases"][0], RagSettings(), decision_model=decider, rewriter=rewriter)
        decider.decide.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await prepare_one(data["cases"][0], RagSettings(), decision_model=decider, rewriter=rewriter)

    async def test_invalid_decision_uses_fallback_without_recording_invalid_raw_value(self):
        data, _ = fixture()
        decider, rewriter = AsyncMock(), AsyncMock()
        decider.decide.return_value = {"invalid": "decision"}
        rewriter.rewrite.return_value = "new query"
        row = await prepare_one(data["cases"][0], RagSettings(), decision_model=decider, rewriter=rewriter)
        self.assertTrue(row["rewrite_applied"])
        self.assertIsNone(row["raw_decision"])

    async def test_off_needs_no_keys_and_never_sends_http(self):
        data, _ = fixture()
        def reject(request):
            raise AssertionError("Preparation must not send HTTP in off mode")
        client = httpx.AsyncClient(transport=httpx.MockTransport(reject))
        with patch("glance_core.rag.evaluation.prepare_queries.httpx.AsyncClient", return_value=client):
            artifact = await prepare_queries(data, data["cases"], RagSettings(rewrite_mode="off"))
        self.assertEqual(artifact["queries"][0]["retrieval_query"], data["cases"][0]["question"])
        self.assertFalse(artifact["provenance"]["retrieval_executed"])

    async def test_always_does_not_need_embedding_or_decision_keys(self):
        data, _ = fixture()
        rewriter = AsyncMock()
        rewriter.rewrite.return_value = "rewritten"
        with patch("glance_core.rag.evaluation.prepare_queries.PromptQueryRewriter", return_value=rewriter):
            artifact = await prepare_queries(data, data["cases"],
                                             RagSettings(rewrite_mode="always", llm_api_key="test"))
        self.assertEqual(artifact["queries"][0]["retrieval_query"], "rewritten")
        request = rewriter.rewrite.call_args.args[0]
        self.assertEqual(request.question, data["cases"][0]["question"])
        self.assertFalse(hasattr(request, "qrels"))


if __name__ == "__main__":
    unittest.main()
