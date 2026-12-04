/** RAG 실험실 전용 HTTP·NDJSON 경계. 기록은 브라우저 메모리에만 보관합니다. */
export const LAB_API = "/api/rag-lab";
export const MAX_EVENT_BYTES = 1024 * 1024;
export const MAX_STREAM_BYTES = 8 * 1024 * 1024;
export const MAX_RUNS = 20;
export const MAX_LOG_BYTES = 5 * 1024 * 1024;

export type LabEvent = { run_id: string; seq: number; type: string; elapsed_ms?: number; data: Record<string, unknown> };
export type RunStatus = "running" | "completed" | "error" | "cancelled";
export type RetrievalMode = "dense" | "bm25" | "hybrid";
export type SearchScope = "room" | "corpus";
export type PromptMode = "zero_shot" | "few_shot";
export type ServiceTier = "default" | "fast";
export const SEARCH_SCOPE_LABELS: Record<SearchScope, string> = { room: "현재 전시관·전시실", corpus: "전체 KB" };
export type ModeReadiness = { ready: boolean; error: string | null; final_k_limit?: number };
export type LabStatus = ModeReadiness & {
  settings: Record<string, unknown>;
  configured: { embedding: boolean; llm: boolean; decision: boolean; reranker?: boolean };
  modes?: Partial<Record<RetrievalMode, ModeReadiness>>;
};
export const RETRIEVAL_LABELS: Record<RetrievalMode, string> = { dense: "Dense", bm25: "BM25", hybrid: "Hybrid" };

/** 이전 서버·기록의 Dense 기본값을 유지하며 준비되지 않은 모드를 임의로 허용하지 않습니다. */
export function modeReadiness(status: LabStatus | null, mode: RetrievalMode): ModeReadiness {
  if (!status) return { ready: false, error: "Core 연결 상태를 확인하세요." };
  return status.modes?.[mode] ?? (mode === "dense" ? { ready: status.ready, error: status.error }
    : { ready: false, error: "이 서버는 선택한 검색 방식의 준비 상태를 제공하지 않습니다." });
}
export type Exhibit = {
  id: string; title: string; scenario_id: string;
  questions: { kind: string; text: string }[];
};
export type LabRun = {
  schema_version: "gta-rag-lab-run-v1";
  run_id: string;
  session_id: string;
  artwork: { id: string; title: string };
  kind: "intro" | "question";
  preset: "baseline" | "conditional" | "always_rewrite";
  rewrite_service_tier?: ServiceTier;
  generation_service_tier?: ServiceTier;
  retrieval_mode?: RetrievalMode;
  search_scope?: SearchScope;
  rerank_enabled?: boolean;
  pin_artwork_description?: boolean;
  include_display_summary?: boolean;
  unconfirmed_artwork?: boolean;
  prompt_mode?: PromptMode;
  final_k?: number;
  question: string;
  started_at: string;
  status: RunStatus;
  answer: string;
  events: LabEvent[];
  truncated: boolean;
  stream_complete: boolean;
  client_message?: string;
  client_elapsed_ms?: number;
};

export class LabApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.name = "LabApiError";
    this.status = status;
  }
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

async function errorMessage(response: Response): Promise<string> {
  // 공급자 원문 대신 랩 API가 정규화한 오류만 표시합니다.
  try {
    const data: unknown = await response.json();
    if (isObject(data)) {
      if (typeof data.detail === "string") return data.detail;
      if (isObject(data.detail) && typeof data.detail.message === "string") return data.detail.message;
      if (typeof data.message === "string") return data.message;
    }
  } catch { /* JSON이 아닌 프록시 오류는 HTTP 상태로 표시합니다. */ }
  return `실험실 요청 실패 (HTTP ${response.status})`;
}

export async function requestJson<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await fetch(`${LAB_API}${path}`, {
    ...options,
    headers: { ...(options.body ? { "Content-Type": "application/json" } : {}), ...options.headers },
  });
  if (!response.ok) throw new LabApiError(await errorMessage(response), response.status);
  if (response.status === 204) return undefined as T;
  return await response.json() as T;
}

export function parseLabEvent(line: string): LabEvent {
  let value: unknown;
  try { value = JSON.parse(line); }
  catch { throw new Error("실행 스트림의 JSON 형식이 올바르지 않습니다."); }
  if (!isObject(value) || typeof value.run_id !== "string" || !value.run_id
    || typeof value.seq !== "number" || !Number.isSafeInteger(value.seq) || value.seq < 0
    || typeof value.type !== "string" || !value.type || !isObject(value.data)) {
    throw new Error("실행 스트림의 이벤트 형식이 올바르지 않습니다.");
  }
  return value as LabEvent;
}

