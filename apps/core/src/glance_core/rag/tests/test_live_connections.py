"""명시적으로 실행하는 실제 연결 smoke 테스트. 정확도·속도·비용 평가는 하지 않는다.

RAG_RUN_LIVE_TESTS=1일 때만 외부 API를 호출한다. 실행을 요청한 경우 필수 설정
누락이나 공급자 오류는 skip이 아닌 실패다. 실행 방법은 이 디렉터리 README를 따른다.
"""

import os
import unittest

from glance.v1 import common_pb2
from glance_core.orchestration.rag_port import SourcesFound, TextDelta
from glance_core.rag.llm import PromptAnswerGenerator
from glance_core.rag.retriever import ConfigurableRetriever, StaticArtworkResolver
from glance_core.rag.schemas import Decision, RagRequest
from glance_core.rag.service import RagService
from glance_core.rag.tests.live_support import (
    LiveDenseStore, LiveJevDecision, LiveOpenAITextModel, LiveQueryEmbedder, live_settings,
)

RECORD_ID = "760_27001"
TITLE = "뿔잔"
QUESTION = "뿔잔을 가야에서 만들었다고 보는 이유는 무엇인가요?"


def smoke_context() -> common_pb2.TurnContext:
    """한 전시품의 명시적인 테스트용 문맥. record_id와 동일한 테스트 artwork_id를 사용한다."""
    return common_pb2.TurnContext(
        ref=common_pb2.TurnRef(metadata=common_pb2.RequestMetadata(session_id="rag-smoke", request_id="rag-smoke-request"),
                              turn_id="rag-smoke-turn", artwork_context_version=1),
        artwork=common_pb2.ArtworkRef(artwork_id=RECORD_ID, title=TITLE), language="ko-KR",
    )


@unittest.skipUnless(os.environ.get("RAG_RUN_LIVE_TESTS") == "1", "실제 API 호출은 RAG_RUN_LIVE_TESTS=1로 명시적으로 실행")
class LiveConnectionsTest(unittest.IsolatedAsyncioTestCase):
    """각 테스트는 독립적으로 실행 가능하며 실제 공급자를 대역으로 바꾸지 않는다."""

    def setUp(self):
        """환경과 실제 HTTP 어댑터를 준비한다. 여기서는 네트워크 요청을 보내지 않는다."""
        self.settings = live_settings()
        self.context = smoke_context()
        self.resolver = StaticArtworkResolver({RECORD_ID: (RECORD_ID,)})
        self.store = LiveDenseStore(self.settings)
        self.retriever = ConfigurableRetriever(self.settings, embedder=LiveQueryEmbedder(self.settings), dense_store=self.store)

    async def test_01_embedding_and_qdrant_retrieval(self):
        """실제 질문 벡터로 기존 collection을 검색해 해당 record_id의 본문을 읽는다."""
        await self.store.check_collection()
        evidence = await self.retriever.retrieve(QUESTION, self.resolver.resolve(RECORD_ID))
        self.assertTrue(evidence, "대상 전시품의 실제 검색 근거가 반환되지 않았습니다")
        self.assertTrue(all(RECORD_ID in item.record_ids and item.text.strip() for item in evidence))
        print(f"[live] Retrieval OK: record_id={RECORD_ID}, chunks={len(evidence)}", flush=True)

    async def test_02_jev_returns_two_decisions(self):
        """실제 Jev 요청 성공과 반환 타입만 확인한다. 판단값의 정답률은 검사하지 않는다."""
        decision = await LiveJevDecision(self.settings).decide(RagRequest.from_core(self.context, QUESTION))
        self.assertIsInstance(decision, Decision)
        self.assertIs(type(decision.needs_retrieval), bool)
        self.assertIs(type(decision.needs_rewrite), bool)
        print("[live] Jev OK: needs_retrieval/needs_rewrite 응답 형식 확인", flush=True)

    async def test_03_openai_answer_reaches_core_event_contract(self):
        """실제 검색 근거를 생성 모델에 넣고 Core가 받을 출처·답변 이벤트까지 확인한다."""
        await self.store.check_collection()
        model = LiveOpenAITextModel(self.settings)
        service = RagService(self.settings, resolver=self.resolver, retriever=self.retriever,
                             generator=PromptAnswerGenerator(model))
        events = [event async for event in service.stream_answer(self.context, QUESTION)]
        sources = [event for event in events if isinstance(event, SourcesFound)]
        deltas = [event.text for event in events if isinstance(event, TextDelta)]
        self.assertTrue(sources and sources[0].sources, "실제 검색 출처가 반환되지 않았습니다")
        self.assertTrue(all(isinstance(event, (SourcesFound, TextDelta)) for event in events))
        self.assertTrue(model.completed, "OpenAI가 정상 완료되지 않았습니다")
        self.assertGreater(model.delta_count, 0, "실제 스트리밍 text delta가 없습니다")
        answer = "".join(deltas).strip()
        self.assertTrue(answer, "Core로 전달할 답변 본문이 비어 있습니다")
        print(f"[live] OpenAI → RagService OK: {answer}", flush=True)


if __name__ == "__main__":
    unittest.main()
