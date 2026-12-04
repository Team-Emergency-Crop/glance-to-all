"""고정 검색 입력으로 생성 프롬프트만 교체하는 CLI 경로를 검사한다."""

import json
import os
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from glance_core.rag.evaluation import __main__ as cli
from glance_core.rag.evaluation.generation import load_frozen_run
from glance_core.rag.evaluation.queries import context_digest
from glance_core.rag.evaluation.runner import EvaluationInputError
from glance_core.rag.schemas import Evidence, RagAdapterError
from glance_core.rag.tests.test_adapters import payload
from glance_core.rag.tests.test_evaluation_chunk_execution import (
    case_fixture,
    dataset_fixture,
)


class GenerationReplayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "retrieval.jsonl"
        self.corpus = {key: payload(key) for key in ("a", "b")}
        self.case = case_fixture()
        self.case["artwork_id"] = "record-1"
        self.case["room"] = self.corpus["a"]["metadata"]["rooms"][0]
        self.dataset = dataset_fixture([self.case])
        self.header = {"type": "manifest", "run_id": "retrieval-1", "dataset_sha256": "dataset",
                       "corpus_sha256": "corpus", "expected_case_ids": [self.case["id"]],
                       "answer_generation": False}
        self.row = {"type": "case", "run_id": "retrieval-1", "case_id": self.case["id"],
                    "status": "completed", "retrieval_status": "found", "answer_generation": False,
                    "input_context_sha256": context_digest(self.case), "history": self.case["history"],
                    "question": self.case["question"], "retrieval_query": "검색용 재작성 문장",
                    "final_evidence": [asdict(Evidence.from_payload(self.corpus[k])) for k in ("b", "a")]}

    def write_source(self, *rows):
        self.source.write_text("\n".join(json.dumps(row) for row in (self.header, *rows)), encoding="utf-8")

    def run_cli(self, prompt, *, fail=False):
        calls = []

        class Model:
            async def stream(self, *, instructions, input_text):
                calls.append((instructions, input_text))
                yield "첫 구절"
                if fail:
                    raise RagAdapterError("provider error")
                yield " 끝"

        output = self.root / f"{prompt}.jsonl"
        with (patch.object(cli, "load_cases", return_value=self.dataset),
              patch.object(cli, "load_corpus", return_value=self.corpus),
              patch("glance_core.rag.evaluation.generation.OpenAITextModel.for_answer", return_value=Model()) as create_model,
              patch.dict(os.environ, {"RAG_LLM_API_KEY": "test", "RAG_GENERATION_SERVICE_TIER": "fast"}, clear=True)):
            code = cli.main(["generate", "--prompt", prompt, "--retrieval-from", str(self.source),
                             "--output", str(output)])
            self.assertEqual(create_model.call_args.args[0].generation_service_tier, "fast")
        return code, [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()], calls

    def test_actual_inputs_match_across_prompts_and_preserve_order_and_history(self):
        self.write_source(self.row)
        zero, few = (self.run_cli(prompt) for prompt in ("zero_shot", "few_shot"))
        self.assertEqual((zero[0], few[0]), (0, 0))
        self.assertNotEqual(zero[2][0][0], few[2][0][0])
        self.assertEqual(zero[2][0][1], few[2][0][1])
        self.assertEqual(zero[1][1]["input_sha256"], few[1][1]["input_sha256"])
        self.assertEqual(zero[1][0]["retrieval_source"], few[1][0]["retrieval_source"])
        self.assertEqual(few[1][0]["requested_service_tier"], "fast")
        result = few[1][1]
        self.assertEqual(result["answer"], "첫 구절 끝")
        self.assertEqual(result["input"], json.loads(few[2][0][1]))
        self.assertEqual(result["input"]["question"], self.case["question"])
        self.assertEqual(result["input"]["recent_dialogue"][0]["text"], self.case["history"][0]["content"])
        self.assertEqual([e["chunk_id"] for e in result["input"]["evidence"]], ["b", "a"])
        self.assertNotIn("DO NOT SEND", few[2][0][1])

    def test_empty_retrieval_and_interrupted_answer(self):
        self.write_source({**self.row, "retrieval_status": "empty", "final_evidence": []})
        code, (_, result), _ = self.run_cli("few_shot", fail=True)
        self.assertEqual(code, 2)
        self.assertEqual(result["input"]["retrieval"]["status"], "empty")
        self.assertEqual(result["status"], "error")
        self.assertIsNone(result["answer"])

    def test_incomplete_duplicate_or_modified_replay_is_rejected(self):
        changed = {**self.row["final_evidence"][0], "text": "변경된 근거"}
        for rows in ([], [self.row, self.row], [{**self.row, "history": []}],
                     [{**self.row, "final_evidence": [changed]}]):
            with self.subTest(count=len(rows)):
                self.write_source(*rows)
                with self.assertRaises(EvaluationInputError):
                    load_frozen_run(self.source, self.dataset, self.corpus)
