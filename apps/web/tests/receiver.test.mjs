import assert from "node:assert/strict";
import { test } from "node:test";
import { PlaybackQueue } from "../src/playback/queue.ts";
import { AudioReceiver, RECEIVER_LIMITS } from "../src/playback/receiver.ts";
import { createMockClips, runMockScenario } from "../src/playback/mock.ts";
import { flushAudio, installAudioContext } from "./audio-context-fixture.mjs";

const ref = (turnId = "turn-1", artworkContextVersion = 1, sessionId = "session-1") => ({ sessionId, turnId, artworkContextVersion });
const phrase = (index, turn = ref(), audio = new Blob(["WAV fixture"], { type: "audio/wav" })) => ({ ref: turn, index, label: `${index}.wav`, audio });

async function scenario(run, options = {}) {
  const audio = installAudioContext();
  const changes = [];
  let receiver;
  const queue = new PlaybackQueue({
    onChange: snapshot => receiver?.observePlaybackState(snapshot),
    onEvent: (type, item, at) => receiver?.observePlaybackEvent(type, item, at),
  });
  receiver = new AudioReceiver(queue, { now: () => audio.control.now,
    onChange: snapshot => changes.push(snapshot.state), ...options });
  const play = async () => { receiver.play(); await flushAudio(); };
  const start = async () => {
    await flushAudio();
    const context = audio.contexts.at(-1);
    const source = context.sources.find(source => !source.stopped && !source.ended);
    if (source) await audio.advance(Math.max(context.currentTime, source.when));
  };
  const finish = async () => {
    await flushAudio();
    const source = audio.contexts.at(-1).sources.find(source => !source.stopped && !source.ended);
    if (source) await audio.advance(source.when + source.buffer.duration);
  };
  try {
    receiver.connect("session-1"); receiver.activate(ref());
    await run({ receiver, queue, changes, play, start, finish, ...audio });
  } finally { receiver.dispose(); queue.dispose(); await flushAudio(); audio.restore(); }
}

test("paused reception keeps accepting chunks and EOF but completes only after resume", () => scenario(async ({ receiver, queue, contexts, play, finish }) => {
  assert.equal(receiver.pause(), true);
  receiver.receive(phrase(0)); await play(); receiver.receive(phrase(1)); receiver.finish(ref(), 2);
  assert.equal(receiver.snapshot.state, "draining");
  assert.equal(receiver.snapshot.paused, true);
  assert.equal(contexts.length, 0);
  assert.equal(queue.snapshot.state, "paused");
  assert.equal(receiver.resume(), true);
  await finish(); await finish();
  assert.equal(receiver.snapshot.state, "completed");
  assert.equal(receiver.snapshot.completedCount, 2);
}));

test("EOF with no remaining audio waits for a pending review and cancellation invalidates resume", () => scenario(async ({ receiver, queue }) => {
  receiver.pause(); receiver.finish(ref(), 0);
  assert.equal(receiver.snapshot.state, "draining");
  receiver.resume();
  assert.equal(receiver.snapshot.state, "completed");
  receiver.activate(ref("turn-2")); receiver.pause(); receiver.cancel(ref("turn-2"));
  assert.equal(receiver.resume(), false);
  assert.equal(queue.snapshot.state, "idle");
}));

test("EOF counts scheduled audio only after its audio-clock end, and a drain before EOF is not completion", () => scenario(async ({ receiver, queue, play, finish }) => {
  receiver.receive(phrase(0)); await play();
  assert.equal(receiver.snapshot.completedCount, 0);
  assert.equal(receiver.snapshot.timings[0].startedAt, null);
  await finish();
  assert.equal(receiver.snapshot.state, "receiving");
  receiver.receive(phrase(1)); await flushAudio();
  assert.equal(receiver.finish(ref(), 2), true);
  assert.equal(receiver.snapshot.state, "draining");
  assert.equal(queue.snapshot.underrunCount, 1);
  await finish();
  assert.equal(receiver.snapshot.state, "completed");
  assert.equal(receiver.snapshot.completedCount, 2);
  assert.equal(receiver.snapshot.heldBytes, 0);
}));

