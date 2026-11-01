"""실제 API·키·토크나이저 다운로드 없이 벡터 대응, 재개, 실패 시 게시 방지를 검사합니다."""

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

# CLI main을 실행하지 않고 검증 함수와 주입 가능한 실행 경계만 가져옵니다.
SCRIPT = Path(__file__).resolve().parents[1] / "rag-embedding.py"
SPEC = importlib.util.spec_from_file_location("rag_embedding", SCRIPT)
embedding = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = embedding
SPEC.loader.exec_module(embedding)


class CharacterCounter:
    """실제 모델 토큰 수를 대신하지 않는 테스트 전용 길이 계산기입니다."""

    def __init__(self):
        self.identity = {"backend": "test-character-counter"}

    def count(self, text):
        return len(text)


class FakeClient:
    """입력 기록과 역순 응답으로 index 연결을 검사하며 지정 요청에서 중단할 수 있습니다."""

    def __init__(self, fail_at=None):
        self.calls = []
        self.fail_at = fail_at

    def create(self, texts, settings):
        self.calls.append(list(texts))
        if len(self.calls) == self.fail_at:
            raise RuntimeError("테스트용 일시 실패")
        return {
            "model": settings.embedding_model,
            "data": [
                {"index": i, "embedding": [float(i + 1)] * settings.dimensions}
                for i in reversed(range(len(texts)))
            ],
            "usage": {
                "prompt_tokens": sum(map(len, texts)),
                "total_tokens": sum(map(len, texts)),
            },
        }


def fixture(index, text):
    """각 청크가 독립 ID를 가지며 같은 입력 문자열을 공유할 수도 있게 구성합니다."""
    return {
        "schema_version": "gta-chunk-v1",
        "chunk_id": f"chunk:{index}",
        "parent_doc_id": f"background:{index}",
        "text": text,
        "text_hash": embedding.sha256(text),
        "embedding_text": "주제: 테스트\n\n" + text,
        "embedding_text_hash": embedding.sha256("주제: 테스트\n\n" + text),
        "embedding_token_count": len("주제: 테스트\n\n" + text),
        "chunking_version": "rag-chunking-v2",
        "embedding_template_version": "gta-embedding-context-v1",
        "metadata": {"record_ids": [str(index)], "e2e_selected": None},
        "provenance": {
            "preprocessing_status": "completed",
            "indexable": True,
            "quality_flags": ["map_scope_review"],
        },
    }


