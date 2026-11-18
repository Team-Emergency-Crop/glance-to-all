import assert from "node:assert/strict";
import { test } from "node:test";
import { DEFAULT_PICKER_OPTIONS, FramePicker } from "../src/capture/frame-picker.ts";

// 창·결과 동작 테스트는 최소 점수 거르기와 무관하도록 minScore 0을 씁니다.
function picker(options = {}) {
  const released = [];
  const produced = [];
  const instance = new FramePicker({ minScore: 0, ...options }, (payload) => released.push(payload));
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
  assert.deepEqual(picked, { payload: "b", score: 30, capturedAt: 100, windowStartedAt: 0, considered: 3, resumed: false });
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

  p.reset();
  p.start(21000); // 초기화 뒤에는 처음부터
  assert.equal(p.stopped, false);
  assert.equal(p.windowMs, 300);
});

test("long windows only pick from their last recentMs, so the sent frame is never older than that", () => {
  const { picker: p, offer } = picker({ firstWindowMs: 3000 });
  p.start(0);
  assert.equal(p.accepting(1999), false);
  assert.equal(offer(100, "early-best", 99), false); // 창 초반 프레임은 점수가 높아도 고르지 않음
  assert.equal(p.accepting(2000), true);
  offer(2500, "late", 5);
  const picked = p.take(3000);
  assert.equal(picked.payload, "late");
  assert.equal(picked.considered, 1); // 고를 수 없는 시점의 프레임은 세지 않음
  assert.ok(3000 - picked.capturedAt <= 1000);
});

test("frames under minScore are counted but never picked (covered or dark camera)", () => {
  const { picker: p, produced, offer } = picker({ minScore: 50 });
  p.start(0);
  assert.equal(offer(100, "dark", 12), false);
  assert.equal(p.take(300), null); // 고를 프레임이 없으면 보내지 않고 다음 창으로
  assert.equal(p.windowMs, 1000);
  assert.equal(offer(400, "ok", 900), true);
  assert.equal(p.take(1300).payload, "ok");
  assert.deepEqual(produced, ["ok"]);
  assert.equal(DEFAULT_PICKER_OPTIONS.minScore, 20);
});

test("re-aiming within resumeWithinMs continues the previous aim; later or after reset starts over", () => {
  const { picker: p, offer } = picker();
  p.start(0);
  offer(100, "a", 1);
  p.take(300);
  p.observe("RECOGNIZED", "art_1");
  offer(400, "b", 1);
  p.take(1300);
  p.observe("RECOGNIZED", "art_1"); // 확인 완료 → 다음은 3초 창
  p.stop(1500);

  p.start(3000); // 1.5초 만에 다시 조준 → 이어감: 첫 300ms 창 없이 확인된 3초 창
  assert.equal(p.windowMs, 3000);
  offer(5500, "c", 1);
  assert.equal(p.take(6000).resumed, true);
  p.observe("NO_ARTWORK", null);
  p.observe("NO_ARTWORK", null);
  assert.equal(p.stopped, true);
  p.stop(6100);

  p.start(7000); // 이어가도 전송 중지는 풀어 새 대상을 놓치지 않음
  assert.equal(p.stopped, false);
  assert.equal(p.windowMs, 1000);
  p.stop(7100);

  p.start(9200); // 2.1초 뒤 → 새로 시작
  assert.equal(p.windowMs, 300);
  offer(9300, "d", 1);
  assert.equal(p.take(9500).resumed, false);
});

test("invalid options and empty windows", () => {
  const { picker: p, released, offer } = picker({ firstWindowMs: 100, windowMs: 500 });
  assert.equal(p.active, false);
  assert.equal(offer(0, "early", 5), false);
  p.start(0);
  assert.equal(p.take(100), null);
  assert.equal(p.windowMs, 500);
  assert.equal(offer(150, "nan", Number.NaN), false);
  offer(200, "x", 1);
  p.stop(250);
  assert.deepEqual(released, ["x"]);
  assert.equal(p.active, false);
  assert.throws(() => new FramePicker({ windowMs: 0 }), /창 길이/);
  assert.throws(() => new FramePicker({ minScore: -1 }), /최소 점수/);
});
