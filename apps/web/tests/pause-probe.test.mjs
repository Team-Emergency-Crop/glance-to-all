import assert from "node:assert/strict";
import { test } from "node:test";
import { PauseProbe } from "../src/vad/pause-probe.ts";

const threshold = { positive: 0.3, negative: 0.25 };

function feed(probe, values, confirmed = true) {
  return values.map((value) => probe.frame(value, threshold, confirmed)).filter(Boolean);
}

const silence = (count) => Array(count).fill(0.05);

test("a pause reaching the frame count is a draft that is reused when speech does not resume", () => {
  const probe = new PauseProbe(16, 1);
  assert.deepEqual(feed(probe, [0.9, 0.9, ...silence(15)]), []);
  assert.deepEqual(feed(probe, [0.05, ...silence(27)]), ["draft"]);
  assert.deepEqual(probe.summary(), { points: 1, drafts: 1, wasted: 0, reused: true, sttCalls: 1 });
});

test("speech after a draft wastes it and the cap stops later drafts in the same utterance", () => {
  const probe = new PauseProbe(16, 1);
  assert.deepEqual(feed(probe, [0.9, ...silence(16), 0.8, ...silence(20)]), ["draft", "resume"]);
  assert.deepEqual(probe.summary(), { points: 2, drafts: 1, wasted: 1, reused: false, sttCalls: 2 });
});

test("a higher cap drafts again and can reuse the later draft", () => {
  const probe = new PauseProbe(16, 2);
  assert.deepEqual(feed(probe, [0.9, ...silence(16), 0.8, ...silence(16)]), ["draft", "resume", "draft"]);
  assert.deepEqual(probe.summary(), { points: 2, drafts: 2, wasted: 1, reused: true, sttCalls: 2 });
});

test("probabilities between the thresholds neither count as silence nor resume speech", () => {
  const probe = new PauseProbe(16, 1);
  assert.deepEqual(feed(probe, [0.9, ...silence(15), 0.27, 0.29]), []);
  assert.deepEqual(feed(probe, [0.05, 0.28]), ["draft"]);
  assert.equal(probe.summary().reused, true);
});

test("silence before confirmation cannot be drafted and a disabled count never drafts", () => {
  const unconfirmed = new PauseProbe(16, 1);
  assert.deepEqual(feed(unconfirmed, [0.9, ...silence(20)], false), []);
  assert.deepEqual(unconfirmed.summary(), { points: 0, drafts: 0, wasted: 0, reused: false, sttCalls: 1 });
  const disabled = new PauseProbe(0, 1);
  assert.deepEqual(feed(disabled, [0.9, ...silence(40)]), []);
  assert.equal(disabled.summary().sttCalls, 1);
});

test("reset clears the previous utterance", () => {
  const probe = new PauseProbe(16, 1);
  feed(probe, [0.9, ...silence(16), 0.9]);
  probe.reset();
  assert.deepEqual(probe.summary(), { points: 0, drafts: 0, wasted: 0, reused: false, sttCalls: 1 });
  assert.throws(() => new PauseProbe(1.5, 1));
});
