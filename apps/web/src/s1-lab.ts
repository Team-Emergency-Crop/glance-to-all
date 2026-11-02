import "./style.css";
import "./capture-lab.css";
import "./s1-lab.css";
import { centerRoi, computeFrameMetrics, type FrameMetrics, type Roi } from "./capture/frame-metrics";
import { DEG_TO_RAD, MotionGate, rotationMagnitude } from "./capture/motion";
import {
  estimateBlurPx,
  exposureSeconds,
  focalPxFromFov,
  glareFactor,
  pickBestIndex,
  scaleRoi,
  stillFrameScore,
} from "./capture/still-capture";

// S1 설정입니다. ROI·지표 축소 너비는 apps/vision/config/s1_quality.yaml과 같게 둡니다.
const ROI_FRACTION = 0.5;
const METRICS_MAX_WIDTH = 160;
// 정지 진입 후 버스트(S4 K장 초기값 3)와 전송 이미지(S0 실측으로 정한 시작값 960폭 q0.7)입니다.
const BURST_COUNT = 3;
const BURST_INTERVAL_MS = 200;
const SEND_WIDTH = 960;
const SEND_QUALITY = 0.7;
const ROI_PREVIEW_WIDTH = 640;
const MAX_HISTORY = 50;
// 영상 게이트 비교: Vision 영상 게이트가 가정하는 5fps 안팎으로 보냅니다.
const IMAGE_INTERVAL_MS = 200;
const IMAGE_WIDTH = 640;
const IMAGE_QUALITY = 0.8;
const MAX_IMAGE_PAIRS = 20_000;
// 자이로 판정이 바뀐 시점 앞뒤 이 시간 안의 비교는 '전환 구간'으로 보고 안정 구간 일치율에서 뺍니다.
const TRANSITION_MARGIN_MS = 600;

type ImageGateResult = {
  t: number;
  gyroState: string;
  gyroRms: number;
  imageState: string;
  source: string;
  speed: number | null;
  response: number | null;
};

type DetectionResult = {
  model: string;
  frame: [number, number];
  detections: Array<{ box: [number, number, number, number]; conf: number; centrality: number; size_weight: number; score: number }>;
  target_index: number | null;
  crop_box: [number, number, number, number] | null;
  outcome: "TARGET" | "NO_ARTWORK";
  // S5: 타깃 크롭과 작품 DB의 작품별 최고 유사도 상위 목록. 타깃이 없거나 임베딩 모델이 없으면 null.
  matches: Array<{ artwork_key: string; score: number }> | null;
  // S6: Vision이 Core로 보낼 판정. 임베딩 모델이 없으면 null.
  decision: {
    outcome: "RECOGNIZED" | "UNCERTAIN" | "UNKNOWN" | "NO_ARTWORK";
    reason: string;
    margin: number | null;
    selected: { artwork_key: string; artwork_id: string; title: string | null } | null;
  } | null;
  embedding_model: string | null;
  detect_ms: number;
  embed_ms: number | null;
  elapsed_ms: number;
};

type WakeLockHandle = { release(): Promise<void> };
type WakeLockApi = { request(type: "screen"): Promise<WakeLockHandle> };
type MotionPermission = { requestPermission?: () => Promise<"granted" | "denied"> };
type TrackSettings = MediaTrackSettings & { exposureTime?: number; focusMode?: string };

type BurstFrame = {
  canvas: HTMLCanvasElement;
  roi: Roi;
  metrics: FrameMetrics;
  rms: number;
  glare: number;
  blurPx: number | null;
  score: number;
};

const element = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
const video = element<HTMLVideoElement>("preview");
const startButton = element<HTMLButtonElement>("start");
const stopButton = element<HTMLButtonElement>("stop");
const thresholdInput = element<HTMLInputElement>("threshold");
const holdInput = element<HTMLInputElement>("hold");
const fovInput = element<HTMLInputElement>("fov");
const sentCanvas = element<HTMLCanvasElement>("sent-canvas");
const roiCanvas = element<HTMLCanvasElement>("roi-canvas");
const cropCanvas = element<HTMLCanvasElement>("crop-canvas");
// S3 크롭에서 화면 밖은 서버(targeting.pad_value)와 같은 회색으로 채웁니다.
const CROP_PAD = "rgb(114, 114, 114)";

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

