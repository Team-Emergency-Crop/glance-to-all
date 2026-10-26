// 자이로 회전 속도로 정지/이동을 판정합니다. Vision S1 품질 게이트의 움직임 판정 초기안입니다.
// 입력은 rad/s 단위의 회전 속도 크기입니다. 브라우저 센서의 단위 변환은 호출하는 쪽에서 합니다.

export type MotionState = "STILL" | "MOVING";

export interface MotionGateOptions {
  /** 창 안 RMS가 이 값 이하일 때 정지 후보로 봅니다. (rad/s) */
  thresholdRadPerSec: number;
  /** 정지 후보가 이 시간 연속으로 유지되어야 STILL이 됩니다. (ms) */
  stillHoldMs: number;
  /** RMS를 계산하는 최근 구간 길이입니다. (ms) */
  windowMs: number;
}

// 초기값입니다. 실제 기기에서 측정한 값으로 조정합니다.
export const DEFAULT_MOTION_OPTIONS: Readonly<MotionGateOptions> = {
  thresholdRadPerSec: 0.05,
  stillHoldMs: 300,
  windowMs: 200,
};

export const DEG_TO_RAD = Math.PI / 180;

// 센서 샘플 사이가 이만큼 벌어지면 이전 상태를 신뢰하지 않고 처음부터 다시 판정합니다.
const MAX_GAP_MS = 1000;

/** DeviceMotion rotationRate의 세 축에서 회전 속도 크기를 구합니다. 값이 없거나 유효하지 않으면 null입니다. */
export function rotationMagnitude(
  alpha: number | null,
  beta: number | null,
  gamma: number | null,
): number | null {
  if (alpha === null || beta === null || gamma === null) return null;
  if (![alpha, beta, gamma].every(Number.isFinite)) return null;
  return Math.hypot(alpha, beta, gamma);
}

function validate(options: MotionGateOptions) {
  if (!(options.thresholdRadPerSec > 0)) throw new Error("정지 임계값은 0보다 커야 합니다.");
  if (!(options.stillHoldMs >= 0)) throw new Error("정지 유지 시간은 0 이상이어야 합니다.");
  if (!(options.windowMs > 0)) throw new Error("RMS 구간 길이는 0보다 커야 합니다.");
}

export class MotionGate {
  #options: MotionGateOptions;
  #samples: Array<{ t: number; squared: number }> = [];
  #state: MotionState = "MOVING"; // 판정 근거가 없을 때는 이동으로 간주합니다.
  #stillSince: number | null = null;
  #lastTime = -Infinity;

  constructor(options: Partial<MotionGateOptions> = {}) {
    this.#options = { ...DEFAULT_MOTION_OPTIONS, ...options };
    validate(this.#options);
  }

  get state(): MotionState {
    return this.#state;
  }

  get options(): Readonly<MotionGateOptions> {
    return this.#options;
  }

  /** 최근 구간의 RMS(rad/s)입니다. 샘플이 없으면 0입니다. */
  get rms(): number {
    return Math.sqrt(this.#meanSquare());
  }

  #meanSquare(): number {
    if (this.#samples.length === 0) return 0;
    let sum = 0;
    for (const sample of this.#samples) sum += sample.squared;
    return sum / this.#samples.length;
  }

  configure(options: Partial<MotionGateOptions>) {
    const next = { ...this.#options, ...options };
    validate(next);
    this.#options = next;
  }

  reset() {
    this.#samples = [];
    this.#state = "MOVING";
    this.#stillSince = null;
    this.#lastTime = -Infinity;
  }

  /** 샘플 하나를 넣고 현재 상태를 돌려줍니다. 시간 순서가 뒤바뀌거나 중복된 샘플은 무시합니다. */
  push(timeMs: number, magnitudeRadPerSec: number): MotionState {
    if (!Number.isFinite(timeMs) || !Number.isFinite(magnitudeRadPerSec) || magnitudeRadPerSec < 0) {
      throw new Error("자이로 샘플이 유효하지 않습니다.");
    }
    if (timeMs <= this.#lastTime) return this.#state;
    if (timeMs - this.#lastTime > MAX_GAP_MS) this.reset();

    this.#lastTime = timeMs;
    this.#samples.push({ t: timeMs, squared: magnitudeRadPerSec ** 2 });
    const oldest = timeMs - this.#options.windowMs;
    while (this.#samples.length > 1 && this.#samples[0].t < oldest) this.#samples.shift();

    // 부동소수점 오차로 임계값과 같은 입력이 이동으로 판정되지 않도록 제곱 평균을 약간의 상대 오차와 비교합니다.
    const limit = this.#options.thresholdRadPerSec ** 2 * (1 + 1e-9);
    if (this.#meanSquare() > limit) {
      this.#state = "MOVING";
      this.#stillSince = null;
    } else {
      this.#stillSince ??= timeMs;
      if (timeMs - this.#stillSince >= this.#options.stillHoldMs) this.#state = "STILL";
    }
    return this.#state;
  }
}
