// 고른 프레임 1장을 Core로 올리는 순수 로직입니다. 카메라·DOM에 의존하지 않습니다.
// 세션별 frame_seq, 동시 전송 금지, 세션 종료 시 취소, 이전 세션 응답 폐기를 맡습니다.

export type UploadSkipReason = "no-session" | "busy" | "stale-session";

/** Vision이 알린 단계별 처리 시간(ms)입니다. decode=JPEG 디코드, detect=S2, embed=S3 크롭+S5 검색, decide=S6, total=Vision 전체. */
export type VisionStage = "decode" | "detect" | "embed" | "decide" | "total";
export const VISION_STAGES: readonly VisionStage[] = ["decode", "detect", "embed", "decide", "total"];

/**
 * 전송 시간(ms). uploadMs는 요청 시작부터 응답 본문 수신까지(폰 시계), coreMs는 Core가 요청을 받아 응답하기 직전까지,
 * visionMs는 Core가 잰 Core↔Vision gRPC 왕복, visionStages는 Vision이 잰 단계별 시간입니다(각자의 시계).
 */
export interface UploadTimings {
  uploadMs: number;
  coreMs?: number;
  visionMs?: number;
  visionStages?: Partial<Record<VisionStage, number>>;
}

export type UploadResult =
  | ({ status: "sent"; seq: number; body: unknown } & UploadTimings)
  | { status: "skipped"; reason: UploadSkipReason }
  // 조용히 로그만 남기는 서버 응답(404/409/413/415/422/429/501/503 등)입니다.
  | ({ status: "rejected"; seq: number; httpStatus: number } & UploadTimings)
  // 취소됐거나 응답이 왔을 때 이미 다른 세션이어서 버린 요청입니다.
  | { status: "discarded"; seq: number }
  | { status: "failed"; seq: number; message: string };

export interface FrameUploaderOptions {
  fetch?: typeof fetch;
  log?: (message: string) => void;
  /** 예: "" (같은 출처). 끝의 슬래시는 쓰지 않습니다. */
  baseUrl?: string;
}

/** `Server-Timing` 헤더의 항목 이름 → dur(ms)입니다. dur이 없거나 잘못된 항목은 뺍니다. 같은 이름이 반복되면 첫 값을 씁니다. */
export function readServerTimings(header: string | null): Map<string, number> {
  const timings = new Map<string, number>();
  for (const metric of header?.split(",") ?? []) {
    const [name, ...params] = metric.trim().split(";");
    const key = name.trim();
    if (!key || timings.has(key)) continue;
    for (const param of params) {
      const [paramKey, value] = param.trim().split("=");
      const duration = Number(value);
      if (paramKey === "dur" && value !== undefined && Number.isFinite(duration) && duration >= 0) {
        timings.set(key, duration);
        break;
      }
    }
  }
  return timings;
}

/** Core의 `Server-Timing: vision;dur=123.4` 헤더에서 Vision 왕복 시간을 읽습니다. 없으면 undefined입니다. */
export function readVisionTiming(header: string | null): number | undefined {
  return readServerTimings(header).get("vision");
}

/** 헤더를 UploadTimings의 서버 측 항목으로 바꿉니다. (core, vision, v_decode … v_total) */
export function serverTimings(header: string | null): Omit<UploadTimings, "uploadMs"> {
  const metrics = readServerTimings(header);
  const result: Omit<UploadTimings, "uploadMs"> = {};
  const coreMs = metrics.get("core");
  const visionMs = metrics.get("vision");
  if (coreMs !== undefined) result.coreMs = coreMs;
  if (visionMs !== undefined) result.visionMs = visionMs;
  const stages: Partial<Record<VisionStage, number>> = {};
  for (const stage of VISION_STAGES) {
    const value = metrics.get(`v_${stage}`);
    if (value !== undefined) stages[stage] = value;
  }
  if (Object.keys(stages).length > 0) result.visionStages = stages;
  return result;
}

