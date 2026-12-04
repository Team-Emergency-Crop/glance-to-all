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
      const r = { addEventListener(type, listener) { this[`on${type}`] = listener; }, start() {
        if (this.interimResults) throw new DOMException("Host does not support interimResults", "NotSupportedError");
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

test("a final-only host accepts two taps and submits final text once, never PCM or interim text", async () => {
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

for (const text of ["이 작품은 무엇인가요?", ""]) {
test(`EventTarget dispatch handles ${text ? "final results" : "end without results"} without on-property support`, async () => {
  const events = [], states = [];
  const engine = new EventTarget();
  engine.start = () => engine.dispatchEvent(new Event("start"));
  engine.stop = () => {};
  engine.abort = () => engine.dispatchEvent(new Event("end"));
  const connection = { sessionId: "s", socket: { readyState: 1,
    send: wire => events.push(JSON.parse(wire)) } };
  const input = createRecognitionInput({
    getConnection: () => connection, isSupported: () => true,
    stopPlayback() {}, createUtteranceId: () => "u", createRecognition: () => engine,
    onChange: state => states.push(state),
  });
  try {
    await input.start();
    assert.equal(input.snapshot().state, "recording");
    input.submit();
    if (text) {
      const segment = [{ transcript: text }]; segment.isFinal = true;
      engine.dispatchEvent(Object.assign(new Event("result"), { results: [segment] }));
    }
    assert.equal(input.snapshot().text, text);
    assert.equal(events.length, 1);
    engine.dispatchEvent(new Event("end"));
    engine.dispatchEvent(new Event("end"));
    assert.deepEqual(events.map(event => event.type), ["speech_start", text ? "question_text" : "speech_misfire"]);
    assert.equal(states.at(-1).outcome, text ? "submitted" : "discarded");
    assert.equal(input.snapshot().state, "idle");
  } finally { input.dispose(); }
});
}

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

test("submission allows remote finalization beyond cleanup time and the capture deadline", async () => {
  const f = fixture(); await f.input.start();
  const captureDeadline = [...f.timers.keys()][0];
  f.input.submit();
  assert.equal(f.timers.has(captureDeadline), false);
  assert.equal([...f.timers.values()].some(timer => timer.ms === 3000), false);
  assert.equal([...f.timers.values()].some(timer => timer.ms === 15000), true);
  assert.equal(f.input.snapshot().state, "stopping");
  f.result("최종 결과가 늦게 도착한 질문");
  assert.deepEqual(f.events.map(e => e.type), ["speech_start"]);
  f.engines[0].onend();
  assert.equal(f.input.snapshot().outcome, "submitted");
  assert.equal(f.events.filter(e => e.type === "question_text").length, 1);
  assert.equal(f.timers.size, 0);
});

test("finalization timeout aborts once and blocks reuse until actual end", async () => {
  const f = fixture(); await f.input.start();
  let aborts = 0;
  f.engines[0].abort = () => { aborts++; };
  f.input.submit();
  for (const { fn, ms } of [...f.timers.values()]) if (ms === 15000) fn();
  assert.equal(aborts, 1);
  assert.deepEqual(f.events.map(e => e.type), ["speech_start", "speech_misfire"]);
  assert.equal(f.input.snapshot().error, "Recognition result timed out");
  for (const { fn, ms } of [...f.timers.values()]) if (ms === 3000) fn();
  assert.equal(f.input.snapshot().state, "blocked");
  assert.equal(f.input.snapshot().error, "Recognition result timed out");
  assert.equal(await f.input.start(), false);
  f.result("폐기 후 늦은 질문"); f.engines[0].onend();
  assert.equal(f.events.some(event => event.type === "question_text"), false);
  assert.equal(f.input.snapshot().outcome, "discarded");
  assert.equal(f.timers.size, 0);
  assert.equal(await f.input.start(), true);
  f.input.cancel();
});

test("cancelling during finalization clears the result deadline and never submits", async () => {
  const f = fixture(); await f.input.start();
  f.input.submit(); f.input.cancel();
  assert.equal(f.timers.size, 0);
  assert.equal(f.input.snapshot().outcome, "discarded");
  f.result("늦은 결과"); f.engines[0].onend();
  assert.deepEqual(f.events.map(e => e.type), ["speech_start", "speech_misfire"]);
});

test("a stop exception preserves its cause and never confirms cleanup by time alone", async () => {
  const f = fixture(); await f.input.start();
  f.engines[0].stop = () => { throw new Error("Native stop rejected"); };
  f.input.submit();
  assert.equal(f.input.snapshot().state, "blocked");
  assert.equal([...f.timers.values()].some(timer => timer.ms === 15000), false);
  for (const { fn, ms } of [...f.timers.values()]) if (ms === 3000) fn();
  assert.equal(f.input.snapshot().error, "Native stop rejected");
  assert.equal(await f.input.start(), false);
  f.engines[0].onend();
  assert.equal(f.input.snapshot().outcome, "discarded");
  assert.equal(f.timers.size, 0);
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

test("native recognition error details survive abort errors and stale callbacks", async t => {
  const logs = [];
  t.mock.method(console, "error", (...args) => logs.push(args));
  const f = fixture(); await f.input.start();
  const engine = f.engines[0], lateError = engine.onerror;
  let aborts = 0;
  engine.abort = function () {
    aborts++;
    if (aborts === 1) this.onerror({ error: "aborted", message: "Recognition aborted" });
    this.onend();
  };
  engine.onerror({ error: "audio-capture", message: "No microphone available" });
  assert.equal(aborts, 1);
  assert.equal(f.input.snapshot().error, "Speech recognition failed: audio-capture: No microphone available");
  assert.equal(f.input.snapshot().outcome, "discarded");
  assert.deepEqual(f.events.map(e => e.type), ["speech_start", "speech_misfire"]);
  assert.deepEqual(logs, [["[speech-recognition-error]", "Speech recognition failed: audio-capture: No microphone available"]]);
  await f.input.start();
  lateError({ error: "network", message: "Old failure" });
  assert.equal(f.input.snapshot().error, null);
  assert.equal(logs.length, 1);
  f.input.cancel();
});

test("intentional cancellation does not become an error when abort emits aborted", async () => {
  const f = fixture(); await f.input.start();
  let aborts = 0;
  f.engines[0].abort = function () {
    aborts++;
    if (aborts === 1) this.onerror({ error: "aborted", message: "User cancelled recognition" });
    this.onend();
  };
  f.input.cancel();
  assert.equal(aborts, 1);
  assert.equal(f.input.snapshot().outcome, "discarded");
  assert.equal(f.input.snapshot().error, null);
  assert.deepEqual(f.events.map(e => e.type), ["speech_start", "speech_misfire"]);
});

test("submitting without speech discards as empty_result without an error", async () => {
  const metrics = [];
  const events = [];
  const engine = new EventTarget();
  engine.start = () => engine.dispatchEvent(new Event("start"));
  engine.stop = () => engine.dispatchEvent(new Event("end"));
  engine.abort = () => engine.dispatchEvent(new Event("end"));
  const connection = { sessionId: "s", socket: { readyState: 1, send: wire => events.push(JSON.parse(wire)) } };
  const input = createRecognitionInput({
    getConnection: () => connection, isSupported: () => true,
    stopPlayback() {}, createUtteranceId: () => "u", createRecognition: () => engine,
    onMetric: event => metrics.push(event),
  });
  await input.start();
  input.submit();
  const s = input.snapshot();
  assert.equal(s.outcome, "discarded");
  assert.equal(s.error, null);
  assert.deepEqual(events.map(e => e.type), ["speech_start", "speech_misfire"]);
  assert.equal(metrics.at(-1).type, "input_discarded");
  assert.equal(metrics.at(-1).reason, "empty_result");
});

test("recognition errors without native details keep a useful fallback", async t => {
  t.mock.method(console, "error", () => {});
  const f = fixture(); await f.input.start();
  f.engines[0].onerror();
  assert.equal(f.input.snapshot().error, "Speech recognition failed");
  assert.equal(f.input.snapshot().outcome, "discarded");
});

for (const text of ["누가 만들었나요?", ""]) {
test(`a host whose clearTimeout rejects null still leaves stopping after end (${text ? "submit" : "empty"})`, async () => {
  const events = [], timers = new Set();
  const engine = new EventTarget();
  engine.start = () => engine.dispatchEvent(new Event("start"));
  engine.stop = () => {
    if (text) {
      const segment = [{ transcript: text }]; segment.isFinal = true;
      engine.dispatchEvent(Object.assign(new Event("result"), { results: [segment] }));
    }
    engine.dispatchEvent(new Event("end"));
  };
  engine.abort = () => engine.dispatchEvent(new Event("end"));
  const connection = { sessionId: "s", socket: { readyState: 1, send: wire => events.push(JSON.parse(wire)) } };
  const input = createRecognitionInput({
    getConnection: () => connection, isSupported: () => true,
    stopPlayback() {}, createUtteranceId: () => "u", createRecognition: () => engine,
    setTimer() { const id = {}; timers.add(id); return id; },
    clearTimer(id) { if (id == null) throw new TypeError("invalid timer id"); timers.delete(id); },
  });
  assert.equal(await input.start(), true);
  input.submit();
  const s = input.snapshot();
  assert.equal(s.state, "idle");
  assert.equal(s.outcome, text ? "submitted" : "discarded");
  assert.deepEqual(events.map(e => e.type), ["speech_start", text ? "question_text" : "speech_misfire"]);
  assert.equal(timers.size, 0);
  assert.equal(await input.start(), true);
});
}

for (const mode of ["throws", "rejects"]) {
test(`a recognition start that ${mode} before any start event releases input for the next tap`, async () => {
  const events = [], timers = new Map();
  let failNext = true, next = 0;
  const connection = { sessionId: "s1", socket: { readyState: 1, send: wire => events.push(JSON.parse(wire)) } };
  const input = createRecognitionInput({
    getConnection: () => connection, isSupported: () => true,
    stopPlayback() {}, createUtteranceId: () => `u${++next}`,
    createRecognition() {
      return { addEventListener(type, listener) { this[`on${type}`] = listener; },
        start() {
          if (!failNext) { this.onstart(); return; }
          failNext = false;
          // A busy or denied host fails before recognition runs, so it never emits end.
          const failure = new Error("Recognition is not allowed");
          if (mode === "throws") throw failure;
          return Promise.reject(failure);
        },
        stop() {}, abort() {} };
    },
    setTimer(fn, ms) { const key = {}; timers.set(key, { fn, ms }); return key; },
    clearTimer(key) { timers.delete(key); },
  });
  assert.equal(await input.start(), false);
  assert.equal(input.snapshot().state, "idle");
  assert.equal(input.snapshot().outcome, "discarded");
  assert.equal(input.snapshot().error, "Recognition is not allowed");
  assert.deepEqual(events.map(e => e.type), ["speech_start", "speech_misfire"]);
  assert.equal(timers.size, 0);
  assert.equal(await input.start(), true);
  assert.equal(input.snapshot().state, "recording");
});
}

function earlyFixture({ rejectInterim = false, earlySubmit = true } = {}) {
  const events = [], metrics = [], engines = [], timers = new Map();
  const connection = { sessionId: "s", socket: { readyState: 1, send: wire => events.push(JSON.parse(wire)) } };
  const input = createRecognitionInput({
    getConnection: () => connection, isSupported: () => true, stopPlayback() {}, createUtteranceId: () => "u",
    interimResults: true, earlySubmit, onMetric: m => metrics.push(m),
    setTimer(fn, ms) { const key = {}; timers.set(key, { fn, ms }); return key; },
    clearTimer(key) { timers.delete(key); },
    createRecognition() {
      const r = { addEventListener(type, listener) { this[`on${type}`] = listener; },
        start() {
          if (this.interimResults && rejectInterim) throw new DOMException("no interim", "NotSupportedError");
          this.onstart();
        },
        stop() { this.stopped = true; }, abort() { this.aborted = true; } };
      engines.push(r); return r;
    },
  });
  const result = (finals, interim) => {
    const parts = finals.map(t => Object.assign([{ transcript: t }], { isFinal: true }));
    if (interim) parts.push(Object.assign([{ transcript: interim }], { isFinal: false }));
    engines.at(-1).onresult({ results: parts });
  };
  const fire = ms => {
    for (const [key, timer] of [...timers]) if (timer.ms === ms) { timers.delete(key); timer.fn(); }
  };
  const fireStable = () => fire(250), fireCap = () => fire(600);
  return { input, events, metrics, engines, result, timers, fireStable, fireCap };
}

test("early submit waits briefly for trailing words, then sends final+interim text and ignores late results", async () => {
  const f = earlyFixture();
  await f.input.start();
  assert.equal(f.engines[0].interimResults, true);
  f.result(["이 작품은"], "누가 만들었");
  f.input.submit();
  assert.deepEqual(f.events.map(e => e.type), ["speech_start"], "settle wait before sending");
  f.result(["이 작품은"], "누가 만들었나요");
  assert.deepEqual(f.events.map(e => e.type), ["speech_start"], "still interim: keep waiting");
  f.fireStable();
  assert.deepEqual(f.events.map(e => e.type), ["speech_start", "question_text"]);
  assert.equal(f.events[1].text, "이 작품은 누가 만들었나요");
  assert.equal(f.engines[0].aborted, true);
  f.result(["이 작품은 누가 만들었나요?"]);
  f.engines[0].onend();
  assert.equal(f.events.length, 2);
  assert.equal(f.input.snapshot().outcome, "submitted");
  assert.equal(f.metrics.filter(m => m.type === "input_submitted").length, 1);
  assert.equal(await f.input.start(), true);
});

test("early submit without any text yet falls back to waiting for the final result", async () => {
  const f = earlyFixture();
  await f.input.start();
  f.input.submit();
  assert.equal(f.engines[0].stopped, true);
  assert.deepEqual(f.events.map(e => e.type), ["speech_start"]);
  f.result(["작가가 누구예요?"]);
  f.engines[0].onend();
  assert.deepEqual(f.events.map(e => e.type), ["speech_start", "question_text"]);
});

test("a host that rejects interim results retries final-only and reports it", async () => {
  const f = earlyFixture({ rejectInterim: true });
  assert.equal(await f.input.start(), true);
  assert.equal(f.engines[0].interimResults, false);
  assert.equal(f.input.snapshot().state, "recording");
  assert.ok(f.metrics.some(m => m.type === "interim_unsupported"));
});

test("without early submit, an interim tail is still submitted after the final end", async () => {
  const f = earlyFixture({ earlySubmit: false });
  await f.input.start();
  f.result(["이 그림의"], "제목이 뭐예요");
  f.input.submit();
  assert.deepEqual(f.events.map(e => e.type), ["speech_start"]);
  f.engines[0].onend();
  assert.equal(f.events[1].text, "이 그림의 제목이 뭐예요");
});

test("early submit sends at once when a final result arrives during the settle wait", async () => {
  const f = earlyFixture();
  await f.input.start();
  f.result(["이 그림의"], "제목이 뭐");
  f.input.submit();
  f.result(["이 그림의", "제목이 뭐예요?"]);
  assert.equal(f.events[1].text, "이 그림의 제목이 뭐예요?");
  assert.equal(f.engines[0].aborted, true);
  f.fireStable(); f.fireCap();
  f.engines[0].onend();
  assert.equal(f.events.length, 2);
  assert.equal(f.input.snapshot().outcome, "submitted");
});

test("early submit sends immediately when the recognized text is already final", async () => {
  const f = earlyFixture();
  await f.input.start();
  f.result(["작가가 누구예요?"]);
  f.input.submit();
  assert.equal(f.events[1].text, "작가가 누구예요?");
});

test("recognition ending during the settle wait submits the final text once", async () => {
  const f = earlyFixture();
  await f.input.start();
  f.result([], "언제 그려진");
  f.input.submit();
  f.result(["언제 그려진 작품인가요"], "");
  f.engines[0].onend();
  assert.deepEqual(f.events.map(e => e.type), ["speech_start", "question_text"]);
  assert.equal(f.events[1].text, "언제 그려진 작품인가요");
});

test("Han characters in an unsettled early text wait for the final result instead of being sent", async () => {
  const f = earlyFixture();
  await f.input.start();
  f.result([], "我多 지료로 만들어");
  f.input.submit();
  f.fireStable();
  assert.deepEqual(f.events.map(e => e.type), ["speech_start"], "Han text is not stable enough to send");
  f.fireCap();
  assert.equal(f.engines[0].stopped, true, "falls back to the normal final-result wait");
  f.result(["어떤 재료로 만들었어요?"]);
  f.engines[0].onend();
  assert.equal(f.events[1].text, "어떤 재료로 만들었어요?");
});

test("an early text that settles without Han during the wait is sent at once", async () => {
  const f = earlyFixture();
  await f.input.start();
  f.result([], "我多");
  f.input.submit();
  f.result(["어떤 재료로 만들었어요?"]);
  assert.equal(f.events[1].text, "어떤 재료로 만들었어요?");
  assert.equal(f.metrics.find(m => m.type === "input_submitted").settle, "final");
});
