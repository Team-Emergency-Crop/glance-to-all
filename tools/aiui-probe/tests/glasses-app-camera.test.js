import assert from "node:assert/strict";
import { test } from "node:test";
import { CAPTURE_TIMEOUT_MS, createBoundedCamera } from "../../../apps/glasses/camera.js";
import { createFrameCaptureLoop } from "../../../apps/glasses/lib/frame-capture-loop.js";

function fakeTimers() {
  const pending = new Map();
  let id = 0;
  return {
    pending,
    setTimer: (run, ms) => { pending.set(++id, { run, ms }); return id; },
    clearTimer: key => pending.delete(key),
    fire() { const [key, timer] = pending.entries().next().value; pending.delete(key); timer.run(); },
  };
}
const flush = () => new Promise(resolve => setImmediate(resolve));

test("passes the frame through, clears its timer, and keeps the same camera", async () => {
  const timers = fakeTimers();
  let created = 0;
  const seam = createBoundedCamera({ ...timers,
    createCamera: () => { created++; return { captureJpeg: async () => new Uint8Array([1]), close() {} }; } });
  assert.deepEqual(await seam.captureJpeg(), new Uint8Array([1]));
  await seam.captureJpeg();
  assert.equal(created, 1);
  assert.equal(timers.pending.size, 0);
});

test("a capture that never settles times out, closes that camera, and the next call uses a new one", async () => {
  const timers = fakeTimers(), log = [];
  let created = 0;
  const seam = createBoundedCamera({ ...timers, createCamera: () => {
    const n = ++created;
    return { captureJpeg: () => n === 1 ? new Promise(() => {}) : Promise.resolve(new Uint8Array([n])),
      close: () => log.push(`close ${n}`) };
  } });
  const stuck = seam.captureJpeg();
  assert.equal(timers.pending.values().next().value.ms, CAPTURE_TIMEOUT_MS);
  timers.fire();
  await assert.rejects(stuck, /timed out/);
  assert.deepEqual(log, ["close 1"]);
  assert.deepEqual(await seam.captureJpeg(), new Uint8Array([2]));
});

test("the frame loop recovers from a stuck grab in the real capture module", async () => {
  const { createCaptureJpeg } = await import("../../../apps/glasses/lib/capture-jpeg.js");
  const timers = fakeTimers(), loopTimers = fakeTimers(), sent = [], errors = [];
  let created = 0;
  const seam = createBoundedCamera({ ...timers, createCamera: () => {
    const stuck = ++created === 1;
    return createCaptureJpeg({ setTimer: () => 0, clearTimer() {}, camera: {
      isOpen: true, open: async () => {}, grab: () => stuck ? new Promise(() => {}) : Promise.resolve({}),
      encode: async () => new Uint8Array([7]), release() {}, close() {},
    } });
  } });
  const loop = createFrameCaptureLoop({ captureJpeg: seam.captureJpeg, onError: status => errors.push(status),
    uploader: { snapshot: () => ({ sessionId: "s1", busy: false }), submit: async (_, jpeg) => sent.push(jpeg) },
    ...loopTimers });
  loop.start();
  loopTimers.fire();
  await flush();
  assert.equal(loop.snapshot().capturing, true);
  timers.fire();
  await flush();
  assert.deepEqual(errors, ["capture-failed"]);
  assert.equal(loop.snapshot().capturing, false);
  loopTimers.fire();
  await flush();
  assert.deepEqual(sent, [new Uint8Array([7])]);
  loop.stop();
});

test("closing is safe before any capture and never throws into page cleanup", async t => {
  createBoundedCamera({ createCamera: () => assert.fail("must not create a camera") }).closeCamera();
  t.mock.method(console, "error", () => {});
  const seam = createBoundedCamera({ createCamera: () => ({ captureJpeg: async () => new Uint8Array([1]),
    close() { throw new Error("boom"); } }) });
  await seam.captureJpeg();
  assert.doesNotThrow(() => seam.closeCamera());
});

test("without a device camera API the capture rejects instead of hanging", async () => {
  const { captureJpeg, closeCamera } = await import("../../../apps/glasses/camera.js");
  await assert.rejects(captureJpeg());
  closeCamera();
});
