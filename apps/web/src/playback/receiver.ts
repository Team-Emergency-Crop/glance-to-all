import type { PlaybackInfo, PlaybackItem, PlaybackSnapshot } from "./queue.ts";
import { MAX_PLAYBACK_ITEMS } from "./queue.ts";

/** Core가 확정한 상태의 사본. 네트워크 메시지나 JSON Schema 정의가 아니다. */
export interface AudioTurnRef {
  readonly sessionId: string;
  readonly turnId: string;
  readonly artworkContextVersion: number;
}

export interface ReceivedPhrase {
  readonly ref: AudioTurnRef;
  readonly index: number;
  readonly label: string;
  /** 전송 계층이 조립을 끝낸 WAV 한 개. */
  readonly audio: Blob;
}

export type ReceiverState = "idle" | "receiving" | "draining" | "completed" | "cancelled" | "error";
export type DropReason = "no_turn" | "stale_turn" | "closed_turn" | "duplicate" | "out_of_order" | "invalid_audio" | "capacity";
export type ReceiveResult = { accepted: true } | { accepted: false; reason: DropReason };

export interface PhraseTiming {
  id: string;
  label: string;
  index: number;
  receivedAt: number;
  playRequestedAt: number | null;
  startedAt: number | null;
  endedAt: number | null;
  state: "queued" | "playing" | "ended" | "stopped" | "error";
  receivedToStartMs: number | null;
  playRequestToStartMs: number | null;
  gapMs: number | null;
}

export interface ReceiverSnapshot {
  paused: boolean;
  sessionId: string | null;
  ref: AudioTurnRef | null;
  state: ReceiverState;
  receivedCount: number;
  completedCount: number;
  totalPhrases: number | null;
  heldBytes: number;
  droppedCount: number;
  lastDrop: DropReason | null;
  error: string | null;
  stopHandlingMs: number | null;
  timings: PhraseTiming[];
}

export interface SpeechStartNotice {
  sessionId: string;
  clientUtteranceId: string;
  interruptedTurn: AudioTurnRef | null;
}

interface PlaybackSink {
  enqueue(items: readonly PlaybackItem[]): void;
  play(): void;
  stop(): void;
  pause?(): void;
  resume?(): void;
}

interface ReceiverOptions {
  now?: () => number;
  onChange?: (snapshot: ReceiverSnapshot) => void;
  /** 향후 Core 전송 연결 위치. speech_start의 실제 wire 필드는 Core와 확정한다. */
  onSpeechStart?: (notice: SpeechStartNotice) => void;
}

interface PendingPhrase {
  bytes: number;
  timing: PhraseTiming;
}

export const RECEIVER_LIMITS = {
  maxItems: MAX_PLAYBACK_ITEMS,
  maxBytes: 32 * 1024 * 1024,
  maxPhraseBytes: 10 * 1024 * 1024,
  historySize: 50,
} as const;

function sameTurn(left: AudioTurnRef, right: AudioTurnRef): boolean {
  return left.sessionId === right.sessionId && left.turnId === right.turnId
    && left.artworkContextVersion === right.artworkContextVersion;
}

function validId(value: string): boolean {
  return typeof value === "string" && value.length > 0 && value.length <= 128;
}

/**
 * Core의 확정 상태와 완성 WAV를 기존 재생 큐에 연결한다.
 * connect/activate/setContext는 신뢰할 수 있는 최신 Core 상태를 수신 순서대로 적용하는
 * 연결부 전용이다. 음성 수신 자체로 세션·턴을 만들거나 바꾸지 않는다.
 */
export class AudioReceiver {
  private playback: PlaybackSink;
  private options: ReceiverOptions;
  private now: () => number;
  private sessionId: string | null = null;
  private ref: AudioTurnRef | null = null;
  private contextVersion = -1;
  private state: ReceiverState = "idle";
  private receivedCount = 0;
  private completedCount = 0;
  private totalPhrases: number | null = null;
  private pending = new Map<string, PendingPhrase>();
  private history: PhraseTiming[] = [];
  private heldBytes = 0;
  private droppedCount = 0;
  private lastDrop: DropReason | null = null;
  private error: string | null = null;
  private stopHandlingMs: number | null = null;
  private lastEndedAt: number | null = null;
  private playbackError: string | null = null;
  private disposed = false;
  private paused = false;

  constructor(playback: PlaybackSink, options: ReceiverOptions = {}) {
    this.playback = playback;
    this.options = options;
    this.now = options.now ?? (() => performance.now());
  }

  get snapshot(): ReceiverSnapshot {
    return {
      paused: this.paused,
      sessionId: this.sessionId, ref: this.ref ? { ...this.ref } : null, state: this.state,
      receivedCount: this.receivedCount, completedCount: this.completedCount,
      totalPhrases: this.totalPhrases, heldBytes: this.heldBytes,
      droppedCount: this.droppedCount, lastDrop: this.lastDrop, error: this.error,
      stopHandlingMs: this.stopHandlingMs,
      timings: [...this.history, ...Array.from(this.pending.values(), item => item.timing)]
        .map(timing => ({ ...timing })),
    };
  }

