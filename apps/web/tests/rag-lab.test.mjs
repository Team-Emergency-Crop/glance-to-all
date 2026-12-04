import assert from "node:assert/strict";
import { test } from "node:test";
import { LabApiError, MAX_EVENT_BYTES, RunLog, compareCandidates, createRun, exportRuns, isPrecomputedIntro, modeReadiness,
  identificationNotice, parseLabEvent, readLabEvents, requestJson, runRetrievalMode, streamRun } from "../src/rag-lab/client.ts";
import { RunClock, formatStageTiming } from "../src/rag-lab/timing.ts";

const event = (seq, type, data = {}, run_id = "run-1") => ({ run_id, seq, type, data });
const encode = value => new TextEncoder().encode(value);
function response(parts, cleanup = () => {}) {
  return new Response(new ReadableStream({
    start(controller) { for (const part of parts) controller.enqueue(typeof part === "string" ? encode(part) : part); controller.close(); },
    cancel: cleanup,
  }), { headers: { "Content-Type": "application/x-ndjson" } });
}
const run = (id = "run-1") => createRun({ run_id: id, session_id: "session-1", artwork: { id: "760_27001", title: "뿔잔" }, kind: "question", preset: "conditional", question: "왜 가야에서 만들었다고 보나요?" });

test("event parser rejects malformed shapes without echoing raw input", () => {
  assert.deepEqual(parseLabEvent(JSON.stringify(event(0, "run_started"))), event(0, "run_started"));
  for (const value of ["private broken json", "null", "[]", JSON.stringify({ ...event(0, "start"), data: null }), JSON.stringify(event(-1, "start"))]) {
    assert.throws(() => parseLabEvent(value), error => !error.message.includes("private"));
  }
});

test("NDJSON handles arbitrary UTF-8 boundaries, CRLF, and terminal EOF without newline", async () => {
  const source = [event(0, "run_started"), event(1, "text_delta", { text: "고려 청자입니다. 🏺" }), event(2, "run_finished", { status: "completed" })].map(JSON.stringify).join("\r\n");
  const bytes = encode(source), parts = [];
  for (let i = 0; i < bytes.length; i += 3) parts.push(bytes.slice(i, i + 3));
  const received = [];
  await readLabEvents(response(parts), "run-1", e => received.push(e));
  assert.equal(received.length, 3);
  assert.equal(received[1].data.text, "고려 청자입니다. 🏺");
});

test("stale run IDs and duplicate sequences do not alter the active run", async () => {
  const rows = [event(44, "text_delta", { text: "stale" }, "other"), event(0, "run_started"), event(0, "run_started"), event(1, "run_cancelled")];
  const received = [];
  await readLabEvents(response([rows.map(JSON.stringify).join("\n")]), "run-1", e => received.push(e));
  assert.deepEqual(received.map(e => e.type), ["run_started", "run_cancelled"]);
});

test("missing sequences and premature EOF are errors, not successful completion", async () => {
  await assert.rejects(readLabEvents(response([JSON.stringify(event(0, "run_started"))]), "run-1", () => {}), /종료/);
  await assert.rejects(readLabEvents(response([JSON.stringify(event(1, "run_finished"))]), "run-1", () => {}), /순서/);
});

test("aborting an idle stream releases its reader and invokes cancellation", async () => {
  const controller = new AbortController();
  let cancelled = false;
  const stream = new ReadableStream({ cancel() { cancelled = true; } });
  const result = readLabEvents(new Response(stream), "run-1", () => {}, controller.signal);
  controller.abort();
  await assert.rejects(result, { name: "AbortError" });
  assert.equal(cancelled, true);
  assert.equal(stream.locked, false);
});

test("normal terminal waits for HTTP EOF instead of cancelling server cleanup", async () => {
  let controller, cancelled = false, resolved = false;
  const stream = new ReadableStream({ start(value) { controller = value; }, cancel() { cancelled = true; } });
  controller.enqueue(encode(JSON.stringify(event(0, "run_finished")) + "\n"));
  const pending = readLabEvents(new Response(stream), "run-1", () => {}).then(() => { resolved = true; });
  await new Promise(resolve => setTimeout(resolve, 5));
  assert.equal(resolved, false);
  assert.equal(cancelled, false);
  controller.close();
  await pending;
  assert.equal(cancelled, false);
  assert.equal(stream.locked, false);
});

test("oversized pending events are bounded and invalid UTF-8 is rejected", async () => {
  await assert.rejects(readLabEvents(response(["x".repeat(MAX_EVENT_BYTES + 1)]), "run-1", () => {}), /크기/);
  await assert.rejects(readLabEvents(response([new Uint8Array([255])]), "run-1", () => {}));
});

test("HTTP API errors preserve normalized messages and status", async () => {
  const original = globalThis.fetch;
  globalThis.fetch = async () => new Response(JSON.stringify({ detail: "세션이 만료됐습니다." }), { status: 404 });
  try {
    await assert.rejects(requestJson("/sessions/example"), e => e instanceof LabApiError && e.status === 404 && e.message === "세션이 만료됐습니다.");
  } finally { globalThis.fetch = original; }
});

test("streamRun sends one POST with the same run id and abort signal", async () => {
  const original = globalThis.fetch, controller = new AbortController();
  let calls = 0;
  const input = { run_id: "run-1", kind: "intro", question: "", preset: "baseline", include_display_summary: true };
  globalThis.fetch = async (url, options) => {
    calls++;
    assert.equal(url, "/api/rag-lab/sessions/session-1/runs");
    assert.equal(options.method, "POST");
    assert.deepEqual(JSON.parse(options.body), input);
    assert.equal(options.signal, controller.signal);
    return response([JSON.stringify(event(0, "run_finished"))]);
  };
  try { await streamRun("session-1", input, () => {}, controller.signal); assert.equal(calls, 1); }
  finally { globalThis.fetch = original; }
});

