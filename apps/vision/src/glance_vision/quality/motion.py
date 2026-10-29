"""움직임 판정. 자이로 게이트(주)와 영상 기반 백업(phaseCorrelate).

MotionGate는 웹 실험실(apps/web/src/capture/motion.ts)의 MotionGate와 같은 규칙이다.
- 최근 window_ms 구간의 RMS가 threshold 이하인 상태가 still_hold_ms 이상 이어지면 STILL.
- 임계값을 넘으면 즉시 MOVING. 판정 근거가 없는 처음에는 MOVING.
- 샘플 시간 역순·중복은 무시, 1초 넘게 끊기면 처음부터 다시 판정.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Literal

import cv2
import numpy as np

MotionState = Literal["STILL", "MOVING"]

MAX_GAP_MS = 1000.0


@dataclass(frozen=True)
class MotionGateOptions:
    """threshold의 단위는 push()에 넣는 크기의 단위와 같다(자이로: rad/s, 영상: ROI 너비/초)."""

    threshold: float = 0.05
    still_hold_ms: float = 300.0
    window_ms: float = 200.0

    def validate(self) -> None:
        if not (self.threshold > 0):
            raise ValueError("정지 임계값은 0보다 커야 합니다.")
        if not (self.still_hold_ms >= 0):
            raise ValueError("정지 유지 시간은 0 이상이어야 합니다.")
        if not (self.window_ms > 0):
            raise ValueError("RMS 구간 길이는 0보다 커야 합니다.")


def rotation_magnitude(alpha: float | None, beta: float | None, gamma: float | None) -> float | None:
    """세 축 회전 속도에서 크기를 구한다. 값이 없거나 유효하지 않으면 None."""
    if alpha is None or beta is None or gamma is None:
        return None
    if not all(math.isfinite(v) for v in (alpha, beta, gamma)):
        return None
    return math.hypot(alpha, beta, gamma)


class MotionGate:
    def __init__(self, options: MotionGateOptions | None = None) -> None:
        self._options = options or MotionGateOptions()
        self._options.validate()
        self._samples: deque[tuple[float, float]] = deque()
        self._state: MotionState = "MOVING"
        self._still_since: float | None = None
        self._last_time = -math.inf

    @property
    def state(self) -> MotionState:
        return self._state

    @property
    def options(self) -> MotionGateOptions:
        return self._options

    @property
    def last_time_ms(self) -> float:
        return self._last_time

    @property
    def rms(self) -> float:
        return math.sqrt(self._mean_square())

    def _mean_square(self) -> float:
        if not self._samples:
            return 0.0
        return sum(sq for _, sq in self._samples) / len(self._samples)

    def configure(self, options: MotionGateOptions) -> None:
        options.validate()
        self._options = options

    def reset(self) -> None:
        self._samples.clear()
        self._state = "MOVING"
        self._still_since = None
        self._last_time = -math.inf

    def push(self, time_ms: float, magnitude: float) -> MotionState:
        if not math.isfinite(time_ms) or not math.isfinite(magnitude) or magnitude < 0:
            raise ValueError("움직임 샘플이 유효하지 않습니다.")
        if time_ms <= self._last_time:
            return self._state
        if time_ms - self._last_time > MAX_GAP_MS:
            self.reset()

        self._last_time = time_ms
        self._samples.append((time_ms, magnitude * magnitude))
        oldest = time_ms - self._options.window_ms
        while len(self._samples) > 1 and self._samples[0][0] < oldest:
            self._samples.popleft()

        # 부동소수점 오차로 임계값과 같은 입력이 이동으로 판정되지 않게 약간의 상대 오차를 둔다.
        limit = self._options.threshold**2 * (1 + 1e-9)
        if self._mean_square() > limit:
            self._state = "MOVING"
            self._still_since = None
        else:
            if self._still_since is None:
                self._still_since = time_ms
            if time_ms - self._still_since >= self._options.still_hold_ms:
                self._state = "STILL"
        return self._state


@dataclass(frozen=True)
class ImageMotion:
    """연속한 두 프레임 사이의 영상 기반 이동량."""

    shift_px: float  # 작업 해상도에서의 이동 픽셀
    shift_frac: float  # 이동 / ROI 너비 (프레임당)
    speed: float  # shift_frac / dt (ROI 너비 / 초)
    response: float  # phaseCorrelate 신뢰도(0~1). 낮으면 질감이 없어 믿기 어렵다.
    dt_s: float


class ImageMotionEstimator:
    """cv2.phaseCorrelate로 연속 프레임의 중앙 ROI 이동량을 추정한다(자이로가 없을 때의 백업).

    첫 프레임, 시간이 거꾸로 간 프레임은 None. 질감이 없는 장면(흰 벽 등)에서는 response가 낮아진다.
    """

    def __init__(self, roi_fraction: float = 0.5, work_width: int = 128) -> None:
        if not (0 < roi_fraction <= 1) or work_width < 16:
            raise ValueError("roi_fraction은 (0,1], work_width는 16 이상이어야 합니다.")
        self._roi_fraction = roi_fraction
        self._work_width = work_width
        self._previous: np.ndarray | None = None
        self._previous_t: float | None = None
        self._window: np.ndarray | None = None

    def reset(self) -> None:
        self._previous = None
        self._previous_t = None

    def _prepare(self, image_bgr: np.ndarray) -> np.ndarray:
        height, width = image_bgr.shape[:2]
        rw = max(1, round(width * self._roi_fraction))
        rh = max(1, round(height * self._roi_fraction))
        x0, y0 = (width - rw) // 2, (height - rh) // 2
        gray = cv2.cvtColor(image_bgr[y0 : y0 + rh, x0 : x0 + rw], cv2.COLOR_BGR2GRAY)
        work_h = max(16, round(gray.shape[0] * self._work_width / gray.shape[1]))
        small = cv2.resize(gray, (self._work_width, work_h), interpolation=cv2.INTER_AREA)
        return small.astype(np.float32)

    def update(self, image_bgr: np.ndarray, t_ms: float) -> ImageMotion | None:
        current = self._prepare(image_bgr)
        previous, previous_t = self._previous, self._previous_t
        if previous is not None and previous.shape != current.shape:
            previous = None  # 해상도·비율이 바뀌면 다시 시작
        self._previous, self._previous_t = current, t_ms
        if previous is None or previous_t is None or t_ms <= previous_t:
            return None
        if self._window is None or self._window.shape != current.shape:
            self._window = cv2.createHanningWindow((current.shape[1], current.shape[0]), cv2.CV_32F)
        (dx, dy), response = cv2.phaseCorrelate(previous, current, self._window)
        shift_px = math.hypot(dx, dy)
        dt_s = (t_ms - previous_t) / 1000.0
        shift_frac = shift_px / current.shape[1]
        return ImageMotion(shift_px, shift_frac, shift_frac / dt_s, float(response), dt_s)
