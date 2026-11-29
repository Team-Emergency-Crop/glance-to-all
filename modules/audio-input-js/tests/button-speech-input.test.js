import assert from "node:assert/strict";
import { test } from "node:test";
import { createButtonSpeechInput, MAX_SPEECH_BYTES, RECORDING_OPTIONS } from "../button-speech-input.js";

const settle = () => new Promise(resolve => setImmediate(resolve));
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function fixture() {
  const events = [], timers = new Map(), states = [];
  let nextId = 0, nextTimer = 0;
  const recorder = {
    starts: 0, stops: 0,
    onFrameRecorded(fn) { this.frame = fn; },
    onStop(fn) { this.stopped = fn; },
    onError(fn) { this.error = fn; },
    onInterruptionBegin(fn) { this.interrupted = fn; },
    async start(options) { this.starts++; this.options = options; },
    async stop() { this.stops++; this.stopped(); },
  };
  const socket = {
    readyState: 1, bufferedAmount: 0,
    send(data) { events.push(typeof data === "string" ? JSON.parse(data) : data); },
  };
  const context = { socket, sessionId: "session-1" };
  const options = {
    recorder, getConnection: () => context,
    stopPlayback: id => events.push({ type: "stop-local", id }),
    createUtteranceId: () => `utterance-${++nextId}`,
    onChange: state => states.push(state),
    setTimer(fn, ms) { assert.equal(ms, 15000); timers.set(++nextTimer, fn); return nextTimer; },
    clearTimer(id) { timers.delete(id); },
  };
  return {
    events, states, recorder, socket, context, options, timers,
    create: () => createButtonSpeechInput(options),
    pcm: bytes => recorder.frame({ frameBuffer: Uint8Array.from(bytes).buffer }),
  };
}

const types = f => f.events.map(e => e instanceof ArrayBuffer ? "pcm" : e.type);

test("two taps submit one raw PCM then speech_end, including stop tail; keep Core open", async () => {
  const f = fixture(), input = f.create(), stopped = deferred();
  f.recorder.stop = () => { f.recorder.stops++; return stopped.promise; };
  assert.equal(await input.start(), true);
  assert.deepEqual(f.recorder.options, RECORDING_OPTIONS);
  assert.deepEqual(types(f), ["stop-local", "speech_start"]);
  const reused = Uint8Array.from([90, 1, 2, 91]);
  f.recorder.frame({ frameBuffer: reused.subarray(1, 3) });
  reused.fill(0);
  assert.equal(input.submit(), true);
  assert.equal(input.submit(), false);
  await settle();
  f.pcm([3, 4]);
  f.recorder.stopped();
  assert.deepEqual(types(f), ["stop-local", "speech_start"]);
  assert.equal(await input.start(), false);
  stopped.resolve();
  await settle();
  assert.deepEqual(types(f), ["stop-local", "speech_start", "pcm", "speech_end"]);
  assert.deepEqual([...new Uint8Array(f.events[2])], [1, 2, 3, 4]);
  assert.deepEqual(f.events[3], { type: "speech_end", client_utterance_id: "utterance-1", byte_length: 4 });
  assert.equal(input.snapshot().outcome, "submitted");
  assert.equal(f.socket.readyState, 1);
  assert.equal(f.timers.size, 0);
  assert.equal(input.cancel(), false);
});

test("stop Promise alone is not input EOF; no submission or restart until onStop", async () => {
  const f = fixture(), input = f.create();
  f.recorder.stop = async () => { f.recorder.stops++; };
  await input.start();
  input.submit();
  await settle();
  assert.equal(input.snapshot().state, "stopping");
  assert.equal(await input.start(), false);
  f.pcm([1, 2]);
  f.recorder.stopped();
  await settle();
  assert.equal(input.snapshot().outcome, "submitted");
});

test("odd callback boundaries are joined, but odd total and empty input are discarded", async () => {
  for (const parts of [[], [[1]], [[1], [2]]]) {
    const f = fixture(), input = f.create();
    await input.start();
    parts.forEach(f.pcm);
    input.submit();
    await settle();
    assert.equal(input.snapshot().outcome, parts.length === 2 ? "submitted" : "discarded");
    assert.equal(types(f).filter(t => t === "speech_misfire").length, parts.length === 2 ? 0 : 1);
  }
});

