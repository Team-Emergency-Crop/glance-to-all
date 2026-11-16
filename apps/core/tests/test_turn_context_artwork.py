"""확정한 작품이 사용자 음성 턴의 TurnContext로 전달되는지 확인한다. 네트워크는 쓰지 않는다."""

import unittest

from fake_rag import FakeRag
from glance.v1 import common_pb2, vision_pb2

from glance_core.orchestration.sessions import SessionStore
from glance_core.orchestration.voice_turn import run_voice_turn
from glance_core.voice import AudioFileResult, AudioPayload, TranscriptResult

PCM = b"\x00\x00" * 160
RECOGNIZED = vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED
NO_ARTWORK = vision_pb2.RECOGNITION_OUTCOME_NO_ARTWORK


class RecordingRag(FakeRag):
    """FakeRag에 더해, 받은 TurnContext와 질문을 기록한다."""

    def __init__(self) -> None:
        super().__init__()
        self.contexts: list[common_pb2.TurnContext] = []
        self.questions: list[str] = []
        self.auto_flags: list[bool] = []

    async def stream_answer(self, context, question, *, is_auto_commentary=False):
        self.auto_flags.append(is_auto_commentary)
        self.contexts.append(context)
        self.questions.append(question)
        async for event in super().stream_answer(context, question, is_auto_commentary=is_auto_commentary):
            yield event


class FakeVoice:
    async def stream_synthesize(self, text):
        yield await self.synthesize(text)

    async def transcribe(self, audio):
        return TranscriptResult(text="이 작품은 무엇인가요?")

    async def synthesize(self, text):
        audio = AudioPayload(b"\x01\x00" * 240, 24000)
        return AudioFileResult(data=audio.to_wav(), sample_rate_hz=24000, channels=1, sample_count=240)


class TurnContextArtworkTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = SessionStore().create()
        self.rag = RecordingRag()

    def confirm(self, artwork_id):
        selected = common_pb2.ArtworkRef(artwork_id=artwork_id)
        for _ in range(self.session.artwork.confirm_frames):
            self.session.artwork.observe(RECOGNIZED, selected)

    def clear(self):
        for _ in range(self.session.artwork.clear_frames):
            self.session.artwork.observe(NO_ARTWORK, None)

    async def ask(self) -> common_pb2.TurnContext:
        async def send_event(event):
            pass

        async def send_binary(data):
            pass

        turn_id = self.session.start_turn("U1")
        before = len(self.rag.contexts)
        await run_voice_turn(self.session, turn_id, PCM, FakeVoice(), self.rag, send_event, send_binary)
        self.assertEqual(len(self.rag.contexts), before + 1)
        return self.rag.contexts[-1]

    async def test_confirmed_artwork_reaches_context(self):
        self.confirm("a")
        context = await self.ask()
        self.assertTrue(context.HasField("artwork"))
        self.assertEqual(context.artwork.artwork_id, "a")
        self.assertEqual(context.ref.artwork_context_version, self.session.artwork.context_version)
        self.assertEqual(context.ref.artwork_context_version, 1)
        self.assertEqual(context.ref.metadata.session_id, self.session.session_id)

    async def test_voice_question_turn_is_not_auto_commentary(self):
        self.confirm("a")
        await self.ask()
        self.assertEqual(self.rag.auto_flags, [False])

    async def test_no_artwork_before_confirmation(self):
        context = await self.ask()
        self.assertFalse(context.HasField("artwork"))
        self.assertEqual(context.ref.artwork_context_version, 0)

    async def test_cleared_artwork_is_none(self):
        self.confirm("a")
        self.clear()
        self.assertIsNone(self.session.artwork.current)
        context = await self.ask()
        self.assertFalse(context.HasField("artwork"))

    async def test_switch_from_a_to_b_uses_b(self):
        self.confirm("a")
        first = await self.ask()
        self.confirm("b")
        second = await self.ask()
        self.assertEqual(first.artwork.artwork_id, "a")
        self.assertEqual(second.artwork.artwork_id, "b")
        self.assertEqual(first.ref.artwork_context_version, 1)
        self.assertEqual(second.ref.artwork_context_version, 2)


if __name__ == "__main__":
    unittest.main()
