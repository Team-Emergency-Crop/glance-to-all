import assert from "node:assert/strict";
import { test } from "node:test";
import { createFrameUploader, FRAME_LIMITS, httpBaseFromCoreWs } from "../frame-uploader.js";
import { createFrameCaptureLoop } from "../frame-capture-loop.js";

const flush = () => new Promise(resolve => setImmediate(resolve));
const jpeg = () => new Uint8Array([0xff, 0xd8, 0xff, 0xd9]);

function fakeTimers() {
  const pending = new Map();
  let id = 0;
  return {
    pending,
    setTimer(fn, ms) { pending.set(++id, { fn, ms }); return id; },
    clearTimer(key) { pending.delete(key); },
    fire(ms) {
      const found = [...pending].find(([, t]) => t.ms === ms);
      assert.ok(found, `no timer of ${ms} ms`);
      pending.delete(found[0]);
      found[1].fn();
    },
  };
}
function fakeFetch() {
  const calls = [];
  return {
    calls,
    fetch: (url, options) => new Promise((resolve, reject) => calls.push({ url, options,
      respond: status => resolve({ ok: status >= 200 && status < 300, status }), reject })),
  };
}
function setup() {
  const timers = fakeTimers(), net = fakeFetch(), statuses = [];
  const uploader = createFrameUploader({ baseUrl: "https://core/", fetch: net.fetch, onStatus: s => statuses.push(s),
    setTimer: timers.setTimer, clearTimer: timers.clearTimer });
  return { timers, net, statuses, uploader };
}

test("derives the HTTP address from the Core WebSocket address", () => {
  assert.equal(httpBaseFromCoreWs("wss://host/ws/session"), "https://host");
  assert.equal(httpBaseFromCoreWs("ws://10.0.0.2:8080/ws/session"), "http://10.0.0.2:8080");
  for (const bad of ["", "https://host", "wss://user:pw@host/ws/session", undefined]) assert.equal(httpBaseFromCoreWs(bad), "");
});

test("posts JPEG bytes with an increasing frame_seq and skips while busy or without a session", async () => {
  const { net, uploader, timers } = setup();
  assert.deepEqual(await uploader.submit("s1", jpeg()), { status: "skipped", reason: "no-session" });
  uploader.setSession("s 1");
  const view = new Uint8Array([9, 0xff, 0xd8, 9]).subarray(1, 3);
  const first = uploader.submit("s 1", view);
  assert.deepEqual(await uploader.submit("s 1", jpeg()), { status: "skipped", reason: "busy" });
  assert.deepEqual(await uploader.submit("other", jpeg()), { status: "skipped", reason: "stale-session" });
  assert.equal(net.calls[0].url, "https://core/api/sessions/s%201/frames?frame_seq=0");
  assert.equal(net.calls[0].options.method, "POST");
  assert.equal(net.calls[0].options.headers["Content-Type"], "image/jpeg");
  assert.deepEqual([...new Uint8Array(net.calls[0].options.body)], [0xff, 0xd8]);
  net.calls[0].respond(200);
  assert.deepEqual(await first, { status: "sent", seq: 0 });
  const second = uploader.submit("s 1", jpeg().buffer);
  assert.match(net.calls[1].url, /frame_seq=1$/);
  net.calls[1].respond(200);
  await second;
  assert.equal(net.calls.length, 2);
  assert.equal(timers.pending.size, 0);
});

test("a session change aborts and discards the request, restarts at 0, and ignores the late response", async () => {
  const { net, uploader, statuses, timers } = setup();
  uploader.setSession("s1");
  const old = uploader.submit("s1", jpeg());
  uploader.setSession("s2");
  assert.equal(net.calls[0].options.signal.aborted, true);
  assert.deepEqual(await old, { status: "discarded", seq: 0 });
  const next = uploader.submit("s2", jpeg());
  assert.match(net.calls[1].url, /sessions\/s2\/frames\?frame_seq=0$/);
  net.calls[0].respond(404);
  await flush();
  assert.equal(uploader.snapshot().busy, true);
  net.calls[1].respond(200);
  assert.equal((await next).status, "sent");
  assert.deepEqual(statuses.map(s => s.status), ["discarded", "sent"]);
  uploader.setSession(null);
  assert.equal(uploader.snapshot().sessionId, null);
  assert.equal(timers.pending.size, 0);
});

