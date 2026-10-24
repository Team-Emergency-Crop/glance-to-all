// 프레임 하나의 품질 지표를 계산합니다. Vision S1 품질 게이트·S4 프레임 순위에 쓸 초기 지표입니다.
// RGBA 픽셀(ImageData와 같은 배치)을 받으며 브라우저 API에 의존하지 않습니다.

export interface PixelFrame {
  data: Uint8ClampedArray | Uint8Array;
  width: number;
  height: number;
}

export interface FrameMetrics {
  /** 휘도 Laplacian의 분산입니다. 같은 해상도·같은 장면 안에서 프레임을 비교할 때만 의미가 있습니다. */
  sharpness: number;
  /** 휘도가 포화 기준 이상인 픽셀의 비율입니다. (0~1) 눈부심·백화 지표입니다. */
  satRatio: number;
  /** 평균 휘도입니다. (0~255) */
  brightness: number;
}

export interface Roi {
  x: number;
  y: number;
  width: number;
  height: number;
}

/** 프레임 중앙에서 가로·세로 각각 fraction 비율만큼의 영역을 돌려줍니다. */
export function centerRoi(width: number, height: number, fraction: number): Roi {
  if (!Number.isInteger(width) || !Number.isInteger(height) || width <= 0 || height <= 0) {
    throw new Error("프레임 크기가 유효하지 않습니다.");
  }
  if (!(fraction > 0 && fraction <= 1)) throw new Error("영역 비율은 0 초과 1 이하여야 합니다.");
  const roiWidth = Math.max(1, Math.round(width * fraction));
  const roiHeight = Math.max(1, Math.round(height * fraction));
  return {
    x: Math.floor((width - roiWidth) / 2),
    y: Math.floor((height - roiHeight) / 2),
    width: roiWidth,
    height: roiHeight,
  };
}

export function computeFrameMetrics(frame: PixelFrame, saturationLuma = 250): FrameMetrics {
  const { data, width, height } = frame;
  if (!Number.isInteger(width) || !Number.isInteger(height) || width < 3 || height < 3) {
    throw new Error("지표 계산에는 3×3 이상의 프레임이 필요합니다.");
  }
  if (data.length !== width * height * 4) throw new Error("픽셀 데이터 길이가 프레임 크기와 맞지 않습니다.");

  const pixelCount = width * height;
  const luma = new Float64Array(pixelCount);
  let lumaSum = 0;
  let saturated = 0;
  for (let index = 0; index < pixelCount; index++) {
    const offset = index * 4;
    const value = 0.299 * data[offset] + 0.587 * data[offset + 1] + 0.114 * data[offset + 2];
    luma[index] = value;
    lumaSum += value;
    if (value >= saturationLuma) saturated++;
  }

  // 4방향 Laplacian의 분산 (가장자리 1픽셀 제외)
  let sum = 0;
  let sumSquares = 0;
  let count = 0;
  for (let y = 1; y < height - 1; y++) {
    for (let x = 1; x < width - 1; x++) {
      const index = y * width + x;
      const response = luma[index - 1] + luma[index + 1] + luma[index - width] + luma[index + width] - 4 * luma[index];
      sum += response;
      sumSquares += response * response;
      count++;
    }
  }
  const mean = sum / count;

  return {
    sharpness: Math.max(0, sumSquares / count - mean * mean),
    satRatio: saturated / pixelCount,
    brightness: lumaSum / pixelCount,
  };
}
