"""Search-scope integrity and explicit unmeasured metrics for incomplete judgments."""

import copy
import unittest

from glance_core.rag.evaluation.cases import digest
from glance_core.rag.evaluation.metrics import judgment_coverage, score_case, score_records


ROOM = {"gallery": "gallery", "room": "room"}
OTHER = {"gallery": "gallery", "room": "other"}


def fixture():
    chunks = {key: {"chunk_id": key, "parent_doc_id": "doc-" + key, "text": "fact " + key}
              for key in ("a", "b", "x", "y")}
    refs = {key: {**row, "text_sha256": digest(row["text"]), "rooms": [ROOM if key in ("a", "b") else OTHER]}
            for key, row in chunks.items()}
    case = {"id": "S01-T1-01", "scenario_id": "S01", "type": "T1", "annotation_unit": "chunk",
            "room": ROOM, "qrels": {"a": 2, "b": 1},
            "gold_groups": [{"fact": "answer", "alternatives": [["a"]]}]}
    row = {"case_id": case["id"], "status": "completed", "retrieval_status": "found",
           "candidates": [chunks["a"]], "final_evidence": [chunks["a"]],
           "answer": None, "answer_generation": False, "first_text_ms": None, "elapsed_ms": 2}
    return case, row, refs, chunks


def records(cases, rows, refs, scope="corpus"):
    data = {"schema_version": "gta-retrieval-cases-v2", "sha256": "dataset", "corpus_sha256": "corpus",
            "cases": cases, "references": refs}
    manifest = {"type": "manifest", "run_id": "run", "dataset_sha256": "dataset", "corpus_sha256": "corpus",
                "answer_generation": False, "expected_case_ids": [c["id"] for c in cases],
                "search_scope": scope, "settings": {"search_scope": scope}}
    return data, [manifest, *[{**row, "type": "case", "run_id": "run", "search_scope": scope} for row in rows]]


