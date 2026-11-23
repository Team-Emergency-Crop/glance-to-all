import { AudioReceiver, RECEIVER_LIMITS } from "./receiver.ts";
import type { AudioTurnRef, ReceiverSnapshot } from "./receiver.ts";
import type { SpeechSegment } from "../vad/vad.ts";
import { float32ToPcm16 } from "../vad/wav.ts";
import { MAX_UTTERANCE_MS, VAD_SAMPLE_RATE } from "../vad/settings.ts";

const MAX_HEADER_BYTES = 4096;
const MAX_EVENT_BYTES = 64 * 1024;
const MAX_INPUT_BYTES = VAD_SAMPLE_RATE * 2 * MAX_UTTERANCE_MS / 1000;
const decoder = new TextDecoder("utf-8", { fatal: true });
const id = (value: unknown): value is string => typeof value === "string" && value.length > 0 && value.length <= 128;
const integer = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) >= 0;

/** whole이 prefix로 시작하는지 바이트 단위로 비교한다. */
function startsWith(whole: ArrayBuffer, prefix: ArrayBuffer): boolean {
  if (prefix.byteLength > whole.byteLength) return false;
  const a = new Uint8Array(whole, 0, prefix.byteLength);
  const b = new Uint8Array(prefix);
  for (let index = 0; index < b.length; index++) if (a[index] !== b[index]) return false;
  return true;
}

/** candidate_result.timings의 STT 대기 기록을 로그용으로 줄인다. 값이 없거나 형식이 다르면 빈 문자열. */
function sttSummary(value: unknown, drafted: boolean): string {
  if (!value || typeof value !== "object" || Array.isArray(value)) return "";
  const record = value as Record<string, unknown>;
  const parts = (["stt_ms", "stt_wait_ms", "stt_drafts", "stt_drafts_wasted"] as const)
    .filter(key => typeof record[key] === "number" && Number.isFinite(record[key]))
    .map(key => `${key}=${record[key]}`);
  if (drafted) parts.push("draft 전송");
  return parts.length ? ` · ${parts.join(" ")}` : "";
}

function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Core 메시지 객체가 올바르지 않습니다.");
  return value as Record<string, unknown>;
}

export const SERVER_TIMING_KEYS = ["stt_ms", "rag_first_text_ms", "first_phrase_ms", "tts_first_ms", "tts_first_chunk_ms", "tts_ms", "server_first_audio_ms", "server_elapsed_ms"] as const;
export type ServerTimings = Partial<Record<typeof SERVER_TIMING_KEYS[number], number>>;

function readTimings(value: unknown): ServerTimings {
  if (value == null) return {};
  const record = object(value);
  const result: ServerTimings = {};
  for (const key of SERVER_TIMING_KEYS) {
    const duration = record[key];
    if (duration === undefined) continue;
    if (typeof duration !== "number" || !Number.isFinite(duration) || duration < 0) {
      throw new Error("Core 시간 측정값이 올바르지 않습니다.");
    }
    result[key] = duration;
  }
  return result;
}

export interface TurnTimingSnapshot {
  sessionId: string;
  turnId: string;
  artworkId: string | null;
  trigger: "user_speech" | "auto_commentary";
  status: "running" | "completed" | "cancelled" | "error" | "disconnected";
  server: ServerTimings;
  firstAudioMs?: number;
  firstPlaybackMs?: number;
  receiveToPlayMs?: number;
  /** 수신해 재생 큐에 넣은 WAV 수. */
  wavCount?: number;
  /** 청크 사이 최대 공백. 버퍼 부족으로 재개하면 시작 여유 30ms 이상으로 나타난다. */
  maxGapMs?: number;
}