// ---------------------------------------------------------------- 상태
let stream: MediaStream | null = null;
let track: MediaStreamTrack | null = null;
let wakeLock: WakeLockHandle | null = null;
let displayTimer: number | null = null;
const gate = new MotionGate();
let previousState = gate.state;
let candidateSince: number | null = null; // RMS가 임계값 이하로 들어온 시각 (유지 진행률 표시용)
let stillEnteredAt: number | null = null;
let lastSampleTime = 0;
let bursting = false;
let frameSeq = 0;
const history: unknown[] = [];
let imageActive = false;
let imageSession = "";
let imageConfig: unknown = null;
let latestImage: ImageGateResult | null = null;
const EMPTY_IMAGE_STATS = { compared: 0, agree: 0, gyroStillImageMoving: 0, gyroMovingImageStill: 0, steadyCompared: 0, steadyAgree: 0 };
const imageStats = { ...EMPTY_IMAGE_STATS };
const gyroChangeTimes: number[] = [];
const pendingComparisons: Array<{ t: number; agree: boolean }> = [];
const imagePairs: Array<[t: number, gyroRms: number, gyroState: string, speed: number | null, response: number | null, imageState: string]> = [];
const imageCanvas = document.createElement("canvas");
const imageServerInput = element<HTMLInputElement>("image-server");
const imageToggle = element<HTMLButtonElement>("image-toggle");
const detectToggle = element<HTMLButtonElement>("detect-toggle");
let detectActive = false;
const metricsCanvas = document.createElement("canvas");
const metricsContext = metricsCanvas.getContext("2d", { willReadFrequently: true });

// ---------------------------------------------------------------- 시작·종료
async function start() {
  if (stream) return;
  if (!navigator.mediaDevices?.getUserMedia) {
    setText("message", "이 주소에서는 카메라를 쓸 수 없습니다. https 또는 localhost로 여세요.");
    return;
  }
  startButton.disabled = true;
  try {
    const permission = (globalThis as unknown as { DeviceMotionEvent?: MotionPermission }).DeviceMotionEvent?.requestPermission;
    if (typeof permission === "function" && (await permission()) !== "granted") throw new Error("모션 센서 권한이 거부되었습니다.");
    stream = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: { ideal: "environment" }, width: { ideal: 1920 }, height: { ideal: 1080 }, frameRate: { ideal: 30 } },
      audio: false,
    });
    track = stream.getVideoTracks()[0];
    track.addEventListener("ended", () => void stop());
    video.srcObject = stream;
    await video.play();
    applyGateOptions();
    gate.reset();
    previousState = gate.state;
    candidateSince = null;
    stillEnteredAt = null;
    window.addEventListener("devicemotion", onDeviceMotion);
    displayTimer = window.setInterval(refreshLive, 100);
    stopButton.disabled = false;
    imageToggle.disabled = false;
    setText("message", "폰을 작품 쪽으로 향하고 가만히 두면 정지 캡처가 실행됩니다.");
    await acquireWakeLock();
    log(`시작 · ${trackSummary()}`);
    window.setTimeout(() => {
      if (stream && lastSampleTime === 0) setText("message", "DeviceMotion 이벤트가 오지 않습니다. 이 브라우저에서 센서가 막혀 있을 수 있습니다.");
    }, 2000);
  } catch (error) {
    await stop();
    setText("message", `시작하지 못했습니다: ${errorText(error)}`);
    log(`시작 실패: ${errorText(error)}`);
  }
}

async function stop() {
  const wasRunning = stream !== null;
  stopImageGate();
  imageToggle.disabled = true;
  window.removeEventListener("devicemotion", onDeviceMotion);
  if (displayTimer !== null) window.clearInterval(displayTimer);
  displayTimer = null;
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
  setText("gate-state", "시작 전");
  element("hold-bar").style.width = "0";
  if (wasRunning) log("종료");
}

