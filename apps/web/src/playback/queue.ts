export interface PlaybackItem {
  id: string;
  label: string;
  audio: Blob;
}

export type PlaybackState = "idle" | "starting" | "playing" | "paused" | "blocked" | "error";
export type PlaybackInfo = Pick<PlaybackItem, "id" | "label">;

export interface PlaybackSnapshot {
  state: PlaybackState;
  current: PlaybackInfo | null;
  pending: PlaybackInfo[];
  completedCount: number;
  underrunCount: number;
  playRequestedAt: number | null;
  error: string | null;
}

interface PlaybackCallbacks {
  onChange?: (snapshot: PlaybackSnapshot) => void;
  /** at은 performance.now()와 같은 기준의 오디오 시계 추정값이며 예약 시에는 알리지 않는다. */
  onEvent?: (type: "started" | "ended" | "stopped" | "error", item: PlaybackInfo | null, at?: number) => void;
}

interface DecodeJob {
  item: PlaybackItem;
  generation: number;
  requestedAt: number;
}

interface ScheduledPlayback {
  item: PlaybackItem;
  source: AudioBufferSourceNode;
  bytes: number;
  start: number;
  end: number;
  started: boolean;
  requestedAt: number;
}

export const MAX_PLAYBACK_ITEMS = 256;
const MAX_BYTES = 32 * 1024 * 1024;
// 재생 중인 청크도 포함한다. 받은 음성 전체를 디코딩해 보관하지 않도록 제한한다.
const MAX_SCHEDULED = 3;
// Core의 24kHz PCM과 맞춰 청크마다 리샘플링하며 생기는 경계 왜곡을 피한다.
const OUTPUT_SAMPLE_RATE_HZ = 24000;
// 첫 시작·버퍼 부족 후 재개에만 적용한다. 연속된 청크 사이에는 추가하지 않는다.
const START_LEAD_SECONDS = 0.03;
const BLOCKED_MESSAGE = "브라우저가 재생을 허용하지 않았습니다. 음성 재생 버튼을 누르세요. 받은 음성을 재사용하며 API를 다시 호출하지 않습니다.";

/** 완성 WAV를 미리 디코딩하고 하나의 오디오 시계 위에 연속 예약한다. */
export class PlaybackQueue {
  private context: AudioContext | null = null;
  private pending: PlaybackItem[] = [];
  private scheduled: ScheduledPlayback[] = [];
  private decoding: DecodeJob | null = null;
  private frame: number | null = null;
  private nextStartAt = 0;
  private state: PlaybackState = "idle";
  private error: string | null = null;
  private completedCount = 0;
  private underrunCount = 0;
  private enabled = false;
  private paused = false;
  private generation = 0;
  private disposed = false;
  private callbacks: PlaybackCallbacks;

  constructor(callbacks: PlaybackCallbacks = {}) {
    this.callbacks = callbacks;
  }

  private held(): PlaybackItem[] {
    return [
      ...this.scheduled.map(entry => entry.item),
      ...(this.decoding?.generation === this.generation ? [this.decoding.item] : []),
      ...this.pending,
    ];
  }

  get snapshot(): PlaybackSnapshot {
    const held = this.held();
    const current = this.enabled ? held[0] : undefined;
    return {
      state: this.state,
      current: current ? this.info(current) : null,
      pending: held.slice(current ? 1 : 0).map(item => this.info(item)),
      completedCount: this.completedCount,
      underrunCount: this.underrunCount,
      playRequestedAt: this.enabled ? this.scheduled[0]?.requestedAt
        ?? (this.decoding?.generation === this.generation ? this.decoding.requestedAt : null) : null,
      error: this.error,
    };
  }

  /** 관람 시작 클릭에서 출력용 컨텍스트를 열어 늦게 오는 응답의 재생을 준비한다. */
  prepare(): void {
    if (!this.disposed && !this.enabled && !this.paused) this.resumeContext();
  }

  enqueue(items: readonly PlaybackItem[]): void {
    if (this.disposed) throw new Error("종료한 재생 큐에는 추가할 수 없습니다.");
    const held = this.held();
    const ids = new Set(held.map(item => item.id));
    let bytes = held.reduce((sum, item) => sum + item.audio.size, 0);
    if (held.length + items.length > MAX_PLAYBACK_ITEMS) throw new Error(`음성은 한 번에 ${MAX_PLAYBACK_ITEMS}개까지 담을 수 있습니다.`);
    for (const item of items) {
      if (!item.id || ids.has(item.id)) throw new Error("음성 식별자가 비어 있거나 중복됐습니다.");
      if (!(item.audio instanceof Blob) || !item.audio.size) throw new Error("빈 음성 파일은 재생할 수 없습니다.");
      ids.add(item.id);
      bytes += item.audio.size;
    }
    if (bytes > MAX_BYTES) throw new Error("대기·재생 중인 음성은 합계 32 MiB까지 담을 수 있습니다.");
    this.pending.push(...items.map(item => ({ ...item })));
    if (this.state !== "blocked") this.error = null;
    if (this.state === "error") this.state = "idle";
    this.notify();
    this.pump();
  }

