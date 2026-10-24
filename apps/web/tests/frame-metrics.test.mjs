import assert from "node:assert/strict";
import { test } from "node:test";
import { centerRoi, computeFrameMetrics } from "../src/capture/frame-metrics.ts";

function frame(width, height, valueAt) {
  const data = new Uint8ClampedArray(width * height * 4);
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const value = valueAt(x, y);
      data.set([value, value, value, 255], (y * width + x) * 4);
    }
  }
  return { data, width, height };
}

test("a flat gray frame has no sharpness and reports its brightness", () => {
  const metrics = computeFrameMetrics(frame(8, 8, () => 128));
  assert.equal(metrics.sharpness, 0);
  assert.equal(metrics.satRatio, 0);
  assert.ok(Math.abs(metrics.brightness - 128) < 1e-9);
});

test("a checkerboard is much sharper than a lightly noisy frame", () => {
  const checker = computeFrameMetrics(frame(8, 8, (x, y) => ((x + y) % 2 === 0 ? 255 : 0)));
  const noisy = computeFrameMetrics(frame(8, 8, (x, y) => 120 + ((x * 7 + y * 3) % 5)));
  assert.ok(checker.sharpness > noisy.sharpness * 100);
  assert.ok(Math.abs(checker.sharpness - 1020 ** 2) < 1e-6);
});

test("blurring lowers sharpness", () => {
  const sharp = frame(16, 16, (x) => (x % 4 < 2 ? 255 : 0));
  const soft = frame(16, 16, (x) => [0, 85, 170, 255, 255, 170, 85, 0][x % 8]);
  assert.ok(computeFrameMetrics(sharp).sharpness > computeFrameMetrics(soft).sharpness);
});

test("saturation ratio counts bright pixels and brightness is the mean luma", () => {
  const white = computeFrameMetrics(frame(6, 6, () => 255));
  assert.equal(white.satRatio, 1);
  assert.ok(Math.abs(white.brightness - 255) < 1e-9);
  const half = computeFrameMetrics(frame(6, 6, (x) => (x < 3 ? 255 : 0)));
  assert.equal(half.satRatio, 0.5);
  assert.ok(Math.abs(half.brightness - 127.5) < 1e-9);
  const custom = computeFrameMetrics(frame(6, 6, () => 200), 190);
  assert.equal(custom.satRatio, 1);
});

test("invalid frames are rejected", () => {
  assert.throws(() => computeFrameMetrics({ data: new Uint8ClampedArray(16), width: 2, height: 2 }), /3×3/);
  assert.throws(() => computeFrameMetrics({ data: new Uint8ClampedArray(10), width: 4, height: 4 }), /길이/);
  assert.throws(() => computeFrameMetrics({ data: new Uint8ClampedArray(0), width: 3.5, height: 4 }), /3×3/);
});

test("center ROI is centered and rejects invalid sizes or fractions", () => {
  assert.deepEqual(centerRoi(1920, 1080, 0.5), { x: 480, y: 270, width: 960, height: 540 });
  assert.deepEqual(centerRoi(10, 10, 1), { x: 0, y: 0, width: 10, height: 10 });
  assert.deepEqual(centerRoi(5, 5, 0.01), { x: 2, y: 2, width: 1, height: 1 });
  assert.throws(() => centerRoi(0, 10, 0.5), /크기/);
  assert.throws(() => centerRoi(10, 10, 0), /비율/);
  assert.throws(() => centerRoi(10, 10, 1.5), /비율/);
});
