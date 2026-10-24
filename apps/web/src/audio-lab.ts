import "./style.css";
import "./audio-lab.css";
import { MicrophoneSession } from "./vad/microphone";
import type { MicrophoneState } from "./vad/microphone";
import { VadSession } from "./vad/vad";
import type { SpeechSegment, VadState } from "./vad/vad";
import { encodeMonoWav, float32ToPcm16 } from "./vad/wav";
import { PlaybackQueue } from "./playback/queue";
import type { PlaybackState } from "./playback/queue";

const element = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
const startButton = element<HTMLButtonElement>("mic-start");
const stopButton = element<HTMLButtonElement>("mic-stop");
const levelMeter = element<HTMLMeterElement>("mic-level");
const probabilityMeter = element<HTMLMeterElement>("vad-probability");
const previewPlayer = element<HTMLAudioElement>("recording-preview");
const previewDownload = element<HTMLAnchorElement>("recording-download");
const previewClear = element<HTMLButtonElement>("recording-clear");
let previewUrl: string | null = null;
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

const playbackFiles = element<HTMLInputElement>("playback-files");
const playbackStart = element<HTMLButtonElement>("playback-start");
const playbackStop = element<HTMLButtonElement>("playback-stop");
const playbackLabels: Record<PlaybackState, string> = {
  idle: "대기", starting: "재생 준비 중", playing: "재생 중", error: "재생 실패",
};
const playback = new PlaybackQueue({
  onChange(snapshot) {
    element("playback-status").textContent = playbackLabels[snapshot.state];
    element("playback-current").textContent = snapshot.current?.label ?? "없음";
    element("playback-pending").textContent = String(snapshot.pending.length);
    element("playback-completed").textContent = String(snapshot.completedCount);
    playbackStart.disabled = !!snapshot.current || !snapshot.pending.length;
    playbackStop.disabled = !snapshot.current && !snapshot.pending.length;
    element<HTMLOListElement>("playback-list").replaceChildren(...snapshot.pending.map((item) => {
      const entry = document.createElement("li");
      entry.textContent = item.label;
      return entry;
    }));
    element("playback-message").textContent = snapshot.error
      ?? (snapshot.current ? `${snapshot.current.label} · ${playbackLabels[snapshot.state]}`
        : snapshot.pending.length ? "순서대로 재생을 눌러 시작하세요."
        : snapshot.completedCount ? "담은 음성을 모두 재생했습니다."
        : "WAV 파일을 선택하면 재생할 목록이 나타납니다.");
  },
  onEvent(type, item) {
    const labels = { started: "시작", ended: "정상 완료", stopped: "중단·큐 비우기", error: "실패" };
    log(`구절 재생 ${labels[type]}${item ? ` · ${item.label}` : ""}`);
  },
});

function clearPreview() {
  previewPlayer.pause();
  previewPlayer.removeAttribute("src");
  previewPlayer.load();
  previewPlayer.hidden = true;
  previewDownload.removeAttribute("href");
  previewDownload.hidden = true;
  previewClear.disabled = true;
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = null;
  element("recording-message").textContent = "발화가 완료되면 여기서 다시 들을 수 있습니다.";
}

