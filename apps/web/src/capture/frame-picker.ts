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
}

export const DEFAULT_PICKER_OPTIONS: Readonly<FramePickerOptions> = {
  firstWindowMs: 300,
  windowMs: 1000,
  confirmedWindowMs: 3000,
  confirmAfter: 2,
  stopAfterNoArtwork: 2,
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
}

export class FramePicker<T> {
  #options: FramePickerOptions;
  #windowStart: number | null = null;
  #windowMs = 0;
  #best: Picked<T> | null = null;
  #considered = 0;
  #sameArtwork: string | null = null;
  #sameCount = 0;
  #noArtworkCount = 0;
  #stopped = false;
  #release: (payload: T) => void;

  /** release는 보관하지 않게 된 프레임을 돌려줄 때 호출합니다(캔버스 재사용 등). */
  constructor(options: Partial<FramePickerOptions> = {}, release: (payload: T) => void = () => undefined) {
    this.#options = { ...DEFAULT_PICKER_OPTIONS, ...options };
    const { firstWindowMs, windowMs, confirmedWindowMs, confirmAfter, stopAfterNoArtwork } = this.#options;
    if (!(firstWindowMs > 0) || !(windowMs > 0) || !(confirmedWindowMs > 0)) throw new Error("창 길이는 0보다 커야 합니다.");
    if (!(confirmAfter >= 1) || !(stopAfterNoArtwork >= 1)) throw new Error("횟수는 1 이상이어야 합니다.");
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

  /** AIMING에 들어설 때 호출합니다. 같은 조준 안의 연속 인식 상태를 새로 시작합니다. */
  start(now: number) {
    this.#discard();
    this.#sameArtwork = null;
    this.#sameCount = 0;
    this.#noArtworkCount = 0;
    this.#stopped = false;
    this.#open(now, this.#options.firstWindowMs);
  }

  /** AIMING을 벗어나거나 카메라를 끌 때 호출합니다. 보관 중인 프레임을 돌려줍니다. */
  stop() {
    this.#discard();
    this.#windowStart = null;
    this.#windowMs = 0;
  }

  /** 지금 보관 중인 최고 점수입니다. 없으면 -Infinity입니다. */
  get bestScore(): number {
    return this.#best?.score ?? -Infinity;
  }

  /**
   * 프레임 하나를 점수와 함께 넣습니다. produce는 점수가 지금 최고보다 높을 때만 호출하므로
   * 전체 해상도 복사 같은 비용은 보관할 프레임에만 듭니다. 창이 없거나 멈춘 상태면 세지 않습니다. 더 높은 점수를 돌려줍니다.
   */
  offer(now: number, score: number, produce: () => T): boolean {
    if (!this.active || !Number.isFinite(score)) return false;
    this.#considered++;
    if (this.#best !== null && score <= this.#best.score) return false;
    const payload = produce();
    if (this.#best !== null) this.#release(this.#best.payload);
    this.#best = { payload, score, capturedAt: now, windowStartedAt: this.#windowStart!, considered: this.#considered };
    return true;
  }

  /** 창이 찼으면 최고 프레임을 꺼내고 다음 창을 엽니다. 아직이거나 프레임이 없으면 null입니다(프레임이 없으면 창을 연장). */
  take(now: number): Picked<T> | null {
    if (!this.active || now - this.#windowStart! < this.#windowMs) return null;
    const best = this.#best;
    const considered = this.#considered;
    this.#best = null;
    this.#considered = 0;
    this.#open(now, this.#nextWindowMs());
    if (best === null) return null;
    return { ...best, considered };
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
