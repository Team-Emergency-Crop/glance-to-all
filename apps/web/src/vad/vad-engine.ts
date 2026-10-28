import type { MicVAD, RealTimeVADOptions } from "@ricky0123/vad-web";

export interface VadEngine {
  start(): Promise<void>;
  reset(): void;
  dispose(): Promise<void>;
}

export type VadEngineFactory = (
  options: Partial<RealTimeVADOptions>,
  onError: (error: unknown) => void,
) => Promise<VadEngine>;

// 0.0.31의 destroy()는 시작 전·시작 실패 시 정리할 수 없어 이 경로만 별도 처리
// 의존성 버전 변경 시 start/destroy와 내부 frameProcessor.reset 구현을 함께 확인
interface MicVadResources {
  model: { release(): Promise<void> };
  frameProcessor: { reset(): void };
  _mediaStreamAudioSourceNode: MediaStreamAudioSourceNode | null;
  _vadNode: AudioWorkletNode | ScriptProcessorNode | null;
}

export const createVadEngine: VadEngineFactory = async (options, onError) => {
  // 시작 버튼을 누르기 전에는 추론 라이브러리를 로드하지 않음
  const { MicVAD } = await import("@ricky0123/vad-web");
  const vad: MicVAD = await MicVAD.new({
    ...options,
    // Vite가 public의 .mjs에 ?import를 붙이지 않도록 절대 URL 사용
    onnxWASMBasePath: new URL(options.onnxWASMBasePath ?? "/vad/", location.href).href,
    startOnLoad: false,
    processorType: "AudioWorklet",
    ortConfig: (ort) => {
      // localhost에서도 별도 cross-origin isolation 설정 없이 실행
      ort.env.wasm.numThreads = 1;
    },
  });
  const resources = vad as unknown as MicVadResources;

  let disposed = false;
  let initialized = false;
  let starting: Promise<void> | null = null;
  let disposal: Promise<void> | null = null;
  let processing = Promise.resolve();
  let queuedFrames = 0;
  let failed = false;
  let resetPending = false;
  const processFrame = vad.processFrame;

  // 모델이 이전 프레임의 상태를 사용하므로 추론을 직렬화
  // 처리 속도가 입력을 따라가지 못하면 무한 적재 대신 실험 중단
  vad.processFrame = (frame) => {
    if (disposed || failed) return Promise.resolve();
    if (queuedFrames >= 8) {
      failed = true;
      onError(new Error("음성 처리 속도가 입력을 따라가지 못했습니다. 다른 작업을 줄인 뒤 다시 시작하세요."));
      return Promise.resolve();
    }
    const samples = frame.slice();
    queuedFrames++;
    processing = processing.then(async () => {
      try {
        if (!disposed && !failed) {
          await processFrame(samples);
          // 같은 프레임의 후속 이벤트·버퍼 갱신이 끝난 뒤 초기화한다.
          if (resetPending && !disposed && !failed) {
            resources.frameProcessor.reset();
            resetPending = false;
          }
        }
      } catch (error) {
        if (!disposed && !failed) {
          failed = true;
          onError(error);
        }
      } finally {
        queuedFrames--;
      }
    });
    return processing;
  };

  return {
    reset() {
      if (!disposed && !failed) resetPending = true;
    },
    start() {
      if (disposed) return Promise.reject(new Error("종료된 VAD는 다시 시작할 수 없습니다."));
      starting ??= (async () => {
        await vad.start();
        initialized = true;
      })();
      return starting;
    },
    dispose() {
      if (disposal) return disposal;
      disposed = true;
      disposal = (async () => {
        // 초기화·추론과 모델 해제가 겹치지 않도록 순서 보장
        await starting?.catch(() => {});
        await processing;
        try {
          if (initialized) await vad.destroy();
          else await resources.model.release();
        } finally {
          resources._mediaStreamAudioSourceNode?.disconnect();
          const node = resources._vadNode;
          node?.disconnect();
          if (node && "port" in node) {
            node.port.onmessage = null;
            node.port.close();
          }
        }
      })();
      return disposal;
    },
  };
};
