"""S3 중앙 타깃 선택과 크롭: 정지 프레임 1장의 S2 검출 결과에서 사용자가 겨눈 물체 하나를 고른다.

프레임 사이 상태(추적·응시 시간)는 두지 않는다. 같은 작품이 이어지는지 확정하는 일은 Core(ArtworkTracker)가 한다.
점수 = conf × 중심성 × 크기 가중치. 가장 높은 박스가 min_score 미만이면 타깃 없음으로 보고 S5·S6을 건너뛴다.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import cv2
import numpy as np

from glance_vision.detection import Detection
from glance_vision.targeting.config import TargetingConfig


@dataclass(frozen=True)
class Candidate:
    detection: Detection
    centrality: float
    size_weight: float
    score: float


@dataclass(frozen=True)
class TargetResult:
    """target이 None이면 타깃 없음. candidates는 점수 내림차순(확인·로그용)."""

    target: Candidate | None
    candidates: list[Candidate]
    crop_box: tuple[int, int, int, int] | None  # 정사각 크롭 영역 x1, y1, x2, y2 (화면 밖 포함 가능)


def centrality(detection: Detection, width: int, height: int, sigma: float) -> float:
    cx, cy = detection.center
    d2 = (cx / width - 0.5) ** 2 + (cy / height - 0.5) ** 2
    return math.exp(-d2 / (2 * sigma * sigma))


def size_weight(detection: Detection, width: int, height: int, size_full: float) -> float:
    area = (detection.x2 - detection.x1) * (detection.y2 - detection.y1) / (width * height)
    return min(1.0, area / size_full)


def score_candidates(detections: list[Detection], width: int, height: int, config: TargetingConfig) -> list[Candidate]:
    candidates = []
    for detection in detections:
        c = centrality(detection, width, height, config.center_sigma)
        s = size_weight(detection, width, height, config.size_full)
        candidates.append(Candidate(detection, c, s, detection.conf * c * s))
    return sorted(candidates, key=lambda candidate: -candidate.score)


def square_crop_box(detection: Detection, margin: float) -> tuple[int, int, int, int]:
    """박스 중심에 맞춘 정사각형(긴 변 × (1 + 2·margin)). 종횡비를 바꾸지 않으려고 늘리지 않고 넓힌다."""
    cx, cy = detection.center
    side = max(detection.x2 - detection.x1, detection.y2 - detection.y1) * (1 + 2 * margin)
    x1, y1 = round(cx - side / 2), round(cy - side / 2)
    side = max(1, round(side))
    return x1, y1, x1 + side, y1 + side


def crop_square(image: np.ndarray, box: tuple[int, int, int, int], pad_value: int) -> np.ndarray:
    """box 영역을 잘라 내고, 화면 밖으로 나간 부분은 pad_value로 채운다."""
    height, width = image.shape[:2]
    x1, y1, x2, y2 = box
    inner = image[max(0, y1):min(height, y2), max(0, x1):min(width, x2)]
    return cv2.copyMakeBorder(inner, max(0, -y1), max(0, y2 - height), max(0, -x1), max(0, x2 - width),
                              cv2.BORDER_CONSTANT, value=(pad_value,) * 3)


def select_target(detections: list[Detection], width: int, height: int, config: TargetingConfig) -> TargetResult:
    candidates = score_candidates(detections, width, height, config)
    if not candidates or candidates[0].score < config.min_score:
        return TargetResult(None, candidates, None)
    target = candidates[0]
    return TargetResult(target, candidates, square_crop_box(target.detection, config.crop_margin))