async function acquireWakeLock() {
  const api = (navigator as unknown as { wakeLock?: WakeLockApi }).wakeLock;
  if (!api) return log("Wake Lock 미지원: 화면이 꺼질 수 있습니다.");
  wakeLock = await api.request("screen").catch((error) => {
    log(`Wake Lock 실패: ${errorText(error)}`);
    return null;
  });
}

function settings(): TrackSettings {
  return (track?.getSettings() ?? {}) as TrackSettings;
}

function trackSummary() {
  const current = settings();
  const exposure = exposureSeconds(current.exposureTime);
  const fps = current.frameRate === undefined ? "?" : current.frameRate.toFixed(0);
  return `${current.width ?? "?"}×${current.height ?? "?"} · ${fps} fps · 노출 ${exposure === null ? "미확인" : `${(exposure * 1000).toFixed(1)} ms`}`;
}

function applyGateOptions() {
  try {
    gate.configure({ thresholdRadPerSec: Number(thresholdInput.value), stillHoldMs: Number(holdInput.value) });
  } catch (error) {
    setText("message", errorText(error));
  }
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
  if (gate.rms <= gate.options.thresholdRadPerSec) candidateSince ??= time;
  else candidateSince = null;

  if (state === "STILL" && previousState !== "STILL") {
    stillEnteredAt = time;
    log(`정지 진입 · RMS ${gate.rms.toFixed(4)} rad/s`);
    // 정지 구간마다 한 번만 캡처합니다. 다시 움직였다가 멈추면 새로 캡처합니다.
    if (!bursting) void runBurst();
  } else if (state === "MOVING" && previousState === "STILL") {
    stillEnteredAt = null;
    log("이동 감지");
  }
  if (state !== previousState) {
    gyroChangeTimes.push(time);
    if (gyroChangeTimes.length > 200) gyroChangeTimes.shift();
  }
  previousState = state;
}

function refreshLive() {
  const still = gate.state === "STILL";
  setText("gate-state", still ? "정지 (STILL)" : "이동 (MOVING)");
  setText("live-rms", `${gate.rms.toFixed(4)} rad/s (임계 ${gate.options.thresholdRadPerSec})`);
  const hold = gate.options.stillHoldMs;
  const progress = candidateSince === null ? 0 : hold === 0 ? 1 : Math.min(1, (lastSampleTime - candidateSince) / hold);
  element("hold-bar").style.width = `${(progress * 100).toFixed(0)}%`;
  setText("live-still", still && stillEnteredAt !== null ? `${((lastSampleTime - stillEnteredAt + hold) / 1000).toFixed(1)} 초` : "–");
  setText("live-track", trackSummary());
}

// ---------------------------------------------------------------- 영상 게이트 비교
function imageServer() {
  return imageServerInput.value.replace(/\/+$/, "");
}