test("identification notice completes without generated text and remains visible in the exported turn", () => {
  const log = new RunLog();
  log.add({ ...run(), unconfirmed_artwork: true });
  log.accept(event(0, "run_started", { artwork: null }));
  assert.equal(identificationNotice(log.find("run-1")), undefined);
  log.accept(event(1, "run_finished", { status: "completed", outcome: "artwork_identification_required",
    notice: "식별할 수 없습니다.", answer: "", first_text_ms: null }));
  log.confirmStreamEnd("run-1");
  const saved = JSON.parse(exportRuns(log.runs));
  assert.equal(saved.status, "completed");
  assert.equal(saved.answer, "");
  assert.equal(saved.unconfirmed_artwork, true);
  assert.equal(identificationNotice(saved), "식별할 수 없습니다.");
});

test("browser records preserve exact prompts, input history and partial error answers for export", () => {
  const log = new RunLog();
  log.add(run());
  const history = [{ role: "assistant", text: "이전 답변" }];
  const instructions = "첫 번째 줄\n두 번째 줄";
  log.accept(event(0, "run_started", { history, question: "원래 질문" }));
  log.accept(event(1, "prompt", { purpose: "answer", instructions, input_text: "{\"question\":\"질문\"}" }));
  log.accept(event(2, "text_delta", { text: "부분 답변" }));
  log.accept(event(3, "run_error", { message: "공급자 오류" }));
  const exported = exportRuns(log.runs);
  assert.equal(exported.trimEnd().split("\n").length, 1);
  const saved = JSON.parse(exported);
  assert.equal(saved.status, "error");
  assert.equal(saved.answer, "부분 답변");
  assert.deepEqual(saved.events[0].data.history, history);
  assert.equal(saved.events[1].data.instructions, instructions);
});

test("display summaries stay with their run and do not become part of the streamed answer", () => {
  const log = new RunLog();
  log.add({ ...run("a"), include_display_summary: true });
  const display = { title: "뿔잔", summary: "의례에 쓰인 것으로 추정됩니다." };
  log.accept(event(0, "text_delta", { text: "첫 문장. " }, "a"));
  log.accept(event(1, "display_summary", display, "a"));
  log.accept(event(2, "text_delta", { text: "다음 문장." }, "a"));
  log.accept(event(3, "run_finished", {}, "a"));
  log.confirmStreamEnd("a");
  log.add(run("b"));
  const [first, second] = exportRuns(log.runs).trimEnd().split("\n").map(line => JSON.parse(line));
  assert.equal(first.answer, "첫 문장. 다음 문장.");
  assert.deepEqual(first.events.find(e => e.type === "display_summary").data, display);
  assert.equal(second.events.length, 0);
});

test("record count evicts oldest completed runs and blocks simultaneous active runs", () => {
  const log = new RunLog(2, 20000);
  log.add(run("a"));
  assert.throws(() => log.add(run("b")), /진행/);
  log.accept(event(0, "run_finished", {}, "a"));
  log.confirmStreamEnd("a");
  log.add(run("b")); log.markEnded("b", "cancelled", "중단");
  log.add(run("c"));
  assert.deepEqual(log.runs.map(r => r.run_id), ["b", "c"]);
  assert.equal(log.evicted, 1);
});

test("single-run byte overflow stops recording, marks truncation, and stays bounded", () => {
  const log = new RunLog(20, 1500);
  log.add(run());
  log.accept(event(0, "run_started"));
  assert.equal(log.accept(event(1, "prompt", { input_text: "큰 입력".repeat(1000) })), false);
  assert.ok(log.bytes <= 1500);
  assert.equal(log.find("run-1").truncated, true);
  assert.equal(log.find("run-1").status, "cancelled");
});

test("ended run ignores late deltas; cancellation is recorded separately from server events", () => {
  const log = new RunLog(); log.add(run());
  log.accept(event(0, "text_delta", { text: "앞부분" }));
  log.markEnded("run-1", "cancelled", "작품 전환");
  log.accept(event(1, "text_delta", { text: "늦은 응답" }));
  assert.equal(log.find("run-1").answer, "앞부분");
  assert.equal(log.find("run-1").client_message, "작품 전환");
  assert.equal(log.find("run-1").events.length, 1);
});

test("success is committed only after a valid terminal and HTTP EOF", async () => {
  const log = new RunLog(); log.add(run());
  const terminal = event(0, "run_finished", { answer: "정상 답변" });
  await readLabEvents(response([JSON.stringify(terminal)]), "run-1", e => {
    log.accept(e);
    assert.equal(log.find("run-1").status, "running");
    assert.equal(log.find("run-1").stream_complete, false);
  });
  log.confirmStreamEnd("run-1");
  assert.equal(log.find("run-1").status, "completed");
  assert.equal(log.find("run-1").stream_complete, true);
  log.markEnded("run-1", "error", "늦은 오류");
  assert.equal(log.find("run-1").status, "completed");
});

