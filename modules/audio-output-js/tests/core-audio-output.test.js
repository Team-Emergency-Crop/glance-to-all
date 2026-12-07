import assert from "node:assert/strict";
import { test } from "node:test";
import { createCoreAudioOutput } from "../core-audio-output.js";
import { OUTPUT_LIMITS } from "../audio-frame.js";
import { createButtonSpeechInput } from "../../audio-input-js/button-speech-input.js";
import { fakeContext, frame, ref } from "./fixtures.js";

function fixture(options = {}) {
  const context = fakeContext(), events = [], states = [];
  const output = createCoreAudioOutput({ createContext: () => context,
    sendEvent: (event, reference) => events.push({ event, ref: reference }), onChange: s => states.push(s), ...options });
  output.connect("s1");
  output.activate(ref());
  return { context, events, states, output };
}
const settle = () => new Promise(resolve => setImmediate(resolve));

test("resamples and schedules adjacent chunks without per-chunk lead; waits for actual ended and EOF", () => {
  const { output, context, events } = fixture();
  for (let i = 0; i < 5; i++) assert.equal(output.receive(frame(i)), true);
  assert.equal(context.sources.length, 3);
  assert.equal(context.sources[0].buffer.sampleRate, 44100);
  assert.equal(context.sources[0].buffer.length, 441);
  assert.equal(context.sources[0].at, 0.03);
  assert.equal(context.sources[1].at, 0.04);
  output.finish(ref(), 5);
  assert.deepEqual(events, []);
  for (let i = 0; i < 5; i++) context.sources[i].end();
  assert.equal(context.sources.length, 5);
  assert.equal(output.snapshot().state, "completed");
  assert.equal(output.snapshot().heldBytes, 0);
  assert.deepEqual(events, [{ event: { type: "playback_end", turn_id: "t1" }, ref: ref() }]);
  output.finish(ref(), 5); context.sources[4].end();
  assert.equal(events.length, 1);
});

test("writes resampled PCM into the AudioBuffer channel", () => {
  const { output, context } = fixture();
  const pcm = new ArrayBuffer(480), view = new DataView(pcm);
  for (let i = 0; i < 240; i++) view.setInt16(i * 2, 16384, true);
  assert.equal(output.receive(frame(0, {}, pcm)), true);
  const { samples } = context.sources[0].buffer;
  assert.equal(samples.length, 441);
  assert.ok(samples.every(s => s === 0.5));
});

test("ended before turn_end and zero-chunk turns complete only at valid EOF", () => {
  for (const count of [0, 1]) {
    const { output, context, events } = fixture();
    if (count) { output.receive(frame()); context.sources[0].end(); }
    assert.equal(events.length, 0);
    output.finish(ref(), count);
    assert.equal(events[0].event.type, "playback_end");
  }
});

test("out-of-order ended callbacks cannot finish or refill beyond the three-source window", () => {
  const { output, context, events } = fixture();
  for (let i = 0; i < 4; i++) output.receive(frame(i));
  output.finish(ref(), 4);
  context.sources[2].end();
  assert.equal(context.sources.length, 3);
  assert.equal(output.snapshot().completedCount, 0);
  context.sources[0].end(); context.sources[1].end();
  assert.equal(output.snapshot().completedCount, 3);
  assert.equal(events.length, 0);
  context.sources[3].end();
  assert.equal(events.length, 1);
});

test("barge-in stops every scheduled source and stale ended cannot acknowledge a new turn", () => {
  const { output, context, events } = fixture();
  output.receive(frame());
  const oldEnded = context.sources[0].onended;
  output.stop();
  assert.equal(context.sources[0].stopped, true);
  assert.equal(output.receive(frame(1)), false);
  assert.equal(output.activate(ref()), false);
  output.activate(ref("t2"));
  oldEnded();
  output.receive(frame(0, { turn_id: "t2" }));
  output.finish(ref("t2"), 1);
  context.sources[1].end();
  assert.deepEqual(events.map(x => x.event), [{ type: "playback_end", turn_id: "t2" }]);
});

