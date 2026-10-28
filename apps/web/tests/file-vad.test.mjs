import assert from "node:assert/strict";
import { test } from "node:test";
import { analyzeVadSamples, decodeVadFile } from "../src/vad/file-vad.ts";
import { VAD_FRAME_SAMPLES as FRAME, VAD_SAMPLE_RATE as RATE } from "../src/vad/settings.ts";

function source(probabilities, extraSamples = 0) {
  let calls = 0;
  let released = 0;
  const audio = Float32Array.from({ length: probabilities.length * FRAME + extraSamples }, (_, index) => (index % 100) / 100);
  const model = {
    process: async () => {
      const probability = probabilities[calls++] ?? 0;
      return { isSpeech: probability, notSpeech: 1 - probability };
    },
    reset_state() {},
    release: async () => { released++; },
  };
  return { audio, model, calls: () => calls, releases: () => released };
}
const repeat = (count, value) => Array(count).fill(value);

test("returns original sample ranges including V5 padding and end wait", async () => {
  const env = source([...repeat(40, 0), ...repeat(16, 0.9), ...repeat(43, 0)]);
  const result = await analyzeVadSamples(env.audio, new AbortController().signal, undefined, async () => env.model);
  assert.equal(result.speechStarts, 1);
  assert.equal(result.segments.length, 1);
  const segment = result.segments[0];
  assert.equal(segment.startMs, 15 * FRAME * 1000 / RATE);
  assert.equal(segment.endMs, 99 * FRAME * 1000 / RATE);
  assert.equal(segment.detectedAtMs, 41 * FRAME * 1000 / RATE);
  assert.deepEqual(result.events, [{ type: "speech_start", atMs: segment.detectedAtMs }]);
  assert.equal(segment.endReason, "silence");
  assert.deepEqual(segment.audio, env.audio.slice(15 * FRAME));
  assert.equal(result.stoppedByLimit, false);
  assert.equal(env.releases(), 1);
});

test("short detections are counted as misfires without a completed clip", async () => {
  const env = source([...repeat(30, 0), ...repeat(2, 0.9), ...repeat(50, 0)]);
  const result = await analyzeVadSamples(env.audio, new AbortController().signal, undefined, async () => env.model);
  assert.equal(result.speechStarts, 1);
  assert.equal(result.misfires, 1);
  assert.deepEqual(result.events.map(event => event.type), ["speech_start", "misfire"]);
  assert.deepEqual(result.segments, []);
});

test("EOF clips are unfinished and padded final frames do not extend past the source", async () => {
  const env = source([...repeat(30, 0), ...repeat(16, 0.9)], 17);
  const result = await analyzeVadSamples(env.audio, new AbortController().signal, undefined, async () => env.model);
  assert.equal(result.segments.length, 1);
  const segment = result.segments[0];
  assert.equal(segment.endReason, "file_end");
  assert.equal(segment.endMs, env.audio.length * 1000 / RATE);
  assert.deepEqual(segment.audio, env.audio.slice(5 * FRAME));
});

test("a short detection discarded at EOF is distinguished from a natural misfire", async () => {
  const env = source(repeat(2, 0.9));
  const result = await analyzeVadSamples(env.audio, new AbortController().signal, undefined, async () => env.model);
  assert.equal(result.misfires, 1);
  assert.deepEqual(result.events.at(-1), { type: "misfire", atMs: 64, endReason: "file_end" });
  assert.deepEqual(result.segments, []);
});

test("the live 15-second guard discards the active utterance and stops further analysis", async () => {
  const env = source(repeat(800, 0.9));
  const result = await analyzeVadSamples(env.audio, new AbortController().signal, undefined, async () => env.model);
  assert.equal(result.stoppedByLimit, true);
  assert.deepEqual(result.events.map(event => event.type), ["speech_start", "max_duration"]);
  assert.equal(result.events.at(-1).atMs, result.analyzedUntilMs);
  assert.equal(result.speechStarts, 1);
  assert.deepEqual(result.segments, []);
  assert.ok(result.analyzedUntilMs < 15000);
  assert.ok(env.calls() < 800);
  assert.equal(env.releases(), 1);
});

test("canceling processing or delayed loading releases the model without returning a result", async () => {
  const env = source(repeat(100, 0));
  const controller = new AbortController();
  await assert.rejects(analyzeVadSamples(env.audio, controller.signal,
    () => controller.abort(), async () => env.model), { name: "AbortError" });
  assert.equal(env.releases(), 1);
  const loading = new AbortController();
  await assert.rejects(analyzeVadSamples(env.audio, loading.signal, undefined, async () => {
    loading.abort();
    return env.model;
  }), { name: "AbortError" });
  assert.equal(env.releases(), 2);
});

test("inference failure releases the model; invalid inputs are rejected before model loading", async () => {
  const env = source(repeat(3, 0));
  env.model.process = async () => { throw new Error("inference failed"); };
  await assert.rejects(analyzeVadSamples(env.audio, new AbortController().signal, undefined, async () => env.model), /inference failed/);
  assert.equal(env.releases(), 1);
  for (const audio of [new Float32Array(), new Float32Array([NaN]), new Float32Array(RATE * 180 + 1)]) {
    await assert.rejects(analyzeVadSamples(audio, new AbortController().signal, undefined,
      async () => assert.fail("must not load the model")), /16kHz/);
  }
  for (const file of [{ name: "empty.wav", size: 0 }, { name: "large.m4a", size: 11 * 1024 * 1024 }, { name: "wrong.txt", size: 10 }]) {
    await assert.rejects(decodeVadFile(file), /WAV 또는 M4A/);
  }
});
