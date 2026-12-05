<script def>
{ "navigationBarTitleText": "GTA 음성 질문" }
</script>

<script setup>
import { createAiuiVoiceClient } from '../../lib/aiui-voice-client.js';
import { createFrameUploader, httpBaseFromCoreWs } from '../../lib/frame-uploader.js';
import { createFrameCaptureLoop } from '../../lib/frame-capture-loop.js';
import { createAttentionFrameLoop, recognitionFetch } from '../../lib/attention-frame-loop.js';
import { captureJpeg, closeCamera } from '../../camera.js';
import { CORE_WS, METRICS_URL, INPUT_MODE, INCLUDE_TRANSCRIPT } from '../../config.js';
// Optional flags: an older config.js without them uses the measured final setting (no cue, early submit, hold 700 ms, stable 150 ms).
import * as config from '../../config.js';
const ACK_CUE = config.ACK_CUE === undefined ? false : config.ACK_CUE;
const EARLY_SUBMIT = config.EARLY_SUBMIT !== false;
const HOLD_FIRST_MS = Number.isFinite(config.HOLD_FIRST_MS) ? config.HOLD_FIRST_MS : 700;
const STABLE_MS = Number.isFinite(config.STABLE_MS) ? config.STABLE_MS : 150;
const FRAMES_ENABLED = config.FRAMES_ENABLED === true;
const VISION_ATTENTION = config.VISION_ATTENTION === true;
const SENSOR_HZ = 100;
const visionLabels = { idle: '대기', capturing: '촬영', stopped: '멈춤', error: '카메라 오류' };
// demo: artwork name top-left and one turn line at the bottom (for filming). debug: the full status screen.
const HUD_DEBUG = config.HUD_MODE === 'debug';

/** One short line for the demo HUD from the session/input/output/vision states. */
function turnPhase(ui) {
  if (ui.session === 'error') return '연결 오류 · 탭해서 다시 연결';
  if (ui.session !== 'ready') return '서버 연결 중';
  if (ui.input === 'starting') return '마이크 준비 중';
  if (ui.input === 'recording' || ui.input === 'recognized') return '듣는 중 · 탭해서 질문 보내기';
  if (ui.output === 'receiving' || ui.output === 'draining') return ui.auto ? '작품 해설 중' : '답변 중';
  if (ui.input === 'stopping' || ui.submitted) return '답변 준비 중';
  if (ui.vision === 'capturing') return '작품 보는 중';
  return '탭해서 질문하기';
}

const labels = { connecting: '서버 연결 중', ready: '연결됨', error: '오류', idle: '대기 중',
  starting: '마이크 준비 중', recording: '듣는 중 · 다시 탭해 제출', recognized: '인식 완료 · 탭해 제출',
  stopping: '입력 정리 중', blocked: '정리 확인 필요', receiving: '답변 받는 중', draining: '답변 듣는 중',
  completed: '답변 완료', cancelled: '중단됨' };

function createUuid() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
    const n = Math.floor(Math.random() * 16);
    return (c === 'x' ? n : (n & 3) | 8).toString(16);
  });
}