test("a protocol error after run_finished is exported as error rather than completed", async () => {
  const log = new RunLog(); log.add(run());
  const events = [event(0, "run_finished", { answer: "서버 답변" }), event(1, "text_delta", { text: "unexpected" })];
  try {
    await readLabEvents(response([events.map(JSON.stringify).join("\n")]), "run-1", e => log.accept(e));
    assert.fail("trailing event should fail");
  } catch (error) { log.markEnded("run-1", "error", error.message); }
  const saved = JSON.parse(exportRuns(log.runs));
  assert.equal(saved.status, "error");
  assert.equal(saved.stream_complete, false);
  assert.equal(saved.answer, "서버 답변");
  assert.equal(saved.events[0].type, "run_finished");
  assert.match(saved.client_message, /종료 이벤트 뒤/);
});

test("user cancellation after run_finished but before EOF stays cancelled", async () => {
  const log = new RunLog(); log.add(run());
  const controller = new AbortController();
  let source, finishedSeen;
  const seen = new Promise(resolve => { finishedSeen = resolve; });
  const stream = new ReadableStream({ start(c) { source = c; } });
  const pending = readLabEvents(new Response(stream), "run-1", e => { log.accept(e); finishedSeen(); }, controller.signal);
  source.enqueue(encode(JSON.stringify(event(0, "run_finished", { answer: "서버 답변" })) + "\n"));
  await seen;
  log.markEnded("run-1", "cancelled", "사용자가 종료 확인 전에 중단했습니다.");
  controller.abort();
  await assert.rejects(pending, { name: "AbortError" });
  assert.equal(log.find("run-1").status, "cancelled");
  assert.equal(log.find("run-1").stream_complete, false);
  assert.equal(log.find("run-1").answer, "서버 답변");
});

test("OpenAI processing header is separate from the unchanged total embedding duration", () => {
  for (const value of [0, 125.25, 4000]) {
    const t = timedRun();
    t.send("stage_started", 100, { stage: "retrieval" });
    t.send("stage_started", 110, { stage: "embedding" });
    t.send("embedding_response", 150, { openai_processing_ms: value });
    t.tick(500);
    assert.deepEqual(t.clock.embeddingProcessing(t.current()), { status: "completed", durationMs: value });
    assert.equal(t.clock.stage(t.current(), "embedding").durationMs, 540);
    t.send("stage_finished", 3110, { stage: "embedding", status: "completed", duration_ms: 3000 });
    assert.equal(t.clock.stage(t.current(), "embedding").durationMs, 3000);
    assert.deepEqual(t.clock.embeddingProcessing(t.current()), { status: "completed", durationMs: value });
    assert.equal(formatStageTiming(t.clock.embeddingProcessing(t.current()), "milliseconds"), `완료 · ${value.toFixed(1)} ms`);
  }
});

test("missing and invalid processing values are unmeasured rather than zero", () => {
  for (const value of [undefined, null, -1, NaN, Infinity, "125", true]) {
    const t = timedRun();
    t.send("stage_started", 100, { stage: "embedding" });
    t.send("embedding_response", 200, { openai_processing_ms: value });
    assert.deepEqual(t.clock.embeddingProcessing(t.current()), { status: "unmeasured" });
    assert.equal(formatStageTiming(t.clock.embeddingProcessing(t.current()), "milliseconds"), "미측정");
  }
});

test("processing waits for headers and becomes unmeasured after a response-less failure or legacy completion", () => {
  const t = timedRun();
  assert.deepEqual(t.clock.embeddingProcessing(t.current()), { status: "waiting" });
  t.send("stage_started", 100, { stage: "embedding" });
  assert.deepEqual(t.clock.embeddingProcessing(t.current()), { status: "waiting" });
  t.send("stage_finished", 200, { stage: "embedding", status: "error", duration_ms: 100 });
  assert.deepEqual(t.clock.embeddingProcessing(t.current()), { status: "unmeasured" });
  const legacy = timedRun();
  legacy.send("stage_finished", 900, { stage: "retrieval", status: "completed", duration_ms: 800 });
  legacy.send("run_finished", 1000);
  assert.deepEqual(legacy.clock.embeddingProcessing(legacy.current()), { status: "unmeasured" });
});

test("processing measurement survives cancellation in the terminal snapshot and JSONL export", () => {
  const t = timedRun();
  t.send("run_cancelled", 1700, { timings: {
    embedding: { status: "cancelled", started_ms: 100, duration_ms: 1600, openai_processing_ms: 72.5 },
  } });
  const exported = JSON.parse(exportRuns(t.log.runs));
  const clock = new RunClock();
  assert.deepEqual(clock.stage(exported, "embedding"), { status: "cancelled", durationMs: 1600 });
  assert.deepEqual(clock.embeddingProcessing(exported), { status: "completed", durationMs: 72.5 });
  assert.equal(exported.events[0].data.timings.embedding.openai_processing_ms, 72.5);
});

test("terminal processing null overrides earlier headers and an absent snapshot field preserves the event", () => {
  for (const saved of [{ openai_processing_ms: null }, {}, { openai_processing_ms: 12 }]) {
    const t = timedRun();
    t.send("stage_started", 100, { stage: "embedding" });
    t.send("embedding_response", 200, { openai_processing_ms: 50 });
    t.send("run_finished", 1000, { timings: {
      embedding: { status: "completed", duration_ms: 900, ...saved },
    } });
    const expected = saved.openai_processing_ms === null ? { status: "unmeasured" }
      : { status: "completed", durationMs: saved.openai_processing_ms ?? 50 };
    assert.deepEqual(t.clock.embeddingProcessing(t.current()), expected);
  }
});