export class FrameUploader {
  #sessionId: string | null = null;
  #nextSeq = 0;
  #controller: AbortController | null = null;
  #fetch: typeof fetch;
  #log: (message: string) => void;
  #baseUrl: string;

  constructor(options: FrameUploaderOptions = {}) {
    this.#fetch = options.fetch ?? ((...args) => globalThis.fetch(...args));
    this.#log = options.log ?? (() => undefined);
    this.#baseUrl = options.baseUrl ?? "";
  }

  get sessionId(): string | null {
    return this.#sessionId;
  }

  get busy(): boolean {
    return this.#controller !== null;
  }

  /** 지금 새 프레임을 보낼 수 있는지입니다. (세션이 있고 처리 중인 요청이 없음) */
  get canSend(): boolean {
    return this.#sessionId !== null && this.#controller === null;
  }

  /** 다음에 쓸 frame_seq입니다. */
  get nextSeq(): number {
    return this.#nextSeq;
  }

  /** 세션이 바뀌거나 끝나면 호출합니다. 값이 달라지면 진행 중인 요청을 취소하고 순번을 0으로 되돌립니다. */
  setSession(sessionId: string | null): void {
    if (sessionId === this.#sessionId) return;
    this.#controller?.abort();
    this.#controller = null;
    this.#sessionId = sessionId;
    this.#nextSeq = 0;
  }

  /**
   * JPEG 한 장을 보냅니다. sessionId는 캡처를 시작할 때의 세션이며, 지금 세션과 다르면 보내지 않습니다.
   * 던지지 않습니다. 결과는 반환값과 log로만 알립니다.
   */
  async submit(sessionId: string, jpeg: Blob): Promise<UploadResult> {
    if (this.#sessionId === null) return { status: "skipped", reason: "no-session" };
    if (sessionId !== this.#sessionId) return { status: "skipped", reason: "stale-session" };
    if (this.#controller) return { status: "skipped", reason: "busy" };

    const controller = new AbortController();
    this.#controller = controller;
    // 서버는 받은 순번을 소비하므로, 실패해도 같은 순번을 다시 쓰지 않습니다.
    const seq = this.#nextSeq++;
    const current = () => this.#controller === controller && this.#sessionId === sessionId;
    const started = performance.now();
    const timings = (response: Response): UploadTimings => ({
      uploadMs: performance.now() - started, ...serverTimings(response.headers.get("server-timing")),
    });
    try {
      const url = `${this.#baseUrl}/api/sessions/${encodeURIComponent(sessionId)}/frames?frame_seq=${seq}`;
      const response = await this.#fetch(url, {
        method: "POST",
        headers: { "Content-Type": "image/jpeg" },
        body: jpeg,
        signal: controller.signal,
      });
      if (!current()) return this.#discard(seq);
      if (!response.ok) {
        this.#log(`프레임 #${seq} 거절: HTTP ${response.status}`);
        return { status: "rejected", seq, httpStatus: response.status, ...timings(response) };
      }
      let body: unknown = null;
      try {
        body = await response.json();
      } catch {
        // 본문이 JSON이 아니어도 전송 자체는 성공입니다.
      }
      if (!current()) return this.#discard(seq);
      this.#log(`프레임 #${seq} 응답 수신`);
      return { status: "sent", seq, body, ...timings(response) };
    } catch (error) {
      if (controller.signal.aborted || !current()) return this.#discard(seq);
      const message = error instanceof Error ? error.message : String(error);
      this.#log(`프레임 #${seq} 전송 실패: ${message}`);
      return { status: "failed", seq, message };
    } finally {
      if (this.#controller === controller) this.#controller = null;
    }
  }

  #discard(seq: number): UploadResult {
    this.#log(`프레임 #${seq} 폐기: 세션이 끝나거나 바뀌었습니다.`);
    return { status: "discarded", seq };
  }
}