test("cancel discards stop tail and closes input once, without playback_abort", async () => {
  const f = fixture(), input = f.create();
  f.recorder.stop = async () => { f.recorder.stops++; f.pcm([7, 8]); f.recorder.stopped(); };
  await input.start();
  f.pcm([1, 2]);
  assert.equal(input.cancel(), true);
  assert.equal(input.cancel(), false);
  await settle();
  assert.deepEqual(types(f), ["stop-local", "speech_start", "speech_misfire"]);
  assert.equal(f.recorder.stops, 1);
  assert.equal(input.snapshot().outcome, "discarded");
});

test("cancel while draining suppresses submission", async () => {
  const f = fixture(), input = f.create(), stop = deferred();
  f.recorder.stop = () => stop.promise;
  await input.start();
  f.pcm([1, 2]);
  input.submit();
  await settle();
  input.cancel();
  f.recorder.stopped();
  stop.resolve();
  await settle();
  assert.equal(input.snapshot().outcome, "discarded");
  assert.equal(types(f).includes("pcm"), false);
});

test("cancel during async start waits for start settlement before stopping or allowing restart", async () => {
  const f = fixture(), input = f.create(), start = deferred();
  f.recorder.start = () => start.promise;
  const starting = input.start();
  input.cancel();
  assert.equal(await input.start(), false);
  assert.equal(f.recorder.stops, 0);
  start.resolve();
  assert.equal(await starting, false);
  await settle();
  assert.equal(f.recorder.stops, 1);
  assert.equal(input.snapshot().state, "idle");
});

test("second tap during preparation drains and submits only after start/stop settle", async () => {
  const f = fixture(), input = f.create(), start = deferred();
  f.recorder.start = () => start.promise;
  const starting = input.start();
  input.submit();
  f.pcm([1, 2]);
  assert.equal(f.recorder.stops, 0);
  start.resolve();
  await starting;
  await settle();
  assert.equal(input.snapshot().outcome, "submitted");
});

test("start rejection cleans up even if an inactive recorder does not emit onStop", async () => {
  const f = fixture(), input = f.create();
  f.recorder.start = async () => { throw new Error("permission denied"); };
  f.recorder.stop = async () => { f.recorder.stops++; };
  assert.equal(await input.start(), false);
  await settle();
  assert.equal(input.snapshot().state, "idle");
  assert.equal(f.recorder.stops, 1);
  assert.equal(types(f).filter(t => t === "speech_misfire").length, 1);
});

test("cleanup failure blocks restart and does not submit", async () => {
  const f = fixture(), input = f.create();
  f.recorder.stop = async () => { f.recorder.stopped(); throw new Error("release failed"); };
  await input.start();
  f.pcm([1, 2]);
  input.submit();
  await settle();
  assert.equal(input.snapshot().state, "blocked");
  assert.equal(await input.start(), false);
  assert.equal(types(f).includes("pcm"), false);
  assert.equal(f.timers.size, 0);
});

test("native rejections without an Error object still discard and clean up", async () => {
  for (const stage of ["start", "send"]) {
    const f = fixture(), input = f.create();
    if (stage === "start") f.recorder.start = async () => { throw null; };
    await input.start();
    if (stage === "send") {
      f.pcm([1, 2]);
      const send = f.socket.send;
      f.socket.send = data => { if (data instanceof ArrayBuffer) throw null; send(data); };
      input.submit();
    }
    await settle();
    assert.equal(input.snapshot().state, "idle");
    assert.equal(input.snapshot().outcome, "discarded");
    assert.equal(typeof input.snapshot().error, "string");
    assert.equal(f.events.at(-1).type, "speech_misfire");
    assert.equal(f.timers.size, 0);
  }
});

test("old callbacks and timers cannot affect a new attempt", async () => {
  const f = fixture(), input = f.create();
  await input.start();
  const frame = f.recorder.frame, stopped = f.recorder.stopped, error = f.recorder.error;
  const timeout = [...f.timers.values()][0];
  input.cancel();
  await settle();
  await input.start();
  frame({ frameBuffer: new ArrayBuffer(2) });
  stopped(); error(); timeout();
  assert.equal(input.snapshot().state, "recording");
  assert.equal(input.snapshot().byteLength, 0);
  f.pcm([1, 2]);
  input.submit();
  await settle();
  assert.equal(f.events.at(-1).client_utterance_id, "utterance-2");
});