const terminalTypes = new Set(["run_finished", "run_error", "run_cancelled"]);

/** 청크·UTF-8·줄 경계가 네트워크 패킷과 일치한다는 가정 없이 읽습니다. */
export async function readLabEvents(
  response: Response, runId: string, onEvent: (event: LabEvent) => void, signal?: AbortSignal,
): Promise<void> {
  if (!response.ok) throw new LabApiError(await errorMessage(response), response.status);
  if (!response.body) throw new Error("서버에서 실행 스트림을 받지 못했습니다.");
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  const encoder = new TextEncoder();
  let buffer = "", received = 0, lastSeq = -1, terminal = false, reachedEof = false;
  const abort = () => { void reader.cancel().catch(() => undefined); };
  const assertActive = () => { if (signal?.aborted) throw new DOMException("실행을 중단했습니다.", "AbortError"); };
  const consume = (line: string) => {
    if (!line.trim()) return;
    if (encoder.encode(line).byteLength > MAX_EVENT_BYTES) throw new Error("실행 이벤트가 크기 상한을 초과했습니다.");
    const event = parseLabEvent(line);
    if (event.run_id !== runId) return; // 다른 실행의 늦은 이벤트는 현재 화면에 반영하지 않습니다.
    if (terminal) throw new Error("종료 이벤트 뒤에 추가 실행 이벤트가 도착했습니다.");
    if (event.seq <= lastSeq) return;
    if (event.seq !== lastSeq + 1) throw new Error("실행 이벤트 순서가 누락되었습니다.");
    lastSeq = event.seq;
    onEvent(event);
    terminal = terminalTypes.has(event.type);
  };
  signal?.addEventListener("abort", abort, { once: true });
  try {
    assertActive();
    while (true) {
      const { done, value } = await reader.read();
      assertActive();
      if (done) {
        reachedEof = true;
        buffer += decoder.decode();
        if (buffer.trim()) consume(buffer);
        break;
      }
      received += value.byteLength;
      if (received > MAX_STREAM_BYTES) throw new Error("실행 스트림이 크기 상한을 초과했습니다.");
      buffer += decoder.decode(value, { stream: true });
      let end: number;
      while ((end = buffer.indexOf("\n")) >= 0) {
        const line = buffer.slice(0, end);
        buffer = buffer.slice(end + 1);
        consume(line);
      }
      if (encoder.encode(buffer).byteLength > MAX_EVENT_BYTES) throw new Error("실행 이벤트가 크기 상한을 초과했습니다.");
    }
    if (!terminal) throw new Error("정상 완료·취소·오류 이벤트 전에 연결이 종료됐습니다.");
  } finally {
    signal?.removeEventListener("abort", abort);
    // 정상 terminal을 받으면 EOF까지 읽어 서버의 history commit·응답 정리가 끝나게 합니다.
    if (!reachedEof) { try { await reader.cancel(); } catch { /* 종료된 스트림도 잠금은 해제합니다. */ } }
    reader.releaseLock();
  }
}

type RunInput = Pick<LabRun, "run_id" | "kind" | "question" | "preset" | "retrieval_mode" | "search_scope"
  | "rerank_enabled" | "pin_artwork_description" | "include_display_summary" | "unconfirmed_artwork"
  | "prompt_mode" | "final_k" | "rewrite_service_tier" | "generation_service_tier">;

export async function streamRun(
  sessionId: string, input: RunInput,
  onEvent: (event: LabEvent) => void, signal: AbortSignal,
): Promise<void> {
  const response = await fetch(`${LAB_API}/sessions/${encodeURIComponent(sessionId)}/runs`, {
    method: "POST", headers: { "Content-Type": "application/json", Accept: "application/x-ndjson" },
    body: JSON.stringify(input), signal,
  });
  await readLabEvents(response, input.run_id, onEvent, signal);
}

export function createRun(input: RunInput & Pick<LabRun, "session_id" | "artwork">): LabRun {
  return { ...input, schema_version: "gta-rag-lab-run-v1", started_at: new Date().toISOString(),
    status: "running", answer: "", events: [], truncated: false, stream_complete: false };
}

