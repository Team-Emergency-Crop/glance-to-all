// S1 정지 캡처에 쓰는 순수 계산입니다. Vision의 glance_vision/quality/metrics.py와 같은 정의를 따릅니다.
// 브라우저 API에 의존하지 않습니다.

import type { Roi } from "./frame-metrics";

// 초기값입니다. apps/vision/config/s1_quality.yaml의 glare_start·glare_end와 같습니다.
export const DEFAULT_GLARE_START = 0.02;
export const DEFAULT_GLARE_END = 0.25;

/** 눈부심 감점 계수입니다. (1=정상, 0=심함) 포화 비율이 start 이하면 1, end 이상이면 0, 사이는 선형입니다. */
export function glareFactor(satRatio: number, start = DEFAULT_GLARE_START, end = DEFAULT_GLARE_END): number {
  if (!(start >= 0 && start < end)) throw new Error("0 <= start < end 이어야 합니다.");
  if (satRatio <= start) return 1;
  if (satRatio >= end) return 0;
  return 1 - (satRatio - start) / (end - start);
}

/** 흔들림 번짐 추정입니다. blur_px ≈ ω(rad/s) · 노출 시간(s) · 초점거리(px) */
export function estimateBlurPx(omegaRadPerSec: number, exposureSec: number, focalPx: number): number {
  if (!(omegaRadPerSec >= 0) || !(exposureSec >= 0) || !(focalPx > 0)) {
    throw new Error("ω, 노출 시간은 0 이상, 초점거리는 0보다 커야 합니다.");
  }
  return omegaRadPerSec * exposureSec * focalPx;
}

/** 가로 화각(도)과 가로 픽셀 수로 픽셀 단위 초점거리를 구합니다. */
export function focalPxFromFov(widthPx: number, horizontalFovDeg: number): number {
  if (!(widthPx > 0) || !(horizontalFovDeg > 0 && horizontalFovDeg < 180)) {
    throw new Error("가로 픽셀 수는 0보다 크고, 화각은 0~180도 사이여야 합니다.");
  }
  return widthPx / 2 / Math.tan((horizontalFovDeg * Math.PI) / 360);
}

/** MediaTrackSettings.exposureTime(100µs 단위, Image Capture 명세)을 초로 바꿉니다. 값이 없으면 null입니다. */
export function exposureSeconds(trackExposureTime: number | undefined): number | null {
  if (trackExposureTime === undefined || !Number.isFinite(trackExposureTime) || trackExposureTime <= 0) return null;
  return trackExposureTime / 10_000;
}

/** S4 베스트 프레임 점수의 S1 부분입니다. (선명도 × 눈부심 계수) 박스 신뢰도·크기는 S2 이후에 곱합니다. */
export function stillFrameScore(sharpness: number, satRatio: number, start = DEFAULT_GLARE_START, end = DEFAULT_GLARE_END) {
  return sharpness * glareFactor(satRatio, start, end);
}

/** 점수가 가장 높은 항목의 위치입니다. 동점이면 앞의 것을 고르고, 비어 있으면 -1입니다. */
export function pickBestIndex(scores: readonly number[]): number {
  let best = -1;
  for (let index = 0; index < scores.length; index++) {
    if (best === -1 || scores[index] > scores[best]) best = index;
  }
  return best;
}

/** 원본 프레임 좌표의 ROI를 다른 해상도(같은 비율로 축소한 전송 이미지 등)의 좌표로 옮깁니다. */
export function scaleRoi(roi: Roi, fromWidth: number, toWidth: number): Roi {
  if (!(fromWidth > 0) || !(toWidth > 0)) throw new Error("너비는 0보다 커야 합니다.");
  const scale = toWidth / fromWidth;
  return {
    x: Math.round(roi.x * scale),
    y: Math.round(roi.y * scale),
    width: Math.max(1, Math.round(roi.width * scale)),
    height: Math.max(1, Math.round(roi.height * scale)),
  };
}
