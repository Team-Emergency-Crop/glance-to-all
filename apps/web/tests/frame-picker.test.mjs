import assert from "node:assert/strict";
import { test } from "node:test";
import { FramePicker } from "../src/capture/frame-picker.ts";

function picker(options = {}) {
  const released = [];
  const produced = [];
  const instance = new FramePicker(options, (payload) => released.push(payload));
  const offer = (now, name, score) => instance.offer(now, score, () => {
    produced.push(name);
    return name;
  });
  return { picker: instance, released, produced, offer };
}

test("keeps only the best-scored frame of a window; produces a payload only when it beats the best", () => {
  const { picker: p, released, produced, offer } = picker();
  p.start(0);
  assert.equal(offer(50, "a", 10), true);
  assert.equal(offer(100, "b", 30), true);
  assert.equal(offer(150, "c", 20), false);
  assert.deepEqual(produced, ["a", "b"]); // c는 복사하지 않음
  assert.deepEqual(released, ["a"]);
  assert.equal(p.bestScore, 30);
  assert.equal(p.take(299), null); // 첫 창 300ms가 아직 차지 않음
  const picked = p.take(300);
  assert.deepEqual(picked, { payload: "b", score: 30, capturedAt: 100, windowStartedAt: 0, considered: 3 });
  assert.equal(p.windowMs, 1000); // 다음 창은 기본 길이
  assert.equal(p.bestScore, -Infinity);
});

test("window lengths follow outcomes: confirmed artwork slows down, another artwork resets, NO_ARTWORK stops", () => {
  const { picker: p, released, offer } = picker();
  p.start(0);
  offer(10, "f1", 1);
  p.take(300);
  p.observe("RECOGNIZED", "art_1");
  offer(400, "f2", 1);
  assert.equal(p.take(1300).payload, "f2");
  p.observe("RECOGNIZED", "art_1"); // 2회 연속 → 다음 창부터 3초
  assert.equal(p.windowMs, 1000); // 이미 열린 창은 그대로
  offer(1400, "f3", 1);
  p.take(2300);
  assert.equal(p.windowMs, 3000);
  p.observe("UNCERTAIN", null); // 연속을 끊지 않음
  offer(2400, "f4", 1);
  p.take(5300);
  assert.equal(p.windowMs, 3000);
  p.observe("RECOGNIZED", "art_2"); // 다른 작품 → 다시 1초
  p.take(8300);
  assert.equal(p.windowMs, 1000);

  p.observe("NO_ARTWORK", null);
  offer(8400, "f5", 1);
  assert.equal(p.active, true);
  p.observe("NO_ARTWORK", null);
  assert.equal(p.stopped, true);
  assert.ok(released.includes("f5")); // 멈추면 보관 프레임을 돌려줌
  assert.equal(offer(8500, "f6", 1), false);
  assert.equal(p.take(20000), null);

  p.start(21000); // 새 조준은 처음부터
  assert.equal(p.stopped, false);
  assert.equal(p.windowMs, 300);
});

test("empty windows extend without producing, stop releases, invalid scores are ignored", () => {
  const { picker: p, released, offer } = picker({ firstWindowMs: 100, windowMs: 500 });
  assert.equal(p.active, false);
  assert.equal(offer(0, "early", 5), false);
  p.start(0);
  assert.equal(p.take(100), null);
  assert.equal(p.windowMs, 500);
  assert.equal(offer(150, "nan", Number.NaN), false);
  offer(200, "x", 1);
  p.stop();
  assert.deepEqual(released, ["x"]);
  assert.equal(p.active, false);
  assert.throws(() => new FramePicker({ windowMs: 0 }), /창 길이/);
});
