import "./style.css";
import "./capture-lab.css";
import { centerRoi, computeFrameMetrics } from "./capture/frame-metrics";
import { DEFAULT_MOTION_OPTIONS, DEG_TO_RAD, MotionGate, rotationMagnitude } from "./capture/motion";

// 브라우저가 표준 DOM 타입으로 제공하지 않거나 기기마다 다른 API는 필요한 부분만 좁게 선언합니다.
type WakeLockHandle = { release(): Promise<void> };
type WakeLockApi = { request(type: "screen"): Promise<WakeLockHandle> };
type Range = { min: number; max: number; step: number };
type ImageCaptureLike = {
  getPhotoCapabilities(): Promise<{ imageWidth?: Range; imageHeight?: Range }>;
  takePhoto(settings?: { imageWidth?: number; imageHeight?: number }): Promise<Blob>;
};
type GyroscopeLike = {
  x: number | null;
  y: number | null;
  z: number | null;
  start(): void;
  stop(): void;
  addEventListener(type: "reading" | "error", listener: () => void): void;
};
type Globals = {
  ImageCapture?: new (track: MediaStreamTrack) => ImageCaptureLike;
  Gyroscope?: new (options: { frequency: number }) => GyroscopeLike;
  DeviceMotionEvent?: { requestPermission?: () => Promise<"granted" | "denied"> };
};
type VideoWithFrameCallback = HTMLVideoElement & { requestVideoFrameCallback?: (callback: () => void) => number };

const globals = globalThis as unknown as Globals;
const MAX_RECORDED_SAMPLES = 50_000;
const METRICS_INTERVAL_MS = 200;
const METRICS_ROI_FRACTION = 0.5;
const METRICS_MAX_WIDTH = 160;

const element = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
const video = element<HTMLVideoElement>("preview");
const cameraStart = element<HTMLButtonElement>("camera-start");
const cameraStop = element<HTMLButtonElement>("camera-stop");
const motionStart = element<HTMLButtonElement>("motion-start");
const motionStop = element<HTMLButtonElement>("motion-stop");
const unitSelect = element<HTMLSelectElement>("motion-unit");
const thresholdInput = element<HTMLInputElement>("motion-threshold");
const holdInput = element<HTMLInputElement>("motion-hold");
const recordToggle = element<HTMLButtonElement>("record-toggle");
const snapshotButton = element<HTMLButtonElement>("snapshot");
const measureButtons = ["measure-ladder", "measure-jpeg", "measure-photo", "measure-upload"].map((id) =>
  element<HTMLButtonElement>(id),
);

const logLines: string[] = [];
function log(message: string) {
  logLines.push(`${new Date().toLocaleTimeString("ko-KR")} · ${message}`);
  if (logLines.length > 30) logLines.shift();
  element("lab-events").textContent = logLines.join("\n");
}

function errorText(error: unknown) {
  return error instanceof Error ? `${error.name}: ${error.message}` : String(error);
}

function setText(id: string, text: string) {
  element(id).textContent = text;
}

// ---------------------------------------------------------------- 상태
let stream: MediaStream | null = null;
let track: MediaStreamTrack | null = null;
let wakeLock: WakeLockHandle | null = null;
let metricsTimer: number | null = null;
let busy = false;

const gate = new MotionGate();
const gyroApiGate = new MotionGate();
let gyroApi: GyroscopeLike | null = null;
let motionListening = false;
let motionTimes: number[] = [];
let displayTimer: number | null = null;

let recording = false;
const recordedGyro: Array<[timeMs: number, radPerSec: number]> = [];
const recordedFrames: Array<{
  t: number; rms: number; state: string; sharpness: number; satRatio: number; brightness: number;
}> = [];
const measurements: Record<string, unknown> = {};
const metricsCanvas = document.createElement("canvas");
const metricsContext = metricsCanvas.getContext("2d", { willReadFrequently: true });