export function runRetrievalMode(run: LabRun): RetrievalMode {
  const settings = run.events.find(event => event.type === "run_started")?.data.settings;
  const recorded = isObject(settings) ? settings.retrieval_mode : undefined;
  const mode = recorded ?? run.retrieval_mode;
  return mode === "bm25" || mode === "hybrid" ? mode : "dense";
}

/** 서버가 기록한 범위를 우선하며 과거 기록은 현재 화면 설정으로 추정하지 않습니다. */
export function runSearchScope(run: LabRun): SearchScope | undefined {
  const settings = run.events.find(event => event.type === "run_started")?.data.settings;
  const recorded = isObject(settings) ? settings.search_scope : undefined;
  if (recorded === "room" || recorded === "corpus") return recorded;
  const scope = [...run.events].reverse().find(event => event.type === "retrieval")?.data.scope;
  const actual = isObject(scope) ? scope.search_scope : undefined;
  if (actual === "room" || actual === "corpus") return actual;
  return run.search_scope === "room" || run.search_scope === "corpus" ? run.search_scope : undefined;
}

/** intro 요청도 미적중이면 실시간 RAG를 쓰므로 실제 적중 이벤트로만 구분합니다. */
export function isPrecomputedIntro(run: LabRun): boolean {
  return [...run.events].reverse().find(event => event.type === "auto_commentary")?.data.status === "hit";
}

export function identificationNotice(run: LabRun): string | undefined {
  const end = run.events.at(-1);
  if (end?.type === "run_finished" && end.data.outcome === "artwork_identification_required" && typeof end.data.notice === "string") {
    return end.data.notice;
  }
}

export type CandidateRank = { rank: number; score?: number };
export type CandidateComparison = {
  chunkId: string; evidence: Record<string, unknown>; selected: boolean;
  dense?: CandidateRank; bm25?: CandidateRank; rrf?: CandidateRank;
};

/** 분기별 점수는 서로 다른 척도입니다. 청크 ID로 연결하되 합산하거나 덮어쓰지 않습니다. */
export function compareCandidates(run: LabRun): CandidateComparison[] {
  const rows = new Map<string, CandidateComparison>();
  const latest = (type: string) => [...run.events].reverse().find(event => event.type === type);
  const add = (value: unknown, source?: "dense" | "bm25" | "rrf", selected = false) => {
    if (!Array.isArray(value)) return;
    value.forEach((evidence, index) => {
      if (!isObject(evidence) || typeof evidence.chunk_id !== "string") return;
      const row = rows.get(evidence.chunk_id) ?? { chunkId: evidence.chunk_id, evidence, selected: false };
      row.evidence = evidence;
      row.selected ||= selected;
      if (source) row[source] = { rank: index + 1,
        ...(typeof evidence.score === "number" && Number.isFinite(evidence.score) ? { score: evidence.score } : {}) };
      rows.set(row.chunkId, row);
    });
  };
  const mode = runRetrievalMode(run);
  const branches = run.events.filter(event => event.type === "retrieval_branch");
  for (const branch of ["dense", "bm25"] as const) {
    const event = [...branches].reverse().find(event => event.data.branch === branch);
    add(event?.data.candidates, branch);
  }
  const fusion = latest("retrieval_fusion");
  add(fusion?.data.candidates, "rrf");
  const fallback = latest("retrieval_candidates")?.data.candidates;
  // 예전 실행에는 분기 이벤트가 없으며 retrieval_candidates.score가 해당 방식의 점수입니다.
  add(fallback, mode === "hybrid" ? fusion ? undefined : "rrf" : branches.length ? undefined : mode);
  add(latest("retrieval")?.data.evidence, undefined, true);
  const order = mode === "hybrid" ? "rrf" : mode;
  return [...rows.values()].sort((left, right) => (left[order]?.rank ?? Infinity) - (right[order]?.rank ?? Infinity));
}

/** 각 행은 한 실행입니다. 일부 기록이 잘렸으면 truncated 상태도 내보냅니다. */
export function exportRuns(runs: readonly LabRun[]): string {
  return runs.map(run => JSON.stringify(run)).join("\n") + (runs.length ? "\n" : "");
}