async function startImageGate() {
  if (imageActive || !stream) return;
  imageToggle.disabled = true;
  try {
    const response = await fetch(`${imageServer()}/health`);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    imageConfig = (await response.json()).config ?? null;
  } catch (error) {
    imageToggle.disabled = false;
    setText("image-state", "연결 실패");
    log(`영상 게이트 서버 연결 실패: ${errorText(error)} (서버 실행과 adb reverse tcp:8765 tcp:8765 확인)`);
    return;
  }
  imageSession = `s1-lab-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
  Object.assign(imageStats, EMPTY_IMAGE_STATS);
  pendingComparisons.length = 0;
  imagePairs.length = 0;
  latestImage = null;
  imageActive = true;
  imageToggle.textContent = "영상 게이트 중지";
  imageToggle.disabled = false;
  log(`영상 게이트 연결 · ${JSON.stringify(imageConfig)}`);
  void imageLoop();
}

function stopImageGate() {
  if (!imageActive) return;
  imageActive = false;
  imageToggle.textContent = "영상 게이트 연결";
  setText("image-state", "연결 안 함");
  log(`영상 게이트 중지 · 비교 ${imageStats.compared}건`);
}

async function imageLoop() {
  while (imageActive && stream) {
    const started = performance.now();
    try {
      await sendImageFrame();
    } catch (error) {
      log(`영상 게이트 오류: ${errorText(error)}`);
      stopImageGate();
      return;
    }
    const wait = IMAGE_INTERVAL_MS - (performance.now() - started);
    if (wait > 0) await sleep(wait);
  }
}

async function sendImageFrame() {
  const sourceWidth = video.videoWidth;
  if (sourceWidth === 0) return;
  const width = Math.min(IMAGE_WIDTH, sourceWidth);
  imageCanvas.width = width;
  imageCanvas.height = Math.round((video.videoHeight * width) / sourceWidth);
  imageCanvas.getContext("2d")!.drawImage(video, 0, 0, imageCanvas.width, imageCanvas.height);
  // 촬영 시각과 그 순간의 자이로 판정을 함께 남깁니다. (performance.now와 DeviceMotion timeStamp는 같은 시계)
  const t = performance.now();
  const gyroState = lastSampleTime > 0 ? gate.state : "NO_GYRO";
  const gyroRms = gate.rms;
  const blob = await toJpeg(imageCanvas, IMAGE_QUALITY);
  const response = await fetch(`${imageServer()}/frames?session=${imageSession}&t=${t.toFixed(1)}`, {
    method: "POST",
    headers: { "Content-Type": "image/jpeg" },
    body: blob,
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const body = await response.json();
  if (!imageActive) return;
  latestImage = {
    t,
    gyroState,
    gyroRms,
    imageState: body.motion_state,
    source: body.motion_source,
    speed: body.image_speed ?? null,
    response: body.image_response ?? null,
  };
  // 첫 프레임처럼 영상 근거가 없거나(source=none) 자이로가 없으면 비교에서 뺍니다.
  if (latestImage.source === "image" && gyroState !== "NO_GYRO") {
    imageStats.compared++;
    if (gyroState === latestImage.imageState) imageStats.agree++;
    else if (gyroState === "STILL") imageStats.gyroStillImageMoving++;
    else imageStats.gyroMovingImageStill++;
    pendingComparisons.push({ t, agree: gyroState === latestImage.imageState });
  }
  settleComparisons(t);
  if (imagePairs.length < MAX_IMAGE_PAIRS) {
    imagePairs.push([
      round(t, 1),
      round(gyroRms, 5),
      gyroState,
      latestImage.speed === null ? null : round(latestImage.speed, 5),
      latestImage.response === null ? null : round(latestImage.response, 4),
      latestImage.imageState,
    ]);
  }
  refreshImage();
}

// 비교 시각 이후의 자이로 전환까지 알아야 하므로, TRANSITION_MARGIN_MS가 지난 비교부터 안정 구간 여부를 확정합니다.
function settleComparisons(now: number) {
  while (pendingComparisons.length > 0 && pendingComparisons[0].t <= now - TRANSITION_MARGIN_MS) {
    const { t, agree } = pendingComparisons.shift()!;
    if (gyroChangeTimes.some((change) => Math.abs(change - t) <= TRANSITION_MARGIN_MS)) continue;
    imageStats.steadyCompared++;
    if (agree) imageStats.steadyAgree++;
  }
}

function refreshImage() {
  if (!latestImage) return;
  const label = latestImage.source === "none" ? "판정 대기" : latestImage.imageState === "STILL" ? "정지 (STILL)" : "이동 (MOVING)";
  setText("image-state", label);
  setText("image-speed", latestImage.speed === null ? "–" : latestImage.speed.toFixed(4));
  setText("image-response", latestImage.response === null ? "–" : latestImage.response.toFixed(3));
  const { compared, agree, gyroStillImageMoving, gyroMovingImageStill, steadyCompared, steadyAgree } = imageStats;
  const percent = (part: number, whole: number) => `${((part / whole) * 100).toFixed(0)}%`;
  setText(
    "image-agree",
    compared === 0
      ? "비교 대기"
      : `전체 ${percent(agree, compared)} (${compared}건) · 전환 구간 제외 ${steadyCompared === 0 ? "대기" : `${percent(steadyAgree, steadyCompared)} (${steadyCompared}건)`} · 자이로만 정지 ${gyroStillImageMoving} · 영상만 정지 ${gyroMovingImageStill}`,
  );
}

// ---------------------------------------------------------------- 정지 캡처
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

  const rms = gate.rms;
  const exposure = exposureSeconds(settings().exposureTime);
  const fov = Number(fovInput.value);
  const blurPx = exposure === null || !(fov > 0 && fov < 180) ? null : estimateBlurPx(rms, exposure, focalPxFromFov(width, fov));
  return {
    canvas,
    roi,
    metrics,
    rms,
    glare: glareFactor(metrics.satRatio),
    blurPx,
    score: stillFrameScore(metrics.sharpness, metrics.satRatio),
  };
}

async function runBurst() {
  bursting = true;
  const frames: BurstFrame[] = [];
  setText("capture-status", "정지 캡처 중…");
  try {
    for (let index = 0; index < BURST_COUNT; index++) {
      if (index > 0) await sleep(BURST_INTERVAL_MS);
      if (!stream) return;
      if (gate.state !== "STILL") {
        setText("capture-status", `캡처 중 움직임이 감지되어 취소했습니다. (${frames.length}/${BURST_COUNT}장)`);
        log("버스트 취소: 이동 감지");
        return;
      }
      frames.push(grabFrame());
    }
    await showResult(frames);
  } catch (error) {
    setText("capture-status", `캡처 실패: ${errorText(error)}`);
    log(`캡처 실패: ${errorText(error)}`);
  } finally {
    bursting = false;
  }
}

function toJpeg(canvas: HTMLCanvasElement, quality: number) {
  return new Promise<Blob>((resolve, reject) => {
    canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("JPEG 인코딩 실패"))), "image/jpeg", quality);
  });
}

const round = (value: number, digits: number) => Number(value.toFixed(digits));

async function showResult(frames: BurstFrame[]) {
  const bestIndex = pickBestIndex(frames.map((frame) => frame.score));
  const best = frames[bestIndex];
  const source = best.canvas;

  // 전송 이미지: 원본을 SEND_WIDTH로 축소한 JPEG입니다. crop_roi는 전송 이미지 좌표로 함께 보냅니다.
  const sendWidth = Math.min(SEND_WIDTH, source.width);
  const sendHeight = Math.round((source.height * sendWidth) / source.width);
  sentCanvas.width = sendWidth;
  sentCanvas.height = sendHeight;
  const sentContext = sentCanvas.getContext("2d")!;
  sentContext.drawImage(source, 0, 0, sendWidth, sendHeight);
  const blob = await toJpeg(sentCanvas, SEND_QUALITY);
  const sentRoi = scaleRoi(best.roi, source.width, sendWidth);
  sentContext.strokeStyle = "#ffd166";
  sentContext.lineWidth = Math.max(2, Math.round(sendWidth / 240));
  sentContext.setLineDash([12, 8]);
  sentContext.strokeRect(sentRoi.x, sentRoi.y, sentRoi.width, sentRoi.height);

  const previewWidth = Math.min(ROI_PREVIEW_WIDTH, best.roi.width);
  roiCanvas.width = previewWidth;
  roiCanvas.height = Math.round((best.roi.height * previewWidth) / best.roi.width);
  roiCanvas.getContext("2d")!.drawImage(source, best.roi.x, best.roi.y, best.roi.width, best.roi.height, 0, 0, roiCanvas.width, roiCanvas.height);

  element("burst-rows").replaceChildren(
    ...frames.map((frame, index) => {
      const row = document.createElement("tr");
      if (index === bestIndex) row.className = "best";
      const cells = [
        `${index + 1}${index === bestIndex ? " ★" : ""}`,
        frame.rms.toFixed(4),
        frame.metrics.sharpness.toFixed(1),
        `${(frame.metrics.satRatio * 100).toFixed(1)}%`,
        frame.metrics.brightness.toFixed(0),
        frame.glare.toFixed(2),
        frame.blurPx === null ? "–" : `${frame.blurPx.toFixed(2)} px`,
        frame.score.toFixed(1),
      ];
      for (const text of cells) {
        const cell = document.createElement("td");
        cell.textContent = text;
        row.append(cell);
      }
      return row;
    }),
  );

  const current = settings();
  const exposure = exposureSeconds(current.exposureTime);
  frameSeq += 1;
  const payload = {
    frame_seq: frameSeq,
    captured_at: new Date().toISOString(),
    image: { mime: "image/jpeg", width: sendWidth, height: sendHeight, bytes: blob.size, quality: SEND_QUALITY },
    crop_roi: sentRoi,
    source_frame: { width: source.width, height: source.height, crop_roi: best.roi },
    motion: {
      state: "STILL",
      source: "gyro",
      gyro_rms: round(best.rms, 5),
      threshold: gate.options.thresholdRadPerSec,
      still_hold_ms: gate.options.stillHoldMs,
    },
    quality: {
      sharpness: round(best.metrics.sharpness, 2),
      sat_ratio: round(best.metrics.satRatio, 4),
      brightness: round(best.metrics.brightness, 1),
      glare_factor: round(best.glare, 3),
      blur_px_est: best.blurPx === null ? null : round(best.blurPx, 2),
      score: round(best.score, 2),
    },
    burst: { count: frames.length, interval_ms: BURST_INTERVAL_MS, best_index: bestIndex },
    camera: {
      exposure_ms: exposure === null ? null : round(exposure * 1000, 2),
      focus_mode: current.focusMode ?? null,
      fov_deg_estimate: Number(fovInput.value),
    },
  };
  // 영상 게이트·S2 검출 결과는 전송 데이터가 아니라 확인용으로만 기록합니다.
  const imageAtCapture = imageActive && latestImage ? { ...latestImage, t: round(latestImage.t, 1) } : null;
  const detection = detectActive ? await detectCapture(blob, source, source.width / sendWidth) : null;
  history.push({ payload, image_gate_at_capture: imageAtCapture, detection });
  if (history.length > MAX_HISTORY) history.shift();
  setText("payload", JSON.stringify(payload, null, 2));
  const imageNote = imageAtCapture ? ` · 영상 판정 ${imageAtCapture.source === "none" ? "대기" : imageAtCapture.imageState}` : "";
  setText("capture-status", `캡처 #${frameSeq} 완료 · ${frames.length}장 중 ${bestIndex + 1}번 선택 · 전송 이미지 ${(blob.size / 1024).toFixed(0)} KB${imageNote}`);
  log(`캡처 #${frameSeq} · 선명도 ${best.metrics.sharpness.toFixed(0)} · 포화 ${(best.metrics.satRatio * 100).toFixed(1)}%`);
}