/** Core PR #6: [uint32 big-endian JSON 길이][UTF-8 JSON][완성 WAV]. */
export function decodeCoreAudioFrame(frame: ArrayBuffer) {
  if (frame.byteLength < 4 || frame.byteLength > 4 + MAX_HEADER_BYTES + RECEIVER_LIMITS.maxPhraseBytes) {
    throw new Error("Core 음성 프레임 크기가 올바르지 않습니다.");
  }
  const headerLength = new DataView(frame).getUint32(0, false);
  if (!headerLength || headerLength > MAX_HEADER_BYTES || 4 + headerLength >= frame.byteLength) {
    throw new Error("Core 음성 헤더 길이가 올바르지 않습니다.");
  }
  const header = object(JSON.parse(decoder.decode(new Uint8Array(frame, 4, headerLength))));
  const wav = frame.slice(4 + headerLength);
  if (!id(header.session_id) || !id(header.turn_id) || !integer(header.chunk_seq)
    || header.mime_type !== "audio/wav" || !integer(header.sample_rate_hz)
    || header.sample_rate_hz < 8000 || header.sample_rate_hz > 96000
    || !integer(header.sample_count) || header.sample_count === 0
    || typeof header.duration_ms !== "number" || !Number.isFinite(header.duration_ms)
    || Math.abs(header.duration_ms - header.sample_count * 1000 / header.sample_rate_hz) > 0.01
    || wav.byteLength > RECEIVER_LIMITS.maxPhraseBytes) {
    throw new Error("Core 음성 메타데이터가 올바르지 않습니다.");
  }
  const view = new DataView(wav);
  const tag = (offset: number) => String.fromCharCode(...new Uint8Array(wav, offset, 4));
  if (wav.byteLength < 44 || tag(0) !== "RIFF" || tag(8) !== "WAVE"
    || view.getUint32(4, true) + 8 !== wav.byteLength) throw new Error("Core WAV가 잘렸거나 형식이 다릅니다.");
  let formatValid = false;
  let samplesValid = false;
  for (let offset = 12; offset < wav.byteLength;) {
    if (offset + 8 > wav.byteLength) throw new Error("Core WAV 청크가 잘렸습니다.");
    const size = view.getUint32(offset + 4, true);
    if (offset + 8 + size + size % 2 > wav.byteLength) throw new Error("Core WAV 청크 길이가 올바르지 않습니다.");
    if (tag(offset) === "fmt ") {
      formatValid = size >= 16 && view.getUint16(offset + 8, true) === 1
        && view.getUint16(offset + 10, true) === 1
        && view.getUint32(offset + 12, true) === header.sample_rate_hz
        && view.getUint16(offset + 22, true) === 16;
    }
    if (tag(offset) === "data") samplesValid = size === header.sample_count * 2;
    offset += 8 + size + size % 2;
  }
  if (!formatValid || !samplesValid) throw new Error("Core WAV와 음성 메타데이터가 일치하지 않습니다.");
  return {
    sessionId: header.session_id, turnId: header.turn_id, index: header.chunk_seq,
    audio: new Blob([wav], { type: "audio/wav" }),
    timings: readTimings(header.timings),
  };
}

export type CoreSocketState = "idle" | "connecting" | "ready" | "error";
interface CoreSocketCallbacks {
  onState(state: CoreSocketState, message: string, sessionId: string | null): void;
  onTranscript(text: string): void;
  onError(message: string): void;
  onLog?(message: string): void;
  onTimings?(snapshot: TurnTimingSnapshot): void;
  /** 후보 발화의 판별 결과. request면 Core가 이어서 turn_cancel → turn_start를 보낸다. */
  onCandidateResult?(result: CandidateResultNotice): void;
}

export type CandidateDecision = "request" | "ignore" | "uncertain" | "error";
export interface CandidateResultNotice {
  candidateId: string;
  decision: CandidateDecision;
  /** error·uncertain의 사유 코드(예: CANDIDATE_INVALIDATED). */
  reason: string | null;
}

/** 실제 WS와 기존 수신부를 연결한다. 세션·턴은 Core가 발급한다. */
export class CoreAudioSocket {
  private socket: WebSocket | null = null;
  private currentSessionId: string | null = null;
  private utterance: {
    id: string; state: "recording" | "submitted" | "discarded"; submittedAt?: number;
    /** 후보가 request로 확정돼 Core의 turn_start를 기다린다. 보류했던 해설의 turn_cancel이 이 발화를 폐기하지 않게 한다. */
    awaitingTurn?: boolean;
  } | null = null;
  private candidateInput = false;
  private earlyStt = false;
  private candidate: {
    id: string; state: "recording" | "submitted"; submittedAt?: number;
    /** candidate_draft로 미리 보낸 PCM. Core에 이미 누적돼 있다. */
    draft?: ArrayBuffer;
    /** draft 뒤에 다시 말했다. 종료 때 나머지 PCM을 보내 Core가 전체로 STT를 다시 하게 한다. */
    resumed?: boolean;
  } | null = null;
  private ref: AudioTurnRef | null = null;
  private abortedTurnId: string | null = null;
  private lastSeq = -1;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private disposed = false;
  private receiver: AudioReceiver;
  private callbacks: CoreSocketCallbacks;
  private timings: TurnTimingSnapshot | null = null;
  private timingStartedAt = 0;

