import "./style.css";
import "./audio-lab.css";
import { MicrophoneSession } from "./vad/microphone";
import type { MicrophoneState } from "./vad/microphone";
import { VadSession } from "./vad/vad";
import type { SpeechSegment, VadState } from "./vad/vad";
import { encodeMonoWav, float32ToPcm16 } from "./vad/wav";
import { PlaybackQueue } from "./playback/queue";
import type { PlaybackState } from "./playback/queue";
import { AudioReceiver, RECEIVER_LIMITS } from "./playback/receiver";
import type { ReceiverSnapshot, ReceiverState } from "./playback/receiver";
import { createMockClips, runMockScenario } from "./playback/mock";
import type { MockClip, MockScenario } from "./playback/mock";
import { setupFileVadLab } from "./file-vad-lab";
import { CoreAudioSocket } from "./playback/core-socket";
import { VisitSession } from "./visit-session";
import { setupTimingPanel } from "./playback/timing-panel";
import { SpeechInput } from "./playback/speech-input";

const element = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
const renderTimings = setupTimingPanel(element("events-heading").parentElement!);
const startButton = element<HTMLButtonElement>("mic-start");
const stopButton = element<HTMLButtonElement>("mic-stop");
const endWait = element<HTMLSelectElement>("vad-end-wait");
const minSpeech = element<HTMLSelectElement>("vad-min-speech");
const threshold = element<HTMLSelectElement>("vad-threshold");
const reviewEnabled = element<HTMLInputElement>("speech-review-enabled");
const reviewAccept = element<HTMLButtonElement>("speech-review-accept");
const reviewReject = element<HTMLButtonElement>("speech-review-reject");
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
// STT 미리 시작 사전 측정의 페이지 누적값. 기존 방식은 발화당 STT 1회다.
const earlyStt = { utterances: 0, points: 0, drafts: 0, wasted: 0, reused: 0, sttCalls: 0 };
let disposed = false;
let visit: VisitSession | null = null;
let microphoneState: MicrophoneState = "idle";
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
const receiverFiles = element<HTMLInputElement>("receiver-files");
const receiverStart = element<HTMLButtonElement>("receiver-start");
const receiverStop = element<HTMLButtonElement>("receiver-stop");
let mockController: AbortController | null = null;
let mockClips: MockClip[] | null = null;
const playbackLabels: Record<PlaybackState, string> = {
  idle: "대기", starting: "재생 준비 중", playing: "재생 중", paused: "판별 대기 · 일시정지", blocked: "음성 재생 버튼 대기", error: "재생 실패",
};
const playback = new PlaybackQueue({
  onChange(snapshot) {
    receiver.observePlaybackState(snapshot);
    element("playback-status").textContent = playbackLabels[snapshot.state];
    element("playback-current").textContent = snapshot.current?.label ?? "없음";
    element("playback-pending").textContent = String(snapshot.pending.length);
    element("playback-completed").textContent = String(snapshot.completedCount);
    playbackStart.disabled = snapshot.state !== "blocked" && (!!snapshot.current || !snapshot.pending.length);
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
  onEvent(type, item, at) {
    receiver.observePlaybackEvent(type, item, at);
    if (type === "error" && core.ready) {
      core.cancel();
      element("core-message").textContent = "응답을 재생하지 못해 재생을 중단했습니다. 재생 오류를 확인한 뒤 다시 질문하세요.";
    }
    const labels = { started: "시작", ended: "정상 완료", stopped: "중단·큐 비우기", error: "실패" };
    log(`구절 재생 ${labels[type]}${item ? ` · ${item.label}` : ""}`);
  },
});

const receiverLabels: Record<ReceiverState, string> = {
  idle: "대기", receiving: "수신 중", draining: "전송 종료 · 재생 중",
  completed: "재생 완료", cancelled: "취소됨", error: "수신·재생 오류",
};
function renderReceiver(snapshot: ReceiverSnapshot) {
  if (disposed) return;
  element("receiver-state").textContent = `${snapshot.paused ? "판별 대기 · " : ""}${receiverLabels[snapshot.state]}`;
  element("receiver-turn").textContent = snapshot.ref
    ? `${snapshot.ref.turnId} / ${snapshot.ref.artworkContextVersion}` : "없음";
  element("receiver-counts").textContent = `${snapshot.receivedCount} / ${snapshot.completedCount} / ${snapshot.totalPhrases ?? "미정"}`;
  element("receiver-dropped").textContent = String(snapshot.droppedCount);
  element("receiver-stop-ms").textContent = snapshot.stopHandlingMs === null ? "측정 전" : `${snapshot.stopHandlingMs.toFixed(1)} ms`;
  element("receiver-message").textContent = snapshot.error
    ?? (snapshot.lastDrop ? `마지막 폐기 사유: ${snapshot.lastDrop}`
      : snapshot.state === "idle" ? "모의 수신 시작을 누르세요. 마이크를 켜 두면 발화 시에도 중단합니다."
      : snapshot.state === "draining" ? "입력 전송은 끝났습니다. 남은 구절의 실제 재생 완료를 기다립니다."
      : receiverLabels[snapshot.state]);
  receiverStop.disabled = !mockController && !["receiving", "draining"].includes(snapshot.state);
  const timingLabels = { queued: "대기", playing: "재생", ended: "완료", stopped: "중단", error: "오류" };
  const milliseconds = (value: number | null) => value === null ? "—" : `${value.toFixed(1)} ms`;
  element<HTMLTableSectionElement>("receiver-timings").replaceChildren(...snapshot.timings.slice(-10).map(timing => {
    const row = document.createElement("tr");
    for (const value of [
      `${timing.index}: ${timing.label}`, timingLabels[timing.state],
      milliseconds(timing.receivedToStartMs), milliseconds(timing.playRequestToStartMs), milliseconds(timing.gapMs),
    ]) {
      const cell = document.createElement("td");
      cell.textContent = value;
      row.append(cell);
    }
    return row;
  }));
}

const receiver = new AudioReceiver(playback, {
  onChange(snapshot) {
    renderReceiver(snapshot);
    core.observeReceiverState(snapshot);
    speech.observeReceiverState(snapshot);
  },
  onSpeechStart(notice) {
    log(`로컬 출력 중단 · 발화 ${notice.clientUtteranceId} · 이전 턴 ${notice.interruptedTurn?.turnId ?? "없음"}`);
  },
});

const coreConnect = element<HTMLButtonElement>("core-connect");
const coreDisconnect = element<HTMLButtonElement>("core-disconnect");
const inputRetry = element<HTMLButtonElement>("input-retry");
function renderStartControls() {
  const visiting = visit?.active ?? false;
  coreConnect.disabled = visiting || !["idle", "error"].includes(microphoneState);
  coreDisconnect.disabled = !visiting || visit?.state === "stopping";
  inputRetry.hidden = !["input-stopping", "input-error", "recovering"].includes(visit?.state ?? "");
  inputRetry.disabled = visit?.state !== "input-error";
  startButton.disabled = visiting || !["idle", "error"].includes(microphoneState);
  stopButton.disabled = visiting || !["starting", "running"].includes(microphoneState);
  endWait.disabled = visiting || !["idle", "error"].includes(microphoneState);
  minSpeech.disabled = endWait.disabled;
  threshold.disabled = endWait.disabled;
}

const core = new CoreAudioSocket(receiver, {
  onTimings: renderTimings,
  onLog: log,
  onState(state, message, sessionId) {
    const labels = { idle: "미연결", connecting: "연결 중", ready: "연결됨", error: "연결 오류" };
    element("core-state").textContent = labels[state];
    element("core-session").textContent = sessionId ?? "없음";
    element("core-message").textContent = message;
    const visiting = visit?.active;
    visit?.observeCoreState(state, message);
    if (!visiting && (state === "idle" || state === "error")) stop("Core 연결을 종료해 마이크 입력도 중단했습니다.");
    log(`Core · ${labels[state]} · ${message}`);
  },
  onTranscript(text) {
    element("core-transcript").textContent = text || "전사 결과 없음";
    log(`STT · ${text || "전사 결과 없음"}`);
  },
  onError(message) {
    element("core-message").textContent = message;
    log(`Core 오류 · ${message}`);
  },
});

const speech = new SpeechInput(core, receiver, snapshot => {
  reviewEnabled.disabled = snapshot.state !== "idle";
  reviewAccept.disabled = snapshot.state !== "ready";
  reviewReject.disabled = snapshot.state === "idle";
  const messages = {
    idle: "모의 판별을 켜고 마이크 시작 → 모의 수신 시작 순서로 실행한 뒤 끼어들어 보세요.",
    recording: "해설 위치를 보존하고 발화를 수집합니다. Core에는 아직 질문을 보내지 않습니다.",
    ready: `발화 ${((snapshot.durationMs ?? 0) / 1000).toFixed(2)}초 수집 완료. 요청으로 처리할지, 해설을 이어 들을지 선택하세요.`,
    discarded: "입력을 폐기해 요청으로 처리할 수 없습니다. 해설 이어 듣기를 선택하거나 재생을 중단하세요.",
  };
  element("speech-review-message").textContent = messages[snapshot.state];
  log(`판별 모의 실험 · ${snapshot.state}`);
});

function stopOutput() {
  mockController?.abort();
  mockController = null;
  if (core.ready) core.cancel();
  else receiver.stop();
}

/** 사용자가 직접 누른 중단 버튼. 현재 Core 턴이 있으면 오류 아닌 중단으로 먼저 알린 뒤 출력을 멈춘다. */
function stopOutputByUser() {
  core.notifyStopped("user_stop");
  stopOutput();
}

function startMock() {
  if (disposed || document.visibilityState !== "visible") return;
  visit?.stop("모의 수신을 시작해 관람 연결을 종료했습니다.");
  fileVadLab.pause();
  stopOutput();
  previewPlayer.pause();
  mockClips ??= createMockClips();
  const controller = new AbortController();
  mockController = controller;
  const source = runMockScenario(receiver,
    element<HTMLSelectElement>("receiver-scenario").value as MockScenario,
    mockClips, controller.signal, log);
  let sourceError: string | null = null;
  void source.catch((error: unknown) => {
    if (mockController !== controller || controller.signal.aborted || disposed) return;
    receiver.stop();
    sourceError = error instanceof Error ? error.message : "모의 수신을 실행하지 못했습니다.";
    log(`모의 수신 실패 · ${sourceError}`);
  }).finally(() => {
    if (mockController !== controller || disposed) return;
    mockController = null;
    renderReceiver(receiver.snapshot);
    if (sourceError) element("receiver-message").textContent = sourceError;
  });
}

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
    endWait.disabled = !["idle", "error"].includes(state) || !!visit?.active;
    minSpeech.disabled = endWait.disabled;
    threshold.disabled = endWait.disabled;
    element("vad-status").textContent = vadLabels[state];
    element("vad-message").textContent = message;
    visit?.observeVadState(state, message);
    log(`VAD · ${vadLabels[state]} · ${message}`);
  },
  onProbability(probability) {
    probabilityMeter.value = probability;
    element("vad-score").textContent = probability.toFixed(2);
  },
  onSpeechStart() {
    log("발화 후보 감지 · 출력 유지");
  },
  onSpeechRealStart() {
    previewPlayer.pause();
    speech.start(reviewEnabled.checked);
    if (core.ready && speech.snapshot.state === "idle") element("core-transcript").textContent = "질문 전사 대기 중";
    log(speech.snapshot.state === "idle" ? "최소 발화 조건 충족 · 출력 중단 후 음성 입력 시작" : "최소 발화 조건 충족 · 해설 보류 후 판별 대기");
  },
  onSpeechEnd(segment) {
    segmentCount++;
    element("segment-count").textContent = String(segmentCount);
    element("segment-samples").textContent = segment.audio.length.toLocaleString("ko-KR");
    element("segment-duration").textContent = `${(segment.durationMs / 1000).toFixed(2)}초`;
    log(`발화 완료 #${segmentCount} · ${segment.audio.length} samples · ${segment.sampleRate} Hz · ${segment.durationMs.toFixed(0)} ms`);
    speech.end(segment);
    showPreview(segment);
  },
  onVADMisfire() {
    misfireCount++;
    element("misfire-count").textContent = String(misfireCount);
    log("짧은 오탐 폐기 · 출력 유지 · Core 입력 없음");
  },
  onSpeechDiscarded() {
    speech.discard();
    log("15초 상한 폐기 · 다음 발화를 계속 감지");
  },
  onEarlySttProbe(summary) {
    earlyStt.utterances++;
    earlyStt.points += summary.points;
    earlyStt.drafts += summary.drafts;
    earlyStt.wasted += summary.wasted;
    earlyStt.reused += summary.reused ? 1 : 0;
    earlyStt.sttCalls += summary.sttCalls;
    log(
      `STT 미리 시작 측정(전송 없음) · 0.5초 침묵 지점 ${summary.points}회 · 미리 보냄 ${summary.drafts} · 버림 ${summary.wasted}`
      + ` · 재사용 ${summary.reused ? "O" : "X"} · STT ${summary.sttCalls}회`
      + ` | 누적 발화 ${earlyStt.utterances} · 지점 ${earlyStt.points} · 재사용 ${earlyStt.reused} · 버림 ${earlyStt.wasted}`
      + ` · STT ${earlyStt.sttCalls}회(기존 ${earlyStt.utterances}회)`,
    );
  },
  onError(message) {
    // 추론 오류에서는 마이크 입력도 정리. 발화 상한은 VAD 내부에서 폐기 후 계속 감지한다.
    log(`VAD 오류 · ${message}`);
    if (!visit?.active) void microphone.stop("VAD를 계속 실행할 수 없어 마이크 입력을 종료했습니다.");
  },
  onLog: log,
});

