import unittest

from glance.v1 import common_pb2

from glance_core.orchestration.turn_context import DialogueHistory, build_turn_context


class DialogueHistoryTest(unittest.TestCase):
    def test_keeps_only_latest_max_messages(self) -> None:
        history = DialogueHistory(max_messages=3)
        for i in range(5):
            history.add_user(f"u{i}")
        self.assertEqual([m.text for m in history.snapshot()], ["u2", "u3", "u4"])

    def test_default_max_is_eight(self) -> None:
        history = DialogueHistory()
        for i in range(10):
            history.add_assistant(f"a{i}")
        texts = [m.text for m in history.snapshot()]
        self.assertEqual(len(texts), 8)
        self.assertEqual(texts[0], "a2")

    def test_roles(self) -> None:
        history = DialogueHistory()
        history.add_user("q")
        history.add_assistant("a")
        roles = [m.role for m in history.snapshot()]
        self.assertEqual(roles, [common_pb2.DIALOGUE_ROLE_USER, common_pb2.DIALOGUE_ROLE_ASSISTANT])

    def test_ignores_empty_text(self) -> None:
        history = DialogueHistory()
        history.add_user("")
        history.add_assistant("")
        self.assertEqual(history.snapshot(), [])

    def test_snapshot_unaffected_by_later_changes(self) -> None:
        history = DialogueHistory(max_messages=2)
        history.add_user("first")
        snap = history.snapshot()
        history.add_assistant("second")
        history.add_user("third")
        self.assertEqual([m.text for m in snap], ["first"])
        snap[0].text = "mutated"
        self.assertEqual(history.snapshot()[0].text, "second")


class BuildTurnContextTest(unittest.TestCase):
    def test_fields_with_artwork(self) -> None:
        history = DialogueHistory()
        history.add_user("이 작품 뭐야?")
        artwork = common_pb2.ArtworkRef(artwork_id="art-1", title="별이 빛나는 밤")
        ctx = build_turn_context("s1", "t1", artwork, 3, history)
        self.assertEqual(ctx.ref.metadata.session_id, "s1")
        self.assertTrue(ctx.ref.metadata.request_id)
        self.assertEqual(ctx.ref.turn_id, "t1")
        self.assertEqual(ctx.ref.artwork_context_version, 3)
        self.assertEqual(ctx.language, "ko-KR")
        self.assertTrue(ctx.HasField("artwork"))
        self.assertEqual(ctx.artwork.artwork_id, "art-1")
        self.assertEqual([m.text for m in ctx.recent_dialogue], ["이 작품 뭐야?"])

    def test_without_artwork(self) -> None:
        ctx = build_turn_context("s1", "t1", None, 0, DialogueHistory(), language="en-US")
        self.assertFalse(ctx.HasField("artwork"))
        self.assertEqual(ctx.language, "en-US")
        self.assertEqual(len(ctx.recent_dialogue), 0)

    def test_request_id_differs_per_call(self) -> None:
        history = DialogueHistory()
        a = build_turn_context("s1", "t1", None, 1, history)
        b = build_turn_context("s1", "t1", None, 1, history)
        self.assertNotEqual(a.ref.metadata.request_id, b.ref.metadata.request_id)


if __name__ == "__main__":
    unittest.main()
