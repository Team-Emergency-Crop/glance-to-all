import type { CoreAudioSocket, CoreSocketState } from "./playback/core-socket.ts";
import type { MicrophoneSession, MicrophoneState } from "./vad/microphone.ts";
import type { VadSession, VadState } from "./vad/vad.ts";

export type VisitState = "idle" | "starting" | "ready" | "stopping" | "error";

interface Attempt {
  vadStarting: boolean;
  ending: { state: "idle" | "error"; message: string } | null;
}

/** Web 준비 수명만 묶는다. 작품 확정과 자동 해설은 Core의 별도 계약이다. */
export class VisitSession {
  private attempt: Attempt | null = null;
  private currentState: VisitState = "idle";
  private core: CoreAudioSocket;
  private microphone: MicrophoneSession;
  private vad: VadSession;
  private onState: (state: VisitState, message: string) => void;

  constructor(
    core: CoreAudioSocket,
    microphone: MicrophoneSession,
    vad: VadSession,
    onState: (state: VisitState, message: string) => void,
  ) {
    this.core = core;
    this.microphone = microphone;
    this.vad = vad;
    this.onState = onState;
  }

  get state() { return this.currentState; }
  get active() { return this.state === "starting" || this.state === "ready" || this.state === "stopping"; }

  private change(state: VisitState, message: string) {
    this.currentState = state;
    this.onState(state, message);
  }

  private current(attempt: Attempt) {
    return this.attempt === attempt && !attempt.ending;
  }

  start(url: string): void {
    if (this.active) return;
    const attempt: Attempt = { vadStarting: false, ending: null };
    this.attempt = attempt;
    this.change("starting", "Core·마이크·음성 감지를 준비 중입니다. 권한 요청이 나오면 허용하세요.");
    if (!this.current(attempt)) return;
    try {
      // 클릭 안에서 AudioContext를 활성화한다. Core 응답을 먼저 기다리지 않는다.
      void this.microphone.start().then(() => this.startVad(attempt)).catch(error => this.fail(attempt, error));
      if (this.current(attempt)) this.core.connect(url);
    } catch (error) {
      this.fail(attempt, error);
    }
  }

  observeCoreState(state: CoreSocketState, message: string): void {
    const attempt = this.attempt;
    if (!attempt) return;
    // Core 실패는 idle 정리 알림 뒤 error가 온다. 마지막 실패 원인을 보존한다.
    if (state === "error" && attempt.ending) {
      attempt.ending = { state: "error", message };
    } else if (this.current(attempt)) {
      if (state === "ready") this.startVad(attempt);
      else if (state === "idle" || state === "error") this.stop(message, state === "error");
    }
  }

  observeMicrophoneState(state: MicrophoneState, message: string): void {
    if (!this.attempt || !this.current(this.attempt)) return;
    if (state === "error") this.stop(message, true);
    else if (state === "stopping" || state === "idle") {
      this.stop("마이크 입력이 중단됐습니다. 장치를 확인한 뒤 관람을 다시 시작하세요.", true);
    }
  }

  observeVadState(state: VadState, message: string): void {
    if (!this.attempt || !this.current(this.attempt)) return;
    if (state === "error" || state === "idle") this.stop(message, true);
  }

  private startVad(attempt: Attempt): void {
    if (!this.current(attempt) || attempt.vadStarting || !this.core.ready) return;
    const input = this.microphone.getInput();
    if (!input) return;
    attempt.vadStarting = true;
    void this.vad.start(input).then(() => {
      if (this.current(attempt) && this.core.ready && this.microphone.getInput()) {
        this.change("ready", "음성 입력 준비 완료. 질문하면 전사와 응답을 확인할 수 있습니다.");
      }
    }).catch(error => this.fail(attempt, error));
  }

  private fail(attempt: Attempt, error: unknown): void {
    if (this.current(attempt)) {
      this.stop(error instanceof Error ? error.message : "관람 준비에 실패했습니다. 다시 시작하세요.", true);
    }
  }

  stop(message = "관람을 종료했습니다. 다시 시작하려면 관람 시작을 누르세요.", error = false): void {
    const attempt = this.attempt;
    if (!attempt || attempt.ending) return;
    attempt.ending = { state: error ? "error" : "idle", message };
    this.change("stopping", "입력·감지·Core 연결을 정리하고 있습니다.");
    const stopping = Promise.all([this.vad.stop(), this.microphone.stop(message)]);
    this.core.disconnect();
    void stopping.catch(() => {
      attempt.ending = { state: "error", message: "입력 정리를 확인하지 못했습니다. 페이지를 새로고침하세요." };
    }).then(() => {
      if (this.attempt !== attempt) return;
      this.attempt = null;
      this.change(attempt.ending!.state, attempt.ending!.message);
    });
  }
}
