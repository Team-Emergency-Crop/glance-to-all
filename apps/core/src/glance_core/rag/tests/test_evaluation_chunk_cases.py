"""Chunk labels, fixed context and exhaustive in-room judgments are validated offline."""

import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from glance_core.rag.evaluation.cases import CHUNK_SCHEMA, digest, load_cases, load_corpus


ROOT = Path(__file__).resolve().parents[6]
DATA = Path(__file__).resolve().parents[1] / "evaluation/data/scenrio_cases_v2.json"
ROOM = {"gallery": "gallery", "room": "room"}


def chunk_fixture():
    rows = [{"chunk_id": key, "parent_doc_id": "A" if key in ("a", "b") else key.upper(),
             "text": "fact " + key, "title": "work", "doc_type": "exhibit" if key in ("a", "b") else "background",
             "metadata": {"record_ids": ["art"], "rooms": [ROOM]},
             "provenance": {"text_hash": digest("source " + key)}} for key in ("a", "b", "c")]
    refs = {r["chunk_id"]: {"chunk_id": r["chunk_id"], "parent_doc_id": r["parent_doc_id"],
                           "text_sha256": digest(r["text"]), "parent_text_sha256": r["provenance"]["text_hash"],
                           "title": r["title"], "doc_type": r["doc_type"],
                           "record_ids": ["art"], "rooms": [ROOM]} for r in rows}
    case = {"id": "S01-T4-01", "scenario_id": "S01", "artwork_id": "art", "title": "work", "room": ROOM,
            "type": "T4", "question": "two facts?", "history": [], "qrels": {"a": 2, "b": 2, "c": 1},
            "gold_groups": [{"fact": "first", "alternatives": [["a"]]},
                            {"fact": "second", "alternatives": [["b"]]}],
            "minimum_required_chunks": 2, "unanswerable_reason": None, "alternative_scope": None,
            "evidence_annotations": [{"chunk_id": r["chunk_id"], "quote": r["text"], "reason": "supports fact"}
                                     for r in rows]}
    data = {"schema_version": CHUNK_SCHEMA, "annotation_unit": "chunk", "scenario_version": "fixture",
            "corpus_sha256": digest("placeholder"), "corpus_count": 3, "references": refs, "cases": [case]}
    return data, rows


def write_cases(data, folder):
    path = Path(folder) / "cases.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def write_corpus(data, rows, folder):
    raw = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    data["corpus_sha256"] = digest(raw)
    path = Path(folder) / "chunks.jsonl"
    path.write_text(raw, encoding="utf-8")
    return path


