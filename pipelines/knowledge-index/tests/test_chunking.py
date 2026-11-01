"""외부 모델·API 없이 문서 경계, 본문 보존, 토큰 예산과 실패 처리를 검사합니다."""

import argparse
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from itertools import pairwise
from pathlib import Path
from unittest.mock import patch

from test_preprocessing import document

# dataclass의 모듈 정보를 등록하고 CLI main을 호출하지 않은 채 함수만 가져옵니다.
SCRIPT = Path(__file__).resolve().parents[1] / "rag-chunking.py"
SPEC = importlib.util.spec_from_file_location("rag_chunking", SCRIPT)
chunking = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = chunking
SPEC.loader.exec_module(chunking)


class CharacterCounter:
    """분할 불변식 검사용 대역입니다. 실제 서비스 토큰 수의 대용으로 사용하지 않습니다."""

    def __init__(self):
        self.identity = {"backend": "test-counter", "version": "1"}

    def count(self, text):
        return len(text)


def processed(text="짧은 설명입니다.", **kwargs):
    """원본 fixture를 청킹 대상 상태로 만들며 실제 KB 파일을 읽지 않습니다."""
    doc = document(text, **kwargs)
    doc["title"] = "제목"
    doc["provenance"].update(
        preprocessing_status="completed", preprocess_version="test-v1", indexable=True
    )
    return doc


def settings(**kwargs):
    """작은 예산으로 여러 청크가 생기도록 테스트 전용 모델 설정을 반환합니다."""
    values = {
        "embedding_model": chunking.EMBEDDING_MODEL,
        "model_max_tokens": 80,
        "target_tokens": 48,
        "max_tokens": 64,
        "overlap_tokens": 8,
    }
    return chunking.ChunkSettings(**(values | kwargs))


