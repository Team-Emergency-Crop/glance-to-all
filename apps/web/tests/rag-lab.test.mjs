import assert from "node:assert/strict";
import { test } from "node:test";
import { LabApiError, MAX_EVENT_BYTES, RunLog, createRun, exportRuns, parseLabEvent, readLabEvents, requestJson, streamRun } from "../src/rag-lab/client.ts";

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
  const input = { run_id: "run-1", kind: "intro", question: "", preset: "baseline" };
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