  constructor(receiver: AudioReceiver, callbacks: CoreSocketCallbacks) {
    this.receiver = receiver;
    this.callbacks = callbacks;
  }

  get ready() { return !!this.currentSessionId && this.socket?.readyState === WebSocket.OPEN; }
  get sessionId(): string | null { return this.ready ? this.currentSessionId : null; }
  /** 열린 연결의 session.created가 capabilities.candidate_input = true를 알렸을 때만 true. */
  get candidateReady(): boolean { return this.ready && this.candidateInput; }
  /** 후보 경로에 더해 capabilities.early_stt = true를 알렸을 때만 true. 이때만 candidate_draft를 보낸다. */
  get earlySttReady(): boolean { return this.candidateReady && this.earlyStt; }

  connect(url: string): void {
    if (this.disposed || this.socket) return;
    const socket = new WebSocket(url);
    this.socket = socket;
    socket.binaryType = "arraybuffer";
    this.callbacks.onState("connecting", "Core 세션을 연결하고 있습니다.", null);
    const current = () => this.socket === socket && !this.disposed;
    this.timer = setTimeout(() => { if (current()) this.fail("Core 세션 응답 시간이 초과됐습니다."); }, 15000);
    socket.onmessage = ({ data }) => {
      if (!current()) return;
      try { this.receive(data); }
      catch (error) { this.fail(error instanceof Error ? error.message : "Core 메시지를 처리하지 못했습니다."); }
    };
    socket.onerror = () => { if (current()) this.fail("Core 연결에 실패했습니다. 서버와 접속 주소를 확인하세요."); };
    socket.onclose = () => { if (current()) this.fail("Core 연결이 종료됐습니다. 입력을 정리한 뒤 다시 연결하세요."); };
  }

  speechStart(): string | null {
    if (!this.ready) return null;
    this.candidateCancel();
    this.finishTimings("cancelled");
    const utteranceId = crypto.randomUUID();
    this.utterance = { id: utteranceId, state: "recording" };
    this.ref = null;
    this.receiver.speechStart(utteranceId);
    return this.send({ type: "speech_start", client_utterance_id: utteranceId }) ? utteranceId : null;
  }

  speechEnd(segment: SpeechSegment): void {
    if (!this.ready || this.utterance?.state !== "recording") return;
    try {
      if (segment.sampleRate !== VAD_SAMPLE_RATE || !segment.audio.length || segment.audio.length * 2 > MAX_INPUT_BYTES) {
        throw new Error("Core 입력은 16kHz mono PCM16이며 최대 15초입니다.");
      }
      const pcm = float32ToPcm16(segment.audio);
      if (this.socket!.bufferedAmount > MAX_INPUT_BYTES) throw new Error("Core 음성 전송이 밀렸습니다. 다시 연결하세요.");
      this.socket!.send(pcm);
      this.utterance.state = "submitted";
      this.utterance.submittedAt = performance.now();
      if (this.timings?.trigger === "user_speech" && this.ref?.turnId === this.timings.turnId) {
        this.timingStartedAt = this.utterance.submittedAt;
      }
      this.send({ type: "speech_end", byte_length: pcm.byteLength, client_utterance_id: this.utterance.id });
    } catch (error) {
      this.discardSpeech();
      this.callbacks.onError(error instanceof Error ? error.message : "음성을 전송하지 못했습니다.");
    }
  }

  /** 후보 발화를 시작한다. 해설 턴은 취소하지 않으며 이전 후보는 Core가 최신 후보로 교체한다. */
  candidateStart(heldTurnId: string | null): string | null {
    if (!this.candidateReady) return null;
    const candidateId = crypto.randomUUID();
    const event: Record<string, unknown> = { type: "candidate_start", client_utterance_id: candidateId };
    if (heldTurnId) event.held_turn_id = heldTurnId;
    if (!this.send(event)) return null;
    this.candidate = { id: candidateId, state: "recording" };
    return candidateId;
  }

