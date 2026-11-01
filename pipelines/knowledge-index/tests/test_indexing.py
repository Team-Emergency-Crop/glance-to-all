"""실제 Qdrant·임베딩 API 없이 입력 결합, Collection 보호, 재실행과 적재 검증을 검사합니다."""

import importlib.util
import io
import json
import math
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "rag-indexing.py"
SPEC = importlib.util.spec_from_file_location("rag_indexing", SCRIPT)
indexing = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = indexing
SPEC.loader.exec_module(indexing)


class FakeStore:
    """Cosine 정규화와 결정적 ID upsert를 재현하며 특정 배치에서 실패할 수 있습니다."""

    def __init__(self):
        self.config = None
        self.schema = {}
        self.points = {}
        self.calls = 0
        self.fail_at = None

    def info(self, name):
        if self.config is None:
            return None
        return {
            "config": deepcopy(self.config),
            "payload_schema": deepcopy(self.schema),
        }

    def create(self, name, contract):
        self.config = {
            "params": {
                "vectors": {"size": contract["dimensions"], "distance": "Cosine"}
            },
            "metadata": {"glance_index": deepcopy(contract)},
        }

    def scroll_ids(self, name, offset):
        # 페이지마다 ID 하나만 반환하여 실제 pagination 처리도 검사합니다.
        ids = sorted(self.points)
        start = 0 if offset is None else ids.index(offset)
        return ids[start : start + 1], ids[start + 1] if start + 1 < len(ids) else None

    def create_index(self, name, field):
        self.schema[field] = {"data_type": "keyword"}

    def upsert(self, name, points):
        self.calls += 1
        if self.calls == self.fail_at:
            raise RuntimeError("테스트용 연결 실패")
        for point in points:
            stored = deepcopy(point)
            norm = math.hypot(*stored["vector"])
            stored["vector"] = [v / norm for v in stored["vector"]]
            self.points[point["id"]] = stored

    def retrieve(self, name, ids):
        # 순서가 달라도 UUID로 검증할 수 있어야 합니다.
        return [deepcopy(self.points[i]) for i in reversed(ids) if i in self.points]

    def count(self, name):
        return len(self.points)