  play(): void {
    if (this.disposed || this.enabled || !this.pending.length) return;
    this.enabled = true;
    this.completedCount = 0;
    this.underrunCount = 0;
    this.state = this.paused ? "paused" : "starting";
    this.notify();
    if (this.enabled && !this.paused) this.resumeContext();
  }

  /** 사용자 클릭에서 재개하며, 받은 음성을 재요청하거나 다시 합성하지 않는다. */
  retry(): void {
    if (!this.disposed && this.enabled && !this.paused && this.state === "blocked") this.resumeContext();
  }

  /** 출력 전용 시계를 멈춰 현재 위치와 미래 예약을 보존한다. 마이크 입력은 계속된다. */
  pause(): void {
    if (this.disposed || this.paused) return;
    const generation = this.generation;
    this.observe();
    if (this.disposed || generation !== this.generation) return;
    this.paused = true;
    this.state = "paused";
    if (this.frame !== null) cancelAnimationFrame(this.frame);
    this.frame = null;
    this.notify();
    const context = this.context;
    if (!context || context.state === "closed") return;
    try {
      void context.suspend().then(() => {
        // 늦은 suspend가 새 턴이나 재개 요청을 멈추면 출력 컨텍스트를 다시 연다.
        if (!this.disposed && !this.paused && this.enabled && this.context === context) this.resumeContext();
      }).catch(() => {
        if (!this.disposed && this.paused && generation === this.generation) this.fail("음성을 일시정지하지 못해 재생을 중단했습니다.");
      });
    } catch {
      if (this.paused && generation === this.generation) this.fail("음성을 일시정지하지 못해 재생을 중단했습니다.");
    }
  }

  resume(): void {
    if (this.disposed || !this.paused) return;
    this.paused = false;
    this.state = this.enabled ? "starting" : "idle";
    this.notify();
    if (this.enabled) this.resumeContext();
  }

  stop(): void {
    const held = this.held();
    const item = held[0] ? this.info(held[0]) : null;
    this.reset();
    this.completedCount = 0;
    this.underrunCount = 0;
    this.state = "idle";
    this.error = null;
    this.notify();
    if (held.length) this.callbacks.onEvent?.("stopped", item);
  }

  dispose(): void {
    if (this.disposed) return;
    this.stop();
    this.disposed = true;
    if (this.context) {
      this.context.onstatechange = null;
      void this.context.close().catch(() => {});
    }
  }

  private info(item: PlaybackItem): PlaybackInfo { return { id: item.id, label: item.label }; }
  private notify(): void { this.callbacks.onChange?.(this.snapshot); }
  private current(job: DecodeJob): boolean {
    return !this.disposed && this.enabled && job.generation === this.generation;
  }

  private reset(): void {
    // 이전 비동기 작업이 늦게 끝나도 새 턴의 출력으로 되살아나지 않게 한다.
    this.generation++;
    this.enabled = false;
    this.paused = false;
    this.pending = [];
    this.nextStartAt = 0;
    if (this.frame !== null) cancelAnimationFrame(this.frame);
    this.frame = null;
    for (const entry of this.scheduled) {
      // 현재 소리뿐 아니라 아직 시작하지 않은 예약도 취소해야 발화 중 끼어들기가 유지된다.
      entry.source.onended = null;
      try { entry.source.stop(); } catch { /* start() 자체가 실패한 노드도 정리한다. */ }
      entry.source.disconnect();
    }
    this.scheduled = [];
    // decodeAudioData는 취소할 수 없다. 이전 결과는 버리되 동시 디코딩은 하나로 유지한다.
  }

  private fail(message: string, item = this.snapshot.current): void {
    this.reset();
    this.state = "error";
    this.error = message;
    this.notify();
    this.callbacks.onEvent?.("error", item);
  }

  private resumeContext(): void {
    const generation = this.generation;
    try {
      if (!this.context || this.context.state === "closed") {
        this.context = new AudioContext({ latencyHint: "interactive", sampleRate: OUTPUT_SAMPLE_RATE_HZ });
        this.context.onstatechange = () => this.contextChanged();
      }
      const context = this.context;
      // resume()는 await 전에 사용자 동작 안에서 호출해야 한다.
      const resumed = context.state === "running" ? Promise.resolve() : context.resume();
      this.contextChanged();
      void resumed.then(() => {
        if (!this.disposed && generation === this.generation) this.contextChanged();
      }).catch(() => {
        if (!this.disposed && this.enabled && generation === this.generation) this.block();
      });
    } catch {
      this.fail("음성 출력 장치를 준비하지 못했습니다. 브라우저의 Web Audio 지원과 출력 장치를 확인하세요.");
    }
  }