// ---------------------------------------------------------------- 환경 표시
function showEnvironment() {
  setText("info-secure", window.isSecureContext ? "예 (카메라·센서 사용 가능)" : "아니오 (https 또는 localhost 필요)");
  const orientation = screen.orientation?.type ?? "알 수 없음";
  setText("info-orientation", `${orientation} · ${window.innerWidth}×${window.innerHeight}`);
}

function showTrackInfo() {
  if (!track) return;
  const settings = track.getSettings() as MediaTrackSettings & { focusMode?: string; exposureMode?: string };
  const fps = settings.frameRate === undefined ? "?" : settings.frameRate.toFixed(0);
  setText("info-settings", `${settings.width ?? "?"}×${settings.height ?? "?"} · ${fps} fps · ${settings.facingMode ?? "방향 미확인"}`);
  setText("info-modes", `초점 ${settings.focusMode ?? "미확인"} · 노출 ${settings.exposureMode ?? "미확인"}`);
  const capabilities = typeof track.getCapabilities === "function" ? track.getCapabilities() : {};
  setText("info-capabilities", JSON.stringify(capabilities, null, 2));
  showEnvironment();
}

// ---------------------------------------------------------------- 카메라
async function acquireWakeLock() {
  const api = (navigator as unknown as { wakeLock?: WakeLockApi }).wakeLock;
  if (!api) return log("Wake Lock 미지원: 화면이 꺼질 수 있습니다.");
  try {
    wakeLock = await api.request("screen");
    log("Wake Lock 획득");
  } catch (error) {
    log(`Wake Lock 실패: ${errorText(error)}`);
  }
}

async function releaseWakeLock() {
  const handle = wakeLock;
  wakeLock = null;
  if (handle) await handle.release().catch(() => undefined);
}

function setCameraControls(running: boolean) {
  cameraStart.disabled = running;
  cameraStop.disabled = !running;
  for (const button of measureButtons) button.disabled = !running;
  snapshotButton.disabled = !running;
  recordToggle.disabled = !running && !recording;
}

async function startCamera() {
  if (stream) return;
  showEnvironment();
  if (!navigator.mediaDevices?.getUserMedia) {
    setText("camera-message", "이 주소에서는 카메라를 쓸 수 없습니다. https 또는 localhost로 여세요.");
    return;
  }
  cameraStart.disabled = true;
  setText("camera-status", "권한 확인·연결 중");
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      video: {
        facingMode: { ideal: "environment" },
        width: { ideal: 1920 },
        height: { ideal: 1080 },
        frameRate: { ideal: 30 },
      },
      audio: false,
    });
    track = stream.getVideoTracks()[0];
    track.addEventListener("ended", () => {
      log("카메라 트랙이 종료되었습니다.");
      void stopCamera();
    });
    video.srcObject = stream;
    await video.play();
    setText("camera-status", "연결됨");
    setText("camera-message", "카메라가 켜져 있습니다. 아래 측정을 실행하거나 사물을 비춰 지표를 확인하세요.");
    showTrackInfo();
    setCameraControls(true);
    await acquireWakeLock();
    metricsTimer = window.setInterval(sampleMetrics, METRICS_INTERVAL_MS);
    log(`카메라 시작 · ${element("info-settings").textContent}`);
  } catch (error) {
    stopStream();
    setCameraControls(false);
    setText("camera-status", "시작 실패");
    setText("camera-message", `카메라를 시작하지 못했습니다: ${errorText(error)}`);
    log(`카메라 시작 실패: ${errorText(error)}`);
  }
}

function stopStream() {
  if (metricsTimer !== null) window.clearInterval(metricsTimer);
  metricsTimer = null;
  stream?.getTracks().forEach((item) => item.stop());
  stream = null;
  track = null;
  video.srcObject = null;
}

async function stopCamera() {
  const wasRunning = stream !== null;
  stopStream();
  await releaseWakeLock();
  setCameraControls(false);
  setText("camera-status", "미연결");
  if (wasRunning) log("카메라 종료");
}