class IndexingTests(unittest.TestCase):
    """입력과 서버 상태의 조합이 비용·데이터 손실로 이어지지 않는지 검사합니다."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.chunks = []
        self.embeddings = []
        for i, text in enumerate(("첫 설명", "다음 설명", "첫 설명")):
            cid = f"chunk:{i}"
            digest = indexing.sha256(text)
            self.chunks.append(
                {
                    "schema_version": "gta-chunk-v1",
                    "chunk_id": cid,
                    "parent_doc_id": f"exhibit:{i}",
                    "doc_type": "exhibit",
                    "title": "작품",
                    "text": text,
                    "embedding_text": text,
                    "text_hash": digest,
                    "embedding_text_hash": digest,
                    "metadata": {"record_ids": [str(i)], "e2e_selected": None},
                    "provenance": {
                        "preprocessing_status": "completed",
                        "indexable": True,
                        "quality_flags": ["map_scope_review"],
                        "text_hash": "parent-hash",
                    },
                }
            )
            self.embeddings.append(
                {
                    "schema_version": "gta-embedding-v1",
                    "embedding_version": "rag-embedding-v1",
                    "chunk_id": cid,
                    "embedding_text_hash": digest,
                    "embedding_model": "text-embedding-3-small",
                    "embedding_model_version": None,
                    "dimensions": 3,
                    "embedding": [3.0, 4.0, 0.0],
                }
            )
        with patch.object(indexing, "run", return_value=0) as run:
            indexing.main([])
        self.args = run.call_args.args[0]
        self.args.chunks = self.root / "chunks.jsonl"
        self.args.embeddings = self.root / "embeddings.jsonl"
        self.args.embedding_report = self.root / "embedding-report.json"
        self.args.report = self.root / "indexing-report.json"
        self.args.no_progress = True
        self.write_input()
        self.store = FakeStore()

    def write_input(self):
        """해시를 포함하는 완료 보고서를 실제 산출물과 같은 경계로 구성합니다."""
        for path, rows in (
            (self.args.chunks, self.chunks),
            (self.args.embeddings, self.embeddings),
        ):
            path.write_text(
                "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
            )
        report = {
            "status": "completed",
            "output_published": True,
            "errors": [],
            "embedding_version": "rag-embedding-v1",
            "input": {"sha256": indexing.sha256(self.args.chunks.read_bytes())},
            "output": {"sha256": indexing.sha256(self.args.embeddings.read_bytes())},
            "settings": {
                "provider": "openai",
                "embedding_model": "text-embedding-3-small",
                "embedding_model_version": None,
                "dimensions": 3,
            },
            "summary": {
                "input_chunks": len(self.chunks),
                "ready_chunks": len(self.chunks),
                "failed_chunks": 0,
                "pending_chunks": 0,
            },
        }
        self.args.embedding_report.write_text(json.dumps(report), encoding="utf-8")

    def prepare(self):
        return indexing.prepare_points(
            self.args.chunks.read_bytes(),
            self.args.embeddings.read_bytes(),
            self.args.embedding_report.read_bytes(),
            progress=False,
        )

    def execute(self):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return indexing.run(self.args, store=self.store)

    def report(self):
        return json.loads(self.args.report.read_text(encoding="utf-8"))

    def test_join_by_id_preserves_duplicate_text_and_all_payload_fields(self):
        self.embeddings.reverse()
        self.write_input()
        points, _ = self.prepare()
        self.assertEqual(len(points), 3)
        self.assertNotEqual(points[0]["id"], points[2]["id"])
        self.assertEqual(points[0]["id"], indexing.point_id(self.chunks[0]["chunk_id"]))
        for chunk, point in zip(self.chunks, points, strict=True):
            for field, value in chunk.items():
                self.assertEqual(point["payload"][field], value)
            self.assertNotIn("artwork_id", point["payload"])

    def test_complete_run_and_repeat_keep_same_point_count(self):
        before = self.args.chunks.read_bytes(), self.args.embeddings.read_bytes()
        self.assertEqual(self.execute(), 0)
        self.assertEqual(self.report()["verified_points"], 3)
        self.assertEqual(set(self.store.schema), set(indexing.PAYLOAD_INDEXES))
        self.args.overwrite = True
        self.assertEqual(self.execute(), 0)
        self.assertEqual(self.report()["collection"]["existing_points"], 3)
        self.assertEqual(len(self.store.points), 3)
        self.assertEqual(
            before, (self.args.chunks.read_bytes(), self.args.embeddings.read_bytes())
        )

    def test_batch_failure_can_be_repeated_without_duplicate_points(self):
        self.args.batch_size = 1
        self.store.fail_at = 2
        self.assertEqual(self.execute(), 2)
        self.assertEqual(self.report()["verified_points"], 1)
        self.assertEqual(len(self.store.points), 1)
        self.assertEqual(self.report()["errors"][0]["phase"], "upsert")
        self.args.overwrite = True
        self.store.fail_at = None
        self.assertEqual(self.execute(), 0)
        self.assertEqual(len(self.store.points), 3)

    def test_wrong_file_hash_fails_before_collection_creation(self):
        self.args.chunks.write_text(
            self.args.chunks.read_text(encoding="utf-8") + "\n", encoding="utf-8"
        )
        self.assertEqual(self.execute(), 2)
        self.assertIsNone(self.store.config)
        self.assertEqual(self.store.calls, 0)

    def test_missing_duplicate_and_invalid_vectors_are_rejected(self):
        original = deepcopy(self.embeddings)
        variants = [original[:-1], original + [original[0]]]
        for vector in ([0, 0, 0], [True, 1, 1], [1, 2], [10**400, 1, 1]):
            rows = deepcopy(original)
            rows[0]["embedding"] = vector
            variants.append(rows)
        for rows in variants:
            with self.subTest(rows=rows):
                self.embeddings = rows
                self.write_input()
                with self.assertRaises(ValueError):
                    self.prepare()

    def test_incompatible_collection_is_rejected_without_upsert(self):
        _, contract = self.prepare()
        self.store.create(self.args.collection, contract)
        self.store.config["params"]["vectors"]["distance"] = "Dot"
        self.assertEqual(self.execute(), 2)
        self.assertEqual(self.store.calls, 0)
        self.assertEqual(self.store.config["params"]["vectors"]["distance"], "Dot")

    def test_model_metadata_mismatch_is_rejected(self):
        _, contract = self.prepare()
        self.store.create(self.args.collection, contract)
        self.store.config["metadata"]["glance_index"]["embedding_model"] = "other-model"
        self.assertEqual(self.execute(), 2)
        self.assertEqual(self.store.calls, 0)

    def test_stale_point_is_not_deleted_or_mixed(self):
        _, contract = self.prepare()
        self.store.create(self.args.collection, contract)
        self.store.points["old-id"] = {"id": "old-id"}
        self.assertEqual(self.execute(), 2)
        self.assertIn("old-id", self.store.points)
        self.assertEqual(self.store.calls, 0)

    def test_verification_accepts_normalization_but_detects_wrong_content(self):
        points, _ = self.prepare()
        self.store.upsert(self.args.collection, points)
        rows = self.store.retrieve(self.args.collection, [p["id"] for p in points])
        indexing.verify_points(points, rows, 3)
        for field, value in (("vector", [0.0, 0.0, 1.0]), ("payload", {})):
            wrong = deepcopy(rows)
            wrong[0][field] = value
            with self.assertRaises(ValueError):
                indexing.verify_points(points, wrong, 3)

    def test_dry_run_never_connects_or_writes(self):
        self.args.dry_run = True
        with (
            patch.object(indexing, "QdrantStore") as factory,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(indexing.run(self.args), 0)
        factory.assert_not_called()
        self.assertFalse(self.args.report.exists())

    def test_report_cannot_overwrite_input(self):
        self.args.report = self.args.embedding_report
        self.args.overwrite = True
        with self.assertRaises(ValueError):
            self.execute()


if __name__ == "__main__":
    unittest.main()