test("server cancellation, context change, and disconnect never emit playback_abort/end", () => {
  for (const action of [o => o.cancel(ref()), o => o.setContext(1), o => o.disconnect()]) {
    const { output, context, events } = fixture();
    output.receive(frame());
    const late = context.sources[0].onended;
    action(output); late();
    assert.equal(output.receive(frame(1)), false);
    assert.equal(output.finish(ref(), 1), false);
    assert.equal(output.snapshot().heldBytes, 0);
    assert.deepEqual(events, []);
  }
});

test("new session or newer context rejects prior references and audio", () => {
  const { output, events } = fixture();
  output.connect("s2");
  assert.equal(output.activate(ref()), false);
  assert.equal(output.activate(ref("t2", "s2", 2)), true);
  assert.equal(output.receive(frame()), false);
  assert.equal(output.activate(ref("t3", "s2", 1)), false);
  assert.equal(output.cancel(ref()), false);
  assert.deepEqual(events, []);
});

test("duplicates are ignored, sequence gaps and incorrect EOF fail the current turn once", () => {
  for (const fail of [o => o.receive(frame(2)), o => o.finish(ref(), 2)]) {
    const { output, context, events } = fixture();
    output.receive(frame());
    assert.equal(output.receive(frame()), false);
    assert.equal(output.snapshot().receivedCount, 1);
    fail(output);
    assert.equal(output.snapshot().state, "error");
    assert.equal(context.sources[0].stopped, true);
    assert.deepEqual(events.map(x => x.event), [{ type: "playback_abort", turn_id: "t1", outcome: "error", reason: "playback_error" }]);
    output.finish(ref(), 1);
    assert.equal(events.length, 1);
  }
});

test("new audio after EOF fails instead of completing a truncated reply", () => {
  const { output, events } = fixture();
  output.receive(frame()); output.finish(ref(), 1);
  output.receive(frame(1));
  assert.equal(events[0].event.type, "playback_abort");
});

test("explicit user stop reports stopped once, including while output is blocked", async () => {
  const { output, context, events } = fixture();
  await output.pause();
  output.receive(frame());
  output.stopByUser(); output.stopByUser();
  assert.equal(context.sources.length, 0);
  assert.deepEqual(events.map(x => x.event), [{ type: "playback_abort", turn_id: "t1", outcome: "stopped", reason: "user_stop" }]);
});

test("pause retains pending and scheduled bytes and suppresses completion until resumed", async () => {
  const { output, context, events } = fixture();
  output.receive(frame());
  await output.pause();
  assert.equal(await output.prepare(), false);
  assert.equal(context.state, "suspended");
  output.receive(frame(1));
  assert.equal(output.snapshot().pendingCount, 1);
  assert.ok(output.snapshot().heldBytes > 480);
  output.finish(ref(), 2);
  context.sources[0].end();
  assert.equal(events.length, 0);
  await output.resume();
  assert.equal(context.sources.length, 2);
  context.sources[1].end();
  assert.equal(events[0].event.type, "playback_end");
});

test("suspended context preserves PCM for resume retry without regenerating a response", async () => {
  const context = fakeContext(); context.state = "suspended";
  const resume = context.resume;
  context.resume = async () => { throw new Error("blocked"); };
  const { output, events } = fixture({ createContext: () => context });
  await settle();
  output.receive(frame()); output.finish(ref(), 1);
  assert.equal(output.snapshot().playbackState, "blocked");
  assert.equal(output.snapshot().heldBytes, 480);
  assert.equal(events.length, 0);
  context.resume = resume;
  await output.resume(); context.sources[0].end();
  assert.equal(events[0].event.type, "playback_end");
});

test("capacity includes held output while paused; overflow discards and aborts", async () => {
  const { output, events } = fixture();
  await output.pause();
  for (let i = 0; i < OUTPUT_LIMITS.items; i++) assert.equal(output.receive(frame(i)), true);
  assert.equal(output.receive(frame(OUTPUT_LIMITS.items)), false);
  assert.equal(output.snapshot().heldBytes, 0);
  assert.equal(events[0].event.outcome, "error");
});

