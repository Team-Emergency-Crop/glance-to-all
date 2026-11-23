import "./style.css";
import "./capture-lab.css";
import "./s1-lab.css";
import { AttentionGate, type AttentionSnapshot } from "./capture/attention";
import { centerRoi, computeFrameMetrics } from "./capture/frame-metrics";
import { FramePicker, type Picked, type PickerOutcome } from "./capture/frame-picker";
import { setupFrameTimingPanel } from "./capture/frame-timing-panel";
import { FrameUploader, type UploadResult } from "./capture/frame-uploader";
import { DEG_TO_RAD, MotionGate, rotationMagnitude } from "./capture/motion";
import { setupSensorLogPanel } from "./capture/sensor-log-panel";
import { stillFrameScore } from "./capture/still-capture";
import { PlaybackQueue } from "./playback/queue";
import { AudioReceiver } from "./playback/receiver";
import { CoreAudioSocket } from "./playback/core-socket";
import { MicrophoneSession } from "./vad/microphone";
import { VadSession } from "./vad/vad";
import { VisitSession } from "./visit-session";
import { createRecognitionLogger, type SelectedArtwork } from "./visit-log";
import { setupTimingPanel } from "./playback/timing-panel";
import { SpeechInput } from "./playback/speech-input";
import { CandidateInput } from "./candidate-input";

// 프레임 점수·전송 설정입니다. ROI·점수는 s1-lab.ts와 같은 값입니다.
const ROI_FRACTION = 0.5;
const METRICS_MAX_WIDTH = 160;
const SEND_WIDTH = 960;
const SEND_QUALITY = 0.7;
const MOTION_NOTICE_MS = 2000;
// requestVideoFrameCallback이 없는 브라우저에서 프레임을 살피는 간격입니다.
const FRAME_POLL_MS = 100;

type WakeLockHandle = { release(): Promise<void> };
type WakeLockApi = { request(type: "screen"): Promise<WakeLockHandle> };
type MotionPermission = { requestPermission?: () => Promise<"granted" | "denied"> };
type VideoWithFrameCallback = HTMLVideoElement & {
  requestVideoFrameCallback?: (callback: () => void) => number;
  cancelVideoFrameCallback?: (handle: number) => void;
};

const element = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
const video = element<HTMLVideoElement>("preview");
const retryButton = element<HTMLButtonElement>("input-retry");
const audioResumeButton = element<HTMLButtonElement>("audio-resume");
const startButton = element<HTMLButtonElement>("start");
const stopButton = element<HTMLButtonElement>("stop");
const manualButton = element<HTMLButtonElement>("manual-send");
const renderTimings = setupTimingPanel(element("events-heading").parentElement!);
const recordFrameTiming = setupFrameTimingPanel(element("events-heading").parentElement!);
const sensorPanel = setupSensorLogPanel(element("events-heading").parentElement!);

const setText = (id: string, text: string) => {
  element(id).textContent = text;
};
const errorText = (error: unknown) => (error instanceof Error ? `${error.name}: ${error.message}` : String(error));

const nextRecognitionLog = createRecognitionLogger();
const logLines: string[] = [];
function log(message: string) {
  logLines.push(`${new Date().toLocaleTimeString("ko-KR")} · ${message}`);
  if (logLines.length > 30) logLines.shift();
  setText("events", logLines.join("\n"));
}

// ---------------------------------------------------------------- Core 연결
const playback = new PlaybackQueue({
  onChange(snapshot) {
    receiver.observePlaybackState(snapshot);
    audioResumeButton.hidden = snapshot.state !== "blocked";
    audioResumeButton.disabled = snapshot.state !== "blocked";
    setText("audio-message", snapshot.error ?? (snapshot.state === "playing" ? "음성 재생 중" : ""));
  },
  onEvent(type, item, at) {
    receiver.observePlaybackEvent(type, item, at);
    const labels = { started: "시작", ended: "완료", stopped: "중단", error: "오류" };
    log(`음성 재생 ${labels[type]}${item ? ` · ${item.label}` : ""}`);
  },
});
const receiver = new AudioReceiver(playback, {
  onChange(snapshot) {
    core.observeReceiverState(snapshot);
    speech.observeReceiverState(snapshot);
  },
});
const uploader = new FrameUploader({ log });

