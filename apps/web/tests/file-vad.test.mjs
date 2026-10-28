import assert from "node:assert/strict";
import { test } from "node:test";
import { analyzeVadSamples, decodeVadFile } from "../src/vad/file-vad.ts";
import { VAD_FRAME_SAMPLES as FRAME, VAD_SAMPLE_RATE as RATE } from "../src/vad/settings.ts";

function source(probabilities, extraSamples = 0) {
  let calls = 0;
  let released = 0;
  const resets = [];
  const audio = Float32Array.from({ length: probabilities.length * FRAME + extraSamples }, (_, index) => (index % 100) / 100);
  const model = {
    process: async () => {
      const probability = probabilities[calls++] ?? 0;
      return { isSpeech: probability, notSpeech: 1 - probability };
    },
    reset_state() { resets.push(calls); },
    release: async () => { released++; },
  };
  return { audio, model, calls: () => calls, releases: () => released, resets };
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
  assert.equal(result.limitDiscards, 0);
  assert.deepEqual(result.discardedSegments, []);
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

test("resumes after a 15-second discard and detects a later question at 47 seconds", async () => {
  const env = source([...repeat(444, 0.9), ...repeat(1025, 0), ...repeat(16, 0.9), ...repeat(43, 0)]);
  const progress = [];
  const result = await analyzeVadSamples(env.audio, new AbortController().signal,
    fraction => progress.push(fraction), async () => env.model);
  assert.equal(result.analyzedUntilMs, env.audio.length * 1000 / RATE);
  assert.equal(result.limitDiscards, 1);
  assert.equal(result.speechStarts, 2);
  assert.equal(result.misfires, 0);
  assert.deepEqual(result.events.map(event => event.type), ["speech_start", "max_duration", "speech_start"]);
  assert.ok(env.resets.includes(444), "reset model state after discarding the first utterance");
  assert.equal(result.discardedSegments.length, 1);
  assert.deepEqual(result.discardedSegments[0], {
    startMs: 0, endMs: result.events[1].atMs, detectedAtMs: 32, endReason: "max_duration",
    audio: env.audio.slice(0, 444 * FRAME),
  });
  assert.equal(result.segments.length, 1);
  const segment = result.segments[0];
  assert.equal(segment.startMs, 1444 * FRAME * 1000 / RATE);
  assert.equal(segment.detectedAtMs, 1470 * FRAME * 1000 / RATE);
  assert.equal(segment.endMs, result.analyzedUntilMs);
  assert.equal(segment.endReason, "silence");
  assert.deepEqual(segment.audio, env.audio.slice(1444 * FRAME));
  assert.equal(env.calls(), env.audio.length / FRAME);
  assert.equal(progress.at(-1), 1);
  assert.ok(progress.every((fraction, index) => !index || fraction >= progress[index - 1]));
  assert.equal(env.releases(), 1);
});

test("a speech end on the limit frame stays discarded and cannot leak into the next clip", async () => {
  const env = source([...repeat(401, 0.9), ...repeat(43, 0), ...repeat(16, 0.9), ...repeat(43, 0)]);
  const result = await analyzeVadSamples(env.audio, new AbortController().signal, undefined, async () => env.model);
  assert.equal(result.limitDiscards, 1);
  assert.equal(result.segments.length, 1);
  assert.equal(result.discardedSegments.length, 1);
  assert.deepEqual(result.discardedSegments[0].audio, env.audio.slice(0, 444 * FRAME));
  assert.equal(result.segments[0].startMs, result.events.find(event => event.type === "max_duration").atMs);
  assert.equal(result.segments[0].endReason, "silence");
  assert.deepEqual(result.segments[0].audio, env.audio.slice(444 * FRAME));
});

test("repeated limit discards still reach EOF and only return the final unfinished remainder", async () => {
  const env = source(repeat(1000, 0.9), 17);
  const result = await analyzeVadSamples(env.audio, new AbortController().signal, undefined, async () => env.model);
  assert.equal(result.limitDiscards, 2);
  assert.equal(result.discardedSegments.length, 2);
  assert.deepEqual(result.discardedSegments[0].audio, env.audio.slice(0, 444 * FRAME));
  assert.deepEqual(result.discardedSegments[1].audio, env.audio.slice(444 * FRAME, 888 * FRAME));
  assert.equal(result.discardedSegments[0].endMs, result.discardedSegments[1].startMs);
  assert.equal(result.speechStarts, 3);
  assert.equal(result.misfires, 0);
  assert.deepEqual(result.events.map(event => event.type), ["speech_start", "max_duration", "speech_start", "max_duration", "speech_start"]);
  assert.equal(result.segments.length, 1);
  assert.equal(result.segments[0].endReason, "file_end");
  assert.equal(result.segments[0].startMs, 888 * FRAME * 1000 / RATE);
  assert.equal(result.segments[0].endMs, env.audio.length * 1000 / RATE);
  assert.deepEqual(result.segments[0].audio, env.audio.slice(888 * FRAME));
  assert.equal(result.analyzedUntilMs, env.audio.length * 1000 / RATE);
  assert.ok(env.resets.includes(444) && env.resets.includes(888));
  assert.equal(env.calls(), 1001);
  assert.equal(env.releases(), 1);
});

test("discarded audio preserves the actual V5 pre-speech padding and source samples", async () => {
  const env = source([...repeat(40, 0), ...repeat(460, 0.9), ...repeat(50, 0)]);
  const result = await analyzeVadSamples(env.audio, new AbortController().signal, undefined, async () => env.model);
  assert.equal(result.discardedSegments.length, 1);
  const discarded = result.discardedSegments[0];
  assert.equal(discarded.startMs, 15 * FRAME * 1000 / RATE);
  assert.equal(discarded.endMs, 484 * FRAME * 1000 / RATE);
  assert.equal(discarded.detectedAtMs, 41 * FRAME * 1000 / RATE);
  assert.equal(discarded.endReason, "max_duration");
  assert.deepEqual(discarded.audio, env.audio.slice(15 * FRAME, 484 * FRAME));
  assert.equal(result.segments.length, 1);
  assert.equal(result.segments[0].startMs, discarded.endMs);
});

test("a discard after a completed clip cannot copy its padding or audio into the diagnostic WAV", async () => {
  const env = source([...repeat(16, 0.9), ...repeat(43, 0), ...repeat(444, 0.9)]);
  const result = await analyzeVadSamples(env.audio, new AbortController().signal, undefined, async () => env.model);
  assert.equal(result.segments.length, 1);
  assert.equal(result.discardedSegments.length, 1);
  const discarded = result.discardedSegments[0];
  assert.equal(discarded.startMs, result.segments[0].endMs);
  assert.equal(discarded.endMs, env.audio.length * 1000 / RATE);
  assert.deepEqual(discarded.audio, env.audio.slice(59 * FRAME));
});

test("canceling after a limit discard stops continued processing and releases the model", async () => {
  const env = source(repeat(1600, 0.9));
  const controller = new AbortController();
  await assert.rejects(analyzeVadSamples(env.audio, controller.signal,
    () => { if (env.calls() > 444) controller.abort(); }, async () => env.model), { name: "AbortError" });
  assert.ok(env.calls() > 444 && env.calls() < 1600);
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
