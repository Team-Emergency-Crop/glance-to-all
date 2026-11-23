import type { RealTimeVADOptions } from "@ricky0123/vad-web";
import { createVadEngine } from "./vad-engine.ts";
import type { VadEngine, VadEngineFactory } from "./vad-engine.ts";
import { PauseProbe } from "./pause-probe.ts";
import type { PauseProbeSummary } from "./pause-probe.ts";
import {
  EARLY_STT_MAX_DRAFTS, EARLY_STT_PAUSE_MS, MAX_UTTERANCE_MS, VAD_FRAME_SAMPLES, VAD_MODEL, VAD_SAMPLE_RATE, VAD_TUNING,
} from "./settings.ts";

// VAD에 전달할 설정과 이벤트 처리 방식 생성
// 공식 API: https://docs.vad.ricky0123.com/user-guide/api/

// 입출력 형태 정리
export interface VadInput {
  stream: MediaStream;
  audioContext: AudioContext;
}

// 바깥 코드에 전달할 결과물(입력)
export interface SpeechSegment {
  audio: Float32Array; // 진폭
  sampleRate: number;
  durationMs: number;
}

/** 음성 확률이 positive 이상이면 말 시작·음성 프레임, negative 미만이면 말끝 후보로 본다. */
export interface VadThreshold {
  positive: number;
  negative: number;
}

export interface VadCallbacks {
  onSpeechStart: () => void;
  onSpeechRealStart: () => void;
  onSpeechEnd: (segment: SpeechSegment) => void;
  onVADMisfire: () => void;
}

// 라이브러리에 전달할 객체 생성
export function createVadOptions(
  input: VadInput,
  callbacks: VadCallbacks,
): Partial<RealTimeVADOptions> {
  const getExistingStream = async (): Promise<MediaStream> => {
    const track = input.stream.getAudioTracks()[0];

    if (!track || track.readyState !== "live" || track.muted) {
      throw new Error("사용 가능한 마이크 입력이 없습니다. 마이크를 다시 시작하세요.");
    }
    if (input.audioContext.state !== "running") {
      throw new Error("AudioContext가 실행 중이 아닙니다. 마이크를 다시 시작하세요.");
    }

    return input.stream;
  };

  return {
    // ...은 위 객체의 항목들을 이 설정 객체 안에 펼쳐 넣는 문법입니다.
    ...VAD_TUNING,

    audioContext: input.audioContext,
    getStream: getExistingStream,
    resumeStream: getExistingStream,

    // microphone.ts가 입력 수명 관리 -> track 종료는 여기서 X
    // 실제 종료 연결: VAD를 정리하고 마이크 트랙과 AudioContext 해제 필요
    pauseStream: async () => {},

    // 모델 준비 후 start()로 명시적으로 감지 시작
    startOnLoad: false,

    // 첫 시험 모델. 품질 비교·튜닝 전
    model: VAD_MODEL,

    // prepare:vad로 준비한 public/vad/의 자산 URL
    // 파일명을 뒤에 붙이므로 마지막 / 유지
    baseAssetPath: "/vad/",
    onnxWASMBasePath: "/vad/",

    // 사용자가 감지를 중단했을 때 말하던 조각을 완성된 발화로 제출하지 않습니다.
    submitUserSpeechOnPause: false,

    // 5. 라이브러리 이벤트를 우리 코드의 콜백으로 전달합니다.
    onSpeechStart: () => {
      // 아직 확정된 질문은 아닙니다. 이후 오탐으로 끝날 수도 있습니다.
      callbacks.onSpeechStart();
    },

    onSpeechRealStart: () => callbacks.onSpeechRealStart(),

    onSpeechEnd: (audio: Float32Array) => {
      // 1초에 16000개 샘플이 있으므로, 샘플 수 / 16000 = 길이(초)입니다.
      // 1000을 곱하면 밀리초가 됩니다. 길이에는 라이브러리가 붙인 패딩도 포함됩니다.
      const durationMs = (audio.length / VAD_SAMPLE_RATE) * 1000;

      callbacks.onSpeechEnd({
        audio,
        sampleRate: VAD_SAMPLE_RATE,
        durationMs,
      });
    },

    onVADMisfire: () => {
      // 유효한 발화가 아니므로 STT에 보낼 질문을 만들지 않습니다.
      callbacks.onVADMisfire();
    },
  };
}

