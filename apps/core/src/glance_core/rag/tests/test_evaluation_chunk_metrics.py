"""Hand-calculated chunk ranks, sufficient evidence paths, and separate T6 denominators."""

import copy
import math
import unittest

from glance_core.rag.evaluation.cases import digest
from glance_core.rag.evaluation.metrics import score_case, score_records


def fixture():
    chunks = {key: {"chunk_id": key, "parent_doc_id": "shared-parent",
                    "text": "source text " + key} for key in ("a", "b", "c", "d", *[f"x{i}" for i in range(12)])}
    refs = {key: {**row, "text_sha256": digest(row["text"])} for key, row in chunks.items()}
    case = {"id": "S01-T4-01", "scenario_id": "S01", "type": "T4", "annotation_unit": "chunk",
            "qrels": {key: 2 if key in ("a", "b", "c") else 1 if key == "d" else 0 for key in chunks},
            "gold_groups": [{"fact": "first", "alternatives": [["a"], ["b"]]},
                            {"fact": "second", "alternatives": [["c"]]}],
            "unanswerable_reason": None, "alternative_scope": None}
    row = {"case_id": case["id"], "status": "completed", "retrieval_status": "found",
           "candidates": [chunks["a"], chunks["c"]], "final_evidence": [chunks["a"], chunks["c"]],
           "answer": None, "answer_generation": False, "first_text_ms": None, "elapsed_ms": 12}
    return case, row, refs, chunks


def records(cases, rows, refs):
    dataset = {"schema_version": "gta-retrieval-cases-v2", "annotation_unit": "chunk",
               "sha256": "dataset", "corpus_sha256": "corpus", "references": refs, "cases": cases}
    manifest = {"type": "manifest", "run_id": "run", "dataset_sha256": "dataset",
                "corpus_sha256": "corpus", "answer_generation": False,
                "expected_case_ids": [case["id"] for case in cases]}
    return dataset, [manifest, *[{**row, "type": "case", "run_id": "run"} for row in rows]]


def negative(case, *, has_background=True):
    case = copy.deepcopy(case)
    case.update(id="S01-T6-01", type="T6", gold_groups=[],
                qrels={key: 1 if has_background and key == "d" else 0 for key in case["qrels"]},
                unanswerable_reason="no direct evidence", alternative_scope="general context")
    return case


class ChunkMetricsTests(unittest.TestCase):
    def test_same_parent_chunks_have_distinct_ranks_and_duplicate_ids_do_not(self):
        case, row, refs, chunks = fixture()
        row["candidates"] = [chunks["d"], chunks["a"], chunks["a"], chunks["c"]]
        m = score_case(case, row, refs)
        self.assertEqual(m["evaluation_ranking"], ["d", "a", "c"])
        self.assertAlmostEqual(m["recall_at_5"], 2 / 3)
        self.assertEqual(m["mrr_at_10"], .5)
        self.assertAlmostEqual(m["ndcg_at_10"], (1 + 3 / math.log2(3) + 3 / math.log2(4)) /
                               (3 + 3 / math.log2(3) + 3 / math.log2(4) + 1 / math.log2(5)))
        self.assertEqual(m["all_evidence_hit_at_10"], 1)

    def test_cutoff_is_ten_chunks_even_if_all_have_one_parent(self):
        case, row, refs, chunks = fixture()
        row["candidates"] = [chunks[f"x{i}"] for i in range(9)] + [chunks["a"], chunks["c"]]
        m = score_case(case, row, refs)
        self.assertEqual(m["recall_at_5"], 0)
        self.assertEqual(m["mrr_at_10"], .1)
        self.assertEqual(m["all_evidence_hit_at_10"], 0)
        self.assertEqual(m["missing_facts_at_10"], ["second"])
        self.assertTrue(m["final_evidence_complete"])

    def test_gold_alternative_can_need_multiple_chunks(self):
        case, row, refs, chunks = fixture()
        case["gold_groups"] = [{"fact": "joint", "alternatives": [["a", "b"], ["c"]]}]
        row.update(candidates=[chunks["a"]], final_evidence=[chunks["a"]])
        self.assertEqual(score_case(case, row, refs)["all_evidence_hit_at_10"], 0)
        row.update(candidates=[chunks["a"], chunks["b"]], final_evidence=[chunks["a"], chunks["b"]])
        self.assertEqual(score_case(case, row, refs)["all_evidence_hit_at_10"], 1)
        row.update(candidates=[chunks["c"]], final_evidence=[chunks["c"]])
        self.assertEqual(score_case(case, row, refs)["all_evidence_hit_at_10"], 1)

    def test_one_chunk_can_satisfy_two_facts_but_all_grade_twos_are_not_required(self):
        case, row, refs, chunks = fixture()
        case["gold_groups"] = [{"fact": "one", "alternatives": [["a"], ["b"]]},
                               {"fact": "two", "alternatives": [["a"], ["c"]]}]
        row.update(candidates=[chunks["a"]], final_evidence=[chunks["a"]])
        m = score_case(case, row, refs)
        self.assertAlmostEqual(m["recall_at_5"], 1 / 3)
        self.assertEqual(m["all_evidence_hit_at_10"], 1)

    def test_empty_result_is_zero_and_timeout_is_excluded(self):
        case, row, refs, _ = fixture()
        row.update(candidates=[], final_evidence=[], retrieval_status="empty")
        m = score_case(case, row, refs)
        for key in ("recall_at_5", "mrr_at_10", "ndcg_at_10", "all_evidence_hit_at_10"):
            self.assertEqual(m[key], 0)
        row["status"] = "timeout"
        m = score_case(case, row, refs)
        self.assertFalse(m["eligible"])
        self.assertEqual(m["exclusion"], "timeout")
        self.assertIsNone(m["recall_at_5"])

    def test_t6_background_is_separate_and_no_background_is_na(self):
        case, row, refs, chunks = fixture()
        for has_background in (True, False):
            with self.subTest(has_background=has_background):
                c = negative(case, has_background=has_background)
                row.update(candidates=[chunks["x0"], chunks["d"]], final_evidence=[chunks["d"]])
                m = score_case(c, row, refs)
                for key in ("recall_at_5", "mrr_at_10", "ndcg_at_10", "all_evidence_hit_at_10",
                            "final_evidence_complete"):
                    self.assertIsNone(m[key])
                if has_background:
                    self.assertAlmostEqual(m["t6_ndcg_at_10"], 1 / math.log2(3))
                else:
                    self.assertIsNone(m["t6_ndcg_at_10"])
                    self.assertEqual(m["t6_na_reason"], "no_grade_1_background")
        row.update(candidates=[], final_evidence=[], retrieval_status="empty")
        self.assertEqual(score_case(negative(case), row, refs)["t6_ndcg_at_10"], 0)

    def test_unjudged_stale_and_wrong_parent_results_are_rejected(self):
        for mutation in ("unjudged", "unknown", "text", "parent", "hidden_duplicate", "final_only"):
            with self.subTest(mutation=mutation):
                case, row, refs, chunks = fixture()
                if mutation == "unjudged":
                    del case["qrels"]["a"]
                elif mutation == "unknown":
                    del refs["a"]
                elif mutation == "text":
                    row["candidates"][0] = {**chunks["a"], "text": "changed"}
                elif mutation == "parent":
                    row["candidates"][0] = {**chunks["a"], "parent_doc_id": "other"}
                elif mutation == "hidden_duplicate":
                    row["candidates"].append({**chunks["a"], "text": "changed"})
                else:
                    row["final_evidence"] = [chunks["b"]]
                with self.assertRaises(ValueError):
                    score_case(case, row, refs)

    def test_skipped_and_generation_records_are_not_valid_completed_searches(self):
        for mutation in ("skip", "generated", "flag", "first_text", "empty_status", "found_status"):
            with self.subTest(mutation=mutation):
                case, row, refs, _ = fixture()
                if mutation == "skip":
                    row["retrieval_status"] = "not_requested"
                elif mutation == "generated":
                    row["answer"] = "generated answer"
                elif mutation == "flag":
                    row["answer_generation"] = True
                elif mutation == "first_text":
                    row["first_text_ms"] = 20
                elif mutation == "empty_status":
                    row["retrieval_status"] = "empty"
                else:
                    row.update(candidates=[], final_evidence=[])
                with self.assertRaises(ValueError):
                    score_case(case, row, refs)