  private block(): void {
    if (this.frame !== null) cancelAnimationFrame(this.frame);
    this.frame = null;
    this.state = "blocked";
    this.error = BLOCKED_MESSAGE;
    this.notify();
  }

  private contextChanged(): void {
    if (this.disposed || !this.enabled || !this.context) return;
    if (this.context.state === "closed") {
      this.fail("음성 출력 장치가 종료됐습니다. 관람을 다시 시작하세요.");
    } else if (this.paused) {
      this.state = "paused";
      this.notify();
    } else if (this.context.state !== "running") {
      this.block();
    } else {
      this.error = null;
      this.observe();
      this.pump();
    }
  }

  private pump(): void {
    // 앞 청크의 종료 콜백을 기다리지 않고, 재생과 다음 청크 준비를 겹친다.
    if (!this.enabled || this.paused || this.disposed || this.decoding || this.context?.state !== "running"
      || this.scheduled.length >= MAX_SCHEDULED || !this.pending.length) return;
    const job = { item: this.pending.shift()!, generation: this.generation, requestedAt: performance.now() };
    this.decoding = job;
    if (!this.scheduled[0]?.started) this.state = "starting";
    this.notify();
    if (this.current(job)) void this.decode(job, this.context);
    else if (this.decoding === job) { this.decoding = null; this.pump(); }
  }

  private async decode(job: DecodeJob, context: AudioContext): Promise<void> {
    try {
      const data = await job.item.audio.arrayBuffer();
      if (!this.current(job)) return;
      const buffer = await context.decodeAudioData(data);
      if (!this.current(job)) return;
      const bytes = buffer.length * buffer.numberOfChannels * Float32Array.BYTES_PER_ELEMENT;
      if (!Number.isFinite(buffer.duration) || buffer.duration <= 0
        || bytes + this.scheduled.reduce((sum, entry) => sum + entry.bytes, 0) > MAX_BYTES) {
        throw new Error("Decoded audio exceeds capacity");
      }
      const now = context.currentTime;
      // 콜백 지연이 간격에 누적되지 않도록, 직전 청크의 실제 종료 시각을 이어받는다.
      let start = this.nextStartAt;
      if (start <= now) {
        if (start > 0) this.underrunCount++;
        start = now + START_LEAD_SECONDS;
      }
      const source = context.createBufferSource();
      const entry = { item: job.item, source, bytes, start, end: start + buffer.duration, started: false, requestedAt: job.requestedAt };
      source.buffer = buffer;
      source.connect(context.destination);
      source.onended = () => {
        if (this.current(job)) this.observe();
      };
      this.scheduled.push(entry);
      this.nextStartAt = entry.end;
      this.decoding = null;
      source.start(start);
      this.observe();
    } catch {
      if (this.current(job)) this.fail(`${job.item.label}을 준비하지 못했습니다. WAV 형식·출력 용량과 장치를 확인하세요.`, this.info(job.item));
    } finally {
      if (this.decoding === job) this.decoding = null;
      this.pump();
    }
  }

  private observe(): void {
    const context = this.context;
    if (!this.enabled || this.paused || this.disposed || context?.state !== "running") return;
    const generation = this.generation;
    const now = context.currentTime;
    const observedAt = performance.now();
    const valid = () => this.enabled && !this.paused && generation === this.generation && !this.disposed;
    // 미래 예약을 재생 완료로 세지 않도록, 오디오 시계가 경계를 지난 뒤에만 알린다.
    while (this.scheduled.length && valid()) {
      const entry = this.scheduled[0];
      if (now < entry.start) break;
      if (!entry.started) {
        entry.started = true;
        this.state = "playing";
        this.notify();
        if (!valid()) return;
        this.callbacks.onEvent?.("started", this.info(entry.item), observedAt - (now - entry.start) * 1000);
        if (!valid()) return;
      }
      if (now < entry.end) break;
      this.scheduled.shift();
      entry.source.onended = null;
      entry.source.disconnect();
      this.completedCount++;
      this.callbacks.onEvent?.("ended", this.info(entry.item), observedAt - (now - entry.end) * 1000);
      if (!valid()) return;
      this.notify();
    }
    const state = this.scheduled[0]?.started ? "playing"
      : this.scheduled.length || this.decoding?.generation === generation || this.pending.length ? "starting" : "idle";
    if (state !== this.state) { this.state = state; this.notify(); }
    if (!valid()) return;
    this.pump();
    if (this.scheduled.length && this.frame === null) {
      // 알림만 화면 프레임에서 관찰한다. 실제 시작·연결 시각은 오디오 시계에 예약돼 있다.
      this.frame = requestAnimationFrame(() => { this.frame = null; this.observe(); });
    }
  }
}