// ---------------------------------------------------------------- S2 검출 확인
// 정지 캡처의 전송 이미지(Vision이 받을 그대로)를 확인용 서버의 S2 검출·S3 선택에 보내고 결과를 그립니다.
// source는 원본 해상도 캔버스, scale은 원본 픽셀 / 전송 이미지 픽셀입니다(크롭 미리보기를 선명하게 보려고 원본에서 자릅니다).
async function detectCapture(blob: Blob, source: HTMLCanvasElement, scale: number): Promise<DetectionResult | null> {
  setText("detect-status", "S2·S3 실행 중…");
  try {
    const response = await fetch(`${imageServer()}/detect`, { method: "POST", headers: { "Content-Type": "image/jpeg" }, body: blob });
    const body = await response.json();
    if (!response.ok) throw new Error(body.error ?? `HTTP ${response.status}`);
    const result = body as DetectionResult;
    drawDetections(result);
    drawCrop(result, source, scale);
    const target = result.target_index === null ? null : result.detections[result.target_index];
    const summary = target
      ? `S3 타깃 conf ${target.conf.toFixed(2)} · 중심성 ${target.centrality.toFixed(2)} · 점수 ${target.score.toFixed(2)}`
      : "S3 타깃 없음 → NO_ARTWORK";
    const search = result.matches
      ? ` · S5 ${result.matches.slice(0, 3).map((m) => `${m.artwork_key} ${m.score.toFixed(2)}`).join(", ")}`
      : "";
    const decision = result.decision;
    const verdict = decision
      ? ` · S6 ${decision.outcome}${decision.selected ? ` ${decision.selected.artwork_id} ${decision.selected.title ?? ""}` : ` (${decision.reason})`}`
      : "";
    setText("detect-status", `S2 검출 ${result.detections.length}개 · ${summary}${search}${verdict} · Mac 처리 ${result.elapsed_ms.toFixed(0)} ms · ${result.model}`);
    log(`S2 ${result.detections.length}개 · ${summary}${search}${verdict} · ${result.elapsed_ms.toFixed(0)} ms`);
    return result;
  } catch (error) {
    setText("detect-status", `S2·S3 실패: ${errorText(error)} (서버 실행과 adb reverse tcp:8765 tcp:8765 확인)`);
    log(`S2·S3 실패: ${errorText(error)}`);
    return null;
  }
}

