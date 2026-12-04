import assert from "node:assert/strict";
import { test } from "node:test";
import { blobToBytes, createCaptureJpeg } from "../capture-jpeg.js";
import { createGlassesCamera } from "../glasses-camera.js";

function fakeCamera({ luma = [100], openError = null, blob = null } = {}) {
  const cam = { isOpen: false, opens: 0, closes: 0, grabs: 0, released: 0, luma: [...luma] };
  Object.assign(cam, {
    async open() { cam.opens++; if (openError) throw openError; cam.isOpen = true; return { openMs: 300 }; },
    async grab() { if (!cam.isOpen) throw new Error("Camera is not open"); cam.grabs++; return { n: cam.grabs }; },
    brightness() { return cam.luma.length > 1 ? cam.luma.shift() : cam.luma[0]; },
    async encode(bitmap) { return blob ?? new Blob([new Uint8Array([0xff, 0xd8, bitmap.n])], { type: "image/jpeg" }); },
    release() { cam.released++; },
    close() { if (cam.isOpen) cam.closes++; cam.isOpen = false; },
  });
  return cam;
}

function fakeTimers() {
  const t = { map: new Map(), next: 0 };
  t.setTimer = (fn, ms) => { t.map.set(++t.next, { fn, ms }); return t.next; };
  t.clearTimer = id => t.map.delete(id);
  t.fire = () => { const all = [...t.map.values()]; t.map.clear(); all.forEach(x => x.fn()); };
  return t;
}

test("returns JPEG bytes, keeps the camera open between calls, and closes it after 2 s idle", async () => {
  const camera = fakeCamera(), timers = fakeTimers();
  const capture = createCaptureJpeg({ camera, setTimer: timers.setTimer, clearTimer: timers.clearTimer });
  const first = await capture.captureJpeg();
  assert.ok(first instanceof ArrayBuffer);
  assert.deepEqual([...new Uint8Array(first)], [0xff, 0xd8, 1]);
  assert.equal(camera.released, 1);
  assert.equal([...timers.map.values()][0].ms, 2000);
  await capture.captureJpeg();
  assert.equal(camera.opens, 2); // open() is a no-op on an open camera; it never closed
  assert.equal(camera.closes, 0);
  assert.equal(timers.map.size, 1); // the idle timer restarts instead of piling up
  timers.fire();
  assert.equal(camera.isOpen, false);
  assert.equal(camera.closes, 1);
});

test("skips dark frames right after opening, at most maxDarkSkips", async () => {
  const camera = fakeCamera({ luma: [10, 20, 80] });
  const capture = createCaptureJpeg({ camera, setTimer: () => 0, clearTimer: () => {} });
  assert.deepEqual([...new Uint8Array(await capture.captureJpeg())], [0xff, 0xd8, 3]);
  assert.equal(camera.released, 3);

  const dark = fakeCamera({ luma: [5] });
  const darkCapture = createCaptureJpeg({ camera: dark, setTimer: () => 0, clearTimer: () => {} });
  assert.deepEqual([...new Uint8Array(await darkCapture.captureJpeg())], [0xff, 0xd8, 4]); // 3 skipped, 4th returned
  await darkCapture.captureJpeg();
  assert.equal(dark.grabs, 5); // an already-open camera is not checked again
});

test("concurrent calls share one frame", async () => {
  const camera = fakeCamera();
  const capture = createCaptureJpeg({ camera, setTimer: () => 0, clearTimer: () => {} });
  const [a, b] = await Promise.all([capture.captureJpeg(), capture.captureJpeg()]);
  assert.equal(a, b);
  assert.equal(camera.grabs, 1);
});

test("open errors reject, close the camera, and the next call retries", async () => {
  const camera = fakeCamera({ openError: new Error("Camera open timed out") });
  const capture = createCaptureJpeg({ camera, setTimer: () => 0, clearTimer: () => {} });
  await assert.rejects(capture.captureJpeg(), /timed out/);
  await assert.rejects(capture.captureJpeg(), /timed out/);
  assert.equal(camera.opens, 2);
});

test("close() turns the camera off at once and cancels the idle timer", async () => {
  const camera = fakeCamera(), timers = fakeTimers();
  const capture = createCaptureJpeg({ camera, setTimer: timers.setTimer, clearTimer: timers.clearTimer });
  await capture.captureJpeg();
  capture.close();
  assert.equal(camera.isOpen, false);
  assert.equal(timers.map.size, 0);
});

test("blobToBytes accepts Blob, bytes()-only objects, ArrayBuffer and Uint8Array", async () => {
  assert.deepEqual([...new Uint8Array(await blobToBytes(new Blob([new Uint8Array([1, 2])])))], [1, 2]);
  const u8 = new Uint8Array([3]);
  assert.equal(await blobToBytes({ bytes: async () => u8 }), u8);
  assert.equal(await blobToBytes(u8), u8);
  const ab = new ArrayBuffer(1);
  assert.equal(await blobToBytes(ab), ab);
  await assert.rejects(blobToBytes(null), /Cannot read/);
});

test("works end to end with the real camera wrapper on fake AIUI APIs", async () => {
  const track = { stopped: 0, stop() { this.stopped++; } };
  const camera = createGlassesCamera({
    getUserMedia: async () => ({ getVideoTracks: () => [track], getTracks: () => [track] }),
    createImageCapture: () => ({ grabFrame: async () => ({ width: 720, height: 1280, close() {} }) }),
    createCanvas: (w, h) => ({ getContext: () => ({ drawImage() {}, getImageData: () => ({ data: new Uint8ClampedArray(w * h * 4).fill(120) }) }) }),
    encodeJpeg: async (bitmap, quality) => new Blob([new Uint8Array([0xff, 0xd8, Math.round(quality * 100)])], { type: "image/jpeg" }),
  });
  const timers = fakeTimers();
  const capture = createCaptureJpeg({ camera, setTimer: timers.setTimer, clearTimer: timers.clearTimer });
  assert.deepEqual([...new Uint8Array(await capture.captureJpeg())], [0xff, 0xd8, 85]);
  assert.equal(capture.isOpen, true);
  timers.fire();
  assert.equal(capture.isOpen, false);
  assert.equal(track.stopped, 1);
});
