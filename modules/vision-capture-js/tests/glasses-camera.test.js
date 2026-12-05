import assert from "node:assert/strict";
import { test } from "node:test";
import { createGlassesCamera, meanLuma } from "../glasses-camera.js";

function fakeRuntime({ fail = null, hang = false } = {}) {
  const rt = { opened: 0, stopped: 0, canvases: 0, timers: new Map(), next: 0, clock: 1000 };
  const track = { stop() { rt.stopped++; } };
  rt.options = {
    now: () => rt.clock,
    setTimer: (fn, ms) => { rt.timers.set(++rt.next, { fn, ms }); return rt.next; },
    clearTimer: id => rt.timers.delete(id),
    getUserMedia: async constraints => {
      rt.constraints = constraints; rt.opened++;
      if (fail) throw fail;
      if (hang) await new Promise(resolve => { rt.finish = resolve; });
      rt.clock += 300;
      return { getVideoTracks: () => [track], getTracks: () => [track] };
    },
    createImageCapture: () => ({ grabFrame: async () => ({ width: 720, height: 1280, closed: 0, close() { this.closed++; } }) }),
    createCanvas: (w, h) => {
      rt.canvases++;
      return { getContext: () => ({ drawImage() {}, getImageData: () => ({ data: new Uint8ClampedArray(w * h * 4).fill(100) }) }) };
    },
    encodeJpeg: async (bitmap, quality) => ({ jpeg: true, quality }),
  };
  return rt;
}

test("opens once, grabs, measures brightness with one reused canvas, encodes and closes", async () => {
  const rt = fakeRuntime();
  const camera = createGlassesCamera(rt.options);
  const [a, b] = await Promise.all([camera.open(), camera.open()]);
  assert.equal(rt.opened, 1);
  assert.equal(a.openMs, 300);
  assert.equal(b.openMs, 300);
  assert.deepEqual(rt.constraints, { video: { width: 1280, height: 720 } });
  assert.deepEqual(await camera.open(), { openMs: 0 });
  const frame = await camera.grab();
  assert.equal(camera.brightness(frame), 100);
  camera.brightness(frame);
  assert.equal(rt.canvases, 1);
  assert.deepEqual(await camera.encode(frame), { jpeg: true, quality: 0.85 });
  camera.release(frame);
  camera.release(frame);
  assert.equal(frame.closed, 2);
  rt.clock += 500;
  assert.equal(camera.close(), 500);
  assert.equal(rt.stopped, 1);
  assert.equal(camera.close(), null);
  await assert.rejects(camera.grab(), /not open/);
});

test("open errors and timeouts reject and leave the camera closed", async () => {
  const failing = createGlassesCamera(fakeRuntime({ fail: new Error("NotAllowedError") }).options);
  await assert.rejects(failing.open(), /NotAllowedError/);
  assert.equal(failing.isOpen, false);

  const rt = fakeRuntime({ hang: true });
  const camera = createGlassesCamera(rt.options);
  const pending = camera.open();
  await new Promise(resolve => setImmediate(resolve));
  [...rt.timers.values()][0].fn(); // timeout fires
  await assert.rejects(pending, /timed out/);
  rt.finish(); // the late stream is stopped at once
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(camera.isOpen, false);
  assert.equal(rt.stopped, 1);
});

test("closing while opening rejects the open and stops the late stream", async () => {
  const rt = fakeRuntime({ hang: true });
  const camera = createGlassesCamera(rt.options);
  const pending = camera.open();
  await new Promise(resolve => setImmediate(resolve));
  camera.close();
  rt.finish();
  await assert.rejects(pending, /closed while opening/);
  assert.equal(camera.isOpen, false);
  assert.equal(rt.stopped, 1);
});

test("mean luma uses Rec.601 weights", () => {
  assert.equal(meanLuma(new Uint8ClampedArray([255, 255, 255, 255, 0, 0, 0, 255])), 128);
  assert.equal(meanLuma(new Uint8ClampedArray([])), 0);
});