export class RunLog {
  private records: LabRun[] = [];
  readonly maxRuns: number;
  readonly maxBytes: number;
  evicted = 0;
  constructor(maxRuns = MAX_RUNS, maxBytes = MAX_LOG_BYTES) {
    if (!Number.isInteger(maxRuns) || maxRuns < 1 || !Number.isInteger(maxBytes) || maxBytes < 512) {
      throw new Error("기록 상한이 올바르지 않습니다.");
    }
    this.maxRuns = maxRuns;
    this.maxBytes = maxBytes;
  }
  get runs(): readonly LabRun[] { return this.records; }
  get bytes(): number { return this.size(this.records); }
  private size(records: readonly LabRun[]): number { return new TextEncoder().encode(exportRuns(records)).byteLength; }
  find(id: string | null): LabRun | undefined { return this.records.find(run => run.run_id === id); }
  add(run: LabRun): void {
    if (this.find(run.run_id)) throw new Error("같은 실행 ID를 두 번 추가할 수 없습니다.");
    if (this.records.some(item => item.status === "running")) throw new Error("진행 중인 실행이 있습니다.");
    if (this.size([run]) > this.maxBytes) throw new Error("입력이 브라우저 기록 상한을 초과했습니다.");
    this.records.push(run);
    this.prune(run.run_id);
  }
  private prune(protectedId: string): void {
    while (this.records.length > this.maxRuns || this.bytes > this.maxBytes) {
      const index = this.records.findIndex(run => run.run_id !== protectedId && run.status !== "running");
      if (index < 0) break;
      this.records.splice(index, 1);
      this.evicted++;
    }
  }
  accept(event: LabEvent): boolean {
    const index = this.records.findIndex(run => run.run_id === event.run_id);
    const prior = this.records[index];
    if (!prior || prior.status !== "running") return true;
    if (prior.events.length && event.seq <= prior.events.at(-1)!.seq) return true;
    const next: LabRun = { ...prior, events: [...prior.events, event] };
    if (event.type === "text_delta" && typeof event.data.text === "string") next.answer += event.data.text;
    if (event.type === "run_started" && typeof event.data.question === "string") next.question = event.data.question;
    if (event.type === "run_finished") {
      // 서버 완료 이벤트와 HTTP 스트림 종료는 구분합니다. EOF 전의 오류·취소를 숨기지 않습니다.
      if (typeof event.data.answer === "string") next.answer = event.data.answer;
    } else if (event.type === "run_error") next.status = "error";
    else if (event.type === "run_cancelled") next.status = "cancelled";
    this.records[index] = next;
    this.prune(next.run_id);
    if (this.bytes > this.maxBytes) {
      // 단일 실행이 상한을 넘으면 이전 기록을 유지하고 caller가 요청을 취소합니다.
      const currentIndex = this.records.findIndex(run => run.run_id === prior.run_id);
      this.records[currentIndex] = { ...prior, truncated: true, status: "cancelled",
        client_message: "브라우저 기록 용량 상한에 도달해 실행을 중단했습니다." };
      while (this.bytes > this.maxBytes && this.records[currentIndex].events.length) this.records[currentIndex].events.pop();
      if (this.bytes > this.maxBytes) this.records[currentIndex].answer = "";
      if (this.bytes > this.maxBytes) delete this.records[currentIndex].client_message;
      if (this.bytes > this.maxBytes) { this.records.splice(currentIndex, 1); this.evicted++; }
      return false;
    }
    return true;
  }
  confirmStreamEnd(id: string): void {
    const run = this.find(id);
    if (!run) return;
    run.stream_complete = true;
    if (run.status === "running" && run.events.at(-1)?.type === "run_finished") run.status = "completed";
  }
  markEnded(id: string, status: "cancelled" | "error", message: string, clientElapsedMs?: number): void {
    const run = this.find(id);
    if (!run) return;
    if (run.status === "running") {
      run.status = status;
      run.client_message = message.slice(0, 500);
    } else if (!run.truncated || run.status !== "cancelled" || run.client_elapsed_ms !== undefined) {
      return;
    }
    // accept()가 기록 상한으로 먼저 중단했더라도 당시 추정 시간은 같은 상한 안에서 보존합니다.
    if (clientElapsedMs !== undefined && Number.isFinite(clientElapsedMs) && clientElapsedMs >= 0) {
      run.client_elapsed_ms = clientElapsedMs;
    }
    while (this.bytes > this.maxBytes && run.events.length) { run.events.pop(); run.truncated = true; }
    if (this.bytes > this.maxBytes) { run.answer = ""; run.truncated = true; }
    if (this.bytes > this.maxBytes) delete run.client_message;
    if (this.bytes > this.maxBytes) { this.records = this.records.filter(item => item !== run); this.evicted++; }
  }
}
