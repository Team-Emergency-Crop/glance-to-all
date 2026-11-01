"""실제 proto 메시지로 만든 가짜 관측으로 ArtworkTracker 확정 규칙을 검증한다."""

import unittest

from glance.v1 import common_pb2, vision_pb2

from glance_core.orchestration.artwork_state import ArtworkChange, ArtworkTracker

RECOGNIZED = vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED
UNCERTAIN = vision_pb2.RECOGNITION_OUTCOME_UNCERTAIN
UNKNOWN = vision_pb2.RECOGNITION_OUTCOME_UNKNOWN
NO_ARTWORK = vision_pb2.RECOGNITION_OUTCOME_NO_ARTWORK


def art(artwork_id):
    return common_pb2.ArtworkRef(artwork_id=artwork_id)


A, B = art("a"), art("b")


def feed(tracker, outcome, selected, times):
    return [tracker.observe(outcome, selected) for _ in range(times)]


class ArtworkTrackerTest(unittest.TestCase):
    def test_confirms_after_n_consecutive(self):
        t = ArtworkTracker(confirm_frames=3)
        self.assertEqual(
            feed(t, RECOGNIZED, A, 3),
            [ArtworkChange.NONE, ArtworkChange.NONE, ArtworkChange.SWITCHED],
        )
        self.assertEqual(t.current.artwork_id, "a")
        self.assertEqual(t.context_version, 1)

    def test_other_artwork_resets_streak(self):
        t = ArtworkTracker(confirm_frames=3)
        feed(t, RECOGNIZED, A, 2)
        t.observe(RECOGNIZED, B)
        feed(t, RECOGNIZED, A, 2)
        self.assertIsNone(t.current)
        self.assertEqual(t.observe(RECOGNIZED, A), ArtworkChange.SWITCHED)

    def test_uncertain_and_unknown_change_nothing(self):
        t = ArtworkTracker(confirm_frames=2)
        feed(t, RECOGNIZED, A, 2)
        self.assertEqual(feed(t, UNCERTAIN, None, 3) + feed(t, UNKNOWN, None, 3),
                         [ArtworkChange.NONE] * 6)
        self.assertEqual(t.current.artwork_id, "a")
        # 후보 연속 횟수도 올리지 않고 초기화하지도 않는다.
        t.observe(RECOGNIZED, B)
        t.observe(UNCERTAIN, None)
        self.assertEqual(t.candidate_count, 1)
        self.assertEqual(t.observe(RECOGNIZED, B), ArtworkChange.SWITCHED)

    def test_clears_after_m_no_artwork(self):
        t = ArtworkTracker(confirm_frames=1, clear_frames=3)
        t.observe(RECOGNIZED, A)
        self.assertEqual(
            feed(t, NO_ARTWORK, None, 3),
            [ArtworkChange.NONE, ArtworkChange.NONE, ArtworkChange.CLEARED],
        )
        self.assertIsNone(t.current)
        self.assertEqual(t.observe(NO_ARTWORK, None), ArtworkChange.NONE)

    def test_no_artwork_streak_broken_by_other_observation(self):
        t = ArtworkTracker(confirm_frames=1, clear_frames=3)
        t.observe(RECOGNIZED, A)
        feed(t, NO_ARTWORK, None, 2)
        t.observe(UNCERTAIN, None)
        feed(t, NO_ARTWORK, None, 2)
        self.assertEqual(t.current.artwork_id, "a")

    def test_context_version_increments_only_on_change(self):
        t = ArtworkTracker(confirm_frames=1, clear_frames=1)
        self.assertEqual(t.context_version, 0)
        t.observe(RECOGNIZED, A)
        self.assertEqual(t.context_version, 1)
        t.observe(RECOGNIZED, B)
        self.assertEqual(t.context_version, 2)
        t.observe(NO_ARTWORK, None)  # 비움은 증가하지 않음
        self.assertEqual(t.context_version, 2)

    def test_same_artwork_recognized_again_keeps_version(self):
        t = ArtworkTracker(confirm_frames=2, clear_frames=1)
        feed(t, RECOGNIZED, A, 2)
        self.assertEqual(feed(t, RECOGNIZED, A, 3), [ArtworkChange.NONE] * 3)
        self.assertEqual(t.context_version, 1)
        # 비운 뒤 같은 작품이 다시 확정돼도 유지(가정).
        t.observe(NO_ARTWORK, None)
        feed(t, RECOGNIZED, A, 2)
        self.assertEqual(t.current.artwork_id, "a")
        self.assertEqual(t.context_version, 1)

    def test_recognized_without_selected_is_ignored(self):
        t = ArtworkTracker(confirm_frames=1)
        self.assertEqual(t.observe(RECOGNIZED, None), ArtworkChange.NONE)
        self.assertIsNone(t.current)


if __name__ == "__main__":
    unittest.main()
