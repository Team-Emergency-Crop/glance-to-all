// AIMING 동안 창(window)마다 가장 선명한 프레임 1장을 고르고, 인식 결과에 따라 다음 창 길이를 정합니다.
// 카메라·DOM·네트워크에 의존하지 않습니다. 프레임 자체는 payload로 받아 최고 점수 1장만 보관합니다.

export interface FramePickerOptions {
  /** AIMING 진입 직후 첫 창입니다. 첫 인식이 늦어지지 않도록 짧게 둡니다. (ms) */
  firstWindowMs: number;
  /** 이후 창입니다. (ms) */
  windowMs: number;
  /** 같은 작품이 confirmAfter번 연속 RECOGNIZED된 뒤의 창입니다. 확인된 작품은 드물게 보냅니다. (ms) */
  confirmedWindowMs: number;
  confirmAfter: number;
  /** NO_ARTWORK가 이만큼 연속되면 이번 조준 동안 전송을 멈춥니다. */
  stopAfterNoArtwork: number;
  /**
   * 조준이 끊긴 뒤 이 시간 안에 다시 조준하면 이전 조준을 이어갑니다. 첫 짧은 창을 건너뛰고 같은 작품 연속 횟수를 유지합니다.
   * 짧은 흔들림마다 새로 시작해 프레임을 반복 전송하던 문제를 막습니다. (ms, 0이면 항상 새로 시작)
   */
  resumeWithinMs: number;
  /** 창이 끝나기 전 이 시간 안에 들어온 프레임만 고릅니다. 긴 창에서 오래된 프레임을 보내지 않게 합니다. (ms) */
  recentMs: number;
  /** 점수가 이 값 미만인 프레임은 고르지 않습니다. 가려지거나 어두운 화면을 보내지 않게 합니다. */
  minScore: number;
}

// recentMs·minScore·resumeWithinMs는 2026-11-16 실측으로 추가했습니다(docs/vision-s1-attention.md).
// minScore는 처음 50이었으나 2차 측정에서 정상 프레임 점수가 54~2,151(54·67·71·88 포함)로 나와 20으로 낮췄습니다.
// 가려진 화면의 점수는 아직 측정하지 않았습니다.
export const DEFAULT_PICKER_OPTIONS: Readonly<FramePickerOptions> = {
  firstWindowMs: 300,
  windowMs: 1000,
  confirmedWindowMs: 3000,
  confirmAfter: 2,
  stopAfterNoArtwork: 2,
  resumeWithinMs: 2000,
  recentMs: 1000,
  minScore: 20,
};

export type PickerOutcome = "RECOGNIZED" | "UNCERTAIN" | "UNKNOWN" | "NO_ARTWORK" | "ERROR";

export interface Picked<T> {
  payload: T;
  score: number;
  /** 프레임을 받은 시각입니다. 전송 시점과의 차이가 frame_age입니다. */
  capturedAt: number;
  /** 창이 열린 시각입니다. */
  windowStartedAt: number;
  /** 이 창에서 점수를 매긴 프레임 수입니다. */
  considered: number;
  /** 이전 조준을 이어간 창이면 true입니다. */
  resumed: boolean;
}

export class FramePicker<T> {
  #options: FramePickerOptions;
  #windowStart: number | null = null;
  #windowMs = 0;
  #best: Omit<Picked<T>, "considered" | "resumed"> | null = null;
  #considered = 0;
  #sameArtwork: string | null = null;
  #sameCount = 0;
  #noArtworkCount = 0;
  #stopped = false;
  #stoppedAt: number | null = null;
  #resumed = false;
  #release: (payload: T) => void;

  /** release는 보관하지 않게 된 프레임을 돌려줄 때 호출합니다(캔버스 재사용 등). */
  constructor(options: Partial<FramePickerOptions> = {}, release: (payload: T) => void = () => undefined) {
    this.#options = { ...DEFAULT_PICKER_OPTIONS, ...options };
    const { firstWindowMs, windowMs, confirmedWindowMs, confirmAfter, stopAfterNoArtwork, resumeWithinMs, recentMs, minScore } =
      this.#options;
    if (!(firstWindowMs > 0) || !(windowMs > 0) || !(confirmedWindowMs > 0)) throw new Error("창 길이는 0보다 커야 합니다.");
    if (!(confirmAfter >= 1) || !(stopAfterNoArtwork >= 1)) throw new Error("횟수는 1 이상이어야 합니다.");
    if (!(resumeWithinMs >= 0) || !(recentMs > 0) || !(minScore >= 0)) {
      throw new Error("이어가기 시간·최근 구간·최소 점수가 올바르지 않습니다.");
    }
    this.#release = release;
  }

  get options(): Readonly<FramePickerOptions> {
    return this.#options;
  }

  /** 창이 열려 있고 전송이 멈추지 않았으면 true입니다. */
  get active(): boolean {
    return this.#windowStart !== null && !this.#stopped;
  }

  get stopped(): boolean {
    return this.#stopped;
  }

  /** 현재 창 길이(ms)입니다. 창이 없으면 0입니다. */
  get windowMs(): number {
    return this.#windowMs;
  }