test("BM25-only and skipped retrieval do not claim a missing processing measurement", () => {
  const bm25 = timedRun();
  bm25.send("run_started", 0, { settings: { retrieval_mode: "bm25" } });
  assert.deepEqual(bm25.clock.embeddingProcessing(bm25.current()), { status: "skipped" });
  for (const [status, expected] of [["not_requested", "skipped"], ["unavailable", "unavailable"]]) {
    const t = timedRun();
    t.send("retrieval", 100, { status });
    assert.deepEqual(t.clock.embeddingProcessing(t.current()), { status: expected });
  }
  const failedBeforeEmbedding = timedRun();
  failedBeforeEmbedding.send("stage_finished", 100, { stage: "retrieval", status: "error", duration_ms: 100 });
  assert.deepEqual(failedBeforeEmbedding.clock.embeddingProcessing(failedBeforeEmbedding.current()), { status: "not_run" });
});

test("processing measurements stay with their run and the latest response event", () => {
  const t = timedRun();
  t.send("stage_started", 100, { stage: "embedding" });
  t.send("embedding_response", 200, { openai_processing_ms: 42 });
  const other = run("run-2");
  other.events = [event(0, "stage_finished", { stage: "embedding", status: "completed", duration_ms: 900 }, "run-2")];
  assert.deepEqual(t.clock.embeddingProcessing(other), { status: "unmeasured" });
  assert.deepEqual(t.clock.embeddingProcessing(t.current()), { status: "completed", durationMs: 42 });
  t.send("embedding_response", 300, { openai_processing_ms: null });
  assert.deepEqual(t.clock.embeddingProcessing(t.current()), { status: "unmeasured" });
  assert.equal(JSON.parse(exportRuns(t.log.runs)).events[1].data.openai_processing_ms, 42);
});

function timedRun(maxBytes = 5 * 1024 * 1024) {
  let now = 10000;
  const log = new RunLog(20, maxBytes), clock = new RunClock(() => now);
  log.add(run()); clock.start(log.find("run-1"));
  let seq = 0;
  return {
    log, clock,
    current: () => log.find("run-1"),
    tick: ms => { now += ms; },
    send(type, elapsed_ms, data = {}) {
      const e = { ...event(seq++, type, data), elapsed_ms };
      assert.equal(log.accept(e), true);
      clock.accept(log.find("run-1"), e);
    },
  };
}

test("Cohere reranking reports measured duration only for a stage that ran", () => {
  const t = timedRun();
  assert.equal(t.clock.stage(t.current(), "reranking").status, "skipped");
  t.current().rerank_enabled = true;
  assert.equal(t.clock.stage(t.current(), "reranking").status, "waiting");
  t.send("stage_started", 120, { stage: "reranking" });
  assert.equal(t.clock.stage(t.current(), "reranking").status, "running");
  t.send("stage_finished", 170, { stage: "reranking", status: "completed", duration_ms: 50 });
  assert.equal(formatStageTiming(t.clock.stage(t.current(), "reranking"), "milliseconds"), "완료 · 50.0 ms");
  const empty = timedRun();
  empty.current().rerank_enabled = true;
  empty.send("retrieval", 111, { status: "empty" });
  assert.deepEqual(empty.clock.stage(empty.current(), "reranking"), { status: "skipped" });

  const pinnedOnly = timedRun();
  pinnedOnly.current().rerank_enabled = true;
  pinnedOnly.send("retrieval", 111, { status: "found", pinned_evidence: [{ chunk_id: "desc" }], evidence: [] });
  assert.deepEqual(pinnedOnly.clock.stage(pinnedOnly.current(), "reranking"), { status: "skipped" });

  const cancelled = timedRun();
  cancelled.current().rerank_enabled = true;
  cancelled.send("run_cancelled", 90, { timings: { reranking: { status: "cancelled", duration_ms: 17 } } });
  const saved = JSON.parse(exportRuns(cancelled.log.runs));
  assert.deepEqual(cancelled.clock.stage(saved, "reranking"), { status: "cancelled", durationMs: 17 });
});

test("precomputed intro preserves provenance and sources without inventing search or generation times", () => {
  const t = timedRun();
  t.current().kind = "intro";
  t.send("run_started", 0, { settings: { retrieval_mode: "hybrid" } });
  t.send("auto_commentary", 15, { status: "hit", origin: "precomputed", intro_version: "v1", kb_version: "a".repeat(64) });
  assert.equal(isPrecomputedIntro(t.current()), true);
  for (const stage of ["routing", "rewriting", "retrieval", "generation", "embedding", "dense_search", "bm25_tokenization", "bm25_search", "fusion", "reranking"]) {
    assert.deepEqual(t.clock.stage(t.current(), stage), { status: "skipped" });
  }
  assert.deepEqual(t.clock.embeddingProcessing(t.current()), { status: "skipped" });
  t.send("sources", 16, { sources: ["박물관 · 뿔잔 [doc-1; chunk-1]"] });
  t.send("text_delta", 17, { text: "저장된 소개문입니다." });
  t.send("run_finished", 20, { answer: "저장된 소개문입니다.", first_text_ms: 17, timings: {} });
  t.log.confirmStreamEnd("run-1");
  const saved = JSON.parse(exportRuns(t.log.runs));
  assert.equal(saved.status, "completed");
  assert.equal(saved.answer, "저장된 소개문입니다.");
  assert.equal(saved.events.find(e => e.type === "auto_commentary").data.intro_version, "v1");
  assert.deepEqual(saved.events.find(e => e.type === "sources").data.sources, ["박물관 · 뿔잔 [doc-1; chunk-1]"]);
  assert.deepEqual(compareCandidates(saved), []);
  assert.deepEqual(t.clock.stage(saved, "generation"), { status: "skipped" });
});

