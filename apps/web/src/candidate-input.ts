import type { CandidateResultNotice } from "./playback/core-socket.ts";
import type { AudioTurnRef } from "./playback/receiver.ts";
import type { SpeechReviewSnapshot } from "./playback/speech-input.ts";
import type { SpeechSegment } from "./vad/vad.ts";

/** 후보 판별 결과를 기다리는 최대 시간. Core의 STT 제한(2초)과 전송 지연을 넉넉히 덮는다. */
export const CANDIDATE_RESULT_TIMEOUT_MS = 6000;

export interface CandidateCore {
  readonly candidateReady: boolean;
  candidateStart(heldTurnId: string | null): string | null;
  candidateEnd(segment: SpeechSegment): boolean;
  candidateCancel(): void;
  /** STT 미리 시작. Core가 early_stt를 알리지 않았으면 보내지 않고 false. */
  candidateDraft?(audio: Float32Array): boolean;
  candidateResume?(): void;
}

export interface CandidateSpeech {
  readonly snapshot: SpeechReviewSnapshot;
  start(review?: boolean): void;
  end(segment: SpeechSegment): void;
  discard(): void;
  resolve(id: string, accepted: boolean): boolean;
}

export interface CandidateReceiver {
  readonly snapshot: { ref: AudioTurnRef | null };
}

interface CandidateInputOptions {
  onLog?(message: string): void;
  resultTimeoutMs?: number;
  setTimer?(callback: () => void, ms: number): unknown;
  clearTimer?(handle: unknown): void;
}

/**
 * 관람 화면의 발화 입력을 후보 경로와 기존 즉시 취소 경로 중 하나로 나눈다. DOM에 의존하지 않는다.
 *
 * - Core가 candidate_input을 알리지 않았으면 SpeechInput을 기존 방식(review=false)으로 쓴다.
 * - 알렸고 보류할 해설이 있으면 해설을 보류하고 candidate_start → PCM → candidate_end를 보낸다.
 *   ignore·error·시간 초과는 해설을 재개하고, request는 Core의 turn_cancel → turn_start 흐름에 맡긴다.
 *   request에서 resolve(id, true)를 쓰지 않는다. speech_start와 PCM을 다시 보내 STT와 턴이 중복된다.
 * - 보류할 해설이 없으면(재생 중인 턴 없음) 후보 경로를 거치지 않고 기존 질문 경로를 쓴다.
 */
export class CandidateInput {
  private active: { speechId: string; candidateId: string; ended: boolean; drafted?: boolean } | null = null;
  private timer: unknown = null;
  private artworkId: string | null = null;
  private core: CandidateCore;
  private speech: CandidateSpeech;
  private receiver: CandidateReceiver;
  private options: CandidateInputOptions;

  constructor(core: CandidateCore, speech: CandidateSpeech, receiver: CandidateReceiver, options: CandidateInputOptions = {}) {
    this.core = core;
    this.speech = speech;
    this.receiver = receiver;
    this.options = options;
  }

  /**
   * STT 미리 시작을 쓸지(관람 화면 토글). 끄면 Core가 early_stt를 알려도 draft를 보내지 않아 기존 방식과 같다.
   * Core 설정을 바꾸거나 재배포하지 않고 켠/끈 경우를 비교하기 위한 것이다. 이미 보낸 draft는 그대로 처리한다.
   */
  earlySttEnabled = true;

  /** 판별 중인 후보가 있는지. */
  get pending(): boolean { return this.active !== null; }

  /** 최소 발화 조건 충족(VAD onSpeechRealStart). */
  start(): void {
    this.release({ cancel: true, resume: false }); // 이전 후보는 새 발화가 대체한다. 보류는 새 발화가 이어받는다.
    const useCandidate = this.core.candidateReady;
    const heldTurnId = this.receiver.snapshot.ref?.turnId ?? null;
    this.speech.start(useCandidate);
    if (!useCandidate) return;
    const { id, state } = this.speech.snapshot;
    if (state !== "recording" || !id) return; // 보류할 해설이 없어 일반 질문 경로로 시작했다.
    const candidateId = this.core.candidateStart(heldTurnId);
    if (!candidateId) {
      this.log("후보 시작을 보내지 못해 해설을 재개합니다.");
      this.speech.resolve(id, false);
      return;
    }
    this.active = { speechId: id, candidateId, ended: false };
    this.log(`해설 보류 · 후보 발화 시작 · 후보=${candidateId}`);
  }