export type VadState = "idle" | "loading" | "listening" | "speaking" | "error";

interface VadSessionCallbacks extends VadCallbacks {
  /** 후보 시작 시 한 번 판단하며, 수집 도중 허용돼도 이 발화를 승격하지 않는다. */
  canStartSpeech?(): boolean;
  onSpeechDiscarded?(): void;
  /** STT 미리 시작 사전 측정. 연결한 경우에만 세며, 제출되는 발화(onSpeechEnd) 직후 한 번 전달한다. */
  onEarlySttProbe?(summary: PauseProbeSummary): void;
  /**
   * STT 미리 시작. 확정된 발화 중 침묵이 기준에 도달하면(발화당 최대 EARLY_STT_MAX_DRAFTS회) 그때까지의 음성을 준다.
   * audio는 이 발화의 onSpeechEnd 구간의 앞부분과 같다(같은 프레임을 같은 순서로 모은다). 연결한 경우에만 프레임을 모은다.
   */
  onSpeechDraft?(audio: Float32Array): void;
  /** 미리 시작한 뒤 다시 말했다. 그 draft의 전사는 쓸 수 없다. */
  onSpeechResume?(): void;
  onState(state: VadState, message: string): void;
  onProbability(probability: number): void;
  onError(message: string): void;
  onLog(message: string): void;
}

interface VadRun {
  engine: VadEngine | null;
  acceptingEvents: boolean;
  discardPending: boolean;
  speaking: boolean;
  accepted: boolean;
  confirmed: boolean;
  speechSamples: number;
  frameSamples: number;
  threshold: VadThreshold;
  probe: PauseProbe | null;
  /** onSpeechDraft용으로 vad-web의 발화 버퍼와 같은 프레임을 모은다. 말하지 않을 때는 시작 전 여유 구간만 남긴다. */
  frames: Float32Array[] | null;
}

function concatFrames(frames: Float32Array[]): Float32Array {
  const audio = new Float32Array(frames.reduce((total, frame) => total + frame.length, 0));
  let offset = 0;
  for (const frame of frames) {
    audio.set(frame, offset);
    offset += frame.length;
  }
  return audio;
}

export class VadSession {
  private callbacks: VadSessionCallbacks;
  private factory: VadEngineFactory;
  private run: VadRun | null = null;
  private disposed = false;

  constructor(callbacks: VadSessionCallbacks, factory: VadEngineFactory = createVadEngine) {
    this.callbacks = callbacks;
    this.factory = factory;
  }

  private isCurrent(run: VadRun) {
    return !this.disposed && this.run === run;
  }

  private isAccepting(run: VadRun) {
    return this.isCurrent(run) && run.acceptingEvents && !run.discardPending;
  }

  private async release(run: VadRun) {
    try {
      await run.engine?.dispose();
    } catch (error) {
      if (!this.disposed) {
        this.callbacks.onLog(`VAD 정리 실패: ${error instanceof Error ? error.message : "알 수 없는 오류"}`);
      }
    }
  }

  private async fail(run: VadRun, error: unknown) {
    if (this.isCurrent(run)) {
      // 먼저 무효화해야 정리 중 도착한 콜백도 화면에 반영되지 않음
      this.run = null;
      this.callbacks.onProbability(0);
      const message = error instanceof Error ? error.message : "알 수 없는 오류";
      this.callbacks.onState("error", message);
      this.callbacks.onError(message);
    }
    await this.release(run);
  }