export default {
  data: { status: '연결 준비', inputStatus: '대기 중', outputStatus: '대기 중',
    transcript: '', sessionId: '', records: 0, metricStatus: '', frameStatus: '', mode: INPUT_MODE,
    sessionShort: '', artwork: '', visionStatus: VISION_ATTENTION ? '대기' : '상시',
    debug: HUD_DEBUG, phase: '서버 연결 중', turnNo: 0 },
  // Raw states behind the demo HUD line.
  ui: { session: 'connecting', input: 'idle', output: 'idle', vision: 'idle', submitted: false, auto: false },
  setPhase(changes) {
    Object.assign(this.ui, changes);
    const phase = turnPhase(this.ui);
    if (phase !== this.data.phase) this.setData({ phase });
  },
  onLoad() {
    if (!CORE_WS) { this.setData({ status: 'Core 주소를 설정해 주세요' }); return; }
    this.client = createAiuiVoiceClient({
      url: CORE_WS, inputMode: INPUT_MODE, includeTranscript: INCLUDE_TRANSCRIPT,
      ackCue: ACK_CUE, earlySubmit: EARLY_SUBMIT && INPUT_MODE === 'aiui_stt', holdFirstMs: HOLD_FIRST_MS, stableMs: STABLE_MS,
      recorder: INPUT_MODE === 'core_stt' ? wx.media.getRecorderManager() : undefined,
      createUtteranceId: createUuid,
      onChange: state => {
        // Device verification log: state transitions and errors only, never question text.
        console.log('[gta-state]', JSON.stringify({ at: Date.now(), part: state.part, state: state.state,
          outcome: state.outcome, error: state.error, session: state.part === 'session' ? state.sessionId : undefined,
          playback: state.playbackState, received: state.receivedCount, completed: state.completedCount,
          total: state.totalChunks, notification: state.notificationError }));
        const update = {};
        const label = labels[state.state] || state.state;
        if (state.part === 'session') {
          this.syncFrameSession();
          update.status = state.error ? '오류: ' + state.error : label;
          update.sessionId = state.sessionId || '';
          update.sessionShort = update.sessionId.slice(0, 8);
          if (!state.sessionId) update.artwork = '';
        } else {
          update[state.part + 'Status'] = state.error ? '오류: ' + state.error : label;
        }
        if (state.part === 'input' && state.outcome === 'submitted') update.inputStatus = '제출 완료';
        if (state.part === 'input' && state.text) update.transcript = state.text.slice(0, 70);
        this.setData(update);
        const ui = { [state.part]: state.error ? 'error' : state.state };
        if (state.part === 'input') {
          // Mic opening was slower with the camera/sensors busy (input_ready_ms 1.0 s voice-only vs 1.6–3 s with Vision):
          // Vision pauses while a question is being captured and resumes once the input is idle again.
          if (state.state === 'idle') this.resumeVision(); else this.pauseVision();
          if (state.state === 'recording' || state.state === 'starting') ui.submitted = false;
          if (state.outcome === 'submitted') { ui.submitted = true; ui.auto = false; this.setData({ turnNo: this.data.turnNo + 1 }); }
        }
        if (state.part === 'output') {
          // A turn whose audio starts without a submitted question is Core's auto commentary.
          if (state.state === 'receiving' && !this.ui.submitted && this.ui.output !== 'receiving') {
            ui.auto = true; this.setData({ turnNo: this.data.turnNo + 1 });
          }
          if (state.state === 'completed' || state.state === 'cancelled' || state.state === 'idle') { ui.submitted = false; ui.auto = false; }
        }
        this.setPhase(ui);
      },
      onTranscript: text => this.setData({ transcript: text.slice(0, 70) }),
      onError: message => {
        console.log('[gta-error]', JSON.stringify({ at: Date.now(), message }));
        this.setData({ status: '연결 또는 응답 오류 · 다시 연결해 주세요' });
        if (this.client && this.client.session.snapshot().state === 'error') this.setPhase({ session: 'error' });
      },
      onRecord: record => {
        console.log('[audio-metric]', JSON.stringify(record));
        this.setData({ records: this.client.metrics.records().filter(r => r.status !== 'pending').length });
        if (METRICS_URL) this.sendRecord(record).catch(() => this.setData({ metricStatus: '기록 전송 실패 · 저장 버튼으로 재시도' }));
      },
    });
    if (FRAMES_ENABLED) this.setupFrames();
    this.client.connect();
  },
  onShow() {
    this.hidden = false;
    if (this.client && this.client.session.snapshot().state === 'idle') this.client.connect();
    if (!this.visionPaused) { if (this.frameLoop) this.frameLoop.start(); this.startSensors(); }
  },
  pauseVision() {
    if (this.visionPaused || !this.frameLoop) return;
    this.visionPaused = true;
    this.stopSensors();
    this.frameLoop.stop();
    closeCamera();
  },
  resumeVision() {
    if (!this.visionPaused) return;
    this.visionPaused = false;
    if (this.hidden || !this.frameLoop) return;
    this.frameLoop.start();
    this.startSensors();
  },
  // Frames share the voice session over HTTP; no second WebSocket. Failures only change frameStatus.
  setupFrames() {
    const baseUrl = config.FRAME_HTTP_URL || httpBaseFromCoreWs(CORE_WS);
    if (!baseUrl) { this.setData({ frameStatus: 'no-http-url' }); return; }
    let shown = '';
    const show = status => {
      if (status === shown) return;
      shown = status;
      console.log('[gta-frame]', JSON.stringify({ at: Date.now(), status }));
      this.setData({ frameStatus: status });
    };
    const recognitions = VISION_ATTENTION ? recognitionFetch() : null;
    this.frames = createFrameUploader({ baseUrl, ...(recognitions ? { fetch: recognitions.fetch } : {}),
      onStatus: result => show([result.status, result.httpStatus || result.reason].filter(Boolean).join(' ')) });
    if (!VISION_ATTENTION) {
      this.frameLoop = createFrameCaptureLoop({ uploader: this.frames, captureJpeg,
        intervalMs: config.FRAME_INTERVAL_MS, onError: show });
      return;
    }
    // Vision: capture only while aiming (IMU gate) on the burst/follow schedule; Core still owns confirmation.
    this.frameLoop = createAttentionFrameLoop({ uploader: this.frames, captureJpeg, closeCamera,
      takeRecognition: recognitions.take, onError: show,
      onState: s => { this.setData({ visionStatus: visionLabels[s.state] || s.state }); this.setPhase({ vision: s.state }); },
      onResult: r => {
        console.log('[gta-vision]', JSON.stringify({ at: Date.now(), seq: r.seq, status: r.status,
          outcome: r.recognition.outcome, artwork: r.recognition.artworkId, sinceAimMs: r.sinceAimMs }));
        // Show a name only for RECOGNIZED; uncertain candidates looked like wrong answers (Probe 8).
        if (r.recognition.outcome === 'RECOGNIZED') this.setData({ artwork: String(r.recognition.title || r.recognition.artworkId).slice(0, 20) });
      } });
  },
  // Gyroscope drives the attention gate; the latest accelerometer reading rides along (walking detection).
  startSensors() {
    if (this.sensors || !this.frameLoop || typeof this.frameLoop.pushMotion !== 'function') return;
    this.sensors = [];
    const make = (Ctor, onReading) => {
      if (typeof Ctor === 'undefined') return;
      try {
        const sensor = new Ctor({ frequency: SENSOR_HZ });
        sensor.addEventListener('reading', () => onReading(sensor));
        sensor.start();
        this.sensors.push(sensor);
      } catch (e) { console.log('[gta-vision]', JSON.stringify({ at: Date.now(), error: 'sensor ' + String(e && e.message || e) })); }
    };
    make(typeof Accelerometer === 'undefined' ? undefined : Accelerometer, s => { this.lastAccel = { x: s.x, y: s.y, z: s.z }; });
    make(typeof Gyroscope === 'undefined' ? undefined : Gyroscope, s => {
      if (this.frameLoop) this.frameLoop.pushMotion(Date.now(), this.lastAccel || null, { x: s.x, y: s.y, z: s.z });
    });
  },
  stopSensors() {
    (this.sensors || []).forEach(sensor => { try { sensor.stop(); } catch { /* already stopped */ } });
    this.sensors = null;
  },
  syncFrameSession() {
    if (this.frames) this.frames.setSession(this.client.session.snapshot().sessionId);
  },
  onQuestion() {
    if (!this.client) return;
    const state = this.client.session.snapshot().state;
    if (state === 'error' || state === 'idle') { this.client.connect(); return; }
    if (state !== 'ready') return;
    // Free the camera before the microphone opens (the input state change would come a moment later).
    const input = this.client.input;
    if (input && input.snapshot().state === 'idle') this.pauseVision();
    // Start both operations inside the user gesture; do not await resume before microphone access.
    void this.client.prepare();
    void this.client.tap();
  },
  onCancel() { if (this.client) this.client.cancel(); },
  onStop() { if (this.client) this.client.stop(); },
  async sendRecord(record) {
    const response = await fetch(METRICS_URL, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(record) });
    if (!response.ok) throw new Error('Metric collector rejected record');
  },
  async onExport() {
    if (!this.client) return;
    if (!METRICS_URL) { console.log(this.client.exportMetrics()); this.setData({ metricStatus: '기록을 콘솔에 출력했습니다' }); return; }
    try {
      const records = this.client.metrics.records().filter(r => r.status !== 'pending');
      for (const record of records) await this.sendRecord(record);
      this.setData({ metricStatus: records.length + '건 저장 · 이력 교체 ' + this.client.metrics.evictedCount() + '건' });
    } catch { this.setData({ metricStatus: '저장 실패 · 수집기 연결을 확인해 주세요' }); }
  },
  onKeyDown(event) {
    if (event && event.code === 'Enter') {
      event.preventDefault(); if (!event.repeat) this.onQuestion();
    }
  },
  onKeyUp(event) { if (event && event.code === 'Enter') event.preventDefault(); },
  onVoiceWakeup(event) { if (event && event.keyword === 'assistant') event.preventDefault(); },
  onHide() {
    this.hidden = true;
    this.stopSensors();
    if (this.frameLoop) this.frameLoop.stop();
    closeCamera();
    if (this.frames) this.frames.setSession(null);
    if (this.client) this.client.disconnect();
  },
  onUnload() {
    this.stopSensors();
    if (this.frameLoop) this.frameLoop.stop();
    closeCamera();
    if (this.frames) this.frames.setSession(null);
    if (this.client) void this.client.dispose();
  },
};
</script>