test("blocked output keeps the turn and buffers until an explicit retry", () => scenario(async ({ receiver, queue, control, play, start, finish }) => {
  control.resumeError = new DOMException("blocked", "NotAllowedError");
  receiver.receive(phrase(0)); await play();
  assert.equal(queue.snapshot.state, "blocked");
  receiver.receive(phrase(1)); receiver.finish(ref(), 2);
  assert.equal(receiver.snapshot.state, "draining");
  assert.equal(receiver.snapshot.timings[0].startedAt, null);
  control.now = 1200; control.resumeError = null;
  queue.retry(); await start();
  assert.equal(receiver.snapshot.timings[0].startedAt, 1230);
  await finish(); await finish();
  assert.equal(receiver.snapshot.state, "completed");
  assert.equal(receiver.snapshot.heldBytes, 0);
}));

test("incoming audio cannot activate a turn and duplicate or skipped indices do not advance it", () => scenario(async ({ receiver, play, finish }) => {
  for (const wrong of [ref("old"), ref("turn-1", 2), ref("turn-1", 1, "old-session")]) {
    assert.deepEqual(receiver.receive(phrase(0, wrong)), { accepted: false, reason: "stale_turn" });
  }
  assert.equal(receiver.receive(phrase(1)).reason, "out_of_order");
  assert.equal(receiver.receive(phrase(0)).accepted, true);
  assert.equal(receiver.receive(phrase(0)).reason, "duplicate");
  await play(); await finish();
  assert.equal(receiver.receive(phrase(0)).reason, "duplicate");
  assert.equal(receiver.snapshot.receivedCount, 1);
}));

test("cancellation stops current and already-scheduled future audio and rejects late WAV and EOF", () => scenario(async ({ receiver, queue, contexts, play, start, finish }) => {
  receiver.receive(phrase(0)); receiver.receive(phrase(1)); await play(); await start();
  const sources = contexts[0].sources;
  const lateEnd = sources[0].onended;
  assert.equal(receiver.cancel(ref()), true);
  assert.ok(sources.every(source => source.stopped));
  assert.deepEqual(queue.snapshot.pending, []);
  assert.equal(receiver.snapshot.heldBytes, 0);
  assert.equal(receiver.receive(phrase(2)).reason, "closed_turn");
  assert.equal(receiver.finish(ref(), 2), false);
  assert.equal(receiver.activate(ref()), false);
  lateEnd(); await finish();
  assert.equal(receiver.snapshot.state, "cancelled");
  assert.equal(receiver.snapshot.completedCount, 0);
}));

test("late cancellation and audio from an old turn cannot stop its replacement", () => scenario(async ({ receiver, queue, contexts, play, start, finish }) => {
  receiver.receive(phrase(0)); await play(); await start();
  const oldSource = contexts[0].sources[0];
  const next = ref("turn-2"); receiver.activate(next);
  receiver.receive(phrase(0, next)); await play(); await start();
  assert.equal(oldSource.stopped, true);
  assert.equal(receiver.cancel(ref()), false);
  assert.equal(receiver.receive(phrase(1)).reason, "stale_turn");
  assert.equal(queue.snapshot.state, "playing");
  receiver.finish(next, 1); await finish();
  assert.equal(receiver.snapshot.state, "completed");
}));

test("A to B to A context changes invalidate reservations even before a new turn", () => scenario(async ({ receiver, queue, contexts, play }) => {
  receiver.receive(phrase(0)); await play();
  receiver.setContext(2);
  assert.equal(receiver.snapshot.state, "cancelled");
  assert.ok(contexts[0].sources.every(source => source.stopped));
  assert.equal(receiver.receive(phrase(1)).reason, "stale_turn");
  receiver.activate(ref("turn-2", 2)); receiver.setContext(3);
  receiver.activate(ref("turn-3", 3)); receiver.receive(phrase(0, ref("turn-3", 3))); await play();
  assert.equal(receiver.activate(ref()), false);
  assert.equal(receiver.cancel(ref()), false);
  assert.equal(receiver.snapshot.ref.artworkContextVersion, 3);
  assert.equal(queue.snapshot.current.label, "0.wav");
}));

