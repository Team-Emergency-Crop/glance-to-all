"""공개 open_rag 진입점의 실제 기준선 연결. 명시한 경우만 외부 API를 호출합니다."""

import asyncio
import os
import unittest
from contextlib import aclosing

from glance.v1 import common_pb2

from glance_core.rag import SourcesFound, TextDelta, open_rag


@unittest.skipUnless(os.environ.get("RAG_RUN_RUNTIME_LIVE_TESTS") == "1",
                     "실제 runtime 실행은 RAG_RUN_RUNTIME_LIVE_TESTS=1로 선택")
class LiveRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_core_factory_returns_sources_and_text_for_real_artwork(self):
        artwork_id = "760_27001"
        context = common_pb2.TurnContext(
            ref=common_pb2.TurnRef(
                metadata=common_pb2.RequestMetadata(session_id="runtime-live-session", request_id="runtime-live-request"),
                turn_id="runtime-live-turn", artwork_context_version=1,
            ),
            artwork=common_pb2.ArtworkRef(artwork_id=artwork_id, title="뿔잔"), language="ko-KR",
        )
        async with asyncio.timeout(120), open_rag({artwork_id: (artwork_id,)}) as service:
            async with aclosing(service.stream_answer(
                context, "뿔잔을 가야에서 만들었다고 보는 이유는 무엇인가요?",
            )) as stream:
                events = [event async for event in stream]
        self.assertGreater(len(events), 1)
        self.assertIsInstance(events[0], SourcesFound)
        self.assertTrue(events[0].sources)
        self.assertTrue(all(isinstance(event, TextDelta) for event in events[1:]))
        self.assertTrue("".join(event.text for event in events[1:]).strip())


if __name__ == "__main__":
    unittest.main()