test("HTTP errors, network errors and timeouts only change status and never reuse a frame_seq", async () => {
  const { net, uploader, timers } = setup();
  uploader.setSession("s1");
  const codes = [404, 409, 413, 415, 429, 500, 503];
  for (const [i, code] of codes.entries()) {
    const result = uploader.submit("s1", jpeg());
    net.calls[i].respond(code);
    assert.deepEqual(await result, { status: "rejected", seq: i, httpStatus: code });
    assert.deepEqual(uploader.snapshot().last, { status: "rejected", seq: i, httpStatus: code });
  }
  const broken = uploader.submit("s1", jpeg());
  net.calls.at(-1).reject(new Error("offline"));
  assert.deepEqual(await broken, { status: "failed", seq: 7, reason: "network" });
  const hung = uploader.submit("s1", jpeg());
  timers.fire(FRAME_LIMITS.requestTimeoutMs);
  assert.deepEqual(await hung, { status: "failed", seq: 8, reason: "timeout" });
  assert.equal(uploader.snapshot().busy, false);

  const throwing = createFrameUploader({ baseUrl: "https://core", fetch: () => { throw new Error("sync"); },
    onStatus: () => { throw new Error("listener"); } });
  throwing.setSession("s1");
  assert.equal((await throwing.submit("s1", jpeg())).reason, "network");
});

test("empty, non-binary and oversized frames are not sent and consume no frame_seq", async () => {
  const { net, uploader } = setup();
  uploader.setSession("s1");
  for (const value of [new Uint8Array(0), "text", undefined]) {
    assert.equal((await uploader.submit("s1", value)).reason, "empty-or-not-bytes");
  }
  assert.equal((await uploader.submit("s1", new Uint8Array(FRAME_LIMITS.maxBytes + 1))).reason, "too-large");
  assert.equal(net.calls.length, 0);
  const limit = uploader.submit("s1", new Uint8Array(FRAME_LIMITS.maxBytes));
  assert.match(net.calls[0].url, /frame_seq=0$/);
  net.calls[0].respond(200);
  await limit;
});

test("works on a runtime without AbortController", async () => {
  const original = globalThis.AbortController;
  const { net, uploader } = setup();
  try {
    globalThis.AbortController = undefined;
    uploader.setSession("s1");
    const old = uploader.submit("s1", jpeg());
    assert.equal("signal" in net.calls[0].options, false);
    uploader.setSession("s2");
    assert.equal((await old).status, "discarded");
    net.calls[0].respond(200);
    await flush();
    assert.equal(uploader.snapshot().last.status, "discarded");
  } finally { globalThis.AbortController = original; }
});

test("without captureJpeg the loop schedules nothing", () => {
  const { uploader, timers, net } = setup();
  uploader.setSession("s1");
  const loop = createFrameCaptureLoop({ uploader, setTimer: timers.setTimer, clearTimer: timers.clearTimer });
  assert.equal(loop.start(), false);
  assert.equal(loop.snapshot().running, false);
  assert.equal(timers.pending.size, 0);
  assert.equal(net.calls.length, 0);
});

test("the loop captures per interval, skips while there is no session or a request is in flight, and stops", async () => {
  const { uploader, timers, net } = setup();
  let captures = 0;
  const loop = createFrameCaptureLoop({ uploader, intervalMs: 500, captureJpeg: async () => { captures++; return jpeg(); },
    setTimer: timers.setTimer, clearTimer: timers.clearTimer });
  assert.equal(loop.start(), true);
  assert.equal(loop.start(), false);
  timers.fire(500); await flush();
  assert.equal(captures, 0);
  uploader.setSession("s1");
  timers.fire(500); await flush();
  timers.fire(500); await flush();
  assert.equal(captures, 1);
  assert.equal(net.calls.length, 1);
  net.calls[0].respond(503); await flush();
  assert.equal(loop.setIntervalMs(50), false);
  assert.equal(loop.setIntervalMs(2000), true);
  timers.fire(2000); await flush();
  assert.match(net.calls[1].url, /frame_seq=1$/);
  net.calls[1].respond(200); await flush();
  loop.stop();
  assert.equal(timers.pending.size, 0);
  assert.equal(loop.start(), true);
  loop.stop();
});

test("captures never overlap; frames from before stop or a session change are dropped; capture errors are contained", async () => {
  const { uploader, timers, net } = setup();
  const waiting = [], errors = [];
  const loop = createFrameCaptureLoop({ uploader, onError: e => errors.push(e),
    captureJpeg: () => new Promise((resolve, reject) => waiting.push({ resolve, reject })),
    setTimer: timers.setTimer, clearTimer: timers.clearTimer });
  uploader.setSession("s1");
  loop.start();
  timers.fire(1000); timers.fire(1000); await flush();
  assert.equal(waiting.length, 1);
  uploader.setSession("s2");
  waiting[0].resolve(jpeg()); await flush();
  assert.equal(net.calls.length, 0);
  timers.fire(1000); await flush();
  loop.stop();
  waiting[1].resolve(jpeg()); await flush();
  assert.equal(net.calls.length, 0);
  loop.start();
  timers.fire(1000); await flush();
  waiting[2].reject(new Error("camera")); await flush();
  assert.deepEqual(errors, ["capture-failed"]);
  timers.fire(1000); await flush();
  waiting[3].resolve(jpeg()); await flush();
  assert.equal(net.calls.length, 1);
  net.calls[0].respond(200); await flush();
  loop.stop();
});