class ChunkingTests(unittest.TestCase):
    """토큰 decode나 임의 정정 없이 원문을 빠짐없이 분할하는지 검증합니다."""

    def assert_coverage(self, doc, chunks, config, counter):
        """겹치는 앞부분을 제외하고 합쳤을 때 원문과 정확히 같은지 독립적으로 확인합니다."""
        covered = 0
        rebuilt = []
        previous_start = -1
        for index, chunk in enumerate(chunks):
            start, end = chunk["start_char"], chunk["end_char"]
            self.assertGreater(start, previous_start)
            self.assertLessEqual(start, covered)
            self.assertGreater(end, covered)
            self.assertEqual(chunk["text"], doc["text"][start:end])
            self.assertEqual(chunk["chunk_index"], index)
            self.assertLessEqual(
                counter.count(chunk["embedding_text"]),
                config.max_tokens,
            )
            self.assertLessEqual(
                counter.count(doc["text"][start:covered]),
                config.overlap_tokens,
            )
            rebuilt.append(chunk["text"][covered - start :])
            previous_start, covered = start, end
        self.assertEqual("".join(rebuilt), doc["text"])
        self.assertEqual(covered, len(doc["text"]))

    def test_short_document_is_one_chunk_and_parent_is_unchanged(self):
        doc = processed("龍首를 捉手달고, 下三脚을 달았음.")
        doc["provenance"]["context_refs"] = [
            {"doc_id": "earlier-document", "field": "title"}
        ]
        before = deepcopy(doc)
        chunks, _ = chunking.chunk_document(doc, CharacterCounter(), settings())
        self.assertEqual(len(chunks), 1)
        self.assertEqual(doc, before)
        self.assertEqual(chunks[0]["text"], doc["text"])
        self.assertEqual(chunks[0]["metadata"], doc["metadata"])
        self.assertEqual(
            chunks[0]["provenance"]["text_hash"], doc["provenance"]["text_hash"]
        )
        self.assertIn(
            {"doc_id": doc["doc_id"], "field": "title"},
            chunks[0]["provenance"]["context_refs"],
        )
        self.assertIn(
            before["provenance"]["context_refs"][0],
            chunks[0]["provenance"]["context_refs"],
        )

    def test_paragraph_boundary_and_long_unbroken_unicode_preserve_all_text(self):
        text = "가" * 18 + "\n\n" + "나" * 18 + "\n\n" + "한字🙂" * 60
        doc, counter, config = processed(text), CharacterCounter(), settings()
        chunks, _ = chunking.chunk_document(doc, counter, config)
        self.assertEqual(chunks[0]["end_char"], 20)
        self.assertGreater(len(chunks), 1)
        self.assert_coverage(doc, chunks, config, counter)
        self.assertNotEqual(
            chunks[0]["text_hash"], chunks[0]["provenance"]["text_hash"]
        )

    def test_overlap_never_prevents_progress_and_zero_overlap_is_contiguous(self):
        doc, counter = processed("한字🙂" * 70), CharacterCounter()
        for overlap in (0, 47):
            config = settings(overlap_tokens=overlap)
            chunks, _ = chunking.chunk_document(doc, counter, config)
            self.assertLessEqual(len(chunks), len(doc["text"]))
            self.assert_coverage(doc, chunks, config, counter)
            if overlap == 0:
                self.assertTrue(
                    all(
                        left["end_char"] == right["start_char"]
                        for left, right in pairwise(chunks)
                    )
                )

    def test_prefix_and_optional_context_share_the_budget(self):
        doc, counter = processed("본문입니다. " * 30), CharacterCounter()
        doc["metadata"]["attributes"] = {
            "국적/시대": "시대" * 100,
            "재질": "재질" * 100,
        }
        config = settings(document_prefix="passage: ")
        chunks, omitted = chunking.chunk_document(doc, counter, config)
        self.assertIn("metadata.attributes.재질", omitted)
        self.assertIn("metadata.attributes.국적/시대", omitted)
        self.assertTrue(
            all(
                chunk["embedding_text"].startswith("passage: 전시품:")
                for chunk in chunks
            )
        )
        self.assert_coverage(doc, chunks, config, counter)

    def test_oversized_required_title_fails_without_truncating_it(self):
        doc = processed()
        doc["title"] = "매우 긴 제목" * 100
        before = deepcopy(doc)
        with self.assertRaisesRegex(ValueError, "필수 제목"):
            chunking.chunk_document(doc, CharacterCounter(), settings())
        self.assertEqual(doc, before)

    def test_ids_are_deterministic_and_independent_of_e2e_selection(self):
        doc, counter, config = (
            processed("반복 설명. " * 40),
            CharacterCounter(),
            settings(),
        )
        first, _ = chunking.chunk_document(doc, counter, config)
        again, _ = chunking.chunk_document(doc, counter, config)
        self.assertEqual(first, again)
        self.assertEqual(len({chunk["chunk_id"] for chunk in first}), len(first))
        doc["metadata"].update(
            e2e_selection_status="configured",
            is_e2e_exhibit=True,
            e2e_record_ids=["759_9256"],
        )
        changed, _ = chunking.chunk_document(doc, counter, config)
        self.assertEqual(
            [c["chunk_id"] for c in first], [c["chunk_id"] for c in changed]
        )
        changed_prefix, _ = chunking.chunk_document(
            doc, counter, settings(document_prefix="passage: ")
        )
        self.assertNotEqual(first[0]["chunk_id"], changed_prefix[0]["chunk_id"])

    def test_background_uses_qualifier_without_exhibit_attributes(self):
        doc = processed("고려의 왕에 관한 설명입니다.", background=True)
        doc["title"], doc["metadata"]["qualifier"] = "문종", "고려"
        chunks, _ = chunking.chunk_document(doc, CharacterCounter(), settings())
        self.assertIn("주제: 문종 (고려)", chunks[0]["embedding_text"])
        self.assertNotIn("record_ids", chunks[0]["embedding_text"])
        self.assertNotIn("E2E", chunks[0]["embedding_text"])

    def test_input_skips_held_empty_documents_and_accepts_advisory_flags(self):
        eligible, held, pending = processed(), processed(""), document()
        held["doc_id"] = "exhibit:759_9256:collection_description"
        held["provenance"].update(
            indexable=False, quality_flags=["empty_after_cleaning"]
        )
        pending["doc_id"] = "exhibit:other:description"
        pending["metadata"]["record_ids"] = ["other"]
        eligible["provenance"]["quality_flags"] = ["map_volume_review"]
        data = "\n".join(json.dumps(doc) for doc in (eligible, held, pending)).encode()
        records, errors = chunking.read_documents(data, progress=False)
        self.assertEqual(errors, [])
        self.assertEqual(
            [chunking.is_eligible(doc) for _, doc in records], [True, False, False]
        )
        for state, flag in (("pending", True), ("completed", None)):
            bad = deepcopy(held)
            bad["provenance"].update(preprocessing_status=state, indexable=flag)
            with self.assertRaises(ValueError):
                chunking.validate_input(bad)

    def test_hash_errors_and_duplicate_ids_are_not_silently_skipped(self):
        doc = processed()
        bad = deepcopy(doc)
        bad["text"] += "검토되지 않은 변경"
        _, errors = chunking.read_documents(
            "\n".join(json.dumps(d) for d in (doc, doc, bad)).encode(), progress=False
        )
        self.assertEqual([e["line"] for e in errors], [2, 3])

    def test_tiktoken_counts_plain_text_without_added_special_tokens(self):
        # 테스트용 바이트 인코딩을 주입해 다운로드 없이 실제 tiktoken 처리 경로를 확인합니다.
        import tiktoken

        encoding = tiktoken.Encoding(
            name="test-local-bytes",
            pat_str=r"[\s\S]",
            mergeable_ranks={bytes([value]): value for value in range(256)},
            special_tokens={"<|endoftext|>": 256},
        )
        with patch("tiktoken.get_encoding", return_value=encoding) as get_encoding:
            counter = chunking.TiktokenCounter()
        get_encoding.assert_called_once_with("cl100k_base")
        for text in ("", "한字🙂", "<|endoftext|>"):
            self.assertEqual(counter.count(text), len(text.encode("utf-8")))
        self.assertEqual(counter.identity["backend"], "tiktoken")
        self.assertEqual(counter.identity["backend_version"], tiktoken.__version__)
        self.assertEqual(counter.identity["encoding_name"], "test-local-bytes")
        with (
            patch.object(
                encoding, "encode_ordinary", side_effect=RuntimeError("broken encoder")
            ),
            self.assertRaisesRegex(ValueError, "토큰화"),
        ):
            counter.count("본문")

    def test_model_defaults_and_encoding_load_failures_are_explicit(self):
        config = chunking.ChunkSettings()
        config.validate()
        self.assertEqual(config.embedding_model, "text-embedding-3-small")
        self.assertEqual(config.model_max_tokens, 8192)
        self.assertEqual(
            (config.target_tokens, config.max_tokens, config.overlap_tokens),
            (384, 512, 64),
        )
        with patch.object(chunking, "run", return_value=0) as run:
            self.assertEqual(chunking.main([]), 0)
        args = run.call_args.args[0]
        self.assertEqual(args.embedding_model, "text-embedding-3-small")
        self.assertEqual(args.model_max_tokens, 8192)
        self.assertFalse(hasattr(args, "tokenizer_json"))
        for values in (
            {"embedding_model": "another-model"},
            {"model_max_tokens": 8193},
        ):
            with self.assertRaises(ValueError):
                settings(**values).validate()
        with (
            patch("tiktoken.get_encoding", side_effect=RuntimeError("missing cache")),
            self.assertRaisesRegex(ValueError, "cl100k_base"),
        ):
            chunking.TiktokenCounter()

    def test_document_failure_does_not_publish_partial_chunks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good, bad = (
                processed(),
                processed(doc_id="exhibit:759_9256:collection_description"),
            )
            bad["title"] = "제목" * 100
            source = root / "documents.jsonl"
            source.write_text(
                "\n".join(json.dumps(d) for d in (good, bad)), encoding="utf-8"
            )
            args = self.arguments(root, source)
            before = source.read_bytes()
            with redirect_stderr(io.StringIO()):
                self.assertEqual(chunking.run(args, counter=CharacterCounter()), 2)
            self.assertFalse(args.output.exists())
            self.assertEqual(source.read_bytes(), before)
            report = json.loads(args.report.read_text(encoding="utf-8"))
            self.assertEqual(
                [d["status"] for d in report["documents"]], ["chunked", "failed"]
            )

    def test_success_separates_documents_and_preserves_skip_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = (
                processed(),
                processed(doc_id="exhibit:759_9256:collection_description"),
            )
            held = processed("", background=True)
            held["provenance"].update(
                indexable=False, quality_flags=["empty_after_cleaning"]
            )
            source = root / "documents.jsonl"
            source.write_text(
                "\n".join(json.dumps(d) for d in (first, second, held)),
                encoding="utf-8",
            )
            args = self.arguments(root, source)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(chunking.run(args, counter=CharacterCounter()), 0)
            chunks = [
                json.loads(line)
                for line in args.output.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(
                [c["parent_doc_id"] for c in chunks],
                [first["doc_id"], second["doc_id"]],
            )
            self.assertNotEqual(chunks[0]["chunk_id"], chunks[1]["chunk_id"])
            report = json.loads(args.report.read_text(encoding="utf-8"))
            self.assertEqual(
                report["summary"],
                {
                    "input_documents": 3,
                    "chunked_documents": 2,
                    "skipped_documents": 1,
                    "chunks": 2,
                },
            )
            with self.assertRaises(ValueError):
                chunking.run(args, counter=CharacterCounter())

    def arguments(self, root, source):
        """CLI 입출력 경계를 외부 모델 없이 검사하기 위한 인자입니다."""
        return argparse.Namespace(
            input=source,
            output=root / "chunks.jsonl",
            report=root / "report.json",
            embedding_model=chunking.EMBEDDING_MODEL,
            embedding_model_version=None,
            model_max_tokens=80,
            target_tokens=48,
            max_tokens=64,
            overlap_tokens=8,
            document_prefix="",
            overwrite=False,
            dry_run=False,
            no_progress=True,
        )


if __name__ == "__main__":
    unittest.main()
