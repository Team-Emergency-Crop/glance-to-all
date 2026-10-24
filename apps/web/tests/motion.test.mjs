import assert from "node:assert/strict";
import { test } from "node:test";
import { DEG_TO_RAD, MotionGate, rotationMagnitude } from "../src/capture/motion.ts";

// 10ms 간격으로 같은 크기의 샘플을 넣고 마지막 상태를 돌려줍니다.
function feed(gate, fromMs, toMs, magnitude) {
  let state = gate.state;
  for (let time = fromMs; time <= toMs; time += 10) state = gate.push(time, magnitude);
  return state;
}

test("rotation magnitude combines the three axes and rejects missing or invalid values", () => {
  assert.equal(rotationMagnitude(3, 4, 0), 5);
  assert.equal(rotationMagnitude(null, 0, 0), null);
  assert.equal(rotationMagnitude(0, NaN, 0), null);
  assert.equal(rotationMagnitude(0, 0, Infinity), null);
  assert.ok(Math.abs(90 * DEG_TO_RAD - Math.PI / 2) < 1e-12);
});

test("gate starts as MOVING and becomes STILL only after the hold time", () => {
  const gate = new MotionGate();
  assert.equal(gate.state, "MOVING");
  assert.equal(feed(gate, 0, 290, 0), "MOVING");
  assert.equal(gate.push(300, 0), "STILL");
});

test("a spike returns to MOVING immediately and needs the full hold time again", () => {
  const gate = new MotionGate();
  assert.equal(feed(gate, 0, 400, 0), "STILL");
  assert.equal(gate.push(410, 1), "MOVING");
  // 스파이크가 200ms 창을 벗어난 뒤부터 정지 유지 시간을 다시 센다.
  assert.equal(feed(gate, 420, 600, 0), "MOVING");
  assert.equal(feed(gate, 610, 900, 0), "MOVING");
  assert.equal(feed(gate, 910, 920, 0), "STILL");
});

test("threshold boundary: exactly the threshold is still, slightly above is moving", () => {
  const still = new MotionGate({ thresholdRadPerSec: 0.05 });
  assert.equal(feed(still, 0, 400, 0.05), "STILL");
  const moving = new MotionGate({ thresholdRadPerSec: 0.05 });
  assert.equal(feed(moving, 0, 400, 0.051), "MOVING");
});

test("out-of-order samples are ignored and invalid samples are rejected", () => {
  const gate = new MotionGate();
  feed(gate, 0, 400, 0);
  assert.equal(gate.push(200, 5), "STILL");
  assert.equal(gate.push(400, 5), "STILL");
  assert.throws(() => gate.push(500, -1), /유효/);
  assert.throws(() => gate.push(500, NaN), /유효/);
  assert.throws(() => gate.push(Infinity, 0), /유효/);
});

test("a long sensor gap discards earlier state", () => {
  const gate = new MotionGate();
  assert.equal(feed(gate, 0, 400, 0), "STILL");
  assert.equal(gate.push(5000, 0), "MOVING");
});

test("thresholds can be reconfigured and invalid options are rejected", () => {
  const gate = new MotionGate();
  feed(gate, 0, 400, 0.1);
  assert.equal(gate.state, "MOVING");
  gate.configure({ thresholdRadPerSec: 0.2 });
  assert.equal(feed(gate, 410, 800, 0.1), "STILL");
  assert.throws(() => gate.configure({ thresholdRadPerSec: 0 }), /임계값/);
  assert.throws(() => new MotionGate({ windowMs: 0 }), /구간/);
  assert.throws(() => new MotionGate({ stillHoldMs: -1 }), /유지/);
});

test("rms reflects only the recent window", () => {
  const gate = new MotionGate({ windowMs: 100 });
  feed(gate, 0, 100, 1);
  assert.ok(Math.abs(gate.rms - 1) < 1e-12);
  feed(gate, 110, 300, 0);
  assert.equal(gate.rms, 0);
});