function drawDetections(result: DetectionResult) {
  const context = sentCanvas.getContext("2d")!;
  const line = Math.max(2, Math.round(sentCanvas.width / 240));
  context.setLineDash([]);
  context.font = `${line * 7}px sans-serif`;
  result.detections.forEach((detection, index) => {
    const [x1, y1, x2, y2] = detection.box;
    const isTarget = index === result.target_index;
    context.strokeStyle = isTarget ? "#ff2d95" : "#22c55e";
    context.lineWidth = isTarget ? line * 2 : line;
    context.strokeRect(x1, y1, x2 - x1, y2 - y1);
    context.fillStyle = context.strokeStyle;
    context.fillText(`${detection.conf.toFixed(2)} / ${detection.score.toFixed(2)}`, x1 + line, Math.max(line * 7, y1 - line));
  });
}

function drawCrop(result: DetectionResult, source: HTMLCanvasElement, scale: number) {
  const context = cropCanvas.getContext("2d")!;
  context.fillStyle = CROP_PAD;
  context.fillRect(0, 0, cropCanvas.width, cropCanvas.height);
  if (!result.crop_box) return;
  // 크롭 영역 중 화면 안쪽만 원본에서 옮기고, 나머지는 회색으로 둡니다(서버 crop_square와 같은 모양).
  const [x1, y1, x2, y2] = result.crop_box.map((value) => value * scale);
  const sx = Math.max(0, x1);
  const sy = Math.max(0, y1);
  const sw = Math.min(source.width, x2) - sx;
  const sh = Math.min(source.height, y2) - sy;
  if (sw <= 0 || sh <= 0) return;
  const k = cropCanvas.width / (x2 - x1);
  context.drawImage(source, sx, sy, sw, sh, (sx - x1) * k, (sy - y1) * k, sw * k, sh * k);
}

