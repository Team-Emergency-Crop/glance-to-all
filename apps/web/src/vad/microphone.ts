export type MicrophoneState = "idle" | "starting" | "running" | "stopping" | "error";

export interface MicrophoneInfo {
  label: string;
  sampleRate?: number;
  channelCount?: number;
  contextSampleRate: number;
}

interface MicrophoneCallbacks {
  onChange(state: MicrophoneState, message: string, info: MicrophoneInfo | null): void;
  onLevel(level: number): void;
  onLog(message: string): void;
}

interface Attempt {
  context: AudioContext;
  stream?: MediaStream;
  source?: MediaStreamAudioSourceNode;
  analyser?: AnalyserNode;
  frame?: number;
  removeListeners: (() => void)[];
  closing?: Promise<void>;
}

function describeError(error: unknown): string {
  const name = error instanceof Error ? error.name : "UnknownError";
  switch (name) {
    case "NotAllowedError":
    case "SecurityError":
      return "마이크 접근이 허용되지 않았습니다. 브라우저의 사이트 권한과 OS의 마이크 설정을 확인한 뒤 다시 시작하세요.";
    case "NotFoundError":
      return "사용할 마이크를 찾지 못했습니다. 입력 장치를 연결한 뒤 다시 시작하세요.";
    case "NotReadableError":
    case "AbortError":
      return "마이크 입력을 열지 못했습니다. 장치 연결과 다른 앱의 사용 여부를 확인하세요.";
    default:
      return `오디오 입력을 준비하지 못했습니다 (${name}). 입력을 정리했으니 다시 시작할 수 있습니다.`;
  }
}

// Each start owns its resources. A stopped attempt must never adopt a late stream.
export class MicrophoneSession {
  private callbacks: MicrophoneCallbacks;
  private attempt: Attempt | null = null;
  private state: MicrophoneState = "idle";
  private generation = 0;
  private stopping: Promise<void> = Promise.resolve();
  private disposed = false;

  constructor(callbacks: MicrophoneCallbacks) {
    this.callbacks = callbacks;
  }

  private change(state: MicrophoneState, message: string, info: MicrophoneInfo | null = null) {
    this.state = state;
    if (!this.disposed) this.callbacks.onChange(state, message, info);
  }

  private isCurrent(attempt: Attempt) {
    return !this.disposed && this.attempt === attempt;
  }

  private release(attempt: Attempt): Promise<void> {
    if (attempt.closing) return attempt.closing;
    for (const remove of attempt.removeListeners) remove();
    if (attempt.frame !== undefined) cancelAnimationFrame(attempt.frame);
    attempt.source?.disconnect();
    attempt.analyser?.disconnect();
    attempt.stream?.getTracks().forEach((track) => track.stop());
    attempt.closing = attempt.context.state === "closed"
      ? Promise.resolve()
      : attempt.context.close().catch(() => {
        if (!this.disposed) this.callbacks.onLog("AudioContext 종료를 확인하지 못했습니다. 페이지를 새로고침하세요.");
      });
    return attempt.closing;
  }