  /** 지금 보관 중인 최고 점수입니다. 없으면 -Infinity입니다. */
  get bestScore(): number {
    return this.#best?.score ?? -Infinity;
  }

  /** 지금 들어온 프레임을 고를 수 있는 시점인지입니다. 아니면 점수 계산을 건너뛰어도 됩니다. */
  accepting(now: number): boolean {
    return this.active && now >= this.#windowStart! + this.#windowMs - this.#options.recentMs;
  }

  /**
   * AIMING에 들어설 때 호출합니다. 직전 조준이 resumeWithinMs 안에 끊겼으면 이어가고(첫 짧은 창 생략, 연속 횟수 유지),
   * 아니면 새로 시작합니다. 이어갈 때도 전송 중지는 풀어 방향을 바꾼 새 대상을 놓치지 않게 합니다.
   */
  start(now: number) {
    this.#discard();
    const resume = this.#stoppedAt !== null && this.#options.resumeWithinMs > 0
      && now - this.#stoppedAt <= this.#options.resumeWithinMs;
    this.#resumed = resume;
    this.#stopped = false;
    this.#stoppedAt = null;
    if (!resume) {
      this.#sameArtwork = null;
      this.#sameCount = 0;
      this.#noArtworkCount = 0;
    }
    this.#open(now, resume ? this.#nextWindowMs() : this.#options.firstWindowMs);
  }

  /** AIMING을 벗어날 때 호출합니다. 보관 중인 프레임을 돌려주고, 이어가기 판단을 위해 시각을 기억합니다. */
  stop(now: number) {
    this.#discard();
    if (this.#windowStart !== null) this.#stoppedAt = now;
    this.#windowStart = null;
    this.#windowMs = 0;
  }

  /** 카메라를 끄거나 세션이 바뀔 때 호출합니다. 이어가기 없이 모든 상태를 지웁니다. */
  reset() {
    this.#discard();
    this.#windowStart = null;
    this.#windowMs = 0;
    this.#stoppedAt = null;
    this.#stopped = false;
    this.#resumed = false;
    this.#sameArtwork = null;
    this.#sameCount = 0;
    this.#noArtworkCount = 0;
  }

  /**
   * 프레임 하나를 점수와 함께 넣습니다. produce는 점수가 지금 최고보다 높을 때만 호출하므로
   * 전체 해상도 복사 같은 비용은 보관할 프레임에만 듭니다. 고를 수 없는 시점·최소 점수 미만은 세지 않습니다.
   * 새 최고 점수가 되면 true를 돌려줍니다.
   */
  offer(now: number, score: number, produce: () => T): boolean {
    if (!this.accepting(now) || !Number.isFinite(score)) return false;
    this.#considered++;
    if (score < this.#options.minScore) return false;
    if (this.#best !== null && score <= this.#best.score) return false;
    const payload = produce();
    if (this.#best !== null) this.#release(this.#best.payload);
    this.#best = { payload, score, capturedAt: now, windowStartedAt: this.#windowStart! };
    return true;
  }

  /** 창이 찼으면 최고 프레임을 꺼내고 다음 창을 엽니다. 아직이거나 고른 프레임이 없으면 null입니다(없으면 다음 창으로 넘어감). */
  take(now: number): Picked<T> | null {
    if (!this.active || now - this.#windowStart! < this.#windowMs) return null;
    const best = this.#best;
    const considered = this.#considered;
    const resumed = this.#resumed;
    this.#best = null;
    this.#considered = 0;
    this.#resumed = false;
    this.#open(now, this.#nextWindowMs());
    if (best === null) return null;
    return { ...best, considered, resumed };
  }

  /** 보낸 프레임의 결과를 알립니다. 같은 작품이 이어지면 창을 늘리고, 작품 없음이 이어지면 멈춥니다. */
  observe(outcome: PickerOutcome, artworkId: string | null) {
    if (outcome === "NO_ARTWORK") {
      this.#noArtworkCount++;
      this.#sameArtwork = null;
      this.#sameCount = 0;
      if (this.#noArtworkCount >= this.#options.stopAfterNoArtwork) {
        this.#stopped = true;
        this.#discard();
      }
      return;
    }
    this.#noArtworkCount = 0;
    if (outcome !== "RECOGNIZED" || !artworkId) return; // UNCERTAIN·UNKNOWN·오류는 연속을 끊지 않고 창도 바꾸지 않습니다.
    if (artworkId === this.#sameArtwork) {
      this.#sameCount++;
    } else {
      this.#sameArtwork = artworkId;
      this.#sameCount = 1;
    }
    // 다른 작품이 보이면 다시 짧은 창으로 돌아갑니다. 바뀐 길이는 다음 창부터 적용됩니다.
  }

  #nextWindowMs(): number {
    return this.#sameCount >= this.#options.confirmAfter ? this.#options.confirmedWindowMs : this.#options.windowMs;
  }

  #open(now: number, windowMs: number) {
    this.#windowStart = now;
    this.#windowMs = windowMs;
  }

  #discard() {
    if (this.#best !== null) this.#release(this.#best.payload);
    this.#best = null;
    this.#considered = 0;
  }
}
