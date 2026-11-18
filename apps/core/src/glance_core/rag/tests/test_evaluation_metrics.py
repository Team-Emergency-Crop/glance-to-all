"""Deterministic hand-calculated scores; no services or credentials required."""
import copy
import math
import re
import tempfile
import unittest
from pathlib import Path

from glance_core.rag.evaluation.cases import digest, load_cases, load_corpus
from glance_core.rag.evaluation.metrics import score_case, score_records

DATA = Path(__file__).resolve().parents[1] / "evaluation/data/scenario_cases.json"


def evidence(chunk, doc, text):
    return {"chunk_id": chunk, "parent_doc_id": doc, "text": text}


def fixture():
    a, b = evidence("a", "A", "fact a"), evidence("b", "B", "fact b")
    refs = {r["chunk_id"]: {**r, "text_sha256": digest(r["text"])} for r in (a, b)}
    case = {"id": "c", "answerability": "완전", "retrieval_eligible": True,
            "all_evidence_eligible": True, "qrels": {"A": 2, "B": 2, "C": 1},
            "gold_groups": [{"fact": "a", "alternatives": [["a"]]},
                            {"fact": "b", "alternatives": [["b"]]}]}
    result = {"case_id": "c", "status": "completed", "candidates": [a, b],
              "final_evidence": [a, b], "retrieval_status": "found", "elapsed_ms": 10}
    return case, result, refs


class MetricsTests(unittest.TestCase):
    def test_document_deduplication_and_graded_ndcg(self):
        case, result, refs = fixture()
        a, b = result["candidates"]
        result["candidates"] = [evidence("c", "C", "context"), a, a, evidence("x", "X", "other"), b]
        m = score_case(case, result, refs)
        self.assertEqual(m["recall_at_5"], 1)
        self.assertEqual(m["mrr_at_10"], .5)
        self.assertAlmostEqual(m["ndcg_at_10"],
            (1 + 3 / math.log2(3) + 3 / math.log2(5)) / (3 + 3 / math.log2(3) + 1 / math.log2(4)))
        self.assertEqual(m["all_evidence_hit_at_10"], 1)

    def test_all_evidence_uses_actual_chunk_and_text_not_just_parent(self):
        case, result, refs = fixture()
        result["candidates"][0] = evidence("wrong-chunk", "A", "unrelated section")
        m = score_case(case, result, refs)
        self.assertEqual(m["recall_at_5"], 1)
        self.assertEqual(m["all_evidence_hit_at_10"], 0)
        result["candidates"][0] = evidence("a", "A", "altered fact")
        self.assertEqual(score_case(case, result, refs)["all_evidence_hit_at_10"], 0)

    def test_alternative_can_require_two_chunks_and_one_chunk_can_cover_two_groups(self):
        case, result, refs = fixture()
        case["gold_groups"][0]["alternatives"] = [["a", "b"]]
        result["candidates"] = result["candidates"][:1]
        self.assertEqual(score_case(case, result, refs)["all_evidence_hit_at_10"], 0)
        case["gold_groups"] = [{"fact": "first", "alternatives": [["a"]]},
                               {"fact": "second", "alternatives": [["a"], ["b"]]}]
        self.assertEqual(score_case(case, result, refs)["all_evidence_hit_at_10"], 1)

    def test_cutoffs_and_final_context_are_independent(self):
        case, result, refs = fixture()
        a, b = result["candidates"]
        others = [evidence(str(i), str(i), "other") for i in range(9)]
        result.update(candidates=[*others, a, b], final_evidence=others[:5])
        m = score_case(case, result, refs)
        self.assertEqual(m["recall_at_5"], 0)
        self.assertEqual(m["mrr_at_10"], .1)
        self.assertEqual(m["all_evidence_hit_at_10"], 0)
        self.assertFalse(m["final_evidence_complete"])

    def test_empty_and_skipped_search_score_zero_but_errors_and_partial_are_excluded(self):
        case, result, refs = fixture()
        result.update(candidates=[], final_evidence=[], retrieval_status="not_requested")
        m = score_case(case, result, refs)
        self.assertEqual([m[k] for k in ("recall_at_5", "mrr_at_10", "ndcg_at_10", "all_evidence_hit_at_10")], [0]*4)
        result["status"] = "timeout"
        self.assertEqual(score_case(case, result, refs)["exclusion"], "timeout")
        result["status"] = "completed"
        case.update(retrieval_eligible=False, answerability="부분")
        self.assertEqual(score_case(case, result, refs)["exclusion"], "부분")

    def test_incomplete_runs_and_duplicate_or_foreign_results(self):
        case, result, refs = fixture()
        dataset = {"sha256": "dataset", "corpus_sha256": "corpus",
                   "cases": [case, {**case, "id": "d"}], "references": refs}
        manifest = {"type": "manifest", "run_id": "run", "dataset_sha256": "dataset",
                    "corpus_sha256": "corpus", "expected_case_ids": ["c", "d"]}
        row = {**result, "type": "case", "run_id": "run"}
        report = score_records(dataset, [manifest, row])
        self.assertFalse(report["complete"])
        self.assertEqual(report["missing_case_ids"], ["d"])
        self.assertEqual(report["summary"]["recall_at_5"]["n"], 1)
        for extra in (row, {**row, "case_id": "d", "run_id": "foreign"}):
            with self.assertRaises(ValueError):
                score_records(dataset, [manifest, row, extra])
        with self.assertRaises(ValueError):
            score_records({**dataset, "sha256": "changed"}, [manifest, row])