  connect(sessionId: string): void {
    if (this.disposed || !validId(sessionId)) throw new Error("유효한 수신 세션이 필요합니다.");
    if (this.sessionId === sessionId) return;
    this.stop();
    this.sessionId = sessionId;
    this.contextVersion = -1;
    this.ref = null;
    this.resetCounters();
    this.state = "idle";
    this.notify();
  }

  activate(ref: AudioTurnRef): boolean {
    if (this.disposed || !validId(ref.sessionId) || !validId(ref.turnId)
      || !Number.isSafeInteger(ref.artworkContextVersion) || ref.artworkContextVersion < 0) {
      throw new Error("세션·턴 ID와 유효한 작품 문맥 버전이 필요합니다.");
    }
    if (ref.sessionId !== this.sessionId || ref.artworkContextVersion < this.contextVersion
      || (this.ref && sameTurn(this.ref, ref))) return false;
    this.stop();
    this.ref = Object.freeze({ ...ref });
    this.contextVersion = ref.artworkContextVersion;
    this.resetCounters();
    this.state = "receiving";
    this.notify();
    return true;
  }

  /** 새 작품 문맥이 확정됐지만 아직 새 해설 턴이 없는 경우도 기존 출력을 차단한다. */
  setContext(version: number): boolean {
    if (this.disposed || !this.sessionId || !Number.isSafeInteger(version) || version <= this.contextVersion) return false;
    this.contextVersion = version;
    this.stop();
    return true;
  }

  receive(phrase: ReceivedPhrase): ReceiveResult {
    if (this.disposed || !this.ref || !this.sessionId) return this.drop("no_turn");
    if (!sameTurn(this.ref, phrase.ref) || phrase.ref.artworkContextVersion !== this.contextVersion) return this.drop("stale_turn");
    if (!this.accepting()) return this.drop("closed_turn");
    if (!Number.isSafeInteger(phrase.index) || phrase.index < 0) return this.drop("out_of_order");
    if (phrase.index < this.receivedCount) return this.drop("duplicate");
    if (phrase.index !== this.receivedCount) return this.drop("out_of_order");
    if (!(phrase.audio instanceof Blob) || !phrase.audio.size || phrase.audio.size > RECEIVER_LIMITS.maxPhraseBytes
      || !["audio/wav", "audio/x-wav", "audio/wave", "audio/vnd.wave"].includes(phrase.audio.type.toLowerCase())
      || typeof phrase.label !== "string" || phrase.label.length > 512) return this.drop("invalid_audio");
    if (this.pending.size >= RECEIVER_LIMITS.maxItems || this.heldBytes + phrase.audio.size > RECEIVER_LIMITS.maxBytes) return this.drop("capacity");
    const id = JSON.stringify([this.ref.sessionId, this.ref.turnId, this.ref.artworkContextVersion, phrase.index]);
    const timing: PhraseTiming = {
      id, label: phrase.label, index: phrase.index, receivedAt: this.now(),
      playRequestedAt: null, startedAt: null, endedAt: null, state: "queued",
      receivedToStartMs: null, playRequestToStartMs: null, gapMs: null,
    };
    this.pending.set(id, { bytes: phrase.audio.size, timing });
    this.heldBytes += phrase.audio.size;
    this.receivedCount++;
    try {
      this.playback.enqueue([{ id, label: phrase.label, audio: phrase.audio }]);
    } catch (error) {
      this.fail(error instanceof Error ? error.message : "음성을 재생 큐에 넣지 못했습니다.");
      return this.drop("capacity");
    }
    this.notify();
    return { accepted: true };
  }

  play(): void {
    if (!this.disposed && (this.state === "receiving" || this.state === "draining")) this.playback.play();
  }

  finish(ref: AudioTurnRef, totalPhrases: number): boolean {
    if (!this.current(ref) || !["receiving", "draining"].includes(this.state)) return false;
    if (!Number.isSafeInteger(totalPhrases) || totalPhrases < 0 || totalPhrases !== this.receivedCount) {
      this.fail("출력 종료의 구절 수와 수신한 구절 수가 다릅니다.");
      return false;
    }
    this.totalPhrases = totalPhrases;
    this.state = "draining";
    this.checkCompletion();
    this.notify();
    return true;
  }

  cancel(ref: AudioTurnRef): boolean {
    if (!this.current(ref) || !["receiving", "draining"].includes(this.state)) return false;
    this.stop();
    return true;
  }

  speechStart(clientUtteranceId: string): SpeechStartNotice | null {
    if (this.disposed || !validId(clientUtteranceId)) return null;
    const interruptedTurn = this.ref && ["receiving", "draining"].includes(this.state) ? { ...this.ref } : null;
    // Core의 취소 응답을 기다리지 않고 로컬 출력부터 무효화한다.
    this.stop();
    if (!this.sessionId) return null;
    const notice = { sessionId: this.sessionId, clientUtteranceId, interruptedTurn };
    this.options.onSpeechStart?.(notice);
    return notice;
  }