test("intro kind and cache miss retain live or legacy stage timing behavior", () => {
  const t = timedRun();
  t.current().kind = "intro";
  t.send("run_started", 0);
  assert.equal(isPrecomputedIntro(t.current()), false);
  assert.equal(t.clock.stage(t.current(), "retrieval").status, "waiting");
  t.send("auto_commentary", 10, { status: "miss", fallback: "live_rag" });
  t.send("stage_started", 20, { stage: "retrieval" });
  t.tick(40);
  assert.equal(isPrecomputedIntro(t.current()), false);
  assert.deepEqual(t.clock.stage(t.current(), "retrieval"), { status: "running", durationMs: 40, estimated: true });
  t.send("stage_finished", 60, { stage: "retrieval", status: "completed", duration_ms: 40 });
  assert.deepEqual(t.clock.stage(t.current(), "retrieval"), { status: "completed", durationMs: 40 });
});

test("stage timers exclude routing and rewriting, then freeze at server durations", () => {
  const t = timedRun();
  t.send("run_started", 0);
  t.send("prompt", 100, { purpose: "rewrite" });
  t.tick(500);
  assert.equal(t.clock.stage(t.current(), "generation").status, "waiting");
  assert.equal(t.clock.stage(t.current(), "retrieval").status, "waiting");
  t.send("stage_started", 700, { stage: "retrieval" });
  t.tick(350);
  assert.equal(t.clock.stage(t.current(), "retrieval").durationMs, 350);
  t.send("stage_finished", 1000, { stage: "retrieval", status: "completed", duration_ms: 300 });
  t.send("stage_started", 1010, { stage: "generation" });
  t.tick(2000);
  assert.equal(t.clock.stage(t.current(), "retrieval").durationMs, 300);
  assert.equal(t.clock.stage(t.current(), "generation").durationMs, 2000);
  t.send("stage_finished", 3200, { stage: "generation", status: "completed", duration_ms: 2190 });
  t.send("run_finished", 3210, { elapsed_ms: 3210 });
  t.tick(5000);
  assert.equal(t.clock.elapsed(t.current()), 3210);
  assert.equal(t.clock.stage(t.current(), "generation").durationMs, 2190);
  assert.equal(formatStageTiming(t.clock.stage(t.current(), "generation")), "완료 · 2.2초");
});

test("skipped and unavailable retrieval never show an invented zero-second search", () => {
  for (const [status, label] of [["not_requested", "생략"], ["unavailable", "검색 불가"]]) {
    const t = timedRun();
    t.send("retrieval", 100, { status });
    assert.equal(formatStageTiming(t.clock.stage(t.current(), "retrieval")), label);
    t.send("stage_started", 110, { stage: "generation" });
    t.tick(700);
    assert.equal(t.clock.stage(t.current(), "generation").durationMs, 700);
  }
});

test("terminal snapshots retain exact cancelled timings even if stage events were cleared", () => {
  const t = timedRun();
  t.send("run_cancelled", 2300, { timings: {
    retrieval: { started_ms: 200, status: "completed", duration_ms: 300 },
    generation: { started_ms: 510, status: "cancelled", duration_ms: 1790 },
  } });
  t.tick(3000);
  assert.equal(t.clock.stage(t.current(), "retrieval").status, "completed");
  assert.deepEqual(t.clock.stage(t.current(), "generation"), { status: "cancelled", durationMs: 1790 });
  assert.equal(JSON.parse(exportRuns(t.log.runs)).events[0].data.timings.generation.duration_ms, 1790);
});

test("local cancellation and connection errors freeze estimated elapsed time for export", () => {
  for (const status of ["cancelled", "error"]) {
    const t = timedRun();
    t.send("stage_started", 100, { stage: "generation" });
    t.tick(450);
    t.clock.stop(t.current());
    t.log.markEnded("run-1", status, "연결 종료", t.clock.elapsed(t.current()));
    t.tick(4000);
    assert.deepEqual(t.clock.stage(t.current(), "generation"), { status, durationMs: 450, estimated: true });
    assert.equal(JSON.parse(exportRuns(t.log.runs)).client_elapsed_ms, 550);
    t.send("text_delta", 9000, { text: "늦은 답변" });
    assert.equal(t.clock.elapsed(t.current()), 550);
  }
});

test("server errors stop the current stage and leave later stages unexecuted", () => {
  const t = timedRun();
  t.send("stage_started", 80, { stage: "retrieval" });
  t.send("run_error", 580, { message: "검색 오류" });
  t.tick(3000);
  assert.deepEqual(t.clock.stage(t.current(), "retrieval"), { status: "error", durationMs: 500, estimated: true });
  assert.equal(t.clock.stage(t.current(), "generation").status, "not_run");
});

test("selecting an older run and starting another run does not share their clocks", () => {
  const t = timedRun();
  t.send("stage_started", 100, { stage: "retrieval" });
  t.tick(400); t.clock.stop(t.current());
  t.log.markEnded("run-1", "cancelled", "새 대화", t.clock.elapsed(t.current()));
  const old = t.current(), next = run("run-2");
  t.log.add(next); t.clock.start(next);
  t.tick(2000);
  assert.equal(t.clock.elapsed(old), 500);
  assert.equal(t.clock.elapsed(next), 2000);
  t.clock.accept(next, { ...event(9, "run_finished", {}, "run-1"), elapsed_ms: 9999 });
  assert.equal(t.clock.elapsed(next), 2000);
  t.clock.retain([old]);
  assert.equal(t.clock.elapsed(next), 0);
});

