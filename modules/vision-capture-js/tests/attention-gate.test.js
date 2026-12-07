import assert from "node:assert/strict";
import { test } from "node:test";
import { createAttentionGate, DEFAULT_ATTENTION_OPTIONS, glassesRotation } from "../attention-gate.js";

// Same cases as apps/web/tests/attention.test.mjs so the port keeps the Web behaviour.
const OPTS = { walkEnterStd: 1.2, walkExitStd: 0.5, aimWindowMs: 700, aimEnterDeg: 5, aimExitDeg: 8 };
const DEG = Math.PI / 180;
const still = { x: 0.1, y: 9.7, z: 1.2 };

function feed(gate, fromMs, toMs, make) {
  let last;
  for (let t = fromMs; t <= toMs; t += 20) last = gate.push(t, make(t));
  return last;
}
const hold = (rotation = { beta: 0, gamma: 0 }, accel = still) => () => ({ accel, rotation });
const walking = t => ({ accel: { x: 0, y: 9.7 + 3 * Math.sin((t / 1000) * 2 * Math.PI * 2), z: 0 }, rotation: { beta: 0, gamma: 0 } });

test("holding a direction enters AIMING after the window and aimingMs counts from window start", () => {
  const gate = createAttentionGate(OPTS);
  assert.equal(gate.state, "SCANNING");
  assert.equal(feed(gate, 0, 680, hold()).state, "SCANNING");
  const snap = feed(gate, 700, 700, hold());
  assert.equal(snap.state, "AIMING");
  assert.ok(snap.aimingMs >= 690 && snap.aimingMs <= 710);
});

test("tremor cancels out in the net angle but a slow turn does not", () => {
  const tremor = createAttentionGate(OPTS);
  const snap = feed(tremor, 0, 1000, t => ({ accel: still, rotation: { beta: (Math.floor(t / 100) % 2 ? 20 : -20) * DEG, gamma: 0 } }));
  assert.equal(snap.state, "AIMING");
  assert.ok(snap.aimDeg < 3);
  const turn = feed(createAttentionGate(OPTS), 0, 1000, hold({ beta: 10 * DEG, gamma: 0 }));
  assert.equal(turn.state, "SCANNING");
  assert.ok(turn.aimDeg > 6 && turn.aimDeg < 8);
});

test("AIMING exits only past the exit angle", () => {
  const gate = createAttentionGate(OPTS);
  feed(gate, 0, 1000, hold());
  assert.equal(feed(gate, 1020, 2000, hold({ beta: 0, gamma: 6 * DEG })).state, "AIMING");
  const snap = feed(gate, 2020, 3000, hold({ beta: 0, gamma: 15 * DEG }));
  assert.equal(snap.state, "SCANNING");
  assert.equal(snap.aimingMs, null);
});

test("walking is detected with enter/exit hold times and does not end an aim by itself", () => {
  const gate = createAttentionGate(OPTS);
  let snap = feed(gate, 0, 2000, walking);
  assert.equal(snap.state, "AIMING");
  assert.ok(snap.walkStd > OPTS.walkEnterStd);
  snap = feed(gate, 2020, 3500, t => ({ ...walking(t), rotation: { beta: 20 * DEG, gamma: 0 } }));
  assert.equal(snap.state, "WALKING");
  assert.equal(feed(gate, 3520, 4300, hold({ beta: 20 * DEG, gamma: 0 })).state, "WALKING");
  assert.equal(feed(gate, 4320, 5000, hold({ beta: 20 * DEG, gamma: 0 })).state, "SCANNING");
  assert.equal(feed(gate, 5020, 5800, hold()).state, "AIMING");
});

test("missing sensors, gaps, stale samples and bad options", () => {
  const gate = createAttentionGate(OPTS);
  feed(gate, 0, 1000, () => ({ accel: null, rotation: { beta: 0, gamma: 0 } }));
  assert.equal(gate.state, "AIMING");
  assert.equal(gate.snapshot().walkStd, 0);
  assert.equal(gate.push(2500, { accel: still, rotation: { beta: 0, gamma: 0 } }).state, "SCANNING");
  assert.equal(gate.push(2400, { accel: still, rotation: { beta: 1, gamma: 1 } }).state, "SCANNING");
  assert.throws(() => createAttentionGate({ aimEnterDeg: 5, aimExitDeg: 3 }), /aimExitDeg/);
  assert.throws(() => createAttentionGate({ walkEnterStd: 0.2, walkExitStd: 0.4 }), /walkEnterStd/);
  assert.throws(() => gate.push(Number.NaN, { accel: null, rotation: null }), /not finite/);
});

test("defaults match Web and the glasses axes drop the optical axis", () => {
  assert.equal(DEFAULT_ATTENTION_OPTIONS.aimEnterDeg, 3);
  assert.equal(DEFAULT_ATTENTION_OPTIONS.aimExitDeg, 6);
  assert.equal(DEFAULT_ATTENTION_OPTIONS.aimWindowMs, 1000);
  assert.deepEqual(glassesRotation({ x: 0.1, y: -0.2, z: 5 }), { beta: 0.1, gamma: -0.2 });
  assert.equal(glassesRotation({ x: Number.NaN, y: 0, z: 0 }), null);
  assert.equal(glassesRotation(null), null);
  // Head roll (z) alone must not break an aim.
  const gate = createAttentionGate();
  let snap;
  for (let t = 0; t <= 1200; t += 10) snap = gate.push(t, { accel: still, rotation: glassesRotation({ x: 0, y: 0, z: 1 }) });
  assert.equal(snap.state, "AIMING");
});
