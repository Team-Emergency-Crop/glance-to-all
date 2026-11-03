"""프레임별 Vision 관측을 모아 현재 작품을 확정한다. 네트워크 호출 없는 순수 로직."""

import logging
import os
from enum import Enum

from glance.v1 import common_pb2, vision_pb2

logger = logging.getLogger(__name__)

# 팀이 정할 임시값이다. 실제 카메라 프레임률과 인식 안정성을 보고 조정한다.
# 환경 변수 ARTWORK_CONFIRM_FRAMES, ARTWORK_CLEAR_FRAMES로 바꿀 수 있다.
DEFAULT_CONFIRM_FRAMES = 1
DEFAULT_CLEAR_FRAMES = 5


def _frames_from_env(name: str, default: int) -> int:
    """비었거나 1 이상의 정수가 아니면 경고를 남기고 기본값을 쓴다."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        logger.warning("%s=%r는 1 이상의 정수가 아니어서 기본값 %d를 씁니다.", name, raw, default)
        return default
    return value


class ArtworkChange(Enum):
    NONE = "none"  # 확정 상태 변화 없음
    SWITCHED = "switched"  # 새 작품으로 확정(처음 확정 포함)
    CLEARED = "cleared"  # 현재 작품을 비움


class ArtworkTracker:
    """context_version 해석(가정): common.proto의 "작품·작가 문맥 변경 시 증가,
    동일 작품 재인식 시 유지"를 따라, 확정되는 artwork_id가 마지막으로 확정했던
    artwork_id와 다를 때만 1 증가한다. 비웠다가 같은 작품이 다시 확정되면 유지하고,
    비울 때는 증가하지 않는다.
    """

    def __init__(
        self,
        confirm_frames: int = DEFAULT_CONFIRM_FRAMES,
        clear_frames: int = DEFAULT_CLEAR_FRAMES,
    ) -> None:
        if confirm_frames < 1 or clear_frames < 1:
            raise ValueError("confirm_frames와 clear_frames는 1 이상이어야 한다")
        self.confirm_frames = confirm_frames
        self.clear_frames = clear_frames
        self.current: common_pb2.ArtworkRef | None = None
        self.context_version = 0
        self.candidate: common_pb2.ArtworkRef | None = None
        self.candidate_count = 0
        self.no_artwork_count = 0
        self._last_confirmed_id: str | None = None

    def observe(
        self,
        outcome: vision_pb2.RecognitionOutcome,
        selected: common_pb2.ArtworkRef | None,
    ) -> ArtworkChange:
        if outcome == vision_pb2.RECOGNITION_OUTCOME_NO_ARTWORK:
            # 작품이 연속으로 사라질 때만 비운다. 후보 연속도 끊긴 것으로 본다.
            self.candidate, self.candidate_count = None, 0
            self.no_artwork_count += 1
            if self.current is not None and self.no_artwork_count >= self.clear_frames:
                self.current = None
                return ArtworkChange.CLEARED
            return ArtworkChange.NONE

        # NO_ARTWORK 외 관측은 NO_ARTWORK 연속을 끊는다.
        self.no_artwork_count = 0
        if outcome != vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED:
            # UNCERTAIN/UNKNOWN/UNSPECIFIED: 현재 작품과 후보 연속 횟수를 건드리지 않는다.
            return ArtworkChange.NONE
        if selected is None or not selected.artwork_id:
            return ArtworkChange.NONE

        if self.current is not None and selected.artwork_id == self.current.artwork_id:
            self.candidate, self.candidate_count = None, 0
            return ArtworkChange.NONE

        if self.candidate is not None and self.candidate.artwork_id == selected.artwork_id:
            self.candidate_count += 1
        else:
            self.candidate, self.candidate_count = selected, 1
        if self.candidate_count < self.confirm_frames:
            return ArtworkChange.NONE

        self.current = selected
        self.candidate, self.candidate_count = None, 0
        if selected.artwork_id != self._last_confirmed_id:
            self.context_version += 1
            self._last_confirmed_id = selected.artwork_id
        return ArtworkChange.SWITCHED


def tracker_from_env() -> ArtworkTracker:
    """호출 시점의 환경 변수로 ArtworkTracker를 만든다(세션마다 호출)."""
    return ArtworkTracker(
        confirm_frames=_frames_from_env("ARTWORK_CONFIRM_FRAMES", DEFAULT_CONFIRM_FRAMES),
        clear_frames=_frames_from_env("ARTWORK_CLEAR_FRAMES", DEFAULT_CLEAR_FRAMES),
    )
