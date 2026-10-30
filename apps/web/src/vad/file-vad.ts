import { FrameProcessor } from "@ricky0123/vad-web/dist/frame-processor.js";
import { Message } from "@ricky0123/vad-web/dist/messages.js";
import type { FrameProcessorEvent } from "@ricky0123/vad-web/dist/frame-processor.js";
import type { Model } from "@ricky0123/vad-web/dist/models/common.js";
import { MAX_UTTERANCE_MS, VAD_FRAME_SAMPLES, VAD_MODEL, VAD_SAMPLE_RATE, VAD_TUNING } from "./settings.ts";

export interface FileVadSegment {
  startMs: number;
  endMs: number;
  detectedAtMs: number;
  endReason: "silence" | "file_end" | "max_duration";
  audio: Float32Array;
}

export interface FileVadResult {
  segments: FileVadSegment[];
  discardedSegments: FileVadSegment[];
  events: { type: "speech_start" | "misfire" | "max_duration"; atMs: number; endReason?: "file_end" }[];
  speechStarts: number;
  misfires: number;
  analyzedUntilMs: number;
  limitDiscards: number;
}

async function loadModel(signal: AbortSignal): Promise<Model> {
  // 0.0.31의 NonRealTimeVAD는 legacy 모델에 고정되어 있어 V5 모델을 직접 사용한다.
  const [{ Silero }, ort] = await Promise.all([
    import("@ricky0123/vad-web/dist/models/silero.js"), import("onnxruntime-web/wasm"),
  ]);
  signal.throwIfAborted();
  ort.env.wasm.wasmPaths = new URL("/vad/", location.href).href;
  ort.env.wasm.numThreads = 1;
  return Silero.new(ort, async () => {
    const response = await fetch(`/vad/silero_vad_${VAD_MODEL}.onnx`, { signal });
    if (!response.ok) throw new Error("VAD 모델을 불러오지 못했습니다.");
    return response.arrayBuffer();
  });
}

