/** 서버 단계 시간과 화면의 진행 중 추정 시간을 분리합니다. 시계는 실행 ID별로 보관합니다. */
import type { LabEvent, LabRun } from "./client";
import { isPrecomputedIntro, runRetrievalMode } from "./client.ts";

export type StageName = "routing" | "rewriting" | "retrieval" | "embedding" | "dense_search"
  | "bm25_tokenization" | "bm25_search" | "fusion" | "reranking" | "generation";
export type StageTiming = {
  status: "waiting" | "running" | "completed" | "cancelled" | "error" | "skipped" | "unavailable" | "not_run" | "unmeasured";
  durationMs?: number;
  estimated?: boolean;
  fallback?: boolean;
};
type Clock = { receivedAt: number; elapsedMs: number; stopped: boolean };

function milliseconds(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;
}
function terminal(run: LabRun): LabEvent | undefined {
  return [...run.events].reverse().find(event => ["run_finished", "run_error", "run_cancelled"].includes(event.type));
}
function record(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

export class RunClock {
  private clocks = new Map<string, Clock>();
  private now: () => number;

  constructor(now: () => number = () => performance.now()) { this.now = now; }

  start(run: LabRun): void {
    this.clocks.set(run.run_id, { receivedAt: this.now(), elapsedMs: 0, stopped: false });
  }

  retain(runs: readonly LabRun[]): void {
    const ids = new Set(runs.map(run => run.run_id));
    for (const id of this.clocks.keys()) if (!ids.has(id)) this.clocks.delete(id);
  }

  accept(run: LabRun, event: LabEvent): void {
    const clock = this.clocks.get(run.run_id);
    if (!clock || clock.stopped || event.run_id !== run.run_id) return;
    const elapsedMs = milliseconds(event.elapsed_ms) ?? milliseconds(event.data.elapsed_ms);
    if (elapsedMs !== undefined) {
      clock.elapsedMs = elapsedMs;
      clock.receivedAt = this.now();
    }
    if (["run_finished", "run_error", "run_cancelled"].includes(event.type)) {
      clock.elapsedMs = this.elapsed(run);
      clock.stopped = true;
    }
  }

  stop(run: LabRun): void {
    const clock = this.clocks.get(run.run_id);
    if (!clock || clock.stopped) return;
    clock.elapsedMs = this.elapsed(run);
    clock.stopped = true;
  }

  elapsed(run: LabRun): number {
    const end = terminal(run);
    const serverMs = milliseconds(end?.elapsed_ms) ?? milliseconds(end?.data.elapsed_ms);
    if (serverMs !== undefined) return serverMs;
    if (run.client_elapsed_ms !== undefined) return run.client_elapsed_ms;
    const clock = this.clocks.get(run.run_id);
    return clock ? clock.elapsedMs + (clock.stopped ? 0 : Math.max(0, this.now() - clock.receivedAt)) : 0;
  }

  /** 응답 헤더의 서버 보고값입니다. 전체 Embedding 시간에서 빼거나 로컬 시계로 추정하지 않습니다. */
  embeddingProcessing(run: LabRun): StageTiming {
    const total = this.stage(run, "embedding");
    if (runRetrievalMode(run) === "bm25") return { status: "skipped" };
    if (["skipped", "unavailable", "not_run"].includes(total.status)) return { status: total.status };
    const saved = record(record(terminal(run)?.data.timings).embedding);
    const response = [...run.events].reverse().find(event => event.type === "embedding_response");
    // 명시적인 null도 최종 측정 결과이므로 이전 이벤트의 숫자로 대체하지 않습니다.
    const hasSaved = Object.hasOwn(saved, "openai_processing_ms");
    const value = hasSaved ? saved.openai_processing_ms : response?.data.openai_processing_ms;
    const durationMs = milliseconds(value);
    if (durationMs !== undefined) return { status: "completed", durationMs };
    if (hasSaved || response || !["waiting", "running"].includes(total.status)) return { status: "unmeasured" };
    return { status: "waiting" };
  }

  stage(run: LabRun, stage: StageName): StageTiming {
    if (isPrecomputedIntro(run)) return { status: "skipped" };
    const end = terminal(run);
    const policy = stage === "routing" ? run.events.find(event => event.type === "decision")
      : stage === "rewriting" ? run.events.find(event => event.type === "rewrite") : undefined;
    const saved = record(record(end?.data.timings)[stage]);
    const finish = [...run.events].reverse().find(event => event.type === "stage_finished" && event.data.stage === stage);
    const result = saved.status ? saved : finish?.data;
    if (result && ["completed", "cancelled", "error"].includes(String(result.status))) {
      return { status: result.status as StageTiming["status"], durationMs: milliseconds(result.duration_ms),
        ...(stage === "routing" && policy?.data.status === "fallback" ? { fallback: true } : {}) };
    }
    const start = run.events.find(event => event.type === "stage_started" && event.data.stage === stage);
    if (start) {
      const startedMs = milliseconds(start.elapsed_ms);
      const status = run.status === "running" && !end ? "running"
        : end?.type === "run_error" || run.status === "error" ? "error" : "cancelled";
      return { status, durationMs: startedMs === undefined ? undefined : Math.max(0, this.elapsed(run) - startedMs), estimated: true };
    }
    if (policy?.data.status === "skipped") return { status: "skipped" };
    if (policy?.data.status === "applied" || policy?.data.status === "fallback") return { status: "unmeasured" };
    if (stage === "retrieval") {
      const retrieval = run.events.find(event => event.type === "retrieval");
      if (retrieval?.data.status === "not_requested") return { status: "skipped" };
      if (retrieval?.data.status === "unavailable") return { status: "unavailable" };
    }
    if (["embedding", "dense_search", "bm25_tokenization", "bm25_search", "fusion", "reranking"].includes(stage)) {
      if (stage === "reranking" && (!run.rerank_enabled || run.events.some(
        event => event.type === "retrieval" && (event.data.status === "empty"
          || (Array.isArray(event.data.pinned_evidence) && Array.isArray(event.data.evidence) && !event.data.evidence.length)),
      ))) return { status: "skipped" };
      const mode = runRetrievalMode(run);
      if ((mode === "bm25" && (stage === "embedding" || stage === "dense_search"))
        || (mode === "dense" && (stage === "bm25_tokenization" || stage === "bm25_search"))
        || (stage === "fusion" && mode !== "hybrid")) return { status: "skipped" };
      if (stage === "bm25_search" && run.events.some(event => event.type === "bm25_query" && event.data.status === "empty")) {
        return { status: "skipped" };
      }
      const parent = this.stage(run, "retrieval");
      if (parent.status === "skipped" || parent.status === "unavailable") return { status: parent.status };
      // 세부 계측 도입 전의 완료 기록에는 하위 단계 시간이 없습니다.
      if (parent.status === "completed") return { status: "unmeasured" };
      if (["error", "cancelled", "not_run"].includes(parent.status)) return { status: "not_run" };
    }
    return { status: run.status === "running" && !end ? "waiting" : "not_run" };
  }
}

export function formatStageTiming(timing: StageTiming, unit: "seconds" | "milliseconds" = "seconds"): string {
  const labels: Record<StageTiming["status"], string> = {
    waiting: "대기", running: "진행 중", completed: "완료", cancelled: "중단",
    error: "오류", skipped: "생략", unavailable: "검색 불가", not_run: "미실행", unmeasured: "미측정",
  };
  const value = timing.durationMs === undefined ? "" : unit === "milliseconds"
    ? `${timing.durationMs.toFixed(1)} ms` : `${(timing.durationMs / 1000).toFixed(1)}초`;
  const duration = value ? ` · ${timing.estimated ? "약 " : ""}${value}` : "";
  const label = timing.fallback ? timing.status === "error" ? "오류 후 기본 정책" : "기본 정책 적용" : labels[timing.status];
  return label + duration;
}
