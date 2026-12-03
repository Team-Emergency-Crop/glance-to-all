"""Core 계약과 설정별 서비스 분기를 외부 API 없이 검증한다."""

import asyncio
import contextvars
import json
import unittest
from itertools import product

from glance.v1 import common_pb2
from glance_core.orchestration import rag_port
from glance_core.rag import ArtworkIdentificationRequired, DisplaySummary, RagService, RagSettings
from glance_core.rag.config import RagConfigurationError
from glance_core.rag.llm import PromptAnswerGenerator, PromptQueryRewriter
from glance_core.rag.retriever import StaticArtworkResolver
from glance_core.rag.schemas import Decision, Evidence, RagAdapterError, RagRequest, RetrievalResult, RetrievalStatus
from glance_core.rag.tests.fakes import (
    FakeDecisionModel, FakeGenerator, FakeRetriever, FakeRewriter, FakeTextModel,
    make_context, make_evidence,
)
from glance_core.voice.phrases import iter_phrases


async def collect(stream):
    """테스트 대상 이벤트를 순서대로 모은다."""
    return [event async for event in stream]


class RagServiceTests(unittest.IsolatedAsyncioTestCase):
    """실제 protobuf와 Core 이벤트 소비기를 이용한 서비스 계약 검사."""

    def setUp(self):
        """각 테스트의 외부 어댑터 기록을 분리한다."""
        self.context = make_context()
        self.resolver = StaticArtworkResolver({"art-1": ("759_9256",)})
        self.retriever = FakeRetriever()
        self.generator = FakeGenerator()

    @staticmethod
    def baseline_settings(**overrides):
        """기준선 테스트는 앱 기본값과 독립적으로 검증할 정책을 명시합니다."""
        return RagSettings(**{"retrieval_policy": "always", "rewrite_mode": "off", **overrides})

    def service(self, settings=None, **adapters):
        """필요한 어댑터만 교체할 수 있는 테스트 조립 함수."""
        return RagService(settings or self.baseline_settings(), resolver=adapters.pop("resolver", self.resolver),
                          retriever=adapters.pop("retriever", self.retriever),
                          generator=adapters.pop("generator", self.generator), **adapters)

    def reject_fixed_notice(self):
        """정상 응답이 Core의 InsufficientEvidence 고정 안내로 바뀌면 실패한다."""
        self.fail("공통 LLM 응답 대신 Core의 고정 안내가 호출되었습니다")

    async def test_events_are_core_classes_and_consumable(self):
        """Core가 isinstance로 인식하고 delta만 TTS에 전달하는지 확인한다."""
        original = self.context.SerializeToString()
        events = await collect(self.service().stream_answer(self.context, "어디에 쓰였나요?"))
        self.assertIs(type(events[0]), rag_port.SourcesFound)
        self.assertTrue(all(type(event) is rag_port.TextDelta for event in events[1:]))
        self.assertIn("국립중앙박물관", events[0].sources[0])
        self.assertIn("chunk-1", events[0].sources[0])
        self.assertNotIn("None", events[0].sources[0])
        texts = await collect(rag_port.text_deltas(self.service().stream_answer(self.context, "질문"), self.reject_fixed_notice))
        self.assertEqual(texts, ["고려 시대의 ", "청자 기와입니다."])
        self.assertEqual(self.context.SerializeToString(), original)

    async def test_search_without_confirmed_artwork_only_yields_identification_event(self):
        rewriter = FakeRewriter()
        decider = FakeDecisionModel(Decision(needs_retrieval=True, needs_rewrite=True))
        service = self.service(self.baseline_settings(retrieval_policy="conditional", rewrite_mode="conditional"),
                               decision_model=decider, rewriter=rewriter)
        for artwork, display in product(("", "UNKNOWN", " unknown "), (False, True)):
            with self.subTest(artwork=artwork, display=display):
                context = make_context(artwork)
                if not artwork:
                    context.ClearField("artwork")
                context.recent_dialogue.add(role=common_pb2.DIALOGUE_ROLE_ASSISTANT, text="이전에 보신 작품은 아테나상입니다.")
                events = await collect(service.stream_answer(context, "지금 이 작품은 언제 만들었나요?",
                                                             include_display_summary=display))
                self.assertEqual(events, [ArtworkIdentificationRequired()])
        self.assertEqual(len(decider.calls), 6)
        self.assertFalse(self.retriever.calls)
        self.assertFalse(rewriter.calls)
        self.assertFalse(self.generator.calls)

    async def test_unconfirmed_history_only_question_passes_history_to_generator(self):
        context = make_context("")
        context.ClearField("artwork")
        previous = "아테나의 가슴 장식은 아이기스입니다."
        context.recent_dialogue.add(role=common_pb2.DIALOGUE_ROLE_ASSISTANT, text=previous)
        decider = FakeDecisionModel(Decision(needs_retrieval=False, needs_rewrite=True))
        rewriter = FakeRewriter()
        model = FakeTextModel(("가슴 장식은 아이기스입니다.",))
        service = self.service(self.baseline_settings(retrieval_policy="conditional", rewrite_mode="conditional"),
                               decision_model=decider, rewriter=rewriter, generator=PromptAnswerGenerator(model))
        events = await collect(service.stream_answer(context, "방금 설명을 짧게 해줘."))
        self.assertEqual(events, [rag_port.TextDelta("가슴 장식은 아이기스입니다.")])
        self.assertEqual(len(decider.calls), 1)
        self.assertEqual(len(model.calls), 1)
        data = json.loads(model.calls[0][1])
        self.assertEqual(data["retrieval"]["status"], "not_requested")
        self.assertEqual(data["recent_dialogue"], [{"role": "assistant", "text": previous}])
        self.assertFalse(rewriter.calls)
        self.assertFalse(self.retriever.calls)

    async def test_display_summary_preserves_deltas_and_qualified_first_sentence(self):
        parts = ("높이는 3.", "5cm 정도였을 것으로 ", "추정됩니다.", " 다른 특징도 있습니다.")
        model = FakeTextModel(parts)
        service = self.service(generator=PromptAnswerGenerator(model))
        self.context.artwork.ClearField("title")
        events = await collect(service.stream_answer(self.context, "높이는?", include_display_summary=True))
        self.assertEqual(events[1:], [
            *(rag_port.TextDelta(part) for part in parts),
            DisplaySummary(None, "높이는 3.5cm 정도였을 것으로 추정됩니다."),
        ])
        self.assertEqual(len(model.calls), 1)
        self.assertIn("20~30자", model.calls[0][0])

        audio = await collect(rag_port.text_deltas(
            service.stream_answer(self.context, "높이는?"),
            self.reject_fixed_notice,
        ))
        self.assertEqual(audio, list(parts))
        ordinary = await collect(service.stream_answer(self.context, "높이는?"))
        self.assertFalse(any(isinstance(event, DisplaySummary) for event in ordinary))
        self.assertNotIn("20~30자", model.calls[-1][0])

    async def test_summary_arrives_before_later_deltas_and_does_not_clip_uncertainty(self):
        first = "이 그릇이 왕실 행사에 실제로 쓰였는지는 지금 남아 있는 자료만으로는 확인하기 어렵습니다."
        parts = (first, " 모양은", " 확인할 수 있습니다.")
        service = self.service(generator=PromptAnswerGenerator(FakeTextModel(parts)))
        events = await collect(service.stream_answer(self.context, "쓰임은?", include_display_summary=True))
        self.assertEqual(events[1:], [
            rag_port.TextDelta(first), rag_port.TextDelta(parts[1]),
            DisplaySummary("청자로 만든 기와", first), rag_port.TextDelta(parts[2]),
        ])

    async def test_summary_flushes_only_on_normal_completion(self):
        events = await collect(self.service().stream_answer(self.context, "용도는?", include_display_summary=True))
        self.assertEqual(events[-1], DisplaySummary("청자로 만든 기와", "고려 시대의 청자 기와입니다."))
        stream = self.service().stream_answer(self.context, "용도는?", include_display_summary=True)
        self.assertIsInstance(await anext(stream), rag_port.SourcesFound)
        self.assertIsInstance(await anext(stream), rag_port.TextDelta)
        await stream.aclose()
        with self.assertRaises(StopAsyncIteration):
            await anext(stream)

    async def test_adjacent_sentences_can_cross_delta_boundaries(self):
        parts = ("길이는 3.", "5cm입니다.", "재질은 청자입니다.")
        service = self.service(generator=PromptAnswerGenerator(FakeTextModel(parts)))
        events = await collect(service.stream_answer(self.context, "길이는?", include_display_summary=True))
        self.assertEqual(events[-1], DisplaySummary("청자로 만든 기와", "길이는 3.5cm입니다."))

    async def test_empty_query_and_no_evidence(self):
        """빈 입력은 무호출 종료하고, 검색 결과 없음은 LLM 안내를 정상 스트리밍한다."""
        result = await collect(self.service().stream_answer(self.context, "  "))
        self.assertEqual(result, [])
        self.assertFalse(self.retriever.calls)
        self.assertFalse(self.generator.calls)
        events = self.service(retriever=FakeRetriever([])).stream_answer(self.context, "질문")
        texts = await collect(rag_port.text_deltas(events, self.reject_fixed_notice))
        self.assertEqual(texts, ["고려 시대의 ", "청자 기와입니다."])
        self.assertEqual(len(self.generator.calls), 1)
        self.assertEqual(self.generator.calls[0][1].status, RetrievalStatus.EMPTY)

    async def test_jev_decision_controls_retrieval_without_keyword_rules(self):
        """같은 인사 문구라도 Jev 판단값을 따르며 코드가 의미를 재분류하지 않는다."""
        decider = FakeDecisionModel(Decision(needs_retrieval=False))
        service = self.service(self.baseline_settings(retrieval_policy="conditional"), decision_model=decider)
        await collect(service.stream_answer(self.context, "안녕하세요!"))
        self.assertFalse(self.retriever.calls)
        self.assertEqual(self.generator.calls[0][1].status, RetrievalStatus.NOT_REQUESTED)
        decider.result = Decision(needs_retrieval=True)
        await collect(service.stream_answer(self.context, "안녕하세요!"))
        self.assertEqual(len(self.retriever.calls), 1)
        self.assertEqual(len(self.generator.calls), 2)
        self.assertEqual(self.generator.calls[1][1].status, RetrievalStatus.FOUND)

    async def test_always_retrieval_with_rewrite_off_does_not_call_decider(self):
        """고정 검색 정책과 재작성 OFF는 주입된 Jev가 있어도 호출하지 않는다."""
        decider = FakeDecisionModel(Decision(needs_retrieval=False))
        await collect(self.service(decision_model=decider).stream_answer(self.context, "안녕"))
        self.assertFalse(decider.calls)
        self.assertEqual(len(self.retriever.calls), 1)

    async def test_policy_matrix_calls_jev_at_most_once(self):
        """검색 2종·재작성 3종과 두 판단값의 모든 조합에서 실행 여부를 검사한다."""
        for policy, rewrite_mode, needs_retrieval, needs_rewrite in product(
            ("always", "conditional"), ("off", "always", "conditional"), (False, True), (False, True),
        ):
            with self.subTest(policy=policy, rewrite_mode=rewrite_mode, needs_retrieval=needs_retrieval, needs_rewrite=needs_rewrite):
                decider = FakeDecisionModel(Decision(needs_retrieval=needs_retrieval, needs_rewrite=needs_rewrite))
                rewriter, retriever, generator = FakeRewriter(), FakeRetriever(), FakeGenerator()
                settings = self.baseline_settings(retrieval_policy=policy, rewrite_mode=rewrite_mode)
                service = self.service(settings, decision_model=decider, rewriter=rewriter,
                                       retriever=retriever, generator=generator)
                await collect(service.stream_answer(self.context, "질문"))
                search = policy == "always" or needs_retrieval
                rewrite = search and (rewrite_mode == "always" or (rewrite_mode == "conditional" and needs_rewrite))
                self.assertEqual(len(decider.calls), int(policy == "conditional" or rewrite_mode == "conditional"))
                self.assertEqual(len(retriever.calls), int(search))
                self.assertEqual(len(rewriter.calls), int(rewrite))
                self.assertEqual(len(generator.calls), 1)

    async def test_jev_route_and_conditional_rewrite_share_one_decision(self):
        """두 기능의 Jev 판단은 동일 입력에 한 번만 요청한다."""
        decider = FakeDecisionModel(Decision(needs_rewrite=True))
        rewriter = FakeRewriter()
        service = self.service(self.baseline_settings(retrieval_policy="conditional", rewrite_mode="conditional"),
                               decision_model=decider, rewriter=rewriter)
        await collect(service.stream_answer(self.context, "어디에 쓰였나요?"))
        self.assertEqual(len(decider.calls), 1)
        self.assertEqual(self.retriever.calls[0][0], rewriter.text)
        self.assertEqual(self.generator.calls[0][0].question, "어디에 쓰였나요?")

    async def test_conditional_skip_requires_each_decisions_own_confidence(self):
        """두 판단을 합치지 않으며, 낮은 확신의 false만 실행으로 바꾼다."""
        cases = (
            ("low-confidence yes", True, True, 0.0, 0.0, True, True),
            ("confident retrieval skip wins", False, False, 0.95, 0.1, False, False),
            ("uncertain search, confident rewrite skip", False, False, 0.1, 0.95, True, False),
            ("certain search, uncertain rewrite skip", True, False, 0.95, 0.1, True, True),
            ("low search confidence cannot erase rewrite skip", True, False, 0.1, 0.95, True, False),
            ("both skips uncertain", False, False, 0.1, 0.1, True, True),
            ("retrieval at boundary", False, True, 0.7, 0.95, False, False),
            ("retrieval below boundary", False, True, 0.699, 0.95, True, True),
            ("rewrite at boundary", True, False, 0.95, 0.7, True, False),
            ("rewrite below boundary", True, False, 0.95, 0.699, True, True),
        )
        for label, search, rewrite, search_confidence, rewrite_confidence, expected_search, expected_rewrite in cases:
            with self.subTest(case=label):
                decider = FakeDecisionModel(Decision(needs_retrieval=search, needs_rewrite=rewrite,
                    retrieval_confidence=search_confidence, rewrite_confidence=rewrite_confidence))
                rewriter, retriever, generator = FakeRewriter(), FakeRetriever(), FakeGenerator()
                service = self.service(self.baseline_settings(retrieval_policy="conditional", rewrite_mode="conditional"),
                    decision_model=decider, rewriter=rewriter, retriever=retriever, generator=generator)
                await collect(service.stream_answer(self.context, "원래 질문"))
                self.assertEqual(len(decider.calls), 1)
                self.assertEqual(len(retriever.calls), int(expected_search))
                self.assertEqual(len(rewriter.calls), int(expected_rewrite))
                self.assertEqual(generator.calls[0][0].question, "원래 질문")
                if expected_search:
                    self.assertEqual(retriever.calls[0][0], rewriter.text if expected_rewrite else "원래 질문")
                else:
                    self.assertEqual(generator.calls[0][1].status, RetrievalStatus.NOT_REQUESTED)

    async def test_skip_confidence_threshold_endpoints(self):
        for threshold, confidence, expected in ((0, 0, False), (1, 1, False), (1, 0.999, True)):
            with self.subTest(threshold=threshold, confidence=confidence):
                decider = FakeDecisionModel(Decision(needs_retrieval=False, needs_rewrite=False,
                    retrieval_confidence=confidence, rewrite_confidence=confidence))
                rewriter, retriever = FakeRewriter(), FakeRetriever()
                service = self.service(self.baseline_settings(retrieval_policy="conditional", rewrite_mode="conditional",
                    min_decision_confidence=threshold), decision_model=decider, rewriter=rewriter, retriever=retriever)
                await collect(service.stream_answer(self.context, "질문"))
                self.assertEqual(len(retriever.calls), int(expected))
                self.assertEqual(len(rewriter.calls), int(expected))

    async def test_fixed_policy_overrides_low_confidence_choices(self):
        cases = (("always", "off", True, False, 0),
                 ("always", "always", True, True, 0),
                 ("always", "conditional", True, True, 1),
                 ("conditional", "off", True, False, 1),
                 ("conditional", "always", True, True, 1))
        for policy, rewrite_mode, search, rewrite, decisions in cases:
            with self.subTest(policy=policy, rewrite_mode=rewrite_mode):
                decider = FakeDecisionModel(Decision(needs_retrieval=False, needs_rewrite=False,
                    retrieval_confidence=1.0 if policy == "always" else 0.1, rewrite_confidence=0.1))
                rewriter, retriever = FakeRewriter(), FakeRetriever()
                service = self.service(self.baseline_settings(retrieval_policy=policy, rewrite_mode=rewrite_mode),
                    decision_model=decider, rewriter=rewriter, retriever=retriever)
                await collect(service.stream_answer(self.context, "질문"))
                self.assertEqual(len(decider.calls), decisions)
                self.assertEqual(len(retriever.calls), int(search))
                self.assertEqual(len(rewriter.calls), int(rewrite))

    def test_decision_validates_confidences_independently(self):
        for name in ("retrieval_confidence", "rewrite_confidence"):
            for value in (True, "0.9", -0.1, 1.1, float("nan"), float("inf"), 10 ** 400):
                with self.subTest(field=name, value=value), self.assertRaises(RagAdapterError):
                    Decision(**{name: value})
            for value in (0, 1):
                with self.subTest(field=name, value=value):
                    self.assertEqual(getattr(Decision(**{name: value}), name), value)

    async def test_conditional_rewrite_with_always_retrieval(self):
        """항상 검색 정책에서는 Jev의 검색 생략 판단을 무시하고 재작성 판단만 사용한다."""
        decider = FakeDecisionModel(Decision(needs_retrieval=False, needs_rewrite=True))
        rewriter = FakeRewriter()
        service = self.service(self.baseline_settings(rewrite_mode="conditional"),
                               decision_model=decider, rewriter=rewriter)
        await collect(service.stream_answer(self.context, "질문"))
        self.assertEqual(len(rewriter.calls), 1)
        self.assertEqual(len(self.retriever.calls), 1)

    async def test_rewrite_off_false_and_always(self):
        """재작성 OFF/조건부 false/ALWAYS의 호출 차이를 확인한다."""
        for mode, expected in (("off", 0), ("conditional", 0), ("always", 1)):
            with self.subTest(mode=mode):
                rewriter = FakeRewriter()
                await collect(self.service(self.baseline_settings(rewrite_mode=mode), rewriter=rewriter,
                                          decision_model=FakeDecisionModel()).stream_answer(self.context, "기와 용도"))
                self.assertEqual(len(rewriter.calls), expected)

    async def test_always_only_rewrites_when_retrieval_is_needed(self):
        """검색을 생략하는 인사·요약은 ALWAYS여도 재작성하지 않는다."""
        rewriter = FakeRewriter()
        service = self.service(self.baseline_settings(retrieval_policy="conditional", rewrite_mode="always"),
                               decision_model=FakeDecisionModel(Decision(needs_retrieval=False)), rewriter=rewriter)
        await collect(service.stream_answer(self.context, "안녕"))
        await collect(service.stream_answer(self.context, "요약해줘"))
        self.assertFalse(rewriter.calls)
        self.assertFalse(self.retriever.calls)
        self.assertEqual(len(self.generator.calls), 2)

    async def test_no_retrieval_gates_all_rewrite_modes(self):
        """Jev가 재작성도 필요하다고 반환해도 최종 검색 생략이 우선한다."""
        for mode in ("off", "always", "conditional"):
            with self.subTest(mode=mode):
                decider = FakeDecisionModel(Decision(needs_retrieval=False, needs_rewrite=True))
                rewriter = FakeRewriter()
                service = self.service(self.baseline_settings(retrieval_policy="conditional", rewrite_mode=mode),
                                       decision_model=decider, rewriter=rewriter)
                events = await collect(service.stream_answer(self.context, "요약해줘"))
                self.assertTrue(all(type(event) is rag_port.TextDelta for event in events))
                self.assertEqual(len(decider.calls), 1)
                self.assertFalse(rewriter.calls)
                self.assertEqual(self.generator.calls[-1][1].status, RetrievalStatus.NOT_REQUESTED)
        self.assertFalse(self.retriever.calls)
        self.assertEqual(len(self.generator.calls), 3)

    async def test_no_retrieval_does_not_require_artwork_lookup(self):
        """인사처럼 검색이 불필요한 요청은 작품이 없어도 매핑을 조회하지 않는다."""
        class UnusedResolver:
            """호출하면 실패하는 resolver 대역."""
            def resolve(self, artwork_id):
                """검색하지 않는 응답에서 작품 매핑에 접근하면 테스트를 실패시킨다."""
                raise AssertionError("검색 생략인데 resolver를 호출했습니다")

        service = self.service(self.baseline_settings(retrieval_policy="conditional"), resolver=UnusedResolver(),
                               decision_model=FakeDecisionModel(Decision(needs_retrieval=False)))
        await collect(service.stream_answer(make_context(""), "안녕"))
        self.assertEqual(self.generator.calls[0][1].status, RetrievalStatus.NOT_REQUESTED)
        self.assertFalse(self.retriever.calls)

    async def test_common_prompt_stream_reaches_core_in_every_response_case(self):
        """인사·요약·명확화·근거 부족도 실제 프롬프트 조립을 거쳐 Core에 도달한다."""
        cases = (
            ("안녕하세요", "", (), RetrievalStatus.NOT_REQUESTED, None),
            ("요약해줘", "art-1", (), RetrievalStatus.NOT_REQUESTED, None),
            ("언제 만들었나요?", "missing", (), RetrievalStatus.UNAVAILABLE, "unmapped_artwork"),
            ("언제 만들었나요?", "art-1", (), RetrievalStatus.EMPTY, None),
            ("어디에 썼나요?", "art-1", (make_evidence(),), RetrievalStatus.FOUND, None),
        )
        for question, artwork, evidence, status, reason in cases:
            with self.subTest(question=question, status=status, reason=reason):
                model = FakeTextModel(("모델이 생성한 ", "응답입니다."))
                retriever = FakeRetriever(evidence)
                service = self.service(self.baseline_settings(retrieval_policy="conditional"), retriever=retriever,
                                       generator=PromptAnswerGenerator(model),
                                       decision_model=FakeDecisionModel(Decision(needs_retrieval=status != RetrievalStatus.NOT_REQUESTED)))
                events = service.stream_answer(make_context(artwork), question)
                texts = await collect(rag_port.text_deltas(events, self.reject_fixed_notice))
                self.assertEqual(texts, ["모델이 생성한 ", "응답입니다."])
                self.assertEqual(len(model.calls), 1)
                data = json.loads(model.calls[0][1])
                self.assertEqual(data["retrieval"]["status"], status.value)
                self.assertEqual(data["retrieval"]["reason"], reason)
                if status in (RetrievalStatus.FOUND, RetrievalStatus.EMPTY):
                    self.assertEqual(data["retrieval"]["scope"]["record_ids"], ["759_9256"])
                else:
                    self.assertNotIn("scope", data["retrieval"])
                self.assertEqual(data["question"], question)

    async def test_followup_new_fact_still_requires_retrieval(self):
        """history가 있어도 새 사실을 묻는 후속 질문은 검색하고 필요한 경우만 보완한다."""
        self.context.recent_dialogue.add(role=common_pb2.DIALOGUE_ROLE_ASSISTANT, text="상감 기법 설명")
        rewriter = FakeRewriter()
        service = self.service(self.baseline_settings(retrieval_policy="conditional", rewrite_mode="conditional"),
                               decision_model=FakeDecisionModel(Decision(needs_rewrite=True)), rewriter=rewriter)
        await collect(service.stream_answer(self.context, "그 기법은 어떻게 만드나요?"))
        self.assertEqual(len(rewriter.calls), 1)
        self.assertEqual(len(self.retriever.calls), 1)
        self.assertEqual(self.generator.calls[0][1].status, RetrievalStatus.FOUND)

    async def test_empty_rewrite_keeps_original(self):
        """빈 재작성 문자열만 원질의로 대체하고 정상적으로 검색한다."""
        await collect(self.service(self.baseline_settings(rewrite_mode="always"), rewriter=FakeRewriter(" ")).stream_answer(self.context, "원질의"))
        self.assertEqual(self.retriever.calls[0][0], "원질의")

    async def test_rephrase_has_no_search_or_new_sources(self):
        """표현 변경도 공통 생성기에 전체 history를 넘기고 새 출처를 주장하지 않는다."""
        self.context.recent_dialogue.add(role=common_pb2.DIALOGUE_ROLE_USER, text="이전 질문")
        self.context.recent_dialogue.add(role=common_pb2.DIALOGUE_ROLE_ASSISTANT, text="이전 답변")
        service = self.service(self.baseline_settings(retrieval_policy="conditional"),
                               decision_model=FakeDecisionModel(Decision(needs_retrieval=False)))
        events = await collect(service.stream_answer(self.context, "좀 더 짧게 말해줘"))
        self.assertFalse(self.retriever.calls)
        request, result = self.generator.calls[0]
        self.assertEqual([message.text for message in request.recent_dialogue], ["이전 질문", "이전 답변"])
        self.assertEqual(request.question, "좀 더 짧게 말해줘")
        self.assertEqual(result.status, RetrievalStatus.NOT_REQUESTED)
        self.assertTrue(all(type(e) is rag_port.TextDelta for e in events))

    async def test_rephrase_without_previous_answer_uses_common_generator(self):
        """history가 없다는 정보도 LLM에 전달해 고정 문구 없이 확인 질문을 만들게 한다."""
        service = self.service(self.baseline_settings(retrieval_policy="conditional"),
                               decision_model=FakeDecisionModel(Decision(needs_retrieval=False)))
        await collect(service.stream_answer(self.context, "요약해줘"))
        self.assertEqual(len(self.generator.calls), 1)
        self.assertEqual(self.generator.calls[0][0].recent_dialogue, ())
        self.assertEqual(self.generator.calls[0][1].status, RetrievalStatus.NOT_REQUESTED)
        self.assertFalse(self.retriever.calls)

    async def test_low_confidence_and_timeout_preserve_always_rewrite(self):
        """불확실한 판단/시간 초과에서도 명시적으로 켠 재작성을 수행한다."""
        decider = FakeDecisionModel(Decision(needs_retrieval=False, retrieval_confidence=0.1))
        rewriter = FakeRewriter()
        await collect(self.service(self.baseline_settings(retrieval_policy="conditional", rewrite_mode="always"),
                                  decision_model=decider, rewriter=rewriter).stream_answer(self.context, "기와 용도"))
        self.assertEqual(len(self.retriever.calls), 1)
        self.assertEqual(self.retriever.calls[0][0], rewriter.text)
        self.assertEqual(len(rewriter.calls), 1)

        class SlowDecision:
            """시간 제한을 초과하는 판단자."""
            async def decide(self, request):
                """wait_for가 취소할 때까지 기다린다."""
                await asyncio.Event().wait()

        with self.assertLogs("glance_core.rag.service", level="WARNING"):
            await collect(self.service(self.baseline_settings(retrieval_policy="conditional", rewrite_mode="always", timeout_seconds=0.02),
                                      decision_model=SlowDecision(), rewriter=rewriter).stream_answer(self.context, "기와 용도"))
        self.assertEqual(len(self.retriever.calls), 2)
        self.assertEqual(self.retriever.calls[-1][0], rewriter.text)
        self.assertEqual(len(rewriter.calls), 2)

    async def test_invalid_decision_result_retrieves_original(self):
        """잘못된 공급자 반환값을 남겨 두지 않고 원질의 검색으로 복구한다."""
        decider = FakeDecisionModel()
        decider.result = {"needs_retrieval": False}
        with self.assertLogs("glance_core.rag.service", level="WARNING"):
            await collect(self.service(self.baseline_settings(retrieval_policy="conditional"), decision_model=decider).stream_answer(self.context, "기와 용도"))
        self.assertEqual(len(self.retriever.calls), 1)
        for invalid in ({"needs_retrieval": "false"}, {"needs_rewrite": 1}):
            with self.subTest(invalid=invalid), self.assertRaises(RagAdapterError):
                Decision(**invalid)

    async def test_decision_failures_execute_enabled_work_and_do_not_log_provider_text(self):
        """판단 장애는 키워드 규칙 없이 검색으로 복구하고 예외의 민감한 본문을 숨긴다."""
        for policy, rewrite_mode in product(("always", "conditional"), ("off", "always", "conditional")):
            if policy == "always" and rewrite_mode != "conditional":
                continue  # 이 두 조합은 판단 호출 자체가 없습니다.
            for error_type in (TimeoutError, OSError, RagAdapterError):
                with self.subTest(policy=policy, rewrite_mode=rewrite_mode, error=error_type):
                    class FailedDecision:
                        """정규화된 Jev 호출 오류를 재현하는 대역."""
                        async def decide(self, request):
                            """공급자 응답 본문에 민감한 값이 포함되는 상황을 재현한다."""
                            raise error_type("sensitive-provider-text")

                    rewriter, retriever = FakeRewriter(), FakeRetriever()
                    service = self.service(self.baseline_settings(retrieval_policy=policy, rewrite_mode=rewrite_mode),
                                           decision_model=FailedDecision(), rewriter=rewriter, retriever=retriever)
                    with self.assertLogs("glance_core.rag.service", level="WARNING") as logs:
                        await collect(service.stream_answer(self.context, "안녕하세요"))
                    self.assertEqual(retriever.calls[0][0], "안녕하세요" if rewrite_mode == "off" else rewriter.text)
                    self.assertEqual(len(retriever.calls), 1)
                    self.assertEqual(len(rewriter.calls), int(rewrite_mode != "off"))
                    self.assertNotIn("sensitive-provider-text", " ".join(logs.output))
                    self.assertIn("RAG decision fallback", " ".join(logs.output))

    async def test_decision_fallback_keeps_artwork_guard(self):
        """낮은 confidence의 기본 검색 정책도 미확정/미매핑 작품에서 실제 검색을 하지 않는다."""
        rewriter = FakeRewriter()
        decider = FakeDecisionModel(Decision(needs_retrieval=False, needs_rewrite=True, retrieval_confidence=0.1, rewrite_confidence=0.1))
        service = self.service(self.baseline_settings(retrieval_policy="conditional", rewrite_mode="always"),
                               decision_model=decider, rewriter=rewriter)
        for artwork in ("", "UNKNOWN"):
            with self.subTest(artwork=artwork):
                events = await collect(service.stream_answer(make_context(artwork), "질문"))
                self.assertEqual(events, [ArtworkIdentificationRequired()])
        self.assertFalse(self.generator.calls)
        await collect(service.stream_answer(make_context("missing"), "질문"))
        self.assertEqual(len(self.generator.calls), 1)
        self.assertEqual(self.generator.calls[0][1].reason, "unmapped_artwork")
        self.assertFalse(rewriter.calls)
        self.assertFalse(self.retriever.calls)

    async def test_unexpected_decider_bug_is_not_silently_recovered(self):
        """복구 대상 API 오류가 아닌 구현 버그를 정상 판단 실패로 숨기지 않는다."""
        class BrokenDecision:
            """어댑터 구현 버그 대역."""
            async def decide(self, request):
                """정규화된 API 오류와 구별되는 예외를 발생시킨다."""
                raise RuntimeError("implementation bug")

        with self.assertRaises(RuntimeError):
            await collect(self.service(self.baseline_settings(retrieval_policy="conditional"),
                                      decision_model=BrokenDecision()).stream_answer(self.context, "질문"))
        self.assertFalse(self.retriever.calls)
        self.assertFalse(self.generator.calls)

    async def test_provider_errors_and_scope_leaks_are_not_no_evidence(self):
        """실행 오류를 정상적인 무근거 결과로 숨기지 않는다."""
        class BrokenRetriever:
            """DB 장애 대역."""
            async def retrieve(self, query, scope, *, rerank_enabled=False):
                """호출 오류를 발생시킨다."""
                raise OSError("database unavailable")

        with self.assertRaises(OSError):
            await collect(self.service(retriever=BrokenRetriever()).stream_answer(self.context, "질문"))
        with self.assertRaises(RagAdapterError):
            await collect(self.service(retriever=FakeRetriever([make_evidence(record_id="wrong")])).stream_answer(self.context, "질문"))

    async def test_cancel_propagates_at_each_external_stage(self):
        """판단·재작성·검색·생성 대기 중 취소가 정상 결과로 변하지 않는다."""
        for stage in ("decision", "rewrite", "retrieval", "generation"):
            with self.subTest(stage=stage):
                started = asyncio.Event()
                closed = asyncio.Event()

                async def blocked(*args, **kwargs):
                    """외부 호출 대기를 모사하고 취소 정리를 기록한다."""
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        closed.set()

                decider, rewriter, retriever, generator = FakeDecisionModel(), FakeRewriter(), FakeRetriever(), FakeGenerator()
                if stage == "decision":
                    decider.decide = blocked
                elif stage == "rewrite":
                    rewriter.rewrite = blocked
                elif stage == "retrieval":
                    retriever.retrieve = blocked
                else:
                    async def stream(*args, **kwargs):
                        """첫 delta 이전의 모델 대기를 모사한다."""
                        await blocked()
                        yield "unreachable"
                    generator.stream = stream
                service = self.service(self.baseline_settings(retrieval_policy="conditional", rewrite_mode="always"),
                                       decision_model=decider, rewriter=rewriter, retriever=retriever, generator=generator)
                task = asyncio.create_task(collect(service.stream_answer(self.context, "질문")))
                await asyncio.wait_for(started.wait(), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(closed.is_set())

    async def test_slow_consumer_and_early_close(self):
        """TTS 소비 속도는 delta timeout과 독립적이며 소비 중단은 스트림을 닫는다."""
        stream = self.service(self.baseline_settings(timeout_seconds=0.01)).stream_answer(self.context, "질문")
        await anext(stream)  # 출처
        await anext(stream)  # 첫 delta
        await asyncio.sleep(0.03)
        self.assertIs(type(await anext(stream)), rag_port.TextDelta)
        await stream.aclose()
        self.assertTrue(self.generator.closed)

    async def test_generator_context_is_preserved_across_deltas_and_close(self):
        """공급자 generator의 ContextVar token을 생성한 task에서 정리한다."""
        marker = contextvars.ContextVar("rag-test-context", default="outside")

        class ContextGenerator:
            """ContextVar를 사용하는 실제 SDK 스트림의 수명을 모사한다."""
            async def stream(self, request, retrieval):
                """같은 실행 문맥에서 여러 delta와 finally를 처리해야 한다."""
                token = marker.set("inside")
                try:
                    yield "one"
                    yield "two"
                finally:
                    marker.reset(token)

        for early_close in (False, True):
            with self.subTest(early_close=early_close):
                stream = self.service(generator=ContextGenerator()).stream_answer(self.context, "질문")
                await anext(stream)  # 출처
                await anext(stream)  # 첫 delta
                if not early_close:
                    await collect(stream)
                await stream.aclose()
                self.assertEqual(marker.get(), "outside")
        # 실제 Core Voice는 delta마다 새 task에서 anext를 호출한다.
        events = self.service(generator=ContextGenerator()).stream_answer(self.context, "질문")
        texts = rag_port.text_deltas(events, lambda: "부족")
        self.assertEqual(await collect(iter_phrases(texts)), ["onetwo"])
        self.assertEqual(marker.get(), "outside")

    async def test_generation_timeout_closes_provider_without_hanging_queue(self):
        """생성 task 오류가 빈 큐에서 기다리는 소비자에게 전달되어야 한다."""
        closed = asyncio.Event()

        class SlowGenerator:
            """첫 텍스트를 내기 전에 지연되는 공급자."""
            async def stream(self, request, retrieval):
                """시간 초과의 취소와 하위 스트림 정리를 관찰한다."""
                try:
                    await asyncio.Event().wait()
                    yield "unreachable"
                finally:
                    closed.set()

        with self.assertRaises(TimeoutError):
            await collect(self.service(self.baseline_settings(timeout_seconds=0.02), generator=SlowGenerator()).stream_answer(self.context, "질문"))
        self.assertTrue(closed.is_set())

    async def test_snapshot_and_parallel_turns_do_not_share_request_state(self):
        """병렬 턴의 질문과 식별자가 분리되고 protobuf 변경이 snapshot에 반영되지 않는다."""
        request = RagRequest.from_core(self.context, "원질문")
        self.context.artwork.title = "수정된 제목"
        self.assertEqual(request.artwork_title, "청자로 만든 기와")
        service = self.service()
        await asyncio.gather(collect(service.stream_answer(make_context(turn_id="one"), "질문1")),
                             collect(service.stream_answer(make_context(turn_id="two"), "질문2")))
        self.assertEqual({(call[0].turn_id, call[0].question) for call in self.generator.calls}, {("one", "질문1"), ("two", "질문2")})


class ConfigurationAndPromptTests(unittest.IsolatedAsyncioTestCase):
    """설정 파싱, 비밀값 숨김, 프롬프트의 근거·대화 분리 검사."""

    def test_env_modes_and_secrets(self):
        """RAG 전용 키만 읽고 repr에는 비밀값을 노출하지 않는다."""
        settings = RagSettings.from_env({"RAG_RETRIEVAL_POLICY": "conditional", "RAG_REWRITE_MODE": "conditional",
            "RAG_RETRIEVAL_MODE": "hybrid", "RAG_LLM_API_KEY": "secret-llm",
            "RAG_EMBEDDING_API_KEY": "secret-embedding", "OPENAI_API_KEY": "ignored"})
        self.assertEqual(settings.retrieval_policy, "conditional")
        self.assertTrue(settings.requires_decision)
        self.assertEqual(settings.retrieval_mode, "hybrid")
        self.assertNotIn("secret", repr(settings))
        self.assertEqual(RagSettings.from_env({"OPENAI_API_KEY": "ignored"}).llm_api_key, "")

    def test_invalid_configuration_and_missing_adapters(self):
        """잘못된 선택과 지원되지 않은 모드를 기본값으로 숨기지 않는다."""
        for values in ({"RAG_RETRIEVAL_POLICY": "rules"}, {"RAG_REWRITE_MODE": "jev"}, {"RAG_RERANK_ENABLED": "yes"},
                       {"RAG_RRF_K": "0"}, {"RAG_TIMEOUT_SECONDS": "nan"},
                       {"RAG_FINAL_K": "100"}, {"RAG_RERANK_ENABLED": "true"}):
            with self.subTest(values=values), self.assertRaises(RagConfigurationError):
                RagSettings.from_env(values)
        for settings in (RagSettings(retrieval_policy="conditional"), RagSettings(rewrite_mode="always"), RagSettings(rewrite_mode="conditional")):
            with self.assertRaises(RagConfigurationError):
                RagService(settings, resolver=StaticArtworkResolver({}), retriever=FakeRetriever(), generator=FakeGenerator())

    def test_obsolete_environment_names_are_explicit_migration_errors(self):
        """빈 값과 새 설정 동시 사용도 거절해 이전 템플릿의 조용한 오동작을 막는다."""
        for key in ("RAG_ROUTING_MODE", "RAG_REWRITE_DECIDER"):
            for value in ("", "rules", "jev", "sensitive-old-value"):
                with self.subTest(key=key, value=value):
                    with self.assertRaises(RagConfigurationError) as raised:
                        RagSettings.from_env({key: value, "RAG_RETRIEVAL_POLICY": "conditional"})
                    self.assertIn(key, str(raised.exception))
                    self.assertIn("RAG_RETRIEVAL_POLICY", str(raised.exception))
                    self.assertNotIn("sensitive-old-value", str(raised.exception))
        defaults = RagSettings.from_env({})
        self.assertEqual(defaults.retrieval_policy, "conditional")
        self.assertEqual(defaults.rewrite_mode, "conditional")
        self.assertTrue(defaults.requires_decision)
        explicit = RagSettings.from_env({"RAG_RETRIEVAL_POLICY": "always", "RAG_REWRITE_MODE": "off"})
        self.assertEqual(explicit.retrieval_policy, "always")
        self.assertEqual(explicit.rewrite_mode, "off")
        self.assertFalse(explicit.requires_decision)

    async def test_generation_prompt_keeps_evidence_separate(self):
        """같은 생성기에 질문·전체 대화·검색 상태·근거를 분리해 전달한다."""
        model = FakeTextModel()
        context = make_context()
        context.recent_dialogue.add(role=common_pb2.DIALOGUE_ROLE_USER, text="이전 질문")
        context.recent_dialogue.add(role=common_pb2.DIALOGUE_ROLE_ASSISTANT, text="이전 답변")
        request = RagRequest.from_core(context, "질문")
        generator = PromptAnswerGenerator(model)
        retrieval = RetrievalResult(RetrievalStatus.FOUND, (make_evidence(),))
        self.assertEqual(await collect(generator.stream(request, retrieval)), ["답변", "입니다."])
        instructions, raw = model.calls[0]
        data = json.loads(raw)
        self.assertEqual(data["question"], "질문")
        self.assertIsNone(data["evidence"][0]["source_url"])
        self.assertEqual(data["recent_dialogue"], [{"role": "user", "text": "이전 질문"}, {"role": "assistant", "text": "이전 답변"}])
        self.assertEqual(data["retrieval"], {"status": "found", "reason": None})
        self.assertNotIn("previous_answer", data)
        self.assertNotIn("session_id", raw)
        self.assertIn("background", instructions)
        self.assertTrue(model.closed)

    async def test_empty_evidence_states_use_same_prompt_without_losing_history(self):
        """빈 근거의 원인만 바꾸고 인사·요약용 별도 프롬프트를 선택하지 않는다."""
        model = FakeTextModel()
        context = make_context()
        context.recent_dialogue.add(role=common_pb2.DIALOGUE_ROLE_ASSISTANT, text="과거 설명")
        request = RagRequest.from_core(context, "짧게 말해줘")
        generator = PromptAnswerGenerator(model)
        for result in (
            RetrievalResult(RetrievalStatus.NOT_REQUESTED),
            RetrievalResult(RetrievalStatus.EMPTY),
            RetrievalResult(RetrievalStatus.UNAVAILABLE, reason="unconfirmed_artwork"),
        ):
            await collect(generator.stream(request, result))
            data = json.loads(model.calls[-1][1])
            self.assertEqual(data["retrieval"]["status"], result.status.value)
            self.assertEqual(data["evidence"], [])
            self.assertEqual(data["recent_dialogue"], [{"role": "assistant", "text": "과거 설명"}])
        self.assertEqual(len({instructions for instructions, _ in model.calls}), 1)

    def test_retrieval_result_rejects_contradictory_state(self):
        """근거 유무와 검색 상태가 어긋나는 입력을 생성기에 넘기지 않는다."""
        for kwargs in (
            {"status": "found"},
            {"status": "empty", "evidence": [make_evidence()]},
            {"status": "not_requested", "evidence": [make_evidence()]},
            {"status": "unavailable"},
            {"status": "empty", "reason": "unmapped_artwork"},
            {"status": "invalid"},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(RagAdapterError):
                RetrievalResult(**kwargs)

    async def test_query_rewriter_limits_and_closes_model_stream(self):
        """재작성 결과를 연결하고 크기 초과 시 하위 스트림을 닫는다."""
        request = RagRequest.from_core(make_context(), "질문")
        model = FakeTextModel(("청자 ", "기와?"))
        self.assertEqual(await PromptQueryRewriter(model).rewrite(request), "청자 기와?")
        self.assertTrue(model.closed)
        model = FakeTextModel(("too long",))
        with self.assertRaises(RagAdapterError):
            await PromptQueryRewriter(model, max_characters=2).rewrite(request)
        self.assertTrue(model.closed)

    def test_payload_preserves_source_and_rejects_missing_records(self):
        """knowledge-index payload를 읽을 때 잘못된 배열을 거절한다."""
        payload = {"chunk_id": "c", "parent_doc_id": "d", "title": "제목", "text": "근거", "doc_type": "background",
                   "metadata": {"source": "백과사전", "source_url": None, "record_ids": ["r"]}}
        item = Evidence.from_payload(payload)
        self.assertEqual(item.record_ids, ("r",))
        self.assertIsNone(item.source_url)
        payload["metadata"]["record_ids"] = "r"
        with self.assertRaises(RagAdapterError):
            Evidence.from_payload(payload)


if __name__ == "__main__":
    unittest.main()