class EmbeddingTests(unittest.TestCase):
    """단순 함수 재현보다 비용 발생·데이터 누락·재개 계약의 회귀를 확인합니다."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.chunks = [
            fixture(i, text) for i, text in enumerate(("가나다", "라마바", "사아자"))
        ]
        self.write_input()
        with patch.object(embedding, "run", return_value=0) as run:
            embedding.main([])
        self.args = run.call_args.args[0]
        self.args.input = self.root / "chunks.jsonl"
        self.args.chunking_report = self.root / "chunking-report.json"
        self.args.output = self.root / "embeddings.jsonl"
        self.args.report = self.root / "embedding-report.json"
        self.args.checkpoint = self.root / "embedding-checkpoint.json"
        self.args.dimensions = 3
        self.args.no_progress = True

    def write_input(self):
        """fixture 갱신 시 실제 청킹 단계처럼 입력 파일 해시도 함께 갱신합니다."""
        raw = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in self.chunks)
        (self.root / "chunks.jsonl").write_text(raw, encoding="utf-8")
        report = {
            "status": "completed",
            "output": {"sha256": embedding.sha256(raw)},
            "summary": {"chunks": len(self.chunks)},
            "settings": {
                "embedding_model": embedding.MODEL,
                "embedding_model_version": None,
                "max_tokens": 512,
                "model_max_tokens": 8192,
            },
            "tokenizer": {"backend": "tiktoken", "encoding_name": "cl100k_base"},
            "chunking_version": "rag-chunking-v2",
            "embedding_template_version": "gta-embedding-context-v1",
        }
        (self.root / "chunking-report.json").write_text(
            json.dumps(report), encoding="utf-8"
        )

    def execute(self, client=None):
        """테스트 출력만 감추고 실제 파일·보고서는 임시 디렉토리에서 검사합니다."""
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return embedding.run(self.args, counter=CharacterCounter(), client=client)

    def report(self):
        return json.loads(self.args.report.read_text(encoding="utf-8"))

    def output(self):
        return [
            json.loads(line)
            for line in self.args.output.read_text(encoding="utf-8").splitlines()
        ]

    def test_reordered_response_and_duplicate_input_keep_all_chunk_ids(self):
        self.chunks.append(fixture(3, "가나다"))
        self.write_input()
        before = self.args.input.read_bytes()
        client = FakeClient()
        self.assertEqual(self.execute(client), 0)
        self.assertEqual(client.calls, [[c["embedding_text"] for c in self.chunks[:3]]])
        output = self.output()
        self.assertEqual(
            [r["chunk_id"] for r in output], [c["chunk_id"] for c in self.chunks]
        )
        self.assertEqual([r["embedding"][0] for r in output], [1.0, 2.0, 3.0, 1.0])
        self.assertEqual(self.args.input.read_bytes(), before)
        self.assertEqual(self.report()["summary"]["ready_chunks"], 4)
        self.assertTrue(self.report()["output_published"])

    def test_failure_keeps_only_successful_batches_and_resume_skips_them(self):
        self.args.batch_size = 1
        self.assertEqual(self.execute(FakeClient(fail_at=2)), 2)
        self.assertFalse(self.args.output.exists())
        self.assertEqual(
            [c["status"] for c in self.report()["chunks"]],
            ["embedded", "failed", "pending"],
        )
        cache = json.loads(self.args.checkpoint.read_text(encoding="utf-8"))
        self.assertEqual(
            list(cache["vectors"]), [self.chunks[0]["embedding_text_hash"]]
        )
        self.args.resume = True
        client = FakeClient()
        self.assertEqual(self.execute(client), 0)
        self.assertEqual(client.calls, [[c["embedding_text"]] for c in self.chunks[1:]])
        self.assertEqual(len(self.output()), 3)
        self.assertEqual(self.report()["plan"]["reused_unique_inputs"], 1)

    def test_resume_after_metadata_and_id_change_reuses_vector(self):
        self.assertEqual(self.execute(FakeClient()), 0)
        self.chunks[0]["chunk_id"] = "chunk:changed"
        self.chunks[0]["metadata"]["e2e_selected"] = True
        self.write_input()
        self.args.resume = True
        client = FakeClient()
        self.assertEqual(self.execute(client), 0)
        self.assertEqual(client.calls, [])
        self.assertEqual(self.output()[0]["chunk_id"], "chunk:changed")
        self.assertEqual(self.report()["confirmed_usage_this_run"]["total_tokens"], 0)

    def test_checkpoint_write_failure_does_not_claim_saved_vectors_or_usage(self):
        with patch.object(
            embedding, "save_checkpoint", side_effect=OSError("disk full")
        ):
            self.assertEqual(self.execute(FakeClient()), 2)
        self.assertFalse(self.args.output.exists())
        report = self.report()
        self.assertEqual(report["summary"]["ready_chunks"], 0)
        self.assertEqual(report["confirmed_usage_cache_total"]["total_tokens"], 0)
        self.assertGreater(report["confirmed_usage_this_run"]["total_tokens"], 0)
        cache = json.loads(self.args.checkpoint.read_text(encoding="utf-8"))
        self.assertEqual(cache["vectors"], {})

    def test_changed_dimensions_cannot_reuse_checkpoint(self):
        self.assertEqual(self.execute(FakeClient()), 0)
        before = self.args.checkpoint.read_bytes(), self.args.output.read_bytes()
        self.args.resume = True
        self.args.dimensions = 2
        client = FakeClient()
        self.assertEqual(self.execute(client), 2)
        self.assertEqual(client.calls, [])
        self.assertEqual(
            before, (self.args.checkpoint.read_bytes(), self.args.output.read_bytes())
        )
        self.assertFalse(self.report()["output_published"])

    def test_dry_run_needs_no_key_client_or_output_files(self):
        self.args.dry_run = True
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(embedding, "OpenAIEmbeddingClient") as factory,
        ):
            self.assertEqual(self.execute(), 0)
        factory.assert_not_called()
        self.assertFalse(self.args.output.exists())
        self.assertFalse(self.args.report.exists())
        self.assertFalse(self.args.checkpoint.exists())

    def test_bad_hash_duplicate_id_and_pending_chunk_fail_before_api(self):
        for field, value in (
            ("text_hash", "wrong"),
            ("embedding_token_count", 1),
            ("chunk_id", self.chunks[1]["chunk_id"]),
            ("provenance", {"preprocessing_status": "pending", "indexable": None}),
        ):
            with self.subTest(field=field):
                original = deepcopy(self.chunks)
                self.chunks[0][field] = value
                self.write_input()
                self.args.overwrite = True
                client = FakeClient()
                self.assertEqual(self.execute(client), 2)
                self.assertEqual(client.calls, [])
                self.assertFalse(self.args.output.exists())
                self.assertFalse(self.args.checkpoint.exists())
                self.chunks = original

    def test_wrong_chunking_file_hash_fails_before_api(self):
        self.args.input.write_text(
            self.args.input.read_text(encoding="utf-8") + "\n", encoding="utf-8"
        )
        client = FakeClient()
        self.assertEqual(self.execute(client), 2)
        self.assertEqual(client.calls, [])
        self.assertIn("해시", self.report()["errors"][0]["error"])

    def test_existing_results_and_input_or_env_output_paths_are_protected(self):
        self.assertEqual(self.execute(FakeClient()), 0)
        with self.assertRaises(ValueError):
            self.execute(FakeClient())
        self.args.overwrite = True
        for destination in (self.args.input, self.root / ".env"):
            self.args.output = destination
            with self.assertRaises(ValueError):
                self.execute(FakeClient())

    def test_bad_response_indices_dimensions_and_numbers_are_rejected(self):
        settings = embedding.EmbeddingSettings(dimensions=3)
        good = FakeClient().create(["a", "b"], settings)
        cases = []
        for vector in (
            [1.0],
            [0, 0, 0],
            [True, 1, 1],
            [float("nan"), 1, 1],
            [float("inf"), 1, 1],
            [10**400, 1, 1],
        ):
            bad = deepcopy(good)
            bad["data"][0]["embedding"] = vector
            cases.append(bad)
        for index in (0, 2, True):
            bad = deepcopy(good)
            bad["data"][0]["index"] = index
            cases.append(bad)
        bad = deepcopy(good)
        bad["model"] = "another-model"
        cases.append(bad)
        for response in cases:
            with self.subTest(response=response), self.assertRaises(ValueError):
                embedding.validate_response(response, 2, settings)

    def test_batch_limits_count_input_tokens_and_single_oversized_input(self):
        chunks = [{"embedding_token_count": n} for n in (6, 6, 4)]
        batches = embedding.build_batches(chunks, batch_size=2, token_limit=10)
        self.assertEqual([len(batch) for batch in batches], [1, 2])
        with self.assertRaises(ValueError):
            embedding.build_batches(chunks, batch_size=2, token_limit=5)

    def test_sdk_retry_config_and_error_messages_do_not_expose_key(self):
        class FakeAPIError(Exception):
            status_code = 401

        sdk = SimpleNamespace(APIError=FakeAPIError, OpenAI=Mock())
        sdk.OpenAI.return_value.embeddings.create.side_effect = FakeAPIError(
            "bad key secret-test-value"
        )
        with (
            patch.dict(sys.modules, {"openai": sdk}),
            patch.dict(os.environ, {"OPENAI_API_KEY": "secret-test-value"}),
        ):
            client = embedding.OpenAIEmbeddingClient(timeout=10, max_retries=3)
            with self.assertRaises(RuntimeError) as caught:
                client.create(["본문"], embedding.EmbeddingSettings())
        self.assertNotIn("secret-test-value", str(caught.exception))
        self.assertIn("401", str(caught.exception))
        self.assertEqual(sdk.OpenAI.call_args.kwargs["max_retries"], 3)
        self.assertEqual(
            sdk.OpenAI.call_args.kwargs["base_url"], embedding.API_BASE_URL
        )

    def test_permission_diagnostics_keep_scope_and_request_id_but_redact_keys(self):
        error = RuntimeError("fallback message")
        error.status_code = 403
        error.request_id = "req_test_permission"
        error.body = {
            "error": {
                "message": "Missing scopes: api.model.request. Key sk-proj-test-secret and sk-proj-abc***xyz. Authorization: Bearer another-token\nDenied.",
                "code": "insufficient_permissions",
                "type": "permission_error",
            }
        }
        result = embedding.format_api_error(error, api_key="sk-proj-test-secret")
        for expected in (
            "403",
            "api.model.request",
            "insufficient_permissions",
            "req_test_permission",
        ):
            self.assertIn(expected, result)
        for secret in ("sk-proj-test-secret", "sk-proj-abc***xyz", "another-token"):
            self.assertNotIn(secret, result)
        self.assertNotIn("\n", result)

    def test_non_json_error_diagnostics_are_redacted_and_bounded(self):
        error = RuntimeError("invalid key exact-test-secret; " + "x" * 5000)
        result = embedding.format_api_error(error, api_key="exact-test-secret")
        self.assertNotIn("exact-test-secret", result)
        self.assertIn("invalid key", result)
        self.assertLess(len(result), 1400)


if __name__ == "__main__":
    unittest.main()