// ---------------------------------------------------------------- 프레임 지표
function sampleMetrics() {
  if (!metricsContext || video.videoWidth === 0 || video.readyState < 2) return;
  const roi = centerRoi(video.videoWidth, video.videoHeight, METRICS_ROI_FRACTION);
  const scale = Math.min(1, METRICS_MAX_WIDTH / roi.width);
  const width = Math.max(3, Math.round(roi.width * scale));
  const height = Math.max(3, Math.round(roi.height * scale));
  metricsCanvas.width = width;
  metricsCanvas.height = height;
  metricsContext.drawImage(video, roi.x, roi.y, roi.width, roi.height, 0, 0, width, height);
  const metrics = computeFrameMetrics(metricsContext.getImageData(0, 0, width, height));
  setText("metric-sharpness", metrics.sharpness.toFixed(1));
  setText("metric-sat", `${(metrics.satRatio * 100).toFixed(1)}%`);
  setText("metric-brightness", metrics.brightness.toFixed(0));
  if (recording && recordedFrames.length < MAX_RECORDED_SAMPLES) {
    recordedFrames.push({
      t: Math.round(performance.now()),
      rms: Number(gate.rms.toFixed(4)),
      state: gate.state,
      sharpness: Number(metrics.sharpness.toFixed(2)),
      satRatio: Number(metrics.satRatio.toFixed(4)),
      brightness: Number(metrics.brightness.toFixed(1)),
    });
  }
}

// ---------------------------------------------------------------- 자이로
function currentUnitFactor() {
  return unitSelect.value === "deg" ? DEG_TO_RAD : 1;
}

function onDeviceMotion(event: DeviceMotionEvent) {
  const rate = event.rotationRate;
  if (!rate) return;
  const magnitude = rotationMagnitude(rate.alpha, rate.beta, rate.gamma);
  if (magnitude === null) return;
  const time = event.timeStamp || performance.now();
  const radPerSec = magnitude * currentUnitFactor();
  gate.push(time, radPerSec);
  motionTimes.push(time);
  if (motionTimes.length > 60) motionTimes.shift();
  if (recording && recordedGyro.length < MAX_RECORDED_SAMPLES) {
    recordedGyro.push([Math.round(time * 10) / 10, Number(radPerSec.toFixed(5))]);
  }
}

function applyGateOptions() {
  const threshold = Number(thresholdInput.value);
  const hold = Number(holdInput.value);
  try {
    gate.configure({ thresholdRadPerSec: threshold, stillHoldMs: hold });
  } catch (error) {
    setText("motion-message", errorText(error));
  }
}

function refreshMotionDisplay() {
  const stateElement = element("motion-state");
  stateElement.textContent = motionListening ? (gate.state === "STILL" ? "정지 (STILL)" : "이동 (MOVING)") : "센서 꺼짐";
  setText("motion-rms", motionListening ? `${gate.rms.toFixed(4)} rad/s` : "–");
  if (motionTimes.length >= 2) {
    const span = (motionTimes[motionTimes.length - 1] - motionTimes[0]) / 1000;
    setText("motion-rate", span > 0 ? `${((motionTimes.length - 1) / span).toFixed(0)} Hz` : "–");
  } else {
    setText("motion-rate", motionListening ? "수신 대기" : "–");
  }
  setText("motion-gyro-api", gyroApi ? `${gyroApiGate.rms.toFixed(4)} rad/s` : "사용 불가·미시작");
}