test("record overflow keeps its cancellation reason and freezes exported time within the byte cap", () => {
  const t = timedRun(1500);
  t.send("stage_started", 100, { stage: "generation" });
  t.tick(450);
  assert.equal(t.log.accept(event(1, "text_delta", { text: "큰 응답".repeat(2000) })), false);
  const reason = t.current().client_message;
  t.clock.stop(t.current());
  t.log.markEnded("run-1", "cancelled", "다른 중단 문구", t.clock.elapsed(t.current()));
  assert.equal(t.current().client_message, reason);
  assert.equal(t.current().status, "cancelled");
  assert.ok(t.log.bytes <= 1500);
  const exported = JSON.parse(exportRuns(t.log.runs));
  assert.equal(exported.client_elapsed_ms, 550);
  assert.equal(new RunClock().stage(exported, "generation").durationMs, 450);
});

test("retrieval substage clocks separate slow embedding from fast Qdrant requests", () => {
  const t = timedRun();
  t.send("stage_started", 100, { stage: "retrieval" });
  t.send("stage_started", 110, { stage: "embedding" });
  t.tick(2500);
  assert.equal(t.clock.stage(t.current(), "retrieval").durationMs, 2510);
  assert.equal(t.clock.stage(t.current(), "embedding").durationMs, 2500);
  assert.equal(t.clock.stage(t.current(), "dense_search").status, "waiting");
  t.send("stage_finished", 2610, { stage: "embedding", status: "completed", duration_ms: 2500 });
  t.send("stage_started", 2620, { stage: "dense_search" });
  t.tick(4.2);
  assert.equal(t.clock.stage(t.current(), "embedding").durationMs, 2500);
  assert.equal(formatStageTiming(t.clock.stage(t.current(), "dense_search"), "milliseconds"), "진행 중 · 약 4.2 ms");
  t.send("stage_finished", 2624.2, { stage: "dense_search", status: "completed", duration_ms: 4.2 });
  t.send("stage_finished", 2630, { stage: "retrieval", status: "completed", duration_ms: 2530 });
  t.tick(10000);
  assert.equal(t.clock.stage(t.current(), "retrieval").durationMs, 2530);
  assert.equal(formatStageTiming(t.clock.stage(t.current(), "dense_search"), "milliseconds"), "완료 · 4.2 ms");
});

test("skipped or unavailable retrieval also skips its unstarted substages", () => {
  for (const status of ["not_requested", "unavailable"]) {
    const t = timedRun();
    t.send("retrieval", 100, { status });
    const expected = status === "not_requested" ? "skipped" : "unavailable";
    for (const stage of ["embedding", "dense_search"]) {
      assert.deepEqual(t.clock.stage(t.current(), stage), { status: expected });
    }
  }
});

test("embedding failure marks Qdrant unexecuted and retains the failed API duration", () => {
  const t = timedRun();
  t.send("stage_started", 100, { stage: "retrieval" });
  t.send("stage_started", 110, { stage: "embedding" });
  t.send("stage_finished", 1110, { stage: "embedding", status: "error", duration_ms: 1000 });
  t.send("stage_finished", 1120, { stage: "retrieval", status: "error", duration_ms: 1020 });
  assert.equal(t.clock.stage(t.current(), "dense_search").status, "not_run");
  t.send("run_error", 1130);
  assert.deepEqual(t.clock.stage(t.current(), "embedding"), { status: "error", durationMs: 1000 });
  assert.equal(t.clock.stage(t.current(), "generation").status, "not_run");
});

test("terminal snapshots export both nested timings when cancellation discards events", () => {
  const t = timedRun();
  t.send("run_cancelled", 1700, { timings: {
    retrieval: { status: "cancelled", started_ms: 100, duration_ms: 1600 },
    embedding: { status: "completed", started_ms: 110, duration_ms: 1400 },
    dense_search: { status: "cancelled", started_ms: 1520, duration_ms: 180 },
  } });
  const saved = JSON.parse(exportRuns(t.log.runs)), clock = new RunClock();
  assert.deepEqual(clock.stage(saved, "embedding"), { status: "completed", durationMs: 1400 });
  assert.deepEqual(clock.stage(saved, "dense_search"), { status: "cancelled", durationMs: 180 });
});

test("older completed retrieval records without substage events show unmeasured", () => {
  const t = timedRun();
  t.send("stage_finished", 1000, { stage: "retrieval", status: "completed", duration_ms: 900 });
  for (const stage of ["embedding", "dense_search"]) {
    assert.equal(formatStageTiming(t.clock.stage(t.current(), stage), "milliseconds"), "미측정");
  }
});

