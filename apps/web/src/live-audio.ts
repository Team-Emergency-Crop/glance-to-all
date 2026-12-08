// 조회 결과를 보고 어떤 음성 조각을 받아 재생할지, 언제 버릴지를 정한다.
// 디코딩과 이어 붙이기 재생은 PlaybackQueue가 맡는다.
import type { PlaybackQueue } from "./playback/queue.ts";
import type { LiveSnapshot } from "./live-view.ts";

type Output = Pick<PlaybackQueue, "prepare" | "enqueue" | "play" | "stop">;
/** 서버에 더는 없는 조각은 null, 다시 시도할 실패는 예외다. */
type FetchChunk = (turnId: string, seq: number, signal: AbortSignal) => Promise<Blob | null>;

export class LiveAudio {
  private output: Output;
  private fetchChunk: FetchChunk;
  private enabled = false;
  private primed = false;
  private key: string | null = null;
  private turnId = "";
  private next = 0;
  private available = 0;
  /** 진행 중인 가져오기. 버릴 때 abort하면 늦게 도착한 조각도 재생하지 않는다. */
  private loading: AbortController | null = null;

  constructor(output: Output, fetchChunk: FetchChunk) {
    this.output = output;
    this.fetchChunk = fetchChunk;
  }

  /** 브라우저 자동재생 정책 때문에 사용자 클릭 안에서 호출한다. */
  enable(): void {
    this.enabled = true;
    this.output.prepare();
  }

  disable(): void {
    this.enabled = false;
    this.discard();
  }

  update({ session_id, turn }: LiveSnapshot): void {
    const key = turn ? `${session_id}/${turn.turn_id}` : null;
    const first = !this.primed;
    this.primed = true;
    const changed = key !== this.key;
    if (changed) this.discard();
    this.key = key;
    this.turnId = turn?.turn_id ?? "";
    this.available = turn?.chunks ?? 0;
    // 페이지를 열기 전에 나온 조각은 건너뛴다.
    if (changed) this.next = first ? this.available : 0;
    if (turn?.status === "cancelled" || turn?.status === "error") this.discard();
    else if (!this.enabled) this.next = this.available;
    else void this.load();
  }

  private discard(): void {
    this.loading?.abort();
    this.loading = null;
    this.next = this.available;
    this.output.stop();
  }

  private async load(): Promise<void> {
    if (this.loading || this.next >= this.available) return;
    const loading = this.loading = new AbortController();
    try {
      while (!loading.signal.aborted && this.next < this.available) {
        const seq = this.next;
        const audio = await this.fetchChunk(this.turnId, seq, loading.signal);
        if (loading.signal.aborted) return;
        this.next = seq + 1;
        if (!audio) continue;
        this.output.enqueue([{ id: `${this.key}/${seq}`, label: `음성 ${seq + 1}번 조각`, audio }]);
        this.output.play();
      }
    } catch {
      // next를 유지해 다음 조회 때 같은 조각부터 다시 시도한다.
    } finally {
      if (this.loading === loading) this.loading = null;
    }
  }
}