test("expanded PCM memory is bounded before device allocation", () => {
  const context = fakeContext(96000);
  const { output, events } = fixture({ createContext: () => context });
  const pcm = new ArrayBuffer(4 * 1024 * 1024);
  assert.equal(output.receive(frame(0, { sample_rate_hz: 8000 }, pcm)), false);
  assert.equal(context.sources.length, 0);
  assert.equal(events[0].event.outcome, "error");
});

test("corrupt WAV and device start errors abort, release nodes, and allow next turn", () => {
  for (const kind of ["wav", "device"]) {
    const { output, context, events } = fixture();
    if (kind === "device") {
      const create = context.createBufferSource.bind(context);
      context.createBufferSource = () => { const s = create(); s.start = () => { throw null; }; return s; };
    }
    output.receive(kind === "wav" ? new ArrayBuffer(5) : frame());
    assert.equal(output.snapshot().state, "error");
    assert.equal(output.snapshot().heldBytes, 0);
    assert.equal(events[0].event.outcome, "error");
    assert.ok(context.sources.every(s => s.stopped && s.disconnected));
    assert.equal(output.activate(ref("t2")), true);
  }
});

test("closing output mid-turn fails and dispose releases the context", async () => {
  const { output, context, events } = fixture();
  output.receive(frame()); await context.close();
  assert.equal(events[0].event.outcome, "error");
  await output.dispose();
  assert.equal(output.activate(ref("t2")), false);
  assert.equal(output.snapshot().state, "disposed");
  assert.equal(await output.prepare(), false);
});

test("late resume after disposal cannot schedule or send, even with pending audio", async () => {
  const context = fakeContext(); context.state = "suspended";
  let resolve;
  context.resume = () => new Promise(done => { resolve = done; });
  const { output, events } = fixture({ createContext: () => context });
  output.receive(frame()); output.finish(ref(), 1);
  await output.dispose();
  resolve(); await settle();
  assert.equal(context.sources.length, 0);
  assert.equal(output.snapshot().state, "disposed");
  assert.deepEqual(events, []);
});

test("context construction failures and invalid device rates fail the active turn", () => {
  for (const createContext of [() => { throw new Error("no output"); }, () => fakeContext(0)]) {
    const { output, events } = fixture({ createContext });
    assert.equal(output.snapshot().state, "error");
    assert.equal(events[0].event.outcome, "error");
  }
});

test("zero-chunk EOF during pause waits until resume", async () => {
  const { output, events } = fixture();
  await output.pause(); output.finish(ref(), 0);
  assert.deepEqual(events, []);
  await output.resume();
  assert.equal(events[0].event.type, "playback_end");
});

test("failed result send is not retried and requires reconnection", () => {
  let calls = 0;
  const metrics = [];
  const { output } = fixture({ sendEvent: () => { calls++; throw new Error("closed socket"); }, onMetric: e => metrics.push(e) });
  output.finish(ref(), 0); output.finish(ref(), 0);
  assert.equal(calls, 1);
  assert.match(output.snapshot().notificationError, /reconnect/);
  assert.equal(metrics.at(-1).type, "output_error");
  assert.equal(metrics.at(-1).reason, "playback_report_failed");
  assert.equal(output.activate(ref("t2")), false);
  output.connect("s2");
  assert.equal(output.activate(ref("t2", "s2")), true);
});

test("new chunk after underrun gets lead time; no completion inferred from the clock alone", () => {
  const { output, context, events } = fixture();
  output.receive(frame()); context.currentTime = 2;
  assert.equal(output.snapshot().completedCount, 0);
  context.sources[0].end();
  output.receive(frame(1));
  assert.equal(context.sources[1].at, 2.03);
  assert.equal(output.snapshot().underrunCount, 1);
  assert.equal(events.length, 0);
});