  async start(): Promise<void> {
    if (this.disposed || !["idle", "error"].includes(this.state)) return;
    if (!globalThis.isSecureContext || !navigator.mediaDevices?.getUserMedia || !globalThis.AudioContext) {
      this.change("error", "이 브라우저에서는 마이크를 시작할 수 없습니다. PC의 localhost 또는 신뢰되는 HTTPS 주소와 Web Audio 지원을 확인하세요.");
      return;
    }

    const generation = ++this.generation;
    this.change("starting", "마이크 입력을 준비 중입니다. 권한 요청이 나오면 허용하세요. 기다리는 동안에도 종료할 수 있습니다.");
    this.callbacks.onLog("마이크 시작 요청");
    let attempt: Attempt | undefined;
    try {
      // resume() is called during the user's click, before waiting for permission.
      attempt = { context: new AudioContext(), removeListeners: [] };
      this.attempt = attempt;
      await attempt.context.resume();
      if (!this.isCurrent(attempt)) return;

      const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
      if (!this.isCurrent(attempt)) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      attempt.stream = stream;
      const track = stream.getAudioTracks()[0];
      if (!track || track.readyState !== "live" || attempt.context.state !== "running") {
        throw new DOMException("Audio input is unavailable", "NotReadableError");
      }

      const settings = track.getSettings();
      const info: MicrophoneInfo = {
        label: track.label || "미확인 (브라우저에서 장치명을 제공하지 않음)",
        sampleRate: settings.sampleRate,
        channelCount: settings.channelCount,
        contextSampleRate: attempt.context.sampleRate,
      };
      const activeAttempt = attempt;
      const onEnded = () => {
        if (this.isCurrent(activeAttempt)) void this.stop("입력 장치 연결이 종료됐습니다. 장치를 확인한 뒤 직접 다시 시작하세요.");
      };
      const onMute = () => {
        if (this.isCurrent(activeAttempt)) void this.stop("입력 장치가 음소거되거나 중단돼 입력을 종료했습니다. 장치를 확인한 뒤 직접 다시 시작하세요.");
      };
      track.addEventListener("ended", onEnded);
      track.addEventListener("mute", onMute);
      attempt.removeListeners.push(() => {
        track.removeEventListener("ended", onEnded);
        track.removeEventListener("mute", onMute);
      });
      if (track.muted) {
        throw new DOMException("Audio input is muted", "NotReadableError");
      }

      attempt.source = attempt.context.createMediaStreamSource(stream);
      attempt.analyser = attempt.context.createAnalyser();
      attempt.analyser.fftSize = 2048;
      attempt.source.connect(attempt.analyser);
      // No destination connection: microphone input must not play through speakers.
      const samples = new Float32Array(attempt.analyser.fftSize);
      let lastUpdate = -Infinity;
      const updateLevel = (time: number) => {
        if (!this.isCurrent(activeAttempt)) return;
        if (time - lastUpdate >= 100) {
          activeAttempt.analyser!.getFloatTimeDomainData(samples);
          const rms = Math.sqrt(samples.reduce((sum, sample) => sum + sample * sample, 0) / samples.length);
          this.callbacks.onLevel(Math.min(1, rms * 4));
          lastUpdate = time;
        }
        activeAttempt.frame = requestAnimationFrame(updateLevel);
      };
      attempt.frame = requestAnimationFrame(updateLevel);
      this.change("running", "마이크 입력 중입니다. 장치명과 입력 크기를 확인하세요.", info);
      this.callbacks.onLog("마이크 입력 연결됨");
    } catch (error) {
      if (attempt) await this.release(attempt);
      if (this.disposed || generation !== this.generation) return;
      this.attempt = null;
      this.callbacks.onLevel(0);
      const message = describeError(error);
      this.change("error", message);
      this.callbacks.onLog(message);
    }
  }

  async stop(message = "마이크 입력을 종료했습니다."): Promise<void> {
    if (this.state === "stopping") return this.stopping;
    if (this.disposed || ["idle", "error"].includes(this.state)) return;
    const generation = ++this.generation;
    const attempt = this.attempt;
    this.attempt = null;
    // 장치 중단 콜백에서 stop()이 다시 호출돼도 같은 정리 완료를 기다린다.
    this.stopping = (attempt ? this.release(attempt) : Promise.resolve()).then(() => {
      if (this.disposed || generation !== this.generation) return;
      this.change("idle", `${message} 권한 요청 창이 남아 있으면 닫아도 됩니다.`);
      this.callbacks.onLog(message);
    });
    this.change("stopping", "마이크 입력을 정리 중입니다.");
    this.callbacks.onLevel(0);
    await this.stopping;
  }

  async dispose(): Promise<void> {
    this.disposed = true;
    ++this.generation;
    const attempt = this.attempt;
    this.attempt = null;
    if (attempt) await this.release(attempt);
  }

  // 연결 중인 입력의 참조를 전달. 마이크를 새로 열거나 복사하지 않음
  getInput(): {
    stream: MediaStream;
    audioContext: AudioContext;
  } | null {
    const attempt = this.attempt;

    if (this.state !== "running" || !attempt?.stream) {
      return null;
    }

    return {
      stream: attempt.stream,
      audioContext: attempt.context,
    };
  }
}
