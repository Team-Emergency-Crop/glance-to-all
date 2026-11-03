"""RAG 포트 가짜 구현과 text_deltas 헬퍼 검증."""

import asyncio
import unittest

from glance.v1 import common_pb2
from fake_rag import FakeRag
from glance_core.orchestration.rag_port import (
    InsufficientEvidence, SourcesFound, TextDelta, text_deltas,
)


def make_context():
    return common_pb2.TurnContext(
        ref=common_pb2.TurnRef(
            metadata=common_pb2.RequestMetadata(session_id="s1", request_id="r1"),
            turn_id="t1",
        ),
        artwork=common_pb2.ArtworkRef(artwork_id="art-1"),
        language="ko-KR",
    )


async def collect(stream):
    return [item async for item in stream]


class RagPortTest(unittest.IsolatedAsyncioTestCase):
    async def test_fake_rag_normal_output(self):
        events = await collect(FakeRag().stream_answer(make_context(), "질문"))
        self.assertGreater(len(events), 2)
        self.assertTrue(all(isinstance(e, TextDelta) for e in events[:-1]))
        self.assertIsInstance(events[-1], SourcesFound)
        self.assertTrue(events[-1].sources)

    async def test_fake_rag_insufficient(self):
        events = await collect(FakeRag(insufficient=True).stream_answer(make_context(), "질문"))
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], InsufficientEvidence)

    async def test_text_deltas_yields_only_strings(self):
        stream = FakeRag().stream_answer(make_context(), "질문")
        texts = await collect(text_deltas(stream, lambda: "안내"))
        self.assertEqual(texts, list(FakeRag.DELTAS))
        self.assertTrue(all(isinstance(t, str) for t in texts))

    async def test_text_deltas_insufficient_guidance_once(self):
        stream = FakeRag(insufficient=True).stream_answer(make_context(), "질문")
        texts = await collect(text_deltas(stream, lambda: "자료가 부족합니다."))
        self.assertEqual(texts, ["자료가 부족합니다."])

    async def test_cancel_propagates(self):
        started = asyncio.Event()

        async def endless():
            yield TextDelta("a")
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(collect(text_deltas(endless(), lambda: "x")))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task


if __name__ == "__main__":
    unittest.main()