function toggleDetect() {
  detectActive = !detectActive;
  detectToggle.textContent = detectActive ? "S2·S3 끄기" : "S2·S3 켜기";
  setText("detect-status", detectActive ? "S2·S3 켜짐 · 다음 정지 캡처부터 실행합니다." : "S2·S3 꺼짐");
  log(detectActive ? "S2·S3 켜기" : "S2·S3 끄기");
}

// ---------------------------------------------------------------- 기록 저장
function exportHistory() {
  const report = {
    generatedAt: new Date().toISOString(),
    userAgent: navigator.userAgent,
    track: track ? settings() : null,
    gyroGate: gate.options,
    captures: history,
    imageGate: {
      config: imageConfig,
      stats: imageStats,
      pairsColumns: ["t_ms", "gyro_rms", "gyro_state", "image_speed", "image_response", "image_state"],
      pairs: imagePairs,
    },
  };
  const url = URL.createObjectURL(new Blob([JSON.stringify(report, null, 2)], { type: "application/json" }));
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = `s1-lab-${new Date().toISOString().replace(/[:.]/g, "-")}.json`;
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
  log(`캡처 기록 JSON 저장 · 캡처 ${history.length}건 · 영상 비교 ${imagePairs.length}건`);
}

// ---------------------------------------------------------------- 연결
startButton.onclick = () => void start();
stopButton.onclick = () => void stop();
thresholdInput.onchange = applyGateOptions;
holdInput.onchange = applyGateOptions;
element<HTMLButtonElement>("export").onclick = exportHistory;
imageToggle.onclick = () => (imageActive ? stopImageGate() : void startImageGate());
detectToggle.onclick = toggleDetect;
// 탭이 숨겨지면 카메라·센서를 멈추고, 다시 보여도 자동으로 켜지 않습니다.
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") void stop();
});
window.addEventListener("pagehide", () => void stop());