test("routing and rewriting tick independently before retrieval and generation", () => {
  const t = timedRun();
  t.send("stage_started", 100, { stage: "routing" });
  t.tick(400);
  assert.equal(t.clock.stage(t.current(), "routing").durationMs, 400);
  assert.equal(t.clock.stage(t.current(), "rewriting").status, "waiting");
  t.send("stage_finished", 500, { stage: "routing", status: "completed", duration_ms: 400 });
  t.send("decision", 501, { status: "applied", needs_retrieval: true, needs_rewrite: true });
  t.send("stage_started", 510, { stage: "rewriting" });
  t.send("prompt", 510, { purpose: "rewrite" });
  t.tick(1200);
  assert.equal(t.clock.stage(t.current(), "routing").durationMs, 400);
  assert.equal(t.clock.stage(t.current(), "rewriting").durationMs, 1200);
  assert.equal(t.clock.stage(t.current(), "retrieval").status, "waiting");
  assert.equal(t.clock.stage(t.current(), "generation").status, "waiting");
  t.send("stage_finished", 1710, { stage: "rewriting", status: "completed", duration_ms: 1200 });
  t.send("rewrite", 1711, { status: "applied" });
  t.send("stage_started", 1720, { stage: "retrieval" });
  t.tick(500);
  assert.equal(formatStageTiming(t.clock.stage(t.current(), "routing")), "완료 · 0.4초");
  assert.equal(formatStageTiming(t.clock.stage(t.current(), "rewriting")), "완료 · 1.2초");
  assert.equal(t.clock.stage(t.current(), "retrieval").durationMs, 500);
});

test("fixed routing and skipped rewriting have no invented duration", () => {
  for (const reason of ["policy", "retrieval_not_requested", "unconfirmed_artwork", "unmapped_artwork"]) {
    const t = timedRun();
    t.send("decision", 100, { status: "skipped", reason: "fixed_policy" });
    t.send("rewrite", 110, { status: "skipped", reason });
    t.tick(2000);
    assert.deepEqual(t.clock.stage(t.current(), "routing"), { status: "skipped" });
    assert.deepEqual(t.clock.stage(t.current(), "rewriting"), { status: "skipped" });
    assert.equal(formatStageTiming(t.clock.stage(t.current(), "rewriting")), "생략");
  }
});

test("routing fallbacks retain measured times and distinguish failed calls from low confidence", () => {
  for (const status of ["error", "completed"]) {
    const t = timedRun();
    t.send("stage_started", 100, { stage: "routing" });
    t.send("stage_finished", 600, { stage: "routing", status, duration_ms: 500 });
    t.send("decision", 610, { status: "fallback", reason: status === "error" ? "decision_error:TimeoutError" : "low_confidence" });
    t.send("rewrite", 620, { status: "skipped", reason: "policy" });
    t.send("stage_started", 630, { stage: "retrieval" });
    t.tick(1000);
    assert.deepEqual(t.clock.stage(t.current(), "routing"), { status, durationMs: 500, fallback: true });
    assert.equal(formatStageTiming(t.clock.stage(t.current(), "routing")),
      status === "error" ? "오류 후 기본 정책 · 0.5초" : "기본 정책 적용 · 0.5초");
    assert.equal(t.clock.stage(t.current(), "retrieval").status, "running");
  }
});

test("routing and rewriting interruption times survive export and freeze later stages", () => {
  for (const stage of ["routing", "rewriting"]) {
    for (const status of ["cancelled", "error"]) {
      const t = timedRun();
      t.send(`run_${status}`, 2000, { timings: {
        [stage]: { status, started_ms: 500, duration_ms: 1500 },
      } });
      t.tick(1000);
      const saved = JSON.parse(exportRuns(t.log.runs));
      assert.deepEqual(new RunClock().stage(saved, stage), { status, durationMs: 1500 });
      assert.equal(t.clock.stage(t.current(), "retrieval").status, "not_run");
      assert.equal(t.clock.stage(t.current(), "generation").status, "not_run");
    }
    const t = timedRun();
    t.send("stage_started", 500, { stage });
    t.tick(800);
    t.clock.stop(t.current());
    t.log.markEnded("run-1", "cancelled", "로컬 중단", t.clock.elapsed(t.current()));
    t.tick(5000);
    assert.deepEqual(t.clock.stage(t.current(), stage), { status: "cancelled", durationMs: 800, estimated: true });
  }
});

test("older decision and rewrite results without timing records show unmeasured", () => {
  const t = timedRun();
  t.send("decision", 100, { status: "applied" });
  t.send("rewrite", 500, { status: "applied" });
  for (const stage of ["routing", "rewriting"]) {
    assert.equal(formatStageTiming(t.clock.stage(t.current(), stage)), "미측정");
  }
});

test("BM25 readiness is independent of a missing Dense embedding key and optional Jev key", () => {
  const status = { ready: false, error: "embedding key missing", configured: { embedding: false, llm: true, decision: false },
    settings: {}, modes: { dense: { ready: false, error: "embedding key missing" },
      bm25: { ready: true, error: null }, hybrid: { ready: false, error: "embedding key missing" } } };
  assert.equal(modeReadiness(status, "bm25").ready, true);
  assert.equal(modeReadiness(status, "dense").ready, false);
  assert.equal(modeReadiness(status, "hybrid").ready, false);
  assert.equal(modeReadiness({ ...status, ready: true, error: null, modes: undefined }, "dense").ready, true);
  assert.equal(modeReadiness({ ...status, ready: true, modes: undefined }, "bm25").ready, false);
});

test("retrieval and answer prompt modes are sent independently from the execution preset and retained in JSONL", async () => {
  const original = globalThis.fetch, controller = new AbortController();
  const input = { run_id: "run-1", kind: "question", question: "질문", preset: "always_rewrite", retrieval_mode: "bm25", prompt_mode: "few_shot", final_k: 10, pin_artwork_description: true, rewrite_service_tier: "default", generation_service_tier: "fast" };
  globalThis.fetch = async (_url, options) => {
    assert.deepEqual(JSON.parse(options.body), input);
    return response([JSON.stringify(event(0, "run_finished"))]);
  };
  try { await streamRun("s", input, () => {}, controller.signal); }
  finally { globalThis.fetch = original; }
  const record = createRun({ ...run(), ...input });
  const saved = JSON.parse(exportRuns([record]));
  assert.equal(saved.prompt_mode, "few_shot");
  assert.equal(saved.rewrite_service_tier, "default");
  assert.equal(saved.generation_service_tier, "fast");
  assert.equal(saved.final_k, 10);
  assert.equal(saved.pin_artwork_description, true);
  assert.equal(runRetrievalMode(saved), "bm25");
  assert.equal(runRetrievalMode(run()), "dense");
  record.events.push(event(0, "run_started", { settings: { retrieval_mode: "hybrid" } }));
  assert.equal(runRetrievalMode(record), "hybrid");
});

