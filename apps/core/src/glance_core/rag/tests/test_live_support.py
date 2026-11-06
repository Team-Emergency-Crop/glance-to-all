"""실제 연결 도구의 파서·설정만 검사한다. 이 파일은 외부 API를 호출하지 않는다."""

import copy
import unittest

from glance_core.rag.config import RagConfigurationError
from glance_core.rag.tests.live_support import LiveProbeError, live_settings, parse_decision, sse_objects


class LiveSupportTest(unittest.TestCase):
    """깨진 성공 응답이나 숨은 설정 fallback이 smoke 통과로 오인되지 않도록 한다."""

    def test_keys_are_required_and_reuse_is_explicit(self):
        """임베딩 키 재사용은 명시적인 테스트 옵션이 있을 때만 허용한다."""
        env = {"RAG_LLM_API_KEY": "dummy-llm", "RAG_DECISION_API_KEY": "dummy-decision"}
        with self.assertRaises(RagConfigurationError):
            live_settings(env)
        settings = live_settings({**env, "RAG_SMOKE_REUSE_LLM_KEY": "1", "RAG_SMOKE_QDRANT_URL": "http://localhost:6333"})
        self.assertEqual(settings.embedding_api_key, "dummy-llm")
        self.assertEqual(settings.qdrant_url, "http://localhost:6333")
        self.assertFalse(settings.requires_decision)
        self.assertNotIn("dummy-llm", repr(settings))
        self.assertNotIn("dummy-decision", repr(settings))
        self.assertNotIn("RAG_EMBEDDING_API_KEY", env)

    def test_query_url_credentials_and_invalid_reuse_flag_are_rejected(self):
        """접속 URL에 비밀값을 섞거나 옵션 오타를 조용히 허용하지 않는다."""
        env = {"RAG_LLM_API_KEY": "dummy", "RAG_DECISION_API_KEY": "dummy", "RAG_EMBEDDING_API_KEY": "dummy"}
        for url in ("http://user:secret@localhost:6333", "http://localhost:6333?api_key=secret", "file:///tmp/db"):
            with self.subTest(url=url), self.assertRaises(RagConfigurationError):
                live_settings({**env, "RAG_SMOKE_QDRANT_URL": url})
        with self.assertRaises(RagConfigurationError):
            live_settings({**env, "RAG_SMOKE_REUSE_LLM_KEY": "true"})

    def test_native_decisions_accept_both_values_without_accuracy_assertion(self):
        """yes/no 어느 판단이든 올바른 응답 형식이면 통과하며 confidence 크기는 평가하지 않는다."""
        for choice in ("yes", "no"):
            response = {"answers": {name: {"type": "choice", "choice": choice, "confidence": 0.1,
                        "probabilities": {"yes": 0.55 if choice == "yes" else 0.45,
                                          "no": 0.45 if choice == "yes" else 0.55}}
                        for name in ("needs_retrieval", "needs_rewrite")}}
            decision = parse_decision(response)
            self.assertEqual(decision.needs_retrieval, choice == "yes")
            self.assertEqual(decision.needs_rewrite, choice == "yes")
            self.assertEqual(decision.retrieval_confidence, 0.1)
            self.assertEqual(decision.rewrite_confidence, 0.1)

    def test_native_decisions_preserve_separate_confidences(self):
        for retrieval_confidence, rewrite_confidence in ((0.95, 0.16), (0.16, 0.95), (0.0, 1.0)):
            response = {"answers": {}}
            for name, confidence in (("needs_retrieval", retrieval_confidence), ("needs_rewrite", rewrite_confidence)):
                top_probability = (1 + confidence) / 2
                response["answers"][name] = {"type": "choice", "choice": "yes", "confidence": confidence,
                                             "probabilities": {"yes": top_probability, "no": 1 - top_probability}}
            with self.subTest(retrieval_confidence=retrieval_confidence, rewrite_confidence=rewrite_confidence):
                decision = parse_decision(response)
                self.assertEqual(decision.retrieval_confidence, retrieval_confidence)
                self.assertEqual(decision.rewrite_confidence, rewrite_confidence)

    def test_native_decisions_reject_missing_or_malformed_values(self):
        """확률 누락·범위 오류·bool 숫자·잘못된 선택을 거절한다."""
        valid = {"answers": {name: {"type": "choice", "choice": "yes", "confidence": 0.8,
                 "probabilities": {"yes": 0.9, "no": 0.1}} for name in ("needs_retrieval", "needs_rewrite")}}
        with self.assertRaises(LiveProbeError):
            parse_decision({"answers": {}})
        for name in ("needs_retrieval", "needs_rewrite"):
            for field, value in (("choice", "other"), ("type", "noul"), ("confidence", True),
                                 ("confidence", float("nan")), ("confidence", float("inf")),
                                 ("confidence", -0.1), ("confidence", 1.1), ("confidence", None), ("confidence", 10 ** 400),
                                 ("probabilities", {"yes": 0.8, "no": 0.8})):
                response = copy.deepcopy(valid)
                response["answers"][name][field] = value
                with self.subTest(answer=name, field=field, value=value), self.assertRaises(LiveProbeError):
                    parse_decision(response)
            response = copy.deepcopy(valid)
            del response["answers"][name]["confidence"]
            with self.subTest(answer=name, field="missing confidence"), self.assertRaises(LiveProbeError):
                parse_decision(response)

    def test_sse_handles_multiline_comments_and_eof(self):
        """실제 SSE 경계와 여러 data 행을 처리한다."""
        events = list(sse_objects([
            b": ping\r\n", b"event: response.output_text.delta\r\n",
            b'data: {"type":"response.output_text.delta",\r\n', 'data: "delta":"안녕"}\r\n'.encode(), b"\r\n",
            b'data: {"type":"response.completed","response":{"status":"completed"}}',
        ]))
        self.assertEqual(events[0]["delta"], "안녕")
        self.assertEqual(events[1]["response"]["status"], "completed")

    def test_sse_does_not_silently_accept_invalid_json(self):
        """잘못된 이벤트 본문을 출력하거나 정상 delta로 취급하지 않는다."""
        for raw in (b"data: invalid secret\n", b"data: []\n", b"data: \xff\n"):
            with self.subTest(raw=raw), self.assertRaises(LiveProbeError) as raised:
                list(sse_objects([raw, b"\n"]))
            self.assertNotIn("secret", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
