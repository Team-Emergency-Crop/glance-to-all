// 웹 실험실(TypeScript)의 계산 결과를 Python 테스트 벡터로 저장합니다. 저장소 루트에서 실행:
//   node --experimental-strip-types apps/vision/tests/data/generate_vectors.mjs > apps/vision/tests/data/web_parity_vectors.json
// 웹 쪽 정의(frame-metrics.ts, motion.ts)를 바꾸면 이 파일을 다시 생성하고 Python 테스트를 맞춥니다.
import { computeFrameMetrics } from "../../../web/src/capture/frame-metrics.ts";
import { MotionGate } from "../../../web/src/capture/motion.ts";

function lcg(seed) {
  let state = seed >>> 0;
  return () => {
    state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
    return state / 2 ** 32;
  };
}

function makeFrame(width, height, seed, saturateBlock) {
  const random = lcg(seed);
  const rgba = new Uint8ClampedArray(width * height * 4);
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const offset = (y * width + x) * 4;
      const gradient = (x / width) * 120;
      for (let channel = 0; channel < 3; channel++) rgba[offset + channel] = Math.floor(gradient + random() * 100);
      rgba[offset + 3] = 255;
      if (saturateBlock && x < width / 3 && y < height / 3) {
        rgba[offset] = rgba[offset + 1] = rgba[offset + 2] = 255;
      }
    }
  }
  return { data: rgba, width, height };
}

const frames = [
  { name: "noise_gradient", frame: makeFrame(16, 12, 1, false) },
  { name: "with_saturated_block", frame: makeFrame(24, 18, 7, true) },
].map(({ name, frame }) => ({
  name,
  width: frame.width,
  height: frame.height,
  rgba: Array.from(frame.data),
  expected: computeFrameMetrics(frame),
}));

const gate = new MotionGate({ thresholdRadPerSec: 0.05, stillHoldMs: 300, windowMs: 200 });
const sequence = [];
const random = lcg(3);
let t = 1000;
for (let i = 0; i < 80; i++) {
  // 0~39: 거의 정지, 40~59: 크게 움직임, 60~79: 다시 정지, 중간에 1.5초 공백 포함
  if (i === 70) t += 1500;
  const magnitude = i >= 40 && i < 60 ? 0.2 + random() * 0.3 : random() * 0.04;
  t += 10;
  const state = gate.push(t, magnitude);
  sequence.push({ t, magnitude, state, rms: gate.rms });
}

console.log(JSON.stringify({ frames, motion: { options: { threshold: 0.05, still_hold_ms: 300, window_ms: 200 }, sequence } }));