class DatasetTests(unittest.TestCase):
    def test_all_documented_questions_and_eligibility(self):
        data = load_cases(DATA)
        self.assertEqual(len(data["cases"]), 65)
        self.assertEqual(sum(c["retrieval_eligible"] for c in data["cases"]), 34)
        self.assertEqual(sum(c["all_evidence_eligible"] for c in data["cases"]), 13)
        self.assertEqual(len({c["artwork_id"] for c in data["cases"]}), 13)
        for case in data["cases"]:
            if case["id"].endswith("P1"):
                self.assertEqual(case["answerability"], "부분")
                self.assertEqual(case["setup"], ["intro"])

    def test_questions_match_document_and_invalid_labels_are_rejected(self):
        data = load_cases(DATA)
        document = Path(__file__).resolve().parents[6] / data["source_document"]
        text = document.read_text(encoding="utf-8")
        questions = {m[1]: m[2].strip() for m in re.finditer(
            r"^\| (S\d{2}-(?:Q[12]|E[12]|P1)) ·[^|]+\|([^|]+)\|", text, re.M)}
        self.assertEqual(questions, {c["id"]: c["question"] for c in data["cases"]})
        self.assertEqual(digest(document.read_bytes()), data["source_document_sha256"])
        for mutation in ("duplicate", "unknown_ref", "bad_grade", "bad_setup"):
            changed = copy.deepcopy(data)
            if mutation == "duplicate":
                changed["cases"].append(changed["cases"][0])
            elif mutation == "unknown_ref":
                changed["cases"][0]["gold_groups"][0]["alternatives"] = [["missing"]]
            elif mutation == "bad_grade":
                changed["cases"][0]["qrels"]["bad"] = True
            else:
                changed["cases"][0]["setup"] = ["intro", "S13-Q1"]
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "cases.json"
                import json
                path.write_text(json.dumps(changed), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_cases(path)

    def test_local_corpus_and_references_when_available(self):
        root = Path(__file__).resolve().parents[6]
        path = root / "data/artifacts/knowledge-index/chunks.jsonl"
        if not path.exists():
            self.skipTest("Local corpus is intentionally not distributed with source")
        data = load_cases(DATA)
        corpus = load_corpus(path, data)
        self.assertEqual(len(corpus), 460)
        with self.assertRaises(ValueError):
            load_corpus(path, {**data, "corpus_sha256": "changed"})


if __name__ == "__main__":
    unittest.main()
