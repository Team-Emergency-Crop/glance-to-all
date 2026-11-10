import { encodeMonoWav } from "../vad/wav.ts";

export interface PlaybackItem {
  id: string;
  label: string;
  audio: Blob;
}

export type PlaybackState = "idle" | "starting" | "playing" | "blocked" | "error";
export type PlaybackInfo = Pick<PlaybackItem, "id" | "label">;

export interface PlaybackSnapshot {
  state: PlaybackState;
  current: PlaybackInfo | null;
  pending: PlaybackInfo[];
  completedCount: number;
  error: string | null;
}

interface PlaybackCallbacks {
  onChange?: (snapshot: PlaybackSnapshot) => void;
  onEvent?: (type: "started" | "ended" | "stopped" | "error", item: PlaybackInfo | null) => void;
}

interface ActivePlayback {
  item: PlaybackItem;
  player: HTMLAudioElement;
  url: string;
  listeners: AbortController;
  generation: number;
  started: boolean;
}

// 대기 항목과 재생 중 항목의 합계. 호출부가 별도로 보관하는 데이터는 포함하지 않는다.
export const MAX_PLAYBACK_ITEMS = 256;
const MAX_BYTES = 32 * 1024 * 1024;

// shortcut: WAV 교체 사이에 틈이 생길 수 있다. 실기기에서 거슬리면 PCM 예약 재생으로 바꾼다.
/** 완성된 음성을 하나씩 재생한다. 세션·턴 유효성은 호출부가 판단한다. */
export class PlaybackQueue {
  private player: HTMLAudioElement | null = null;
  private preparationUrl: string | null = null;
  private pending: PlaybackItem[] = [];
  private active: ActivePlayback | null = null;
  private state: PlaybackState = "idle";
  private error: string | null = null;
  private completedCount = 0;
  private enabled = false;
  private generation = 0;
  private disposed = false;
  private callbacks: PlaybackCallbacks;

  constructor(callbacks: PlaybackCallbacks = {}) {
    this.callbacks = callbacks;
  }

  get snapshot(): PlaybackSnapshot {
    return {
      state: this.state,
      current: this.active ? this.info(this.active.item) : null,
      pending: this.pending.map((item) => this.info(item)),
      completedCount: this.completedCount,
      error: this.error,
    };
  }

  /** 관람 시작 클릭 안에서 호출한다. iOS의 재생 허용은 같은 media element에서 유지한다. */
  prepare(): void {
    if (this.disposed || this.active) return;
    this.clearPreparation();
    const player = this.player ??= new Audio();
    this.preparationUrl = URL.createObjectURL(new Blob([encodeMonoWav(new ArrayBuffer(320), 16000)], { type: "audio/wav" }));
    player.src = this.preparationUrl;
    // 준비가 차단돼도 실제 응답은 보존하고 재생 버튼으로 다시 시도한다.
    void player.play().catch(() => {});
  }

  enqueue(items: readonly PlaybackItem[]): void {
    if (this.disposed) throw new Error("종료한 재생 큐에는 추가할 수 없습니다.");
    const held = [...this.pending, ...(this.active ? [this.active.item] : [])];
    const ids = new Set(held.map((item) => item.id));
    let bytes = held.reduce((sum, item) => sum + item.audio.size, 0);
    if (held.length + items.length > MAX_PLAYBACK_ITEMS) throw new Error(`음성은 한 번에 ${MAX_PLAYBACK_ITEMS}개까지 담을 수 있습니다.`);
    for (const item of items) {
      if (!item.id || ids.has(item.id)) throw new Error("음성 식별자가 비어 있거나 중복됐습니다.");
      if (!item.audio.size) throw new Error("빈 음성 파일은 재생할 수 없습니다.");
      ids.add(item.id);
      bytes += item.audio.size;
    }
    if (bytes > MAX_BYTES) throw new Error("대기·재생 중인 음성은 합계 32 MiB까지 담을 수 있습니다.");
    this.pending.push(...items.map((item) => ({ ...item })));
    if (this.state !== "blocked") this.error = null;
    if (this.state === "error") this.state = "idle";
    this.notify();
    this.advance();
  }

  /** 클릭 등 사용자 동작에서 호출한다. 파일을 담는 것만으로 처음 재생하지 않는다. */
  play(): void {
    if (this.disposed || this.active || !this.pending.length) return;
    if (!this.enabled) this.completedCount = 0;
    this.enabled = true;
    this.advance();
  }