<page>
  <view class="screen demo" ink:if="{{!debug}}">
    <text class="artwork">{{artwork}}</text>
    <view class="spacer"></view>
    <text class="phase">{{phase}}</text>
    <text class="meta">턴 {{turnNo}} · 비전 {{visionStatus}}</text>
  </view>
  <view class="screen" ink:if="{{debug}}">
    <text class="title">음성 질문 · {{mode}}</text>
    <text class="status">{{status}}</text>
    <text class="info">입력: {{inputStatus}}</text>
    <text class="info">출력: {{outputStatus}}</text>
    <text class="question">{{transcript}}</text>
    <button bindtap="onQuestion">질문 시작 / 제출 · 재연결</button>
    <view class="actions">
      <button bindtap="onCancel">입력 취소</button>
      <button bindtap="onStop">재생 중단</button>
      <button bindtap="onExport">기록 저장</button>
    </view>
    <text class="info">기록 {{records}}건 · {{metricStatus}}</text>
    <text class="info">세션 {{sessionShort}} · 작품 {{artwork}} · 비전 {{visionStatus}}</text>
  </view>
</page>

<style>
.screen { width: 480px; height: 352px; padding: 8px; background-color: #000000; color: #40ff5e; display: flex; flex-direction: column; }
.title { font-size: 20px; line-height: 28px; font-weight: bold; }
.status { font-size: 20px; line-height: 28px; margin-top: 8px; }
.question { font-size: 18px; line-height: 24px; height: 48px; margin-top: 8px; }
button { font-size: 16px; padding: 8px; margin-top: 8px; color: #40ff5e; background-color: #000000; border: 1px solid #40ff5e; }
.actions { display: flex; flex-direction: row; }
.actions button { margin-right: 8px; }
.info { font-size: 14px; line-height: 20px; margin-top: 8px; }
.artwork { font-size: 24px; line-height: 32px; font-weight: bold; }
.spacer { flex: 1; }
.phase { font-size: 20px; line-height: 28px; }
.meta { font-size: 14px; line-height: 20px; margin-top: 4px; }
</style>