async function startMotion() {
  if (motionListening) return;
  const permission = globals.DeviceMotionEvent?.requestPermission;
  if (typeof permission === "function") {
    try {
      if ((await permission.call(globals.DeviceMotionEvent)) !== "granted") {
        setText("motion-message", "모션 센서 권한이 거부되었습니다.");
        return;
      }
    } catch (error) {
      setText("motion-message", `모션 센서 권한 요청 실패: ${errorText(error)}`);
      return;
    }
  }
  gate.reset();
  gyroApiGate.reset();
  motionTimes = [];
  applyGateOptions();
  window.addEventListener("devicemotion", onDeviceMotion);
  startGyroApi();
  motionListening = true;
  motionStart.disabled = true;
  motionStop.disabled = false;
  displayTimer = window.setInterval(refreshMotionDisplay, 100);
  setText("motion-message", "센서를 읽는 중입니다. 폰을 가만히 들고 RMS를 확인한 뒤 천천히 돌려 보세요.");
  log("센서 시작");
  window.setTimeout(() => {
    if (motionListening && motionTimes.length === 0) {
      setText("motion-message", "DeviceMotion 이벤트가 오지 않습니다. 이 기기·브라우저에서 센서가 막혀 있을 수 있습니다.");
      log("DeviceMotion 이벤트 없음");
    }
  }, 2000);
}

function startGyroApi() {
  if (!globals.Gyroscope) return;
  try {
    const sensor = new globals.Gyroscope({ frequency: 60 });
    sensor.addEventListener("reading", () => {
      const magnitude = rotationMagnitude(sensor.x, sensor.y, sensor.z);
      if (magnitude !== null) gyroApiGate.push(performance.now(), magnitude);
    });
    sensor.addEventListener("error", () => log("Gyroscope API 오류: 교차 확인을 건너뜁니다."));
    sensor.start();
    gyroApi = sensor;
  } catch (error) {
    gyroApi = null;
    log(`Gyroscope API 사용 불가: ${errorText(error)}`);
  }
}

function stopMotion() {
  window.removeEventListener("devicemotion", onDeviceMotion);
  gyroApi?.stop();
  gyroApi = null;
  motionListening = false;
  if (displayTimer !== null) window.clearInterval(displayTimer);
  displayTimer = null;
  motionStart.disabled = false;
  motionStop.disabled = true;
  refreshMotionDisplay();
  log("센서 종료");
}

// ---------------------------------------------------------------- 측정 도구
const sleep = (ms: number) => new Promise<void>((resolve) => window.setTimeout(resolve, ms));

function requireCamera() {
  if (!track || video.videoWidth === 0) throw new Error("카메라가 켜져 있지 않습니다.");
  return track;
}

function canvasToJpeg(canvas: HTMLCanvasElement, quality: number) {
  return new Promise<Blob>((resolve, reject) => {
    canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("JPEG 인코딩 실패"))), "image/jpeg", quality);
  });
}

function frameCanvas(width: number) {
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = Math.round((width * video.videoHeight) / video.videoWidth);
  const context = canvas.getContext("2d");
  if (!context) throw new Error("캔버스를 만들 수 없습니다.");
  context.drawImage(video, 0, 0, canvas.width, canvas.height);
  return canvas;
}

function measureFps(durationMs: number) {
  const target = video as VideoWithFrameCallback;
  return new Promise<number | null>((resolve) => {
    const request = target.requestVideoFrameCallback?.bind(target);
    if (!request) return resolve(null);
    const start = performance.now();
    let frames = 0;
    const onFrame = () => {
      frames++;
      const elapsed = performance.now() - start;
      if (elapsed >= durationMs) resolve(frames / (elapsed / 1000));
      else request(onFrame);
    };
    request(onFrame);
  });
}

function percentile(sorted: number[], fraction: number) {
  return sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * fraction))];
}

function showOutput(lines: string[]) {
  setText("measure-output", lines.join("\n"));
}