class ChunkReportTests(unittest.TestCase):
    def test_primary_and_t6_averages_never_mix_and_missing_types_are_visible(self):
        case, row, refs, chunks = fixture()
        t6 = negative(case)
        t6_empty = negative(case, has_background=False)
        t6_empty["id"] = "S01-T6-02"
        failed = {**copy.deepcopy(case), "id": "S02-T1-01", "scenario_id": "S02", "type": "T1"}
        missing = {**copy.deepcopy(case), "id": "S03-T5-01", "scenario_id": "S03", "type": "T5"}
        dataset, result = records([case, t6, t6_empty, failed, missing],
                                  [row, {**row, "case_id": t6["id"], "candidates": [chunks["d"]],
                                         "final_evidence": [chunks["d"]]},
                                   {**row, "case_id": t6_empty["id"], "candidates": [],
                                    "final_evidence": [], "retrieval_status": "empty"},
                                   {"case_id": failed["id"], "status": "timeout"}], refs)
        report = score_records(dataset, result)
        s = report["summary"]
        self.assertFalse(report["complete"])
        self.assertEqual((s["planned_cases"], s["completed_cases"], s["failed_cases"], s["missing_cases"]), (5, 3, 1, 1))
        self.assertEqual((s["primary_planned_cases"], s["t6_planned_cases"], s["t6_ndcg_planned_cases"], s["t6_no_background_cases"]), (3, 2, 1, 1))
        self.assertEqual(s["ndcg_at_10"]["n"], 1)
        self.assertEqual(s["t6_ndcg_at_10"]["n"], 1)
        self.assertEqual(s["t6_ndcg_at_10"]["mean"], 1)
        self.assertEqual(s["ndcg_at_10"]["case_ids"], [case["id"]])
        self.assertEqual(report["by_question_type"]["T6"]["ndcg_at_10"]["n"], 0)
        self.assertEqual(report["by_question_type"]["T5"]["missing_cases"], 1)
        self.assertEqual(report["by_scenario"]["S03"]["missing_case_ids"], [missing["id"]])

    def test_result_identity_generation_and_dataset_hash_are_checked(self):
        case, row, refs, _ = fixture()
        for mutation in ("duplicate", "foreign", "unexpected", "hash", "generation"):
            with self.subTest(mutation=mutation):
                dataset, result = records([case], [row], refs)
                if mutation == "duplicate":
                    result.append(copy.deepcopy(result[1]))
                elif mutation == "foreign":
                    result[1]["run_id"] = "other"
                elif mutation == "unexpected":
                    result[1]["case_id"] = "unknown"
                elif mutation == "hash":
                    result[0]["dataset_sha256"] = "old"
                else:
                    result[0]["answer_generation"] = True
                with self.assertRaises(ValueError):
                    score_records(dataset, result)


if __name__ == "__main__":
    unittest.main()