test("15 second byte limit accepts exact maximum and discards the whole overflow", async () => {
  for (const size of [MAX_SPEECH_BYTES, MAX_SPEECH_BYTES + 2]) {
    const f = fixture(), input = f.create();
    await input.start();
    f.recorder.frame({ frameBuffer: new ArrayBuffer(size) });
    input.submit();
    await settle();
    assert.equal(input.snapshot().outcome, size === MAX_SPEECH_BYTES ? "submitted" : "discarded");
  }
});

test("wall-clock deadline cancels even when no PCM arrives", async () => {
  const f = fixture(), input = f.create();
  await input.start();
  [...f.timers.values()][0]();
  await settle();
  assert.equal(input.snapshot().outcome, "discarded");
  assert.match(input.snapshot().error, /deadline/);
  assert.equal(f.recorder.stops, 1);
});

test("deadline while start is stuck discards input but does not claim cleanup completed", async () => {
  const f = fixture(), input = f.create(), start = deferred();
  f.recorder.start = () => start.promise;
  const starting = input.start();
  [...f.timers.values()][0]();
  assert.equal(input.snapshot().state, "stopping");
  assert.equal(await input.start(), false);
  start.resolve();
  await starting;
  await settle();
  assert.equal(input.snapshot().state, "idle");
});

test("session change on the same socket or a replacement socket never receives old PCM/misfire", async () => {
  for (const replaceSocket of [false, true]) {
    const f = fixture(), input = f.create(), next = [];
    await input.start();
    f.pcm([1, 2]);
    if (replaceSocket) f.context.socket = { readyState: 1, bufferedAmount: 0, send: data => next.push(data) };
    else f.context.sessionId = "session-2";
    input.submit();
    await settle();
    assert.deepEqual(types(f), ["stop-local", "speech_start"]);
    assert.deepEqual(next, []);
    assert.equal(input.snapshot().outcome, "discarded");
  }
});

test("disconnect cancels capture, leaves shared socket ownership to the app", async () => {
  const f = fixture(), input = f.create();
  await input.start();
  f.socket.readyState = 3;
  input.disconnect();
  await settle();
  assert.deepEqual(types(f), ["stop-local", "speech_start"]);
  assert.equal(input.snapshot().state, "idle");
});

test("a recorder without onInterruptionBegin still asks questions; other callbacks stay required", async () => {
  // Rokid의 실기기 검증 코드에는 onInterruptionBegin이 없다. 없다고 질문 기능 전체가 막히면 안 된다.
  const f = fixture();
  delete f.recorder.onInterruptionBegin;
  const input = f.create();
  assert.equal(await input.start(), true);
  f.pcm([1, 2]);
  assert.equal(input.submit(), true);
  await settle();
  assert.deepEqual(types(f), ["stop-local", "speech_start", "pcm", "speech_end"]);
  assert.equal(input.snapshot().outcome, "submitted");
  for (const method of ["start", "stop", "onFrameRecorded", "onStop", "onError"]) {
    const g = fixture();
    delete g.recorder[method];
    assert.throws(() => g.create(), new RegExp(`RecorderManager.${method} is required`));
  }
  const h = fixture();
  h.recorder.onInterruptionBegin = "not a function";
  assert.throws(() => h.create(), /onInterruptionBegin must be a function/);
});

test("invalid PCM, recorder errors, interruptions and unexpected stop fail only this input", async () => {
  for (const fail of [f => f.recorder.frame({ frameBuffer: "wrong" }), f => f.recorder.error(),
    f => f.recorder.interrupted(), f => f.recorder.stopped()]) {
    const f = fixture(), input = f.create();
    await input.start();
    fail(f);
    await settle();
    assert.equal(input.snapshot().outcome, "discarded");
    assert.equal(f.socket.readyState, 1);
    assert.equal(await input.start(), true);
    input.cancel();
    await settle();
  }
});

test("backpressure rejects submission before binary", async () => {
  const f = fixture(), input = f.create();
  await input.start();
  f.pcm([1, 2]);
  f.socket.bufferedAmount = MAX_SPEECH_BYTES + 1;
  input.submit();
  await settle();
  assert.equal(types(f).includes("pcm"), false);
  assert.equal(f.events.at(-1).type, "speech_misfire");
});

