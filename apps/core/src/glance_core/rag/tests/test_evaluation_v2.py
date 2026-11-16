"""Parent-document annotations remain distinct from chunk-level evidence labels."""

import copy
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from glance_core.rag.evaluation.cases import digest, load_cases, load_corpus
from glance_core.rag.evaluation.metrics import score_case, score_records
from glance_core.rag.tests.test_evaluation_metrics import DATA, evidence, fixture


V2_DATA = DATA.with_name("scenario_cases_v2.json")
ROOM = {"gallery": "gallery", "room": "room"}


def document_fixture():
    rows = [
        {"chunk_id": key.lower(), "parent_doc_id": key, "title": key,
         "text": "whole " + key, "doc_type": "exhibit" if key == "A" else "background",
         "metadata": {"record_ids": ["art"], "rooms": [ROOM]},
         "provenance": {"text_hash": digest("whole " + key)}}
        for key in ("A", "B", "C", "D")
    ]
    references = {
        r["parent_doc_id"]: {"title": r["title"], "doc_type": r["doc_type"],
                             "text_sha256": r["provenance"]["text_hash"],
                             "record_ids": r["metadata"]["record_ids"], "rooms": r["metadata"]["rooms"]}
        for r in rows
    }
    case = {"id": "S01-01", "scenario_id": "S01", "artwork_id": "art", "title": "art",
            "room": ROOM, "question": "question", "answerability": "완전",
            "expected_behavior": "answer with facts", "retrieval_eligible": True,
            "all_evidence_eligible": False, "annotation_unit": "parent_document",
            "qrels": {"A": 2, "B": 2, "C": 2, "D": 2}, "gold_groups": [],
            "gold_document_groups": [
                {"fact": "current object", "alternatives": [["A"]]},
                {"fact": "background", "alternatives": [["B", "C"], ["D"]]},
            ], "setup": [], "precondition": None}
    dataset = {"schema_version": "gta-evaluation-cases-v2",
               "scenario_version": "test-v2", "annotation_unit": "parent_document",
               "references": {}, "document_references": references,
               "cases": [case], "corpus_count": len(rows), "corpus_sha256": "set-when-written"}
    return dataset, rows


def read_fixture(dataset, directory):
    path = Path(directory) / "cases.json"
    path.write_text(json.dumps(dataset, ensure_ascii=False), encoding="utf-8")
    return load_cases(path)