async function measureLadder() {
  const activeTrack = requireCamera();
  const lines = ["요청 해상도 → 실제 해상도 · 설정 fps · 측정 fps"];
  const ladder: unknown[] = [];
  for (const [width, height] of [[640, 480], [1280, 720], [1920, 1080], [2560, 1440], [3840, 2160]]) {
    const requested = `${width}×${height}`;
    try {
      await activeTrack.applyConstraints({ width: { exact: width }, height: { exact: height }, frameRate: { ideal: 30 } });
    } catch (error) {
      const name = error instanceof Error ? error.name : "오류";
      lines.push(`${requested} → 지원 안 함 (${name})`);
      ladder.push({ requested, error: name });
      showOutput(lines);
      continue;
    }
    await sleep(600);
    const fps = await measureFps(2000);
    const settings = activeTrack.getSettings();
    const actual = `${settings.width}×${settings.height}`;
    lines.push(`${requested} → ${actual} · ${settings.frameRate?.toFixed(0) ?? "?"} fps · ${fps === null ? "측정 불가" : `${fps.toFixed(1)} fps`}`);
    ladder.push({ requested, actual, settingsFps: settings.frameRate ?? null, measuredFps: fps });
    showOutput(lines);
  }
  await activeTrack
    .applyConstraints({ width: { ideal: 1920 }, height: { ideal: 1080 }, frameRate: { ideal: 30 } })
    .catch(() => undefined);
  showTrackInfo();
  measurements.ladder = ladder;
  return lines;
}

async function measureJpeg() {
  requireCamera();
  const nativeWidth = video.videoWidth;
  const widths = [...new Set([nativeWidth, 1280, 960, 640].filter((width) => width <= nativeWidth))];
  const lines = [`캡처+JPEG 인코딩 (원본 ${nativeWidth}×${video.videoHeight}, 8회 평균)`];
  const results: unknown[] = [];
  for (const width of widths) {
    for (const quality of [0.7, 0.85]) {
      const canvas = frameCanvas(width);
      const context = canvas.getContext("2d")!;
      let totalMs = 0;
      let totalBytes = 0;
      for (let round = 0; round < 8; round++) {
        const start = performance.now();
        context.drawImage(video, 0, 0, canvas.width, canvas.height);
        const blob = await canvasToJpeg(canvas, quality);
        totalMs += performance.now() - start;
        totalBytes += blob.size;
      }
      const ms = totalMs / 8;
      const kb = totalBytes / 8 / 1024;
      lines.push(`${canvas.width}×${canvas.height} q${quality} · ${ms.toFixed(1)} ms · ${kb.toFixed(0)} KB · 5fps 전송 시 ${((kb * 8 * 5) / 1000).toFixed(1)} Mbps`);
      results.push({ width: canvas.width, height: canvas.height, quality, avgMs: ms, avgKB: kb });
      showOutput(lines);
    }
  }
  measurements.jpeg = results;
  return lines;
}

async function measurePhoto() {
  const activeTrack = requireCamera();
  if (!globals.ImageCapture) {
    measurements.photo = { supported: false };
    return ["ImageCapture API 미지원: 고해상도 정지컷은 이 브라우저에서 쓸 수 없습니다."];
  }
  const capture = new globals.ImageCapture(activeTrack);
  const lines: string[] = [];
  const result: Record<string, unknown> = { supported: true, shots: [] as unknown[] };
  const capabilities = await capture.getPhotoCapabilities();
  const maxWidth = capabilities.imageWidth?.max;
  const maxHeight = capabilities.imageHeight?.max;
  lines.push(`정지컷 지원 최대 해상도: ${maxWidth ?? "?"}×${maxHeight ?? "?"}`);
  result.capabilities = capabilities;
  const shots: Array<[string, { imageWidth?: number; imageHeight?: number } | undefined]> = [["기본", undefined]];
  if (maxWidth && maxHeight) shots.push(["최대", { imageWidth: maxWidth, imageHeight: maxHeight }]);
  for (const [label, settings] of shots) {
    const start = performance.now();
    const blob = await capture.takePhoto(settings);
    const elapsed = performance.now() - start;
    const bitmap = await createImageBitmap(blob);
    lines.push(`${label} 정지컷 · ${bitmap.width}×${bitmap.height} · ${(blob.size / 1024).toFixed(0)} KB · ${elapsed.toFixed(0)} ms`);
    (result.shots as unknown[]).push({ label, width: bitmap.width, height: bitmap.height, bytes: blob.size, ms: elapsed });
    bitmap.close();
    showOutput(lines);
    await sleep(300);
  }
  const fps = await measureFps(1500);
  lines.push(`촬영 직후 프리뷰 fps: ${fps === null ? "측정 불가" : fps.toFixed(1)}`);
  measurements.photo = result;
  return lines;
}

