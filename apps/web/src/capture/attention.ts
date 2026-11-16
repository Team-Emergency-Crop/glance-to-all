// 주시 판정 상태기계입니다. "폰이 완전히 멈췄는가"가 아니라 "같은 방향을 계속 보고 있는가"로 프레임 전송 시점을 정합니다.
// 가속도로 걷기(WALKING), 자이로 누적 각도로 조준(AIMING)을 판정하며 브라우저 API에는 의존하지 않습니다.
// 단위: 가속도 m/s², 회전 속도 rad/s, 시간 ms. 센서 단위 변환은 호출하는 쪽에서 합니다.

export type AttentionState = "WALKING" | "SCANNING" | "AIMING";

export interface AttentionOptions {
  /** 걸음 흔들림(가속도 크기 표준편차)을 계산하는 창 길이입니다. (ms) */
  walkWindowMs: number;
  /** 표준편차가 이 값을 walkEnterHoldMs 동안 넘으면 WALKING입니다. (m/s²) */
  walkEnterStd: number;
  /** 표준편차가 이 값 아래로 walkExitHoldMs 동안 머물면 걷기를 해제합니다. (m/s²) */
  walkExitStd: number;
  walkEnterHoldMs: number;
  walkExitHoldMs: number;
  /** 조준 판정에 쓰는 누적 각도 창입니다. 서 있을 때와 걸을 때를 다르게 둡니다. (ms) */
  aimWindowMs: number;
  aimWindowWalkingMs: number;
  /** 창 안 순 이동 각도가 이 값 이하이면 AIMING에 들어갑니다. (deg) */
  aimEnterDeg: number;
  /** AIMING 중 순 이동 각도가 이 값을 넘으면 SCANNING으로 돌아갑니다. (deg) */
  aimExitDeg: number;
}

// 2026-11-16 폰 실측(라벨 기록 95초)으로 조정한 값입니다. 근거와 이전 값(걷기 1.2/0.5, 조준 5°/8°, 0.7초)은
// docs/vision-s1-attention.md에 있습니다. 라벨당 20초 안팎의 한 번 측정이라 박물관 데이터로 다시 확인합니다.
export const DEFAULT_ATTENTION_OPTIONS: Readonly<AttentionOptions> = {
  walkWindowMs: 1000,
  walkEnterStd: 0.7,
  walkExitStd: 0.4,
  walkEnterHoldMs: 300,
  walkExitHoldMs: 400,
  aimWindowMs: 1000,
  aimWindowWalkingMs: 1200,
  aimEnterDeg: 3,
  aimExitDeg: 6,
};

export interface AttentionSample {
  /** 중력 포함 가속도(x, y, z). 표준편차를 쓰므로 중력 성분은 영향이 없습니다. 없으면 null입니다. */
  accel: { x: number; y: number; z: number } | null;
  /** 화면 가로축(beta)·세로축(gamma) 회전 속도(rad/s). 광축(alpha)은 화면 중앙 내용을 바꾸지 않아 빼고 넣습니다. */
  rotation: { beta: number; gamma: number } | null;
}

export interface AttentionSnapshot {
  state: AttentionState;
  /** 조준 창 안 순 이동 각도(deg)입니다. 창이 아직 차지 않았으면 NaN입니다. */
  aimDeg: number;
  /** 가속도 크기의 표준편차(m/s²)입니다. 샘플이 없으면 0입니다. */
  walkStd: number;
  /** 조준이 시작된 뒤 지난 시간(ms). AIMING이 아니면 null입니다. */
  aimingMs: number | null;
}

const RAD_TO_DEG = 180 / Math.PI;
// 샘플 사이가 이만큼 벌어지면 이전 상태를 신뢰하지 않고 처음부터 다시 판정합니다.
const MAX_GAP_MS = 1000;

function validate(options: AttentionOptions) {
  if (!(options.walkWindowMs > 0) || !(options.aimWindowMs > 0) || !(options.aimWindowWalkingMs > 0)) {
    throw new Error("창 길이는 0보다 커야 합니다.");
  }
  if (!(options.walkExitStd >= 0) || !(options.walkEnterStd > options.walkExitStd)) {
    throw new Error("걷기 진입 기준은 해제 기준보다 커야 합니다.");
  }
  if (!(options.aimEnterDeg > 0) || !(options.aimExitDeg >= options.aimEnterDeg)) {
    throw new Error("조준 해제 각도는 진입 각도 이상이어야 합니다.");
  }
  if (!(options.walkEnterHoldMs >= 0) || !(options.walkExitHoldMs >= 0)) throw new Error("유지 시간은 0 이상이어야 합니다.");
}

type AccelSample = { t: number; magnitude: number };
type RotationSample = { t: number; beta: number; gamma: number };

export class AttentionGate {
  #options: AttentionOptions;
  #accel: AccelSample[] = [];
  #rotation: RotationSample[] = [];
  #walking = false;
  #walkOverSince: number | null = null;
  #walkUnderSince: number | null = null;
  #state: AttentionState = "SCANNING";
  #aimSince: number | null = null;
  #lastTime = -Infinity;
  #aimDeg = Number.NaN;
  #walkStd = 0;

