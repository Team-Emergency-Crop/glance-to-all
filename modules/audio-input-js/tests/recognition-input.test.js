import assert from "node:assert/strict";
import { test } from "node:test";
import { createRecognitionInput } from "../recognition-input.js";

function fixture(pendingStart = false) {
  const events = [], engines = [], timers = new Map();
  let next = 0, connected = true;
  const connection = { sessionId: "s1", socket: { readyState: 1, send(data) { events.push(JSON.parse(data)); } } };
  const input = createRecognitionInput({
    getConnection: () => connected ? connection : null, isSupported: () => true,
    stopPlayback() {}, createUtteranceId: () => `u${++next}`,
    createRecognition() {
      const r = { start() {
        if (pendingStart) return new Promise(resolve => { this.resolveStart = resolve; });
        this.onstart();
      }, stop() {}, abort() { this.onend(); } };
      engines.push(r); return r;
    },
    setTimer(fn, ms) { const key = {}; timers.set(key, { fn, ms }); return key; },
    clearTimer(key) { timers.delete(key); },
  });
  function result(text, final = true, r = engines.at(-1)) {
    const segment = [{ transcript: text }]; segment.isFinal = final;
    r.onresult({ results: [segment], resultIndex: 0 });
  }
  return { input, events, engines, timers, result, disconnect() { connected = false; input.disconnect(); } };
}

test("two taps submit final text once after end, never PCM or an interim result", async () => {
  const f = fixture();
  assert.equal(await f.input.start(), true);
  f.result("중간", false);
  f.input.submit();
  assert.deepEqual(f.events.map(e => e.type), ["speech_start"]);
  f.result("누가 만들었나요?");
  f.engines[0].onend();
  assert.deepEqual(f.events, [
    { type: "speech_start", client_utterance_id: "u1" },
    { type: "question_text", client_utterance_id: "u1", text: "누가 만들었나요?" },
  ]);
  f.engines[0].onend();
  assert.equal(f.events.length, 2);
  assert.equal(f.input.snapshot().outcome, "submitted");
});

test("recognition ending itself waits for the second tap", async () => {
  const f = fixture(); await f.input.start();
  f.result("질문"); f.engines[0].onend();
  assert.equal(f.input.snapshot().state, "recognized");
  assert.equal(f.events.length, 1);
  f.input.submit();
  assert.equal(f.events.at(-1).type, "question_text");
});

test("blank results, cancellation and late callbacks cannot create a question", async () => {
  const f = fixture(); await f.input.start();
  f.input.submit(); f.engines[0].onend();
  assert.equal(f.events.at(-1).type, "speech_misfire");
  await f.input.start();
  const old = f.engines[1]; f.input.cancel();
  await f.input.start();
  f.result("늦은 결과", true, old); old.onend();
  assert.equal(f.events.filter(e => e.type === "question_text").length, 0);
  assert.equal(f.input.snapshot().utteranceId, "u3");
  f.disconnect();
  assert.equal(f.events.filter(e => e.type === "speech_misfire").length, 2);
});

test("missing end after abort blocks reuse until cleanup is confirmed", async () => {
  const f = fixture(); await f.input.start();
  f.engines[0].abort = () => {};
  f.input.cancel();
  for (const { fn, ms } of [...f.timers.values()]) if (ms === 3000) fn();
  assert.equal(f.input.snapshot().state, "blocked");
  assert.equal(await f.input.start(), false);
  f.engines[0].onend();
  assert.equal(f.input.snapshot().state, "idle");
});

test("cumulative final results are joined once and malformed results are discarded", async () => {
  const f = fixture(); await f.input.start();
  const a = [{ transcript: "이 작품은" }], b = [{ transcript: "누가 만들었어?" }]; a.isFinal = b.isFinal = true;
  f.engines[0].onresult({ results: [a, b] });
  f.engines[0].onresult({ results: [a, b] });
  f.input.submit(); f.engines[0].onend();
  assert.equal(f.events.at(-1).text, "이 작품은 누가 만들었어?");
  await f.input.start(); f.engines[1].onresult({});
  assert.equal(f.events.at(-1).type, "speech_misfire");
  assert.equal(f.input.snapshot().outcome, "discarded");
});

test("a never-resolving start is aborted at the wall deadline", async () => {
  const f = fixture(true);
  const start = f.input.start();
  f.engines[0].abort = () => {};
  for (const { fn, ms } of [...f.timers.values()]) if (ms === 15000) fn();
  for (const { fn, ms } of [...f.timers.values()]) if (ms === 3000) fn();
  assert.equal(f.input.snapshot().state, "blocked");
  f.engines[0].onend();
  assert.equal(f.input.snapshot().outcome, "discarded");
  f.engines[0].resolveStart();
  assert.equal(await start, false);
});
