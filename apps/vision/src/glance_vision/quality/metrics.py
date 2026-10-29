"""프레임 하나의 품질 지표. 웹 실험실(apps/web/src/capture/frame-metrics.ts)과 같은 정의를 따른다.

- sharpness: 휘도 4방향 Laplacian의 분산. 같은 해상도·같은 장면의 프레임끼리 순위를 매길 때만 의미가 있다.
- sat_ratio: 휘도가 포화 기준 이상인 픽셀 비율(0~1). 유리 반사·백화(glare) 지표.
- brightness: 평균 휘도(0~255).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class FrameMetrics:
    sharpness: float
    sat_ratio: float
    brightness: float


@dataclass(frozen=True)
class Roi:
    x: int
    y: int
    width: int
    height: int

    def as_xywh(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.width, self.height)


def center_roi(width: int, height: int, fraction: float) -> Roi:
    """프레임 중앙에서 가로·세로 각각 fraction 비율만큼의 영역."""
    if width <= 0 or height <= 0:
        raise ValueError("프레임 크기가 유효하지 않습니다.")
    if not (0 < fraction <= 1):
        raise ValueError("영역 비율은 0 초과 1 이하여야 합니다.")
    roi_width = max(1, round(width * fraction))
    roi_height = max(1, round(height * fraction))
    return Roi((width - roi_width) // 2, (height - roi_height) // 2, roi_width, roi_height)


def luma_from_bgr(image_bgr: np.ndarray) -> np.ndarray:
    """BGR uint8 이미지 → 휘도(float64). 가중치는 웹 쪽과 같은 BT.601."""
    if image_bgr.ndim != 3 or image_bgr.shape[2] != 3:
        raise ValueError("H×W×3 BGR 이미지가 필요합니다.")
    b = image_bgr[..., 0].astype(np.float64)
    g = image_bgr[..., 1].astype(np.float64)
    r = image_bgr[..., 2].astype(np.float64)
    return 0.299 * r + 0.587 * g + 0.114 * b


def laplacian_variance(luma: np.ndarray) -> float:
    """4방향 Laplacian(주변 4픽셀 합 − 4×중앙)의 분산. 가장자리 1픽셀은 제외."""
    if luma.ndim != 2 or luma.shape[0] < 3 or luma.shape[1] < 3:
        raise ValueError("지표 계산에는 3×3 이상의 프레임이 필요합니다.")
    center = luma[1:-1, 1:-1]
    response = luma[1:-1, :-2] + luma[1:-1, 2:] + luma[:-2, 1:-1] + luma[2:, 1:-1] - 4.0 * center
    return float(max(0.0, response.var()))


def compute_frame_metrics(image_bgr: np.ndarray, saturation_luma: float = 250.0) -> FrameMetrics:
    luma = luma_from_bgr(image_bgr)
    return FrameMetrics(
        sharpness=laplacian_variance(luma),
        sat_ratio=float(np.count_nonzero(luma >= saturation_luma)) / luma.size,
        brightness=float(luma.mean()),
    )


def glare_factor(sat_ratio: float, start: float = 0.02, end: float = 0.25) -> float:
    """눈부심 감점 계수(1=정상, 0=심함). sat_ratio가 start 이하면 1, end 이상이면 0, 사이는 선형.

    S4 베스트 프레임 점수 `sharpness × glare_factor × box_conf × box_size`에서 쓰는 값이다.
    start·end는 초기값이며 현장 프레임으로 조정한다.
    """
    if not (0 <= start < end):
        raise ValueError("0 <= start < end 이어야 합니다.")
    if sat_ratio <= start:
        return 1.0
    if sat_ratio >= end:
        return 0.0
    return 1.0 - (sat_ratio - start) / (end - start)


def estimate_blur_px(omega_rad_per_s: float, exposure_s: float, focal_px: float) -> float:
    """흔들림 번짐 추정: blur_px ≈ ω · t_exp · f_px.

    ω는 회전 속도 크기, t_exp는 노출 시간, f_px는 픽셀 단위 초점거리. 노출 시간·초점거리는
    capture-lab에서 읽은 트랙 설정/기기 측정값이 있어야 쓸 수 있다(없으면 사용하지 않는다).
    """
    if omega_rad_per_s < 0 or exposure_s < 0 or focal_px <= 0:
        raise ValueError("ω, t_exp는 0 이상, f_px는 0보다 커야 합니다.")
    return omega_rad_per_s * exposure_s * focal_px