test("speech_start clears every reservation before notifying Core and measures synchronous cancellation", async () => {
  let env;
  let notice;
  await scenario(async context => {
    env = context;
    const { receiver, queue, contexts, control, play, start } = context;
    receiver.receive(phrase(0)); receiver.receive(phrase(1)); await play(); await start();
    control.stopCost = 3;
    const result = receiver.speechStart("utterance-1");
    assert.equal(result.clientUtteranceId, "utterance-1");
    assert.equal(receiver.snapshot.state, "cancelled");
    assert.equal(receiver.snapshot.stopHandlingMs, contexts[0].sources.length * 3);
    assert.equal(receiver.receive(phrase(2)).reason, "closed_turn");
    assert.equal(queue.snapshot.current, null);
    assert.equal(notice.interruptedTurn.turnId, "turn-1");
  }, { onSpeechStart(value) {
    assert.ok(env.contexts[0].sources.every(source => source.stopped));
    assert.deepEqual(env.queue.snapshot.pending, []); notice = value;
  } });
});

test("timings use audio-clock starts and ends, including a zero gap between pre-scheduled chunks", () => scenario(async ({ receiver, control, play, start, finish }) => {
  control.now = 10; receiver.receive(phrase(0));
  control.now = 20; receiver.receive(phrase(1));
  control.now = 40; await play();
  assert.equal(receiver.snapshot.timings[0].startedAt, null);
  await start(); receiver.finish(ref(), 2); await finish(); await finish();
  const [first, second] = receiver.snapshot.timings;
  assert.ok(Math.abs(first.receivedToStartMs - 60) < 0.001);
  assert.ok(Math.abs(first.playRequestToStartMs - 30) < 0.001);
  assert.equal(first.gapMs, null);
  assert.ok(Math.abs(second.receivedToStartMs - 1050) < 0.001);
  assert.ok(Math.abs(second.playRequestToStartMs - 1030) < 0.001);
  assert.ok(Math.abs(second.gapMs) < 0.001);
  assert.equal(receiver.snapshot.state, "completed");
}));

test("empty, wrong-format, oversized and invalid-index audio cannot consume a sequence number", () => scenario(async ({ receiver }) => {
  class OversizedBlob extends Blob { get size() { return RECEIVER_LIMITS.maxPhraseBytes + 1; } }
  for (const audio of [new Blob(), new Blob(["pcm"], { type: "audio/l16" }), new OversizedBlob(["large"], { type: "audio/wav" })]) {
    assert.equal(receiver.receive(phrase(0, ref(), audio)).reason, "invalid_audio");
  }
  assert.equal(receiver.receive(phrase(-1)).reason, "out_of_order");
  assert.equal(receiver.receive(phrase(0)).accepted, true);
}));

test("held audio has item and byte limits which are released only after playback", () => scenario(async ({ receiver, play, finish }) => {
  for (let index = 0; index < RECEIVER_LIMITS.maxItems; index++) assert.equal(receiver.receive(phrase(index)).accepted, true);
  assert.equal(receiver.receive(phrase(RECEIVER_LIMITS.maxItems)).reason, "capacity");
  await play(); await finish();
  assert.equal(receiver.receive(phrase(RECEIVER_LIMITS.maxItems)).accepted, true);
  receiver.activate(ref("turn-2"));
  class LargeBlob extends Blob { get size() { return 10 * 1024 * 1024; } }
  for (let index = 0; index < 3; index++) assert.equal(receiver.receive(phrase(index, ref("turn-2"), new LargeBlob(["large"], { type: "audio/wav" }))).accepted, true);
  assert.equal(receiver.receive(phrase(3, ref("turn-2"), new LargeBlob(["large"], { type: "audio/wav" }))).reason, "capacity");
}));