class V2DatasetTests(unittest.TestCase):
    def test_packaged_v2_has_independent_queries_and_partial_support(self):
        data = load_cases(V2_DATA)
        cases = data["cases"]
        self.assertEqual(len(cases), 208)
        self.assertEqual(set(Counter(c["scenario_id"] for c in cases).values()), {16})
        self.assertEqual(len({c["artwork_id"] for c in cases}), 13)
        self.assertEqual(Counter(c["answerability"] for c in cases),
                         {"완전": 115, "명시적 미상": 2, "부분": 52, "근거 없음": 39})
        self.assertEqual(sum(c["retrieval_eligible"] for c in cases), 117)
        self.assertEqual(data["references"], {})
        for case in cases:
            self.assertEqual(case["annotation_unit"], "parent_document")
            self.assertEqual(case["setup"], [])
            self.assertIsNone(case["precondition"])
            self.assertFalse(case["all_evidence_eligible"])
            self.assertEqual(case["gold_groups"], [])
            if case["answerability"] == "부분":
                self.assertIn(2, case["qrels"].values())
                self.assertFalse(case["retrieval_eligible"])

    def test_v1_dataset_and_chunk_metrics_are_unchanged(self):
        legacy = load_cases(DATA)
        self.assertEqual(len(legacy["cases"]), 65)
        self.assertEqual(sum(c["retrieval_eligible"] for c in legacy["cases"]), 34)
        self.assertEqual(sum(c["all_evidence_eligible"] for c in legacy["cases"]), 13)
        case, result, refs = fixture()
        score = score_case(case, result, refs)
        self.assertEqual(score["all_evidence_hit_at_10"], 1)
        self.assertTrue(score["final_evidence_complete"])
        self.assertNotIn("all_documents_hit_at_10", score)

    def test_document_annotation_unit_is_normalized_on_load(self):
        dataset, _ = document_fixture()
        del dataset["cases"][0]["annotation_unit"]
        with tempfile.TemporaryDirectory() as directory:
            loaded = read_fixture(dataset, directory)
        self.assertEqual(loaded["cases"][0]["annotation_unit"], "parent_document")

    def test_invalid_v2_contracts_are_rejected(self):
        mutations = {
            "chunk unit": lambda d, c: d.update(annotation_unit="chunk"),
            "chunk references": lambda d, c: d.update(references={"a": {}}),
            "chunk claims": lambda d, c: c.update(all_evidence_eligible=True),
            "chunk groups": lambda d, c: c.update(gold_groups=[{"fact": "x"}]),
            "setup": lambda d, c: c.update(setup=["intro"]),
            "precondition": lambda d, c: c.update(precondition={"after": "intro"}),
            "partial average": lambda d, c: c.update(answerability="부분"),
            "complete excluded": lambda d, c: c.update(retrieval_eligible=False),
            "unsupported direct fact": lambda d, c: c.update(answerability="근거 없음", retrieval_eligible=False),
            "missing group": lambda d, c: c["gold_document_groups"].pop(),
            "unknown group document": lambda d, c: c["gold_document_groups"][0].update(alternatives=[["missing"]]),
            "duplicate alternative": lambda d, c: c["gold_document_groups"][0].update(alternatives=[["A"], ["A"]]),
            "duplicate document": lambda d, c: c["gold_document_groups"][0].update(alternatives=[["A", "A"]]),
            "empty fact": lambda d, c: c["gold_document_groups"][0].update(fact=" "),
            "missing metadata": lambda d, c: d["document_references"].pop("A"),
            "invalid hash": lambda d, c: d["document_references"]["A"].update(text_sha256="bad"),
            "empty room": lambda d, c: d["document_references"]["A"].update(rooms=[]),
            "invalid grade": lambda d, c: c["qrels"].update(A=True),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                dataset, _ = document_fixture()
                mutate(dataset, dataset["cases"][0])
                with self.assertRaises(ValueError):
                    read_fixture(dataset, directory)

    def test_corpus_checks_document_metadata_source_hash_and_room(self):
        for mutation in (None, "hash", "source hash", "title", "outside room", "missing document"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                dataset, rows = document_fixture()
                if mutation == "source hash":
                    dataset["document_references"]["B"]["text_sha256"] = digest("changed")
                elif mutation == "title":
                    dataset["document_references"]["B"]["title"] = "different title"
                elif mutation == "outside room":
                    other = [{"gallery": "gallery", "room": "other"}]
                    rows[1]["metadata"]["rooms"] = other
                    dataset["document_references"]["B"]["rooms"] = other
                elif mutation == "missing document":
                    rows.pop(1)
                    dataset["corpus_count"] -= 1
                raw = "\n".join(json.dumps(row) for row in rows) + "\n"
                dataset["corpus_sha256"] = digest(raw) if mutation != "hash" else digest("wrong")
                path = Path(directory) / "chunks.jsonl"
                path.write_text(raw, encoding="utf-8")
                loaded = read_fixture(dataset, directory)
                if mutation is None:
                    self.assertEqual(len(load_corpus(path, loaded)), 4)
                else:
                    with self.assertRaises(ValueError):
                        load_corpus(path, loaded)

    def test_packaged_v2_matches_local_corpus_when_available(self):
        root = Path(__file__).resolve().parents[6]
        corpus = root / "data/artifacts/knowledge-index/chunks.jsonl"
        if not corpus.exists():
            self.skipTest("Local corpus is intentionally distributed separately")
        self.assertEqual(len(load_corpus(corpus, load_cases(V2_DATA))), 460)


class V2MetricsTests(unittest.TestCase):
    def test_document_and_or_does_not_claim_chunk_evidence(self):
        dataset, _ = document_fixture()
        case = dataset["cases"][0]
        result = {"status": "completed", "retrieval_status": "found", "final_evidence": []}
        for documents, covered in ((["A", "B"], False), (["A", "B", "C"], True), (["A", "D"], True)):
            with self.subTest(documents=documents):
                # Intentionally unrelated chunk text: only parent-document arrival is annotated.
                result["candidates"] = [evidence(doc.lower(), doc, "other section") for doc in documents]
                result["final_evidence"] = result["candidates"][:1]
                metrics = score_case(case, result, {})
                self.assertEqual(metrics["all_documents_hit_at_10"], int(covered))
                self.assertFalse(metrics["final_documents_complete"])
                self.assertIsNone(metrics["all_evidence_hit_at_10"])
                self.assertIsNone(metrics["final_evidence_complete"])

    def test_document_top10_and_final_context_are_separate(self):
        dataset, _ = document_fixture()
        case = dataset["cases"][0]
        a, d = evidence("a", "A", "A"), evidence("d", "D", "D")
        others = [evidence(str(i), str(i), "other") for i in range(9)]
        result = {"status": "completed", "retrieval_status": "found",
                  "candidates": [*others, a, d], "final_evidence": [a, d]}
        metrics = score_case(case, result, {})
        self.assertEqual(metrics["all_documents_hit_at_10"], 0)
        self.assertTrue(metrics["final_documents_complete"])
        self.assertEqual(metrics["mrr_at_10"], .1)

    def test_partial_support_is_preserved_but_excluded_from_averages(self):
        dataset, _ = document_fixture()
        case = dataset["cases"][0]
        partial = {**copy.deepcopy(case), "id": "S01-10", "answerability": "부분",
                   "retrieval_eligible": False}
        dataset["cases"].append(partial)
        with tempfile.TemporaryDirectory() as directory:
            dataset = read_fixture(dataset, directory)
        manifest = {"type": "manifest", "run_id": "run", "dataset_sha256": dataset["sha256"],
                    "corpus_sha256": dataset["corpus_sha256"], "expected_case_ids": [case["id"], partial["id"]]}
        docs = [evidence("a", "A", "other section"), evidence("d", "D", "other section")]
        rows = [{"type": "case", "run_id": "run", "case_id": id, "status": "completed",
                 "retrieval_status": "found", "candidates": docs, "final_evidence": docs}
                for id in manifest["expected_case_ids"]]
        report = score_records(dataset, [manifest, *rows])
        self.assertEqual(report["summary"]["recall_at_5"]["n"], 1)
        self.assertEqual(report["summary"]["all_documents_hit_at_10"], {"mean": 1, "n": 1})
        self.assertEqual(report["summary"]["final_documents_complete"], {"mean": 1, "n": 1})
        self.assertEqual(report["summary"]["all_evidence_hit_at_10"], {"mean": None, "n": 0})
        self.assertEqual(report["cases"][1]["metrics"]["exclusion"], "부분")
        self.assertEqual(report["cases"][1]["review_rubric"]["gold_document_groups"], partial["gold_document_groups"])

    def test_all_excluded_document_metrics_are_unmeasured(self):
        dataset, _ = document_fixture()
        dataset["sha256"] = "dataset"
        case = dataset["cases"][0]
        manifest = {"type": "manifest", "run_id": "run", "dataset_sha256": "dataset",
                    "corpus_sha256": dataset["corpus_sha256"], "expected_case_ids": [case["id"]]}
        row = {"type": "case", "run_id": "run", "case_id": case["id"], "status": "timeout"}
        report = score_records(dataset, [manifest, row])
        self.assertEqual(report["summary"]["all_documents_hit_at_10"], {"mean": None, "n": 0})
        self.assertEqual(report["summary"]["final_documents_complete"], {"mean": None, "n": 0})


if __name__ == "__main__":
    unittest.main()