test("a socket without bufferedAmount still submits; an invalid reported backlog does not", async () => {
  for (const [pending, submitted] of [[undefined, true], [Number.NaN, false], [-1, false]]) {
    const f = fixture(), input = f.create();
    if (pending === undefined) delete f.socket.bufferedAmount;
    else f.socket.bufferedAmount = pending;
    await input.start();
    f.pcm([1, 2]);
    input.submit();
    await settle();
    assert.equal(input.snapshot().outcome, submitted ? "submitted" : "discarded");
    assert.equal(types(f).includes("pcm"), submitted);
  }
});

test("binary or speech_end send failure closes input with misfire and never retries PCM", async () => {
  for (const failure of ["binary", "end"]) {
    const f = fixture(), input = f.create(), send = f.socket.send;
    f.socket.send = data => {
      if ((failure === "binary" && data instanceof ArrayBuffer)
        || (failure === "end" && typeof data === "string" && JSON.parse(data).type === "speech_end")) throw new Error("send failed");
      send(data);
    };
    await input.start();
    f.pcm([1, 2]);
    input.submit();
    await settle();
    assert.equal(input.snapshot().outcome, "discarded");
    assert.equal(f.events.at(-1).type, "speech_misfire");
    assert.equal(input.submit(), false);
  }
});

test("failed misfire requires a new connection before retrying", async () => {
  const f = fixture(), input = f.create(), send = f.socket.send;
  await input.start();
  f.socket.send = () => { throw new Error("send failed"); };
  input.cancel();
  await settle();
  f.socket.send = send;
  assert.equal(await input.start(), false);
  f.context.sessionId = "session-2";
  assert.equal(await input.start(), true);
  input.cancel();
  await settle();
});

test("not-ready Core and invalid IDs leave recorder and playback untouched", async () => {
  for (const change of [f => f.context.sessionId = null, f => f.socket.readyState = 0,
    f => f.options.createUtteranceId = () => ""]) {
    const f = fixture(); change(f);
    const input = f.create();
    assert.equal(await input.start(), false);
    assert.deepEqual(f.events, []);
    assert.equal(f.recorder.starts, 0);
  }
});

test("local playback failure prevents speech_start; dispose permanently prevents new capture", async () => {
  const f = fixture();
  f.options.stopPlayback = () => { throw new Error("output failed"); };
  const input = f.create();
  assert.equal(await input.start(), false);
  await settle();
  assert.deepEqual(f.events, []);
  assert.equal(f.recorder.starts, 0);
  assert.equal(f.recorder.stops, 0);
  input.dispose();
  assert.equal(await input.start(), false);
  assert.equal(input.snapshot().state, "disposed");
});

test("failure before recorder.start never stops an idle recorder and allows the next attempt", async () => {
  for (const fail of ["playback", "speech_start"]) {
    const f = fixture(), send = f.socket.send;
    let failOnce = true;
    if (fail === "playback") {
      f.options.stopPlayback = id => {
        if (failOnce) { failOnce = false; throw new Error("output failed"); }
        f.events.push({ type: "stop-local", id });
      };
    } else {
      f.socket.send = data => {
        if (failOnce && typeof data === "string" && JSON.parse(data).type === "speech_start") {
          failOnce = false;
          throw new Error("send failed");
        }
        send(data);
      };
    }
    // A real RecorderManager may reject stop() while idle.
    f.recorder.stop = async function () { this.stops++; throw new Error("not recording"); };
    const input = f.create();
    assert.equal(await input.start(), false);
    await settle();
    assert.equal(f.recorder.stops, 0);
    assert.equal(input.snapshot().state, "idle");
    assert.equal(input.snapshot().outcome, "discarded");
    assert.equal(await input.start(), true);
    assert.equal(f.recorder.starts, 1);
  }
});

test("duplicate clicks cannot start two recordings; late ended/error after submission is ignored", async () => {
  const f = fixture(), input = f.create();
  const first = input.start();
  assert.equal(await input.start(), false);
  await first;
  f.pcm([1, 2]);
  input.submit();
  await settle();
  const before = f.events.length;
  f.recorder.stopped(); f.recorder.error();
  assert.equal(f.events.length, before);
  assert.equal(input.snapshot().outcome, "submitted");
});