test("button input interrupts output locally, then shares the speech contract without duplicate abort", async () => {
  const { output, context, events } = fixture();
  output.receive(frame());
  const recorder = { onFrameRecorded(fn) { this.frame = fn; }, onStop(fn) { this.ended = fn; },
    onError() {}, onInterruptionBegin() {}, async start() {}, async stop() { this.ended(); } };
  const sent = [], socket = { readyState: 1, bufferedAmount: 0, send: data => sent.push(data) };
  const input = createButtonSpeechInput({ recorder, getConnection: () => ({ socket, sessionId: "s1" }),
    createUtteranceId: () => "u1", stopPlayback: () => output.stop() });
  await input.start();
  assert.equal(context.sources[0].stopped, true);
  recorder.frame({ frameBuffer: new ArrayBuffer(4) });
  input.submit(); await settle();
  assert.deepEqual(sent.map(x => typeof x === "string" ? JSON.parse(x).type : "pcm"), ["speech_start", "pcm", "speech_end"]);
  assert.deepEqual(events, []);
  output.activate(ref("answer"));
  output.receive(frame(0, { turn_id: "answer" })); output.finish(ref("answer"), 1);
  context.sources[1].end();
  assert.equal(events[0].event.turn_id, "answer");
  await output.dispose();
});

// AIUI-like host: events only via addEventListener, on* never dispatched, and setting on* to null throws.
function strictTarget(target) {
  const listeners = {};
  target.addEventListener = (type, fn) => { (listeners[type] ||= new Set()).add(fn); };
  target.removeEventListener = (type, fn) => { listeners[type]?.delete(fn); };
  target.dispatch = type => { for (const fn of [...(listeners[type] || [])]) fn({ type }); };
  target.listenerCount = type => listeners[type]?.size ?? 0;
  for (const name of ["onended", "onstatechange"]) {
    Object.defineProperty(target, name, { get: () => undefined,
      set(value) { if (value == null) throw new TypeError(`host rejects ${name} = null`); } });
  }
  return target;
}
function strictContext() {
  const context = strictTarget(fakeContext());
  const create = context.createBufferSource.bind(context);
  context.createBufferSource = () => {
    const source = strictTarget(create());
    source.stop = function () { this.stopped = true; this.dispatch("ended"); };
    source.end = function () { this.dispatch("ended"); };
    return source;
  };
  context.resume = async function () { this.state = "running"; this.dispatch("statechange"); };
  return context;
}

test("a strict AIUI-like host completes playback via ended listeners and reports playback_end once", () => {
  const context = strictContext(), events = [];
  const output = createCoreAudioOutput({ createContext: () => context, sendEvent: event => events.push(event) });
  output.connect("s1"); output.activate(ref());
  for (let i = 0; i < 2; i++) assert.equal(output.receive(frame(i)), true);
  output.finish(ref(), 2);
  for (const source of context.sources) source.end();
  assert.equal(output.snapshot().state, "completed");
  assert.deepEqual(events, [{ type: "playback_end", turn_id: "t1" }]);
  assert.ok(context.sources.every(source => source.listenerCount("ended") === 0));
});

test("a strict AIUI-like host stops by user without throwing and reports playback_abort once", () => {
  const context = strictContext(), events = [];
  const output = createCoreAudioOutput({ createContext: () => context, sendEvent: event => events.push(event) });
  output.connect("s1"); output.activate(ref());
  assert.equal(output.receive(frame(0)), true);
  assert.equal(output.stopByUser(), true);
  assert.equal(output.snapshot().state, "cancelled");
  assert.deepEqual(events, [{ type: "playback_abort", turn_id: "t1", outcome: "stopped", reason: "user_stop" }]);
  context.sources[0].end();
  assert.equal(events.length, 1);
  output.activate(ref("t2"));
  assert.equal(output.snapshot().state, "receiving");
});

test("a strict AIUI-like host resumes a suspended context through the statechange listener", async () => {
  const context = strictContext(); context.state = "suspended";
  const output = createCoreAudioOutput({ createContext: () => context, sendEvent: () => {} });
  output.connect("s1"); output.activate(ref());
  assert.equal(output.receive(frame(0)), true);
  await settle();
  assert.equal(context.listenerCount("statechange"), 1);
  assert.equal(context.sources.length, 1);
  await output.prepare();
  assert.equal(context.listenerCount("statechange"), 1);
  await output.dispose();
  assert.equal(context.listenerCount("statechange"), 0);
});

