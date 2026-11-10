import "./style.css";
import "./capture-lab.css";
import "./s1-lab.css";
import { centerRoi, computeFrameMetrics } from "./capture/frame-metrics";
import { setupFrameTimingPanel } from "./capture/frame-timing-panel";
import { FrameUploader, type UploadResult } from "./capture/frame-uploader";
import { DEG_TO_RAD, MotionGate, rotationMagnitude } from "./capture/motion";
import { pickBestIndex, stillFrameScore } from "./capture/still-capture";
import { PlaybackQueue } from "./playback/queue";
import { AudioReceiver } from "./playback/receiver";
import { CoreAudioSocket } from "./playback/core-socket";
import { MicrophoneSession } from "./vad/microphone";
import { VadSession } from "./vad/vad";
import { VisitSession } from "./visit-session";
import { setupTimingPanel } from "./playback/timing-panel";

// 정지 캡처 설정입니다. s1-lab.ts와 같은 값입니다.
const ROI_FRACTION = 0.5;
const METRICS_MAX_WIDTH = 160;
const BURST_COUNT = 3;
const BURST_INTERVAL_MS = 200;
const SEND_WIDTH = 960;
const SEND_QUALITY = 0.7;
const MOTION_NOTICE_MS = 2000;

type WakeLockHandle = { release(): Promise<void> };
type WakeLockApi = { request(type: "screen"): Promise<WakeLockHandle> };
type MotionPermission = { requestPermission?: () => Promise<"granted" | "denied"> };
type BurstFrame = { canvas: HTMLCanvasElement; score: number };

const element = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
const video = element<HTMLVideoElement>("preview");
const retryButton = element<HTMLButtonElement>("input-retry");
const audioResumeButton = element<HTMLButtonElement>("audio-resume");
const startButton = element<HTMLButtonElement>("start");
const stopButton = element<HTMLButtonElement>("stop");
const manualButton = element<HTMLButtonElement>("manual-send");
const renderTimings = setupTimingPanel(element("events-heading").parentElement!);
const recordFrameTiming = setupFrameTimingPanel(element("events-heading").parentElement!);

const setText = (id: string, text: string) => {
  element(id).textContent = text;
};
const errorText = (error: unknown) => (error instanceof Error ? `${error.name}: ${error.message}` : String(error));
const sleep = (ms: number) => new Promise<void>((resolve) => window.setTimeout(resolve, ms));

const logLines: string[] = [];
function log(message: string) {
  logLines.push(`${new Date().toLocaleTimeString("ko-KR")} · ${message}`);
  if (logLines.length > 30) logLines.shift();
  setText("events", logLines.join("\n"));
}

// ---------------------------------------------------------------- Core 연결 (기존 playback 코드를 읽기 전용으로 사용)
// receiver는 큐보다 나중에 만들어지므로 먼저 선언합니다. 재생 상태·이벤트를 receiver에 전달해야 playback_end가 나갑니다.
let receiver: AudioReceiver | null = null;
const playback = new PlaybackQueue({
  onChange(snapshot) {
    receiver?.observePlaybackState(snapshot);
    audioResumeButton.hidden = snapshot.state !== "blocked";
    audioResumeButton.disabled = snapshot.state !== "blocked";
    setText("audio-message", snapshot.error ?? (snapshot.state === "playing" ? "음성 재생 중" : ""));
  },
  onEvent(type, item, at) {
    receiver?.observePlaybackEvent(type, item, at);
    const labels = { started: "시작", ended: "완료", stopped: "중단", error: "오류" };
    log(`음성 재생 ${labels[type]}${item ? ` · ${item.label}` : ""}`);
  },
});
receiver = new AudioReceiver(playback, {
  onChange(snapshot) {
    core.observeReceiverState(snapshot);
  },
});
const uploader = new FrameUploader({ log });

const coreLabels = { idle: "미연결", connecting: "연결 중", ready: "연결됨", error: "연결 오류" };
const core = new CoreAudioSocket(receiver, {
  onTimings: renderTimings,
  onLog: log,
  onState(state, message) {
    setText("core-state", coreLabels[state]);
    setText("core-message", message);
    syncSession();
    visit.observeCoreState(state, message);
    log(`Core · ${coreLabels[state]} · ${message}`);
  },
  onTranscript() {},
  onError(message) {
    setText("core-message", message);
    log(`Core 오류 · ${message}`);
  },
});