const microphone = new MicrophoneSession({
  onChange(state, message, info) {
    microphoneState = state;
    const visiting = visit?.active;
    visit?.observeMicrophoneState(state, message);
    if (!visiting && (state === "stopping" || state === "idle" || state === "error")) {
      generation++;
      core.discardSpeech();
      void vad.stop();
    }
    element("mic-status").textContent = stateLabels[state];
    element("mic-message").textContent = message;
    renderStartControls();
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

visit = new VisitSession(core, microphone, vad, (state, message) => {
  if (disposed) return;
  const labels = {
    idle: "시작 전", starting: "준비 중", ready: "음성 입력 준비 완료", stopping: "정리 중", error: "관람 준비·연결 오류",
    "input-stopping": "관람 유지 · 입력 정리 중", "input-error": "관람 유지 · 입력 중단", recovering: "관람 유지 · 입력 복구 중",
  };
  element("visit-state").textContent = labels[state];
  element("visit-message").textContent = message;
  renderStartControls();
  log(`관람 · ${labels[state]} · ${message}`);
});

function resetCapture() {
  clearPreview();
  segmentCount = 0;
  misfireCount = 0;
  element("segment-count").textContent = "0";
  element("misfire-count").textContent = "0";
  element("segment-samples").textContent = "수집 전";
  element("segment-duration").textContent = "수집 전";
}

async function start() {
  resetCapture();
  const currentGeneration = ++generation;
  // 입력이 준비된 뒤 같은 stream/context를 VAD에 전달
  await microphone.start();
  if (disposed || currentGeneration !== generation) return;
  const input = microphone.getInput();
  if (input) {
    const [positive, negative] = threshold.value.split("/").map(Number);
    log(`VAD 설정 · 최소 발화 ${minSpeech.value}ms · 말끝 대기 ${endWait.value}ms · 임계값 ${threshold.value}`);
    await vad.start(input, Number(endWait.value), Number(minSpeech.value), { positive, negative });
  }
}

function stop(message?: string) {
  generation++;
  core.discardSpeech();
  // 콜백 무효화와 마이크 해제는 즉시 시작. 모델 로딩 완료를 기다리지 않음
  void vad.stop();
  void microphone.stop(message);
}

const fileVadLab = setupFileVadLab(() => {
  visit?.stop("녹음 파일을 비교하기 위해 관람 연결을 종료했습니다.");
  stopOutput();
  previewPlayer.pause();
  stop("녹음 파일을 비교하기 위해 마이크 입력을 종료했습니다.");
});

const listeners = new AbortController();
const options = { signal: listeners.signal };
for (const [button, accepted] of [[reviewAccept, true], [reviewReject, false]] as const) {
  button.addEventListener("click", () => {
    const id = speech.snapshot.id;
    if (id && document.visibilityState === "visible" && speech.resolve(id, accepted)) {
      log(accepted ? "모의 판별: 요청 O · 기존 해설 취소" : "모의 판별: 요청 X · 보존한 해설 이어 듣기");
    }
  }, options);
}
coreConnect.addEventListener("click", () => {
  if (document.visibilityState !== "visible" || visit?.active || !["idle", "error"].includes(microphoneState)) return;
  stopOutput();
  fileVadLab.pause();
  previewPlayer.pause();
  resetCapture();
  element("core-transcript").textContent = "아직 질문하지 않았습니다.";
  const protocol = location.protocol === "https:" ? "wss:" : "ws:";
  playback.prepare();
  visit?.start(`${protocol}//${location.host}/ws/session`);
}, options);
coreDisconnect.addEventListener("click", () => visit?.stop(), options);
inputRetry.addEventListener("click", () => {
  if (document.visibilityState === "visible") visit?.retryInput();
}, options);
receiverStart.addEventListener("click", startMock, options);
receiverStop.addEventListener("click", stopOutputByUser, options);
receiverFiles.addEventListener("change", () => {
  const files = Array.from(receiverFiles.files ?? []);
  receiverFiles.value = "";
  if (!files.length) return;
  const totalBytes = files.reduce((sum, file) => sum + file.size, 0);
  if (files.length > RECEIVER_LIMITS.maxItems || totalBytes > RECEIVER_LIMITS.maxBytes
    || files.some(file => !file.size || file.size > RECEIVER_LIMITS.maxPhraseBytes || !/\.wav$/i.test(file.name))) {
    element("receiver-files-info").textContent = `빈 파일이 아닌 WAV를 선택하세요. 파일당 10 MiB, 합계 ${RECEIVER_LIMITS.maxItems}개·32 MiB까지 사용할 수 있습니다. 기존 선택은 유지합니다.`;
    return;
  }
  stopOutput();
  files.sort((left, right) => left.name.localeCompare(right.name, "ko-KR", { numeric: true }));
  mockClips = files.map(file => ({ label: file.name, audio: new Blob([file], { type: "audio/wav" }) }));
  element("receiver-files-info").textContent = `${files.length}개 선택 · ${files.map(file => file.name).join(", ")}`;
}, options);
playbackFiles.addEventListener("change", () => {
  const files = Array.from(playbackFiles.files ?? []);
  playbackFiles.value = ""; // 같은 파일도 다시 선택할 수 있게 한다.
  if (!files.length) return;
  visit?.stop("로컬 WAV 재생으로 전환해 관람 연결을 종료했습니다.");
  stopOutput();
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
  fileVadLab.pause();
  previewPlayer.pause();
  if (playback.snapshot.state === "blocked") playback.retry();
  else playback.play();
}, options);
playbackStop.addEventListener("click", stopOutputByUser, options);
previewPlayer.addEventListener("play", () => {
  if (!previewUrl || previewPlayer.paused || document.visibilityState !== "visible") {
    previewPlayer.pause();
    return;
  }
  // 자기 녹음 확인용 정책. 실제 답변 재생의 끼어들기 정책과는 별개입니다.
  visit?.stop("녹음 다시 듣기로 전환해 관람 연결을 종료했습니다.");
  stopOutput();
  fileVadLab.pause();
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
  if (document.visibilityState === "visible" && !visit?.active) { fileVadLab.pause(); void start(); }
}, options);
stopButton.addEventListener("click", () => stop(), options);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") {
    visit?.stop("탭이 숨겨져 관람을 종료했습니다. 돌아온 뒤 관람 시작을 다시 누르세요.");
    fileVadLab.pause();
    stopOutput();
    previewPlayer.pause();
    stop("탭이 숨겨져 마이크 입력을 종료했습니다. 돌아온 뒤 직접 다시 시작하세요.");
  }
}, options);
window.addEventListener("pagehide", () => {
  visit?.stop("페이지를 벗어나 관람을 종료했습니다.");
  fileVadLab.pause();
  stopOutput();
  clearPreview();
  stop("페이지를 벗어나 마이크 입력을 종료했습니다.");
}, options);
renderStartControls();

if (import.meta.hot) {
  import.meta.hot.dispose(() => {
    disposed = true;
    generation++;
    listeners.abort();
    mockController?.abort();
    mockController = null;
    visit?.stop();
    core.dispose();
    receiver.dispose();
    playback.dispose();
    fileVadLab.dispose();
    clearPreview();
    void vad.dispose();
    void microphone.dispose();
  });
}
