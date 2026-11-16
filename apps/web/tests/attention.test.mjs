import assert from "node:assert/strict";
import { test } from "node:test";
import { AttentionGate, DEFAULT_ATTENTION_OPTIONS } from "../src/capture/attention.ts";

// 판정 동작 테스트는 기본값 조정과 무관하도록 1차 값(2026-11-16 이전)을 명시해 씁니다.
const OPTS = { walkEnterStd: 1.2, walkExitStd: 0.5, aimWindowMs: 700, aimEnterDeg: 5, aimExitDeg: 8 };

const DEG = Math.PI / 180;
const still = { x: 0.1, y: 9.7, z: 1.2 };

/** fromMs부터 toMs까지 20ms 간격으로 샘플을 넣습니다. make(t)는 샘플을 만듭니다. */
function feed(gate, fromMs, toMs, make) {
  let last;
  for (let t = fromMs; t <= toMs; t += 20) last = gate.push(t, make(t));
  return last;
}
const hold = (rotation = { beta: 0, gamma: 0 }, accel = still) => () => ({ accel, rotation });
/** 걸음처럼 2Hz로 ±3 m/s² 흔들리는 가속도입니다. */
const walking = (t) => ({ accel: { x: 0, y: 9.7 + 3 * Math.sin((t / 1000) * 2 * Math.PI * 2), z: 0 }, rotation: { beta: 0, gamma: 0 } });

test("holding a direction enters AIMING after the window and aimingMs counts from window start", () => {
  const gate = new AttentionGate(OPTS);
  assert.equal(gate.state, "SCANNING");
  assert.equal(feed(gate, 0, 680, hold()).state, "SCANNING"); // 창(700ms)이 아직 차지 않음
  const snap = feed(gate, 700, 700, hold());
  assert.equal(snap.state, "AIMING");
  assert.ok(Math.abs(snap.aimDeg) < 0.01);
  assert.ok(snap.aimingMs >= 690 && snap.aimingMs <= 710);
});

test("hand tremor cancels out in the net angle but a slow turn does not", () => {
  const tremor = new AttentionGate(OPTS);
  // ±20°/s로 100ms마다 방향을 바꾸는 떨림: 경로 길이는 크지만 순 이동은 작습니다.
  const snap = feed(tremor, 0, 1000, (t) => ({ accel: still, rotation: { beta: (Math.floor(t / 100) % 2 ? 20 : -20) * DEG, gamma: 0 } }));
  assert.equal(snap.state, "AIMING");
  assert.ok(snap.aimDeg < 3, `떨림 순 각도 ${snap.aimDeg}`);

  const turning = new AttentionGate(OPTS);
  // 10°/s로 한쪽으로 계속 돌면 0.7초에 7° → 진입 기준 5°를 넘습니다.
  const turn = feed(turning, 0, 1000, hold({ beta: 10 * DEG, gamma: 0 }));
  assert.equal(turn.state, "SCANNING");
  assert.ok(turn.aimDeg > 6 && turn.aimDeg < 8, `회전 순 각도 ${turn.aimDeg}`);
});

test("AIMING exits only past the exit angle (hysteresis) and returns to SCANNING", () => {
  const gate = new AttentionGate(OPTS);
  feed(gate, 0, 1000, hold());
  assert.equal(gate.state, "AIMING");
  // 6°/s: 0.7초에 4.2° → 진입 기준은 넘지 않아도 해제 기준(8°) 아래라 유지됩니다.
  assert.equal(feed(gate, 1020, 2000, hold({ beta: 0, gamma: 6 * DEG })).state, "AIMING");
  // 15°/s: 0.7초에 10.5° → 해제
  const snap = feed(gate, 2020, 3000, hold({ beta: 0, gamma: 15 * DEG }));
  assert.equal(snap.state, "SCANNING");
  assert.equal(snap.aimingMs, null);
});

test("walking is detected from acceleration variance with enter/exit hold times", () => {
  const gate = new AttentionGate(OPTS);
  let snap = feed(gate, 0, 2000, walking);
  assert.equal(snap.state, "AIMING"); // 걷지만 방향은 유지 → 긴 창(1.2초)을 채워 조준
  assert.ok(snap.walkStd > OPTS.walkEnterStd, `걸음 표준편차 ${snap.walkStd}`);
  // 걷는 중 방향을 돌리면 WALKING으로 빠집니다.
  snap = feed(gate, 2020, 3500, (t) => ({ ...walking(t), rotation: { beta: 20 * DEG, gamma: 0 } }));
  assert.equal(snap.state, "WALKING");
  // 멈추면 1초 창에서 걸음 샘플이 빠진 뒤(≈0.5초) 해제 유지 0.4초가 지나야 걷기가 풀립니다.
  snap = feed(gate, 3520, 4300, hold({ beta: 20 * DEG, gamma: 0 }));
  assert.equal(snap.state, "WALKING");
  snap = feed(gate, 4320, 5000, hold({ beta: 20 * DEG, gamma: 0 }));
  assert.equal(snap.state, "SCANNING");
  // 방향을 유지하면 서 있을 때의 창(0.7초)으로 조준합니다.
  snap = feed(gate, 5020, 5800, hold());
  assert.equal(snap.state, "AIMING");
});

test("missing sensors, time gaps and bad options", () => {
  const gate = new AttentionGate(OPTS);
  feed(gate, 0, 1000, () => ({ accel: null, rotation: { beta: 0, gamma: 0 } }));
  assert.equal(gate.state, "AIMING"); // 가속도 없이도 조준은 판정됩니다.
  assert.equal(gate.snapshot().walkStd, 0);
  // 1초 넘게 샘플이 끊기면 처음부터 다시 판정합니다.
  assert.equal(gate.push(2500, { accel: still, rotation: { beta: 0, gamma: 0 } }).state, "SCANNING");
  // 과거·중복 샘플은 무시합니다.
  assert.equal(gate.push(2400, { accel: still, rotation: { beta: 1, gamma: 1 } }).state, "SCANNING");
  assert.throws(() => new AttentionGate({ aimEnterDeg: 5, aimExitDeg: 3 }), /해제 각도/);
  assert.throws(() => new AttentionGate({ walkEnterStd: 0.2, walkExitStd: 0.4 }), /진입 기준/);
  assert.throws(() => gate.push(Number.NaN, { accel: null, rotation: null }), /시각/);
});

test("defaults are the values tuned from the 2026-11-16 phone measurement", () => {
  const { walkEnterStd, walkExitStd, aimWindowMs, aimEnterDeg, aimExitDeg } = DEFAULT_ATTENTION_OPTIONS;
  assert.deepEqual({ walkEnterStd, walkExitStd, aimWindowMs, aimEnterDeg, aimExitDeg },
    { walkEnterStd: 0.7, walkExitStd: 0.4, aimWindowMs: 1000, aimEnterDeg: 3, aimExitDeg: 6 });
  // 기본값에서도 가만히 보면 조준 창(1.0초)이 찬 뒤 AIMING입니다.
  const gate = new AttentionGate();
  assert.equal(feed(gate, 0, 980, hold()).state, "SCANNING");
  assert.equal(feed(gate, 1000, 1000, hold()).state, "AIMING");
});