export async function analyzeVadSamples(
  audio: Float32Array,
  signal: AbortSignal,
  onProgress: (fraction: number) => void = () => {},
  createModel: (signal: AbortSignal) => Promise<Model> = loadModel,
): Promise<FileVadResult> {
  if (!audio.length || audio.length > VAD_SAMPLE_RATE * 180 || audio.some(value => !Number.isFinite(value))) {
    throw new Error("유효한 3분 이하의 16kHz mono 음성을 사용하세요.");
  }
  signal.throwIfAborted();
  const model = await createModel(signal);
  const result: FileVadResult = { segments: [], discardedSegments: [], events: [], speechStarts: 0, misfires: 0, analyzedUntilMs: 0, limitDiscards: 0 };
  let frameEnd = 0;
  let bufferStart = 0;
  let speechStart = 0;
  const padSamples = Math.floor(VAD_TUNING.preSpeechPadMs * VAD_SAMPLE_RATE / (1000 * VAD_FRAME_SAMPLES)) * VAD_FRAME_SAMPLES;
  let detectedAtMs = 0;
  let speaking = false;
  let speechSamples = 0;
  let discardPending = false;
  let endReason: FileVadSegment["endReason"] = "silence";
  const handleEvent = (event: FrameProcessorEvent) => {
    if (discardPending) return;
    if (event.msg === Message.FrameProcessed && speaking) {
      // VadSession과 같은 처리 프레임 기준의 15초 상한을 적용한다.
      speechSamples += event.frame.length;
      if (speechSamples >= VAD_SAMPLE_RATE * MAX_UTTERANCE_MS / 1000) {
        discardPending = true;
        result.limitDiscards++;
        result.events.push({ type: "max_duration", atMs: Math.min(frameEnd, audio.length) * 1000 / VAD_SAMPLE_RATE });
      }
    } else if (event.msg === Message.SpeechStart) {
      speaking = true;
      speechStart = Math.max(bufferStart, frameEnd - padSamples - VAD_FRAME_SAMPLES);
      speechSamples = VAD_TUNING.preSpeechPadMs * VAD_SAMPLE_RATE / 1000 + VAD_FRAME_SAMPLES;
      detectedAtMs = Math.min(frameEnd, audio.length) * 1000 / VAD_SAMPLE_RATE;
      result.speechStarts++;
      result.events.push({ type: "speech_start", atMs: detectedAtMs });
    } else if (event.msg === Message.VADMisfire) {
      speaking = false;
      bufferStart = frameEnd;
      result.misfires++;
      result.events.push({
        type: "misfire", atMs: Math.min(frameEnd, audio.length) * 1000 / VAD_SAMPLE_RATE,
        ...(endReason === "file_end" ? { endReason } : {}),
      });
    } else if (event.msg === Message.SpeechEnd) {
      speaking = false;
      bufferStart = frameEnd;
      const start = Math.max(0, frameEnd - event.audio.length);
      const end = Math.min(frameEnd, audio.length);
      if (end > start) result.segments.push({
        startMs: start * 1000 / VAD_SAMPLE_RATE, endMs: end * 1000 / VAD_SAMPLE_RATE,
        detectedAtMs, endReason, audio: audio.slice(start, end),
      });
    }
  };
  const processor = new FrameProcessor(model.process, model.reset_state, {
    ...VAD_TUNING, submitUserSpeechOnPause: false,
  }, VAD_FRAME_SAMPLES * 1000 / VAD_SAMPLE_RATE);
  try {
    signal.throwIfAborted();
    processor.resume();
    for (let start = 0; start < audio.length; start += VAD_FRAME_SAMPLES) {
      signal.throwIfAborted();
      const frame = new Float32Array(VAD_FRAME_SAMPLES);
      frame.set(audio.subarray(start, start + VAD_FRAME_SAMPLES));
      frameEnd = start + VAD_FRAME_SAMPLES;
      await processor.process(frame, handleEvent);
      signal.throwIfAborted();
      result.analyzedUntilMs = Math.min(frameEnd, audio.length) * 1000 / VAD_SAMPLE_RATE;
      if (discardPending) {
        const end = Math.min(frameEnd, audio.length);
        result.discardedSegments.push({
          startMs: speechStart * 1000 / VAD_SAMPLE_RATE, endMs: end * 1000 / VAD_SAMPLE_RATE,
          detectedAtMs, endReason: "max_duration", audio: audio.slice(speechStart, end),
        });
        // 같은 프레임의 후속 이벤트까지 폐기한 뒤 다음 프레임부터 새로 분석한다.
        processor.reset();
        bufferStart = frameEnd;
        speaking = false;
        speechSamples = 0;
        discardPending = false;
      }
      if (start % (VAD_FRAME_SAMPLES * 32) === 0) {
        onProgress(Math.min(frameEnd / audio.length, 1));
        await new Promise(resolve => setTimeout(resolve, 0));
      }
    }
    signal.throwIfAborted();
    // EOF의 강제 종료는 실시간의 정상 완료가 아니므로 별도로 표시한다.
    endReason = "file_end";
    processor.endSegment(handleEvent);
    onProgress(result.analyzedUntilMs / (audio.length * 1000 / VAD_SAMPLE_RATE));
    return result;
  } finally {
    processor.reset();
    await model.release();
  }
}

export async function decodeVadFile(file: File) {
  if (!/\.(wav|m4a)$/i.test(file.name) || !file.size || file.size > 10 * 1024 * 1024) {
    throw new Error("비어 있지 않은 10 MiB 이하 WAV 또는 M4A 파일을 선택하세요.");
  }
  const bytes = await file.arrayBuffer();
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  const sha256 = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
  let decoded: AudioBuffer;
  try {
    decoded = await new OfflineAudioContext(1, 1, VAD_SAMPLE_RATE).decodeAudioData(bytes);
  } catch {
    throw new Error("이 브라우저에서 파일을 디코딩하지 못했습니다. 지원되는 WAV 또는 M4A를 선택하세요.");
  }
  if (!decoded.length || decoded.duration > 180) throw new Error("3분 이하의 음성 파일을 선택하세요.");
  const audio = new Float32Array(decoded.length);
  for (let channel = 0; channel < decoded.numberOfChannels; channel++) {
    const samples = decoded.getChannelData(channel);
    for (let index = 0; index < audio.length; index++) audio[index] += samples[index] / decoded.numberOfChannels;
  }
  return { audio, sha256 };
}