test("a local cue plays without reporting to Core, answer audio waits for it, and stop silences it", async () => {
  const { output, context, events } = fixture();
  await settle();
  const lead = output.playCue(new ArrayBuffer(4800), 24000); // 0.1 s
  assert.equal(lead, 30);
  const cue = context.sources[0];
  assert.equal(cue.at, 0.03);
  assert.ok(Math.abs(cue.buffer.duration - 0.1) < 0.001);
  output.receive(frame(0));
  assert.ok(Math.abs(context.sources[1].at - 0.13) < 0.001, "answer starts after the cue");
  assert.equal(output.snapshot().underrunCount, 0);
  output.stop();
  assert.equal(cue.stopped, true);
  assert.deepEqual(events, []);
});

test("a cue is not played without a running context and never replaces turn state", () => {
  const context = fakeContext();
  const output = createCoreAudioOutput({ createContext: () => context, sendEvent: () => true });
  assert.equal(output.playCue(new ArrayBuffer(480), 24000), null);
  assert.equal(context.sources.length, 0);
  assert.equal(output.snapshot().state, "idle");
});

function holdFixture() {
  const timers = new Map();
  const f = fixture({ holdFirstMs: 700,
    setTimer(fn, ms) { const key = {}; timers.set(key, { fn, ms }); return key; },
    clearTimer(key) { timers.delete(key); } });
  const fire = () => { for (const [key, t] of [...timers]) { timers.delete(key); t.fn(); } };
  return { ...f, timers, fire };
}

test("hold keeps the first chunk until the second arrives, then plays both back to back", async () => {
  const { output, context, timers } = holdFixture();
  await settle();
  output.receive(frame(0));
  assert.equal(context.sources.length, 0, "first chunk held");
  assert.equal(timers.size, 1);
  output.receive(frame(1));
  assert.equal(timers.size, 0);
  assert.equal(context.sources.length, 2);
  assert.ok(Math.abs(context.sources[1].at - (context.sources[0].at + 0.01)) < 1e-9, "adjacent, no gap");
  assert.equal(output.snapshot().underrunCount, 0);
});

test("hold releases at its limit or when the turn ends with a single chunk", async () => {
  const a = holdFixture();
  await settle();
  a.output.receive(frame(0));
  a.fire();
  assert.equal(a.context.sources.length, 1, "released after holdFirstMs");
  const b = holdFixture();
  await settle();
  b.output.receive(frame(0));
  b.output.finish(ref(), 1);
  assert.equal(b.context.sources.length, 1, "released by turn_end");
  assert.equal(b.timers.size, 0);
  b.context.sources[0].end();
  assert.equal(b.output.snapshot().state, "completed");
});

test("stopping a held turn clears the hold timer and plays nothing", async () => {
  const { output, context, timers } = holdFixture();
  await settle();
  output.receive(frame(0));
  output.stop();
  assert.equal(timers.size, 0);
  assert.equal(context.sources.length, 0);
});

test("caption follows the chunk that is playing and clears when the turn ends or stops", () => {
  const { output, context } = fixture();
  output.receive(frame(0, { text: "첫 문장." }));
  output.receive(frame(1, { text: "둘째 문장." }));
  output.receive(frame(2));
  assert.equal(output.snapshot().caption, "첫 문장.");
  context.sources[0].end();
  assert.equal(output.snapshot().caption, "둘째 문장.");
  context.sources[1].end();
  assert.equal(output.snapshot().caption, null); // a chunk without text shows nothing
  output.finish(ref(), 3);
  context.sources[2].end();
  assert.equal(output.snapshot().state, "completed");
  assert.equal(output.snapshot().caption, null);
  output.activate(ref("t2"));
  output.receive(frame(0, { turn_id: "t2", text: "다음 해설." }));
  assert.equal(output.snapshot().caption, "다음 해설.");
  output.stop();
  assert.equal(output.snapshot().caption, null);
});