  /** 차단된 응답을 새 API 호출 없이 사용자 클릭에서 다시 재생한다. */
  retry(): void {
    if (!this.disposed && this.active && this.state === "blocked") this.requestPlay(this.active);
  }

  /** 현재 재생을 멈추고 대기 음성도 버린다. 이어서 재생할 항목은 남기지 않는다. */
  stop(): void {
    const item = this.active ? this.info(this.active.item) : null;
    const hadAudio = !!this.active || this.pending.length > 0;
    this.reset();
    this.completedCount = 0;
    this.state = "idle";
    this.error = null;
    this.notify();
    if (hadAudio) this.callbacks.onEvent?.("stopped", item);
  }

  dispose(): void {
    this.stop();
    this.disposed = true;
  }

  private info(item: PlaybackItem): PlaybackInfo {
    return { id: item.id, label: item.label };
  }

  private notify(): void {
    this.callbacks.onChange?.(this.snapshot);
  }

  private isCurrent(active: ActivePlayback): boolean {
    return this.active === active && active.generation === this.generation && !this.disposed;
  }

  private release(active: ActivePlayback): void {
    // 먼저 리스너를 해제해 pause/load에서 발생한 늦은 이벤트를 새 재생에 반영하지 않는다.
    active.listeners.abort();
    active.player.pause();
    active.player.removeAttribute("src");
    active.player.load();
    URL.revokeObjectURL(active.url);
  }

  private reset(): void {
    this.generation++;
    this.enabled = false;
    this.pending = [];
    const active = this.active;
    this.active = null;
    if (active) this.release(active);
    this.clearPreparation();
  }

  private clearPreparation(): void {
    if (!this.preparationUrl) return;
    this.player?.pause();
    this.player?.removeAttribute("src");
    this.player?.load();
    URL.revokeObjectURL(this.preparationUrl);
    this.preparationUrl = null;
  }

  private fail(active: ActivePlayback, message: string): void {
    if (!this.isCurrent(active)) return;
    const item = this.info(active.item);
    this.reset();
    this.state = "error";
    this.error = message;
    this.notify();
    this.callbacks.onEvent?.("error", item);
  }

  private advance(): void {
    if (!this.enabled || this.active || this.disposed) return;
    const item = this.pending.shift();
    if (!item) {
      this.state = "idle";
      this.notify();
      return;
    }
    this.clearPreparation();
    const player = this.player ??= new Audio();
    const active: ActivePlayback = {
      item, player, url: URL.createObjectURL(item.audio),
      listeners: new AbortController(), generation: this.generation, started: false,
    };
    this.active = active;
    this.state = "starting";
    this.error = null;
    const options = { signal: active.listeners.signal };
    player.addEventListener("playing", () => {
      if (!this.isCurrent(active) || active.started) return;
      active.started = true;
      this.state = "playing";
      this.notify();
      if (!this.isCurrent(active)) return;
      this.callbacks.onEvent?.("started", this.info(item));
    }, options);
    player.addEventListener("ended", () => {
      if (!this.isCurrent(active)) return;
      this.active = null;
      this.release(active);
      this.completedCount++;
      this.state = "idle";
      this.callbacks.onEvent?.("ended", this.info(item));
      this.notify();
      this.advance();
    }, options);
    player.addEventListener("error", () => {
      this.fail(active, `${item.label}을 재생하지 못했습니다. WAV 형식과 내용을 확인하고 다시 선택하세요.`);
    }, options);
    player.preload = "auto";
    player.src = active.url;
    this.requestPlay(active);
  }

  private requestPlay(active: ActivePlayback): void {
    this.state = "starting";
    this.error = null;
    this.notify();
    if (!this.isCurrent(active)) return;
    // play 결과가 늦게 도착해도 중단한 이전 세대의 상태는 반영하지 않는다.
    void active.player.play().catch((error: unknown) => {
      if (!this.isCurrent(active)) return;
      const blocked = error instanceof DOMException && error.name === "NotAllowedError";
      if (blocked) {
        this.state = "blocked";
        this.error = "브라우저가 재생을 허용하지 않았습니다. 음성 재생 버튼을 누르세요. 받은 음성을 재사용하며 API를 다시 호출하지 않습니다.";
        this.notify();
      } else {
        this.fail(active, `${active.item.label}을 재생하지 못했습니다. WAV 형식과 내용을 확인하고 다시 선택하세요.`);
      }
    });
  }
}