  /** 발화 종료(VAD onSpeechEnd). */
  end(segment: SpeechSegment): void {
    const active = this.active;
    this.speech.end(segment);
    if (!active) return;
    if (this.speech.snapshot.id !== active.speechId) {
      // 보류하던 해설 턴이 이미 바뀌었다. Core도 후보를 무효로 본다.
      this.release({ cancel: true, resume: false });
      return;
    }
    if (!this.core.candidateEnd(segment)) {
      this.log("후보 음성을 보내지 못해 해설을 재개합니다.");
      this.release({ cancel: false, resume: true });
      return;
    }
    active.ended = true;
    this.armTimer(active.candidateId);
  }

  /** 후보 발화 중 0.5초 침묵(VAD onSpeechDraft). 그때까지의 음성으로 Core가 STT를 먼저 시작하게 한다. */
  draft(audio: Float32Array): void {
    const active = this.active;
    if (!active || active.ended || !this.earlySttEnabled || !this.core.candidateDraft?.(audio)) return;
    active.drafted = true;
    this.log(`STT 미리 시작 · ${Math.round(audio.length / 16)}ms · 후보=${active.candidateId}`);
  }

  /** 미리 시작한 뒤 다시 말함(VAD onSpeechResume). 종료 때 전체 음성으로 다시 판별받는다. */
  resume(): void {
    const active = this.active;
    if (!active?.drafted || active.ended) return;
    this.core.candidateResume?.();
    this.log(`미리 시작 뒤 다시 말함 · 종료 때 전체 음성으로 판별 · 후보=${active.candidateId}`);
  }

  /** 15초 상한 초과·마이크 종료로 발화를 버릴 때(VAD onSpeechDiscarded). */
  discard(): void {
    const active = this.active;
    this.speech.discard();
    if (active) this.release({ cancel: true, resume: true });
  }

  /** Core의 candidate_result. 현재 후보와 일치하지 않는 결과는 무시한다. */
  handleResult(result: CandidateResultNotice): void {
    const active = this.active;
    if (!active || active.candidateId !== result.candidateId) return;
    if (result.decision === "request") {
      // 보류 정리와 새 답변 재생은 Core의 turn_cancel → turn_start가 기존 처리 코드를 통해 수행한다.
      this.release({ cancel: false, resume: false });
      this.log("요청으로 판별 · Core의 새 턴을 기다립니다.");
      return;
    }
    // ignore, error, uncertain, 알 수 없는 값 모두 해설을 이어 듣는다.
    this.release({ cancel: false, resume: true });
    this.log(result.decision === "ignore"
      ? "요청 아님 · 해설을 이어 듣습니다."
      : `판별 실패(${result.decision}${result.reason ? ` · ${result.reason}` : ""}) · 해설을 이어 듣습니다.`);
  }

  /** 프레임 인식 결과의 작품 ID. 확정된 작품이 다른 확정 작품으로 바뀌면 후보를 정리한다. */
  observeArtwork(artworkId: string | null): void {
    if (artworkId === null) return;
    const previous = this.artworkId;
    this.artworkId = artworkId;
    if (previous !== null && previous !== artworkId) this.cancel("작품 변경");
  }

  /** 작품 변경·연결 종료·관람 종료. 진행 중인 후보를 버리고 보류한 해설이 남아 있으면 재개한다. */
  cancel(reason: string): void {
    if (!this.active) return;
    this.log(`후보 정리 · ${reason}`);
    this.release({ cancel: true, resume: true });
  }

  /** 관람을 새로 시작할 때 이전 작품 기록을 지운다. */
  reset(): void {
    this.cancel("초기화");
    this.artworkId = null;
  }

  private release({ cancel, resume }: { cancel: boolean; resume: boolean }): void {
    const active = this.active;
    if (!active) return;
    this.active = null;
    if (this.timer !== null) this.options.clearTimer ? this.options.clearTimer(this.timer) : clearTimeout(this.timer as ReturnType<typeof setTimeout>);
    this.timer = null;
    if (cancel) this.core.candidateCancel();
    if (resume) this.speech.resolve(active.speechId, false);
  }

  private armTimer(candidateId: string): void {
    const set = this.options.setTimer ?? ((callback: () => void, ms: number) => setTimeout(callback, ms));
    this.timer = set(() => {
      if (this.active?.candidateId !== candidateId) return;
      this.timer = null;
      this.log("후보 판별 시간 초과 · 해설을 이어 듣습니다.");
      this.release({ cancel: true, resume: true });
    }, this.options.resultTimeoutMs ?? CANDIDATE_RESULT_TIMEOUT_MS);
  }

  private log(message: string): void {
    this.options.onLog?.(message);
  }
}