function openSession() {
  return new Promise<{ socket: WebSocket; sessionId: string }>((resolve, reject) => {
    const protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(`${protocol}//${location.host}/ws/session`);
    const timer = window.setTimeout(() => {
      socket.close();
      reject(new Error("Core WebSocket 응답 없음 (Core가 실행 중인지 확인하세요)"));
    }, 3000);
    socket.onmessage = (event) => {
      window.clearTimeout(timer);
      const body = JSON.parse(event.data);
      if (body.type === "session.created") resolve({ socket, sessionId: body.session_id });
      else reject(new Error(`예상하지 못한 첫 메시지: ${body.type}`));
    };
    socket.onerror = () => {
      window.clearTimeout(timer);
      reject(new Error("Core WebSocket 연결 실패"));
    };
  });
}

async function measureUpload() {
  requireCamera();
  const blob = await canvasToJpeg(frameCanvas(Math.min(640, video.videoWidth)), 0.8);
  const { socket, sessionId } = await openSession();
  const times: number[] = [];
  const statuses: Record<string, number> = {};
  try {
    for (let sequence = 0; sequence < 10; sequence++) {
      const start = performance.now();
      const response = await fetch(`/api/sessions/${sessionId}/frames?frame_seq=${sequence}`, {
        method: "POST",
        headers: { "Content-Type": "image/jpeg" },
        body: blob,
      });
      await response.arrayBuffer();
      times.push(performance.now() - start);
      statuses[response.status] = (statuses[response.status] ?? 0) + 1;
    }
  } finally {
    socket.close();
  }
  const sorted = [...times].sort((a, b) => a - b);
  const result = {
    frameBytes: blob.size,
    minMs: sorted[0],
    p50Ms: percentile(sorted, 0.5),
    p95Ms: percentile(sorted, 0.95),
    maxMs: sorted[sorted.length - 1],
    statuses,
  };
  measurements.upload = result;
  return [
    `프레임 ${(blob.size / 1024).toFixed(0)} KB × 10회 왕복`,
    `최소 ${result.minMs.toFixed(0)} · 중앙 ${result.p50Ms.toFixed(0)} · p95 ${result.p95Ms.toFixed(0)} · 최대 ${result.maxMs.toFixed(0)} ms`,
    `HTTP 상태: ${Object.entries(statuses).map(([status, count]) => `${status}×${count}`).join(", ")} (모델 미연결 시 501이 정상)`,
  ];
}

async function runMeasurement(name: string, task: () => Promise<string[]>) {
  if (busy) return;
  busy = true;
  for (const button of measureButtons) button.disabled = true;
  showOutput([`${name} 실행 중…`]);
  try {
    const lines = await task();
    showOutput(lines);
    log(`${name} 완료`);
  } catch (error) {
    showOutput([`${name} 실패: ${errorText(error)}`]);
    log(`${name} 실패: ${errorText(error)}`);
  } finally {
    busy = false;
    for (const button of measureButtons) button.disabled = stream === null;
  }
}

