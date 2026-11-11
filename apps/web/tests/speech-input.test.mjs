import assert from "node:assert/strict";
import { test } from "node:test";
import { AudioReceiver } from "../src/playback/receiver.ts";
import { SpeechInput } from "../src/playback/speech-input.ts";

const ref = { sessionId: "session", turnId: "narration", artworkContextVersion: 1 };
const segment = { audio: new Float32Array(16000), sampleRate: 16000, durationMs: 1000 };

function scenario(run, ready = true) {
  const calls = [];
  const reviews = [];
  let paused = false;
  const items = [];
  const receiver = new AudioReceiver({
    enqueue(entries) { items.push(...entries); }, play() {},
    stop() { items.length = 0; paused = false; },
    pause() { paused = true; }, resume() { paused = false; },
  }, { onChange(snapshot) { speech.observeReceiverState(snapshot); } });
  const core = {
    ready,
    speechStart() { calls.push("start"); receiver.speechStart("question"); },
    speechEnd(audio) { calls.push(audio); },
    discardSpeech() { calls.push("discard"); },
  };
  const speech = new SpeechInput(core, receiver, snapshot => reviews.push(snapshot));
  receiver.connect(ref.sessionId); receiver.activate(ref);
  receiver.receive({ ref, index: 0, label: "narration.wav", audio: new Blob(["wav"], { type: "audio/wav" }) });
  try { run({ speech, receiver, core, calls, reviews, items, paused: () => paused }); }
  finally { receiver.dispose(); }
}

test("rejecting a reviewed utterance preserves the narration and sends nothing to Core", () => scenario(({ speech, receiver, calls, items, paused }) => {
  const original = items[0];
  speech.start(true); const id = speech.snapshot.id;
  assert.equal(paused(), true);
  assert.equal(speech.snapshot.state, "recording");
  assert.equal(speech.resolve(id, true), false);
  speech.end(segment);
  assert.equal(speech.snapshot.state, "ready");
  assert.equal(speech.resolve(id, false), true);
  assert.equal(paused(), false);
  assert.equal(items[0], original);
  assert.equal(receiver.snapshot.ref.turnId, "narration");
  assert.deepEqual(calls, []);
}));

test("accepting commits speech_start before submitting the collected PCM exactly once", () => scenario(({ speech, receiver, calls, items }) => {
  speech.start(true); speech.end(segment); const id = speech.snapshot.id;
  assert.deepEqual(calls, []);
  assert.equal(speech.resolve(id, true), true);
  assert.deepEqual(calls, ["start", segment]);
  assert.equal(items.length, 0);
  assert.equal(receiver.snapshot.state, "cancelled");
  assert.equal(speech.resolve(id, true), false);
}));

for (const [name, invalidate] of [
  ["cancellation", receiver => receiver.cancel(ref)],
  ["turn replacement", receiver => receiver.activate({ ...ref, turnId: "next" })],
  ["context change", receiver => receiver.setContext(2)],
  ["disconnect", receiver => receiver.disconnect()],
  ["output failure", receiver => receiver.fail("output failed")],
]) {
  test(`a stale verdict cannot resume or commit after ${name}`, () => scenario(({ speech, receiver, calls, paused }) => {
    speech.start(true); speech.end(segment); const id = speech.snapshot.id;
    invalidate(receiver);
    assert.equal(speech.snapshot.state, "idle");
    assert.equal(speech.resolve(id, false), false);
    assert.equal(speech.resolve(id, true), false);
    assert.equal(paused(), false);
    assert.deepEqual(calls, []);
  }));
}

test("a newer utterance rejects the previous verdict, and discarded input cannot become a request", () => scenario(({ speech, calls, paused }) => {
  speech.start(true); speech.end(segment); const old = speech.snapshot.id;
  speech.start(true); const current = speech.snapshot.id;
  assert.notEqual(old, current);
  assert.equal(speech.resolve(old, false), false);
  assert.equal(paused(), true);
  speech.discard();
  assert.equal(speech.snapshot.state, "discarded");
  assert.equal(speech.resolve(current, true), false);
  assert.equal(speech.resolve(current, false), true);
  assert.deepEqual(calls, []);
}));

test("the ordinary input path retains immediate interruption", () => scenario(({ speech, calls }) => {
  speech.start(); speech.end(segment); speech.discard();
  assert.deepEqual(calls, ["start", segment, "discard"]);
}));

test("offline review cancels only the local narration when accepted", () => scenario(({ speech, calls, items }) => {
  speech.start(true); speech.end(segment);
  speech.resolve(speech.snapshot.id, true);
  assert.equal(items.length, 0);
  assert.deepEqual(calls, []);
}, false));
