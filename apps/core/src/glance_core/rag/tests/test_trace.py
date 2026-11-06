"""관찰 정보와 실제 공급자 입력·정책 적용 결과가 일치하는지 확인합니다."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from glance_core.rag.config import RagSettings
from glance_core.rag.llm import PromptAnswerGenerator, PromptQueryRewriter
from glance_core.rag.retriever import StaticArtworkResolver
from glance_core.rag.schemas import Decision, RagAdapterError
from glance_core.rag.service import RagService
from glance_core.rag.tests.fakes import FakeDecisionModel, FakeRetriever, FakeTextModel, make_context
from glance_core.rag.trace import observe_stage


class TraceTest(unittest.IsolatedAsyncioTestCase):
    async def execute(self, *, decision=None, conditional=False, mutate=False, decision_model=None,
                      rewrite_deltas=("독립적인 검색 질문",)):
        events = []

        def observer(kind, data):
            events.append((kind, data))
            if mutate and kind == "retrieval":
                data["evidence"][0]["text"] = "변조"

        settings = RagSettings(retrieval_policy="conditional" if conditional else "always",
                               rewrite_mode="conditional" if conditional else "off")
        answer = FakeTextModel(("답변",))
        rewrite = FakeTextModel(rewrite_deltas)
        retriever = FakeRetriever()
        service = RagService(settings, resolver=StaticArtworkResolver({"art-1": ["759_9256"]}),
            retriever=retriever, generator=PromptAnswerGenerator(answer, observer=observer),
            decision_model=decision_model or FakeDecisionModel(decision or Decision()),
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
            decision=Decision(needs_retrieval=False, needs_rewrite=True,
                              retrieval_confidence=0.1, rewrite_confidence=0.95), conditional=True)
        decision = next(d for k, d in events if k == "decision")
        self.assertEqual(decision["status"], "fallback")
        self.assertEqual(decision["reason"], "low_confidence")
        self.assertFalse(decision["raw_decision"]["needs_retrieval"])
        self.assertEqual(decision["raw_decision"]["retrieval_confidence"], 0.1)
        self.assertEqual(decision["raw_decision"]["rewrite_confidence"], 0.95)
        self.assertNotIn("confidence", decision["raw_decision"])
        self.assertTrue(decision["needs_retrieval"])
        self.assertTrue(decision["needs_rewrite"])
        self.assertEqual(decision["retrieval_reason"], "low_confidence")
        self.assertEqual(decision["rewrite_reason"], "decision_required")
        self.assertEqual(retriever.calls[0][0], "독립적인 검색 질문")
        self.assertEqual(len(rewrite.calls), 1)
        routing = next(d for k, d in events if k == "stage_finished" and d["stage"] == "routing")
        self.assertEqual(routing["status"], "completed")
        self.assertTrue(any(d.get("stage") == "rewriting" for _, d in events))

    async def test_low_confidence_true_is_applied_without_fallback(self):
        events, _, rewrite, retriever, _ = await self.execute(
            decision=Decision(needs_retrieval=True, needs_rewrite=True,
                              retrieval_confidence=0.1, rewrite_confidence=0.16), conditional=True)
        decision = next(d for k, d in events if k == "decision")
        self.assertEqual(decision["status"], "applied")
        self.assertIsNone(decision["reason"])
        self.assertEqual(decision["retrieval_reason"], "decision_required")
        self.assertEqual(decision["rewrite_reason"], "decision_required")
        self.assertTrue(decision["needs_retrieval"] and decision["needs_rewrite"])
        self.assertEqual(len(rewrite.calls), 1)
        self.assertEqual(retriever.calls[0][0], "독립적인 검색 질문")

    async def test_confident_skip_is_independent_of_other_confidence(self):
        cases = (
            (Decision(needs_retrieval=False, needs_rewrite=True, retrieval_confidence=0.95, rewrite_confidence=0.1),
             False, "confident_skip", "retrieval_not_requested"),
            (Decision(needs_retrieval=True, needs_rewrite=False, retrieval_confidence=0.1, rewrite_confidence=0.95),
             True, "decision_required", "confident_skip"),
        )
        for raw, search, retrieval_reason, rewrite_reason in cases:
            with self.subTest(search=search):
                events, _, rewrite, retriever, _ = await self.execute(decision=raw, conditional=True)
                decision = next(d for k, d in events if k == "decision")
                self.assertEqual(decision["status"], "applied")
                self.assertEqual(decision["needs_retrieval"], search)
                self.assertFalse(decision["needs_rewrite"])
                self.assertEqual(decision["retrieval_reason"], retrieval_reason)
                self.assertEqual(decision["rewrite_reason"], rewrite_reason)
                self.assertEqual(len(retriever.calls), int(search))
                self.assertFalse(rewrite.calls)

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
        self.assertEqual(decision["retrieval_reason"], "policy_always")
        self.assertEqual(decision["rewrite_reason"], "policy_off")
        self.assertFalse(any(d.get("stage") in ("routing", "rewriting") for _, d in events))

    async def test_stage_boundaries_exclude_rewrite_and_include_answer_stream(self):
        events, _, _, _, _ = await self.execute(decision=Decision(needs_rewrite=True), conditional=True)
        boundaries = [(kind, data["stage"]) for kind, data in events if kind.startswith("stage_")]
        self.assertEqual(boundaries, [("stage_started", "routing"), ("stage_finished", "routing"),
                                     ("stage_started", "rewriting"), ("stage_finished", "rewriting"),
                                     ("stage_started", "retrieval"), ("stage_finished", "retrieval"),
                                     ("stage_started", "generation"), ("stage_finished", "generation")])
        rewrite_index = next(i for i, (k, d) in enumerate(events) if k == "prompt" and d["purpose"] == "rewrite")
        search_index = next(i for i, (k, d) in enumerate(events) if k == "stage_started" and d["stage"] == "retrieval")
        answer_index = next(i for i, (k, d) in enumerate(events) if k == "prompt" and d["purpose"] == "answer")
        generation_index = next(i for i, (k, d) in enumerate(events) if k == "stage_started" and d["stage"] == "generation")
        self.assertLess(rewrite_index, search_index)
        self.assertLess(generation_index, answer_index)
        for kind, data in events:
            if kind == "stage_finished":
                self.assertEqual(data["status"], "completed")
                self.assertGreaterEqual(data["duration_ms"], 0)

    async def test_skipped_search_has_no_retrieval_timer(self):
        events, *_ = await self.execute(decision=Decision(needs_retrieval=False), conditional=True)
        self.assertEqual([d["stage"] for k, d in events if k == "stage_started"], ["routing", "generation"])

    async def test_routing_error_keeps_failed_call_time_and_falls_back_once(self):
        for error in (RagAdapterError("판단 실패"), TimeoutError()):
            with self.subTest(error=type(error).__name__):
                model = SimpleNamespace(decide=AsyncMock(side_effect=error))
                events, _, rewrite, retriever, _ = await self.execute(conditional=True, decision_model=model)
                routing = next(d for k, d in events if k == "stage_finished" and d["stage"] == "routing")
                self.assertEqual(routing["status"], "error")
                self.assertGreaterEqual(routing["duration_ms"], 0)
                decision = next(d for k, d in events if k == "decision")
                self.assertEqual(decision["status"], "fallback")
                self.assertEqual(decision["reason"], f"decision_error:{type(error).__name__}")
                self.assertEqual(decision["retrieval_reason"], "decision_error")
                self.assertEqual(decision["rewrite_reason"], "decision_error")
                self.assertTrue(decision["needs_retrieval"] and decision["needs_rewrite"])
                self.assertEqual(retriever.calls[0][0], "독립적인 검색 질문")
                self.assertEqual(len(rewrite.calls), 1)
                model.decide.assert_awaited_once()

    async def test_empty_rewrite_keeps_completed_time_and_original_query(self):
        events, _, _, retriever, _ = await self.execute(
            decision=Decision(needs_rewrite=True), conditional=True, rewrite_deltas=("  ",))
        rewrite = next(d for k, d in events if k == "rewrite")
        self.assertEqual(rewrite["reason"], "empty_rewrite")
        self.assertEqual(retriever.calls[0][0], "그건 뭔가요?")
        timing = next(d for k, d in events if k == "stage_finished" and d["stage"] == "rewriting")
        self.assertEqual(timing["status"], "completed")

    async def test_rewrite_failure_does_not_start_retrieval_or_generation(self):
        events = []
        retriever = FakeRetriever()
        service = RagService(RagSettings(retrieval_policy="always", rewrite_mode="always"),
            resolver=StaticArtworkResolver({"art-1": ["759_9256"]}), retriever=retriever,
            generator=PromptAnswerGenerator(FakeTextModel()),
            rewriter=SimpleNamespace(rewrite=AsyncMock(side_effect=RagAdapterError("재작성 실패"))),
            observer=lambda kind, data: events.append((kind, data)))
        with self.assertRaisesRegex(RagAdapterError, "재작성 실패"):
            _ = [event async for event in service.stream_answer(make_context(), "질문")]
        self.assertEqual(retriever.calls, [])
        self.assertEqual([d["stage"] for k, d in events if k == "stage_started"], ["rewriting"])
        self.assertEqual(events[-1][1]["status"], "error")

    async def test_routing_and_rewriting_cancellation_stop_before_search(self):
        for stage in ("routing", "rewriting"):
            with self.subTest(stage=stage):
                events, started, stopped = [], asyncio.Event(), asyncio.Event()

                async def blocked(request):
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        stopped.set()

                retriever = FakeRetriever()
                service = RagService(RagSettings(retrieval_policy="conditional", rewrite_mode="conditional"),
                    resolver=StaticArtworkResolver({"art-1": ["759_9256"]}), retriever=retriever,
                    generator=PromptAnswerGenerator(FakeTextModel()),
                    decision_model=SimpleNamespace(decide=AsyncMock(side_effect=blocked)) if stage == "routing"
                        else FakeDecisionModel(Decision(needs_rewrite=True)),
                    rewriter=SimpleNamespace(rewrite=AsyncMock(side_effect=blocked)),
                    observer=lambda kind, data: events.append((kind, data)))

                async def consume():
                    return [event async for event in service.stream_answer(make_context(), "질문")]

                task = asyncio.create_task(consume())
                await asyncio.wait_for(started.wait(), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(stopped.is_set())
                self.assertEqual(retriever.calls, [])
                self.assertEqual((events[-1][0], events[-1][1]["stage"], events[-1][1]["status"]),
                                 ("stage_finished", stage, "cancelled"))

    async def test_cancelled_generator_is_closed_before_timing_finishes(self):
        events, closed, closed_at_finish = [], [], []
        started = asyncio.Event()

        class BlockingGenerator:
            async def stream(self, request, retrieval):
                started.set()
                try:
                    await asyncio.Event().wait()
                    yield "unreachable"
                finally:
                    closed.append(True)

        def observer(kind, data):
            events.append((kind, data))
            if kind == "stage_finished" and data["stage"] == "generation":
                closed_at_finish.append(bool(closed))

        service = RagService(RagSettings(retrieval_policy="always", rewrite_mode="off"), resolver=StaticArtworkResolver({"art-1": ["759_9256"]}),
                             retriever=FakeRetriever(), generator=BlockingGenerator(), observer=observer)

        async def consume():
            return [e async for e in service.stream_answer(make_context(), "질문")]

        task = asyncio.create_task(consume())
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(events[-1][0], "stage_finished")
        self.assertEqual(events[-1][1]["status"], "cancelled")
        self.assertEqual(closed_at_finish, [True])


class StageObservationTest(unittest.TestCase):
    def test_duration_uses_monotonic_time(self):
        events = []
        with patch("glance_core.rag.trace.time.monotonic", side_effect=[10, 10.25]):
            with observe_stage(lambda kind, data: events.append((kind, data)), "retrieval"):
                pass
        self.assertEqual(events[-1], ("stage_finished", {"stage": "retrieval", "status": "completed", "duration_ms": 250.0}))

    def test_timing_observer_failure_does_not_replace_original_error_or_cancellation(self):
        for failure in (ValueError("original"), asyncio.CancelledError()):
            events = []

            def observer(kind, data):
                events.append((kind, data))
                if kind == "stage_finished":
                    raise asyncio.QueueFull()

            with self.assertRaises(type(failure)) as caught:
                with observe_stage(observer, "generation"):
                    raise failure
            self.assertIs(caught.exception, failure)
            self.assertEqual(events[-1][1]["status"], "cancelled" if isinstance(failure, asyncio.CancelledError) else "error")


if __name__ == "__main__":
    unittest.main()
