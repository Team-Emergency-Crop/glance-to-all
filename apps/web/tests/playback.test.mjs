import assert from "node:assert/strict";
import { test } from "node:test";
import { MAX_PLAYBACK_ITEMS, PlaybackQueue } from "../src/playback/queue.ts";
import { deferred, flushAudio, installAudioContext } from "./audio-context-fixture.mjs";

const clip = (id, audio = new Blob(["WAV fixture"])) => ({ id, label: `${id}.wav`, audio });

async function scenario(run, change = () => {}) {
  const audio = installAudioContext();
  const events = [];
  const queue = new PlaybackQueue({
    onChange: snapshot => change(snapshot, queue),
    onEvent: (type, item, at) => events.push({ type, id: item?.id, at }),
  });
  try { await run({ queue, events, ...audio }); }
  finally { queue.dispose(); await flushAudio(); audio.restore(); }
}

test("pause preserves the current audio position, future reservations and newly received audio", () => scenario(async ({ queue, contexts, control, events, advance }) => {
  queue.enqueue([clip("a"), clip("b"), clip("c")]); queue.play(); await flushAudio(); await advance(0.4);
  const context = contexts[0];
  const sources = [...context.sources];
  queue.pause(); await flushAudio();
  control.now += 5000;
  queue.enqueue([clip("d")]); queue.play(); queue.retry(); await flushAudio();
  assert.equal(context.state, "suspended");
  assert.equal(context.currentTime, 0.4);
  assert.equal(queue.snapshot.state, "paused");
  assert.equal(context.sources.length, 3);
  assert.ok(sources.every(source => !source.stopped));
  assert.equal(queue.snapshot.completedCount, 0);
  queue.resume(); await flushAudio();
  assert.deepEqual(context.sources, sources);
  assert.equal(queue.snapshot.state, "playing");
  for (const end of [1.03, 2.03, 3.0300000000000002, 4.03]) await advance(end);
  assert.equal(queue.snapshot.completedCount, 4);
  assert.equal(events.filter(event => event.type === "started" && event.id === "a").length, 1);
}));

test("pause before the first chunk prevents automatic playback until explicit resume", () => scenario(async ({ queue, contexts, advance }) => {
  queue.pause(); queue.enqueue([clip("a")]); queue.play(); await flushAudio();
  assert.equal(contexts.length, 0);
  assert.equal(queue.snapshot.state, "paused");
  queue.resume(); await flushAudio(); await advance(0.03);
  assert.equal(queue.snapshot.state, "playing");
}));

test("a decode finishing during pause stays silent and stop discards it permanently", () => scenario(async ({ queue, contexts, control }) => {
  const gate = deferred(); control.decodeGate = gate;
  queue.enqueue([clip("a")]); queue.play(); await flushAudio(); queue.pause();
  gate.resolve(); await flushAudio();
  assert.equal(queue.snapshot.state, "paused");
  assert.equal(contexts[0].state, "suspended");
  queue.stop(); queue.resume(); await flushAudio();
  assert.equal(queue.snapshot.state, "idle");
  assert.ok(contexts[0].sources.every(source => source.stopped));
}));

test("a delayed suspend cannot freeze the replacement turn", () => scenario(async ({ queue, contexts, control, advance }) => {
  queue.enqueue([clip("old")]); queue.play(); await flushAudio(); await advance(0.2);
  const gate = deferred(); control.suspendGate = gate;
  queue.pause(); queue.stop(); queue.enqueue([clip("new")]); queue.play(); await flushAudio();
  gate.resolve(); await flushAudio();
  assert.equal(contexts[0].state, "running");
  assert.equal(queue.snapshot.current.id, "new");
  assert.equal(contexts[0].sources[0].stopped, true);
}));

test("pause failure discards queued audio instead of pretending it is silent", () => scenario(async ({ queue, contexts, control }) => {
  queue.enqueue([clip("a")]); queue.play(); await flushAudio();
  control.suspendError = new Error("device lost"); queue.pause(); await flushAudio();
  assert.equal(queue.snapshot.state, "error");
  assert.equal(queue.snapshot.pending.length, 0);
  assert.ok(contexts[0].sources.every(source => source.stopped));
}));

test("chunks are prepared before the previous end and share exact adjacent audio-clock boundaries", () => scenario(async ({ queue, contexts, events, advance }) => {
  queue.enqueue([clip("a"), clip("b"), clip("c")]);
  assert.equal(contexts.length, 0);
  queue.play(); queue.play();
  await flushAudio();
  const context = contexts[0];
  assert.equal(context.sampleRate, 24000);
  assert.equal(context.sources.length, 3);
  assert.deepEqual(context.sources.map(source => source.when), [0.03, 1.03, 2.0300000000000002]);
  assert.deepEqual(events, []);
  assert.equal(queue.snapshot.state, "starting");
  await advance(0.03);
  assert.equal(queue.snapshot.state, "playing");
  await advance(1.03);
  assert.equal(queue.snapshot.current.id, "b");
  await advance(context.sources[2].when + 1);
  assert.equal(queue.snapshot.state, "idle");
  assert.equal(queue.snapshot.completedCount, 3);
  assert.equal(queue.snapshot.underrunCount, 0);
  assert.deepEqual(events.map(event => `${event.type}:${event.id}`), ["started:a", "ended:a", "started:b", "ended:b", "started:c", "ended:c"]);
  assert.ok(context.sources.every(source => source.disconnected));
}));