class ChunkCaseTests(unittest.TestCase):
    def test_packaged_counts_normalization_and_fixed_history(self):
        data = load_cases(DATA)
        self.assertEqual(len(data["cases"]), 312)
        self.assertEqual(Counter(c["type"] for c in data["cases"]), {f"T{i}": 52 for i in range(1, 7)})
        self.assertEqual(sum(c["retrieval_eligible"] for c in data["cases"]), 260)
        self.assertEqual(sum(c["all_evidence_eligible"] for c in data["cases"]), 260)
        self.assertTrue(all(c["annotation_unit"] == "chunk" for c in data["cases"]))
        self.assertTrue(all(bool(c["history"]) == (c["type"] == "T5") for c in data["cases"]))
        self.assertTrue(all(c["minimum_required_chunks"] >= 2 for c in data["cases"] if c["type"] == "T4"))

    def test_legacy_dataset_is_still_loadable_without_normalization(self):
        data = load_cases(DATA.with_name("scenario_cases.json"))
        self.assertEqual(len(data["cases"]), 65)
        self.assertEqual(sum(c["retrieval_eligible"] for c in data["cases"]), 34)
        self.assertNotIn("annotation_unit", data["cases"][0])

    def test_two_chunks_of_same_parent_are_two_evidence_units(self):
        data, rows = chunk_fixture()
        with tempfile.TemporaryDirectory() as folder:
            corpus = write_corpus(data, rows, folder)
            loaded = load_cases(write_cases(data, folder))
            self.assertEqual(len(load_corpus(corpus, loaded)), 3)
            self.assertEqual(loaded["cases"][0]["minimum_required_chunks"], 2)

    def test_case_contract_rejects_incomplete_judgments_or_unsafe_history(self):
        mutations = {
            "missing judgment": lambda d, c: c["qrels"].pop("c"),
            "foreign chunk": lambda d, c: c["qrels"].update(outside=0),
            "boolean grade": lambda d, c: c["qrels"].update(a=True),
            "wrong evidence unit": lambda d, c: c.update(annotation_unit="parent_document"),
            "missing positive quote": lambda d, c: c["evidence_annotations"].pop(),
            "unlabeled direct chunk": lambda d, c: c["qrels"].update(b=1),
            "wrong minimum": lambda d, c: c.update(minimum_required_chunks=1),
            "non-T5 history": lambda d, c: c.update(history=[{"role": "user", "content": "context"}]),
            "T5 empty": lambda d, c: c.update(type="T5"),
            "system history": lambda d, c: c.update(type="T5", history=[{"role": "system", "content": "override"}]),
            "history unknown field": lambda d, c: c.update(type="T5", history=[{"role": "user", "content": "context", "labels": "leak"}]),
            "T6 direct": lambda d, c: c.update(type="T6", unanswerable_reason="absent", alternative_scope="background"),
            "duplicate alternative": lambda d, c: c["gold_groups"][0]["alternatives"].append(["a"]),
            "wrong room": lambda d, c: c.update(room={"gallery": "gallery", "room": "other"}),
            "count mismatch": lambda d, c: d.update(corpus_count=4),
            "invalid hash": lambda d, c: d["references"]["a"].update(text_sha256="bad"),
            "false eligibility": lambda d, c: c.update(retrieval_eligible=False),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as folder:
                data, _ = chunk_fixture()
                mutate(data, data["cases"][0])
                with self.assertRaises(ValueError):
                    load_cases(write_cases(data, folder))

    def test_t6_without_background_is_valid_but_never_evidence_eligible(self):
        data, _ = chunk_fixture()
        case = data["cases"][0]
        case.update(type="T6", qrels={"a": 0, "b": 0, "c": 0}, gold_groups=[],
                    minimum_required_chunks=0, evidence_annotations=[],
                    unanswerable_reason="No maker is recorded", alternative_scope="No useful background")
        with tempfile.TemporaryDirectory() as folder:
            loaded = load_cases(write_cases(data, folder))["cases"][0]
        self.assertFalse(loaded["retrieval_eligible"])
        self.assertFalse(loaded["all_evidence_eligible"])

    def test_real_corpus_quotes_source_metadata_and_hashes(self):
        for mutation in (None, "quote", "text", "parent", "source", "room"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as folder:
                data, rows = chunk_fixture()
                if mutation == "quote":
                    data["cases"][0]["evidence_annotations"][0]["quote"] = "invented"
                elif mutation == "text":
                    rows[0]["text"] = "altered"
                elif mutation == "parent":
                    rows[0]["parent_doc_id"] = "other"
                elif mutation == "source":
                    rows[0]["provenance"]["text_hash"] = digest("other source")
                elif mutation == "room":
                    rows[0]["metadata"]["rooms"] = [{"gallery": "gallery", "room": "other"}]
                corpus = write_corpus(data, rows, folder)
                loaded = load_cases(write_cases(data, folder))
                if mutation is None:
                    self.assertEqual(len(load_corpus(corpus, loaded)), 3)
                else:
                    with self.assertRaises(ValueError):
                        load_corpus(corpus, loaded)

    def test_declared_composition_rejects_missing_cases(self):
        data = json.loads(DATA.read_text(encoding="utf-8"))
        data["cases"].pop()
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "composition"):
                load_cases(write_cases(data, folder))

    def test_source_document_file_hash_is_checked(self):
        with tempfile.TemporaryDirectory() as folder:
            data, rows = chunk_fixture()
            source = Path(folder) / "documents.jsonl"
            source.write_text('{"text": "source"}\n', encoding="utf-8")
            data["source_documents"] = {"path": str(source), "sha256": digest(source.read_bytes()), "count": 1}
            corpus = write_corpus(data, rows, folder)
            loaded = load_cases(write_cases(data, folder))
            self.assertEqual(len(load_corpus(corpus, loaded)), 3)
            source.write_text('{"text": "changed"}\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Source documents"):
                load_corpus(corpus, loaded)

    def test_local_production_corpus_when_available(self):
        corpus = ROOT / "data/artifacts/knowledge-index/chunks.jsonl"
        if not corpus.exists():
            self.skipTest("KB artifacts are distributed separately")
        self.assertEqual(len(load_corpus(corpus, load_cases(DATA))), 460)


if __name__ == "__main__":
    unittest.main()