test("decode failure closes the receiving turn and an explicit new turn can recover", () => scenario(async ({ receiver, control, play, start }) => {
  control.decodeError = new Error("bad WAV");
  receiver.receive(phrase(0)); receiver.receive(phrase(1)); await play();
  assert.equal(receiver.snapshot.state, "error");
  assert.equal(receiver.snapshot.heldBytes, 0);
  assert.equal(receiver.receive(phrase(2)).reason, "closed_turn");
  control.decodeError = null;
  receiver.activate(ref("turn-2")); receiver.receive(phrase(0, ref("turn-2"))); await play(); await start();
  assert.equal(receiver.snapshot.state, "receiving");
}));

test("completed timing history is bounded without forgetting duplicate sequence numbers", () => scenario(async ({ receiver, play, finish }) => {
  for (let index = 0; index < 60; index++) { receiver.receive(phrase(index)); await play(); await finish(); }
  assert.equal(receiver.snapshot.timings.length, RECEIVER_LIMITS.historySize);
  assert.equal(receiver.snapshot.timings[0].index, 10);
  assert.equal(receiver.receive(phrase(0)).reason, "duplicate");
  receiver.finish(ref(), 60);
  assert.equal(receiver.snapshot.state, "completed");
}));

test("caller mutation and snapshots cannot alter current turn identity or timing", () => scenario(async ({ receiver, play, start }) => {
  const supplied = ref("turn-2"); receiver.activate(supplied); supplied.turnId = "changed";
  receiver.receive(phrase(0, ref("turn-2")));
  const snapshot = receiver.snapshot; snapshot.ref.turnId = "changed-again"; snapshot.timings[0].receivedAt = -100;
  await play(); await start();
  assert.equal(receiver.snapshot.ref.turnId, "turn-2");
  assert.equal(receiver.snapshot.timings[0].receivedAt, 0);
}));

test("empty output completes and disposal rejects late data and audio events", () => scenario(async ({ receiver, contexts, changes, play }) => {
  receiver.finish(ref(), 0); assert.equal(receiver.snapshot.state, "completed");
  receiver.activate(ref("turn-2")); receiver.receive(phrase(0, ref("turn-2"))); await play();
  const lateEnd = contexts[0].sources[0].onended;
  receiver.dispose(); const count = changes.length;
  lateEnd(); receiver.receive(phrase(1, ref("turn-2")));
  assert.equal(changes.length, count);
  assert.ok(contexts[0].sources.every(source => source.stopped));
  assert.throws(() => receiver.connect("another"));
}));

for (const kind of ["replace", "context"]) {
  test(`speech_start before Mock ${kind} transition cannot restart cancelled playback`, () => scenario(async ({ receiver, queue, start }) => {
    const messages = [];
    const source = runMockScenario(receiver, kind, createMockClips(), new AbortController().signal, message => messages.push(message));
    await start(); receiver.speechStart("interrupt"); await source;
    assert.equal(receiver.snapshot.state, "cancelled");
    assert.equal(receiver.snapshot.ref.turnId, "mock-turn-1");
    assert.equal(queue.snapshot.current, null);
    assert.deepEqual(queue.snapshot.pending, []);
    assert.ok(messages.some(message => message.includes("폐기 · closed_turn")));
  }));
}

test("speech_start after Mock switches to B prevents the scheduled return to A", () => scenario(async ({ receiver, queue, start }) => {
  const switched = Promise.withResolvers();
  const source = runMockScenario(receiver, "context", createMockClips(), new AbortController().signal,
    message => { if (message === "mock-turn-2 · 구절 0 수신") switched.resolve(); });
  await switched.promise; await start(); receiver.speechStart("interrupt-at-B"); await source;
  assert.equal(receiver.snapshot.state, "cancelled");
  assert.equal(receiver.snapshot.ref.turnId, "mock-turn-2");
  assert.equal(receiver.snapshot.ref.artworkContextVersion, 2);
  assert.deepEqual(queue.snapshot.pending, []);
}));