// ---------------------------------------------------------------- 마이크·VAD (audio-lab.ts와 같은 구성)
// 이 페이지에서 첫 RECOGNIZED 응답을 받기 전의 발화는 Core에 보내지 않습니다. 한번 받으면 이후에는 막지 않습니다.
let firstRecognized = false;
let starting = false;
const vad = new VadSession({
  canStartSpeech: () => firstRecognized,
  onState(state, message) {
    visit.observeVadState(state, message);
    log(`VAD · ${state} · ${message}`);
  },
  onProbability() {},
  onSpeechStart() {
    log(firstRecognized ? "발화 후보 감지 · 해설 유지" : "인식 전 발화 후보 · 이 발화는 질문으로 전송하지 않음");
  },
  onSpeechRealStart() {
    if (!firstRecognized) return;
    log("최소 발화 조건 충족 · 출력 중단 후 Core 입력 시작");
    if (core.ready) core.speechStart();
    else receiver?.speechStart(crypto.randomUUID());
  },
  onSpeechEnd(segment) {
    if (!firstRecognized) return;
    core.speechEnd(segment);
  },
  onVADMisfire() {
    log("짧은 오탐 폐기 · 해설 유지 · Core 입력 없음");
  },
  onSpeechDiscarded() {
    if (firstRecognized) core.discardSpeech();
  },
  onError(message) {
    log(`VAD 오류 · ${message}`);
  },
  onLog: log,
});
const microphone = new MicrophoneSession({
  onChange(state, message) {
    visit.observeMicrophoneState(state, message);
    log(`마이크 · ${state} · ${message}`);
  },
  onLevel() {},
  onLog: log,
});
const visitLabels = {
  idle: "시작 전", starting: "준비 중", ready: "음성 입력 준비 완료", stopping: "정리 중", error: "관람 준비·연결 오류",
  "input-stopping": "관람 유지 · 입력 정리 중", "input-error": "관람 유지 · 입력 중단", recovering: "관람 유지 · 입력 복구 중",
};
const visit: VisitSession = new VisitSession(core, microphone, vad, (state, message) => {
  setText("visit-state", `${visitLabels[state]} · ${message}`);
  retryButton.hidden = !["input-stopping", "input-error", "recovering"].includes(state);
  retryButton.disabled = state !== "input-error";
  log(`관람 · ${visitLabels[state]} · ${message}`);
});

/** Core의 현재 세션 ID를 업로더에 반영합니다. 세션이 바뀌면 진행 중인 업로드가 취소되고 순번이 0으로 돌아갑니다. */
function syncSession(): string | null {
  const sessionId = core.sessionId;
  uploader.setSession(sessionId);
  setText("core-session", sessionId ?? "없음");
  setText("next-seq", sessionId === null ? "–" : String(uploader.nextSeq));
  return sessionId;
}

// ---------------------------------------------------------------- 상태
let stream: MediaStream | null = null;
let track: MediaStreamTrack | null = null;
let wakeLock: WakeLockHandle | null = null;
let displayTimer: number | null = null;
let motionNoticeTimer: number | null = null;
const gate = new MotionGate();
let previousState = gate.state;
let lastSampleTime = 0;
let bursting = false;
// 판정이 바뀔 때마다 올립니다. 버스트 도중 한 번이라도 바뀌었으면 취소합니다.
let motionEpoch = 0;
const metricsCanvas = document.createElement("canvas");
const metricsContext = metricsCanvas.getContext("2d", { willReadFrequently: true });

