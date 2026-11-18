"""Judgment coverage remains explicit when the runtime search scope changes."""

import copy
import tempfile
import unittest

from glance_core.rag.evaluation.cases import digest, judgment_scope, load_cases, load_corpus
from glance_core.rag.tests.test_evaluation_chunk_cases import (
    DATA, ROOM, chunk_fixture, write_cases, write_corpus,
)


def two_room_fixture(*, full_judgments=False):
    data, rows = chunk_fixture()
    row = {"chunk_id": "d", "parent_doc_id": "D", "text": "fact d", "title": "other work",
           "doc_type": "background", "metadata": {"record_ids": ["other-art"],
           "rooms": [{"gallery": "other gallery", "room": "other room"}]},
           "provenance": {"text_hash": digest("source d")}}
    rows.append(row)
    data["corpus_count"] = len(rows)
    data["references"]["d"] = {
        "chunk_id": "d", "parent_doc_id": "D", "title": row["title"], "doc_type": "background",
        "text_sha256": digest(row["text"]), "parent_text_sha256": row["provenance"]["text_hash"],
        **copy.deepcopy(row["metadata"]),
    }
    if full_judgments:
        data["judgment_policy"] = {"qrels_scope": "all_chunks_in_corpus"}
        case = data["cases"][0]
        case["qrels"]["d"] = 2
        case["gold_groups"][1]["alternatives"].append(["d"])
        case["evidence_annotations"].append({"chunk_id": "d", "quote": "fact d", "reason": "alternative fact"})
    return data, rows


class JudgmentScopeTests(unittest.TestCase):
    def test_existing_dataset_keeps_room_judgments_without_filling_outside_labels(self):
        loaded = load_cases(DATA)
        self.assertEqual(judgment_scope(loaded), "room")
        self.assertTrue(all(c["judgment_scope"] == "room" for c in loaded["cases"]))
        self.assertTrue(all(len(c["qrels"]) < len(loaded["references"]) for c in loaded["cases"]))

    def test_room_judgments_allow_other_room_references_without_inventing_zeros(self):
        data, rows = two_room_fixture()
        with tempfile.TemporaryDirectory() as folder:
            corpus = write_corpus(data, rows, folder)
            loaded = load_cases(write_cases(data, folder))
            self.assertEqual(len(load_corpus(corpus, loaded)), 4)
        self.assertNotIn("d", loaded["cases"][0]["qrels"])
        self.assertIn("d", loaded["references"])

    def test_corpus_judgments_can_label_other_room_direct_evidence(self):
        data, rows = two_room_fixture(full_judgments=True)
        data["input_policy"] = {"answer_generation": False, "intro_generation": False,
                                "retrieval_policy": "always", "search_scope": "configurable",
                                "history": "fixed_per_case_T5_only"}
        with tempfile.TemporaryDirectory() as folder:
            corpus = write_corpus(data, rows, folder)
            loaded = load_cases(write_cases(data, folder))
            self.assertEqual(len(load_corpus(corpus, loaded)), 4)
        case = loaded["cases"][0]
        self.assertEqual(case["judgment_scope"], "corpus")
        self.assertEqual(case["room"], ROOM)
        self.assertEqual(set(case["qrels"]), set(loaded["references"]))
        self.assertEqual(case["minimum_required_chunks"], 2)

    def test_full_corpus_judgments_do_not_require_changing_authored_input_scope(self):
        data, _ = two_room_fixture(full_judgments=True)
        data["input_policy"] = {"answer_generation": False, "intro_generation": False,
                                "retrieval_policy": "always", "search_scope": "gallery_and_room",
                                "history": "fixed_per_case_T5_only"}
        with tempfile.TemporaryDirectory() as folder:
            loaded = load_cases(write_cases(data, folder))
        self.assertEqual(loaded["cases"][0]["judgment_scope"], "corpus")

    def test_scope_declarations_remain_strict(self):
        mutations = {
            "unknown policy": lambda d: d.update(judgment_policy={"qrels_scope": "any"}),
            "wrong policy type": lambda d: d.update(judgment_policy=[]),
            "missing corpus judgment": lambda d: d.update(judgment_policy={"qrels_scope": "all_chunks_in_corpus"}),
            "foreign room judgment": lambda d: d["cases"][0]["qrels"].update(d=0),
            "missing room judgment": lambda d: d["cases"][0]["qrels"].pop("c"),
            "case overrides declaration": lambda d: d["cases"][0].update(judgment_scope="corpus"),
        }
        for label, mutation in mutations.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as folder:
                data, _ = two_room_fixture()
                mutation(data)
                with self.assertRaises(ValueError):
                    load_cases(write_cases(data, folder))


if __name__ == "__main__":
    unittest.main()