  constructor(options: Partial<AttentionOptions> = {}) {
    this.#options = { ...DEFAULT_ATTENTION_OPTIONS, ...options };
    validate(this.#options);
  }

  get options(): Readonly<AttentionOptions> {
    return this.#options;
  }

  get state(): AttentionState {
    return this.#state;
  }

  configure(options: Partial<AttentionOptions>) {
    const next = { ...this.#options, ...options };
    validate(next);
    this.#options = next;
  }

  reset() {
    this.#accel = [];
    this.#rotation = [];
    this.#walking = false;
    this.#walkOverSince = this.#walkUnderSince = null;
    this.#state = "SCANNING";
    this.#aimSince = null;
    this.#lastTime = -Infinity;
    this.#aimDeg = Number.NaN;
    this.#walkStd = 0;
  }

  snapshot(now: number = this.#lastTime): AttentionSnapshot {
    return {
      state: this.#state, aimDeg: this.#aimDeg, walkStd: this.#walkStd,
      aimingMs: this.#aimSince === null ? null : Math.max(0, now - this.#aimSince),
    };
  }

  /** 샘플 하나를 넣고 현재 판정을 돌려줍니다. 시간이 거꾸로 가거나 같은 샘플은 무시합니다. */
  push(timeMs: number, sample: AttentionSample): AttentionSnapshot {
    if (!Number.isFinite(timeMs)) throw new Error("샘플 시각이 유효하지 않습니다.");
    if (timeMs <= this.#lastTime) return this.snapshot(timeMs);
    if (timeMs - this.#lastTime > MAX_GAP_MS) this.reset();
    const previous = this.#lastTime;
    this.#lastTime = timeMs;

    if (sample.accel) {
      const { x, y, z } = sample.accel;
      if ([x, y, z].every(Number.isFinite)) this.#accel.push({ t: timeMs, magnitude: Math.hypot(x, y, z) });
    }
    if (sample.rotation && Number.isFinite(sample.rotation.beta) && Number.isFinite(sample.rotation.gamma)) {
      this.#rotation.push({ t: timeMs, beta: sample.rotation.beta, gamma: sample.rotation.gamma });
    }
    this.#trim(this.#accel, timeMs - this.#options.walkWindowMs);
    this.#trim(this.#rotation, timeMs - Math.max(this.#options.aimWindowMs, this.#options.aimWindowWalkingMs));

    this.#updateWalking(timeMs);
    this.#updateAiming(timeMs, previous);
    return this.snapshot(timeMs);
  }

  #trim<T extends { t: number }>(samples: T[], oldest: number) {
    // 창 길이를 정확히 덮도록 창 밖의 가장 최근 샘플 하나는 남깁니다.
    while (samples.length > 1 && samples[1].t <= oldest) samples.shift();
  }

  #updateWalking(now: number) {
    const samples = this.#accel;
    if (samples.length < 2) {
      this.#walkStd = 0;
      return;
    }
    let sum = 0;
    for (const sample of samples) sum += sample.magnitude;
    const mean = sum / samples.length;
    let variance = 0;
    for (const sample of samples) variance += (sample.magnitude - mean) ** 2;
    this.#walkStd = Math.sqrt(variance / samples.length);

    const { walkEnterStd, walkExitStd, walkEnterHoldMs, walkExitHoldMs } = this.#options;
    if (!this.#walking) {
      this.#walkOverSince = this.#walkStd > walkEnterStd ? (this.#walkOverSince ?? now) : null;
      if (this.#walkOverSince !== null && now - this.#walkOverSince >= walkEnterHoldMs) {
        this.#walking = true;
        this.#walkOverSince = null;
      }
    } else {
      this.#walkUnderSince = this.#walkStd < walkExitStd ? (this.#walkUnderSince ?? now) : null;
      if (this.#walkUnderSince !== null && now - this.#walkUnderSince >= walkExitHoldMs) {
        this.#walking = false;
        this.#walkUnderSince = null;
      }
    }
  }

  /** 창 안 회전 속도를 벡터로 적분한 순 이동 각도(deg)입니다. 떨림은 상쇄되고 방향 전환만 남습니다. */
  #netAngleDeg(windowMs: number, now: number): number {
    const samples = this.#rotation;
    const start = now - windowMs;
    if (samples.length < 2 || samples[0].t > start) return Number.NaN; // 창이 아직 차지 않음
    let beta = 0;
    let gamma = 0;
    for (let i = 1; i < samples.length; i++) {
      const from = Math.max(samples[i - 1].t, start);
      const dt = (samples[i].t - from) / 1000;
      if (dt <= 0) continue;
      beta += samples[i].beta * dt;
      gamma += samples[i].gamma * dt;
    }
    return Math.hypot(beta, gamma) * RAD_TO_DEG;
  }

  #updateAiming(now: number, previous: number) {
    const windowMs = this.#walking ? this.#options.aimWindowWalkingMs : this.#options.aimWindowMs;
    this.#aimDeg = this.#netAngleDeg(windowMs, now);
    if (this.#state === "AIMING") {
      // 걷기 시작은 조준을 끊지 않습니다. 조준 창의 각도만 기준으로 해제합니다.
      if (Number.isFinite(this.#aimDeg) && this.#aimDeg > this.#options.aimExitDeg) {
        this.#state = this.#walking ? "WALKING" : "SCANNING";
        this.#aimSince = null;
      }
      return;
    }
    if (Number.isFinite(this.#aimDeg) && this.#aimDeg <= this.#options.aimEnterDeg) {
      this.#state = "AIMING";
      // 조준은 창이 시작된 시점부터 이어진 것으로 봅니다.
      this.#aimSince = Math.max(now - windowMs, Number.isFinite(previous) ? -Infinity : now);
      return;
    }
    this.#state = this.#walking ? "WALKING" : "SCANNING";
    this.#aimSince = null;
  }
}