class ScopeMetricsTests(unittest.TestCase):
    def test_corpus_records_valid_unjudged_hits_without_treating_them_as_zero(self):
        case, row, refs, chunks = fixture()
        row["candidates"] = [chunks["x"], chunks["a"]]
        metrics = score_case(case, row, refs, search_scope="corpus")
        self.assertFalse(metrics["judgment_complete"])
        self.assertEqual(metrics["exclusion"], "incomplete_judgments")
        self.assertEqual(metrics["search_scope_chunk_count"], 4)
        self.assertEqual(metrics["judged_scope_chunk_count"], 2)
        self.assertEqual(metrics["unjudged_scope_chunk_count"], 2)
        self.assertEqual(metrics["unjudged_returned_chunk_ids"], ["x"])
        self.assertEqual(metrics["evaluation_ranking"], ["x", "a"])
        for key in ("recall_at_5", "mrr_at_10", "ndcg_at_10", "all_evidence_hit_at_10",
                    "t6_ndcg_at_10", "final_evidence_complete"):
            self.assertIsNone(metrics[key])

    def test_corpus_scores_remain_na_even_if_every_returned_chunk_is_judged_or_search_empty(self):
        case, row, refs, _ = fixture()
        for empty in (False, True):
            if empty:
                row.update(candidates=[], final_evidence=[], retrieval_status="empty")
            metrics = score_case(case, row, refs, search_scope="corpus")
            self.assertEqual(metrics["unjudged_returned_chunk_ids"], [])
            self.assertEqual(metrics["exclusion"], "incomplete_judgments")
            self.assertIsNone(metrics["recall_at_5"])
            self.assertIsNone(metrics["all_evidence_hit_at_10"])

    def test_incomplete_t6_is_not_misreported_as_no_background_or_zero_score(self):
        case, row, refs, chunks = fixture()
        case.update(type="T6", gold_groups=[], qrels={"a": 0, "b": 1})
        row.update(candidates=[chunks["b"]], final_evidence=[chunks["b"]])
        metrics = score_case(case, row, refs, search_scope="corpus")
        self.assertIsNone(metrics["t6_ndcg_at_10"])
        self.assertEqual(metrics["t6_na_reason"], "incomplete_judgments")

    def test_unknown_t6_background_is_not_counted_as_confirmed_absence(self):
        case, row, refs, _ = fixture()
        case.update(type="T6", gold_groups=[], qrels={"a": 0, "b": 0})
        data, raw = records([case], [row], refs)
        summary = score_records(data, raw)["summary"]
        self.assertEqual(summary["t6_no_background_cases"], 0)
        self.assertEqual(summary["t6_judgment_incomplete_cases"], 1)
        self.assertEqual(summary["t6_ndcg_eligible_planned_cases"], 0)

    def test_full_corpus_labels_provide_a_common_denominator_for_both_search_scopes(self):
        case, row, refs, chunks = fixture()
        case["qrels"].update(x=2, y=0)
        case["gold_groups"][0]["alternatives"].append(["x"])
        room = score_case(case, row, refs, search_scope="room")
        self.assertTrue(room["judgment_complete"])
        self.assertEqual(room["recall_at_5"], .5)
        self.assertEqual(room["all_evidence_hit_at_10"], 1)
        row.update(candidates=[chunks["a"], chunks["x"]], final_evidence=[chunks["a"], chunks["x"]])
        corpus = score_case(case, row, refs, search_scope="corpus")
        self.assertTrue(corpus["judgment_complete"])
        self.assertEqual(corpus["recall_at_5"], 1)
        self.assertEqual(corpus["unjudged_returned_chunk_ids"], [])

    def test_room_integrity_is_enforced_even_when_outside_chunks_are_labeled(self):
        case, row, refs, chunks = fixture()
        case["qrels"].update(x=0, y=0)
        row["candidates"] = [chunks["x"], chunks["a"]]
        with self.assertRaisesRegex(ValueError, "outside the search scope"):
            score_case(case, row, refs, search_scope="room")

    def test_unjudged_does_not_hide_corpus_corruption(self):
        for mutation in ("unknown", "parent", "text", "final_only"):
            with self.subTest(mutation=mutation):
                case, row, refs, chunks = fixture()
                row["candidates"] = [chunks["x"], chunks["a"]]
                if mutation == "unknown":
                    del refs["x"]
                elif mutation == "parent":
                    row["candidates"][0] = {**chunks["x"], "parent_doc_id": "wrong"}
                elif mutation == "text":
                    row["candidates"][0] = {**chunks["x"], "text": "changed"}
                else:
                    row["final_evidence"] = [chunks["y"]]
                with self.assertRaises(ValueError):
                    score_case(case, row, refs, search_scope="corpus")

    def test_missing_judgments_are_reported_separately_from_execution_failure_and_missing_rows(self):
        case, row, refs, chunks = fixture()
        negative = {**copy.deepcopy(case), "id": "S01-T6-01", "type": "T6", "gold_groups": [],
                    "qrels": {"a": 0, "b": 1}}
        failed = {**copy.deepcopy(case), "id": "S02-T1-01", "scenario_id": "S02"}
        missing = {**copy.deepcopy(case), "id": "S03-T1-01", "scenario_id": "S03"}
        data, raw = records([case, negative, failed, missing],
                            [row, {**row, "case_id": negative["id"], "candidates": [chunks["x"]],
                                   "final_evidence": [chunks["x"]]},
                             {"case_id": failed["id"], "status": "timeout"}], refs)
        report = score_records(data, raw)
        summary = report["summary"]
        self.assertEqual(report["search_scope"], "corpus")
        self.assertEqual((summary["completed_cases"], summary["failed_cases"], summary["missing_cases"]), (2, 1, 1))
        self.assertEqual(summary["judgment_incomplete_planned_cases"], 4)
        self.assertFalse(summary["judgments_complete"])
        self.assertEqual(summary["unscored_judgment_cases"], 2)
        self.assertEqual(summary["scoring_exclusions"], {"incomplete_judgments": 2})
        self.assertEqual(summary["exclusions"], {"timeout": 1})
        self.assertEqual(summary["unjudged_returned_cases"], 1)
        self.assertEqual(summary["unjudged_returned_occurrences"], 1)
        self.assertEqual(summary["recall_at_5"]["n"], 0)
        self.assertEqual(summary["t6_ndcg_at_10"]["n"], 0)
        self.assertIsNone(report["cases"][0]["metrics"]["final_evidence_complete"])
        self.assertIsNone(report["cases"][2]["metrics"]["unjudged_returned_chunk_ids"])

    def test_original_room_results_default_to_room_and_keep_scores(self):
        case, row, refs, _ = fixture()
        data, raw = records([case], [row], refs, scope="room")
        del raw[0]["search_scope"]
        del raw[0]["settings"]
        del raw[1]["search_scope"]
        report = score_records(data, raw)
        self.assertEqual(report["search_scope"], "room")
        self.assertEqual(report["summary"]["recall_at_5"]["mean"], 1)
        self.assertEqual(report["summary"]["unscored_judgment_cases"], 0)

    def test_scope_metadata_must_agree(self):
        case, row, refs, _ = fixture()
        for mutation in ("invalid", "contradictory", "row"):
            with self.subTest(mutation=mutation):
                data, raw = records([case], [row], refs)
                if mutation == "invalid":
                    raw[0]["search_scope"] = "all"
                elif mutation == "contradictory":
                    raw[0]["settings"]["search_scope"] = "room"
                else:
                    raw[1]["search_scope"] = "room"
                with self.assertRaises(ValueError):
                    score_records(data, raw)

    def test_coverage_without_results_does_not_mutate_labels(self):
        case, _, refs, _ = fixture()
        original = copy.deepcopy(case)
        coverage = judgment_coverage(case, refs, "corpus")
        self.assertEqual(coverage["unjudged_scope_chunk_count"], 2)
        self.assertEqual(case, original)


if __name__ == "__main__":
    unittest.main()