// ---------------------------------------------------------------- 시작·종료
/** 클릭 핸들러에서 호출합니다. 마이크(visit.start)·모션·카메라 요청을 await 없이 모두 먼저 시작한 뒤 결과를 기다립니다. */
async function start() {
  if (stream || starting || visit.active) return;
  if (!navigator.mediaDevices?.getUserMedia) {
    setText("message", "이 주소에서는 카메라를 쓸 수 없습니다. https 또는 localhost로 여세요.");
    return;
  }
  starting = true;
  startButton.disabled = true;
  let cameraRequest: Promise<MediaStream> | null = null;
  try {
    firstRecognized = false;
    playback.prepare();
    const protocol = location.protocol === "https:" ? "wss:" : "ws:";
    visit.start(`${protocol}//${location.host}/ws/session`); // 마이크 권한 요청이 여기서 동기적으로 시작됩니다.
    const permission = (globalThis as unknown as { DeviceMotionEvent?: MotionPermission }).DeviceMotionEvent?.requestPermission;
    const motionRequest = typeof permission === "function" ? permission.call(globalThis.DeviceMotionEvent) : null;
    cameraRequest = navigator.mediaDevices.getUserMedia({
      video: { facingMode: { ideal: "environment" }, width: { ideal: 1920 }, height: { ideal: 1080 }, frameRate: { ideal: 30 } },
      audio: false,
    });
    const motionDenied = motionRequest ? (await motionRequest.catch(() => "denied")) !== "granted" : false;
    stream = await cameraRequest;
    track = stream.getVideoTracks()[0];
    track.addEventListener("ended", () => void stopAll("카메라 입력이 끊겨 관람을 종료했습니다."));
    video.srcObject = stream;
    await video.play();
    gate.reset();
    previousState = gate.state;
    lastSampleTime = 0;
    motionEpoch++;
    if (!motionDenied) window.addEventListener("devicemotion", onDeviceMotion);
    displayTimer = window.setInterval(refreshLive, 100);
    stopButton.disabled = false;
    manualButton.disabled = false;
    setText(
      "message",
      motionDenied
        ? "모션 센서 권한이 거부되어 자동 캡처는 쓸 수 없습니다. 수동 전송만 가능합니다."
        : "폰을 작품 쪽으로 향하고 가만히 두면 정지 캡처 후 Core로 전송합니다.",
    );
    await acquireWakeLock();
    log(`카메라 시작 · ${trackSummary()}`);
    if (!motionDenied) {
      motionNoticeTimer = window.setTimeout(() => {
        if (stream && lastSampleTime === 0) {
          setText("message", "DeviceMotion 이벤트가 오지 않습니다. 센서가 없거나 막힌 기기에서는 수동 전송으로 확인하세요.");
        }
      }, MOTION_NOTICE_MS);
    }
  } catch (error) {
    // 모션 대기 중 카메라 요청이 늦게 성공해도 트랙이 남지 않도록 정리합니다.
    void cameraRequest?.then((late) => late.getTracks().forEach((item) => item.stop())).catch(() => undefined);
    await stopAll();
    setText("message", `시작하지 못했습니다: ${errorText(error)}`);
    log(`시작 실패: ${errorText(error)}`);
  } finally {
    starting = false;
    if (!stream) startButton.disabled = false;
  }
}

/** 관람(마이크·VAD·Core)과 카메라·센서를 함께 종료합니다. */
async function stopAll(message?: string) {
  visit.stop(message);
  await stop();
}

async function stop() {
  const wasRunning = stream !== null;
  window.removeEventListener("devicemotion", onDeviceMotion);
  if (displayTimer !== null) window.clearInterval(displayTimer);
  displayTimer = null;
  if (motionNoticeTimer !== null) window.clearTimeout(motionNoticeTimer);
  motionNoticeTimer = null;
  stream?.getTracks().forEach((item) => item.stop());
  stream = null;
  track = null;
  video.srcObject = null;
  lastSampleTime = 0;
  motionEpoch++; // 진행 중인 버스트를 취소합니다.
  const handle = wakeLock;
  wakeLock = null;
  if (handle) await handle.release().catch(() => undefined);
  startButton.disabled = false;
  stopButton.disabled = true;
  manualButton.disabled = true;
  setText("gate-state", "시작 전");
  if (wasRunning) log("카메라 종료");
}

async function acquireWakeLock() {
  const api = (navigator as unknown as { wakeLock?: WakeLockApi }).wakeLock;
  if (!api) return log("Wake Lock 미지원: 화면이 꺼질 수 있습니다.");
  wakeLock = await api.request("screen").catch((error) => {
    log(`Wake Lock 실패: ${errorText(error)}`);
    return null;
  });
}

function trackSummary() {
  const current = track?.getSettings() ?? {};
  const fps = current.frameRate === undefined ? "?" : current.frameRate.toFixed(0);
  return `${current.width ?? "?"}×${current.height ?? "?"} · ${fps} fps`;
}