test("a short final chunk uses decoded duration and late JS notifications do not become playback timestamps", () => scenario(async ({ queue, contexts, control, events, advance, frame }) => {
  queue.enqueue([clip("a")]); queue.play(); await flushAudio();
  control.duration = 0.72;
  queue.enqueue([clip("tail")]); await flushAudio();
  const sources = contexts[0].sources;
  assert.equal(sources[1].when, sources[0].when + 1);
  await advance(1.2, { notify: false });
  assert.deepEqual(events, []);
  frame();
  const starts = events.filter(event => event.type === "started");
  assert.ok(Math.abs(starts[0].at - 30) < 0.001);
  assert.ok(Math.abs(starts[1].at - 1030) < 0.001);
  await advance(sources[1].when + 0.72);
  assert.equal(queue.snapshot.completedCount, 2);
}));

test("only three chunks are decoded ahead; later chunks are prepared while audio remains scheduled", () => scenario(async ({ queue, contexts, advance }) => {
  queue.enqueue(Array.from({ length: 6 }, (_, index) => clip(String(index))));
  queue.play(); await flushAudio();
  const context = contexts[0];
  assert.equal(context.decodeCalls, 3);
  await advance(1.03);
  assert.equal(context.decodeCalls, 4);
  assert.equal(context.sources[3].when, context.sources[2].when + 1);
  assert.equal(queue.snapshot.underrunCount, 0);
}));

test("stop cancels current and future sources and ignores late end callbacks", () => scenario(async ({ queue, contexts, events, advance, frames }) => {
  queue.enqueue([clip("a"), clip("b"), clip("c")]); queue.play(); await flushAudio();
  await advance(0.2);
  const sources = contexts[0].sources;
  const lateEnd = sources[0].onended;
  queue.stop();
  assert.ok(sources.every(source => source.stopped && source.disconnected));
  assert.equal(frames.size, 0);
  lateEnd(); await advance(4);
  assert.equal(queue.snapshot.completedCount, 0);
  assert.equal(queue.snapshot.current, null);
  assert.deepEqual(queue.snapshot.pending, []);
  assert.deepEqual(events.map(event => event.type), ["started", "stopped"]);
}));

test("a cancelled decode cannot overwrite a replacement turn and decodes never run concurrently", () => scenario(async ({ queue, contexts, control, events, advance }) => {
  const gate = deferred(); control.decodeGate = gate;
  queue.enqueue([clip("old")]); queue.play(); await flushAudio();
  queue.stop(); control.decodeGate = null;
  queue.enqueue([clip("new")]); queue.play(); await flushAudio();
  assert.equal(contexts[0].decodeCalls, 1);
  gate.resolve(); await flushAudio();
  assert.equal(contexts[0].sources.length, 1);
  await advance(0.03);
  assert.equal(queue.snapshot.current.id, "new");
  assert.deepEqual(events.filter(event => event.type === "started").map(event => event.id), ["new"]);
}));

test("late network input resumes after an underrun without overlap and records the shortage", () => scenario(async ({ queue, contexts, advance }) => {
  queue.enqueue([clip("a")]); queue.play(); await flushAudio();
  await advance(1.03);
  assert.equal(queue.snapshot.state, "idle");
  await advance(1.5);
  queue.enqueue([clip("late")]); await flushAudio();
  assert.equal(queue.snapshot.underrunCount, 1);
  assert.equal(contexts[0].sources[1].when, 1.53);
  await advance(contexts[0].sources[1].when + contexts[0].sources[1].buffer.duration);
  assert.equal(queue.snapshot.completedCount, 2);
}));

test("autoplay block retains all audio and explicit retry resumes the same context", () => scenario(async ({ queue, contexts, control, events, advance }) => {
  control.resumeError = new DOMException("blocked", "NotAllowedError");
  queue.prepare(); await flushAudio();
  queue.enqueue([clip("a")]); queue.play(); await flushAudio();
  assert.equal(queue.snapshot.state, "blocked");
  assert.equal(contexts[0].decodeCalls, 0);
  const calls = contexts[0].resumeCalls;
  queue.enqueue([clip("b")]); queue.play(); await flushAudio();
  assert.equal(contexts[0].resumeCalls, calls);
  assert.deepEqual(events, []);
  control.resumeError = null;
  queue.retry(); await flushAudio(); await advance(0.03);
  assert.equal(contexts.length, 1);
  assert.equal(queue.snapshot.state, "playing");
  assert.equal(queue.snapshot.pending[0].id, "b");
}));

