"""실제 Core 프레임·WebSocket 경로로 네 작품 관람을 재생하는 오프라인 회귀 검사."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from glance_core.orchestration.rag_port import SourcesFound, TextDelta
from glance_core.rag.evaluation.__main__ import main
from glance_core.rag.evaluation.runner import EvaluationInputError
from glance_core.rag.evaluation.visit_scenario import SCENARIO, VisitTrace, run_visit
from glance_core.rag.prompt import REWRITE_INSTRUCTIONS
from glance_core.rag.tests.test_adapters import (
    collection_info,
    decision_response,
    event_bytes,
    payload,
)


class VisitRagDouble:
    def __init__(self, trace, *, mention_gold=True, fail=False):
        self.trace = trace
        self.mention_gold = mention_gold
        self.fail = fail
        self.options = []

    async def stream_answer(self, context, question, *, is_auto_commentary=False, **options):
        self.options.append(options)
        if self.fail and not is_auto_commentary:
            raise ValueError("simulated retrieval failure")
        if is_auto_commentary:
            self.trace.observe("auto_commentary", {"status": "hit"})
            answer = f"{context.artwork.title}의 소개입니다. 장수를 기원했습니다."
        else:
            self.trace.observe("retrieval", {"query": question, "evidence": [{"chunk_id": "test-chunk"}]})
            answer = f"{len(self.options)}번째 질문의 답입니다."
            if self.mention_gold and "금빛" in question:
                answer += " 표면에는 금박을 입혔습니다."
        yield SourcesFound(["test-source"])
        yield TextDelta(answer)


class CoreVisitTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scenario = json.loads(SCENARIO.read_text(encoding="utf-8"))
        self.trace = VisitTrace()
        self.output = io.StringIO()

    def rows(self):
        return [json.loads(line) for line in self.output.getvalue().splitlines()]

    async def test_four_intros_and_fifteen_questions_share_actual_core_history(self):
        rag = VisitRagDouble(self.trace)
        with patch.dict(os.environ, {"ARTWORK_CONFIRM_FRAMES": "2"}):
            await run_visit(self.scenario, rag, self.trace, self.output)
        rows = self.rows()
        self.assertEqual(len({row["session_id"] for row in rows}), 1)
        turns = [r for r in rows if r["type"] == "turn"]
        self.assertEqual(len({r["turn_id"] for r in turns}), 19)
        self.assertEqual([r["step"] for r in turns if not r["auto"]], [f"Q{i:02}" for i in range(1, 16)])
        self.assertEqual([r["artwork_id"] for r in turns if r["auto"]],
                         ["759_17011", "759_29429", "759_29229", "756_27555"])
        self.assertEqual([r["step"] for r in rows if r["type"] == "revisit"], ["intro-5"])
        self.assertTrue(all(options == {} for options in rag.options))
        history = []
        for row in turns:
            context = row["context"]
            self.assertEqual(row["status"], "completed")
            self.assertEqual(context["artwork"]["id"], row["artwork_id"])
            self.assertEqual(context["question"], row["question"])
            self.assertEqual(context["recent_dialogue"], history[-8:])
            self.assertEqual(row["sources"], ["test-source"])
            if row["auto"]:
                self.assertEqual(row["auto_commentary"]["status"], "hit")
            else:
                self.assertEqual(row["retrieval"]["evidence"][0]["chunk_id"], "test-chunk")
            history.extend([{"role": "user", "text": row["question"]},
                            {"role": "assistant", "text": row["answer"]}])
        self.assertEqual(turns[-1]["context_version"], 5)
        self.assertEqual(turns[-1]["artwork_id"], turns[0]["artwork_id"])

    async def test_real_predecessor_controls_followup_and_only_explicit_run_changes_references(self):
        rag = VisitRagDouble(self.trace, mention_gold=False)
        await run_visit(self.scenario, rag, self.trace, self.output, rerank=True, explicit=True)
        rows = {r["step"]: r for r in self.rows()}
        self.assertEqual(rows["Q05"]["status"], "precondition_unmet")
        self.assertNotIn(rows["Q05"]["question"], [m["text"] for m in rows["Q06"]["context"]["recent_dialogue"]])
        self.assertEqual(rows["Q13"]["question"], self.scenario["stops"][3]["questions"][3]["explicit_question"])
        self.assertTrue(all(options == {"rerank_enabled": True} for options in rag.options))
        self.assertFalse(any("expected" in r["context"] for r in rows.values() if r["type"] == "turn"))

    async def test_turn_error_is_recorded_and_ends_the_run(self):
        with self.assertLogs("glance_core", level="WARNING"), self.assertRaisesRegex(EvaluationInputError, "Q01"):
            await run_visit(self.scenario, VisitRagDouble(self.trace, fail=True), self.trace, self.output)
        last = self.rows()[-1]
        self.assertEqual((last["type"], last["step"]), ("failure", "Q01"))


class VisitCommandTest(unittest.TestCase):
    def test_unreachable_qdrant_reports_startup_cause_and_leaves_output_available(self):
        def offline(request):
            raise httpx.ConnectError("private diagnostic", request=request)

        client = httpx.AsyncClient(transport=httpx.MockTransport(offline))
        env = {"RAG_LLM_API_KEY": "dummy", "RAG_EMBEDDING_API_KEY": "dummy",
               "RAG_RETRIEVAL_POLICY": "always", "RAG_REWRITE_MODE": "off"}
        errors = io.StringIO()
        with (tempfile.TemporaryDirectory() as tmp, redirect_stderr(errors),
              patch.dict(os.environ, env, clear=True),
              patch("glance_core.rag.runtime.httpx", SimpleNamespace(AsyncClient=lambda **kw: client, Limits=httpx.Limits))):
            path = Path(tmp) / "visit.jsonl"
            self.assertEqual(main(["visit", "--retrieval-mode", "dense", "--output", str(path)]), 2)
            self.assertFalse(path.exists())
        self.assertTrue(client.is_closed)
        self.assertIn("Qdrant: 연결 오류", errors.getvalue())
        self.assertIn("RAG_QDRANT_URL", errors.getvalue())
        self.assertNotIn("private diagnostic", errors.getvalue())

    def test_cli_uses_real_rag_service_and_writes_frozen_and_retrieved_evidence(self):
        rerank_requests = []
        rewrite_inputs = []
        rewritten_query = "혜근이 왕사가 된 때의 고려 왕과 앞서 본 종의 장수 발원 대상 비교"

        def provider(request):
            path = request.url.path
            if request.method == "GET":
                return httpx.Response(200, json=collection_info())
            body = json.loads(request.content)
            if path == "/v1/systemone":
                decision = decision_response()
                if "처음에 본 종" in body["state"]["question"]:
                    decision["answers"]["needs_rewrite"] = decision["answers"]["needs_retrieval"].copy()
                return httpx.Response(200, json=decision)
            if path.endswith("/points/scroll"):
                terms = body["filter"]["must"]
                record = next(t["match"]["any"][0] for t in terms if t["key"] == "metadata.record_ids")
                chunk = dict(payload(f"desc-{record}", record_id=record), parent_doc_id=f"exhibit:{record}:description")
                return httpx.Response(200, json={"result": {"points": [{"payload": chunk}], "next_page_offset": None}})
            if path == "/v1/embeddings":
                return httpx.Response(200, json={"model": body["model"], "data": [{"index": 0, "embedding": [1, 0]}]})
            if path.endswith("/points/query"):
                return httpx.Response(200, json={"result": {"points": [{"payload": payload("extra"), "score": 0.9}]}})
            if path == "/v2/rerank":
                rerank_requests.append(body)
                return httpx.Response(200, json={"results": [{"index": 0}]})
            if path == "/v1/responses":
                is_rewrite = body.get("instructions") == REWRITE_INSTRUCTIONS
                model_input = json.loads(body["input"] if is_rewrite else body["input"][-1]["content"])
                self.assertNotIn("expected", model_input)
                text = "테스트 금박 답변입니다."
                if is_rewrite:
                    rewrite_inputs.append(model_input)
                    text = rewritten_query
                data = event_bytes({"type": "response.output_text.delta", "delta": text})
                data += event_bytes({"type": "response.completed", "response": {"status": "completed"}})
                return httpx.Response(200, content=data)
            self.fail(f"Unexpected provider request: {path}")

        client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
        env = {"RAG_LLM_API_KEY": "dummy", "RAG_EMBEDDING_API_KEY": "dummy", "RAG_RERANKER_API_KEY": "dummy",
               "RAG_EMBEDDING_DIMENSIONS": "2", "RAG_DECISION_API_KEY": "dummy",
               "RAG_RETRIEVAL_POLICY": "conditional", "RAG_REWRITE_MODE": "conditional"}
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ, env, clear=True),
              patch("glance_core.rag.runtime.httpx", SimpleNamespace(AsyncClient=lambda **kw: client, Limits=httpx.Limits))):
            path = Path(tmp) / "visit.jsonl"
            code = main(["visit", "--output", str(path), "--rerank", "--search-scope", "corpus",
                         "--retrieval-mode", "dense", "--final-k", "10"])
            self.assertEqual(code, 0)
            manifest, *rows = map(json.loads, path.read_text(encoding="utf-8").splitlines())
        self.assertTrue(client.is_closed)
        self.assertEqual(len(rerank_requests), 15)
        self.assertEqual(len(rewrite_inputs), 1)
        self.assertIn(rewritten_query, [req["query"] for req in rerank_requests])
        self.assertEqual(manifest["settings"]["rewrite_mode"], "conditional")
        self.assertTrue(manifest["settings"]["rerank_enabled"])
        self.assertEqual(manifest["settings"]["final_k"], 10)
        self.assertEqual(rows[-1]["type"], "summary")
        self.assertEqual((rows[-1]["auto_turns"], rows[-1]["answered_questions"]), (4, 15))
        self.assertEqual(rows[-1]["precondition_unmet"], [])
        for row in rows:
            if row.get("auto"):
                self.assertEqual(row["auto_commentary"]["status"], "hit")
            elif row["type"] == "turn":
                retrieval = row["retrieval"]
                if row["step"] == "Q08":
                    self.assertEqual(rewrite_inputs[0], row["context"])
                    self.assertEqual(row["rewrite"]["status"], "applied")
                    self.assertEqual(row["decision"]["rewrite_reason"], "decision_required")
                    self.assertEqual(retrieval["query"], rewritten_query)
                else:
                    self.assertEqual(row["rewrite"]["status"], "skipped")
                    self.assertEqual(row["decision"]["rewrite_reason"], "confident_skip")
                    self.assertEqual(retrieval["query"], row["question"])
                self.assertEqual(retrieval["scope"]["search_scope"], "corpus")
                self.assertEqual(row["candidate_ids"], ["extra"])
                self.assertEqual(retrieval["pinned_evidence"][0]["record_ids"], [row["artwork_id"]])
                self.assertEqual(retrieval["evidence"][0]["chunk_id"], "extra")