  /**
   * STT 미리 시작: 지금까지의 후보 음성을 PCM으로 보내고 candidate_draft로 그 누적 길이를 알린다. 후보당 1회.
   * early_stt를 알리지 않은 연결, 녹음 중인 후보가 없거나 이미 보낸 경우, 상한을 넘거나 전송이 밀린 경우는 보내지 않는다.
   * 보내지 않아도 candidateEnd가 기존처럼 전체 PCM을 보내므로 판별에는 영향이 없다.
   */
  candidateDraft(audio: Float32Array): boolean {
    const candidate = this.candidate;
    if (!this.earlySttReady || candidate?.state !== "recording" || candidate.draft) return false;
    if (!audio.length || audio.length * 2 > MAX_INPUT_BYTES || this.socket!.bufferedAmount > MAX_INPUT_BYTES) return false;
    const pcm = float32ToPcm16(audio);
    try { this.socket!.send(pcm); }
    catch { this.fail("Core에 후보 음성을 보내지 못했습니다."); return false; }
    candidate.draft = pcm;
    return this.send({ type: "candidate_draft", client_utterance_id: candidate.id, byte_length: pcm.byteLength });
  }

  /** draft를 보낸 뒤 다시 말했다. 종료 때 나머지 음성까지 보내 draft 전사를 쓰지 않게 한다. */
  candidateResume(): void {
    const candidate = this.candidate;
    if (candidate?.state === "recording" && candidate.draft) candidate.resumed = true;
  }

  /**
   * 후보 PCM을 보내고 candidate_end로 닫는다. 실패하면 후보를 취소하고 false.
   * draft를 보냈으면 그 부분은 다시 보내지 않는다. 다시 말하지 않았으면 남은 무음도 보내지 않고 draft와 같은 길이로 닫아
   * Core가 draft 전사를 그대로 쓰게 하고, 다시 말했으면 나머지를 보내 전체 길이로 닫는다(Core가 STT를 다시 한다).
   */
  candidateEnd(segment: SpeechSegment): boolean {
    const candidate = this.candidate;
    if (!this.candidateReady || candidate?.state !== "recording") return false;
    try {
      if (segment.sampleRate !== VAD_SAMPLE_RATE || !segment.audio.length || segment.audio.length * 2 > MAX_INPUT_BYTES) {
        throw new Error("Core 입력은 16kHz mono PCM16이며 최대 15초입니다.");
      }
      const pcm = float32ToPcm16(segment.audio);
      const draft = candidate.draft;
      if (draft && !startsWith(pcm, draft)) {
        // VAD가 모은 draft 음성이 최종 구간의 앞부분과 다르다. Core의 누적 PCM을 바로잡을 수 없으므로 이 후보를 버린다.
        throw new Error("미리 보낸 후보 음성이 최종 음성과 일치하지 않습니다.");
      }
      const reuse = !!draft && !candidate.resumed;
      const rest = !draft ? pcm : reuse ? null : pcm.slice(draft.byteLength);
      const byteLength = reuse ? draft!.byteLength : pcm.byteLength;
      if (rest?.byteLength) {
        if (this.socket!.bufferedAmount > MAX_INPUT_BYTES) throw new Error("Core 음성 전송이 밀렸습니다. 다시 연결하세요.");
        this.socket!.send(rest);
      }
      candidate.state = "submitted";
      candidate.submittedAt = performance.now();
      if (!this.send({ type: "candidate_end", client_utterance_id: candidate.id, byte_length: byteLength })) return false;
      return true;
    } catch (error) {
      this.candidateCancel();
      this.callbacks.onError(error instanceof Error ? error.message : "후보 음성을 전송하지 못했습니다.");
      return false;
    }
  }

  /** 진행 중인 후보를 버린다. 이미 결과를 받았거나 후보가 없으면 아무것도 보내지 않는다. */
  candidateCancel(): void {
    const candidate = this.candidate;
    if (!candidate) return;
    this.candidate = null;
    if (this.ready) this.send({ type: "candidate_cancel", client_utterance_id: candidate.id });
  }

  discardSpeech(): void {
    if (this.utterance?.state === "recording") this.cancel();
  }

  cancel(): void {
    this.finishTimings("cancelled");
    this.ref = null;
    if (this.ready && this.utterance && this.utterance.state !== "discarded") {
      this.utterance.state = "discarded";
      this.send({ type: "speech_misfire", client_utterance_id: this.utterance.id });
    }
    this.receiver.stop();
  }