test("a pending blocked resume and its late rejection cannot affect a stopped queue", () => scenario(async ({ queue, contexts, control }) => {
  const gate = deferred(); control.resumeGate = gate;
  queue.enqueue([clip("a")]); queue.play();
  assert.equal(queue.snapshot.state, "blocked");
  queue.stop(); queue.retry();
  gate.reject(new DOMException("cancelled", "NotAllowedError")); await flushAudio();
  assert.equal(queue.snapshot.state, "idle");
  assert.equal(contexts[0].sources.length, 0);
}));

test("prepare unlocks once from a user gesture and later audio reuses the context", () => scenario(async ({ queue, contexts, events, advance }) => {
  queue.prepare(); await flushAudio();
  assert.equal(contexts[0].state, "running");
  assert.deepEqual(events, []);
  queue.stop(); queue.enqueue([clip("response")]); queue.play();
  await flushAudio(); await advance(0.03);
  assert.equal(contexts.length, 1);
  assert.equal(queue.snapshot.state, "playing");
}));

for (const state of ["suspended", "interrupted"]) {
test(`${state} freezes completion until the audio context runs again`, () => scenario(async ({ queue, contexts, events, advance }) => {
  queue.enqueue([clip("a"), clip("b")]); queue.play(); await flushAudio(); await advance(0.2);
  const context = contexts[0];
  context.setState(state);
  assert.equal(queue.snapshot.state, "blocked");
  assert.equal(events.filter(event => event.type === "ended").length, 0);
  queue.retry(); await flushAudio();
  assert.equal(queue.snapshot.state, "playing");
  await advance(context.sources[1].when + context.sources[1].buffer.duration);
  assert.equal(queue.snapshot.completedCount, 2);
}));
}

test("an old resume rejection cannot clear a newer response", () => scenario(async ({ queue, contexts, control, advance }) => {
  const gate = deferred(); control.resumeGate = gate;
  queue.enqueue([clip("old")]); queue.play(); queue.stop();
  control.resumeGate = null;
  queue.enqueue([clip("new")]); queue.play(); await flushAudio(); await advance(0.03);
  gate.reject(new DOMException("old blocked request", "NotAllowedError")); await flushAudio();
  assert.equal(contexts.length, 1);
  assert.equal(queue.snapshot.current.id, "new");
  assert.equal(queue.snapshot.state, "playing");
}));

for (const failure of ["decodeError", "startError"]) {
  test(`${failure} clears queued audio once and permits an explicit new selection`, () => scenario(async ({ queue, control, events, advance }) => {
    control[failure] = new Error("broken");
    queue.enqueue([clip("broken"), clip("discard")]); queue.play(); await flushAudio();
    assert.equal(queue.snapshot.state, "error");
    assert.deepEqual(queue.snapshot.pending, []);
    assert.equal(events.filter(event => event.type === "error").length, 1);
    control[failure] = null;
    queue.enqueue([clip("good")]); queue.play(); await flushAudio(); await advance(0.03);
    assert.equal(queue.snapshot.current.id, "good");
  }));
}

test("decoded buffers have their own memory bound", () => scenario(async ({ queue, control }) => {
  control.duration = 1000; control.rate = 48000;
  queue.enqueue([clip("too-large")]); queue.play(); await flushAudio();
  assert.equal(queue.snapshot.state, "error");
  assert.match(queue.snapshot.error, /용량/);
}));

test("invalid batches do not partially enqueue or interrupt valid playback", () => scenario(async ({ queue, contexts, advance }) => {
  queue.enqueue([clip("a")]); queue.play(); await flushAudio(); await advance(0.03);
  for (const batch of [[clip("b"), clip("a")], [clip("b"), clip("empty", new Blob())],
    Array.from({ length: MAX_PLAYBACK_ITEMS }, (_, index) => clip(String(index)))]) {
    assert.throws(() => queue.enqueue(batch));
    assert.equal(queue.snapshot.current.id, "a");
    assert.equal(contexts[0].sources[0].stopped, false);
  }
  class LargeBlob extends Blob { get size() { return 17 * 1024 * 1024; } }
  assert.throws(() => queue.enqueue([clip("big1", new LargeBlob(["a"])), clip("big2", new LargeBlob(["b"]))]), /32 MiB/);
}));

for (const state of ["starting", "playing"]) {
  test(`stopping from the ${state} callback prevents stale starts`, () => scenario(async ({ queue, events, advance, contexts }) => {
    queue.enqueue([clip("a"), clip("b")]); queue.play(); await flushAudio();
    if (contexts.length) await advance(0.03);
    assert.equal(queue.snapshot.state, "idle");
    assert.equal(events.filter(event => event.type === "started").length, 0);
  }, (snapshot, queue) => { if (snapshot.state === state) queue.stop(); }));
}

test("dispose cancels reservations, closes the output context and rejects new input", () => scenario(async ({ queue, contexts, frames }) => {
  queue.enqueue([clip("a"), clip("b")]); queue.play(); await flushAudio();
  queue.dispose(); queue.dispose(); await flushAudio();
  assert.equal(contexts[0].closeCalls, 1);
  assert.ok(contexts[0].sources.every(source => source.stopped));
  assert.equal(frames.size, 0);
  assert.throws(() => queue.enqueue([clip("late")]), /종료/);
}));
