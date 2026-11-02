import type { CoreAudioSocket, CoreSocketState } from "./playback/core-socket.ts";
import type { MicrophoneSession, MicrophoneState } from "./vad/microphone.ts";
import type { VadSession, VadState } from "./vad/vad.ts";

export type VisitState = "idle" | "starting" | "ready" | "input-stopping" | "input-error" | "recovering" | "stopping" | "error";

interface InputAttempt {
  vadStarting: boolean;
}

interface Attempt {
  input: InputAttempt | null;
  inputStopping: Promise<unknown> | null;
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
  get active() { return this.state !== "idle" && this.state !== "error"; }

  private change(state: VisitState, message: string) {
    this.currentState = state;
    this.onState(state, message);
  }

  private current(attempt: Attempt) {
    return this.attempt === attempt && !attempt.ending;
  }

  private currentInput(attempt: Attempt, input: InputAttempt) {
    return this.current(attempt) && attempt.input === input;
  }

  start(url: string): void {
    if (this.active) return;
    const attempt: Attempt = { input: null, inputStopping: null, ending: null };
    this.attempt = attempt;
    this.change("starting", "Core·마이크·음성 감지를 준비 중입니다. 권한 요청이 나오면 허용하세요.");
    if (!this.current(attempt)) return;
    try {
      this.startInput(attempt);
      if (this.current(attempt)) this.core.connect(url);
    } catch (error) {
      this.stop(error instanceof Error ? error.message : "Core 연결에 실패했습니다.", true);
    }
  }

  observeCoreState(state: CoreSocketState, message: string): void {
    const attempt = this.attempt;
    if (!attempt) return;
    // Core 실패는 idle 정리 알림 뒤 error가 온다. 마지막 실패 원인을 보존한다.
    if (state === "error" && attempt.ending) {
      attempt.ending = { state: "error", message };
    } else if (this.current(attempt)) {
      if (state === "ready" && attempt.input) this.startVad(attempt, attempt.input);
      else if (state === "idle" || state === "error") this.stop(message, state === "error");
    }
  }

  observeMicrophoneState(state: MicrophoneState, message: string): void {
    const attempt = this.attempt;
    if (!attempt?.input || !this.current(attempt)) return;
    if (state === "error") this.failInput(attempt, attempt.input, message);
    else if (state === "stopping" || state === "idle") {
      this.failInput(attempt, attempt.input, "마이크 입력이 중단됐습니다. 장치 연결과 권한을 확인하세요.");
    }
  }

  observeVadState(state: VadState, message: string): void {
    const attempt = this.attempt;
    if (!attempt?.input || !this.current(attempt)) return;
    if (state === "error" || state === "idle") this.failInput(attempt, attempt.input, message);
  }

  retryInput(): void {
    const attempt = this.attempt;
    if (this.state !== "input-error" || !attempt || !this.current(attempt) || !this.core.ready) return;
    this.change("recovering", "Core 연결을 유지하며 음성 입력을 다시 준비합니다. 권한 요청이 나오면 허용하세요.");
    if (this.current(attempt)) this.startInput(attempt);
  }

  private startInput(attempt: Attempt): void {
    const input: InputAttempt = { vadStarting: false };
    attempt.input = input;
    attempt.inputStopping = null;
    try {
      // 클릭 안에서 AudioContext를 활성화한다. Core 응답을 먼저 기다리지 않는다.
      void this.microphone.start().then(() => this.startVad(attempt, input))
        .catch(error => this.failInput(attempt, input, error));
    } catch (error) {
      this.failInput(attempt, input, error);
    }
  }

  private startVad(attempt: Attempt, inputAttempt: InputAttempt): void {
    if (!this.currentInput(attempt, inputAttempt) || inputAttempt.vadStarting || !this.core.ready) return;
    const input = this.microphone.getInput();
    if (!input) return;
    inputAttempt.vadStarting = true;
    void this.vad.start(input).then(() => {
      if (this.currentInput(attempt, inputAttempt) && this.core.ready && this.microphone.getInput()) {
        this.change("ready", "음성 입력 준비 완료. 질문하면 전사와 응답을 확인할 수 있습니다.");
      }
    }).catch(error => this.failInput(attempt, inputAttempt, error));
  }

  private releaseInput(attempt: Attempt, message: string): Promise<unknown> {
    attempt.input = null;
    return attempt.inputStopping ??= Promise.all([this.vad.stop(), this.microphone.stop(message)]);
  }

  private failInput(attempt: Attempt, input: InputAttempt, error: unknown): void {
    if (!this.currentInput(attempt, input)) return;
    const message = error instanceof Error ? error.message : String(error);
    if (this.state === "starting") { this.stop(message, true); return; }
    attempt.input = null;
    this.change("input-stopping", "관람 연결을 유지하며 음성 입력을 정리하고 있습니다.");
    // 이미 제출한 질문의 응답은 유지하고, 아직 수집 중인 발화만 닫는다.
    this.core.discardSpeech();
    void this.releaseInput(attempt, message).then(() => {
      if (this.current(attempt)) {
        this.change("input-error", `${message} 관람 연결과 응답은 유지합니다. 음성 질문·끼어들기는 입력을 다시 연결한 뒤 사용할 수 있습니다.`);
      }
    }).catch(() => {
      if (this.current(attempt)) this.stop("음성 입력 정리에 실패했습니다. 페이지를 새로고침하세요.", true);
    });
  }

  stop(message = "관람을 종료했습니다. 다시 시작하려면 관람 시작을 누르세요.", error = false): void {
    const attempt = this.attempt;
    if (!attempt || attempt.ending) return;
    attempt.ending = { state: error ? "error" : "idle", message };
    this.change("stopping", "입력·감지·Core 연결을 정리하고 있습니다.");
    const stopping = this.releaseInput(attempt, message);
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
