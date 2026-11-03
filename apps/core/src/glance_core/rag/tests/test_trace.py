"""관찰 정보와 실제 공급자 입력·정책 적용 결과가 일치하는지 확인합니다."""

import json
import unittest

from glance_core.rag.config import RagSettings
from glance_core.rag.llm import PromptAnswerGenerator, PromptQueryRewriter
from glance_core.rag.retriever import StaticArtworkResolver
from glance_core.rag.schemas import Decision
from glance_core.rag.service import RagService
from glance_core.rag.tests.fakes import FakeDecisionModel, FakeRetriever, FakeTextModel, make_context


class TraceTest(unittest.IsolatedAsyncioTestCase):
    async def execute(self, *, decision=None, conditional=False, mutate=False):
        events = []

        def observer(kind, data):
            events.append((kind, data))
            if mutate and kind == "retrieval":
                data["evidence"][0]["text"] = "변조"

        settings = RagSettings(retrieval_policy="conditional" if conditional else "always",
                               rewrite_mode="conditional" if conditional else "off")
        answer = FakeTextModel(("답변",))
        rewrite = FakeTextModel(("독립적인 검색 질문",))
        retriever = FakeRetriever()
        service = RagService(settings, resolver=StaticArtworkResolver({"art-1": ["759_9256"]}),
            retriever=retriever, generator=PromptAnswerGenerator(answer, observer=observer),
            decision_model=FakeDecisionModel(decision or Decision()),
            rewriter=PromptQueryRewriter(rewrite, observer=observer), observer=observer)
        result = [event async for event in service.stream_answer(make_context(), "그건 뭔가요?")]
        return events, answer, rewrite, retriever, result

    async def test_actual_prompt_and_rewritten_query_are_recorded(self):
        events, answer, rewrite, retriever, _ = await self.execute(
            decision=Decision(needs_rewrite=True), conditional=True)
        prompts = {data["purpose"]: data for kind, data in events if kind == "prompt"}
        self.assertEqual((prompts["answer"]["instructions"], prompts["answer"]["input_text"]), answer.calls[0])
        self.assertEqual((prompts["rewrite"]["instructions"], prompts["rewrite"]["input_text"]), rewrite.calls[0])
        self.assertEqual(retriever.calls[0][0], "독립적인 검색 질문")
        self.assertEqual(next(d for k, d in events if k == "retrieval")["query"], retriever.calls[0][0])
        self.assertEqual(json.loads(prompts["answer"]["input_text"])["question"], "그건 뭔가요?")

    async def test_low_confidence_records_raw_and_applied_decisions(self):
        events, _, rewrite, retriever, _ = await self.execute(
            decision=Decision(needs_retrieval=False, needs_rewrite=True, confidence=0.1), conditional=True)
        decision = next(d for k, d in events if k == "decision")
        self.assertEqual(decision["status"], "fallback")
        self.assertFalse(decision["raw_decision"]["needs_retrieval"])
        self.assertTrue(decision["needs_retrieval"])
        self.assertFalse(decision["needs_rewrite"])
        self.assertEqual(retriever.calls[0][0], "그건 뭔가요?")
        self.assertEqual(rewrite.calls, [])

    async def test_skipped_retrieval_is_explicit(self):
        events, _, _, retriever, _ = await self.execute(decision=Decision(needs_retrieval=False), conditional=True)
        self.assertEqual(retriever.calls, [])
        self.assertEqual(next(d for k, d in events if k == "retrieval")["status"], "not_requested")
        self.assertEqual(next(d for k, d in events if k == "rewrite")["reason"], "retrieval_not_requested")

    async def test_observer_cannot_change_generation_evidence(self):
        _, answer, _, _, _ = await self.execute(mutate=True)
        self.assertNotEqual(json.loads(answer.calls[0][1])["evidence"][0]["text"], "변조")

    async def test_fixed_policy_records_no_model_decision(self):
        events, _, _, _, _ = await self.execute()
        decision = next(d for k, d in events if k == "decision")
        self.assertEqual(decision["status"], "skipped")
        self.assertIsNone(decision["raw_decision"])


if __name__ == "__main__":
    unittest.main()