function showPreview(segment: SpeechSegment) {
  clearPreview();
  try {
    const pcm = float32ToPcm16(segment.audio);
    const wav = encodeMonoWav(pcm, segment.sampleRate);
    previewUrl = URL.createObjectURL(new Blob([wav], { type: "audio/wav" }));
    previewPlayer.src = previewUrl;
    previewPlayer.hidden = false;
    previewDownload.href = previewUrl;
    previewDownload.download = `glance-utterance-${segmentCount}.wav`;
    previewDownload.hidden = false;
    previewClear.disabled = false;
    const seconds = (segment.audio.length / segment.sampleRate).toFixed(2);
    element("recording-message").textContent = `발화 #${segmentCount} · ${seconds}초 · 다시 듣기로 첫 음절과 말끝을 확인하세요.`;
    log(`WAV 준비 · ${segment.sampleRate} Hz · mono PCM16 · ${wav.byteLength.toLocaleString("ko-KR")} bytes`);
  } catch (error) {
    clearPreview();
    const message = `WAV 생성 실패: ${error instanceof Error ? error.message : "알 수 없는 오류"}`;
    element("recording-message").textContent = message;
    log(message);
  }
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
    previewPlayer.pause();
    playback.stop();
    log("발화 시작 감지");
  },
  onSpeechEnd(segment) {
    segmentCount++;
    element("segment-count").textContent = String(segmentCount);
    element("segment-samples").textContent = segment.audio.length.toLocaleString("ko-KR");
    element("segment-duration").textContent = `${(segment.durationMs / 1000).toFixed(2)}초`;
    log(`발화 완료 #${segmentCount} · ${segment.audio.length} samples · ${segment.sampleRate} Hz · ${segment.durationMs.toFixed(0)} ms`);
    showPreview(segment);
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
  clearPreview();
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
playbackFiles.addEventListener("change", () => {
  const files = Array.from(playbackFiles.files ?? []);
  playbackFiles.value = ""; // 같은 파일도 다시 선택할 수 있게 한다.
  if (!files.length) return;
  playback.stop();
  files.sort((left, right) => left.name.localeCompare(right.name, "ko-KR", { numeric: true }));
  try {
    playback.enqueue(files.map((file) => ({ id: crypto.randomUUID(), label: file.name, audio: file })));
    log(`구절 WAV ${files.length}개 담기 · 파일명 순서`);
  } catch (error) {
    const message = error instanceof Error ? error.message : "음성 파일을 담지 못했습니다.";
    element("playback-message").textContent = message;
    log(`구절 WAV 담기 실패 · ${message}`);
  }
}, options);
playbackStart.addEventListener("click", () => {
  if (document.visibilityState !== "visible") return;
  previewPlayer.pause();
  playback.play();
}, options);
playbackStop.addEventListener("click", () => playback.stop(), options);
previewPlayer.addEventListener("play", () => {
  if (!previewUrl || previewPlayer.paused || document.visibilityState !== "visible") {
    previewPlayer.pause();
    return;
  }
  // 자기 녹음 확인용 정책. 실제 답변 재생의 끼어들기 정책과는 별개입니다.
  playback.stop();
  stop("자기 녹음을 다시 듣기 위해 마이크 입력을 종료했습니다.");
  log("녹음 다시 듣기 시작");
}, options);
previewPlayer.addEventListener("ended", () => log("녹음 다시 듣기 완료"), options);
previewPlayer.addEventListener("error", () => {
  if (!previewUrl || !previewPlayer.error) return;
  element("recording-message").textContent = "녹음을 재생하지 못했습니다. WAV를 내려받아 확인하거나 다시 녹음하세요.";
  log("녹음 다시 듣기 실패");
}, options);
previewClear.addEventListener("click", () => {
  clearPreview();
  log("마지막 녹음 삭제");
}, options);
startButton.addEventListener("click", () => {
  if (document.visibilityState === "visible") void start();
}, options);
stopButton.addEventListener("click", () => stop(), options);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") {
    playback.stop();
    previewPlayer.pause();
    stop("탭이 숨겨져 마이크 입력을 종료했습니다. 돌아온 뒤 직접 다시 시작하세요.");
  }
}, options);
window.addEventListener("pagehide", () => {
  playback.stop();
  clearPreview();
  stop("페이지를 벗어나 마이크 입력을 종료했습니다.");
}, options);
startButton.disabled = false;

if (import.meta.hot) {
  import.meta.hot.dispose(() => {
    disposed = true;
    generation++;
    listeners.abort();
    playback.dispose();
    clearPreview();
    void vad.dispose();
    void microphone.dispose();
  });
}