  pause(): boolean {
    if (this.disposed || !["receiving", "draining"].includes(this.state)
      || !this.playback.pause || !this.playback.resume) return false;
    this.paused = true;
    this.playback.pause();
    this.notify();
    return true;
  }

  resume(): boolean {
    if (this.disposed || !this.paused || !["receiving", "draining"].includes(this.state)) return false;
    this.paused = false;
    this.playback.resume!();
    this.checkCompletion();
    this.notify();
    return true;
  }

  stop(): void {
    if (this.disposed) return;
    this.paused = false;
    const beganAt = this.now();
    if (["receiving", "draining"].includes(this.state)) this.state = "cancelled";
    this.archivePending("stopped");
    this.playback.stop();
    this.stopHandlingMs = this.now() - beganAt;
    this.notify();
  }

  disconnect(): void {
    this.stop();
    this.sessionId = null;
    this.ref = null;
    this.contextVersion = -1;
    this.state = "idle";
    this.notify();
  }

  /** PlaybackQueue.onChange에서 전달한다. 수신 시각과 같은 단조 시계를 사용한다. */
  observePlaybackState(snapshot: PlaybackSnapshot): void {
    if (this.disposed) return;
    this.playbackError = snapshot.error;
    const timing = snapshot.current ? this.pending.get(snapshot.current.id)?.timing : null;
    // 현재 청크가 되기 전에 미리 디코딩했을 수 있으므로 큐가 저장한 준비 시작 시각을 쓴다.
    if (timing && timing.playRequestedAt === null && (snapshot.playRequestedAt != null || snapshot.state === "starting")) {
      timing.playRequestedAt = snapshot.playRequestedAt ?? this.now();
      this.notify();
    }
  }

  /** UI 콜백 지연이 청크 사이 공백으로 측정되지 않도록 큐의 오디오 시각 추정값을 받는다. */
  observePlaybackEvent(type: "started" | "ended" | "stopped" | "error", item: PlaybackInfo | null, at = this.now()): void {
    if (this.disposed || !item || !["receiving", "draining"].includes(this.state)) return;
    const pending = this.pending.get(item.id);
    if (!pending) return;
    const timing = pending.timing;
    if (type === "started" && timing.startedAt === null) {
      timing.startedAt = at;
      timing.state = "playing";
      timing.receivedToStartMs = timing.startedAt - timing.receivedAt;
      timing.playRequestToStartMs = timing.playRequestedAt === null ? null : timing.startedAt - timing.playRequestedAt;
      timing.gapMs = this.lastEndedAt === null ? null : timing.startedAt - this.lastEndedAt;
    } else if (type === "ended") {
      timing.endedAt = at;
      timing.state = "ended";
      this.lastEndedAt = timing.endedAt;
      this.completedCount++;
      this.heldBytes -= pending.bytes;
      this.pending.delete(item.id);
      this.remember(timing);
      this.checkCompletion();
    } else if (type === "error") {
      this.state = "error";
      this.error = this.playbackError ?? "음성을 재생하지 못했습니다.";
      this.archivePending("error");
    } else if (type === "stopped") {
      this.state = "cancelled";
      this.archivePending("stopped");
    }
    this.notify();
  }

  dispose(): void {
    if (this.disposed) return;
    this.stop();
    this.disposed = true;
  }

  private accepting(): boolean { return this.state === "receiving"; }
  private current(ref: AudioTurnRef): boolean {
    return !this.disposed && !!this.ref && sameTurn(this.ref, ref) && ref.artworkContextVersion === this.contextVersion;
  }
  private notify(): void { if (!this.disposed) this.options.onChange?.(this.snapshot); }
  private drop(reason: DropReason): ReceiveResult {
    this.droppedCount++;
    this.lastDrop = reason;
    this.notify();
    return { accepted: false, reason };
  }
  private checkCompletion(): void {
    if (!this.paused && this.state === "draining" && this.totalPhrases === this.completedCount) this.state = "completed";
  }
  private remember(timing: PhraseTiming): void {
    this.history.push(timing);
    if (this.history.length > RECEIVER_LIMITS.historySize) this.history.shift();
  }
  private archivePending(state: "stopped" | "error"): void {
    for (const { timing } of this.pending.values()) {
      timing.state = state;
      this.remember(timing);
    }
    this.pending.clear();
    this.heldBytes = 0;
  }
  private fail(message: string): void {
    this.state = "error";
    this.error = message;
    this.archivePending("error");
    this.playback.stop();
    this.notify();
  }
  private resetCounters(): void {
    this.receivedCount = 0;
    this.completedCount = 0;
    this.totalPhrases = null;
    this.history = [];
    this.droppedCount = 0;
    this.lastDrop = null;
    this.error = null;
    this.stopHandlingMs = null;
    this.lastEndedAt = null;
  }
}
