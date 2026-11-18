"""Session의 후보 발화 상태 구조(WS와 무관한 순수 메서드)를 검증한다."""

import unittest

from glance.v1 import common_pb2, vision_pb2

from glance_core.api.events import MAX_SPEECH_BYTES
from glance_core.orchestration.artwork_state import ArtworkTracker
from glance_core.orchestration.sessions import (
    CANDIDATE_INVALIDATED,
    CANDIDATE_MISMATCH,
    CANDIDATE_TOO_LONG,
    MAX_CANDIDATE_BYTES,
    CandidateResult,
    Session,
)

RECOGNIZED = vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED


def make_session() -> Session:
    return Session(session_id="s", artwork=ArtworkTracker(confirm_frames=1))


def show(session: Session, artwork_id: str) -> None:
    session.artwork.observe(RECOGNIZED, common_pb2.ArtworkRef(artwork_id=artwork_id))


class SessionCandidateTest(unittest.TestCase):
    def test_limit_matches_event_contract(self):
        self.assertEqual(MAX_CANDIDATE_BYTES, 480_000)
        self.assertEqual(MAX_CANDIDATE_BYTES, MAX_SPEECH_BYTES)

    def test_normal_flow(self):
        s = make_session()
        turn_id = s.start_turn("u0")
        self.assertTrue(s.start_candidate("c1", turn_id).ok)
        self.assertEqual(s.candidate.held_turn_id, turn_id)
        self.assertTrue(s.add_candidate_bytes("c1", 1000).ok)
        self.assertTrue(s.add_candidate_bytes("c1", 2000).ok)
        self.assertEqual(s.candidate.byte_length, 3000)
        self.assertTrue(s.end_candidate("c1").ok)
        self.assertIsNone(s.candidate)
        self.assertEqual(s.turn_id, turn_id)  # 후보 종료는 보류한 턴을 건드리지 않는다.

    def test_start_without_held_turn(self):
        s = make_session()
        self.assertTrue(s.start_candidate("c1").ok)
        self.assertIsNone(s.candidate.held_turn_id)

    def test_duplicate_start_replaces_and_keeps_only_latest(self):
        s = make_session()
        self.assertEqual(s.start_candidate("c1"), CandidateResult(True))
        s.add_candidate_bytes("c1", 100)
        result = s.start_candidate("c2")
        self.assertEqual((result.ok, result.replaced, result.replaced_id), (True, True, "c1"))
        self.assertEqual(s.candidate.client_utterance_id, "c2")
        self.assertEqual(s.candidate.byte_length, 0)  # 이전 후보의 누적은 이어지지 않는다.

    def test_replaced_id_gets_mismatch(self):
        s = make_session()
        s.start_candidate("c1")
        s.start_candidate("c2")
        self.assertEqual(s.add_candidate_bytes("c1", 10).code, CANDIDATE_MISMATCH)
        self.assertEqual(s.end_candidate("c1").code, CANDIDATE_MISMATCH)
        self.assertEqual(s.cancel_candidate("c1").code, CANDIDATE_MISMATCH)
        self.assertEqual(s.candidate.client_utterance_id, "c2")  # 최신 후보는 그대로다.
        self.assertTrue(s.add_candidate_bytes("c2", 10).ok)
        self.assertTrue(s.end_candidate("c2").ok)

    def test_over_limit_marks_error(self):
        s = make_session()
        s.start_candidate("c1")
        self.assertTrue(s.add_candidate_bytes("c1", MAX_CANDIDATE_BYTES).ok)  # 정확히 상한은 허용
        result = s.add_candidate_bytes("c1", 1)
        self.assertEqual((result.ok, result.code), (False, CANDIDATE_TOO_LONG))
        self.assertEqual(s.candidate.error, CANDIDATE_TOO_LONG)
        self.assertEqual(s.add_candidate_bytes("c1", 1).code, CANDIDATE_TOO_LONG)
        self.assertEqual(s.candidate.byte_length, MAX_CANDIDATE_BYTES + 1)  # 오류 뒤에는 더 쌓지 않는다.
        self.assertEqual(s.end_candidate("c1").code, CANDIDATE_TOO_LONG)
        self.assertIsNone(s.candidate)

    def test_held_turn_cancel_invalidates(self):
        s = make_session()
        turn_id = s.start_turn("u0")
        s.start_candidate("c1", turn_id)
        s.cancel_turn("barge_in")
        self.assertIsNone(s.candidate)
        self.assertEqual(s.add_candidate_bytes("c1", 10).code, CANDIDATE_MISMATCH)
        self.assertIsNone(s.turn_id)  # 해설 턴은 재개되지 않는다.

    def test_held_turn_replaced_invalidates(self):
        s = make_session()
        s.start_candidate("c1", s.start_turn("u0"))
        s.start_turn("u1")  # 새 턴이 이전 턴을 교체(취소)한다.
        self.assertIsNone(s.candidate)

    def test_other_turn_cancel_keeps_candidate(self):
        s = make_session()
        s.start_turn("u0")
        s.start_candidate("c1", "some-other-turn")
        s.cancel_turn("barge_in")
        self.assertIsNotNone(s.candidate)

    def test_artwork_switch_invalidates(self):
        s = make_session()
        show(s, "a")
        s.start_candidate("c1", s.start_turn("u0"))
        s.add_candidate_bytes("c1", 10)
        show(s, "b")
        result = s.add_candidate_bytes("c1", 10)
        self.assertEqual((result.ok, result.code), (False, CANDIDATE_INVALIDATED))
        self.assertIsNone(s.candidate)

    def test_artwork_switch_invalidates_on_end(self):
        s = make_session()
        show(s, "a")
        s.start_candidate("c1")
        show(s, "b")
        self.assertEqual(s.end_candidate("c1").code, CANDIDATE_INVALIDATED)
        self.assertIsNone(s.candidate)

    def test_explicit_invalidate_and_start_after_switch(self):
        s = make_session()
        show(s, "a")
        s.start_candidate("c1")
        self.assertFalse(s.invalidate_stale_candidate())
        show(s, "b")
        self.assertTrue(s.invalidate_stale_candidate())
        self.assertIsNone(s.candidate)
        s.start_candidate("c1")
        show(s, "a")
        self.assertTrue(s.start_candidate("c2").ok)  # 낡은 후보는 start를 막지 않는다.
        self.assertEqual(s.candidate.client_utterance_id, "c2")

    def test_cancel_clears_state(self):
        s = make_session()
        s.start_candidate("c1")
        self.assertTrue(s.cancel_candidate("c1").ok)
        self.assertIsNone(s.candidate)
        self.assertTrue(s.start_candidate("c2").ok)

    def test_wrong_id_or_no_candidate(self):
        s = make_session()
        for call in (s.add_candidate_bytes, s.end_candidate, s.cancel_candidate):
            args = ("c1", 1) if call == s.add_candidate_bytes else ("c1",)
            self.assertEqual(call(*args).code, CANDIDATE_MISMATCH)
        s.start_candidate("c1")
        self.assertEqual(s.end_candidate("other").code, CANDIDATE_MISMATCH)
        self.assertEqual(s.cancel_candidate("other").code, CANDIDATE_MISMATCH)
        self.assertEqual(s.candidate.client_utterance_id, "c1")

    def test_audio_accumulates_and_end_hands_candidate_to_pending_decision(self):
        s = make_session()
        s.start_candidate("c1", "held")
        self.assertTrue(s.add_candidate_audio("c1", b"\x01\x00\x02").ok)
        self.assertTrue(s.add_candidate_audio("c1", b"\x00").ok)
        ended = s.end_candidate("c1")
        self.assertTrue(ended.ok)
        self.assertEqual(bytes(ended.candidate.pcm), b"\x01\x00\x02\x00")
        self.assertEqual(ended.candidate.byte_length, 4)
        self.assertIsNone(s.candidate)
        self.assertIs(s.pending_decision, ended.candidate)

    def test_over_limit_audio_is_not_kept(self):
        s = make_session()
        s.start_candidate("c1")
        chunk = b"\x00\x00" * (MAX_CANDIDATE_BYTES // 2)
        self.assertTrue(s.add_candidate_audio("c1", chunk).ok)
        self.assertEqual(s.add_candidate_audio("c1", b"\x00\x00").code, CANDIDATE_TOO_LONG)
        self.assertEqual(len(s.candidate.pcm), MAX_CANDIDATE_BYTES)
        ended = s.end_candidate("c1")
        self.assertEqual((ended.ok, ended.code), (False, CANDIDATE_TOO_LONG))
        self.assertEqual(ended.candidate.pcm, bytearray())  # 오류 후보는 오디오를 붙들지 않는다.
        self.assertIsNone(s.pending_decision)

    def test_pending_decision_dropped_by_new_candidate_cancel_and_artwork_switch(self):
        s = make_session()
        show(s, "a")
        s.start_candidate("c1")
        s.end_candidate("c1")
        s.start_candidate("c2")
        self.assertIsNone(s.pending_decision)  # 새 후보가 이전 판별을 무효화한다.

        s.end_candidate("c2")
        self.assertTrue(s.cancel_candidate("c2").ok)  # 판별 중 취소
        self.assertIsNone(s.pending_decision)

        s.start_candidate("c3")
        s.end_candidate("c3")
        show(s, "b")
        self.assertTrue(s.invalidate_stale_candidate())
        self.assertIsNone(s.pending_decision)


if __name__ == "__main__":
    unittest.main()