test("hybrid comparisons preserve each branch rank, raw score and the separate RRF score", () => {
  const record = { ...run(), retrieval_mode: "hybrid" };
  const candidate = (chunk_id, score) => ({ chunk_id, title: chunk_id, text: "근거", score });
  record.events = [
    event(0, "retrieval_branch", { branch: "dense", candidates: [candidate("a", .9), candidate("b", .8)] }),
    event(1, "retrieval_branch", { branch: "bm25", candidates: [candidate("b", 12), candidate("c", 7)] }),
    event(2, "retrieval_fusion", { rank_base: 0, rrf_k: 2, candidates: [candidate("b", 5 / 6), candidate("a", .5), candidate("c", 1 / 3)] }),
    event(3, "retrieval_candidates", { candidates: [candidate("b", 5 / 6), candidate("a", .5), candidate("c", 1 / 3)] }),
    event(4, "retrieval", { evidence: [candidate("b", 5 / 6)], pinned_evidence: [{ chunk_id: "desc" }] }),
  ];
  const rows = compareCandidates(record);
  assert.deepEqual(rows.map(row => row.chunkId), ["b", "a", "c"]);
  assert.deepEqual(rows[0].dense, { rank: 2, score: .8 });
  assert.deepEqual(rows[0].bm25, { rank: 1, score: 12 });
  assert.deepEqual(rows[0].rrf, { rank: 1, score: 5 / 6 });
  assert.equal(rows[0].selected, true);
  assert.equal(rows[1].bm25, undefined);
  assert.equal(rows[2].dense, undefined);
  assert.equal(compareCandidates(JSON.parse(exportRuns([record])))[0].bm25.score, 12);
});

test("legacy Dense candidates still display their scores and selected evidence", () => {
  const record = run();
  record.events = [event(0, "retrieval_candidates", { candidates: [{ chunk_id: "c", score: .76 }] }),
    event(1, "retrieval", { evidence: [{ chunk_id: "c", score: .76, text: "선택된 근거" }] })];
  const [row] = compareCandidates(record);
  assert.deepEqual(row.dense, { rank: 1, score: .76 });
  assert.equal(row.selected, true);
  assert.equal(row.evidence.text, "선택된 근거");
  assert.equal(row.bm25, undefined);
  assert.equal(row.rrf, undefined);
});

test("inactive retrieval branches show skipped before any network request", () => {
  for (const [mode, skipped, waiting] of [
    ["dense", ["bm25_tokenization", "bm25_search", "fusion"], ["embedding", "dense_search"]],
    ["bm25", ["embedding", "dense_search", "fusion"], ["bm25_tokenization", "bm25_search"]],
    ["hybrid", [], ["embedding", "dense_search", "bm25_tokenization", "bm25_search", "fusion"]],
  ]) {
    const record = { ...run(), retrieval_mode: mode }, clock = new RunClock();
    for (const stage of skipped) assert.deepEqual(clock.stage(record, stage), { status: "skipped" });
    for (const stage of waiting) assert.deepEqual(clock.stage(record, stage), { status: "waiting" });
  }
});

test("BM25 tokenization, empty query and hybrid fusion have independent timings", () => {
  const t = timedRun();
  t.current().retrieval_mode = "hybrid";
  t.send("stage_started", 100, { stage: "retrieval" });
  t.send("stage_started", 110, { stage: "bm25_tokenization" });
  t.tick(200);
  assert.equal(t.clock.stage(t.current(), "bm25_tokenization").durationMs, 200);
  t.send("stage_finished", 310, { stage: "bm25_tokenization", status: "completed", duration_ms: 200 });
  t.send("bm25_query", 311, { status: "empty", query: "" });
  assert.deepEqual(t.clock.stage(t.current(), "bm25_search"), { status: "skipped" });
  t.send("stage_started", 320, { stage: "fusion" });
  t.send("stage_finished", 322, { stage: "fusion", status: "completed", duration_ms: 2 });
  assert.equal(formatStageTiming(t.clock.stage(t.current(), "fusion"), "milliseconds"), "완료 · 2.0 ms");
});

test("BM25 and fusion terminal times survive cancellation export without branch events", () => {
  const t = timedRun();
  t.current().retrieval_mode = "hybrid";
  t.send("run_cancelled", 400, { timings: {
    bm25_tokenization: { status: "completed", started_ms: 100, duration_ms: 150 },
    bm25_search: { status: "completed", started_ms: 251, duration_ms: 20 },
    fusion: { status: "cancelled", started_ms: 390, duration_ms: 10 },
  } });
  const saved = JSON.parse(exportRuns(t.log.runs)), clock = new RunClock();
  assert.deepEqual(clock.stage(saved, "bm25_search"), { status: "completed", durationMs: 20 });
  assert.deepEqual(clock.stage(saved, "fusion"), { status: "cancelled", durationMs: 10 });
});