// ---------------------------------------------------------------- 자이로 → 정지 판정
function onDeviceMotion(event: DeviceMotionEvent) {
  const rate = event.rotationRate;
  if (!rate) return;
  const magnitude = rotationMagnitude(rate.alpha, rate.beta, rate.gamma);
  if (magnitude === null) return;
  const time = event.timeStamp || performance.now();
  const state = gate.push(time, magnitude * DEG_TO_RAD);
  lastSampleTime = time;
  if (state !== previousState) motionEpoch++;
  // MOVING → STILL이 되는 순간마다 한 번만 캡처합니다.
  if (state === "STILL" && previousState !== "STILL") {
    log(`정지 진입 · RMS ${gate.rms.toFixed(4)} rad/s`);
    void onStill();
  } else if (state === "MOVING" && previousState === "STILL") {
    log("이동 감지");
  }
  previousState = state;
}

function refreshLive() {
  setText("gate-state", gate.state === "STILL" ? "정지 (STILL)" : "이동 (MOVING)");
  setText("live-rms", `${gate.rms.toFixed(4)} rad/s (임계 ${gate.options.thresholdRadPerSec})`);
  setText("live-track", trackSummary());
  setText("next-seq", core.sessionId === null ? "–" : String(uploader.nextSeq));
}

// ---------------------------------------------------------------- 정지 캡처 → 전송
async function onStill() {
  if (bursting) return;
  const sessionId = syncSession();
  if (sessionId === null) return log("Core 세션이 없어 캡처를 건너뜁니다.");
  // 이전 프레임이 처리 중이면 새 정지는 보내지 않습니다.
  if (!uploader.canSend) return log("이전 프레임을 처리 중이라 이번 정지는 건너뜁니다.");
  await runBurst(sessionId);
}

function grabFrame(): BurstFrame {
  const width = video.videoWidth;
  const height = video.videoHeight;
  if (!metricsContext || width === 0 || height === 0) throw new Error("카메라 프레임이 아직 없습니다.");
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  canvas.getContext("2d")!.drawImage(video, 0, 0, width, height);

  const roi = centerRoi(width, height, ROI_FRACTION);
  const scale = Math.min(1, METRICS_MAX_WIDTH / roi.width);
  metricsCanvas.width = Math.max(3, Math.round(roi.width * scale));
  metricsCanvas.height = Math.max(3, Math.round(roi.height * scale));
  metricsContext.drawImage(canvas, roi.x, roi.y, roi.width, roi.height, 0, 0, metricsCanvas.width, metricsCanvas.height);
  const metrics = computeFrameMetrics(metricsContext.getImageData(0, 0, metricsCanvas.width, metricsCanvas.height));
  return { canvas, score: stillFrameScore(metrics.sharpness, metrics.satRatio) };
}

function toJpeg(canvas: HTMLCanvasElement, quality: number) {
  return new Promise<Blob>((resolve, reject) => {
    canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("JPEG 인코딩 실패"))), "image/jpeg", quality);
  });
}

/** 원본을 SEND_WIDTH 폭 JPEG로 줄입니다. */
function encodeForUpload(source: HTMLCanvasElement) {
  const width = Math.min(SEND_WIDTH, source.width);
  const output = document.createElement("canvas");
  output.width = width;
  output.height = Math.round((source.height * width) / source.width);
  output.getContext("2d")!.drawImage(source, 0, 0, output.width, output.height);
  return toJpeg(output, SEND_QUALITY);
}

async function runBurst(sessionId: string) {
  bursting = true;
  const epoch = motionEpoch;
  const interrupted = () => !stream || motionEpoch !== epoch || gate.state !== "STILL";
  const frames: BurstFrame[] = [];
  const burstStarted = performance.now();
  try {
    for (let index = 0; index < BURST_COUNT; index++) {
      if (index > 0) await sleep(BURST_INTERVAL_MS);
      if (interrupted()) return log(`버스트 취소: 이동 감지 또는 종료 (${frames.length}/${BURST_COUNT}장) · 전송 안 함`);
      frames.push(grabFrame());
    }
    const best = frames[pickBestIndex(frames.map((frame) => frame.score))];
    const selected = performance.now();
    const blob = await encodeForUpload(best.canvas);
    const encodeMs = performance.now() - selected;
    if (interrupted()) return log("버스트 취소: 인코딩 중 이동 감지 · 전송 안 함");
    const result = await uploader.submit(sessionId, blob);
    recordFrameTiming({ sessionId, trigger: "still", jpegBytes: blob.size, selectMs: selected - burstStarted, encodeMs }, result);
    report(result, blob.size);
  } catch (error) {
    log(`캡처 실패: ${errorText(error)}`);
  } finally {
    bursting = false;
    syncSessionDisplay();
  }
}

