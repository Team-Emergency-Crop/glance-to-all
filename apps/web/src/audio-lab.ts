import "./style.css";
import "./audio-lab.css";
import { MicrophoneSession } from "./vad/microphone";
import type { MicrophoneState } from "./vad/microphone";
import { VadSession } from "./vad/vad";
import type { VadState } from "./vad/vad";

const element = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
const startButton = element<HTMLButtonElement>("mic-start");
const stopButton = element<HTMLButtonElement>("mic-stop");
const levelMeter = element<HTMLMeterElement>("mic-level");
const probabilityMeter = element<HTMLMeterElement>("vad-probability");
const logLines: string[] = [];
let generation = 0;
let segmentCount = 0;
let misfireCount = 0;
let disposed = false;
const stateLabels: Record<MicrophoneState, string> = {
  idle: "미연결", starting: "권한 확인·연결 중", running: "입력 중", stopping: "정리 중", error: "시작 실패",
};

function log(message: string) {
  logLines.push(`${new Date().toLocaleTimeString("ko-KR")} · ${message}`);
  if (logLines.length > 30) logLines.shift();
  element("audio-events").textContent = logLines.join("\n");
}

const vadLabels: Record<VadState, string> = {
  idle: "미연결", loading: "모델 로딩 중", listening: "말 대기", speaking: "말 감지 중", error: "감지 실패",
};

const vad = new VadSession({
  onState(state, message) {
    element("vad-status").textContent = vadLabels[state];
    element("vad-message").textContent = message;
    log(`VAD · ${vadLabels[state]} · ${message}`);
  },
  onProbability(probability) {
    probabilityMeter.value = probability;
    element("vad-score").textContent = probability.toFixed(2);
  },
  onSpeechStart() {
    log("발화 시작 감지");
  },
  onSpeechEnd(segment) {
    segmentCount++;
    element("segment-count").textContent = String(segmentCount);
    element("segment-samples").textContent = segment.audio.length.toLocaleString("ko-KR");
    element("segment-duration").textContent = `${(segment.durationMs / 1000).toFixed(2)}초`;
    log(`발화 완료 #${segmentCount} · ${segment.audio.length} samples · ${segment.sampleRate} Hz · ${segment.durationMs.toFixed(0)} ms`);
  },
  onVADMisfire() {
    misfireCount++;
    element("misfire-count").textContent = String(misfireCount);
    log("오탐 · 유효한 발화로 제출하지 않음");
  },
  onError(message) {
    // 추론 오류·길이 초과에서도 마이크가 계속 켜져 있지 않도록 정리
    log(`VAD 오류 · ${message}`);
    void microphone.stop("VAD를 계속 실행할 수 없어 마이크 입력을 종료했습니다.");
  },
  onLog: log,
});

const microphone = new MicrophoneSession({
  onChange(state, message, info) {
    if (state === "stopping" || state === "idle" || state === "error") {
      generation++;
      void vad.stop();
    }
    element("mic-status").textContent = stateLabels[state];
    element("mic-message").textContent = message;
    startButton.disabled = state !== "idle" && state !== "error";
    stopButton.disabled = state !== "starting" && state !== "running";
    element("mic-device").textContent = info?.label ?? "확인 전";
    element("mic-sample-rate").textContent = info ? (info.sampleRate === undefined ? "미확인" : `${info.sampleRate} Hz`) : "확인 전";
    element("mic-channel-count").textContent = info ? (info.channelCount === undefined ? "미확인" : `${info.channelCount}`) : "확인 전";
    element("context-sample-rate").textContent = info ? `${info.contextSampleRate} Hz` : "확인 전";
  },
  onLevel(level) {
    levelMeter.value = level;
  },
  onLog: log,
});

async function start() {
  const currentGeneration = ++generation;
  segmentCount = 0;
  misfireCount = 0;
  element("segment-count").textContent = "0";
  element("misfire-count").textContent = "0";
  element("segment-samples").textContent = "수집 전";
  element("segment-duration").textContent = "수집 전";

  // 입력이 준비된 뒤 같은 stream/context를 VAD에 전달
  await microphone.start();
  if (disposed || currentGeneration !== generation) return;
  const input = microphone.getInput();
  if (input) await vad.start(input);
}

function stop(message?: string) {
  generation++;
  // 콜백 무효화와 마이크 해제는 즉시 시작. 모델 로딩 완료를 기다리지 않음
  void vad.stop();
  void microphone.stop(message);
}

const listeners = new AbortController();
const options = { signal: listeners.signal };
startButton.addEventListener("click", () => {
  if (document.visibilityState === "visible") void start();
}, options);
stopButton.addEventListener("click", () => stop(), options);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") stop("탭이 숨겨져 마이크 입력을 종료했습니다. 돌아온 뒤 직접 다시 시작하세요.");
}, options);
window.addEventListener("pagehide", () => stop("페이지를 벗어나 마이크 입력을 종료했습니다."), options);
startButton.disabled = false;

if (import.meta.hot) {
  import.meta.hot.dispose(() => {
    disposed = true;
    generation++;
    listeners.abort();
    void vad.dispose();
    void microphone.dispose();
  });
}
