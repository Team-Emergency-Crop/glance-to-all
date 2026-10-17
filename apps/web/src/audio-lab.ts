import "./style.css";
import "./audio-lab.css";
import { MicrophoneSession } from "./vad/microphone";
import type { MicrophoneState } from "./vad/microphone";

const element = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
const startButton = element<HTMLButtonElement>("mic-start");
const stopButton = element<HTMLButtonElement>("mic-stop");
const levelMeter = element<HTMLMeterElement>("mic-level");
const logLines: string[] = [];
const stateLabels: Record<MicrophoneState, string> = {
  idle: "미연결", starting: "권한 확인·연결 중", running: "입력 중", stopping: "정리 중", error: "시작 실패",
};

const microphone = new MicrophoneSession({
  onChange(state, message, info) {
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
  onLog(message) {
    logLines.push(`${new Date().toLocaleTimeString("ko-KR")} · ${message}`);
    if (logLines.length > 30) logLines.shift();
    element("audio-events").textContent = logLines.join("\n");
  },
});

const listeners = new AbortController();
const options = { signal: listeners.signal };
startButton.addEventListener("click", () => {
  if (document.visibilityState === "visible") void microphone.start();
}, options);
stopButton.addEventListener("click", () => void microphone.stop(), options);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") void microphone.stop("탭이 숨겨져 마이크 입력을 종료했습니다. 돌아온 뒤 직접 다시 시작하세요.");
}, options);
window.addEventListener("pagehide", () => void microphone.stop("페이지를 벗어나 마이크 입력을 종료했습니다."), options);
startButton.disabled = false;

if (import.meta.hot) {
  import.meta.hot.dispose(() => {
    listeners.abort();
    void microphone.dispose();
  });
}
