"""S1 품질 게이트. 프레임 하나를 받아 움직임 상태·지표·중앙 ROI를 돌려준다.

사용 예:
    gate = QualityGate()
    gate.push_gyro(t_ms, rad_per_s)             # 자이로 샘플이 있으면 샘플마다(여러 번) 호출
    quality = gate.evaluate(image_bgr, t_ms)    # 프레임마다 호출

움직임 판정 우선순위: (1) 최근 자이로 샘플이 있으면 자이로, (2) 없으면 영상 phaseCorrelate 백업, (3) 둘 다 근거가
없으면 MOVING(motion_source="none"). 선명도는 절대 컷오프에 쓰지 않고 프레임 순위용으로만 쓴다.
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

from glance_vision.quality.config import QualityConfig
from glance_vision.quality.metrics import FrameMetrics, Roi, center_roi, compute_frame_metrics
from glance_vision.quality.motion import ImageMotionEstimator, MotionGate, MotionState


def decode_jpeg(data: bytes) -> np.ndarray:
    """JPEG 바이트 → BGR uint8 배열. 디코딩에 실패하면 ValueError."""
    array = np.frombuffer(data, dtype=np.uint8)
    image = cv2.imdecode(array, cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("JPEG를 디코딩할 수 없습니다.")
    return image


@dataclass(frozen=True)
class FrameQuality:
    t_ms: float
    motion_state: MotionState
    motion_source: str  # "gyro" | "image" | "none"
    gyro_rms: float | None  # rad/s
    image_speed: float | None  # ROI 너비/초
    image_response: float | None  # phaseCorrelate 신뢰도(0~1). 낮으면 질감이 없어 영상 판정을 믿지 않는다.
    sharpness: float
    sat_ratio: float
    brightness: float
    crop_roi: Roi  # 원본 프레임 좌표의 중앙 ROI
    frame_width: int
    frame_height: int

    @property
    def is_still(self) -> bool:
        return self.motion_state == "STILL"


class QualityGate:
    def __init__(self, config: QualityConfig | None = None) -> None:
        self.config = config or QualityConfig()
        self._gyro = MotionGate(self.config.gyro)
        self._image_gate = MotionGate(self.config.image)
        self._image = ImageMotionEstimator(self.config.roi_fraction)

    def reset(self) -> None:
        self._gyro.reset()
        self._image_gate.reset()
        self._image.reset()

    def push_gyro(self, t_ms: float, rad_per_s: float) -> MotionState:
        """자이로 회전 속도 크기(rad/s) 샘플 하나. 단위 변환(deg/s→rad/s)은 호출하는 쪽에서 한다."""
        return self._gyro.push(t_ms, rad_per_s)

    def _metrics(self, image_bgr: np.ndarray, roi: Roi) -> FrameMetrics:
        crop = image_bgr[roi.y : roi.y + roi.height, roi.x : roi.x + roi.width]
        max_width = self.config.metrics_max_width
        if crop.shape[1] > max_width:
            new_h = max(3, round(crop.shape[0] * max_width / crop.shape[1]))
            crop = cv2.resize(crop, (max_width, new_h), interpolation=cv2.INTER_AREA)
        return compute_frame_metrics(crop, self.config.saturation_luma)

    def evaluate(self, image_bgr: np.ndarray, t_ms: float) -> FrameQuality:
        if image_bgr.ndim != 3 or image_bgr.shape[2] != 3 or image_bgr.dtype != np.uint8:
            raise ValueError("H×W×3 uint8 BGR 이미지가 필요합니다.")
        height, width = image_bgr.shape[:2]
        roi = center_roi(width, height, self.config.roi_fraction)
        metrics = self._metrics(image_bgr, roi)

        image_motion = self._image.update(image_bgr, t_ms)
        image_speed: float | None = None
        image_response: float | None = None
        image_state: MotionState | None = None
        if image_motion is not None:
            reliable = image_motion.response >= self.config.image_min_response
            image_speed = image_motion.speed
            image_response = image_motion.response
            # 질감이 없어 신뢰도가 낮으면 큰 값으로 넣어 MOVING 쪽(안전한 쪽)으로 판정한다.
            magnitude = image_motion.speed if reliable else 10.0 * self.config.image.threshold
            image_state = self._image_gate.push(t_ms, magnitude)

        gyro_fresh = (t_ms - self._gyro.last_time_ms) <= self.config.gyro_stale_ms and self._gyro.last_time_ms > float("-inf")
        if gyro_fresh:
            state, source = self._gyro.state, "gyro"
        elif image_state is not None:
            state, source = image_state, "image"
        else:
            state, source = "MOVING", "none"

        return FrameQuality(
            t_ms=t_ms,
            motion_state=state,
            motion_source=source,
            gyro_rms=self._gyro.rms if gyro_fresh else None,
            image_speed=image_speed,
            image_response=image_response,
            sharpness=metrics.sharpness,
            sat_ratio=metrics.sat_ratio,
            brightness=metrics.brightness,
            crop_roi=roi,
            frame_width=width,
            frame_height=height,
        )

    def evaluate_jpeg(self, data: bytes, t_ms: float) -> FrameQuality:
        return self.evaluate(decode_jpeg(data), t_ms)
