import assert from "node:assert/strict";
import { test } from "node:test";
import { MicVAD } from "@ricky0123/vad-web";
import { FrameProcessor } from "@ricky0123/vad-web/dist/frame-processor.js";
import { Message } from "@ricky0123/vad-web/dist/messages.js";
import { VadSession } from "../src/vad/vad.ts";
import { VAD_FRAME_SAMPLES as FRAME, VAD_TUNING } from "../src/vad/settings.ts";

async function setup(t, minSpeechMs = VAD_TUNING.minSpeechMs) {
  const location = Object.getOwnPropertyDescriptor(globalThis, "location");
  Object.defineProperty(globalThis, "location", { configurable: true, value: { href: "http://localhost/" } });
  const env = { states: [], segments: [], errors: [], resets: [], frames: [], candidates: [], confirmed: [], misfires: [], processed: 0, releases: 0, creations: 0 };
  const model = {
    process: async (frame) => {
      env.processed++;
      return { isSpeech: frame[0], notSpeech: 1 - frame[0] };
    },
    reset_state: () => env.resets.push(env.processed),
  };
  t.mock.method(MicVAD, "new", async (options) => {
    env.creations++;
    const processor = new FrameProcessor(model.process, model.reset_state, {
      ...VAD_TUNING, ...options, submitUserSpeechOnPause: false,
    }, FRAME / 16);
    env.detector = {
      frameProcessor: processor,
      processFrame: (frame) => processor.process(frame, (event) => {
        if (event.msg === Message.FrameProcessed) options.onFrameProcessed(event.probs, event.frame);
        if (event.msg === Message.SpeechStart) options.onSpeechStart();
        if (event.msg === Message.SpeechRealStart) options.onSpeechRealStart();
        if (event.msg === Message.SpeechEnd) options.onSpeechEnd(event.audio);
        if (event.msg === Message.VADMisfire) options.onVADMisfire();
      }),
      start: async () => { processor.resume(); },
      destroy: async () => { processor.pause(() => {}); env.releases++; },
    };
    return env.detector;
  });
  env.session = new VadSession({
    onState: (state, message) => { env.states.push(state); env.onState?.(state, message); },
    onSpeechStart: () => env.candidates.push(env.processed),
    onSpeechRealStart: () => env.confirmed.push(env.processed),
    onVADMisfire: () => env.misfires.push(env.processed),
    onProbability() {}, onLog() {},
    onSpeechEnd: (segment) => env.segments.push(segment),
    onError: (message) => env.errors.push(message),
  });
  t.after(async () => {
    await env.session.dispose();
    if (location) Object.defineProperty(globalThis, "location", location);
    else delete globalThis.location;
  });
  await env.session.start({
    stream: { getAudioTracks: () => [{ readyState: "live", muted: false }] },
    audioContext: { state: "running" },
  }, VAD_TUNING.redemptionMs, minSpeechMs);
  env.frame = (probability) => {
    const frame = new Float32Array(FRAME).fill(probability);
    env.frames.push(frame);
    return env.detector.processFrame(frame);
  };
  env.feed = async (count, probability) => {
    for (let i = 0; i < count; i++) await env.frame(probability);
  };
  env.audio = () => {
    const audio = new Float32Array(env.frames.length * FRAME);
    env.frames.forEach((frame, index) => audio.set(frame, index * FRAME));
    return audio;
  };
  return env;
}

for (const minimum of [400, 200, 100]) {
  test(`minimum ${minimum}ms ${minimum === 400 ? "discards" : "accepts"} a 192ms speech candidate while discarding 64ms noise`, async t => {
    const env = await setup(t, minimum);
    await env.feed(2, 0.9);
    await env.feed(43, 0);
    assert.equal(env.confirmed.length, 0);
    assert.equal(env.segments.length, 0);
    assert.equal(env.misfires.length, 1);
    await env.feed(6, 0.9);
    await env.feed(43, 0);
    const accepted = minimum === 400 ? 0 : 1;
    assert.equal(env.confirmed.length, accepted);
    assert.equal(env.segments.length, accepted);
    assert.equal(env.misfires.length, 2 - accepted);
    assert.deepEqual(env.errors, []);
  });
}

test("the live engine resets V5 buffers and model state after repeated limits without recreation", async (t) => {
  const env = await setup(t);
  await env.feed(1000, 0.9);
  await env.feed(43, 0);
  assert.deepEqual(env.resets, [0, 444, 888]);
  assert.equal(env.creations, 1);
  assert.equal(env.releases, 0);
  assert.deepEqual(env.errors, []);
  assert.equal(env.states.at(-1), "listening");
  assert.equal(env.segments.length, 1);
  assert.equal(env.confirmed.length, 3);
  assert.deepEqual(env.segments[0].audio, env.audio().slice(888 * FRAME));
});

test("a natural end on the limit frame stays discarded and queued frames start with clean state", async (t) => {
  const env = await setup(t);
  await env.feed(401, 0.9);
  await env.feed(42, 0);
  await Promise.all([env.frame(0), env.frame(0.7), env.frame(0.7), env.frame(0.7)]);
  assert.deepEqual(env.resets, [0, 444]);
  assert.equal(env.segments.length, 0);
  await env.feed(17, 0.7);
  await env.feed(43, 0);
  assert.equal(env.processed, 507);
  assert.equal(env.segments.length, 1);
  assert.deepEqual(env.segments[0].audio, env.audio().slice(444 * FRAME));
  assert.deepEqual(env.errors, []);
});

test("short misfires never confirm and the next valid candidate confirms on its twelfth speech frame", async t => {
  const env = await setup(t);
  await env.feed(5, 0.9);
  await env.feed(43, 0);
  assert.deepEqual(env.candidates, [1]);
  assert.deepEqual(env.confirmed, []);
  assert.equal(env.misfires.length, 1);
  assert.equal(env.segments.length, 0);
  await env.feed(25, 0);
  await env.feed(11, 0.9);
  assert.deepEqual(env.confirmed, []);
  await env.feed(1, 0.9);
  assert.deepEqual(env.confirmed, [85]);
  assert.equal((env.confirmed[0] - env.candidates[1]) * FRAME / 16, 352);
  await env.feed(43, 0);
  assert.equal(env.confirmed.length, 1);
  assert.equal(env.segments.length, 1);
  // 확인 전 수집한 음성과 앞쪽 패딩도 함께 보존한다.
  assert.deepEqual(env.segments[0].audio, env.audio().slice(48 * FRAME));
});

test("stopping on a limit cancels the pending reset and releases after the frame finishes", async (t) => {
  const env = await setup(t);
  let stopped;
  env.onState = (_state, message) => {
    if (message.includes("15초 상한")) stopped = env.session.stop();
  };
  await env.feed(444, 0.9);
  await stopped;
  assert.equal(env.releases, 1);
  assert.deepEqual(env.resets, [0, 444]);
  assert.equal(env.states.at(-1), "idle");
  await env.frame(0.9);
  assert.equal(env.processed, 444);
  assert.equal(env.segments.length, 0);
  assert.deepEqual(env.errors, []);
});