  async start(
    input: VadInput,
    redemptionMs = VAD_TUNING.redemptionMs,
    minSpeechMs = VAD_TUNING.minSpeechMs,
    threshold: VadThreshold = { positive: VAD_TUNING.positiveSpeechThreshold, negative: VAD_TUNING.negativeSpeechThreshold },
  ): Promise<void> {
    if (this.disposed || this.run) return;
    if (!Number.isFinite(redemptionMs) || redemptionMs < 0 || redemptionMs > MAX_UTTERANCE_MS) {
      throw new Error("VAD 말끝 대기는 0~15,000ms 범위여야 합니다.");
    }
    const frameMs = VAD_FRAME_SAMPLES / VAD_SAMPLE_RATE * 1000;
    if (!Number.isFinite(minSpeechMs) || minSpeechMs < frameMs || minSpeechMs > MAX_UTTERANCE_MS) {
      throw new Error(`VAD 최소 발화는 ${frameMs}~15,000ms 범위여야 합니다.`);
    }
    const { positive, negative } = threshold;
    // 종료 임계값이 시작 임계값보다 높으면 말 시작과 동시에 종료로 판정된다.
    if (!(Number.isFinite(positive) && Number.isFinite(negative) && 0 < negative && negative <= positive && positive < 1)) {
      throw new Error("VAD 임계값은 0 < 종료 ≤ 시작 < 1 범위여야 합니다.");
    }
    // vad-web과 같이 말끝 대기는 프레임 내림, 미리 시작 기준은 프레임 올림. 기준이 말끝 대기 이상이면 지점을 만들지 않는다.
    const pauseFrames = Math.ceil(EARLY_STT_PAUSE_MS / frameMs);
    // vad-web은 말하지 않는 동안 시작 전 여유 구간을 프레임 내림으로 유지한다.
    const padFrames = Math.floor(VAD_TUNING.preSpeechPadMs / frameMs);
    const drafting = !!this.callbacks.onSpeechDraft;
    const run: VadRun = {
      engine: null, acceptingEvents: false, discardPending: false, speaking: false, accepted: false, confirmed: false, speechSamples: 0, frameSamples: 0,
      threshold,
      probe: this.callbacks.onEarlySttProbe || drafting
        ? new PauseProbe(pauseFrames < Math.floor(redemptionMs / frameMs) ? pauseFrames : 0, EARLY_STT_MAX_DRAFTS)
        : null,
      frames: drafting ? [] : null,
    };
    this.run = run;
    this.callbacks.onState("loading", "모델·오디오 처리기를 준비 중입니다. 로딩 중에도 종료할 수 있습니다.");

    const options = createVadOptions(input, {
      onSpeechStart: () => {
        if (!this.isAccepting(run) || run.speaking) return;
        run.speaking = true;
        run.accepted = this.callbacks.canStartSpeech?.() ?? true;
        run.confirmed = false;
        run.speechSamples = VAD_TUNING.preSpeechPadMs * VAD_SAMPLE_RATE / 1000 + run.frameSamples;
        run.probe?.reset();
        this.callbacks.onState("speaking", "말 시작 감지. 아직 유효한 발화로 확정된 것은 아닙니다.");
        if (this.isAccepting(run)) this.callbacks.onSpeechStart();
      },
      onSpeechRealStart: () => {
        if (!this.isAccepting(run) || !run.speaking || !run.accepted || run.confirmed) return;
        run.confirmed = true;
        this.callbacks.onState("speaking", "최소 발화 조건 충족. 음성 입력을 시작합니다.");
        if (this.isAccepting(run)) this.callbacks.onSpeechRealStart();
      },
      onSpeechEnd: (segment) => {
        if (run.frames) run.frames.length = 0; // vad-web도 발화 버퍼를 비운다.
        if (!this.isAccepting(run)) return;
        const confirmed = run.confirmed;
        run.speaking = false;
        run.confirmed = false;
        run.speechSamples = 0;
        this.callbacks.onState("listening", "발화 수집 완료. 다음 말을 기다립니다.");
        if (!this.isAccepting(run) || !confirmed || segment.audio.length === 0) return;
        this.callbacks.onSpeechEnd(segment);
        if (run.probe && this.isAccepting(run)) this.callbacks.onEarlySttProbe?.(run.probe.summary());
      },
      onVADMisfire: () => {
        if (run.frames) run.frames.length = 0;
        if (!this.isAccepting(run)) return;
        run.speaking = false;
        run.confirmed = false;
        run.speechSamples = 0;
        this.callbacks.onState("listening", "짧은 감지를 오탐으로 처리했습니다. 발화 결과는 만들지 않습니다.");
        this.callbacks.onVADMisfire();
      },
    });
    options.onFrameProcessed = (probabilities, frame) => {
      if (!this.isCurrent(run) || !run.acceptingEvents) return;
      // 이전 프레임이 끝나면 엔진이 버퍼·모델 상태를 초기화하므로 다음 프레임부터 받는다.
      run.discardPending = false;
      run.frameSamples = frame.length;
      if (run.frames) {
        // vad-web은 이 콜백 직후 프레임을 버퍼에 넣고, 말하지 않는 동안에는 프레임 처리 끝에 여유 구간만 남긴다.
        // 이 시점의 버퍼는 이전 프레임 처리가 끝난 상태이므로 먼저 같은 길이로 자른 뒤 넣는다.
        if (!run.speaking && run.frames.length > padFrames) run.frames.splice(0, run.frames.length - padFrames);
        run.frames.push(frame);
      }
      this.callbacks.onProbability(probabilities.isSpeech);
      if (run.speaking) {
        // vad-web은 이 콜백을 같은 프레임의 발화 이벤트보다 먼저 부른다. 확정 프레임은 음성이므로 침묵 계산에 영향이 없다.
        const pause = run.probe?.frame(probabilities.isSpeech, run.threshold, run.confirmed) ?? null;
        if (pause === "draft" && run.frames && run.accepted) this.callbacks.onSpeechDraft?.(concatFrames(run.frames));
        else if (pause === "resume" && run.frames && run.accepted) this.callbacks.onSpeechResume?.();
        if (!this.isCurrent(run) || !run.acceptingEvents) return;
        run.speechSamples += frame.length;
        if (run.speechSamples >= VAD_SAMPLE_RATE * MAX_UTTERANCE_MS / 1000) {
          if (run.frames) run.frames.length = 0; // 엔진 초기화로 vad-web 버퍼도 비워진다.
          run.discardPending = true;
          run.speaking = false;
          run.confirmed = false;
          run.speechSamples = 0;
          run.engine?.reset();
          this.callbacks.onSpeechDiscarded?.();
          if (!this.isCurrent(run) || !run.acceptingEvents) return;
          this.callbacks.onProbability(0);
          const message = "15초 상한 발화를 폐기했습니다. 마이크 입력을 유지하고 다음 말을 기다립니다.";
          this.callbacks.onState("listening", message);
          this.callbacks.onLog(message);
        }
      }
    };

    options.redemptionMs = redemptionMs;
    options.minSpeechMs = minSpeechMs;
    options.positiveSpeechThreshold = positive;
    options.negativeSpeechThreshold = negative;
    try {
      run.engine = await this.factory(options, (error) => void this.fail(run, error));
      if (!this.isCurrent(run)) {
        await this.release(run);
        return;
      }
      run.acceptingEvents = true;
      await run.engine.start();
      if (!this.isCurrent(run)) {
        await this.release(run);
        return;
      }
      if (!run.speaking) this.callbacks.onState("listening", "감지 준비 완료. 말한 뒤 잠시 기다리면 발화 결과가 표시됩니다.");
    } catch (error) {
      await this.fail(run, error);
    }
  }

  async stop(): Promise<void> {
    const run = this.run;
    this.run = null;
    if (!run) return;
    if (!this.disposed) {
      this.callbacks.onProbability(0);
      this.callbacks.onState("idle", "감지를 중단했습니다. 진행 중이던 발화는 버립니다.");
    }
    // 아직 모델 로딩 중이면 start()가 나중에 받은 인스턴스를 정리
    await this.release(run);
  }

  async dispose(): Promise<void> {
    this.disposed = true;
    await this.stop();
  }
}