  /** AudioReceiver.onChange에서 전달한다. 정상 재생 완료를 현재 턴에 한 번만 통지한다. */
  observeReceiverState(snapshot: ReceiverSnapshot): void {
    const ref = snapshot.ref;
    if (!ref || ref.sessionId !== this.sessionId
      || !this.currentTurn(ref.turnId) || ref.artworkContextVersion !== this.ref!.artworkContextVersion) return;
    if (this.timings?.turnId === ref.turnId && this.timings.status === "running") {
      let changed = false;
      const first = snapshot.timings.find(timing => timing.index === 0);
      if (first?.startedAt != null && this.timings.firstPlaybackMs === undefined) {
        this.timings.firstPlaybackMs = Math.max(0, first.startedAt - this.timingStartedAt);
        this.timings.receiveToPlayMs = first.receivedToStartMs ?? undefined;
        changed = true;
      }
      // 수신부 기록은 최근 50개만 남으므로 턴 동안의 최댓값을 누적한다. 시계 추정 오차의 음수는 0으로 본다.
      const gaps = snapshot.timings.flatMap(timing => timing.gapMs === null ? [] : [timing.gapMs]);
      if (gaps.length) {
        const maxGapMs = Math.max(this.timings.maxGapMs ?? 0, ...gaps);
        if (maxGapMs !== this.timings.maxGapMs) {
          this.timings.maxGapMs = maxGapMs;
          changed = true;
        }
      }
      if (changed) this.notifyTimings();
      if (snapshot.state === "error") this.finishTimings("error");
      else if (snapshot.state === "cancelled") this.finishTimings("cancelled");
    }
    if (snapshot.state === "error") { this.sendAbort(ref.turnId, "error", "playback_error"); return; }
    if (snapshot.state !== "completed") return;
    this.finishTimings("completed");
    this.ref = null;
    this.send({ type: "playback_end", turn_id: ref.turnId });
  }

  /** 사용자가 재생을 명시적으로 멈췄다. 재생이 끝나지 않은 현재 턴만 Core에 오류 아닌 중단으로 알린다. cancel()·receiver.stop() 전에 호출한다. */
  notifyStopped(reason: string): void {
    if (this.ref) this.sendAbort(this.ref.turnId, "stopped", reason);
  }

  /** 같은 턴에는 한 번만 보낸다. 재생 오류가 반복 통지되거나 오류 뒤 중단이 이어져도 Core에는 첫 결과만 간다. */
  private sendAbort(turnId: string, outcome: "error" | "stopped", reason: string): void {
    if (this.abortedTurnId === turnId) return;
    this.abortedTurnId = turnId;
    this.send({ type: "playback_abort", turn_id: turnId, outcome, reason });
  }

  disconnect(): void {
    const socket = this.socket;
    if (!socket) return;
    this.finishTimings("disconnected");
    this.socket = null;
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = null;
    this.currentSessionId = null;
    this.utterance = null;
    this.candidate = null;
    this.candidateInput = false;
    this.earlyStt = false;
    this.ref = null;
    this.abortedTurnId = null;
    this.lastSeq = -1;
    socket?.close();
    this.receiver.disconnect();
    if (!this.disposed) this.callbacks.onState("idle", "Core 연결을 종료했습니다.", null);
  }

  dispose(): void {
    this.disposed = true;
    this.disconnect();
  }

  private send(event: object): boolean {
    if (!this.ready) return false;
    try { this.socket!.send(JSON.stringify(event)); return true; }
    catch { this.fail("Core에 메시지를 보내지 못했습니다."); return false; }
  }

  private fail(message: string): void {
    this.finishTimings("error");
    this.disconnect();
    if (!this.disposed) {
      this.callbacks.onState("error", message, null);
      this.callbacks.onError(message);
    }
  }

  private currentTurn(turnId: unknown): boolean {
    return !!this.ref && this.ref.turnId === turnId;
  }

  private notifyTimings(): void {
    if (this.timings) this.callbacks.onTimings?.({ ...this.timings, server: { ...this.timings.server } });
  }

  private finishTimings(status: TurnTimingSnapshot["status"]): void {
    if (this.timings?.status !== "running") return;
    this.timings.status = status;
    this.notifyTimings();
  }

