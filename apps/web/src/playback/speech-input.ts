import type { CoreAudioSocket } from "./core-socket.ts";
import type { AudioReceiver, AudioTurnRef, ReceiverSnapshot } from "./receiver.ts";
import type { SpeechSegment } from "../vad/vad.ts";

export interface SpeechReviewSnapshot {
  id: string | null;
  state: "idle" | "recording" | "ready" | "discarded";
  durationMs: number | null;
}

/** 판별 모의 실험에서는 서버 턴을 열기 전에 현재 출력을 보존한다. */
export class SpeechInput {
  private core: CoreAudioSocket;
  private receiver: AudioReceiver;
  private onReview: (snapshot: SpeechReviewSnapshot) => void;
  private pending: { id: string; ref: AudioTurnRef; segment: SpeechSegment | null; discarded: boolean } | null = null;

  constructor(core: CoreAudioSocket, receiver: AudioReceiver, onReview: (snapshot: SpeechReviewSnapshot) => void = () => {}) {
    this.core = core;
    this.receiver = receiver;
    this.onReview = onReview;
  }

  get snapshot(): SpeechReviewSnapshot {
    const pending = this.pending;
    return {
      id: pending?.id ?? null,
      state: !pending ? "idle" : pending.discarded ? "discarded" : pending.segment ? "ready" : "recording",
      durationMs: pending?.segment?.durationMs ?? null,
    };
  }

  start(review = false): void {
    const snapshot = this.receiver.snapshot;
    if (review && snapshot.ref && ["receiving", "draining"].includes(snapshot.state)) {
      const pending = { id: crypto.randomUUID(), ref: snapshot.ref, segment: null, discarded: false };
      this.pending = pending;
      if (this.receiver.pause()) {
        if (this.pending === pending) this.onReview(this.snapshot);
        return;
      }
      this.pending = null;
    }
    this.beginTurn();
  }

  end(segment: SpeechSegment): void {
    if (!this.pending) { this.core.speechEnd(segment); return; }
    this.pending.segment = segment;
    this.onReview(this.snapshot);
  }

  discard(): void {
    if (!this.pending) { this.core.discardSpeech(); return; }
    this.pending.segment = null;
    this.pending.discarded = true;
    this.onReview(this.snapshot);
  }

  resolve(id: string, accepted: boolean): boolean {
    this.observeReceiverState(this.receiver.snapshot);
    const pending = this.pending;
    if (!pending || pending.id !== id || (accepted && !pending.segment)) return false;
    this.pending = null;
    this.onReview(this.snapshot);
    if (!accepted) return this.receiver.resume();
    this.beginTurn();
    if (this.core.ready) this.core.speechEnd(pending.segment!);
    return true;
  }

  observeReceiverState(snapshot: ReceiverSnapshot): void {
    const ref = this.pending?.ref;
    if (!ref) return;
    if (snapshot.ref?.sessionId === ref.sessionId && snapshot.ref.turnId === ref.turnId
      && snapshot.ref.artworkContextVersion === ref.artworkContextVersion
      && ["receiving", "draining"].includes(snapshot.state)) return;
    this.pending = null;
    this.onReview(this.snapshot);
  }

  private beginTurn(): void {
    if (this.core.ready) this.core.speechStart();
    else this.receiver.speechStart(crypto.randomUUID());
  }
}
