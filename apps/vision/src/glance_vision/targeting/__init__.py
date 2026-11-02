"""S3 중앙 타깃 선택과 크롭: S2 검출 결과에서 화면 중앙의 물체 하나를 고르고 정사각 크롭을 만든다."""

from glance_vision.targeting.config import TargetingConfig, load_targeting_config
from glance_vision.targeting.selector import (
    Candidate,
    TargetResult,
    centrality,
    crop_square,
    score_candidates,
    select_target,
    size_weight,
    square_crop_box,
)

__all__ = [
    "Candidate",
    "TargetResult",
    "TargetingConfig",
    "centrality",
    "crop_square",
    "load_targeting_config",
    "score_candidates",
    "select_target",
    "size_weight",
    "square_crop_box",
]