  private observeTimings(value: unknown): void {
    if (!this.timings || this.timings.status !== "running") return;
    Object.assign(this.timings.server, readTimings(value));
    this.notifyTimings();
  }

  private receive(data: unknown): void {
    if (data instanceof ArrayBuffer) {
      const receivedAt = performance.now();
      const phrase = decodeCoreAudioFrame(data);
      if (phrase.sessionId !== this.sessionId || !this.currentTurn(phrase.turnId)) return;
      const result = this.receiver.receive({ ...phrase, ref: this.ref!, label: `응답 오디오 ${phrase.index + 1}` });
      if (result.accepted) {
        if (this.timings && this.timings.firstAudioMs === undefined) {
          this.timings.firstAudioMs = Math.max(0, receivedAt - this.timingStartedAt);
        }
        if (this.timings?.status === "running") this.timings.wavCount = (this.timings.wavCount ?? 0) + 1;
        this.observeTimings(phrase.timings);
        this.receiver.play();
      }
      else if (["capacity", "invalid_audio", "out_of_order"].includes(result.reason)) {
        this.finishTimings("error");
        this.cancel();
        this.callbacks.onError(`Core 음성을 받을 수 없습니다: ${result.reason}`);
      }
      return;
    }
    if (typeof data !== "string" || new TextEncoder().encode(data).byteLength > MAX_EVENT_BYTES) {
      throw new Error("Core 메시지 형식이나 크기가 올바르지 않습니다.");
    }
    const event = object(JSON.parse(data));
    if (event.type === "session.created") {
      if (!id(event.session_id) || (this.currentSessionId !== null && this.currentSessionId !== event.session_id)) {
        throw new Error("Core 세션 식별자가 올바르지 않습니다.");
      }
      if (this.timer !== null) clearTimeout(this.timer);
      this.timer = null;
      this.currentSessionId = event.session_id;
      const capabilities = event.capabilities;
      const flags = !!capabilities && typeof capabilities === "object" && !Array.isArray(capabilities)
        ? capabilities as Record<string, unknown> : {};
      this.candidateInput = flags.candidate_input === true;
      this.earlyStt = flags.early_stt === true;
      this.receiver.connect(this.currentSessionId);
      this.callbacks.onState("ready", "Core 세션 연결 완료.", this.currentSessionId);
      return;
    }
    if (event.type === "pong") return;
    if (event.type === "error" && !event.payload) {
      throw new Error("이 Core 서버는 음성 이벤트를 지원하지 않습니다. PR #6 버전을 확인하세요.");
    }
    if (!this.sessionId || event.session_id !== this.sessionId) return;
    if (!integer(event.seq)) throw new Error("Core 이벤트 순번이 올바르지 않습니다.");
    if (event.seq <= this.lastSeq) return;
    this.lastSeq = event.seq;
    const payload = object(event.payload);
    if (event.type === "turn_start") {
      const utteranceId = payload.client_utterance_id;
      if (!id(payload.turn_id) || (utteranceId != null && !id(utteranceId))) {
        throw new Error("Core 턴 식별자가 올바르지 않습니다.");
      }
      if (utteranceId == null) {
        // 사용자 질문이 진행 중이면 늦게 도착한 자동 해설로 덮어쓰지 않는다.
        if (this.utterance && this.utterance.state !== "discarded") return;
      } else if (utteranceId !== this.utterance?.id || this.utterance.state === "discarded") return;
      // shortcut: Core가 문맥 버전을 보내지 않아 0을 쓴다. 작품 문맥 이벤트 연동 때 실제 버전을 받는다.
      const ref = { sessionId: this.sessionId, turnId: payload.turn_id, artworkContextVersion: 0 };
      if (!this.receiver.activate(ref)) return;
      this.finishTimings("cancelled");
      this.ref = ref;
      this.timingStartedAt = utteranceId == null ? performance.now() : this.utterance?.submittedAt ?? performance.now();
      if (utteranceId != null && this.utterance) this.utterance.awaitingTurn = false;
      this.timings = {
        sessionId: ref.sessionId, turnId: ref.turnId,
        artworkId: id(payload.artwork_id) ? payload.artwork_id : null,
        trigger: utteranceId == null ? "auto_commentary" : "user_speech", status: "running", server: {},
      };
      this.notifyTimings();
      if (utteranceId == null) this.utterance = null;
      this.callbacks.onLog?.(`Core 턴 시작 · ${this.timings.trigger} · 세션=${this.sessionId} · 작품=${this.timings.artworkId ?? "없음"} · 턴=${ref.turnId}`);
    } else if (event.type === "transcript") {
      if (this.currentTurn(payload.turn_id)) {
        if (typeof payload.text !== "string") throw new Error("Core 전사 결과가 올바르지 않습니다.");
        this.observeTimings(payload.timings);
        this.callbacks.onTranscript(payload.text);
      }
    } else if (event.type === "turn_end") {
      if (this.currentTurn(payload.turn_id)) {
        if (!integer(payload.total_chunks)) throw new Error("Core 출력 개수가 올바르지 않습니다.");
        this.callbacks.onLog?.(`Core 전송 완료 · 턴=${payload.turn_id} · WAV=${payload.total_chunks}개 (재생 완료는 별도)`);
        this.observeTimings(payload.timings);
        // 질문 전송이 끝나면 다음 Core 턴을 허용한다. 실제 재생 완료는 수신부가 판단한다.
        this.utterance = null;
        if (!this.receiver.finish(this.ref!, payload.total_chunks)) {
          this.ref = null;
          this.callbacks.onError(this.receiver.snapshot.error ?? "Core 출력 종료를 처리하지 못했습니다.");
        }
      }
    } else if (event.type === "turn_cancel") {
      if (this.currentTurn(payload.turn_id)) {
        this.callbacks.onLog?.(`Core 턴 취소 · 턴=${payload.turn_id} · 사유=${typeof payload.reason === "string" ? payload.reason : "미제공"}`);
        this.finishTimings("cancelled");
        this.receiver.cancel(this.ref!);
        this.ref = null;
        if (this.utterance && !this.utterance.awaitingTurn) this.utterance.state = "discarded";
      }
    } else if (event.type === "candidate_result") {
      const candidateId = payload.client_utterance_id;
      const decision = payload.result;
      if (!id(candidateId) || (decision !== "request" && decision !== "ignore" && decision !== "uncertain" && decision !== "error")) {
        throw new Error("Core 후보 결과가 올바르지 않습니다.");
      }
      const candidate = this.candidate;
      if (!candidate || candidate.id !== candidateId) return; // 취소·교체된 후보의 늦은 결과
      this.candidate = null;
      const reason = typeof payload.reason === "string" ? payload.reason : null;
      this.callbacks.onLog?.(`Core 후보 판별 · ${decision}${reason ? ` · ${reason}` : ""}${sttSummary(payload.timings, !!candidate.draft)} · 후보=${candidateId}`);
      if (decision === "request") {
        // Core가 같은 전사로 사용자 턴을 열고 turn_cancel → turn_start를 보낸다. speech_start·PCM은 다시 보내지 않는다.
        this.utterance = { id: candidateId, state: "submitted", submittedAt: candidate.submittedAt, awaitingTurn: true };
      }
      this.callbacks.onCandidateResult?.({ candidateId, decision, reason });
    } else if (event.type === "error") {
      if (payload.turn_id && !this.currentTurn(payload.turn_id)) return;
      if (payload.client_utterance_id && (payload.client_utterance_id !== this.utterance?.id || this.utterance.state === "discarded")) return;
      if (typeof payload.code !== "string" || typeof payload.message !== "string") throw new Error("Core 오류 형식이 올바르지 않습니다.");
      this.observeTimings(payload.timings);
      this.finishTimings("error");
      if (payload.turn_id || payload.client_utterance_id) {
        this.ref = null;
        this.receiver.stop();
        if (this.utterance) this.utterance.state = "discarded";
      }
      const details = [
        id(payload.stage) ? `단계=${payload.stage}` : null,
        id(payload.artwork_id) ? `작품=${payload.artwork_id}` : null,
        id(payload.turn_id) ? `턴=${payload.turn_id}` : null,
        typeof payload.retryable === "boolean" ? `재시도 가능=${payload.retryable}` : null,
      ].filter(Boolean);
      this.callbacks.onError(`${payload.code}: ${payload.message}${details.length ? ` · ${details.join(" · ")}` : ""}`);
    } else {
      throw new Error("지원하지 않는 Core 음성 이벤트입니다.");
    }
  }
}