// ---------------------------------------------------------------- 기록·내보내기
function download(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

const timestampForFile = () => new Date().toISOString().replace(/[:.]/g, "-");

function toggleRecording() {
  recording = !recording;
  recordToggle.textContent = recording ? "기록 중지" : "기록 시작";
  if (recording) {
    recordedGyro.length = 0;
    recordedFrames.length = 0;
    setText("record-message", "기록 중입니다. 자이로 샘플과 프레임 지표를 모읍니다.");
    log("기록 시작");
  } else {
    setText("record-message", `기록 중지: 자이로 ${recordedGyro.length}개 · 프레임 지표 ${recordedFrames.length}개. JSON 저장으로 내보내세요.`);
    log(`기록 중지 · 자이로 ${recordedGyro.length} · 프레임 ${recordedFrames.length}`);
    recordToggle.disabled = stream === null;
  }
}

async function saveSnapshot() {
  try {
    requireCamera();
    const blob = await canvasToJpeg(frameCanvas(video.videoWidth), 0.92);
    download(blob, `capture-${timestampForFile()}.jpg`);
    log(`프레임 저장 · ${video.videoWidth}×${video.videoHeight} · ${(blob.size / 1024).toFixed(0)} KB`);
  } catch (error) {
    log(`프레임 저장 실패: ${errorText(error)}`);
  }
}

function exportJson() {
  const report = {
    generatedAt: new Date().toISOString(),
    userAgent: navigator.userAgent,
    secureContext: window.isSecureContext,
    screen: { width: screen.width, height: screen.height, devicePixelRatio: window.devicePixelRatio, orientation: screen.orientation?.type ?? null },
    track: track ? { settings: track.getSettings(), capabilities: typeof track.getCapabilities === "function" ? track.getCapabilities() : null } : null,
    motion: {
      unitAssumption: unitSelect.value === "deg" ? "deg/s" : "rad/s",
      gateOptions: gate.options,
      defaults: DEFAULT_MOTION_OPTIONS,
      gyroscopeApiAvailable: Boolean(globals.Gyroscope),
    },
    measurements,
    samples: { gyroRadPerSec: recordedGyro, frames: recordedFrames },
  };
  download(new Blob([JSON.stringify(report, null, 2)], { type: "application/json" }), `capture-lab-${timestampForFile()}.json`);
  log("측정·기록 JSON 저장");
}

// ---------------------------------------------------------------- 연결
cameraStart.onclick = () => void startCamera();
cameraStop.onclick = () => void stopCamera();
motionStart.onclick = () => void startMotion();
motionStop.onclick = stopMotion;
unitSelect.onchange = () => {
  gate.reset();
  motionTimes = [];
  log(`단위 가정 변경: ${unitSelect.value === "deg" ? "deg/s" : "rad/s"}`);
};
thresholdInput.onchange = applyGateOptions;
holdInput.onchange = applyGateOptions;
recordToggle.onclick = toggleRecording;
snapshotButton.onclick = () => void saveSnapshot();
element<HTMLButtonElement>("export-json").onclick = exportJson;
element<HTMLButtonElement>("vibrate").onclick = () => {
  const supported = typeof navigator.vibrate === "function" && navigator.vibrate([100, 50, 100]);
  log(supported ? "진동 실행" : "진동 미지원 또는 차단됨");
};
element<HTMLButtonElement>("measure-ladder").onclick = () => void runMeasurement("해상도·fps 측정", measureLadder);
element<HTMLButtonElement>("measure-jpeg").onclick = () => void runMeasurement("JPEG 인코딩 측정", measureJpeg);
element<HTMLButtonElement>("measure-photo").onclick = () => void runMeasurement("고해상도 정지컷 측정", measurePhoto);
element<HTMLButtonElement>("measure-upload").onclick = () => void runMeasurement("Core 업로드 지연 측정", measureUpload);

// 탭이 숨겨지면 카메라·센서를 멈추고, 화면이 다시 보여도 자동으로 켜지 않습니다.
function stopAll() {
  if (motionListening) stopMotion();
  void stopCamera();
}
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") stopAll();
});
window.addEventListener("pagehide", stopAll);
window.addEventListener("resize", showEnvironment);

showEnvironment();
setCameraControls(false);
refreshMotionDisplay();