/** 개발용: 정지 판정과 관계없이 지금 프레임 1장을 보냅니다. */
async function manualSend() {
  const sessionId = syncSession();
  if (!stream || sessionId === null) return setText("upload-status", "카메라를 켜고 Core 세션을 연결한 뒤 보내세요.");
  if (bursting || !uploader.canSend) return setText("upload-status", "이전 프레임을 처리 중입니다.");
  bursting = true;
  try {
    const frame = grabFrame();
    const encodeStarted = performance.now();
    const blob = await encodeForUpload(frame.canvas);
    const encodeMs = performance.now() - encodeStarted;
    const result = await uploader.submit(sessionId, blob);
    recordFrameTiming({ sessionId, trigger: "manual", jpegBytes: blob.size, encodeMs }, result);
    report(result, blob.size);
  } catch (error) {
    setText("upload-status", `수동 전송 실패: ${errorText(error)}`);
    log(`수동 전송 실패: ${errorText(error)}`);
  } finally {
    bursting = false;
    syncSessionDisplay();
  }
}

function report(result: UploadResult, bytes: number) {
  const kb = `${(bytes / 1024).toFixed(0)} KB`;
  switch (result.status) {
    case "sent": {
      const body = result.body as { outcome?: string; selected_artwork?: { artwork_id?: string } } | null;
      const outcome = body?.outcome;
      log(`인식 결과 · 프레임=${result.seq} · 작품=${body?.selected_artwork?.artwork_id ?? "없음"} · ${outcome ?? "결과 없음"}`);
      if (outcome && /^(RECOGNITION_OUTCOME_)?RECOGNIZED$/.test(outcome) && !firstRecognized) {
        firstRecognized = true;
        log("첫 RECOGNIZED 수신 · 이후 발화를 Core로 보냅니다.");
      }
      return setText("upload-status", `프레임 #${result.seq} 전송 완료 · ${kb}${outcome ? ` · 인식 결과 ${outcome}` : ""}`);
    }
    case "rejected":
      return setText("upload-status", `프레임 #${result.seq} 서버가 받지 않음 (HTTP ${result.httpStatus}) · 앱은 계속 동작합니다.`);
    case "failed":
      return setText("upload-status", `프레임 #${result.seq} 전송 실패: ${result.message}`);
    case "discarded":
      return setText("upload-status", `프레임 #${result.seq} 폐기: 세션이 끝나거나 바뀌었습니다.`);
    case "skipped":
      return setText("upload-status", `전송 건너뜀: ${result.reason}`);
  }
}

function syncSessionDisplay() {
  setText("next-seq", core.sessionId === null ? "–" : String(uploader.nextSeq));
}

// ---------------------------------------------------------------- 연결
startButton.onclick = () => void start();
stopButton.onclick = () => void stopAll();
manualButton.onclick = () => void manualSend();
retryButton.onclick = () => {
  if (document.visibilityState === "visible") visit.retryInput();
};
audioResumeButton.onclick = () => {
  if (document.visibilityState === "visible") playback.retry();
};
// 탭이 숨겨지면 관람·카메라·센서를 멈추고, 다시 보여도 자동으로 켜지 않습니다.
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") void stopAll("탭이 숨겨져 관람을 종료했습니다. 돌아온 뒤 다시 시작하세요.");
});
window.addEventListener("pagehide", () => {
  void stopAll("페이지를 벗어나 관람을 종료했습니다.");
  core.disconnect();
});

if (import.meta.hot) {
  import.meta.hot.dispose(() => {
    void stopAll();
    core.dispose();
    void vad.dispose();
    void microphone.dispose();
    uploader.setSession(null);
    receiver?.dispose();
    playback.dispose();
  });
}