const coreLabels = { idle: "미연결", connecting: "연결 중", ready: "연결됨", error: "연결 오류" };
const core = new CoreAudioSocket(receiver, {
  onTimings: renderTimings,
  onLog: log,
  onState(state, message) {
    if (state !== "ready") candidates.cancel("Core 연결 변경");
    setText("core-state", coreLabels[state]);
    setText("core-message", message);
    syncSession();
    visit.observeCoreState(state, message);
    log(`Core · ${coreLabels[state]} · ${message}`);
    syncEarlyStt();
    if (state === "ready") {
      log(`STT 미리 시작 · Core ${core.earlySttReady ? "지원" : "미지원"} · 토글 ${candidates.earlySttEnabled ? "켬" : "끔"}`);
    }
  },
  onTranscript() {},
  onCandidateResult: (result) => candidates.handleResult(result),
  onError(message) {
    setText("core-message", message);
    log(`Core 오류 · ${message}`);
  },
});
const speech = new SpeechInput(core, receiver);
// Core가 candidate_input을 알린 연결에서만 후보 경로를 쓰고, 아니면 기존 즉시 취소 경로를 그대로 씁니다.
const candidates = new CandidateInput(core, speech, receiver, { onLog: log });

// ---------------------------------------------------------------- STT 미리 시작 토글
// Core가 early_stt를 알린 연결에서만 바꿀 수 있습니다. 끄면 draft를 보내지 않아 기존 방식과 같고,
// Core 로그의 stt_drafts=0으로 구분되므로 재배포 없이 켠/끈 경우를 비교할 수 있습니다. 선택은 이 브라우저에 기억합니다.
const EARLY_STT_STORAGE_KEY = "glance.visit.earlyStt";
const earlySttToggle = element<HTMLInputElement>("early-stt-enabled");
try { earlySttToggle.checked = window.localStorage.getItem(EARLY_STT_STORAGE_KEY) !== "off"; } catch { earlySttToggle.checked = true; }
candidates.earlySttEnabled = earlySttToggle.checked;
function syncEarlyStt() {
  earlySttToggle.disabled = !core.earlySttReady;
  setText("early-stt-message", !core.ready
    ? "Core 연결 후 지원 여부를 표시합니다."
    : !core.earlySttReady
      ? "이 Core는 STT 미리 시작을 켜지 않았습니다. 기존 방식으로 보냅니다."
      : earlySttToggle.checked
        ? "켬 · 해설 중 질문에서 0.5초 쉬면 그때까지의 음성으로 전사를 먼저 시작합니다."
        : "끔 · Core는 지원하지만 기존 방식으로 보냅니다(비교 측정용).");
}
earlySttToggle.addEventListener("change", () => {
  candidates.earlySttEnabled = earlySttToggle.checked;
  try { window.localStorage.setItem(EARLY_STT_STORAGE_KEY, earlySttToggle.checked ? "on" : "off"); } catch { /* 기억만 못 할 뿐 동작은 같다 */ }
  log(`STT 미리 시작 · ${earlySttToggle.checked ? "켬" : "끔"}`);
  syncEarlyStt();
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
    log(core.candidateReady ? "최소 발화 조건 충족 · 해설 보류 후 후보 판별" : "최소 발화 조건 충족 · 출력 중단 후 Core 입력 시작");
    candidates.start();
  },
  // Core가 early_stt를 알린 후보 발화에서만 실제로 보냅니다. 그 밖에는 CandidateInput·CoreAudioSocket이 무시합니다.
  onSpeechDraft(audio) {
    if (firstRecognized) candidates.draft(audio);
  },
  onSpeechResume() {
    if (firstRecognized) candidates.resume();
  },
  onSpeechEnd(segment) {
    if (!firstRecognized) return;
    candidates.end(segment);
  },
  onVADMisfire() {
    log("짧은 오탐 폐기 · 해설 유지 · Core 입력 없음");
  },
  onSpeechDiscarded() {
    if (firstRecognized) candidates.discard();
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
// 흔들림 판정(순간 회전 속도 RMS)입니다. 프레임 점수의 번짐 계수로만 쓰고 전송 시점은 정하지 않습니다.
const gate = new MotionGate();
// 주시 판정입니다. AIMING 동안만 프레임을 고르고 보냅니다.
const attention = new AttentionGate();
let previousAttention = attention.state;
let lastSampleTime = 0;
// 전송용 전체 해상도 캔버스는 재사용합니다. picker가 보관하지 않게 된 캔버스를 돌려줍니다.
const canvasPool: HTMLCanvasElement[] = [];
const picker = new FramePicker<HTMLCanvasElement>({}, (canvas) => canvasPool.push(canvas));
let frameLoop: { cancel(): void } | null = null;
// 전송 중에 창이 끝나 고른 프레임은 쌓지 않고 최신 1장만 남겨 두었다가 응답 뒤 보냅니다.
let pending: Picked<HTMLCanvasElement> | null = null;
let sending = false;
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
    candidates.reset();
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
    attention.reset();
    previousAttention = attention.state;
    lastSampleTime = 0;
    if (!motionDenied) window.addEventListener("devicemotion", onDeviceMotion);
    displayTimer = window.setInterval(refreshLive, 100);
    stopButton.disabled = false;
    manualButton.disabled = false;
    setText(
      "message",
      motionDenied
        ? "모션 센서 권한이 거부되어 자동 캡처는 쓸 수 없습니다. 수동 전송만 가능합니다."
        : "폰을 작품 쪽으로 향하면(조준 유지) 가장 선명한 프레임을 주기적으로 Core로 전송합니다. 걷거나 둘러보는 동안은 보내지 않습니다.",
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
  candidates.cancel("관람 종료");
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
  stopFrameLoop();
  picker.reset();
  releasePending();
  attention.reset();
  stream?.getTracks().forEach((item) => item.stop());
  stream = null;
  track = null;
  video.srcObject = null;
  lastSampleTime = 0;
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

// ---------------------------------------------------------------- 센서 → 주시 판정
const ATTENTION_LABELS = { WALKING: "걷는 중 (WALKING)", SCANNING: "둘러보는 중 (SCANNING)", AIMING: "조준 중 (AIMING)" } as const;

function onDeviceMotion(event: DeviceMotionEvent) {
  const rate = event.rotationRate;
  const accel = event.accelerationIncludingGravity;
  const time = event.timeStamp || performance.now();
  lastSampleTime = time;
  const magnitude = rate ? rotationMagnitude(rate.alpha, rate.beta, rate.gamma) : null;
  if (magnitude !== null) gate.push(time, magnitude * DEG_TO_RAD);
  const snapshot = attention.push(time, {
    accel: accel && accel.x !== null && accel.y !== null && accel.z !== null ? { x: accel.x, y: accel.y, z: accel.z } : null,
    rotation: rate && rate.beta !== null && rate.gamma !== null ? { beta: rate.beta * DEG_TO_RAD, gamma: rate.gamma * DEG_TO_RAD } : null,
  });
  sensorPanel.log.push({
    t: time, wall: Date.now(),
    ax: accel?.x ?? null, ay: accel?.y ?? null, az: accel?.z ?? null,
    alpha: rate?.alpha ?? null, beta: rate?.beta ?? null, gamma: rate?.gamma ?? null,
    state: snapshot.state, aimDeg: Number.isFinite(snapshot.aimDeg) ? snapshot.aimDeg : null, walkStd: snapshot.walkStd,
    rms: magnitude === null ? null : gate.rms, label: sensorPanel.label, sentSeq: null,
  });
  if (snapshot.state !== previousAttention) {
    log(`${ATTENTION_LABELS[snapshot.state]} · 조준 ${formatDeg(snapshot.aimDeg)} · 걸음 ${snapshot.walkStd.toFixed(2)} m/s²`);
    if (snapshot.state === "AIMING") startAiming(time);
    else if (previousAttention === "AIMING") stopAiming();
    previousAttention = snapshot.state;
  }
}

const formatDeg = (value: number) => (Number.isFinite(value) ? `${value.toFixed(1)}°` : "–");

function refreshLive() {
  const snapshot = attention.snapshot(performance.now());
  setText("gate-state", lastSampleTime === 0 ? "센서 대기" : ATTENTION_LABELS[snapshot.state]);
  setText("live-aim", `${formatDeg(snapshot.aimDeg)} (진입 ≤ ${attention.options.aimEnterDeg}°, 해제 > ${attention.options.aimExitDeg}°)`
    + (snapshot.aimingMs === null ? "" : ` · 조준 ${(snapshot.aimingMs / 1000).toFixed(1)}초`));
  setText("live-walk", `${snapshot.walkStd.toFixed(2)} m/s² (걷기 > ${attention.options.walkEnterStd}, 멈춤 < ${attention.options.walkExitStd})`);
  setText("live-rms", `${gate.rms.toFixed(4)} rad/s (번짐 기준 ${gate.options.thresholdRadPerSec})`);
  setText("live-picker", picker.active ? `창 ${picker.windowMs}ms (마지막 ${Math.min(picker.windowMs, picker.options.recentMs)}ms에서 선정)`
    + ` · 최고 점수 ${picker.bestScore === -Infinity ? "–" : picker.bestScore.toFixed(1)} (최소 ${picker.options.minScore})`
    : picker.stopped ? "작품 없음이 이어져 이번 조준은 전송 중지" : "조준 아님");
  setText("live-track", trackSummary());
  setText("next-seq", core.sessionId === null ? "–" : String(uploader.nextSeq));
  sensorPanel.refresh();
}

// ---------------------------------------------------------------- 조준 중 프레임 선정 → 전송
function startAiming(now: number) {
  picker.start(now);
  startFrameLoop();
}

function stopAiming() {
  stopFrameLoop();
  picker.stop(performance.now());
  releasePending();
}

function releasePending() {
  if (pending) canvasPool.push(pending.payload);
  pending = null;
}

/** 카메라 프레임마다(없으면 100ms마다) 점수를 매기고, 창이 차면 최고 프레임을 보냅니다. */
function startFrameLoop() {
  stopFrameLoop();
  const target = video as VideoWithFrameCallback;
  const request = target.requestVideoFrameCallback?.bind(target);
  if (request) {
    let handle = request(function onFrame() {
      onVideoFrame();
      handle = request(onFrame);
    });
    frameLoop = { cancel: () => target.cancelVideoFrameCallback?.(handle) };
  } else {
    const timer = window.setInterval(onVideoFrame, FRAME_POLL_MS);
    frameLoop = { cancel: () => window.clearInterval(timer) };
  }
}

function stopFrameLoop() {
  frameLoop?.cancel();
  frameLoop = null;
}

function onVideoFrame() {
  if (!stream || !picker.active) return;
  const now = performance.now();
  try {
    // 창의 최근 구간이 아니면 고르지 않으므로 점수 계산도 건너뜁니다.
    const score = picker.accepting(now) ? scoreVideoFrame() : null;
    if (score !== null) picker.offer(now, score, copyVideoFrame);
  } catch (error) {
    log(`프레임 점수 실패: ${errorText(error)}`);
    return;
  }
  const picked = picker.take(now);
  if (picked) queueSend(picked);
}

/** 화면 중앙 ROI의 선명도×눈부심 계수에 흔들림(순간 회전 속도) 계수를 곱한 점수입니다. 프레임이 아직 없으면 null입니다. */
function scoreVideoFrame(): number | null {
  const width = video.videoWidth;
  const height = video.videoHeight;
  if (!metricsContext || width === 0 || height === 0) return null;
  const roi = centerRoi(width, height, ROI_FRACTION);
  const scale = Math.min(1, METRICS_MAX_WIDTH / roi.width);
  metricsCanvas.width = Math.max(3, Math.round(roi.width * scale));
  metricsCanvas.height = Math.max(3, Math.round(roi.height * scale));
  metricsContext.drawImage(video, roi.x, roi.y, roi.width, roi.height, 0, 0, metricsCanvas.width, metricsCanvas.height);
  const metrics = computeFrameMetrics(metricsContext.getImageData(0, 0, metricsCanvas.width, metricsCanvas.height));
  // 번짐 계수: 회전 속도가 흔들림 기준 이하면 1, 넘으면 비례해서 줄입니다. (기준의 2배 → 0.5)
  const blurFactor = Math.min(1, gate.options.thresholdRadPerSec / Math.max(gate.rms, gate.options.thresholdRadPerSec));
  return stillFrameScore(metrics.sharpness, metrics.satRatio) * blurFactor;
}

/** 지금 비디오 프레임을 전체 해상도 캔버스에 복사합니다. 캔버스는 풀에서 재사용합니다. */
function copyVideoFrame(): HTMLCanvasElement {
  const width = video.videoWidth;
  const height = video.videoHeight;
  if (width === 0 || height === 0) throw new Error("카메라 프레임이 아직 없습니다.");
  const canvas = canvasPool.pop() ?? document.createElement("canvas");
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  canvas.getContext("2d")!.drawImage(video, 0, 0, width, height);
  return canvas;
}

function queueSend(picked: Picked<HTMLCanvasElement>) {
  if (sending) {
    releasePending();
    pending = picked;
    return;
  }
  void sendPicked(picked);
}

async function sendPicked(picked: Picked<HTMLCanvasElement>) {
  sending = true;
  try {
    const sessionId = syncSession();
    if (sessionId === null) return log("Core 세션이 없어 프레임을 보내지 않습니다.");
    if (!uploader.canSend) return log("이전 프레임을 처리 중이라 이번 프레임은 건너뜁니다.");
    const taken = performance.now();
    const snapshot: AttentionSnapshot = attention.snapshot(taken);
    const blob = await encodeForUpload(picked.payload);
    const sendStarted = performance.now();
    const result = await uploader.submit(sessionId, blob);
    if (result.status !== "skipped") sensorPanel.log.markSent(result.seq);
    recordFrameTiming({
      sessionId, trigger: "aim", jpegBytes: blob.size,
      state: snapshot.state, aimDeg: snapshot.aimDeg, walkStd: snapshot.walkStd, considered: picked.considered,
      score: picked.score, resumed: picked.resumed, aimHoldMs: snapshot.aimingMs ?? undefined,
      selectMs: taken - picked.windowStartedAt, frameAgeMs: sendStarted - picked.capturedAt, encodeMs: sendStarted - taken,
    }, result);
    report(result, blob.size);
    picker.observe(...pickerOutcome(result));
  } catch (error) {
    log(`전송 실패: ${errorText(error)}`);
  } finally {
    canvasPool.push(picked.payload);
    sending = false;
    syncSessionDisplay();
    const next = pending;
    pending = null;
    if (next && picker.active) void sendPicked(next);
    else if (next) canvasPool.push(next.payload);
  }
}

/** 전송 결과를 picker가 이해하는 결과로 바꿉니다. 거절·실패는 ERROR로 두어 연속 판정을 바꾸지 않습니다. */
function pickerOutcome(result: UploadResult): [PickerOutcome, string | null] {
  if (result.status !== "sent") return ["ERROR", null];
  const body = result.body as { outcome?: string; selected_artwork?: SelectedArtwork | null } | null;
  const outcome = (body?.outcome ?? "").replace(/^RECOGNITION_OUTCOME_/, "");
  const known: PickerOutcome[] = ["RECOGNIZED", "UNCERTAIN", "UNKNOWN", "NO_ARTWORK"];
  if (!known.includes(outcome as PickerOutcome)) return ["ERROR", null];
  return [outcome as PickerOutcome, body?.selected_artwork?.artwork_id ?? null];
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

/** 개발용: 주시 판정과 관계없이 지금 프레임 1장을 보냅니다. */
async function manualSend() {
  const sessionId = syncSession();
  if (!stream || sessionId === null) return setText("upload-status", "카메라를 켜고 Core 세션을 연결한 뒤 보내세요.");
  if (sending || !uploader.canSend) return setText("upload-status", "이전 프레임을 처리 중입니다.");
  sending = true;
  let canvas: HTMLCanvasElement | null = null;
  try {
    canvas = copyVideoFrame();
    const capturedAt = performance.now();
    const snapshot = lastSampleTime === 0 ? null : attention.snapshot(capturedAt);
    const blob = await encodeForUpload(canvas);
    const sendStarted = performance.now();
    const result = await uploader.submit(sessionId, blob);
    if (result.status !== "skipped") sensorPanel.log.markSent(result.seq);
    recordFrameTiming({
      sessionId, trigger: "manual", jpegBytes: blob.size, encodeMs: sendStarted - capturedAt, frameAgeMs: sendStarted - capturedAt,
      ...(snapshot ? { state: snapshot.state, aimDeg: snapshot.aimDeg, walkStd: snapshot.walkStd } : {}),
    }, result);
    report(result, blob.size);
  } catch (error) {
    setText("upload-status", `수동 전송 실패: ${errorText(error)}`);
    log(`수동 전송 실패: ${errorText(error)}`);
  } finally {
    if (canvas) canvasPool.push(canvas);
    sending = false;
    syncSessionDisplay();
  }
}

function report(result: UploadResult, bytes: number) {
  const kb = `${(bytes / 1024).toFixed(0)} KB`;
  switch (result.status) {
    case "sent": {
      const body = result.body as { outcome?: string; selected_artwork?: SelectedArtwork | null } | null;
      const outcome = body?.outcome;
      const recognitionLine = nextRecognitionLog(body?.selected_artwork, outcome);
      if (recognitionLine) log(recognitionLine);
      if (outcome && /^(RECOGNITION_OUTCOME_)?RECOGNIZED$/.test(outcome)) candidates.observeArtwork(body?.selected_artwork?.artwork_id ?? null);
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
    receiver.dispose();
    playback.dispose();
  });
}
