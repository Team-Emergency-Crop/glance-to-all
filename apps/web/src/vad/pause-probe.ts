// STT 미리 시작(선행 전사)의 사전 측정. Core에는 아무것도 보내지 않고, 실제 발화에서
// "말끝 대기 중 침묵이 pauseFrames에 도달한 지점"과 "그 뒤 다시 말해 버렸을 STT"만 센다.
// 침묵 계산은 vad-web의 말끝 판정과 같다: 종료 임계값 미만이면 +1, 시작 임계값 이상이면 0.
// 그 사이 확률은 세지도 되돌리지도 않는다.

export interface PauseProbeSummary {
  /** 상한 없이 셌을 때 침묵이 기준에 도달한 횟수 */
  points: number;
  /** 상한을 적용했을 때 미리 보냈을 횟수 */
  drafts: number;
  /** 미리 보낸 뒤 다시 말해 버렸을 횟수 */
  wasted: number;
  /** 마지막으로 미리 보낸 음성을 발화 종료까지 유지해 그 전사를 다시 쓸 수 있었는지 */
  reused: boolean;
  /** 이 방식의 STT 호출 수. 재사용하면 미리 보낸 횟수, 아니면 종료 시 1회를 더한다(기존 방식은 항상 1회). */
  sttCalls: number;
}

export interface PauseThreshold {
  positive: number;
  negative: number;
}

export class PauseProbe {
  private readonly pauseFrames: number;
  private readonly maxDrafts: number;
  private silence = 0;
  private points = 0;
  private drafts = 0;
  private wasted = 0;
  private pending = false;

  /** pauseFrames가 0 이하이면 지점을 만들지 않는다(말끝 대기보다 기준이 길 때). */
  constructor(pauseFrames: number, maxDrafts: number) {
    if (!Number.isInteger(pauseFrames) || !Number.isInteger(maxDrafts) || maxDrafts < 0) {
      throw new Error("선행 STT 기준 프레임과 상한은 정수여야 합니다.");
    }
    this.pauseFrames = pauseFrames;
    this.maxDrafts = maxDrafts;
  }

  reset(): void {
    this.silence = 0;
    this.points = 0;
    this.drafts = 0;
    this.wasted = 0;
    this.pending = false;
  }

  /**
   * 말하는 중인 프레임 하나를 반영한다. confirmed가 아니면 미리 보낼 수 없다(speech_start 전).
   * 미리 보냈을 지점이면 "draft", 미리 보낸 뒤 다시 말했으면 "resume"을 돌려준다.
   */
  frame(probability: number, threshold: PauseThreshold, confirmed: boolean): "draft" | "resume" | null {
    if (probability >= threshold.positive) {
      this.silence = 0;
      if (!this.pending) return null;
      this.pending = false;
      this.wasted++;
      return "resume";
    }
    if (probability >= threshold.negative) return null;
    this.silence++;
    if (this.pauseFrames <= 0 || this.silence !== this.pauseFrames || !confirmed) return null;
    this.points++;
    if (this.drafts >= this.maxDrafts) return null;
    this.drafts++;
    this.pending = true;
    return "draft";
  }

  summary(): PauseProbeSummary {
    return {
      points: this.points,
      drafts: this.drafts,
      wasted: this.wasted,
      reused: this.pending,
      sttCalls: this.drafts + (this.pending ? 0 : 1),
    };
  }
}
