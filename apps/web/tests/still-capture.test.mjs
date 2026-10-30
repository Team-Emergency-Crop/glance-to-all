import assert from "node:assert/strict";
import { test } from "node:test";
import {
  estimateBlurPx,
  exposureSeconds,
  focalPxFromFov,
  glareFactor,
  pickBestIndex,
  scaleRoi,
  stillFrameScore,
} from "../src/capture/still-capture.ts";

test("glare factor matches the Vision definition", () => {
  assert.equal(glareFactor(0), 1);
  assert.equal(glareFactor(0.02), 1);
  assert.equal(glareFactor(0.5), 0);
  assert.ok(Math.abs(glareFactor(0.135) - 0.5) < 1e-12);
  assert.throws(() => glareFactor(0.1, 0.3, 0.2), /start/);
});

test("blur estimate multiplies angular speed, exposure and focal length", () => {
  assert.ok(Math.abs(estimateBlurPx(0.5, 0.01, 1500) - 7.5) < 1e-12);
  assert.equal(estimateBlurPx(0, 0.01, 1500), 0);
  assert.throws(() => estimateBlurPx(0.5, 0.01, 0), /초점거리/);
  assert.throws(() => estimateBlurPx(-1, 0.01, 1500), /초점거리/);
});

test("focal length from horizontal field of view", () => {
  assert.ok(Math.abs(focalPxFromFov(1920, 90) - 960) < 1e-9);
  assert.throws(() => focalPxFromFov(1920, 0), /화각/);
  assert.throws(() => focalPxFromFov(0, 60), /화각/);
});

test("track exposure time is converted from 100µs units", () => {
  assert.ok(Math.abs(exposureSeconds(166.74) - 0.016674) < 1e-12);
  assert.equal(exposureSeconds(undefined), null);
  assert.equal(exposureSeconds(0), null);
  assert.equal(exposureSeconds(NaN), null);
});

test("frame score penalizes glare and best index picks the first maximum", () => {
  assert.equal(stillFrameScore(100, 0), 100);
  assert.equal(stillFrameScore(100, 0.3), 0);
  assert.equal(pickBestIndex([3, 7, 7, 1]), 1);
  assert.equal(pickBestIndex([]), -1);
});

test("roi is scaled to the sent image resolution", () => {
  const roi = { x: 480, y: 270, width: 960, height: 540 };
  assert.deepEqual(scaleRoi(roi, 1920, 960), { x: 240, y: 135, width: 480, height: 270 });
  assert.deepEqual(scaleRoi({ x: 0, y: 0, width: 1, height: 1 }, 1920, 10), { x: 0, y: 0, width: 1, height: 1 });
  assert.throws(() => scaleRoi(roi, 0, 960), /너비/);
});
